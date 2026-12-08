"""Rollups must give exactly what the row-by-row engine gives, recompute only what changed, and step aside when unsure."""
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from conftest import stockout_scenario, write_csv
from test_demo_companies import COMPANIES, demo  # noqa: F401


def _both(s, cfg):
    """Every metric from rollups, and again with rollups switched off."""
    from workforce import gold
    from workforce.metrics import MetricEngine
    assert gold.ready(s, cfg), "rollups should be built by the sync"
    fast = MetricEngine(s, cfg)
    slow = MetricEngine(s, cfg)
    slow._gold = set()
    return {n: fast.values(n, True) for n in cfg.metrics}, {n: slow.values(n, True) for n in cfg.metrics}


@pytest.mark.parametrize("tenant", COMPANIES)
def test_rollups_equal_the_row_by_row_engine_for_every_metric_of_every_company(demo, tenant):  # noqa: F811
    from workforce import db
    with db.session() as s:
        fast, slow = _both(s, demo[tenant])
    for name in fast:
        assert set(fast[name]) == set(slow[name]), name
        for g, v in fast[name].items():
            assert v == pytest.approx(slow[name][g], abs=1e-6) if v is not None else slow[name][g] is None, (name, g)


def _sync(env):
    from workforce import data, db
    with db.session() as s:
        return data.sync_source(s, env.cfg, "exports")


def _lines(t, days=10):
    return [{"order_id": f"O{d}", "line_no": 1, "order_date": (t - timedelta(days=d)).isoformat(), "channel": "d2c", "sku": "S1",
             "quantity": 2, "net_amount": 100.5, "status": "delivered", "customer_email": ""} for d in range(days)]


def test_only_the_changed_day_is_recomputed(env, monkeypatch):
    from workforce import data, db, gold
    t = data.today(env.cfg)
    rows = _lines(t)
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)
    seen = []
    real = gold._compute_day
    monkeypatch.setattr(gold, "_compute_day", lambda db_, cfg, ds, names, day: (seen.append((ds, day)), real(db_, cfg, ds, names, day))[1])
    rows[3]["quantity"] = 7
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)
    assert seen == [("order_lines", t - timedelta(days=3))]
    from workforce.metrics import MetricEngine
    with db.session() as s:
        assert MetricEngine(s, env.cfg).for_group("demand_7d", "sku", "S1") == pytest.approx((2 * 6 + 7) / 7, abs=1e-4)


def test_nothing_changed_nothing_recomputed(env, monkeypatch):
    from workforce import data, gold
    write_csv(env.exports / "order_lines.csv", _lines(data.today(env.cfg)))
    _sync(env)
    monkeypatch.setattr(gold, "_compute_day", lambda *a: pytest.fail("no day should be recomputed"))
    _sync(env)


def test_a_changed_metric_definition_rebuilds_that_metric_only(env):
    from workforce import data, db, gold
    from workforce.models import GoldState
    from workforce.tenancy import TenantConfig
    write_csv(env.exports / "order_lines.csv", _lines(data.today(env.cfg)))
    _sync(env)
    dump = env.cfg.model_dump(mode="json")
    dump["metrics"]["demand_7d"]["where"] = {"status": ["delivered"]}
    cfg = TenantConfig.model_validate(dump)
    with db.session() as s:
        assert "demand_7d" not in gold.ready(s, cfg)  # read from rows until rebuilt: slower, never wrong
        assert "demand_30d" in gold.ready(s, cfg)
    with db.session() as s:
        assert gold.refresh(s, cfg)["rebuilt"] == 1
    with db.session() as s:
        assert "demand_7d" in gold.ready(s, cfg)
        assert s.execute(select(func.count()).select_from(GoldState)).scalar() > 1


def test_pending_days_make_figures_come_from_the_rows(env):
    from workforce import data, db, gold
    from workforce.metrics import MetricEngine
    from workforce.models import Record
    t = data.today(env.cfg)
    write_csv(env.exports / "order_lines.csv", _lines(t))
    _sync(env)
    with db.session() as s:
        rec = s.execute(select(Record).where(Record.dataset == "order_lines", Record.key == "O0|1")).scalar_one()
        rec.data = {**rec.data, "quantity": 100}
        data.mark_dirty(s, "homemonde", "order_lines", [t])
    with db.session() as s:
        assert "demand_7d" not in gold.ready(s, env.cfg)
        assert MetricEngine(s, env.cfg).for_group("demand_7d", "sku", "S1") == pytest.approx((100 + 2 * 6) / 7, abs=1e-4)


def test_a_full_scenario_alerts_the_same_with_rollups(env):
    from workforce import db, rules
    stockout_scenario(env.exports, env.cfg)
    _sync(env)
    with db.session() as s:
        assert rules.evaluate(s, env.cfg) == 1
