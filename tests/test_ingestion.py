"""Phase 1 ingestion: Bronze is append-only, unchanged exports are skipped, bad rows are quarantined with a reason and
can be corrected, renamed columns are read, Excel works, foreign amounts convert or stay unknown, and every clean row
traces back to the export that brought it."""
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from conftest import write_csv


def _sync(env, source="exports", cfg=None):
    from workforce import data, db
    with db.session() as s:
        return data.sync_source(s, cfg or env.cfg, source)


def _lines(t, n=3, **over):
    rows = []
    for i in range(n):
        rows.append({"order_id": f"O{i}", "line_no": 1, "order_date": (t - timedelta(days=i)).isoformat(), "channel": "d2c",
                     "sku": "HM-1", "quantity": 2, "net_amount": 100 + i, "status": "delivered", "customer_email": ""} | over)
    return rows


def _count(model, **f):
    from workforce import db
    with db.session() as s:
        q = select(func.count()).select_from(model)
        for k, v in f.items():
            q = q.where(getattr(model, k) == v)
        return s.execute(q).scalar()


def _today(env):
    from workforce import data
    return data.today(env.cfg)


def _runs(name="order_lines"):
    from workforce import db
    from workforce.models import IngestionRun
    with db.session() as s:
        rows = s.execute(select(IngestionRun).where(IngestionRun.dataset == name).order_by(IngestionRun.id)).scalars().all()
        s.expunge_all()
        return rows


def test_an_unchanged_export_is_recognised_and_not_read_again(env):
    write_csv(env.exports / "order_lines.csv", _lines(_today(env)))
    assert _sync(env)["order_lines"] == 3
    assert _sync(env)["order_lines"] == 3  # the figure still says how many rows are current
    a, b = _runs()[-2:]
    assert a.status == "LOADED" and a.rows_new == 3 and a.files[0]["name"] == "order_lines.csv"
    assert b.status == "UNCHANGED" and b.fingerprint == a.fingerprint


def test_only_changed_rows_are_written_and_their_days_marked(env):
    from workforce import db
    from workforce.models import GoldDirty, Record
    t = _today(env)
    rows = _lines(t)
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)
    with db.session() as s:
        run1 = s.execute(select(Record.run_id)).scalars().first()
    rows[1]["net_amount"] = 999
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)
    run = _runs()[-1]
    assert (run.status, run.rows_new, run.rows_changed, run.rows_unchanged) == ("LOADED", 0, 1, 2)
    assert run.min_date == run.max_date == t - timedelta(days=1)  # the only day whose figures need recomputing
    with db.session() as s:
        assert s.execute(select(GoldDirty.day)).first() is None  # rollups were refreshed in the same transaction
        by_key = {r.key: r for r in s.execute(select(Record).where(Record.dataset == "order_lines")).scalars()}
        assert by_key["O1|1"].run_id == run.id and by_key["O0|1"].run_id == run1  # untouched rows keep their lineage


def test_bronze_never_loses_an_earlier_version_of_a_row(env):
    from workforce import db
    from workforce.models import RawRecord, Record
    t = _today(env)
    rows = _lines(t, 1)
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)
    rows[0]["net_amount"] = 555
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)
    with db.session() as s:
        raw = s.execute(select(RawRecord).where(RawRecord.dataset == "order_lines").order_by(RawRecord.id)).scalars().all()
        assert [r.payload["net_amount"] for r in raw] == ["100", "555"]
        rec = s.execute(select(Record).where(Record.dataset == "order_lines")).scalar_one()
        assert rec.raw_hash == raw[1].raw_hash and rec.run_id == raw[1].run_id  # which export caused this? a join away


def test_bad_rows_go_to_quarantine_with_a_reason_and_leave_when_gone(env):
    from workforce import db
    from workforce.models import QuarantineRow, WorkItem
    t = _today(env)
    rows = _lines(t, 40)
    rows[0]["quantity"] = "lots"
    write_csv(env.exports / "order_lines.csv", rows)
    assert _sync(env)["order_lines"] == 39
    with db.session() as s:
        q = s.execute(select(QuarantineRow)).scalar_one()
        assert q.status == "OPEN" and q.rule == "quantity: invalid integer" and q.payload["quantity"] == "lots"
        issue = s.execute(select(WorkItem).where(WorkItem.type == "DATA_ISSUE", WorkItem.title.like("Rows set aside%"))).scalar_one()
        assert issue.status == "NEEDS_HUMAN_REVIEW"
    rows[0]["quantity"] = 2
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)
    with db.session() as s:
        assert s.execute(select(QuarantineRow.status)).scalar_one() == "GONE"
        assert s.execute(select(WorkItem.status).where(WorkItem.title.like("Rows set aside%"))).scalar_one() == "COMPLETED"


