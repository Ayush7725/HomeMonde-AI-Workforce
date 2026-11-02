"""Every finding records which code, tenant pack, rule, prompts and models produced it (build plan, Principle 6)."""
from sqlalchemy import select

from conftest import stockout_scenario, use_fake
from test_workforce import _item, _run_next, _stockout_script, _sync_and_rules


def test_an_ai_finding_records_its_versions_and_each_call_its_prompt(env):
    from workforce import db, versions
    from workforce.models import LlmUsage, Tenant
    stockout_scenario(env.exports, env.cfg)
    _sync_and_rules(env)
    fake = use_fake(_stockout_script())
    wid = _run_next(env)
    v = _item(wid).finding["versions"]
    with db.session() as s:
        pack = s.get(Tenant, "homemonde").config_hash[:12]
        usage = s.execute(select(LlmUsage).where(LlmUsage.work_id == wid)).scalars().all()
    rule = next(r for r in env.cfg.rules if r.id == "stockout_risk")
    assert v["pack"] == pack and len(pack) == 12
    assert v["rule"] == f"stockout_risk@{rule.version}"
    assert v["app"]
    # the fingerprint is of the exact system prompt the model received
    sent = {versions.fingerprint(c["system"][0]["text"]) for c in fake.calls}
    assert usage and {u.prompt_version for u in usage} == sent == set(v["prompts"])
    assert v["models"] == sorted({u.model for u in usage})


def test_a_facts_only_finding_is_stamped_with_no_prompts(env):
    """Without AI credentials the employee reports verified facts; the stamp still says which pack and rule produced them."""
    stockout_scenario(env.exports, env.cfg)
    _sync_and_rules(env)
    wid = _run_next(env)
    v = _item(wid).finding["versions"]
    assert v["prompts"] == [] and v["models"] == [] and v["rule"].startswith("stockout_risk@") and v["pack"]


def test_fingerprint_changes_with_any_wording_change():
    from workforce.versions import fingerprint
    assert fingerprint("You are Inventory AI.") == fingerprint("You are Inventory AI.")
    assert fingerprint("You are Inventory AI.") != fingerprint("You are Inventory AI. ")
