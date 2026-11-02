"""Stress regression: load the generated HomeMonde stress dataset (766,700 order lines, planted situations,
near-misses, dirty rows) and score the platform against its answer key, then replay the next day.

    python demo/stress.py --data /path/to/hm_testdata [--database-url postgresql+psycopg://...] [--out result.json]

The dataset is built by generate_homemonde_testdata.py with an answer key computed from the files it wrote.
"Today" is pinned to the dataset's T so the result does not depend on the calendar. Like `workforce bench`, this
never touches a deployment's database: by default it uses a throwaway SQLite file, and a --database-url must be empty.
Exit status is non-zero when the gate fails (a planted alert missed, a near-miss fired, or a false alarm)."""
import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _pin_today(day: date):
    from workforce import data
    data.today = lambda cfg: day  # every module reads today through data.today


def _touch(folder: Path):
    now = time.time()
    for p in folder.glob("*.csv"):
        os.utime(p, (now, now))


def _label(group) -> str:
    return "company" if group is None else str(group)  # a company-wide alert has no group; the answer key calls it "company"


def _keys(items) -> set[str]:
    out = set()
    for it in items:
        ctx = it.context or {}
        groups = ctx.get("groups") or ([ctx.get("group")] if "group" in ctx else [None])
        for g in groups:
            out.add(f"{it.type}:{_label(g)}")
    return out


def _alerts(s, status=None):
    from sqlalchemy import select
    from workforce.models import WorkItem
    q = select(WorkItem).where(WorkItem.tenant_id == "homemonde", WorkItem.origin.in_(("rule", "check")), WorkItem.parent_id.is_(None))
    return [i for i in s.execute(q).scalars() if status is None or i.status in status]


def _open_alert_keys(s) -> set[str]:
    """Alert groups still open. A batched alert that partly cleared keeps only the groups that have not."""
    out = set()
    for it in _alerts(s):
        if it.status == "COMPLETED" and it.outcome == "CONDITION_CLEARED":
            continue
        ctx = it.context or {}
        cleared = {str(g) for g in ctx.get("cleared", [])}
        groups = ctx.get("groups") or [ctx.get("group")]
        out |= {f"{it.type}:{_label(g)}" for g in groups if str(g) not in cleared}
    return out


def _sync_all(cfg):
    from workforce import data, db, rules
    for sid in cfg.sources:
        with db.session() as s:
            data.sync_source(s, cfg, sid)
    for _ in range(12):  # each pass raises at most a limited number of alerts per rule; the rest wait for the next pass
        with db.session() as s:
            if not rules.evaluate(s, cfg):  # also closes alerts whose condition has cleared
                break


def _voucher_names(data_dir) -> dict:
    """The answer key names invoice alerts by AP voucher; the platform by supplier invoice number. Same invoice."""
    import csv
    with (data_dir / "main" / "supplier_invoices.csv").open(newline="", encoding="utf-8-sig") as f:
        return {r["voucher_id"].strip(): r["invoice_number"].strip() for r in csv.DictReader(f)}


def _translated(key: dict, names: dict) -> dict:
    def tr(k: str) -> str:
        kind, _, group = k.partition(":")
        return f"{kind}:{names.get(group, group)}" if kind == "INVOICE_MISMATCH" else k
    out = dict(key)
    out["expected_work_items"] = [{**i, "group": names.get(i["group"], i["group"])} if i["type"] == "INVOICE_MISMATCH" else i for i in key["expected_work_items"]]
    out["must_not_fire"] = [{**i, "group": names.get(i["group"], i["group"])} if i["type"] == "INVOICE_MISMATCH" else i for i in key["must_not_fire"]]
    f = dict(key["followup_expected"])
    for name in ("close", "stay_open", "new", "not_re_evaluated_stay_open"):
        f[name] = [tr(x) for x in f.get(name, [])]
    out["followup_expected"] = f
    return out