def test_a_correction_is_reapplied_every_time_the_same_bad_row_arrives(env):
    from workforce import data, db
    from workforce.models import QuarantineRow, Record
    t = _today(env)
    rows = _lines(t, 40)
    rows[0]["quantity"] = "two"
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)
    with db.session() as s:
        q = s.execute(select(QuarantineRow)).scalar_one()
        q.status, q.correction = "CORRECTED", {"quantity": "2"}
    rows.append({**rows[1], "order_id": "NEW"})  # the export changes, the bad row stays in it
    write_csv(env.exports / "order_lines.csv", rows)
    assert _sync(env)["order_lines"] == 41
    with db.session() as s:
        rec = s.execute(select(Record).where(Record.key == "O0|1", Record.dataset == "order_lines")).scalar_one()
        assert rec.data["quantity"] == 2 and rec.dq_flags == ["corrected"]
        assert {r["order_id"] for r in data.rows(s, env.cfg, "order_lines")} >= {"O0", "NEW"}


def _with_dataset(env, **changes):
    """The HomeMonde pack with order_lines changed; config objects are frozen, so rebuild from a dump."""
    from workforce.tenancy import TenantConfig
    dump = env.cfg.model_dump(mode="json")
    ds = dump["datasets"]["order_lines"]
    for k, v in changes.items():
        if k == "fields":
            for f, spec in v.items():
                ds["fields"][f] = {**ds["fields"].get(f, {}), **spec}
        else:
            ds[k] = v
    return dump, TenantConfig


def _cfg(env, top=None, **changes):
    dump, cls = _with_dataset(env, **changes)
    dump.update(top or {})
    return cls.model_validate(dump)


def test_a_renamed_column_is_read_by_its_alias_and_reported_not_lost(env):
    from workforce import db
    from workforce.models import WorkItem
    cfg = _cfg(env, fields={"sku": {"aliases": ["Item SKU"]}})
    rows = [{("Item SKU" if k == "sku" else k): v for k, v in r.items()} for r in _lines(_today(env))]
    write_csv(env.exports / "order_lines.csv", rows)
    assert _sync(env, cfg=cfg)["order_lines"] == 3
    with db.session() as s:
        issue = s.execute(select(WorkItem).where(WorkItem.title.like("Export columns changed%"))).scalar_one()
        assert "Item SKU" in issue.finding["statements"][0]["text"]


def test_a_missing_required_column_still_halts_only_that_dataset(env):
    rows = [{("Item SKU" if k == "sku" else k): v for k, v in r.items()} for r in _lines(_today(env))]
    write_csv(env.exports / "order_lines.csv", rows)
    assert _sync(env)["order_lines"] == 0
    assert _runs()[-1].status == "REFUSED" and "sku" in _runs()[-1].note


def test_a_new_column_is_noted_on_the_next_run_and_the_rows_still_load(env):
    from workforce import db
    from workforce.models import WorkItem
    t = _today(env)
    write_csv(env.exports / "order_lines.csv", _lines(t))
    _sync(env)
    write_csv(env.exports / "order_lines.csv", [{**r, "gift_note": "x"} for r in _lines(t)])
    assert _sync(env)["order_lines"] == 3
    with db.session() as s:
        issue = s.execute(select(WorkItem).where(WorkItem.title.like("Export columns changed%"))).scalar_one()
        assert "gift_note" in issue.finding["statements"][0]["text"]


