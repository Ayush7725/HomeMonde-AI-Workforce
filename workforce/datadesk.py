"""What people do with data: correct or dismiss quarantined rows, confirm figures read from documents, upload files,
and what operators do with it: replay Bronze through current cleaning rules, archive old raw rows, delete a company.

A correction or confirmation goes through the same validation as any other row, so a person cannot put a bad value
into the figures either, and each one is recorded in the audit log."""
import gzip
import json
import os
import re
import tempfile
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import data, documents, events, gold
from .db import Base, utcnow
from .models import IngestionRun, QuarantineRow, RawRecord, Record, SourceState, Tenant, User
from .settings import get_settings
from .tenancy import DatasetConfig, TenantConfig, resolve_env

MAX_UPLOAD = 200 * 1024 * 1024


class DeskError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def visible_datasets(cfg: TenantConfig, areas: set[str] | None) -> list[str]:
    """Datasets a user may work with: owners all; managers those read by a tool of an area they cover."""
    if areas is None:
        return list(cfg.datasets)
    out = set()
    for t in cfg.tools.values():
        if t.area in areas:
            if t.dataset:
                out.add(t.dataset)
            out |= {cfg.metrics[m].dataset for m in t.metrics if m in cfg.metrics and cfg.metrics[m].dataset}
    return [d for d in cfg.datasets if d in out]


def _masked(ds: DatasetConfig, payload: dict) -> dict:
    """Personal data stays out of screens: sensitive columns are shown masked."""
    hidden = set()
    for name, spec in ds.fields.items():
        if spec.sensitive:
            hidden |= {spec.column or name, *spec.aliases}
    return {k: ("•••" if k in hidden and v not in (None, "") else v) for k, v in payload.items()}


def quarantine_json(cfg: TenantConfig, q: QuarantineRow) -> dict:
    ds = cfg.datasets[q.dataset]
    return {"id": q.id, "dataset": q.dataset, "label": ds.label, "rule": q.rule, "reason": q.reason, "row": q.row_no,
            "status": q.status, "values": _masked(ds, q.payload), "correction": q.correction, "file": q.source_file,
            "page": q.page, "at": q.created_at.isoformat(timespec="seconds"),
            "fields": [spec.column or name for name, spec in ds.fields.items() if not spec.sensitive]}


def summary(db: Session, cfg: TenantConfig, names: list[str]) -> list[dict]:
    """Per dataset: last read, rows, set-aside rows and trend, for the data screen and the pipeline dashboard."""
    open_counts = dict(db.execute(select(QuarantineRow.dataset, func.count()).where(
        QuarantineRow.tenant_id == cfg.id, QuarantineRow.status.in_(("OPEN", "PENDING_CONFIRMATION")))
        .group_by(QuarantineRow.dataset)).all())
    out = []
    for name in names:
        ds = cfg.datasets[name]
        runs = db.execute(select(IngestionRun).where(IngestionRun.tenant_id == cfg.id, IngestionRun.dataset == name)
                          .order_by(IngestionRun.id.desc()).limit(50)).scalars().all()
        last = runs[0] if runs else None
        good = next((r for r in runs if r.status in ("LOADED", "UNCHANGED")), None)
        week = utcnow() - timedelta(days=7)
        recent = [r for r in runs if r.status == "LOADED" and r.started_at >= week and r.rows_in]
        rate = sum(r.rows_quarantined for r in recent) / sum(r.rows_in for r in recent) if recent else None
        state, label = data.freshness(db, cfg, name)
        out.append({"dataset": name, "label": ds.label, "source": ds.source, "owner": cfg.sources[ds.source].owner,
                    "uploadable": cfg.sources[ds.source].type in ("csv", "excel"), "documents": cfg.sources[ds.source].type == "documents",
                    "freshness": state, "as_of": label,
                    "last_status": last.status if last else "NEVER", "last_note": last.note if last else "",
                    "last_good_rows": good.rows_valid if good else 0, "open_rows": open_counts.get(name, 0),
                    "quarantine_rate_7d": round(rate, 4) if rate is not None else None})
    return out


