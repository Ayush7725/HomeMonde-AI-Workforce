"""Data foundation: source connectors, validation/normalisation, ingestion and freshness.

Connectors only read. Rows are validated against the dataset schema before anything is written;
a batch with too many invalid rows is rejected whole rather than half-loaded."""
import csv
import hashlib
import itertools
import json
import math
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from . import events, expr
from .db import is_postgres, utcnow
from .models import GoldDirty, IngestionRun, QuarantineRow, RawRecord, Record, SourceState
from .settings import get_settings
from .tenancy import DatasetConfig, FieldSpec, SourceConfig, TenantConfig, resolve_env

BATCH = 500


class SourceError(Exception):
    pass


class RowError(ValueError):
    """Why one row could not be read. `cause` is the same for every row with the same problem, whatever its value."""

    def __init__(self, field: str, problem: str, value=None):
        self.cause = f"{field}: {problem}"
        super().__init__(self.cause if value is None else f"{self.cause} '{value}'")


def today(cfg: TenantConfig) -> date:
    return datetime.now(ZoneInfo(cfg.timezone)).date()


# ---------------------------------------------------------------- connectors

_FILE_PATTERN = re.compile(r"[\w.\- *?\[\]()&+,]+")
_SUFFIXES = {"csv": (".csv",), "excel": (".xlsx", ".xlsm")}


def _files(src: SourceConfig, ds: DatasetConfig) -> list[Path]:
    """The file(s) a dataset reads: a plain name, or a pattern such as "orders_*.csv" (several exports, one dataset).
    Only names inside the source folder: never a path, so a pack can never read elsewhere."""
    pattern = ds.extract.strip()
    if not _FILE_PATTERN.fullmatch(pattern) or "/" in pattern or "\\" in pattern or ".." in pattern:
        raise SourceError(f"{src.type} extract must be a file name or pattern inside the source folder")
    if not pattern.lower().endswith(_SUFFIXES[src.type]):
        raise SourceError(f"{src.type} extract must end in {' or '.join(_SUFFIXES[src.type])}")
    folder = Path(resolve_env(src.location))
    if any(c in pattern for c in "*?["):
        found = sorted(p for p in folder.glob(pattern) if p.is_file() and not p.name.startswith(("~$", ".")))
    else:
        found = [folder / pattern] if (folder / pattern).is_file() else []
    if not found:
        raise SourceError(f"file not found: {pattern}")
    return found


def _csv_rows(src: SourceConfig, ds: DatasetConfig, since=None):
    for path in _files(src, ds):
        with path.open(newline="", encoding="utf-8-sig") as f:
            yield from csv.DictReader(f, delimiter=src.delimiter)


def _header_names(ds: DatasetConfig) -> list[set[str]]:
    """For each required column, the names it may go by. A header row names every required column under one of them."""
    out = []
    for name, spec in ds.fields.items():
        if (spec.required or name in ds.key) and spec.default is None and name not in ds.computed:
            out.append({_fold(spec.column or name)} | {_fold(a) for a in spec.aliases})
    return out


def _fold(name) -> str:
    return re.sub(r"\s+", " ", str(name)).strip().casefold()


def _excel_rows(src: SourceConfig, ds: DatasetConfig, since=None):
    """Rows of every matching sheet of every matching workbook. The header is the configured row or the first row
    (within the first 30) that names the required columns, so title rows above a table are skipped."""
    try:
        import openpyxl
    except ImportError:  # pragma: no cover - a deployment without the Excel extra
        raise SourceError("reading Excel files needs the openpyxl package") from None
    from fnmatch import fnmatch
    want = _header_names(ds)
    for path in _files(src, ds):
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            sheets = [ws for ws in wb.worksheets if not ds.sheets or any(fnmatch(ws.title, pat) for pat in ds.sheets)]
            if not sheets:
                raise SourceError(f"{path.name}: no sheet matches {', '.join(ds.sheets)}")
            for ws in sheets:
                header, rows_iter = None, ws.iter_rows(values_only=True)
                for i, row in enumerate(rows_iter, start=1):
                    if ds.header_row:
                        if i == ds.header_row:
                            header = row
                            break
                        continue
                    names = {_fold(c) for c in row if c is not None and str(c).strip()}
                    if want and all(options & names for options in want):
                        header = row
                        break
                    if i >= 30:
                        break
                if header is None:
                    if ds.sheets or len(sheets) == 1:
                        raise SourceError(f"{path.name} / {ws.title}: no header row naming {', '.join(sorted(min(o) for o in want))}")
                    continue  # a summary sheet in a workbook of monthly sheets
                cols, seen = [], Counter()
                for c in header:
                    name = str(c).strip() if c is not None and str(c).strip() else None
                    if name:
                        seen[name] += 1
                        name = name if seen[name] == 1 else f"{name}.{seen[name]}"
                    cols.append(name)
                for row in rows_iter:
                    if row is None or all(v is None or (isinstance(v, str) and not v.strip()) for v in row):
                        continue
                    yield {c: v for c, v in zip(cols, row) if c}
        finally:
            wb.close()


def _file_changed_at(src: SourceConfig, ds: DatasetConfig) -> datetime | None:
    """When a file export was last written (UTC; the newest of several files), or None when the source is not files."""
    if src.type not in _SUFFIXES:
        return None
    try:
        paths = _files(src, ds)
    except SourceError:
        return None
    newest = max(p.stat().st_mtime for p in paths)
    return datetime.fromtimestamp(newest, timezone.utc).replace(tzinfo=None)


def _file_fingerprints(src: SourceConfig, ds: DatasetConfig) -> list[dict] | None:
    """sha256 of every file read, so an unchanged export is recognised before a single row is parsed."""
    if src.type not in _SUFFIXES:
        return None
    try:
        paths = _files(src, ds)
    except SourceError:
        return None
    out = []
    for path in paths:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        out.append({"name": path.name, "sha256": h.hexdigest(), "bytes": path.stat().st_size})
    return out


@lru_cache(maxsize=32)
def _sql_engine(url: str):
    return create_engine(url, pool_pre_ping=True, pool_size=2, max_overflow=0)


def _sql_rows(src: SourceConfig, ds: DatasetConfig, since=None):
    q = ds.extract.strip().rstrip(";")
    if not re.match(r"(?is)^\s*(select|with)\b", q) or ";" in q:
        raise SourceError("sql extract must be a single SELECT statement")
    with _sql_engine(resolve_env(src.location)).connect() as conn:
        for row in conn.execution_options(stream_results=True).execute(text(q)).mappings():
            yield dict(row)


def _api_rows(src: SourceConfig, ds: DatasetConfig, since=None):
    try:
        from . import connectors
    except ImportError:  # pragma: no cover
        raise SourceError("API connectors are not installed in this build") from None
    try:
        yield from connectors.fetch(src.preset, dict(src.options), ds.extract, dict(ds.params), since,
                                    on_page=_archive_page)
    except connectors.ConnectorError as e:
        raise SourceError(str(e)) from None


def _archive_page(page) -> None:
    """Raw API responses are kept as files when an archive folder is configured (Bronze for APIs)."""
    folder = get_settings().archive_dir
    if not folder:
        return
    body = page.body if isinstance(page.body, bytes) else str(page.body).encode()
    digest = hashlib.sha256(body).hexdigest()
    path = Path(folder) / "api" / digest[:2] / f"{digest}.bin"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)