def test_hard_range_checks_quarantine_and_soft_checks_flag(env):
    from workforce import db
    from workforce.models import QuarantineRow, Record
    cfg = _cfg(env, fields={"quantity": {"min": 0}},
               checks=[{"id": "huge_amount", "when": "net_amount > 100000", "severity": "soft", "message": "very large"}])
    rows = _lines(_today(env), 40)
    rows[0]["quantity"] = -1
    rows[1]["net_amount"] = 500000
    write_csv(env.exports / "order_lines.csv", rows)
    assert _sync(env, cfg=cfg)["order_lines"] == 39
    with db.session() as s:
        assert "below the allowed minimum" in s.execute(select(QuarantineRow.rule)).scalar_one()
        assert s.execute(select(Record.dq_flags).where(Record.key == "O1|1")).scalar_one() == ["check:huge_amount"]


def _money_cfg(env, static=None):
    return _cfg(env, top={"fx": {"static": static or {}}},
                fields={"currency": {}}, money={"fields": ["net_amount"], "currency_field": "currency"})


def test_foreign_amounts_convert_and_keep_the_original(env):
    from workforce import data, db
    cfg = _money_cfg(env, {"USD": 84.0})
    write_csv(env.exports / "order_lines.csv", _lines(_today(env), 1, currency="USD", net_amount="$10.00"))
    assert _sync(env, cfg=cfg)["order_lines"] == 1
    with db.session() as s:
        r = data.rows(s, cfg, "order_lines")[0]
        assert (r["net_amount"], r["net_amount_original"], r["net_amount_currency"]) == (840.0, 10.0, "USD")


def test_a_currency_with_no_rate_stays_unknown_never_counted_as_rupees(env):
    from workforce import data, db
    from workforce.models import Record
    cfg = _money_cfg(env)
    write_csv(env.exports / "order_lines.csv", _lines(_today(env), 1, currency="USD"))
    _sync(env, cfg=cfg)
    with db.session() as s:
        assert data.rows(s, cfg, "order_lines")[0]["net_amount"] is None
        assert s.execute(select(Record.dq_flags).where(Record.dataset == "order_lines")).scalar_one() == ["fx_rate_missing:USD"]


def test_rates_are_taken_from_the_rate_on_or_before_the_day_within_the_limit():
    from types import SimpleNamespace
    from workforce import data
    fx = data.FxRates.__new__(data.FxRates)
    fx.base, fx.fx = "INR", SimpleNamespace(static={"EUR": 90.0}, max_age_days=7)
    fx.by_cur = {"USD": [("2026-10-01", 80.0), ("2026-10-10", 84.0)]}
    assert fx.rate("INR", "2026-10-11") == 1.0
    assert fx.rate("USD", "2026-10-09") is None  # 8 days after the newest earlier rate: too old
    assert fx.rate("USD", "2026-10-05") == 80.0
    assert fx.rate("USD", "2026-10-12") == 84.0
    assert fx.rate("USD", "2026-10-30") is None  # too old to trust
    assert fx.rate("USD", "2026-09-01") is None  # nothing on or before
    assert fx.rate("EUR", "2026-10-30") == 90.0  # fixed rate fallback


# ---------------------------------------------------------------- Excel

def _workbook(path, sheets: dict[str, list[list]]):
    import openpyxl
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title)
        for r in rows:
            ws.append(r)
    wb.save(path)


HEADER = ["order_id", "line_no", "order_date", "channel", "sku", "quantity", "net_amount", "status", "customer_email"]


def _excel_cfg(env, **changes):
    dump = env.cfg.model_dump(mode="json")
    dump["sources"]["exports"]["type"] = "excel"
    for name, ds in list(dump["datasets"].items()):
        if ds["source"] == "exports" and name != "order_lines":
            del dump["datasets"][name]
    keep = {"order_lines"}
    dump["datasets"] = {k: v for k, v in dump["datasets"].items() if k in keep or v["source"] != "exports"}
    dump["datasets"]["order_lines"].update(extract="orders.xlsx", **changes)
    dump["metrics"], dump["rules"], dump["tools"], dump["schedules"] = {}, [], {}, []
    dump["home"] = {"kpis": []}
    dump["actions"] = {}
    for e in dump["employees"].values():
        e["tools"], e["actions"] = [], []
    from workforce.tenancy import TenantConfig
    return TenantConfig.model_validate(dump)