def score_day1(s, key: dict) -> dict:
    expected = {f"{i['type']}:{i['group']}" for i in key["expected_work_items"] if i["type"] != "DATA_ISSUE"}
    traps = {f"{i['type']}:{i['group']}" for i in key["must_not_fire"]}
    fired = _keys(_alerts(s))
    return {"alerts_expected": len(expected), "alerts_found": len(expected & fired),
            "missed": sorted(expected - fired),
            "traps": len(traps), "traps_quiet": len(traps - fired), "traps_fired": sorted(traps & fired),
            "false_alarms": sorted(fired - expected - traps)}


def score_day2(s, key: dict) -> dict:
    f = key["followup_expected"]
    open_now = _open_alert_keys(s)
    close = {k for k in f["close"] if not k.startswith("DATA_ISSUE")}
    stay = {k for k in f["stay_open"] + f.get("not_re_evaluated_stay_open", []) if not k.startswith("DATA_ISSUE")}
    new = set(f["new"])
    return {"should_close": len(close), "closed": len(close - open_now), "still_open_wrongly": sorted(close & open_now),
            "should_stay_open": len(stay), "stayed_open": len(stay & open_now), "closed_wrongly": sorted(stay - open_now),
            "new_expected": len(new), "new_found": len(new & open_now), "new_missed": sorted(new - open_now)}


def run(data_dir: Path, database_url: str | None = None) -> dict:
    from datetime import timedelta
    key = _translated(json.loads((data_dir / "answer_key.json").read_text()), _voucher_names(data_dir))
    work = Path(tempfile.mkdtemp(prefix="workforce-stress-"))
    exports = work / "exports"
    shutil.copytree(data_dir / "main", exports)
    _touch(exports)
    url = database_url or f"sqlite:///{work / 'stress.db'}"
    os.environ.update(WORKFORCE_DATABASE_URL=url, WORKFORCE_TENANTS="homemonde", HOMEMONDE_EXPORTS_DIR=str(exports),
                      WORKFORCE_TENANTS_DIR=str(ROOT / "tenants"))
    from workforce import db, models, settings, tenancy  # noqa: F401
    from workforce.bench import _empty
    if database_url and not _empty(database_url):
        sys.exit("stress: refusing a database that already holds a company; give an empty scratch database")
    settings.get_settings.cache_clear()
    tenancy.get.cache_clear()
    db.configure()
    try:
        db.Base.metadata.create_all(db.engine())
        with db.session() as s:
            cfg = tenancy.register_all(s)["homemonde"]
        t = date.fromisoformat(key["today"])
        _pin_today(t)
        t0 = time.perf_counter()
        _sync_all(cfg)
        day1_s = time.perf_counter() - t0
        with db.session() as s:
            day1 = score_day1(s, key)
        # the next day: snapshots replace, order lines are appended
        follow = data_dir / "followup_T+1"
        for p in follow.glob("*.csv"):
            if p.name == "order_lines.csv":
                with (exports / p.name).open("a") as out, p.open() as src:
                    next(src)  # header
                    shutil.copyfileobj(src, out)
            else:
                shutil.copy(p, exports / p.name)
        _touch(exports)
        _pin_today(t + timedelta(days=1))
        t0 = time.perf_counter()
        _sync_all(cfg)
        day2_s = time.perf_counter() - t0
        with db.session() as s:
            day2 = score_day2(s, key)
        ok = (day1["alerts_found"] == day1["alerts_expected"] and not day1["traps_fired"] and not day1["false_alarms"]
              and not day2["still_open_wrongly"] and not day2["closed_wrongly"] and not day2["new_missed"])
        return {"passed": ok, "database": url.split(":", 1)[0], "day1_seconds": round(day1_s, 1), "day2_seconds": round(day2_s, 1),
                "day1": day1, "day2": day2}
    finally:
        db.engine().dispose()
        shutil.rmtree(work, ignore_errors=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--data", required=True, type=Path, help="the hm_testdata folder")
    p.add_argument("--database-url")
    p.add_argument("--out")
    a = p.parse_args()
    r = run(a.data, a.database_url)
    text = json.dumps(r, indent=2)
    print(text)
    if a.out:
        Path(a.out).write_text(text + "\n")
    sys.exit(0 if r["passed"] else 1)


if __name__ == "__main__":
    main()