def _no_rows(src: SourceConfig, ds: DatasetConfig, since=None):
    """Document datasets are filled by people confirming uploaded documents, not by reading a feed."""
    return iter(())


CONNECTORS = {"csv": _csv_rows, "sql": _sql_rows, "excel": _excel_rows, "api": _api_rows, "documents": _no_rows}


# ---------------------------------------------------------------- normalisation

_NUM_NOISE = re.compile(r"[\s,₹$€£%]")
_PLAIN_NUMBER = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)")
CURRENCY_SYMBOLS = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}


class OtherCurrency(ValueError):
    """An amount written in a currency that is not the company's own: it is refused, never counted as if it were."""


def _number(raw, currency: str | None = None) -> float:
    """Accept '1,200', '₹ 4,500', '88%' and negatives in parentheses, as exports often write them. A currency symbol is
    accepted only when it is the company's own currency: '$50' in a rupee company is refused, not read as ₹50.
    Anything else is refused rather than guessed: '1e3' (a spreadsheet mangling a cell) would otherwise read as 1000,
    and 'nan' or 'inf' would poison every sum it reaches."""
    if isinstance(raw, str) and currency:
        own = CURRENCY_SYMBOLS.get(currency.upper())
        if any(sym in raw for sym in CURRENCY_SYMBOLS.values() if sym != own):
            raise OtherCurrency("amount in another currency")
    if not isinstance(raw, str):
        v = float(raw)
        if not math.isfinite(v):
            raise ValueError("not a finite number")
        return v
    s = _NUM_NOISE.sub("", raw)
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    if not _PLAIN_NUMBER.fullmatch(s):
        raise ValueError("not a plain number")
    return float(s)


_MONTH_NAME_FORMATS = ("%d-%b-%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y", "%b %d %Y", "%B %d %Y", "%b %d, %Y", "%B %d, %Y")
_NUMERIC_DATE = re.compile(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})(?:[ T].*)?")


def _other_date(s: str, order: str | None) -> date:
    """Dates exports write other than ISO. A month name is never ambiguous. 05/10/2026 is, so it is read only when
    the company has said how its exports write dates (date_order), or when one part cannot be a month."""
    for fmt in _MONTH_NAME_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    m = _NUMERIC_DATE.fullmatch(s)
    if not m:
        raise ValueError("not a date")
    a, b, year = (int(x) for x in m.groups())
    if order is None:
        if a > 12 >= b:
            order = "DMY"
        elif b > 12 >= a:
            order = "MDY"
        else:
            raise ValueError("ambiguous day and month")
    day, month = (a, b) if order == "DMY" else (b, a)
    return date(year, month, day)


def _local_date(dt: datetime, tz: ZoneInfo | None) -> date:
    """A timestamp that carries an offset counts on the company's own calendar day, not the UTC one."""
    return (dt.astimezone(tz) if tz and dt.tzinfo else dt).date()


def _convert(spec: FieldSpec, raw, tz: ZoneInfo | None = None, date_order: str | None = None, currency: str | None = None):
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return None
    if spec.type == "string":
        return str(raw).strip()
    if spec.type == "integer":
        v = _number(raw, currency)
        if v != int(v):
            raise ValueError("not an integer")
        return int(v)
    if spec.type == "number":
        return _number(raw, currency)
    if spec.type == "boolean":
        if isinstance(raw, bool):
            return raw
        s = str(raw).strip().lower()
        if s in ("true", "yes", "1", "y"):
            return True
        if s in ("false", "no", "0", "n"):
            return False
        raise ValueError("not a boolean")
    if spec.type == "date":
        if isinstance(raw, datetime):
            return _local_date(raw, tz).isoformat()
        if isinstance(raw, date):
            return raw.isoformat()
        s = str(raw).strip()
        if spec.format:
            return _local_date(datetime.strptime(s, spec.format), tz).isoformat()
        try:
            return _local_date(datetime.fromisoformat(s), tz).isoformat()
        except ValueError:
            pass
        try:
            return date.fromisoformat(s[:10]).isoformat()
        except ValueError:
            return _other_date(s, date_order).isoformat()
    raise ValueError("unknown type")


def normalise(ds: DatasetConfig, raw: dict, tz: ZoneInfo | None = None, date_order: str | None = None,
              latest: date | None = None, currency: str | None = None, columns: dict[str, str] | None = None) -> dict:
    """One validated row. `latest` is today: an event dated after it (a typo such as 2027 for 2026) is refused, so it can
    never count in this week's figures. Plan dates (due dates, ETAs) are not event dates and may be in the future.
    `columns` maps each field to the column it was found under in this file (a renamed column read by its alias).
    Money fields of a multi-currency dataset are read without the company-currency symbol check: their currency comes
    from the row (see convert_money)."""
    out = {}
    money = set(ds.money.fields) if ds.money else set()
    for name, spec in ds.fields.items():
        col = (columns or {}).get(name) or spec.column or name
        try:
            v = _convert(spec, raw.get(col), tz, date_order, None if name in money else currency)
        except OtherCurrency:
            raise RowError(name, f"amount in another currency than {currency}", _shown(spec, raw.get(col))) from None
        except (ValueError, TypeError):
            raise RowError(name, f"invalid {spec.type}", _shown(spec, raw.get(col))) from None
        if v is None and spec.default is not None:
            v = _convert(spec, spec.default, tz, date_order)
        if spec.map and isinstance(v, str):
            v = next((to for frm, to in spec.map.items() if frm.casefold() == v.casefold()), v)
        for other, value in spec.if_present.items():
            if raw.get(other) not in (None, ""):
                v = value
                break
        if v is None and (spec.required or name in ds.key) and name not in ds.computed:
            raise RowError(name, "required")
        if latest is not None and name == ds.date_field and v is not None and v > latest.isoformat():
            raise RowError(name, "date after today", _shown(spec, raw.get(col)))
        if v is not None:
            if spec.min is not None and isinstance(v, (int, float)) and v < spec.min:
                raise RowError(name, f"below the allowed minimum {spec.min:g}", _shown(spec, v))
            if spec.max is not None and isinstance(v, (int, float)) and v > spec.max:
                raise RowError(name, f"above the allowed maximum {spec.max:g}", _shown(spec, v))
            if spec.allowed is not None and isinstance(v, str) and v.casefold() not in {a.casefold() for a in spec.allowed}:
                raise RowError(name, "not one of the allowed values", _shown(spec, v))
        out[name] = v
    for name, formula in ds.computed.items():  # blank input: unknown, never a guess
        v = expr.evaluate(formula, {k: x for k, x in out.items() if isinstance(x, (int, float)) and not isinstance(x, bool)})
        out[name] = round(float(v), 4) if v is not None else None
    return out