def runs(db: Session, cfg: TenantConfig, dataset: str, limit: int = 30) -> list[dict]:
    rows = db.execute(select(IngestionRun).where(IngestionRun.tenant_id == cfg.id, IngestionRun.dataset == dataset)
                      .order_by(IngestionRun.id.desc()).limit(limit)).scalars().all()
    return [{"id": r.id, "status": r.status, "at": r.started_at.isoformat(timespec="seconds"), "note": r.note,
             "files": [{"name": f["name"], "sha256": f["sha256"][:12], "bytes": f["bytes"]} for f in (r.files or [])],
             "rows_in": r.rows_in, "valid": r.rows_valid, "new": r.rows_new, "changed": r.rows_changed, "unchanged": r.rows_unchanged,
             "set_aside": r.rows_quarantined, "unknown_columns": r.unknown_columns or []} for r in rows]


def lineage(db: Session, cfg: TenantConfig, item) -> list[dict]:
    """For each dataset behind an alert, the export that was current when it was raised."""
    from .rules import rule_datasets
    rule = next((r for r in cfg.rules if r.id == item.rule_id), None)
    if rule is None:
        return []
    out = []
    for name in sorted(rule_datasets(cfg, rule)):
        run = db.execute(select(IngestionRun).where(
            IngestionRun.tenant_id == cfg.id, IngestionRun.dataset == name, IngestionRun.status.in_(("LOADED", "UNCHANGED")),
            IngestionRun.started_at <= item.created_at).order_by(IngestionRun.id.desc()).limit(1)).scalars().first()
        out.append({"dataset": name, "label": cfg.datasets[name].label, "run": run.id if run else None,
                    "read_at": run.started_at.isoformat(timespec="seconds") if run else None,
                    "files": run.files if run else None, "rows": run.rows_valid if run else None,
                    "set_aside": run.rows_quarantined if run else None})
    return out


def _write_row(db: Session, cfg: TenantConfig, name: str, ds: DatasetConfig, q: QuarantineRow, values: dict, flag: str, run_id: int) -> None:
    source = {**q.payload, **values}
    today = data.today(cfg)
    mapping = data.resolve_columns(ds, list(source))[0]
    try:
        r = data.normalise(ds, source, ZoneInfo(cfg.timezone), cfg.date_order, today, cfg.currency, mapping)
        flags = data.run_checks(ds, r, today)
    except data.RowError as e:
        raise DeskError(f"That still fails a check: {e}") from None
    if ds.money:
        day = r.get(ds.date_field) if ds.date_field else today.isoformat()
        flags += data.convert_money(ds, r, data.FxRates(db, cfg), day)
    natural = "|".join(str(r[k]) for k in ds.key)
    occurred = date.fromisoformat(r[ds.date_field]) if ds.date_field and r.get(ds.date_field) else None
    if ds.mode == "snapshot":
        occurred = data.latest_snapshot(db, cfg.id, name) or today
        natural = f"{natural}|{occurred.isoformat()}"
    existing = db.execute(select(Record.occurred_on).where(Record.tenant_id == cfg.id, Record.dataset == name, Record.key == natural)).first()
    data._upsert(db, [{"tenant_id": cfg.id, "dataset": name, "key": natural, "occurred_on": occurred, "data": r, "raw": source,
                       "synced_at": utcnow(), "row_hash": data._hash(r), "raw_hash": q.raw_hash, "run_id": run_id,
                       "dq_flags": flags + [flag]}])
    if ds.mode != "snapshot" and ds.date_field:
        data.mark_dirty(db, cfg.id, name, [occurred, existing[0] if existing else None])
        gold.refresh(db, cfg)


def _pending(db: Session, cfg: TenantConfig, qid: int, datasets: list[str]) -> QuarantineRow:
    q = db.get(QuarantineRow, qid)
    if q is None or q.tenant_id != cfg.id or q.dataset not in datasets:
        raise DeskError("That row was not found", 404)
    return q