def test_excel_reads_every_monthly_sheet_and_skips_title_rows_and_summaries(env):
    from datetime import datetime
    from workforce import data, db
    t = _today(env)
    day = datetime(t.year, t.month, t.day, 10, 0)
    _workbook(env.exports / "orders.xlsx", {
        "Summary": [["Monthly summary"], ["Total", 5]],
        "Sept": [["HomeMonde sales report"], [], HEADER, ["A1", 1, day, "amazon", "S1", 2, 500.5, "Shipped", None]],
        "Oct": [HEADER, ["A2", 1, day.isoformat(), "amazon", "S2", 1, "1,299", "Shipped", None], [None] * 9]})
    cfg = _excel_cfg(env)
    assert _sync(env, cfg=cfg)["order_lines"] == 2
    with db.session() as s:
        got = {r["order_id"]: r for r in data.rows(s, cfg, "order_lines")}
        assert got["A1"]["order_date"] == t.isoformat() and got["A1"]["net_amount"] == 500.5
        assert got["A2"]["net_amount"] == 1299.0


def test_excel_sheet_patterns_and_a_workbook_with_no_header_is_refused(env):
    from workforce import data, db
    t = _today(env).isoformat()
    _workbook(env.exports / "orders.xlsx", {"Sept-25": [HEADER, ["A1", 1, t, "a", "S", 1, 1, "x", None]],
                                            "Other": [HEADER, ["B1", 1, t, "a", "S", 1, 1, "x", None]]})
    cfg = _excel_cfg(env, sheets=["*-25"])
    _sync(env, cfg=cfg)
    with db.session() as s:
        assert [r["order_id"] for r in data.rows(s, cfg, "order_lines")] == ["A1"]
    _workbook(env.exports / "orders.xlsx", {"Sept-25": [["nothing useful"], [1, 2]]})
    assert _sync(env, cfg=cfg)["order_lines"] == 0


def test_a_file_pattern_reads_several_exports_as_one_dataset(env):
    from workforce import data, db
    t = _today(env).isoformat()
    _workbook(env.exports / "orders_sep.xlsx", {"S": [HEADER, ["A1", 1, t, "a", "S", 1, 1, "x", None]]})
    _workbook(env.exports / "orders_oct.xlsx", {"S": [HEADER, ["A2", 1, t, "a", "S", 1, 1, "x", None]]})
    cfg = _excel_cfg(env)
    dump = cfg.model_dump(mode="json")
    dump["datasets"]["order_lines"]["extract"] = "orders_*.xlsx"
    from workforce.tenancy import TenantConfig
    cfg = TenantConfig.model_validate(dump)
    assert _sync(env, cfg=cfg)["order_lines"] == 2


@pytest.mark.parametrize("bad", ["../secrets.csv", "a/b.csv", "orders.txt"])
def test_a_pack_can_never_read_outside_its_folder(env, bad):
    from workforce import data
    dump = env.cfg.model_dump(mode="json")
    dump["datasets"]["order_lines"]["extract"] = bad
    from workforce.tenancy import TenantConfig
    cfg = TenantConfig.model_validate(dump)
    with pytest.raises(data.SourceError):
        data._files(cfg.sources["exports"], cfg.datasets["order_lines"])


def test_snapshot_rows_keep_a_bronze_copy_per_day(env, monkeypatch):
    from workforce import data
    from workforce.models import RawRecord
    write_csv(env.exports / "inventory.csv", [{"sku": "S", "location": "L", "product_name": "x", "available": 5, "reserved": 0, "incoming": 0}])
    _sync(env)
    t = date.today()
    monkeypatch.setattr(data, "today", lambda cfg: t + timedelta(days=1))
    _sync(env)  # the same file on a new day is a new snapshot, not "unchanged"
    assert _count(RawRecord, dataset="inventory") == 2


def test_a_sudden_jump_in_bad_rows_is_raised_even_under_the_refusal_limit(env):
    from workforce import db
    from workforce.models import WorkItem
    t = _today(env)
    rows = _lines(t, 200)
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)
    for i in range(6):
        rows[i]["quantity"] = "bad"
    write_csv(env.exports / "order_lines.csv", rows)
    assert _sync(env)["order_lines"] == 194  # 3%: under the 5% limit, so it loads
    with db.session() as s:
        assert s.execute(select(WorkItem.status).where(WorkItem.title.like("Many more bad rows%"))).scalar_one() == "NEEDS_HUMAN_REVIEW"