def row_env(ds: DatasetConfig, row: dict, today_: date) -> dict:
    """Numeric view of a row for expressions; each date field also exposes days_until_<field>."""
    env = {k: v for k, v in row.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    for f, spec in ds.fields.items():
        if spec.type == "date" and row.get(f):
            env[f"days_until_{f}"] = (date.fromisoformat(row[f]) - today_).days
    return env


def run_checks(ds: DatasetConfig, row: dict, today_: date) -> list[str]:
    """Apply the dataset's quality checks. A hard failure raises RowError (the row is quarantined); soft failures are
    returned as flags. A check whose inputs are blank is not a failure: unknown is not wrong."""
    if not ds.checks:
        return []
    env, flags = row_env(ds, row, today_), []
    for c in ds.checks:
        try:
            bad = expr.evaluate(c.when, env)
        except expr.ExprError:
            bad = None
        if bad:
            if c.severity == "hard":
                raise RowError(f"check:{c.id}", c.message or f"fails {c.when}")
            flags.append(f"check:{c.id}")
    return flags


class FxRates:
    """Rates into the company currency by (currency, day): the newest rate on or before the day, at most max_age_days
    older; fixed rates from the pack are the fallback. Built once per sync."""

    def __init__(self, db: Session, cfg: TenantConfig):
        self.base = cfg.currency.upper()
        self.fx = cfg.fx
        self.by_cur: dict[str, list[tuple[str, float]]] = {}
        if self.fx and self.fx.dataset:
            for r in rows(db, cfg, self.fx.dataset):
                cur, day, rate = r.get(self.fx.currency_field), r.get(self.fx.date_field), r.get(self.fx.rate_field)
                if cur and day and isinstance(rate, (int, float)) and rate > 0:
                    self.by_cur.setdefault(str(cur).upper(), []).append((day, float(rate)))
            for v in self.by_cur.values():
                v.sort()

    def rate(self, currency: str, day: str | None) -> float | None:
        cur = currency.upper()
        if cur == self.base:
            return 1.0
        series = self.by_cur.get(cur)
        if series and day:
            import bisect
            i = bisect.bisect_right(series, (day, float("inf"))) - 1
            if i >= 0 and (date.fromisoformat(day) - date.fromisoformat(series[i][0])).days <= self.fx.max_age_days:
                return series[i][1]
        return (self.fx.static.get(cur) if self.fx else None) or None


def convert_money(ds: DatasetConfig, row: dict, fx: FxRates | None, day: str | None) -> list[str]:
    """Convert a row's money fields into the company currency in place, keeping <field>_original and the currency.
    A row with no currency is taken to be in the company currency and flagged; a currency with no rate leaves the
    amount unknown (None) and flagged, so it is never added up as if it were rupees."""
    if not ds.money or fx is None:
        return []
    m = ds.money
    cur = (row.get(m.currency_field) if m.currency_field else m.currency) or None
    flags = []
    if cur is None:
        if not any(row.get(f) is not None for f in m.fields):
            return []
        cur, flags = fx.base, ["currency_missing"]
    cur = str(cur).strip().upper()
    rate = fx.rate(cur, day)
    for f in m.fields:
        v = row.get(f)
        if v is None:
            continue
        row[f"{f}_original"], row[f"{f}_currency"] = v, cur
        row[f] = round(v * rate, 4) if rate is not None else None
    if rate is None:
        flags.append(f"fx_rate_missing:{cur}")
    return flags


def resolve_columns(ds: DatasetConfig, header) -> tuple[dict[str, str], list[str], list[str]]:
    """Map each field to the column it is under in this file: its own name, else an alias, else a case- and
    space-insensitive match. Returns (mapping, renamed notes, unknown columns)."""
    present = [str(c) for c in header if c is not None]
    folded = {}
    for c in present:
        folded.setdefault(_fold(c), c)
    mapping, renamed, used = {}, [], set()
    for name, spec in ds.fields.items():
        primary = spec.column or name
        for cand in [primary, *spec.aliases]:
            hit = cand if cand in present else folded.get(_fold(cand))
            if hit is not None:
                mapping[name] = hit
                used.add(hit)
                if cand != primary:
                    renamed.append(f"{primary} read from column '{hit}'")
                break
    ignored = {_fold(c) for c in ds.ignore_columns}
    unknown = [c for c in present if c not in used and _fold(c) not in ignored]
    return mapping, renamed, unknown


def _shown(spec: FieldSpec, value):
    """A value as it may appear in a message people read: personal data (sensitive fields) never does."""
    return "•••" if spec.sensitive and value not in (None, "") else value


def _canonical_spellings(ds: DatasetConfig, rows: list[dict]) -> None:
    """'Delivered', ' SHIPPED ' and 'delivered' are one value written differently. Within one file every text value
    takes its most common spelling, so a filter on 'delivered' or a group by channel does not split or miss rows.
    Changes the rows in place."""
    for name, spec in ds.fields.items():
        if spec.type != "string":
            continue
        spellings: dict[str, Counter] = {}
        for r in rows:
            v = r.get(name)
            if isinstance(v, str):
                spellings.setdefault(v.casefold(), Counter())[v] += 1
        canon = {k: c.most_common(1)[0][0] for k, c in spellings.items() if len(c) > 1}
        if canon:
            for r in rows:
                v = r.get(name)
                if isinstance(v, str) and v.casefold() in canon:
                    r[name] = canon[v.casefold()]


# ---------------------------------------------------------------- ingestion

def _jsonable(raw: dict) -> dict:
    """The source row as received, kept for drill-down and audit (dates and decimals become text)."""
    return {str(k): (v if v is None or isinstance(v, (str, int, float, bool)) else str(v)) for k, v in raw.items()}


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()[:32]


def _upsert(db: Session, rows: list[dict]):
    if not rows:
        return
    ins = (postgresql.insert if is_postgres() else sqlite.insert)(Record).values(rows)
    db.execute(ins.on_conflict_do_update(index_elements=["tenant_id", "dataset", "key"],
                                         set_={"data": ins.excluded.data, "raw": ins.excluded.raw,
                                               "occurred_on": ins.excluded.occurred_on, "synced_at": ins.excluded.synced_at,
                                               "row_hash": ins.excluded.row_hash, "raw_hash": ins.excluded.raw_hash,
                                               "run_id": ins.excluded.run_id, "dq_flags": ins.excluded.dq_flags}))


def _insert_ignore(db: Session, model, rows: list[dict], unique: list[str]):
    if rows:
        ins = (postgresql.insert if is_postgres() else sqlite.insert)(model).values(rows)
        db.execute(ins.on_conflict_do_nothing(index_elements=unique))


def mark_dirty(db: Session, tenant_id: str, dataset: str, days) -> None:
    """Tell the metrics job that these days of a dataset changed."""
    _insert_ignore(db, GoldDirty, [{"tenant_id": tenant_id, "dataset": dataset, "day": d} for d in sorted({d for d in days if d})],
                   ["tenant_id", "dataset", "day"])


def _prune_snapshots(db: Session, tenant_id: str, dataset: str, before: date) -> None:
    db.execute(delete(Record).where(Record.tenant_id == tenant_id, Record.dataset == dataset, Record.occurred_on < before))


def _safe_error(e: Exception) -> str:
    msg = str(e).splitlines()[0][:300]
    return re.sub(r"\w+://[^\s'\"]+", "<connection>", msg)  # never leak connection strings


def _missing_columns(ds: DatasetConfig, first: dict, mapping: dict[str, str] | None = None) -> list[str]:
    """Columns the dataset cannot do without that are absent from the file altogether (checked on the first row),
    under every name they may have."""
    mapping = mapping if mapping is not None else resolve_columns(ds, list(first))[0]
    return [spec.column or name for name, spec in ds.fields.items()
            if (spec.required or name in ds.key) and spec.default is None and name not in mapping]


def _causes(errors: list[tuple[int, RowError]], n: int = 3) -> list[str]:
    """The most common reasons rows failed, biggest first, each with one example row."""
    counts = Counter(e.cause for _, e, *_ in errors)
    first = {}
    for row, e, *_ in errors:
        first.setdefault(e.cause, f"row {row}: {e}")
    return [f"{first[c]} ({k:,} row{'s' if k != 1 else ''} like this)" for c, k in counts.most_common(n)]


def _drop_conflicting_keys(ds: DatasetConfig, good: list[tuple[dict, dict, int]]):
    """Rows of one file that share a key. Exact copies are kept once; rows that disagree are all left out, since there is
    no way to tell which one is right, and the figures for that key show as unknown instead of picking one at random.

    Returns (kept rows, row errors, {conflicting key: (the key as people may see it, its row numbers)})."""
    by_key: dict[str, list[tuple[dict, dict, int]]] = {}
    for item in good:
        by_key.setdefault("|".join(str(item[0][k]) for k in ds.key), []).append(item)
    kept, errors, conflicts = [], [], {}
    for natural, items in by_key.items():
        if len({json.dumps(r, sort_keys=True, default=str) for r, _, _ in items}) == 1:
            kept.append(items[0])
            continue
        shown = {k: _shown(ds.fields[k], items[0][0][k]) if k in ds.fields else items[0][0][k] for k in ds.key}
        conflicts[natural] = ("|".join(str(v) for v in shown.values()), [row for _, _, row in items])  # (as shown, rows)
        key_desc = ", ".join(f"{k}={v}" for k, v in shown.items())
        errors += [(row, RowError(" + ".join(ds.key), f"{len(items)} rows with different values for the same key", key_desc), raw)
                   for _, raw, row in items]
    return kept, errors, conflicts


def _report_stale(db: Session, cfg: TenantConfig, source_id: str, name: str, ds: DatasetConfig) -> str | None:
    """A file can arrive on time and still be old inside: the export keeps sending the same days. Someone owns that.
    Returns why the data is out of date, or None."""
    if ds.max_data_age_days is None:
        return None
    newest = latest_snapshot(db, cfg.id, ds.into or name)
    if newest is not None and (today(cfg) - newest).days <= ds.max_data_age_days:
        clear_issues(db, cfg, source_id, name, "stale")
        return None
    raise_issue(db, cfg, source_id, name, [
        f"The newest row in {ds.label} is dated {newest.strftime('%d %b %Y') if newest else 'nowhere'}, more than "
        f"{ds.max_data_age_days} days ago, although the file itself arrived on time.",
        "The export has probably stopped picking up new days. Figures from it are marked out of date and no alerts are "
        "raised from them until new rows arrive."], topic="stale", title="Data has stopped moving")
    return f"newest row {newest.strftime('%d %b %Y')}" if newest else "no dated rows"


def _report_signs(db: Session, cfg: TenantConfig, source_id: str, name: str, ds: DatasetConfig, good: list) -> None:
    rule = ds.signs
    if rule is None:
        return
    pos, neg = {c.casefold() for c in rule.positive}, {c.casefold() for c in rule.negative}
    wrong: dict[str, list] = {}
    for r, _, row in good:
        cat, v = str(r.get(rule.by) or "").casefold(), r.get(rule.field)
        if isinstance(v, (int, float)) and ((cat in pos and v < 0) or (cat in neg and v > 0)):
            wrong.setdefault(r.get(rule.by), []).append((row, v))
    if not wrong:
        clear_issues(db, cfg, source_id, name, "signs")
        return
    n = sum(map(len, wrong.values()))
    shown = "; ".join(f"{cat}: {len(rows)} (for example row {rows[0][0]}, {rows[0][1]:,.2f})" for cat, rows in sorted(wrong.items(), key=str))
    raise_issue(db, cfg, source_id, name, [
        f"{n} of {len(good)} rows have a {rule.field} with the opposite sign to the company's convention: {shown}.",
        f"Expected positive: {', '.join(rule.positive) or 'none'}; negative: {', '.join(rule.negative) or 'none'}. "
        "The rows are kept as sent, so totals such as profit may be wrong until the export is corrected."],
        topic="signs", title="Amounts with the wrong sign")


def _report_blanks(db: Session, cfg: TenantConfig, source_id: str, name: str, ds: DatasetConfig, rows_: list[dict]) -> None:
    """Rows whose amount is blank are kept but cannot be added up, so totals built on that field are short by them.
    Say how many, instead of letting a total quietly look complete. Fields with a default (blank means 0) are fine."""
    summed = {m.value for m in cfg.metrics.values() if m.dataset == name and m.agg in ("sum", "avg") and m.value in ds.fields}
    facts = []
    for f in sorted(summed):
        spec = ds.fields[f]
        if spec.type not in ("number", "integer") or spec.default is not None or spec.required:
            continue
        blank = sum(1 for r in rows_ if r.get(f) is None)
        if blank:
            facts.append(f"{blank:,} of {len(rows_):,} rows have no {f}, so every total of {f} leaves them out.")
    if not facts:
        clear_issues(db, cfg, source_id, name, "blank_values")
        return
    raise_issue(db, cfg, source_id, name, facts + [
        "If blank means zero, say so in the company settings (default: 0); otherwise the export needs the values."],
        topic="blank_values", title="Values missing")


def _reject(db: Session, cfg: TenantConfig, source_id: str, name: str, ds: DatasetConfig, summary: str, facts: list[str], **payload):
    events.emit(db, cfg.id, "DATA_REJECTED", f"{ds.label}: {summary}. Previous data kept.", dataset=name, source=source_id, **payload)
    raise_issue(db, cfg, source_id, name, facts + ["The previous data is still being used, and is shown as out of date."])


QUARANTINE_CAP = 5000  # rows kept per run for people to look at; beyond this only the counts are kept


def _last_run(db: Session, tenant_id: str, dataset: str) -> IngestionRun | None:
    return db.execute(select(IngestionRun).where(IngestionRun.tenant_id == tenant_id, IngestionRun.dataset == dataset,
                                                 IngestionRun.status.in_(("LOADED", "UNCHANGED", "REFUSED")))
                      .order_by(IngestionRun.id.desc()).limit(1)).scalars().first()


def _finish_run(run: IngestionRun, status: str, note: str = "", **counts) -> None:
    run.status, run.note, run.finished_at = status, note[:2000], utcnow()
    for k, v in counts.items():
        setattr(run, k, v)


def _quarantine(db: Session, cfg: TenantConfig, name: str, run: IngestionRun, errors: list, snap_day: date | None) -> None:
    """Keep each bad row with its reason, for people to correct or dismiss. The same bad row seen again is one entry;
    a row no longer in the export is marked GONE rather than kept as an open problem."""
    seen = []
    for row_no, err, raw in errors[:QUARANTINE_CAP]:
        rh = _hash([raw, snap_day.isoformat()] if snap_day else raw)
        seen.append({"tenant_id": cfg.id, "dataset": name, "raw_hash": rh, "first_run_id": run.id, "last_run_id": run.id,
                     "row_no": row_no, "rule": err.cause[:120], "reason": str(err)[:1000], "payload": raw, "status": "OPEN",
                     "created_at": utcnow()})
    for i in range(0, len(seen), BATCH):
        chunk = seen[i:i + BATCH]
        ins = (postgresql.insert if is_postgres() else sqlite.insert)(QuarantineRow).values(chunk)
        db.execute(ins.on_conflict_do_update(index_elements=["tenant_id", "dataset", "raw_hash"],
                                             set_={"last_run_id": ins.excluded.last_run_id, "row_no": ins.excluded.row_no}))
    from sqlalchemy import update
    db.execute(update(QuarantineRow).where(QuarantineRow.tenant_id == cfg.id, QuarantineRow.dataset == name,
                                           QuarantineRow.status == "OPEN", QuarantineRow.last_run_id != run.id)
               .values(status="GONE"))
    db.execute(update(QuarantineRow).where(QuarantineRow.tenant_id == cfg.id, QuarantineRow.dataset == name,
                                           QuarantineRow.status == "GONE", QuarantineRow.last_run_id == run.id)
               .values(status="OPEN"))


def _corrections(db: Session, tenant_id: str, name: str) -> dict[str, dict]:
    """Corrections people made to quarantined rows, by the raw row's hash: re-applied whenever the row arrives again."""
    q = select(QuarantineRow.raw_hash, QuarantineRow.correction).where(
        QuarantineRow.tenant_id == tenant_id, QuarantineRow.dataset == name, QuarantineRow.status.in_(("CORRECTED", "CONFIRMED")))
    return {h: c for h, c in db.execute(q).all() if c}


def _write_bronze(db: Session, cfg: TenantConfig, name: str, run: IngestionRun, raws: list[tuple[int, str, dict]], snap_day) -> None:
    batch = [{"tenant_id": cfg.id, "dataset": name, "raw_hash": rh, "run_id": run.id, "row_no": row_no,
              "snap_day": snap_day, "payload": raw, "received_at": run.started_at} for row_no, rh, raw in raws]
    _insert_ignore(db, RawRecord, batch, ["tenant_id", "dataset", "raw_hash"])


def _write_silver(db: Session, cfg: TenantConfig, name: str, ds: DatasetConfig, run: IngestionRun, items: list, now) -> tuple[int, int, int, set]:
    """Write only rows that are new or whose content changed. Returns (new, changed, unchanged, affected days)."""
    keys = [it["key"] for it in items]
    existing = {k: (h, d) for k, h, d in db.execute(
        select(Record.key, Record.row_hash, Record.occurred_on).where(
            Record.tenant_id == cfg.id, Record.dataset == name, Record.key.in_(keys))).all()}
    write, days, new, changed = [], set(), 0, 0
    for it in items:
        old = existing.get(it["key"])
        if old is not None and old[0] == it["row_hash"]:
            continue
        if old is None:
            new += 1
        else:
            changed += 1
            days.add(old[1])
        days.add(it["occurred_on"])
        write.append(it)
    _upsert(db, write)
    return new, changed, len(items) - new - changed, days


def _sync_dataset(db: Session, cfg: TenantConfig, source_id: str, name: str, ds: DatasetConfig, snap_day: date,
                  fx: FxRates | None = None) -> dict:
    """Read one dataset. Returns {written, rejected, new, problem}; problem is set when the file was refused.

    Every read is an ingestion run. Raw rows land in Bronze unchanged; rows that fail hard checks go to quarantine
    (rules never see them); valid rows are written to Silver only when new or changed, and the days they touch are
    marked for the metric rollups. An export identical to the last one read is recognised by its fingerprint and not
    parsed again."""
    src, tz = cfg.sources[source_id], ZoneInfo(cfg.timezone)
    if ds.optional and src.type in _SUFFIXES:
        try:
            _files(src, ds)
        except SourceError:
            return {"written": 0, "rejected": 0, "new": None, "problem": "not provided yet"}
    silver = ds.into or name  # a feed's rows live with the dataset they join, under keys of their own
    changed_at = _file_changed_at(src, ds)
    run = IngestionRun(tenant_id=cfg.id, source_id=source_id, dataset=name, started_at=utcnow(),
                       snap_day=snap_day if ds.mode == "snapshot" else None)
    db.add(run)
    db.flush()
    if changed_at is not None and utcnow() - changed_at > timedelta(minutes=ds.max_age_minutes):
        # read on time but never rewritten: the export behind it has stopped, so today's figures cannot come from it
        local = changed_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).strftime("%d %b %Y %H:%M")
        _reject(db, cfg, source_id, name, ds, f"file not updated since {local}",
                [f"The {ds.label} file has not changed since {local}, longer than the {ds.max_age_minutes} minutes allowed.",
                 "The export that writes it has probably stopped, so its figures are not used as today's."], stale_since=local)
        _finish_run(run, "REFUSED", f"file not updated since {local}")
        return {"written": 0, "rejected": 0, "new": None, "problem": f"file not updated since {local}"}
    files = _file_fingerprints(src, ds)
    if files is not None:
        run.files = files
        settings_hash = _hash([ds.model_dump(mode="json"), cfg.currency, cfg.date_order, cfg.timezone,
                               cfg.fx.model_dump(mode="json") if cfg.fx else None])
        run.fingerprint = _hash([[f["sha256"] for f in files], settings_hash, snap_day.isoformat() if ds.mode == "snapshot" else None])[:64]
        last = _last_run(db, cfg.id, name)
        if (last is not None and last.fingerprint == run.fingerprint and not last.rows_future
                and not (ds.money and last.note.startswith("fx_pending"))):
            if last.status == "REFUSED":
                _finish_run(run, "UNCHANGED", last.note)
                return {"written": 0, "rejected": last.rows_quarantined, "new": None, "problem": last.note or "refused"}
            old = _report_stale(db, cfg, source_id, name, ds)
            _finish_run(run, "UNCHANGED", "same file as run %d" % last.id, rows_in=last.rows_in, rows_valid=last.rows_valid,
                        rows_unchanged=last.rows_valid, rows_quarantined=last.rows_quarantined)
            return {"written": last.rows_valid, "rejected": 0, "new": 0 if ds.mode == "upsert" else None, "problem": None,
                    "old": old, "unchanged": True}
    since = None
    if ds.incremental:
        since = db.execute(select(IngestionRun.watermark).where(
            IngestionRun.tenant_id == cfg.id, IngestionRun.dataset == name, IngestionRun.status == "LOADED",
            IngestionRun.watermark.isnot(None)).order_by(IngestionRun.id.desc()).limit(1)).scalar()
    rows_in = iter(CONNECTORS[src.type](src, ds, since))
    first = next(rows_in, None)
    if first is None and (src.type in _SUFFIXES or ds.mode == "snapshot"):
        # a header with no rows is an export that broke, not a day when nothing happened
        _reject(db, cfg, source_id, name, ds, "batch rejected, the file has no rows",
                [f"The latest {ds.label} file has no rows, only a header (or nothing at all)."], empty=True)
        _finish_run(run, "REFUSED", "no rows")
        return {"written": 0, "rejected": 0, "new": None, "problem": "no rows"}
    mapping, renamed, unknown = resolve_columns(ds, list(first)) if first is not None else ({}, [], [])
    if first is not None:
        run.columns = [str(c) for c in first][:200]
        run.unknown_columns = unknown[:200]
    if first is not None and (missing := _missing_columns(ds, first, mapping)):
        cols = ", ".join(f"'{c}'" for c in missing)
        facts = [f"The latest {ds.label} file has no column named {cols}, so none of its rows could be read.",
                 f"Columns in the file: {', '.join(repr(str(c)) for c in list(first)[:30])}."]
        if len(first) == 1 and (sep := next((c for c in ";\t|" if c in str(next(iter(first)))), None)):
            facts.append(f"The columns look separated by {'a tab' if sep == chr(9) else repr(sep)} instead of "
                         f"{repr(src.delimiter)}: the export's separator setting has changed.")
        _reject(db, cfg, source_id, name, ds, f"batch rejected, the file has no column {cols}", facts, missing_columns=missing)
        _finish_run(run, "REFUSED", f"missing column {cols}")
        return {"written": 0, "rejected": 0, "new": None, "problem": f"missing column {cols}"}
    fixes = _corrections(db, cfg.id, name)
    snap = snap_day if ds.mode == "snapshot" else None
    good, errors, raws, future = [], [], [], 0
    for i, raw in enumerate(itertools.chain([first] if first is not None else [], rows_in)):
        row_no, raw_row = i + 2, _jsonable(raw)
        rh = _hash([raw_row, snap.isoformat()] if snap else raw_row)
        raws.append((row_no, rh, raw_row))
        source = {**raw, **fixes[rh]} if rh in fixes else raw
        try:
            r = normalise(ds, source, tz, cfg.date_order, snap_day, cfg.currency, mapping)
            flags = run_checks(ds, r, snap_day)
            if ds.money:
                flags += convert_money(ds, r, fx, r.get(ds.date_field) if ds.date_field else snap_day.isoformat())
            if rh in fixes:
                flags.append("corrected")
            good.append((r, raw_row, row_no, rh, flags))
        except RowError as e:
            future += e.cause.endswith("date after today")
            errors.append((row_no, e, raw_row))
    for j in range(0, len(raws), BATCH):
        _write_bronze(db, cfg, name, run, raws[j:j + BATCH], snap)
    run.rows_in, run.rows_future = len(raws), future
    if ds.incremental:
        # The next pull resumes from when this one STARTED, not from the newest row: rows that changed while it ran, or
        # that reached the source late, are still picked up. A failed pull rolls back, so its watermark is never kept.
        run.watermark = run.started_at.isoformat(timespec="seconds") + "Z"
    del raws
    _canonical_spellings(ds, [g[0] for g in good])
    total = len(good) + len(errors)
    kept3 = [(g[0], g[1], g[2]) for g in good]
    meta = {g[2]: (g[3], g[4]) for g in good}
    kept3, dupes, conflicts = _drop_conflicting_keys(ds, kept3)
    errors = sorted(errors + dupes, key=lambda x: x[0])
    causes = _causes(errors)
    run.rows_quarantined = len(errors)
    _quarantine(db, cfg, name, run, errors, snap)
    if total and len(errors) / total > ds.max_reject_ratio:
        problem = f"{len(errors)} of {total} rows invalid"
        _reject(db, cfg, source_id, name, ds, f"batch rejected, {len(errors)} of {total} rows invalid (limit {ds.max_reject_ratio:.0%})",
                [f"{len(errors)} of {total} rows in the latest {ds.label} file could not be read, so the whole file was refused "
                 f"(more than {ds.max_reject_ratio:.0%} were invalid)."] + [f"Most common problem: {c}" for c in causes],
                invalid=len(errors), total=total, examples=causes)
        _finish_run(run, "REFUSED", problem)
        return {"written": 0, "rejected": len(errors), "new": None, "problem": problem}
    now = utcnow()
    before = _count(db, cfg.id, silver)
    if ds.mode == "snapshot":  # a second export the same day replaces the first: a row it no longer has is gone, not kept
        db.execute(delete(Record).where(Record.tenant_id == cfg.id, Record.dataset == name, Record.occurred_on == snap_day))
    batch, new_n, changed_n, same_n, days = [], 0, 0, 0, set()
    fx_missing = False
    for r, raw_row, row_no in kept3:
        rh, flags = meta[row_no]
        fx_missing = fx_missing or any(f.startswith("fx_rate_missing") for f in flags)
        natural = "|".join(str(r[k]) for k in ds.key)
        if ds.mode == "snapshot":
            key, occurred = f"{natural}|{snap_day.isoformat()}", snap_day
        else:
            key = f"{name}::{natural}" if ds.into else natural
            occurred = date.fromisoformat(r[ds.date_field]) if ds.date_field and r.get(ds.date_field) else None
        batch.append({"tenant_id": cfg.id, "dataset": silver, "key": key, "occurred_on": occurred, "data": r, "raw": raw_row,
                      "synced_at": now, "row_hash": _hash(r), "raw_hash": rh, "run_id": run.id, "dq_flags": flags or None})
        if len(batch) >= BATCH:
            if ds.mode == "snapshot":
                _upsert(db, batch)
                new_n += len(batch)
            else:
                n, c, u, d = _write_silver(db, cfg, silver, ds, run, batch, now)
                new_n, changed_n, same_n = new_n + n, changed_n + c, same_n + u
                days |= d
            batch = []
    if ds.mode == "snapshot":
        _upsert(db, batch)
        new_n += len(batch)
    else:
        n, c, u, d = _write_silver(db, cfg, silver, ds, run, batch, now)
        new_n, changed_n, same_n = new_n + n, changed_n + c, same_n + u
        days |= d
    if ds.mode == "snapshot":
        _prune_snapshots(db, cfg.id, name, snap_day - timedelta(days=ds.keep_snapshot_days))
    elif ds.date_field:
        mark_dirty(db, cfg.id, silver, days)
    dated = sorted(d for d in days if d)
    _finish_run(run, "LOADED", "fx_pending: some amounts have no exchange rate yet" if fx_missing else "",
                rows_valid=len(kept3), rows_flagged=sum(1 for _, _, n in kept3 if meta[n][1]), rows_new=new_n, rows_changed=changed_n, rows_unchanged=same_n,
                min_date=dated[0] if dated else None, max_date=dated[-1] if dated else None)
    clear_issues(db, cfg, source_id, name)
    if conflicts:
        shown = list(conflicts.values())[:5]
        raise_issue(db, cfg, source_id, name, [
            f"{len(conflicts):,} {' + '.join(ds.key)} values appear on more than one row of the latest {ds.label} file, with different "
            f"values, so the platform cannot tell which row is right. All {sum(len(rows) for _, rows in conflicts.values()):,} of those rows were left out.",
            "For example: " + "; ".join(f"{k} (rows {', '.join(map(str, rows[:4]))})" for k, rows in shown) + ".",
            "Their figures are shown as unknown until the file has one row per key. If several rows per key are expected "
            "(for example one per location), the key in the company settings needs that column too."],
            topic="duplicate_keys", title="Rows that contradict each other")
    else:
        clear_issues(db, cfg, source_id, name, "duplicate_keys")
    invalid = [e for e in errors if not e[1].cause.endswith("rows with different values for the same key")]
    if invalid:
        raise_issue(db, cfg, source_id, name, [
            f"{len(invalid):,} of {total:,} rows in the latest {ds.label} file failed a check and were set aside (quarantined); "
            "they are not in any figure until they are corrected."] + [f"Most common problem: {c}" for c in _causes(invalid)] + [
            "Each row and its reason is listed under Data → Quarantine, where it can be corrected or dismissed."],
            topic="invalid_rows", title="Rows set aside")
    else:
        clear_issues(db, cfg, source_id, name, "invalid_rows")
    _report_schema(db, cfg, source_id, name, ds, renamed, unknown)
    _report_quality_jump(db, cfg, source_id, name, ds, run, len(errors), total)
    old = _report_stale(db, cfg, source_id, name, ds)
    _report_signs(db, cfg, source_id, name, ds, kept3)
    _report_blanks(db, cfg, source_id, name, ds, [r for r, _, _ in kept3])
    if errors:
        events.emit(db, cfg.id, "DATA_REJECTED", f"{ds.label}: {len(errors)} invalid rows skipped of {total}",
                    dataset=name, source=source_id, invalid=len(errors), total=total, examples=causes)
    # snapshots replace the whole picture daily; only upserts have "new" rows
    return {"written": len(kept3), "rejected": len(errors), "new": _count(db, cfg.id, silver) - before if ds.mode == "upsert" else None,
            "problem": None, "old": old}