def correct(db: Session, cfg: TenantConfig, qid: int, user: User, values: dict, datasets: list[str]) -> QuarantineRow:
    """Correct a set-aside row, or confirm (and optionally correct) a figure read from a document. The correction is kept
    separately from the raw row, which is never changed, and is applied again if the same row arrives again."""
    q = _pending(db, cfg, qid, datasets)
    if q.status not in ("OPEN", "GONE", "PENDING_CONFIRMATION"):
        raise DeskError("This row has already been dealt with", 409)
    ds = cfg.datasets[q.dataset]
    known = {c for name, spec in ds.fields.items() for c in (spec.column or name, *spec.aliases)} | set(q.payload)
    clean = {str(k): v for k, v in (values or {}).items() if str(k) in known}
    document = q.status == "PENDING_CONFIRMATION"
    _write_row(db, cfg, q.dataset, ds, q, clean, "confirmed" if document else "corrected", q.last_run_id)
    q.status, q.correction, q.resolved_by, q.resolved_at = ("CONFIRMED" if document else "CORRECTED"), clean or {"_": "as read"}, user.id, utcnow()
    verb = "confirmed" if document else "corrected"
    events.emit(db, cfg.id, "DATA_CORRECTED", f"{user.name} {verb} a row of {ds.label}", actor=f"user:{user.id}", dataset=q.dataset,
                quarantine=q.id, columns=sorted(clean))
    _clear_if_empty(db, cfg, q.dataset)
    return q


def dismiss(db: Session, cfg: TenantConfig, qid: int, user: User, reason: str, datasets: list[str]) -> QuarantineRow:
    q = _pending(db, cfg, qid, datasets)
    if q.status not in ("OPEN", "GONE", "PENDING_CONFIRMATION"):
        raise DeskError("This row has already been dealt with", 409)
    if not (reason or "").strip():
        raise DeskError("Say why this row is being dismissed")
    q.status, q.correction, q.resolved_by, q.resolved_at = "DISMISSED", {"_reason": reason.strip()[:500]}, user.id, utcnow()
    events.emit(db, cfg.id, "DATA_DISMISSED", f"{user.name} dismissed a row of {cfg.datasets[q.dataset].label}: {reason.strip()[:200]}",
                actor=f"user:{user.id}", dataset=q.dataset, quarantine=q.id)
    _clear_if_empty(db, cfg, q.dataset)
    return q


def _clear_if_empty(db: Session, cfg: TenantConfig, name: str) -> None:
    left = db.execute(select(func.count()).select_from(QuarantineRow).where(
        QuarantineRow.tenant_id == cfg.id, QuarantineRow.dataset == name, QuarantineRow.status == "OPEN",
        ~QuarantineRow.rule.contains("same key"))).scalar()
    if not left:
        data.clear_issues(db, cfg, cfg.datasets[name].source, name, "invalid_rows")


# ---------------------------------------------------------------- upload

def upload(db: Session, cfg: TenantConfig, dataset: str, filename: str, body, user: User) -> dict:
    """Place an uploaded file where its dataset reads from and ask the worker to read it now. Written to a temporary
    name and renamed, so a half-written file is never read. `body` is an iterable of byte chunks."""
    ds = cfg.datasets.get(dataset)
    if ds is None:
        raise DeskError("Unknown dataset", 404)
    src = cfg.sources[ds.source]
    if src.type not in ("csv", "excel"):
        raise DeskError("This data does not come from files")
    name = Path(filename or "").name
    pattern = ds.extract
    from fnmatch import fnmatch
    wanted = pattern if not any(c in pattern for c in "*?[") else None
    if wanted is None and not fnmatch(name, pattern):
        raise DeskError(f"The file name must look like {pattern}")
    if wanted is None and not re.fullmatch(data._FILE_PATTERN, name):
        raise DeskError("That file name has characters that are not allowed")
    target_name = wanted or name
    if not name.lower().endswith(data._SUFFIXES[src.type]):
        raise DeskError(f"This data needs a {' or '.join(data._SUFFIXES[src.type])} file")
    folder = Path(resolve_env(src.location))
    if not folder.is_dir():
        raise DeskError("The folder for this data is not available on the server", 503)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".upload-")
    size = 0
    try:
        with os.fdopen(fd, "wb") as out:
            for chunk in body:
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise DeskError(f"The file is larger than {MAX_UPLOAD // (1024 * 1024)} MB", 413)
                out.write(chunk)
        if not size:
            raise DeskError("The file is empty")
        if src.type == "excel" and not _looks_like_zip(tmp):
            raise DeskError("That is not a real Excel file")
        os.replace(tmp, folder / target_name)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    state = db.get(SourceState, (cfg.id, ds.source))
    if state is not None:
        state.last_attempt = None  # due now: the worker reads it within seconds
    events.emit(db, cfg.id, "DATA_UPLOADED", f"{user.name} uploaded {target_name} ({size:,} bytes) for {ds.label}",
                actor=f"user:{user.id}", dataset=dataset, file=target_name, bytes=size)
    return {"file": target_name, "bytes": size, "dataset": dataset}


