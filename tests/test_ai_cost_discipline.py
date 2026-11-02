"""Cost discipline: identical evidence reuses the earlier explanation, the monthly cost report adds up, and alerts below
ai.auto_explain are explained in one capped nightly batch."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from conftest import stockout_scenario, text, use_fake, write_csv
from test_cost_controls import _ai, _run
from test_workforce import _item, _stockout_script, _sync_and_rules


def _first_and_repeat(env):
    """An explained alert aged past its cooldown, and the same alert raised again with the same figures."""
    from workforce import actions, db, rules
    from workforce.models import Approval, User, WorkItem
    stockout_scenario(env.exports, env.cfg)
    _sync_and_rules(env)
    use_fake(_stockout_script())
    first = _run(env, env.cfg)
    with db.session() as s:
        owner = User(tenant_id="homemonde", email="o@x.in", name="Founder", role="owner", password_hash="x")
        s.add(owner)
        s.flush()
        ap = s.execute(select(Approval).where(Approval.work_id == first)).scalar_one()
        actions.decide(s, env.cfg, ap.id, owner, "REJECTED", reason="buying elsewhere")
        s.get(WorkItem, ("homemonde", first)).created_at = db.utcnow() - timedelta(hours=25)
    with db.session() as s:
        assert rules.evaluate(s, env.cfg) == 1
    return first


# ---------------------------------------------------------------- evidence hash

def test_the_evidence_hash_changes_with_figures_rule_version_and_prompt_only():
    from workforce import costs
    pack = {"sellable_units": {"value": 280, "label": "Sellable", "unit": "units", "version": "1.2"}}
    ctx = {"rule": {"id": "r", "version": "1.0"}, "group": "HM-1", "evidence_pack": pack}
    base = costs.evidence_hash(ctx, "prompt-a")
    assert base == costs.evidence_hash({**ctx, "note": "unrelated", "attempt": 3}, "prompt-a")
    assert base == costs.evidence_hash({**ctx, "evidence_pack": dict(reversed(list(pack.items())))}, "prompt-a")
    assert base != costs.evidence_hash(ctx, "prompt-b")
    assert base != costs.evidence_hash({**ctx, "rule": {"id": "r", "version": "1.1"}}, "prompt-a")
    assert base != costs.evidence_hash({**ctx, "group": "HM-2"}, "prompt-a")
    assert base != costs.evidence_hash({**ctx, "evidence_pack": {"sellable_units": {**pack["sellable_units"], "value": 281}}}, "prompt-a")
    assert costs.evidence_hash({"rule": {"id": "r"}, "group": "HM-1"}, "prompt-a") is None


def test_the_hash_of_a_deterministic_check_ignores_which_records_were_kept():
    from workforce import costs
    check = {"kind": "three_way_match", "invoice": "A-1", "amount_at_risk": 100.0, "record_ids": [1, 2]}
    a = costs.evidence_hash({"rule": {"id": "r"}, "group": "A-1", "check": check}, "p")
    assert a == costs.evidence_hash({"rule": {"id": "r"}, "group": "A-1", "check": {**check, "record_ids": [7]}}, "p")
    assert a != costs.evidence_hash({"rule": {"id": "r"}, "group": "A-1", "check": {**check, "amount_at_risk": 101.0}}, "p")


# ---------------------------------------------------------------- exact-evidence cache

def test_identical_evidence_reuses_the_whole_explanation_without_a_model_call(env):
    from workforce import db
    from workforce.models import Approval, Event, Evidence
    first = _first_and_repeat(env)
    before = _item(first).finding
    fake = use_fake([])
    again = _run(env, env.cfg)
    f = _item(again).finding
    assert fake.calls == [] and f["repeat_of"] == first and f["exact_reuse"] is True and f["ai"] is True
    assert f["headline"] == before["headline"]
    assert [s["text"] for s in f["statements"]] == [s["text"] for s in before["statements"]]  # the explanation, not just the figures
    assert f["model"] == before["model"] and f["explain_available"] and len(f["evidence_hash"]) == 64
    assert any(first in u for u in f["unknowns"]) and any("reused" in b for b in f["quality_basis"])
    with db.session() as s:
        cited = {r for st in f["statements"] for r in st["refs"]}
        have = {e.ref: e for e in s.execute(select(Evidence).where(Evidence.work_id == again)).scalars()}
        assert cited <= set(have)  # every claim still has its evidence to drill into
        assert have["E1"].source.startswith(f"Reused from {first}")
        event = s.execute(select(Event).where(Event.type == "EXPLANATION_REUSED", Event.work_id == again)).scalar_one()
        assert event.payload["exact"] is True and event.payload["repeat_of"] == first


def test_a_reused_explanation_never_proposes_its_action_again(env):
    from workforce import db
    from workforce.models import Approval
    first = _first_and_repeat(env)
    use_fake([])
    again = _run(env, env.cfg)
    it = _item(again)
    assert it.status == "COMPLETED" and it.finding["recommendation"] is None
    assert it.finding["earlier_recommendation"]["action"] == "create_purchase_request"
    with db.session() as s:
        assert [a.work_id for a in s.execute(select(Approval)).scalars()] == [first]


def test_explain_on_a_reused_answer_pays_for_a_fresh_one(env):
    from workforce import db, runtime
    from workforce.models import User, WorkItem
    _first_and_repeat(env)
    use_fake([])
    again = _run(env, env.cfg)
    with db.session() as s:
        runtime.request_explanation(s, env.cfg, s.get(WorkItem, ("homemonde", again)), User(id=1, name="Founder"))
    fake = use_fake([lambda kw: [text({"outcome": "FINDING", "headline": "HM-204 will run out soon", "evidence_quality": "CONFIRMED", "impact": "", "unknowns": [],
                                       "statements": [{"kind": "FACT", "text": "Stock of HM-204 is low.", "refs": ["M1"]}],
                                       "recommendation": {"action": "none", "summary": "", "rationale": "", "params": [], "refs": []}})]])
    assert _run(env, env.cfg) == again
    assert fake.calls and "repeat_of" not in _item(again).finding
    assert "evidence_from_previous_round" in fake.calls[0]["messages"][0]["content"]  # what was reused is shown to the model


def test_a_new_prompt_means_a_new_explanation(env, monkeypatch):
    from workforce import runtime
    _first_and_repeat(env)
    monkeypatch.setattr(runtime, "CHARTER", runtime.CHARTER + "\n- Be even more careful.")
    fake = use_fake([])
    again = _run(env, env.cfg)
    f = _item(again).finding
    assert fake.calls == [] and "exact_reuse" not in f and f["ai"] is False  # only the tolerance-based pointer applies now


def test_a_new_rule_version_means_a_new_explanation(env):
    from workforce import db
    from workforce.models import WorkItem
    first = _first_and_repeat(env)
    with db.session() as s:
        it = s.get(WorkItem, ("homemonde", first))
        it.context = {**it.context, "rule": {**it.context["rule"], "version": "0.9"}}
    use_fake([])
    assert "exact_reuse" not in _item(_run(env, env.cfg)).finding


def test_a_new_model_means_a_new_explanation(env):
    from workforce.tenancy import ModelRoute
    _first_and_repeat(env)
    use_fake([])
    cfg = _ai(env, strong=ModelRoute(provider="anthropic", model="claude-opus-5-5"))
    assert "exact_reuse" not in _item(_run(env, cfg)).finding


def test_figures_that_moved_at_all_are_not_an_exact_match(env):
    from workforce import db
    from workforce.models import WorkItem
    first = _first_and_repeat(env)
    with db.session() as s:
        it = s.get(WorkItem, ("homemonde", first))
        pack = dict(it.context["evidence_pack"])
        pack["sellable_units"] = {**pack["sellable_units"], "value": pack["sellable_units"]["value"] + 1}
        it.context = {**it.context, "evidence_pack": pack}
    use_fake([])
    assert "exact_reuse" not in _item(_run(env, env.cfg)).finding  # within tolerance, so the older pointer still applies


def test_an_explanation_older_than_the_window_is_not_reused(env, monkeypatch):
    from workforce import db, evals
    from workforce.models import WorkItem
    first = _first_and_repeat(env)
    with db.session() as s:
        s.get(WorkItem, ("homemonde", first)).created_at = db.utcnow() - timedelta(days=31)
    fake = use_fake(_stockout_script())
    assert "exact_reuse" not in _item(_run(env, env.cfg)).finding
    assert fake.calls  # past 30 days nothing is reused at all
    assert evals.settings("homemonde")["exact_reuse_days"] == 30


def test_a_company_that_switched_reuse_off_pays_every_time(env):
    _first_and_repeat(env)
    fake = use_fake(_stockout_script())
    assert "repeat_of" not in _item(_run(env, _ai(env, reuse_unchanged_days=0))).finding
    assert fake.calls


def test_old_data_is_never_answered_from_the_cache(env):
    from workforce import db
    from workforce.models import Evidence, WorkItem
    first = _first_and_repeat(env)
    with db.session() as s:  # the repeat's figures are identical, but its data has gone out of date
        repeat = s.execute(select(WorkItem).where(WorkItem.id != first, WorkItem.parent_id.is_(None), WorkItem.status == "QUEUED")).scalars().first()
        repeat_id = repeat.id
        s.add(Evidence(tenant_id="homemonde", work_id=repeat_id, ref="M1", kind="metric", employee=repeat.employee, name="stock_coverage_days",
                       args={}, result={"value": 1, "label": "x", "unit": "days", "version": "1"}, freshness="STALE"))
    use_fake([])
    assert "exact_reuse" not in _item(_run(env, env.cfg)).finding


def test_figures_only_alerts_also_get_a_cached_explanation_when_there_is_one(env):
    _first_and_repeat(env)
    fake = use_fake([])
    again = _run(env, _ai(env, auto_explain=["CRITICAL"]))  # HIGH is below auto_explain now, and it still costs nothing
    f = _item(again).finding
    assert fake.calls == [] and f["exact_reuse"] is True and f["ai"] is True


def test_an_answer_judged_wrong_is_never_reused(env):
    from workforce import db, quality
    from workforce.models import User
    first = _first_and_repeat(env)
    with db.session() as s:
        quality.review(s, env.cfg, first, s.execute(select(User)).scalars().first(), "WRONG", "the batch was released")
    use_fake([])
    assert "exact_reuse" not in _item(_run(env, env.cfg)).finding


def test_a_reused_answer_is_never_itself_the_source_of_a_reuse(env):
    from workforce import db, rules
    from workforce.models import WorkItem
    first = _first_and_repeat(env)
    use_fake([])
    second = _run(env, env.cfg)
    with db.session() as s:
        s.get(WorkItem, ("homemonde", second)).created_at = db.utcnow() - timedelta(hours=25)
    with db.session() as s:
        assert rules.evaluate(s, env.cfg) == 1
    third = _run(env, env.cfg)
    assert _item(third).finding["repeat_of"] == first  # always the answer that was paid for


# ---------------------------------------------------------------- a bug the golden set found

def test_an_invoice_with_no_quantity_still_reports_its_facts_when_the_ai_is_down(env, monkeypatch):
    """Raised on purpose ("it cannot be checked"), but the figures-only finding used to crash on the missing quantity."""
    from workforce import quality, runtime
    facts = runtime._check_facts({"kind": "three_way_match", "invoice": "A-1", "supplier": "S", "po_number": "PO-1", "billed_quantity": None,
                                  "billed_unit_price": None, "ordered_quantity": None, "order_unit_price": None, "received_quantity": 0, "receipts": 0}, "INR")
    assert facts[0] == "Invoice A-1 from S bills an unstated quantity against order PO-1."
    sc = {"id": "no_quantity", "datasets": {"supplier_invoices": [
        {"voucher_id": "V-1", "invoice_number": "A-1", "supplier": "S", "po_number": "PO-1", "total_amount": 5000, "invoice_date": "today", "status": "OPEN"}]},
        "expect": {"work": [{"type": "INVOICE_MISMATCH", "group": "A-1"}]}}
    monkeypatch.setattr(quality, "load_suite", lambda slug: [sc])
    _, res = quality.run_suite("homemonde")  # no credentials: this is the path that crashed
    assert res[0].status == "PASSED", res[0].checks


# ---------------------------------------------------------------- monthly cost report

def _usage(s, when, cost=0.5, employee="inventory_ai", task="investigation", tier="strong", model="claude-sonnet-5-5", prompt="abc", tokens=(100, 10, 5, 1)):
    from workforce.models import LlmUsage
    s.add(LlmUsage(tenant_id="homemonde", employee=employee, task=task, tier=tier, provider="anthropic", model=model, prompt_version=prompt,
                   input_tokens=tokens[0], output_tokens=tokens[1], cache_read_tokens=tokens[2], cache_write_tokens=tokens[3], cost_usd=cost, created_at=when))


def _alert(s, env, key, finding, when=datetime(2026, 10, 15), origin="rule"):
    from workforce import work
    item = work.create(s, env.cfg, employee="inventory_ai", type_="STOCKOUT_RISK", title="t", origin=origin, dedupe_key=key)
    item.finding, item.created_at = finding, when


def test_cost_report_adds_up_by_every_dimension_and_stays_inside_the_month(env):
    from workforce import costs, db
    with db.session() as s:
        _usage(s, datetime(2026, 10, 1, 0, 0))  # the first moment of the month counts
        _usage(s, datetime(2026, 10, 31, 23, 59), cost=0.25, employee="finance_ai", tier="premium", model="claude-opus-5-5", prompt="def")
        _usage(s, datetime(2026, 10, 10), cost=None, task="brief", tier="cheap", model="other-model", prompt=None)
        _usage(s, datetime(2026, 9, 30, 23, 59), cost=100)  # the months either side do not
        _usage(s, datetime(2026, 11, 1, 0, 0), cost=100)
    with db.session() as s:
        r = costs.report(s, "homemonde", "2026-10")
    t = r["total"]
    assert t["calls"] == 3 and t["cost_usd"] == 0.75 and t["input_tokens"] == 300 and t["output_tokens"] == 30
    assert t["cached_tokens"] == 18 and t["unpriced_calls"] == 1
    assert r["by"]["employee"]["inventory_ai"]["cost_usd"] == 0.5 and r["by"]["employee"]["finance_ai"]["cost_usd"] == 0.25
    assert r["by"]["task"]["brief"]["calls"] == 1 and r["by"]["tier"]["premium"]["cost_usd"] == 0.25
    assert r["by"]["model"]["claude-opus-5-5"]["cost_usd"] == 0.25 and r["by"]["model"]["other-model"]["unpriced_calls"] == 1
    assert r["by"]["prompt_version"]["def"]["cost_usd"] == 0.25 and r["by"]["prompt_version"]["not recorded"]["calls"] == 1
    for dim in r["by"].values():
        assert sum(b["calls"] for b in dim.values()) == 3
        assert sum(b["cost_usd"] for b in dim.values()) == pytest.approx(0.75)


def test_cost_report_counts_the_share_of_explanations_reused(env):
    from workforce import costs, db
    with db.session() as s:
        _alert(s, env, "a", {"ai": True})
        _alert(s, env, "b", {"ai": True, "repeat_of": "X", "exact_reuse": True})
        _alert(s, env, "c", {"ai": False, "repeat_of": "X"})
        _alert(s, env, "d", {"ai": True})
        _alert(s, env, "e", {"ai": False, "explain_available": True})
        _alert(s, env, "f", None)  # not finished
        _alert(s, env, "g", {"ai": True}, origin="question")  # questions are not alerts
        _alert(s, env, "h", {"ai": True}, when=datetime(2026, 9, 15))
    with db.session() as s:
        e = costs.report(s, "homemonde", "2026-10")["explanations"]
    assert e == {"explained": 2, "reused": 2, "figures_only": 1, "reused_share": 0.5}


def test_cost_report_for_an_empty_month_and_a_bad_month(env):
    from workforce import costs, db
    with db.session() as s:
        r = costs.report(s, "homemonde", "2026-02")
        assert r["total"]["calls"] == 0 and r["explanations"]["reused_share"] is None
        assert "not measured" in costs.report_text(r)
        for bad in ("2026", "2026-13", "October"):
            with pytest.raises(ValueError, match="YYYY-MM"):
                costs.report(s, "homemonde", bad)


def test_cost_report_only_reads_its_own_company(env):
    from workforce import costs, db
    from workforce.models import LlmUsage, Tenant
    with db.session() as s:
        s.add(Tenant(id="other", name="Other"))
        s.flush()
        s.add(LlmUsage(tenant_id="other", employee="e", model="m", cost_usd=9, created_at=datetime(2026, 10, 2)))
    with db.session() as s:
        assert costs.report(s, "homemonde", "2026-10")["total"]["calls"] == 0


def test_cost_report_command(env, capsys):
    import json

    from workforce import cli, db
    with db.session() as s:
        _usage(s, datetime(2026, 10, 5))
    cli.main(["cost-report", "--tenant", "homemonde", "--month", "2026-10"])
    out = capsys.readouterr().out
    assert "AI cost for homemonde, 2026-10: $0.5000 over 1 calls" in out and "By prompt version" in out and "inventory_ai" in out
    cli.main(["cost-report", "--tenant", "homemonde", "--month", "2026-10", "--json"])
    assert json.loads(capsys.readouterr().out)["total"]["cost_usd"] == 0.5
    with pytest.raises(SystemExit, match="YYYY-MM"):
        cli.main(["cost-report", "--tenant", "homemonde", "--month", "soon"])


def test_a_real_explanation_is_recorded_with_its_prompt_in_the_report(env):
    from workforce import costs, db
    stockout_scenario(env.exports, env.cfg)
    _sync_and_rules(env)
    use_fake(_stockout_script())
    wid = _run(env, env.cfg)
    month = db.utcnow().strftime("%Y-%m")
    with db.session() as s:
        r = costs.report(s, "homemonde", month)
    assert list(r["by"]["prompt_version"]) == _item(wid).finding["versions"]["prompts"]
    assert r["explanations"]["explained"] == 1


# ---------------------------------------------------------------- nightly batch

NIGHT = datetime(2026, 11, 1, 21, 0)  # 02:30 in Jaipur (UTC+5:30)
DAY = datetime(2026, 11, 2, 6, 0)  # 11:30 in Jaipur


def _waiting(s, env, key, priority="LOW", when=None, **finding):
    from workforce import work
    item = work.create(s, env.cfg, employee="sales_ai", type_="CHANNEL_GROWTH", title=key, origin="rule", rule_id="channel_growth", priority=priority, dedupe_key=key)
    item.status = "COMPLETED"
    item.created_at = when or NIGHT - timedelta(hours=3)
    item.finding = {"outcome": "FINDING", "headline": key, "statements": [], "evidence_quality": "CONFIRMED", "ai": False, "explain_available": True, **finding}
    return item.id


@pytest.fixture
def nightly_on(monkeypatch):
    """The pack ships with the nightly batch off; these tests switch it on as an owner would."""
    from workforce import evals
    real = evals.settings
    monkeypatch.setattr(evals, "settings", lambda slug: {**real(slug), "nightly_explain": {
        "priorities": ["MEDIUM", "LOW"], "hour": 2, "max_per_night": 3, "lookback_hours": 48}})


def _nightly(env, now=NIGHT):
    from workforce import costs, db
    use_fake([])  # credentials present; no call is made here
    with db.session() as s:
        return costs.nightly_explain(s, env.cfg, now)


def test_nightly_batch_queues_figures_only_alerts_in_the_listed_priorities(env, nightly_on):
    from workforce import db
    from workforce.models import Event, WorkItem
    with db.session() as s:
        low = _waiting(s, env, "low")
        medium = _waiting(s, env, "medium", priority="MEDIUM")
        high = _waiting(s, env, "high", priority="HIGH")
        answered = _waiting(s, env, "answered", ai=True, explain_available=False)
        pointer = _waiting(s, env, "pointer", repeat_of="X")
        old = _waiting(s, env, "old", when=NIGHT - timedelta(hours=49))
    assert _nightly(env) == 2
    with db.session() as s:
        status = lambda w: s.get(WorkItem, ("homemonde", w)).status  # noqa: E731
        assert status(low) == "QUEUED" and status(medium) == "QUEUED"
        assert s.get(WorkItem, ("homemonde", low)).context["explain_requested"] is True
        assert [status(w) for w in (high, answered, pointer, old)] == ["COMPLETED"] * 4
        assert s.execute(select(Event).where(Event.type == "NIGHTLY_EXPLAIN")).scalar_one().payload["queued"] == 2


def test_nightly_batch_runs_once_a_night_in_its_hour_up_to_its_cap(env, nightly_on):
    from workforce import db
    from workforce.models import Event
    with db.session() as s:
        ids = [_waiting(s, env, f"a{i}") for i in range(4)]
    assert _nightly(env, DAY) == 0  # not its hour
    assert _nightly(env) == 3
    with db.session() as s:  # the clock in these tests is simulated; the event is dated as if it had run then
        s.execute(select(Event).where(Event.type == "NIGHTLY_EXPLAIN")).scalar_one().ts = NIGHT
    assert _nightly(env, NIGHT + timedelta(minutes=10)) == 0  # already done tonight
    assert _nightly(env, NIGHT + timedelta(days=1)) == 1
    assert len(ids) == 4


def test_nightly_batch_is_off_unless_a_company_lists_priorities(env):
    from workforce import db, evals
    assert evals.settings("homemonde")["nightly_explain"]["priorities"] == []  # the pack leaves this spending decision to owners
    with db.session() as s:
        _waiting(s, env, "low")
    assert _nightly(env) == 0


def test_nightly_batch_waits_while_the_ai_cannot_run(env, nightly_on):
    from workforce import costs, db
    from workforce.models import Event, WorkItem
    with db.session() as s:
        wid = _waiting(s, env, "low")
    with db.session() as s:  # no credentials in this test: nothing is queued, and the night is not used up
        assert costs.nightly_explain(s, env.cfg, NIGHT) == 0
    with db.session() as s:
        assert s.get(WorkItem, ("homemonde", wid)).status == "COMPLETED"
        assert s.execute(select(Event).where(Event.type == "NIGHTLY_EXPLAIN")).first() is None


def test_an_alert_in_the_nightly_batch_gets_its_explanation(env, nightly_on):
    from workforce import db
    from workforce.models import WorkItem
    stockout_scenario(env.exports, env.cfg)
    _sync_and_rules(env)
    cfg = _ai(env, auto_explain=["CRITICAL"])
    use_fake([])
    wid = _run(env, cfg)
    assert _item(wid).finding["ai"] is False
    with db.session() as s:
        it = s.get(WorkItem, ("homemonde", wid))
        it.priority, it.created_at = "LOW", NIGHT - timedelta(hours=2)
    assert _nightly(env) == 1
    fake = use_fake(_stockout_script())
    assert _run(env, cfg) == wid
    assert fake.calls and _item(wid).finding["ai"] is True