def _report_quality_jump(db: Session, cfg: TenantConfig, source_id: str, name: str, ds: DatasetConfig, run: IngestionRun,
                         bad: int, total: int) -> None:
    """A feed still under its refusal limit, but suddenly twice as dirty as its last two weeks, has changed somehow."""
    if not total:
        return
    since = utcnow() - timedelta(days=14)
    past = db.execute(select(IngestionRun.rows_quarantined, IngestionRun.rows_in).where(
        IngestionRun.tenant_id == cfg.id, IngestionRun.dataset == name, IngestionRun.status == "LOADED",
        IngestionRun.id != run.id, IngestionRun.started_at >= since)).all()
    seen = sum(n for _, n in past)
    rate, usual = bad / total, sum(q for q, _ in past) / seen if seen else None
    if usual is None or rate < 0.01 or rate < 2 * usual:
        clear_issues(db, cfg, source_id, name, "quality_jump")
        return
    raise_issue(db, cfg, source_id, name, [
        f"{rate:.1%} of the rows in the latest {ds.label} were set aside; over the past two weeks it was {usual:.1%}.",
        "The export may have changed. Figures still use the rows that passed, but check it before relying on them."],
        topic="quality_jump", title="Many more bad rows than usual")


def _report_schema(db: Session, cfg: TenantConfig, source_id: str, name: str, ds: DatasetConfig, renamed: list[str],
                   unknown: list[str]) -> None:
    """A renamed column that was read by its alias, or a column the export has started sending, is worth a look but never
    stops the data: the rows are read as before. Only a missing required column halts a dataset."""
    prev = db.execute(select(IngestionRun.unknown_columns).where(
        IngestionRun.tenant_id == cfg.id, IngestionRun.dataset == name, IngestionRun.status == "LOADED")
        .order_by(IngestionRun.id.desc()).offset(1).limit(1)).scalar()
    new_cols = [c for c in unknown if prev is not None and c not in prev]
    if not renamed and not new_cols:
        clear_issues(db, cfg, source_id, name, "schema")
        return
    facts = []
    if renamed:
        facts.append(f"Columns read under another name: {'; '.join(renamed[:10])}.")
    if new_cols:
        facts.append(f"New columns in the export, not read: {', '.join(repr(c) for c in new_cols[:20])}.")
    facts.append("The rows were read as usual. If a new column carries something the figures need, add it to the dataset; "
                 "if a rename is permanent, update the column name in the company settings.")
    events.emit(db, cfg.id, "SCHEMA_CHANGED", f"{ds.label}: export columns changed", dataset=name, renamed=renamed[:10],
                new_columns=new_cols[:20])
    raise_issue(db, cfg, source_id, name, facts, topic="schema", title="Export columns changed")