def _looks_like_zip(path) -> bool:
    with open(path, "rb") as f:
        return f.read(4) == b"PK\x03\x04"


# ---------------------------------------------------------------- documents

def _document_fields(ds: DatasetConfig) -> dict:
    return {name: {"type": spec.type, "column": spec.column, "aliases": list(spec.aliases), "required": bool(spec.required or name in ds.key),
                   "sensitive": spec.sensitive} for name, spec in ds.fields.items()}


def ingest_document(db: Session, cfg: TenantConfig, dataset: str, path: Path, filename: str, user: User, use_ai: bool = True) -> dict:
    """Read a PDF, Word file or scan into candidate rows that wait for a person. Nothing reaches the figures until each
    row is confirmed: figures read by a machine, especially an AI, are never trusted directly."""
    ds = cfg.datasets.get(dataset)
    if ds is None or cfg.sources[ds.source].type != "documents":
        raise DeskError("This data does not come from documents", 404)
    call = None
    if use_ai:
        from .llm import LLM
        llm = LLM.load(db, cfg)
        if not llm.unavailable_reason(db, "strong"):
            call = documents.llm_call(db, llm, tier="strong", task="document", work_id=None, employee=cfg.question_employee())
    try:
        candidates, info = documents.extract(path, _document_fields(ds), call=call)
    except documents.DocumentError as e:
        raise DeskError(str(e)) from None
    run = IngestionRun(tenant_id=cfg.id, source_id=ds.source, dataset=dataset, started_at=utcnow(), status="LOADED",
                       files=[{"name": Path(filename).name[:200], "sha256": info["file_hash"], "bytes": path.stat().st_size}],
                       fingerprint=info["file_hash"][:64], note=f"document · {info['method']}", rows_in=len(candidates), finished_at=utcnow())
    db.add(run)
    db.flush()
    made = 0
    for i, c in enumerate(candidates):
        payload = {(ds.fields[n].column or n): (c.raw.get(n) if c.raw.get(n) not in (None, "") else c.values.get(n)) for n in ds.fields if n in c.values}
        payload = {k: (v if isinstance(v, (str, int, float, bool)) or v is None else str(v)) for k, v in payload.items()}
        rh = data._hash([info["file_hash"], i, payload])
        if db.execute(select(QuarantineRow.id).where(QuarantineRow.tenant_id == cfg.id, QuarantineRow.dataset == dataset, QuarantineRow.raw_hash == rh)).first():
            continue  # the same document uploaded again
        data._insert_ignore(db, RawRecord, [{"tenant_id": cfg.id, "dataset": dataset, "raw_hash": rh, "run_id": run.id, "row_no": i + 1,
                                             "snap_day": None, "payload": payload, "received_at": utcnow()}], ["tenant_id", "dataset", "raw_hash"])
        db.add(QuarantineRow(tenant_id=cfg.id, dataset=dataset, raw_hash=rh, first_run_id=run.id, last_run_id=run.id, row_no=i + 1,
                             rule=f"document:{c.method}", reason="; ".join(c.problems)[:1000] or "Read from a document: check it against the page",
                             payload=payload, status="PENDING_CONFIRMATION", source_file=Path(filename).name[:300], page=c.page))
        made += 1
    run.rows_quarantined = made
    events.emit(db, cfg.id, "DOCUMENT_READ", f"{user.name} uploaded {Path(filename).name}: {made} rows waiting for confirmation",
                actor=f"user:{user.id}", dataset=dataset, method=info["method"], rows=made)
    return {"rows": made, "method": info["method"], "problems": info.get("problems", [])[:20], "pages": info.get("pages")}


# ---------------------------------------------------------------- replay

