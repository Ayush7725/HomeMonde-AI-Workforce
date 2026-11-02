"""Real-data check: run the live HomeMonde pack over real export files on a throwaway database, then compare the
platform's figures with an independent calculation straight from the workbook.

    python demo/real_data.py --today 2026-08-31 --out result.json FILE [FILE ...]

Files are copied to a temporary inbox and never changed. No model is called. Nothing is committed to the repository:
company figures only go to --out, so keep that outside the repo."""
import argparse
import json
import os
import resource
import shutil
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
GOOD = {"shipped", "shipped - delivered to buyer", "shipping", "pending", "pending - waiting for pick up", "shipped - out for delivery", "shipped - picked up"}


def independent_amazon(path: Path, t: date) -> dict:
    """The answer worked out without the platform: every monthly sheet, its own parsing, India dates, one row per order+SKU."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    tz = ZoneInfo("Asia/Kolkata")
    seen: dict[tuple, tuple] = {}
    dupes = bad = rows_total = 0
    for ws in wb.worksheets:
        rows = ws.iter_rows(values_only=True)
        head = next(rows)
        ix = {str(c).strip(): i for i, c in enumerate(head) if c}
        if "amazon-order-id" not in ix:
            continue
        for r in rows:
            if all(v is None for v in r):
                continue
            rows_total += 1
            oid, sku, when, status, qty, price = (r[ix[k]] for k in ("amazon-order-id", "sku", "purchase-date", "order-status", "quantity", "item-price"))
            if not oid or not sku or when is None or qty is None:
                bad += 1
                continue
            when = when if isinstance(when, datetime) else datetime.fromisoformat(str(when))
            day = (when.astimezone(tz) if when.tzinfo else when).date()
            k = (oid, sku)
            v = (day, str(status).strip().casefold(), int(qty), float(price) if price not in (None, "") else None)
            if k in seen and seen[k] != v:
                dupes += 1
            seen[k] = v
    wb.close()
    conflicts = set()
    return {"rows": rows_total, "unique": len(seen), "bad": bad, "same_key_different_values": dupes, "conflicts": conflicts, "lines": seen}


def windows(lines, t, skip=frozenset()):
    out = {"7d": defaultdict(int), "30d": defaultdict(int)}
    rev7 = rev_prev7 = 0.0
    months = Counter()
    for k, (day, st, qty, price) in lines.items():
        if k in skip or st not in GOOD:
            continue
        age = (t - day).days
        if 0 <= age < 7:
            out["7d"][k[1]] += qty
            rev7 += price or 0
        elif 7 <= age < 14:
            rev_prev7 += price or 0
        if 0 <= age < 30:
            out["30d"][k[1]] += qty
        months[day.strftime("%Y-%m")] += qty
    return out, rev7, rev_prev7, months


def run(files: list[Path], t: date, database_url: str | None) -> dict:
    work = Path(tempfile.mkdtemp(prefix="workforce-real-"))
    inbox = work / "inbox"
    inbox.mkdir()
    now = time.time()
    for f in files:
        dest = inbox / f.name.replace(" (4)", "").replace(" 1.xlsx", ".xlsx")
        shutil.copy(f, dest)
        os.utime(dest, (now, now))
    url = database_url or f"sqlite:///{work / 'real.db'}"
    os.environ.update(WORKFORCE_DATABASE_URL=url, WORKFORCE_TENANTS="homemonde_live", HOMEMONDE_INBOX_DIR=str(inbox),
                      WORKFORCE_TENANTS_DIR=str(ROOT / "tenants"))
    for k in ("HRMS_READONLY_URL", "SHOPIFY_TOKEN", "AMAZON_REFRESH_TOKEN", "AMAZON_US_REFRESH_TOKEN", "SHIPROCKET_PASSWORD", "UNICOMMERCE_PASSWORD", "ANTHROPIC_API_KEY"):
        os.environ.pop(k, None)
    from sqlalchemy import func, select
    from workforce import data, datadesk, db, gold, models, rules, settings, tenancy  # noqa: F401
    from workforce.metrics import MetricEngine
    from workforce.models import IngestionRun, QuarantineRow, RawRecord, Record, WorkItem
    settings.get_settings.cache_clear()
    tenancy.get.cache_clear()
    db.configure()
    data.today = lambda cfg: t
    res: dict = {"today": t.isoformat(), "files": sorted(p.name for p in inbox.iterdir()), "database": url.split(":", 1)[0]}
    try:
        db.Base.metadata.create_all(db.engine())
        with db.session() as s:
            cfg = tenancy.register_all(s)["homemonde_live"]
        t0 = time.perf_counter()
        due = [sid for sid in cfg.sources if not (cfg.sources[sid].enabled_if and not os.environ.get(cfg.sources[sid].enabled_if))]
        for sid in due:
            with db.session() as s:
                data.sync_source(s, cfg, sid)
        res["first_load_seconds"] = round(time.perf_counter() - t0, 1)
        t0 = time.perf_counter()
        for sid in due:
            with db.session() as s:
                data.sync_source(s, cfg, sid)
        res["second_load_same_files_seconds"] = round(time.perf_counter() - t0, 1)
        t0 = time.perf_counter()
        passes = 0
        for _ in range(12):
            passes += 1
            with db.session() as s:
                if not rules.evaluate(s, cfg):
                    break
        res["rules_seconds"], res["rule_passes"] = round(time.perf_counter() - t0, 1), passes
        res["peak_rss_mb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
        with db.session() as s:
            res["datasets"] = {}
            for n in cfg.datasets:
                run_ = s.execute(select(IngestionRun).where(IngestionRun.dataset == n, IngestionRun.status.in_(("LOADED", "REFUSED")))
                                 .order_by(IngestionRun.id.desc()).limit(1)).scalars().first()
                res["datasets"][n] = {"status": run_.status, "rows_in": run_.rows_in, "valid": run_.rows_valid, "set_aside": run_.rows_quarantined,
                                      "unknown_columns": (run_.unknown_columns or [])[:12], "note": run_.note[:200]} if run_ else "not read (no file or no credentials)"
            res["set_aside_reasons"] = {f"{d}: {r}": c for d, r, c in s.execute(
                select(QuarantineRow.dataset, QuarantineRow.rule, func.count()).group_by(QuarantineRow.dataset, QuarantineRow.rule)
                .order_by(func.count().desc()).limit(30)).all()}
            items = s.execute(select(WorkItem).where(WorkItem.parent_id.is_(None))).scalars().all()
            res["work_items"] = dict(Counter(i.type for i in items))
            res["data_issues"] = sorted(i.title for i in items if i.type == "DATA_ISSUE")
            res["alerts"] = [{"type": i.type, "title": i.title[:110], "groups": len(i.context.get("groups") or [1])} for i in items if i.type != "DATA_ISSUE"][:60]
            res["bronze_rows"] = s.execute(select(func.count()).select_from(RawRecord)).scalar()
            res["silver_rows"] = s.execute(select(func.count()).select_from(Record)).scalar()
            amazon = next((f for f in files if f.name.startswith("All_Month_Sales")), None)
            if amazon:
                ind = independent_amazon(amazon, t)
                held = set()
                for payload in s.execute(select(QuarantineRow.payload).where(QuarantineRow.dataset == "order_lines", QuarantineRow.rule.contains("same key"))).scalars():
                    held.add((payload.get("amazon-order-id"), payload.get("sku")))
                w, rev7, rev_prev7, months = windows(ind["lines"], t, held)
                eng = MetricEngine(s, cfg)
                got7 = {g[0]: v for g, v in eng.values("demand_7d", True).items()}
                got30 = {g[0]: v for g, v in eng.values("demand_30d", True).items()}
                wrong7 = [k for k in set(w["7d"]) | set(got7) if abs(w["7d"].get(k, 0) / 7 - (got7.get(k) or 0)) > 1e-6]
                wrong30 = [k for k in set(w["30d"]) | set(got30) if abs(w["30d"].get(k, 0) / 30 - (got30.get(k) or 0)) > 1e-6]
                sales = eng.values("sales_7d", True).get((), None)
                sales_prev = eng.values("sales_prev_7d", True).get((), None)
                res["independent_check"] = {
                    "workbook_rows": ind["rows"], "unique_order_sku": ind["unique"], "rows_with_blanks": ind["bad"],
                    "same_key_different_values": ind["same_key_different_values"], "held_as_conflicts": len(held),
                    "skus_7d_compared": len(set(w["7d"]) | set(got7)), "skus_7d_wrong": len(wrong7), "examples_7d": wrong7[:5],
                    "skus_30d_compared": len(set(w["30d"]) | set(got30)), "skus_30d_wrong": len(wrong30), "examples_30d": wrong30[:5],
                    "sales_7d_independent": round(rev7, 2), "sales_7d_platform": sales,
                    "sales_prev_7d_independent": round(rev_prev7, 2), "sales_prev_7d_platform": sales_prev,
                    "units_by_month": dict(sorted(months.items()))}
        return res
    finally:
        db.engine().dispose()
        shutil.rmtree(work, ignore_errors=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("files", nargs="+", type=Path)
    p.add_argument("--today", required=True)
    p.add_argument("--database-url")
    p.add_argument("--out")
    a = p.parse_args()
    r = run(a.files, date.fromisoformat(a.today), a.database_url)
    text = json.dumps(r, indent=2, default=str)
    if a.out:
        Path(a.out).write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