def sync_source(db: Session, cfg: TenantConfig, source_id: str) -> dict:
    """Pull every dataset bound to a source. Returns {dataset: rows_written}.

    Each dataset is read on its own: one missing or refused file makes only that dataset stale. The source as a whole
    fails only when none of its datasets could be read."""
    src = cfg.sources[source_id]
    state = db.get(SourceState, (cfg.id, source_id)) or SourceState(tenant_id=cfg.id, source_id=source_id, status="NEVER",
                                                                      error="", rows=0, rejected=0, consecutive_failures=0)
    db.add(state)
    state.last_attempt = utcnow()
    written, rejected_total, results, new_rows = 0, 0, {}, {}
    failed: dict[str, str] = {}  # dataset → why it could not be used this time
    old: dict[str, str] = {}  # dataset → read fine, but its newest row is too old to count as current
    unreadable: dict[str, Exception] = {}
    snap_day = today(cfg)
    names = [n for n, ds in cfg.datasets.items() if ds.source == source_id]
    if cfg.fx and cfg.fx.dataset in names:  # rates first, so amounts in the same source convert with today's rates
        names.remove(cfg.fx.dataset)
        names.insert(0, cfg.fx.dataset)
    fx = None
    try:
        for name in names:
            try:
                with db.begin_nested():  # all of a file or none of it: a failure halfway leaves the previous data intact
                    if cfg.datasets[name].money and fx is None:
                        fx = FxRates(db, cfg)
                    r = _sync_dataset(db, cfg, source_id, name, cfg.datasets[name], snap_day, fx)
            except Exception as e:  # noqa: BLE001 — one unreadable file must not take its neighbours down
                unreadable[name] = e
                failed[name], results[name] = _safe_error(e), 0
                continue
            results[name] = r["written"]
            written += r["written"]
            rejected_total += r["rejected"]
            if r["new"] is not None:
                new_rows[name] = r["new"]
            if r["problem"]:
                failed[name] = r["problem"]
            elif r.get("old"):
                old[name] = r["old"]
        if names and len(unreadable) == len(names):
            raise next(iter(unreadable.values()))
        for name, e in unreadable.items():
            ds = cfg.datasets[name]
            events.emit(db, cfg.id, "DATA_SOURCE_FAILURE", f"{ds.label} could not be read: {failed[name]}. Its data is now treated as stale.",
                        source=source_id, dataset=name, error=failed[name])
            raise_issue(db, cfg, source_id, name, [f"The {ds.label} file could not be read: {failed[name]}.",
                                                    "Figures that depend on it are marked out of date until it works again."])
        from . import gold
        try:
            with db.begin_nested():  # a rollup failure leaves its days pending; figures then come from the rows themselves
                gold.refresh(db, cfg)
        except Exception as e:  # noqa: BLE001
            events.emit(db, cfg.id, "METRICS_PENDING", f"Daily metric rollups could not be updated: {_safe_error(e)}", source=source_id)
        state.status, state.last_success = "OK", utcnow()
        state.error = "; ".join(f"{cfg.datasets[n].label}: {why}" for n, why in failed.items())[:2000]
        state.failed_datasets = sorted(failed)
        state.rows, state.rejected, state.consecutive_failures = written, rejected_total, 0
        clear_issues(db, cfg, source_id, None)
        parts = []
        if failed:
            parts.append(f"{len(failed)} of {len(names)} files could not be used ({', '.join(cfg.datasets[n].label for n in failed)})")
        if old:
            parts.append(f"{len(old)} out of date ({', '.join(f'{cfg.datasets[n].label}: {why}' for n, why in old.items())})")
        tail = " · ".join(parts) or "CURRENT"
        events.emit(db, cfg.id, "DATA_SYNC", f"{src.label or source_id} synced · {written:,} rows · {tail}",
                    source=source_id, datasets=results, new_rows=new_rows, failed=failed, area=_area_for_source(cfg, source_id))
    except Exception as e:  # connector failures must never crash the worker
        state.status, state.error = "FAILED", _safe_error(e)
        state.consecutive_failures += 1
        events.emit(db, cfg.id, "DATA_SOURCE_FAILURE",
                    f"{src.label or source_id} sync failed ({state.consecutive_failures}×): {state.error}. Its data is now treated as stale.",
                    source=source_id, error=state.error, failures=state.consecutive_failures)
        if state.consecutive_failures == 2:  # once is noise; twice in a row is worth interrupting someone
            from . import notify
            notify.send(db, cfg, kind="source_failure", severity="HIGH", title=f"Data source failing · {src.label or source_id}",
                        verified=f"{src.label or source_id} failed to sync twice in a row; its data is now treated as stale.")
        if state.consecutive_failures >= 2:
            raise_issue(db, cfg, source_id, None,
                        [f"{src.label or source_id} could not be read {state.consecutive_failures} times in a row.", f"Last error: {state.error}",
                         "Figures that depend on it are marked out of date until it works again."])
    return results