def replay(db: Session, cfg: TenantConfig, dataset: str, since: date | None = None, dry_run: bool = False) -> dict:
    """Rebuild a dataset's clean rows from Bronze with the current cleaning rules: how a new rule or a fixed bug reaches
    history. Raw rows are read in the order they arrived, so the newest version of a row wins. Corrections are re-applied;
    rows quarantined as contradicting each other stay out. With `since`, only rows dated on or after it are touched."""
    ds = cfg.datasets[dataset]
    tz, today = ZoneInfo(cfg.timezone), data.today(cfg)
    fixes = data._corrections(db, cfg.id, dataset)
    excluded = set(db.execute(select(QuarantineRow.raw_hash).where(
        QuarantineRow.tenant_id == cfg.id, QuarantineRow.dataset == dataset, QuarantineRow.rule.contains("same key"),
        QuarantineRow.status.notin_(("CORRECTED", "CONFIRMED")))).scalars())
    fx = data.FxRates(db, cfg) if ds.money else None
    q = select(RawRecord.raw_hash, RawRecord.payload, RawRecord.snap_day).where(RawRecord.tenant_id == cfg.id, RawRecord.dataset == dataset)
    if ds.mode == "snapshot":
        snap = data.latest_snapshot(db, cfg.id, dataset)
        if snap is None:
            return {"read": 0, "valid": 0, "invalid": 0, "new": 0, "changed": 0, "unchanged": 0, "removed": 0, "dry_run": dry_run}
        q = q.where(RawRecord.snap_day == snap)
    else:
        snap = None
    q = q.order_by(RawRecord.id).execution_options(yield_per=2000)
    # first pass: one spelling of every text value across the whole dataset; last version of each key
    latest: dict[str, tuple] = {}
    spellings: dict[str, dict[str, Counter]] = {}
    mappings: dict[tuple, dict] = {}
    read = invalid = 0
    for rh, payload, _ in db.execute(q):
        read += 1
        if rh in excluded:
            continue
        cols = tuple(payload)
        mapping = mappings.get(cols)
        if mapping is None:
            mapping = mappings[cols] = data.resolve_columns(ds, list(cols))[0]
        src = {**payload, **fixes[rh]} if rh in fixes else payload
        try:
            r = data.normalise(ds, src, tz, cfg.date_order, today, cfg.currency, mapping)
            flags = data.run_checks(ds, r, today)
        except data.RowError:
            invalid += 1
            continue
        if ds.money:
            flags += data.convert_money(ds, r, fx, r.get(ds.date_field) if ds.date_field else today.isoformat())
        if rh in fixes:
            flags.append("corrected")
        for name, spec in ds.fields.items():
            if spec.type == "string" and isinstance(r.get(name), str):
                spellings.setdefault(name, {}).setdefault(r[name].casefold(), Counter())[r[name]] += 1
        natural = "|".join(str(r[k]) for k in ds.key)
        latest[natural] = (r, payload, rh, flags)
    canon = {f: {k: c.most_common(1)[0][0] for k, c in by.items() if len(c) > 1} for f, by in spellings.items()}
    new = changed = same = 0
    batch, days = [], set()
    now = utcnow()

    def flush():
        nonlocal new, changed, same, batch
        if not batch:
            return
        if dry_run:
            keys = [b["key"] for b in batch]
            have = dict(db.execute(select(Record.key, Record.row_hash).where(Record.tenant_id == cfg.id, Record.dataset == dataset, Record.key.in_(keys))).all())
            for b in batch:
                if b["key"] not in have:
                    new += 1
                elif have[b["key"]] != b["row_hash"]:
                    changed += 1
                else:
                    same += 1
        else:
            n, c, u, d = data._write_silver(db, cfg, dataset, ds, None, batch, now)
            new, changed, same = new + n, changed + c, same + u
            days.update(d)
        batch = []

    kept_keys = set()
    for natural, (r, payload, rh, flags) in latest.items():
        for f, m in canon.items():
            if isinstance(r.get(f), str) and r[f].casefold() in m:
                r[f] = m[r[f].casefold()]
        occurred = snap if snap else (date.fromisoformat(r[ds.date_field]) if ds.date_field and r.get(ds.date_field) else None)
        key = f"{natural}|{snap.isoformat()}" if snap else natural
        kept_keys.add(key)
        if since and occurred and occurred < since:
            continue
        run_id = db.execute(select(RawRecord.run_id).where(RawRecord.tenant_id == cfg.id, RawRecord.dataset == dataset, RawRecord.raw_hash == rh)).scalar()
        batch.append({"tenant_id": cfg.id, "dataset": dataset, "key": key, "occurred_on": occurred, "data": r, "raw": payload,
                      "synced_at": now, "row_hash": data._hash(r), "raw_hash": rh, "run_id": run_id, "dq_flags": flags or None})
        if len(batch) >= data.BATCH:
            flush()
    flush()
    # rows no longer valid under the current rules leave the figures
    existing = select(Record.id, Record.key, Record.occurred_on).where(Record.tenant_id == cfg.id, Record.dataset == dataset)
    if snap:
        existing = existing.where(Record.occurred_on == snap)
    gone = [(i, d) for i, k, d in db.execute(existing).all() if k not in kept_keys and not (since and d and d < since)]
    if gone and not dry_run:
        for j in range(0, len(gone), data.BATCH):
            db.execute(delete(Record).where(Record.id.in_([i for i, _ in gone[j:j + data.BATCH]])))
        days |= {d for _, d in gone}
    if not dry_run and ds.mode != "snapshot" and ds.date_field:
        data.mark_dirty(db, cfg.id, dataset, days)
        gold.refresh(db, cfg)
    if not dry_run:
        events.emit(db, cfg.id, "DATA_REPLAYED", f"{ds.label} rebuilt from raw data: {new} new, {changed} changed, {len(gone)} removed",
                    dataset=dataset, since=since.isoformat() if since else None)
    return {"read": read, "valid": len(latest), "invalid": invalid, "new": new, "changed": changed, "unchanged": same,
            "removed": len(gone), "dry_run": dry_run}


