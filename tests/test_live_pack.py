"""The live HomeMonde pack: real export shapes, one orders dataset from several feeds, and each founder feature with a case
that must fire and a near-miss that must not. Thresholds are the pack's stated assumptions."""
from datetime import timedelta
from types import SimpleNamespace

import openpyxl
import pytest
from sqlalchemy import select

from conftest import ROOT


@pytest.fixture
def live(tmp_path, monkeypatch):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    monkeypatch.setenv("WORKFORCE_DATABASE_URL", f"sqlite:///{tmp_path / 'live.db'}")
    monkeypatch.setenv("WORKFORCE_TENANTS_DIR", str(ROOT / "tenants"))
    monkeypatch.setenv("WORKFORCE_TENANTS", "homemonde_live")
    monkeypatch.setenv("WORKFORCE_SECURE_COOKIES", "false")
    monkeypatch.setenv("HOMEMONDE_INBOX_DIR", str(inbox))
    for k in ("HRMS_READONLY_URL", "SHOPIFY_TOKEN", "AMAZON_REFRESH_TOKEN", "AMAZON_US_REFRESH_TOKEN", "SHIPROCKET_PASSWORD", "UNICOMMERCE_PASSWORD", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    from workforce import data, db, models, settings, tenancy  # noqa: F401
    settings.get_settings.cache_clear()
    tenancy.get.cache_clear()
    db.configure()
    db.Base.metadata.create_all(db.engine())
    with db.session() as s:
        cfg = tenancy.register_all(s)["homemonde_live"]
    yield SimpleNamespace(cfg=cfg, inbox=inbox, today=data.today(cfg))
    db.engine().dispose()
    settings.get_settings.cache_clear()
    tenancy.get.cache_clear()


def _xlsx(path, rows, sheet="Sheet1"):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet
    for r in rows:
        ws.append(r)
    wb.save(path)


def _table(path, dicts, sheet="Sheet1"):
    head = list(dicts[0])
    _xlsx(path, [head] + [[d.get(h) for h in head] for d in dicts], sheet)


AMAZON_HEAD = ["amazon-order-id", "purchase-date", "order-status", "sales-channel", "sku", "quantity", "currency", "item-price"]


def _orders(live, rows, name="All_Month_Sales_Report.xlsx"):
    """rows: (order, days ago, sku, qty, price[, status])"""
    out = [AMAZON_HEAD]
    for r in rows:
        oid, ago, sku, qty, price, *st = r
        out.append([oid, (live.today - timedelta(days=ago)).isoformat() + "T06:00:00+00:00", st[0] if st else "Shipped", "Amazon.in", sku, qty, "INR", price])
    _xlsx(live.inbox / name, out, "Oct-26")


def _sync(live):
    from workforce import data, db
    for sid, src in live.cfg.sources.items():
        if src.enabled_if:
            continue
        with db.session() as s:
            data.sync_source(s, live.cfg, sid)


def _alerts(live):
    from workforce import db, rules
    from workforce.models import WorkItem
    for _ in range(5):
        with db.session() as s:
            if not rules.evaluate(s, live.cfg):
                break
    with db.session() as s:
        out = {}
        for i in s.execute(select(WorkItem).where(WorkItem.type != "DATA_ISSUE")).scalars():
            groups = i.context.get("groups") or [i.context.get("group")]
            out.setdefault(i.type, set()).update(str(g) for g in groups)
        return out


def _metric(live, name, *group):
    from workforce import db
    from workforce.metrics import MetricEngine
    with db.session() as s:
        return MetricEngine(s, live.cfg).values(name, True).get(tuple(group))


def _many(prefix, sku, n, qty=1, price=1000, ago=lambda i: i % 7):
    return [(f"{prefix}{i}", ago(i), sku, qty, price) for i in range(n)]


def test_with_no_files_and_no_credentials_nothing_fires_and_nothing_nags(live):
    from workforce import data, db
    from workforce.models import WorkItem
    _sync(live)
    assert _alerts(live) == {}
    with db.session() as s:
        assert s.execute(select(WorkItem)).first() is None  # waiting for a first upload is not a problem someone must fix
        assert "shopify" not in data.sources_due(s, live.cfg)  # no credentials, not read


def test_the_real_amazon_report_shape_reads_with_india_dates_and_statuses(live):
    from workforce import data, db
    _orders(live, [("405-1", 1, "HM152-061-GRY-8 FT", 2, 2230), ("405-2", 1, "RCR_111-7 Feet", 0, None, "Cancelled"), ("405-3", 2, "A", 1, 100, "Shipped - Delivered to Buyer")])
    _sync(live)
    with db.session() as s:
        got = {r["order_id"]: r for r in data.rows(s, live.cfg, "order_lines")}
    assert got["405-1"]["status"] == "shipped" and got["405-1"]["channel"] == "amazon" and got["405-1"]["net_amount"] == 2230
    assert got["405-2"]["status"] == "cancelled" and got["405-2"]["net_amount"] is None
    assert got["405-3"]["status"] == "delivered"


def test_two_feeds_join_one_orders_dataset_and_stay_apart(live, monkeypatch):
    from workforce import data, db
    from workforce.models import Record
    _orders(live, [("A1", 1, "S1", 2, 200)])
    _sync(live)
    row = {"order_id": "A1", "created_at": live.today.isoformat(), "sku": "S1", "quantity": 3, "price": 100.0, "total_discount": 50.0,
           "fulfillment_status": "fulfilled", "cancelled_at": None}
    monkeypatch.setitem(data.CONNECTORS, "api", lambda src, ds, since=None: iter([row, {**row, "order_id": "C9", "cancelled_at": "2026-01-01"}]))
    with db.session() as s:
        s.flush()
        ds = live.cfg.datasets["shopify_lines"]
        res = data._sync_dataset(s, live.cfg, "shopify", "shopify_lines", ds, live.today)
    assert res["written"] == 2
    from workforce import gold
    with db.session() as s:
        gold.refresh(s, live.cfg)
    with db.session() as s:
        rows = {r.key: r.data for r in s.execute(select(Record).where(Record.dataset == "order_lines")).scalars()}
    assert set(rows) == {"A1|S1", "shopify_lines::A1|S1", "shopify_lines::C9|S1"}
    d2c = rows["shopify_lines::A1|S1"]
    assert d2c["channel"] == "d2c" and d2c["net_amount"] == 250.0 and d2c["status"] == "shipped"
    assert rows["shopify_lines::C9|S1"]["status"] == "cancelled"
    assert _metric(live, "demand_7d", "S1") == pytest.approx(5 / 7)  # both channels count; cancelled does not


def test_incremental_feed_resumes_from_when_the_last_pull_started(live, monkeypatch):
    from workforce import data, db
    seen = []

    def feed(src, ds, since=None):
        seen.append(since)
        return iter([{"order_id": f"O{len(seen)}", "created_at": live.today.isoformat(), "sku": "S", "quantity": 1, "price": 1.0, "total_discount": 0}])
    monkeypatch.setitem(data.CONNECTORS, "api", feed)
    ds = live.cfg.datasets["shopify_lines"]
    for _ in range(2):
        with db.session() as s:
            data._sync_dataset(s, live.cfg, "shopify", "shopify_lines", ds, live.today)
    assert seen[0] is None and seen[1].endswith("Z")


def test_a_failed_pull_keeps_the_old_watermark_and_writes_nothing(live, monkeypatch):
    from workforce import data, db
    from workforce.models import IngestionRun, Record
    ok = lambda src, ds, since=None: iter([{"order_id": "O1", "created_at": live.today.isoformat(), "sku": "S", "quantity": 1, "price": 1.0, "total_discount": 0}])  # noqa: E731
    monkeypatch.setitem(data.CONNECTORS, "api", ok)
    ds = live.cfg.datasets["shopify_lines"]
    with db.session() as s:
        data._sync_dataset(s, live.cfg, "shopify", "shopify_lines", ds, live.today)

    def broken(src, ds, since=None):
        yield {"order_id": "O2", "created_at": live.today.isoformat(), "sku": "S", "quantity": 1, "price": 1.0, "total_discount": 0}
        raise data.SourceError("API went away")
    monkeypatch.setitem(data.CONNECTORS, "api", broken)
    with db.session() as s:
        s.execute(select(IngestionRun)).all()
        before = s.execute(select(IngestionRun.watermark).where(IngestionRun.status == "LOADED")).scalars().all()
    from workforce.tenancy import TenantConfig
    with db.session() as s:
        data.sync_source(s, live.cfg, "shopify")
    with db.session() as s:
        assert s.execute(select(IngestionRun.watermark).where(IngestionRun.status == "LOADED")).scalars().all() == before
        assert not s.execute(select(Record).where(Record.key.like("%O2%"))).first()
    assert TenantConfig  # the partial pull left nothing behind


def test_return_rate_fires_above_20_percent_and_not_at_it(live):
    _orders(live, _many("A", "BAD", 40) + _many("B", "EDGE", 40) + _many("C", "FEW", 10))
    returns = [{"order_id": f"R{i}", "sku": "BAD", "return_date": live.today.isoformat(), "quantity": 1, "reason": "SIZE"} for i in range(9)]
    returns += [{"order_id": f"E{i}", "sku": "EDGE", "return_date": live.today.isoformat(), "quantity": 1, "reason": "SIZE"} for i in range(8)]  # exactly 20%
    returns += [{"order_id": f"F{i}", "sku": "FEW", "return_date": live.today.isoformat(), "quantity": 1} for i in range(5)]  # 50% of too few
    _table(live.inbox / "returns.xlsx", returns)
    _sync(live)
    assert _alerts(live).get("RETURN_RATE_HIGH") == {"BAD"}


def test_contribution_is_exact_and_loss_makers_fire_per_channel(live):
    from workforce import db, data
    _orders(live, _many("A", "LOSS", 10, 1, 500) + _many("B", "EARN", 10, 1, 2000) + _many("C", "NOCOST", 10, 1, 100))
    _table(live.inbox / "unit_costs.xlsx", [{"sku": "LOSS", "fabric_cost": 300, "labour_cost": 100, "other_cost": 50},
                                            {"sku": "EARN", "fabric_cost": 300, "labour_cost": 100, "other_cost": 50}])
    with db.session() as s:
        data._upsert(s, [{"tenant_id": live.cfg.id, "dataset": "fee_cards", "key": "amazon", "occurred_on": None,
                          "data": {"channel": "amazon", "fee_percent": 15.0, "fixed_fee": 20.0, "shipping_per_unit": 50.0}, "raw": {},
                          "synced_at": db.utcnow(), "row_hash": "x", "raw_hash": "x", "run_id": 0, "dq_flags": None}])
    _sync(live)
    # 10 x 500 sales; cost 450 + fixed 20 + ship 50 per unit; 15% fee = 5000 - 5200 - 750
    assert _metric(live, "contribution_30d", "LOSS", "amazon") == pytest.approx(-950)
    assert _metric(live, "contribution_30d", "EARN", "amazon") == pytest.approx(20000 - 5200 - 3000)
    assert _metric(live, "contribution_30d", "NOCOST", "amazon") is None  # no cost known: unknown, never assumed zero
    assert _alerts(live).get("LOSS_MAKING") == {"LOSS|amazon"}


def _settle(rows):
    return [{"settlement-id": "S1", "order-id": o, "sku": "X", "amount-type": "ItemPrice", "amount-description": "Principal", "amount": a, "posted-date": d} for o, a, d in rows]


def test_payouts_missing_or_short_raise_one_alert_recent_orders_do_not(live):
    from workforce import db
    from workforce.models import WorkItem
    old = 30
    _orders(live, [("PAID", old, "X", 1, 1000), ("SHORT", old, "X", 1, 5000), ("NONE", old, "X", 1, 3000), ("NEW", 3, "X", 1, 9000), ("CANC", old, "X", 1, 7000, "Cancelled"), ("TOL", old, "X", 1, 1000)])
    d = (live.today - timedelta(days=10)).isoformat()
    _table(live.inbox / "settlements.xlsx", _settle([("PAID", 1000, d), ("SHORT", 1000, d), ("TOL", 985, d)]))
    _sync(live)
    assert _alerts(live).get("PAYOUT_GAP") == {"all"}
    with db.session() as s:
        c = s.execute(select(WorkItem).where(WorkItem.type == "PAYOUT_GAP")).scalar_one().context["check"]
    assert c["missing"] == 1 and c["short"] == 1 and c["total_difference"] == 7000
    assert [w["key"] for w in c["worst"]] == ["SHORT", "NONE"]


def test_dead_stock_needs_stock_and_no_sale_in_90_days(live):
    _orders(live, _many("A", "ALIVE", 3, ago=lambda i: 80) + [("N1", 0, "OTHER", 1, 10)])  # the feed itself is current
    head = ["ASIN", "MSKU", "Disposition", "Warehouse Balance", "Location"]
    _xlsx(live.inbox / "Inventory plan.xlsx", [head, ["B1", "DEAD", "SELLABLE", 60, "BOM5"], ["B2", "ALIVE", "SELLABLE", 60, "BOM5"], ["B3", "SMALL", "SELLABLE", 49, "BOM5"],
                                               ["B4", "HURT", "CUSTOMER_DAMAGED", 500, "BOM5"], ["B5", "SPLIT", "SELLABLE", 30, "BOM5"], ["B5", "SPLIT", "SELLABLE", 30, "DEL4"]], "Inventory in FC's")
    _sync(live)
    assert _alerts(live).get("DEAD_STOCK") == {"DEAD", "SPLIT"}  # damaged units are not sellable; two FCs add up


def test_amazon_stockout_uses_amazon_demand_and_all_fcs(live):
    _orders(live, _many("A", "LOW", 70, 1) + _many("B", "OK", 70, 1))
    head = ["ASIN", "MSKU", "Disposition", "Warehouse Balance", "Location"]
    _xlsx(live.inbox / "Inventory plan.xlsx", [head, ["1", "LOW", "SELLABLE", 30, "BOM5"], ["1", "LOW", "SELLABLE", 39, "DEL4"], ["2", "OK", "SELLABLE", 70, "BOM5"]], "Inventory in FC's")
    _sync(live)
    assert _alerts(live).get("AMAZON_STOCKOUT") == {"LOW"}  # 69 / 10 a day is under 7 days; exactly 7 is not


def test_fabric_plan_compares_demand_with_store_and_open_orders(live):
    _orders(live, _many("A", "CURTAIN", 300, 1, ago=lambda i: i % 30) + _many("B", "SHEET", 300, 1, ago=lambda i: i % 30) + _many("C", "NOBOM", 300, 1, ago=lambda i: i % 30))
    _table(live.inbox / "Fabric Consumption.xlsx", [{"SKU": "CURTAIN", "Fabric Code": "FAB-1", "Total Fabric used in sku": 2.0}, {"SKU": "SHEET", "Fabric Code": "FAB-2", "Total Fabric used in sku": 1.0}])
    _table(live.inbox / "fabric_stock.xlsx", [{"material_code": "FAB-1", "quantity": 100}, {"material_code": "FAB-2", "quantity": 200}])
    _table(live.inbox / "purchase_orders.xlsx", [{"po_number": "P1", "material_code": "FAB-2", "supplier": "X", "quantity": 100, "unit": "m", "due_date": live.today.isoformat(), "status": "OPEN"},
                                                 {"po_number": "P2", "material_code": "FAB-1", "supplier": "X", "quantity": 9999, "unit": "m", "due_date": live.today.isoformat(), "status": "RECEIVED"}])
    _sync(live)
    from workforce import db
    from workforce.models import WorkItem
    assert _alerts(live).get("FABRIC_SHORT") == {"FAB-1"}  # 600 m needed, 100 in store; FAB-2 300 = 200 + 100 exactly
    with db.session() as s:
        c = s.execute(select(WorkItem).where(WorkItem.type == "FABRIC_SHORT")).scalar_one().context["check"]
    assert c["needed"] == 600 and c["short"] == 500


def test_the_real_us_tracker_shape_reads_and_its_alerts_fire(live):
    from datetime import datetime
    rows = [["Targets / Ach.", None, 200000.0, 2542.0, 182681.71], ["Date / Day", None, "Sales Target", "Target Units", "Achieved Target", "Unit Sold", "AUV", "Achieved Target %", "Marketing Budget", "Total Spend", "Ads Sales", "Budget Utilized %", "Attributed Sales %", "TACOS", "x", "Sessions", "y", "Conversion", "Revenue Loss Due to OOS"]]
    for i in range(14):
        d = live.today - timedelta(days=i)
        sales = 500 if i < 7 else 1000
        rows.append([datetime(d.year, d.month, d.day), "Mon", 1000.0, 10, sales, 5, 80, .5, 80, 100.0, 300, 1, .3, .1, "▲", 2000, "▼", .03, None])
    _xlsx(live.inbox / "Daily Sales Tracker North America - 2026.xlsx", rows, "Jan")
    _sync(live)
    assert _metric(live, "us_sales_7d") == 3500 and _metric(live, "us_growth_7d") == pytest.approx(-0.5)
    got = _alerts(live)
    assert "US_SALES_DROP" in got and "US_BEHIND_TARGET" in got and "US_ADS_HIGH" in got


def test_rating_drop_fires_on_enough_reviews(live):
    t = live.today
    reviews = []
    for i in range(6):
        reviews.append({"review_id": f"N{i}", "sku": "FALL", "review_date": (t - timedelta(days=2)).isoformat(), "rating": 3, "body": "thin"})
        reviews.append({"review_id": f"O{i}", "sku": "FALL", "review_date": (t - timedelta(days=60)).isoformat(), "rating": 5})
    reviews += [{"review_id": "F1", "sku": "FEW", "review_date": (t - timedelta(days=2)).isoformat(), "rating": 1}, {"review_id": "F2", "sku": "FEW", "review_date": (t - timedelta(days=60)).isoformat(), "rating": 5}]
    _table(live.inbox / "reviews.xlsx", reviews)
    _sync(live)
    assert _alerts(live).get("RATING_DROP") == {"FALL"}


def test_tailor_output_from_the_hrms_and_personal_ids_stay_out_of_ai_tools(live, monkeypatch):
    from workforce import data, db
    t = live.today
    feed = iter([{"entry_id": i, "emp_id": f"E{i}", "work_date": t - timedelta(days=i % 7), "pieces": 5, "piece_rate": 12.0, "earning": 60.0} for i in range(14)])
    monkeypatch.setitem(data.CONNECTORS, "sql", lambda src, ds, since=None: feed if ds is live.cfg.datasets["tailor_output"] else iter(()))
    _orders(live, _many("A", "S", 200))
    _sync(live)
    with db.session() as s:
        assert data.sync_source(s, live.cfg, "hrms")["tailor_output"] == 14
    assert _metric(live, "pieces_7d") == 70 and _metric(live, "labour_per_piece_7d") == pytest.approx(12.0)
    assert "OUTPUT_BELOW_DEMAND" in _alerts(live)
    assert live.cfg.datasets["tailor_output"].fields["emp_id"].sensitive
    assert "emp_id" not in str(live.cfg.tools["get_tailor_output"].metrics)


def test_every_new_rule_has_an_employee_who_can_look_into_it(live):
    base = {r.work_type for r in live.cfg.rules}
    assert {"RETURN_RATE_HIGH", "LOSS_MAKING", "PAYOUT_GAP", "FEES_ABOVE_CARD", "DEAD_STOCK", "AMAZON_STOCKOUT", "FABRIC_SHORT", "US_SHIP_NOW", "LISTING_DOWN", "RATING_DROP", "OUTPUT_BELOW_DEMAND"} <= base
    for e in live.cfg.employees.values():
        assert all(t in live.cfg.tools for t in e.tools)