# ---------------------------------------------------------------- data problems become owned tasks (Lock 15)

def _issue_key(source_id: str, dataset: str | None, topic: str | None = None) -> str:
    return f"data:{source_id}:{dataset or '*'}" + (f":{topic}" if topic else "")


def _open_issue(db: Session, cfg: TenantConfig, key: str):
    from .models import WorkItem
    return db.execute(select(WorkItem).where(WorkItem.tenant_id == cfg.id, WorkItem.type == "DATA_ISSUE", WorkItem.dedupe_key == key,
                                             WorkItem.status == "NEEDS_HUMAN_REVIEW")).scalars().first()


def steward(cfg: TenantConfig, source_id: str) -> str:
    """The AI employee whose area relies on this source keeps its data problems on its board."""
    area = _area_for_source(cfg, source_id)
    return next((k for k, e in cfg.employees.items() if e.area == area and not e.answers_questions), cfg.question_employee())


def raise_issue(db: Session, cfg: TenantConfig, source_id: str, dataset: str | None, facts: list[str], topic: str | None = None,
                title: str = "Fix the data feed") -> None:
    """One open task per broken feed (or refused file, or gap a rule found); repeats update it rather than piling up."""
    from . import work
    src = cfg.sources[source_id]
    label = cfg.datasets[dataset].label if dataset else (src.label or source_id)
    who = src.owner or "the person responsible for this data (not yet named in the company settings)"
    finding = {"outcome": "DATA_STALE", "headline": f"{label} needs fixing", "evidence_quality": "DATA_STALE", "ai": False,
               "statements": [{"kind": "FACT", "text": f, "refs": []} for f in facts],
               "quality_basis": ["Reported by the data connection itself"], "impact": "", "recommendation": None,
               "unknowns": [], "owner": who}
    key = _issue_key(source_id, dataset, topic)
    item = _open_issue(db, cfg, key)
    if item is None:
        item = work.create(db, cfg, employee=steward(cfg, source_id), type_="DATA_ISSUE", title=f"{title} · {label}",
                           origin="data", priority="HIGH", subject=label, dedupe_key=key, status="NEEDS_HUMAN_REVIEW",
                           context={"source": source_id, "dataset": dataset}, next_step=f"Waiting for {who} to fix it",
                           msg=f"Data problem logged · {label} · owner: {who}")
    item.finding = finding
    item.updated_at = utcnow()