# ---------------------------------------------------------------- retention and off-boarding

def archive_old_raw(db: Session, cfg: TenantConfig, keep_months: dict[str, int], default_months: int | None = None, apply: bool = False) -> dict:
    """Move Bronze rows older than the retention window to a compressed file in the archive folder, then delete them.
    A file that cannot be written and read back means nothing is deleted. Clean rows and figures are not affected."""
    folder = get_settings().archive_dir
    if apply and not folder:
        raise DeskError("Set WORKFORCE_ARCHIVE_DIR first: raw rows are archived before they are removed")
    out = {}
    for name in cfg.datasets:
        months = keep_months.get(name, default_months)
        if not months:
            continue
        cutoff = utcnow() - timedelta(days=months * 30)
        q = select(RawRecord).where(RawRecord.tenant_id == cfg.id, RawRecord.dataset == name, RawRecord.received_at < cutoff)
        n = db.execute(select(func.count()).select_from(q.subquery())).scalar()
        out[name] = n
        if not n or not apply:
            continue
        path = Path(folder) / "bronze" / cfg.id / f"{name}-{cutoff.date().isoformat()}.jsonl.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        with gzip.open(path, "wt", encoding="utf-8") as f:
            for r in db.execute(q.order_by(RawRecord.id).execution_options(yield_per=2000)).scalars():
                f.write(json.dumps({"raw_hash": r.raw_hash, "run_id": r.run_id, "row_no": r.row_no, "received_at": r.received_at.isoformat(),
                                    "snap_day": r.snap_day.isoformat() if r.snap_day else None, "payload": r.payload}, default=str) + "\n")
                written += 1
        with gzip.open(path, "rt", encoding="utf-8") as f:
            back = sum(1 for _ in f)
        if back != written or written != n:
            raise DeskError(f"Archive of {name} did not verify ({back} of {n} rows); nothing was removed")
        db.execute(delete(RawRecord).where(RawRecord.tenant_id == cfg.id, RawRecord.dataset == name, RawRecord.received_at < cutoff))
        events.emit(db, cfg.id, "RAW_ARCHIVED", f"{n:,} raw rows of {cfg.datasets[name].label} older than {months} months archived",
                    dataset=name, rows=n, file=path.name)
    return out


def delete_tenant(db: Session, slug: str) -> dict:
    """Off-boarding: every row of one company, in one transaction, children before parents."""
    counts = {}
    for table in reversed(Base.metadata.sorted_tables):
        if "tenant_id" in table.c:
            res = db.execute(table.delete().where(table.c.tenant_id == slug))
            if res.rowcount:
                counts[table.name] = res.rowcount
    res = db.execute(delete(Tenant).where(Tenant.id == slug))
    counts["tenants"] = res.rowcount
    return counts


__all__ = ["DeskError", "correct", "dismiss", "upload", "ingest_document", "replay", "archive_old_raw", "delete_tenant"]