def clear_issues(db: Session, cfg: TenantConfig, source_id: str, dataset: str | None, topic: str | None = None) -> None:
    """Close the matching data-problem task once the data comes through cleanly again."""
    from . import work
    item = _open_issue(db, cfg, _issue_key(source_id, dataset, topic))
    if item is not None:
        work.transition(db, cfg, item, "COMPLETED", "Fixed · the data came through cleanly", outcome="RESOLVED")


def _count(db: Session, tenant_id: str, dataset: str) -> int:
    return db.execute(select(func.count()).select_from(Record).where(Record.tenant_id == tenant_id, Record.dataset == dataset)).scalar()


def _area_for_source(cfg: TenantConfig, source_id: str) -> str | None:
    """The world pulses the area whose tools read this source's datasets."""
    dsets = {n for n, d in cfg.datasets.items() if d.source == source_id}
    for t in cfg.tools.values():
        if t.dataset in dsets or any(cfg.metrics[m].dataset in dsets for m in t.metrics if m in cfg.metrics):
            return t.area
    return None


def sources_due(db: Session, cfg: TenantConfig) -> list[str]:
    from .health import paused_set
    now = utcnow()
    due = []
    paused = paused_set(db, cfg.id, "source")
    for sid, src in cfg.sources.items():
        if src.enabled_if and not os.environ.get(src.enabled_if):
            continue  # credentials not provided yet
        if sid in paused:  # a paused feed is not read; its data ages into "out of date" as it should
            continue
        st = db.get(SourceState, (cfg.id, sid))
        if st is None or st.last_attempt is None:
            due.append(sid)
            continue
        wait = src.schedule_minutes * (2 ** min(st.consecutive_failures, 4) if st.status == "FAILED" else 1)
        if now - st.last_attempt >= timedelta(minutes=min(wait, 24 * 60)):
            due.append(sid)
    return due


def freshness(db: Session, cfg: TenantConfig, dataset: str) -> tuple[str, str]:
    """(CURRENT | STALE | NEVER_SYNCED, human-readable last sync). Stale data may be shown but never treated as current."""
    ds = cfg.datasets[dataset]
    st = db.get(SourceState, (cfg.id, ds.source))
    for name, feed in cfg.datasets.items():  # a feed that has worked and now fails makes the joined figures out of date
        if feed.into == dataset:
            state, label = freshness(db, cfg, name)
            if state == "STALE":
                return "STALE", f"{feed.label}: {label}"
    if st is None or st.last_success is None:
        return "NEVER_SYNCED", "never"
    age = utcnow() - st.last_success
    local = st.last_success.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(cfg.timezone))
    label = local.strftime("%d %b %H:%M")
    if st.status == "FAILED" or dataset in (st.failed_datasets or []) or age > timedelta(minutes=ds.max_age_minutes):
        return "STALE", label
    if ds.max_data_age_days is not None:  # read on time, but is the data inside it still moving?
        newest = latest_snapshot(db, cfg.id, dataset)
        if newest is None or (today(cfg) - newest).days > ds.max_data_age_days:
            return "STALE", f"{label} · newest record {newest.strftime('%d %b %Y') if newest else 'none'}"
    return "CURRENT", label


def latest_snapshot(db: Session, tenant_id: str, dataset: str):
    return db.execute(select(func.max(Record.occurred_on)).where(Record.tenant_id == tenant_id, Record.dataset == dataset)).scalar()


def rows(db: Session, cfg: TenantConfig, dataset: str, since: date | None = None, until: date | None = None,
         with_ids: bool = False) -> list:
    """Current rows of a dataset (latest snapshot for snapshot datasets). with_ids gives (record id, row) pairs."""
    ds = cfg.datasets[dataset]
    q = select(Record.id, Record.data).where(Record.tenant_id == cfg.id, Record.dataset == dataset)
    if ds.mode == "snapshot":
        snap = latest_snapshot(db, cfg.id, dataset)
        if snap is None:
            return []
        q = q.where(Record.occurred_on == snap)
    else:
        if since is not None:
            q = q.where(Record.occurred_on >= since)
        if until is not None:
            q = q.where(Record.occurred_on <= until)
    out = db.execute(q).all()
    return [(i, d) for i, d in out] if with_ids else [d for _, d in out]
