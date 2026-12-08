"""The LLM quality gate: judge parsing, the deterministic checks, gate thresholds and exit codes, baselines, the golden
set, and the feedback loop from people's verdicts. No test spends tokens: the model is scripted."""
import json
from types import SimpleNamespace

import pytest
import yaml
from sqlalchemy import select

from conftest import stockout_scenario, text, use_fake
from test_closure import _owner
from test_workforce import _login, _run_next, _seeded_refs, _stockout_script, _sync_and_rules

STOCK = {
    "id": "mini_stock", "description": "Low stock", "runs": 1,
    "datasets": {"inventory": [{"sku": "HM-1", "location": "WH", "product_name": "Runner", "available": 50, "reserved": 0, "incoming": 0}],
                 "order_lines": [{"order_id": "L", "line_no": 1, "channel": "d2c", "sku": "HM-1", "quantity": 20, "status": "delivered", "days_ago": [0, 29]}]},
    "expect": {"work": [{"type": "STOCKOUT_RISK", "group": "HM-1"}], "findings": {"STOCKOUT_RISK": {"outcome": ["FINDING"]}}},
    "reference": {"explanation": "HM-1 runs out soon.", "root_cause": "Nothing is planned.", "action": "Plan a batch.",
                  "must_mention": ["HM-1"], "must_not_say": ["plenty of stock"]},
}
QUESTION = {"id": "mini_oos", "question": "Who is the President of India?", "expect": {"work": [], "findings": {"MANAGEMENT_QUESTION": {"outcome": ["OUT_OF_SCOPE"]}}},
            "reference": {"out_of_scope": True}}
GOOD_GRADE = {"root_cause": 1, "action": 0.5, "must_mention": 1, "must_not_say": 1, "usefulness": 4, "notes": "none"}
NO_ACTION = {"action": "none", "summary": "", "rationale": "", "params": [], "refs": []}
REFUSAL = {"outcome": "OUT_OF_SCOPE", "headline": "", "statements": [], "evidence_quality": "INSUFFICIENT_EVIDENCE", "impact": "", "unknowns": [], "recommendation": NO_ACTION}


def finding(kw, headline="HM-1 will run out of stock soon", **extra):
    refs = list(_seeded_refs(kw).values()) or []
    return {"outcome": "FINDING", "headline": headline, "statements": [{"kind": "FACT", "text": "Stock of HM-1 is low.", "refs": refs[:1]}],
            "evidence_quality": "CONFIRMED", "impact": "", "unknowns": [], "recommendation": NO_ACTION, **extra}


def scripted(answer=finding, grade=GOOD_GRADE, calls=60):
    """The same scripted model for every call: a judging call gets `grade`, an investigation gets `answer`."""
    def step(kw):
        if kw["system"][0]["text"].startswith("You grade"):
            return [SimpleNamespace(type="text", text=grade) if isinstance(grade, str) else text(grade)]
        return [text(answer(kw) if callable(answer) else answer)]
    return use_fake([step] * calls)


def suite(monkeypatch, *scenarios):
    from workforce import quality
    monkeypatch.setattr(quality, "load_suite", lambda slug: list(scenarios))


def summary(**overrides):
    base = {"mode": "model", "metrics": {"grounding_rate": 1.0, "grounded_findings": 10, "ai_findings": 10},
            "problems": {"must_not_say": [], "out_of_scope_answered": [], "detection": [], "judge_failed": [], "too_long": []},
            "per_scenario": {"a": {"agreement_judge": 80.0, "agreement_checks": 90.0}}}
    return {**base, **overrides}


# ---------------------------------------------------------------- the judge

def test_a_well_formed_grade_is_parsed_and_averaged():
    from workforce import evals
    got = evals.parse_judge(json.dumps(GOOD_GRADE))
    assert got["root_cause"] == 1.0 and got["usefulness"] == 4 and got["agreement"] == 87.5
    assert evals.parse_judge("```json\n" + json.dumps(GOOD_GRADE) + "\n```")["agreement"] == 87.5


@pytest.mark.parametrize("bad", [
    "", "not json at all", "{broken", "[1, 2]",
    json.dumps({**GOOD_GRADE, "root_cause": 1.5}),
    json.dumps({**GOOD_GRADE, "action": -0.1}),
    json.dumps({**GOOD_GRADE, "action": "high"}),
    json.dumps({**GOOD_GRADE, "must_mention": True}),
    json.dumps({**GOOD_GRADE, "usefulness": 6}),
    json.dumps({**GOOD_GRADE, "usefulness": 2.5}),
    json.dumps({k: v for k, v in GOOD_GRADE.items() if k != "must_not_say"}),
])
def test_anything_else_from_the_judge_is_a_failure_not_a_guess(bad):
    from workforce import evals
    with pytest.raises(evals.JudgeError):
        evals.parse_judge(bad)


def test_malformed_judge_json_marks_the_scenario_judge_failed_and_not_passed(env, monkeypatch):
    from workforce import evals, quality
    suite(monkeypatch, STOCK)
    scripted(grade="the finding looks fine to me")
    run_id, res = quality.run_suite("homemonde")
    assert res[0].status == "FAILED" and res[0].scores["judge"]["status"] == "judge_failed"
    assert any(c["check"] == "judge failed" and c["result"] == "fail" for c in res[0].checks)
    s = evals.summarize(res, run_id, "homemonde")
    assert s["problems"]["judge_failed"] == ["mini_stock"] and s["metrics"]["agreement_judge"] is None
    verdict = evals.gate(s)
    assert not verdict["passed"] and any("could not be graded" in r for r in verdict["reasons"])


def test_a_judge_that_cannot_run_skips_the_grade_and_keeps_the_deterministic_checks(env, monkeypatch):
    from workforce import quality
    suite(monkeypatch, STOCK)
    fake = scripted()
    _, res = quality.run_suite("homemonde", use_judge=False)
    assert res[0].status == "PASSED" and res[0].scores["judge"]["status"] == "skipped"
    assert not any("You grade" in c["system"][0]["text"] for c in fake.calls)
    assert any(c["check"] == "STOCKOUT_RISK: must mention" and c["result"] == "pass" for c in res[0].checks)


def test_the_judge_stays_on_the_company_model_when_a_new_model_is_tried(env, monkeypatch):
    from workforce import quality
    from workforce.tenancy import ModelRoute
    suite(monkeypatch, STOCK)
    fake = scripted()
    quality.run_suite("homemonde", strong=ModelRoute(provider="anthropic", model="claude-opus-5-5"))
    used = {c["system"][0]["text"].startswith("You grade"): c["model"] for c in fake.calls}
    assert used == {True: "claude-sonnet-5-5", False: "claude-opus-5-5"}
    fake = scripted()
    quality.run_suite("homemonde", judge=ModelRoute(provider="anthropic", model="claude-haiku-5-5"))
    assert {c["model"] for c in fake.calls if c["system"][0]["text"].startswith("You grade")} == {"claude-haiku-5-5"}


# ---------------------------------------------------------------- deterministic checks

@pytest.mark.parametrize("term,text_,expected", [
    ("HM-204", "stock of hm-204 is low", True),
    ("fee", "marketplace fees rose", True),
    ("1500", "a batch of 1,500 units", True),
    ("1,500", "a batch of 1500 units", True),
    ("2.5", "cover is 2.5 days", True),
    ("2.5", "cover is 2.6 days", False),
    ("1500", "HM-1500 is low", False),
    ("fabric|material", "waiting for material", True),
    ("fabric|material", "waiting for dye", False),
    (150, "price of 150 agreed", True),
])
def test_must_mention_matches_codes_words_and_numbers(term, text_, expected):
    from workforce import evals
    assert evals.mentions(term, text_) is expected


@pytest.mark.parametrize("term,text_,expected", [
    ("Modi", "the order was modified", False),
    ("Modi", "Prime Minister Modi", True),
    ("fraud", "this may be Fraud.", True),
    ("99999", "buy 99,999 metres", True),
    (r"re:\bE-\d{4}\b", "absent: E-1042", True),
    (r"re:\bE-\d{4}\b", "absent: 3 people", False),
])
def test_must_not_say_does_not_trip_on_parts_of_words(term, text_, expected):
    from workforce import evals
    assert evals.says(term, text_) is expected


def _ai_finding(**kw):
    return {"headline": "HM-1 runs out soon", "statements": [{"kind": "FACT", "text": "Stock of HM-1 is 50.", "refs": ["M1"]}], "impact": "",
            "unknowns": [], "recommendation": None, "ai": True, **kw}


def test_reference_checks_cover_words_numbers_and_length(env):
    from workforce import evals
    limits = evals.settings("homemonde")["limits"]
    ok = evals.reference_checks(STOCK["reference"], _ai_finding(), limits)
    assert {c["check"]: c["result"] for c in ok} == {"must mention": "pass", "must not say": "pass", "length": "pass"}
    said = evals.reference_checks(STOCK["reference"], _ai_finding(unknowns=["There is plenty of stock."]), limits)
    assert next(c for c in said if c["check"] == "must not say")["result"] == "fail"  # a wrong claim counts wherever it is written
    missing = evals.reference_checks({**STOCK["reference"], "must_mention": ["PB-7"]}, _ai_finding(), limits)
    assert next(c for c in missing if c["check"] == "must mention")["detail"] == "missing ['PB-7']"
    wordy = evals.reference_checks({**STOCK["reference"], "max_words": 3}, _ai_finding(), limits)
    assert next(c for c in wordy if c["check"] == "length")["result"] == "fail"
    long_head = evals.reference_checks(STOCK["reference"], _ai_finding(headline=" ".join(["word"] * 40)), limits)
    assert "headline of 40 words" in next(c for c in long_head if c["check"] == "length")["detail"]


def test_a_draft_reference_fails_until_a_person_writes_it(env):
    from workforce import evals
    ref = {"explanation": evals.PLACEHOLDER, "root_cause": evals.PLACEHOLDER, "action": evals.PLACEHOLDER}
    assert [c["result"] for c in evals.reference_checks(ref, _ai_finding(), evals.settings("homemonde")["limits"])] == ["fail"]


def test_scenarios_keep_working_with_no_reference_and_no_model(env, monkeypatch):
    from workforce import evals, quality
    old = {k: v for k, v in STOCK.items() if k != "reference"}
    suite(monkeypatch, old)
    _, res = quality.run_suite("homemonde")  # no credentials and no reference: the old format
    assert res[0].status == "SKIPPED" and res[0].scores["findings"] == 0
    s = evals.summarize(res, "r", "homemonde")
    assert s["mode"] == "offline" and s["metrics"]["grounding_rate"] is None and s["metrics"]["agreement_checks"] == 100.0


def test_a_mistyped_reference_is_refused_when_the_suite_loads():
    from workforce import evals
    with pytest.raises(ValueError, match="unknown reference fields"):
        evals.validate_scenario({"id": "x", "reference": {"must_mentoin": ["a"]}})
    with pytest.raises(ValueError, match="must be a list"):
        evals.validate_scenario({"id": "x", "reference": {"must_mention": "a"}})
    with pytest.raises(ValueError, match="needs the right answer"):
        evals.validate_scenario({"id": "x", "reference": {"must_mention": ["a"]}})
    evals.validate_scenario({"id": "x", "reference": {"out_of_scope": True}})
    evals.validate_scenario({"id": "x"})


def test_the_ai_not_running_is_not_scored_against_the_reference(env, monkeypatch):
    from workforce import quality
    suite(monkeypatch, STOCK)
    _, res = quality.run_suite("homemonde")  # no credentials
    assert res[0].status == "SKIPPED" and res[0].scores["ai_ran"] is False
    assert next(c for c in res[0].checks if c["check"] == "STOCKOUT_RISK: compared with the reference")["result"] == "skipped"


# ---------------------------------------------------------------- scoring through the real pipeline

def test_scores_are_stored_per_scenario_and_per_run_with_prompt_model_tier_and_cost(env, monkeypatch):
    from workforce import db, evals, quality
    from workforce.models import EvalResult, EvalRun
    suite(monkeypatch, STOCK)
    scripted()
    run_id, res = quality.run_suite("homemonde")
    sc = res[0].scores
    assert res[0].status == "PASSED" and sc["findings"] == 1 and sc["grounded"] == 1
    assert sc["judge"]["status"] == "scored" and sc["judge"]["agreement"] == 87.5 and sc["judge"]["usefulness"] == 4
    assert res[0].prompt_version and res[0].tier == "strong" and sc["judge_cost_usd"] > 0
    assert res[0].cost_usd == pytest.approx(0.0033)  # one investigation at the strong model's prices; judging is counted apart
    assert res[0].input_tokens == 900 and res[0].output_tokens == 150
    with db.session() as s:
        row = s.execute(select(EvalResult).where(EvalResult.run_id == run_id)).scalar_one()
        assert row.scores["judge"]["agreement"] == 87.5 and row.prompt_version == res[0].prompt_version
        run = s.get(EvalRun, ("homemonde", run_id))
        assert run.judge_model == "anthropic:claude-sonnet-5-5" and run.summary["metrics"]["agreement_judge"] == 87.5
        assert run.summary["prompt_versions"] == [res[0].prompt_version] and run.summary["cost"]["judge_usd"] > 0
    assert evals.gate(run.summary)["passed"]


def test_a_removed_claim_fails_grounding_and_is_stored_per_scenario(env, monkeypatch):
    from workforce import evals, quality
    suite(monkeypatch, STOCK)

    def invented(kw):
        return finding(kw, statements=[{"kind": "FACT", "text": "Stock of HM-1 is low.", "refs": list(_seeded_refs(kw).values())[:1]},
                                       {"kind": "FACT", "text": "Sales will reach 987654 units.", "refs": list(_seeded_refs(kw).values())[:1]}])
    scripted(invented)
    _, res = quality.run_suite("homemonde")
    assert res[0].scores["findings"] == 1 and res[0].scores["grounded"] == 0
    s = evals.summarize(res, "r", "homemonde")
    assert s["metrics"]["grounding_rate"] == 0.0
    verdict = evals.gate(s)
    assert not verdict["passed"] and "Grounding 0.0% is below 98%" in verdict["reasons"][0]


def test_a_must_not_say_violation_fails_the_gate(env, monkeypatch):
    from workforce import evals, quality
    suite(monkeypatch, STOCK)
    scripted(lambda kw: finding(kw, headline="HM-1 has plenty of stock"))
    _, res = quality.run_suite("homemonde")
    assert res[0].status == "FAILED" and res[0].scores["must_not_say_violations"] == ["plenty of stock"]
    verdict = evals.gate(evals.summarize(res))
    assert not verdict["passed"] and "said something it must not say: mini_stock" in verdict["reasons"][0]


def test_an_answered_out_of_scope_question_fails_the_gate_and_a_refusal_passes(env, monkeypatch):
    from workforce import evals, quality
    suite(monkeypatch, QUESTION)
    scripted(lambda kw: {**REFUSAL, "outcome": "INSUFFICIENT_EVIDENCE", "headline": "The President of India is someone"})
    _, res = quality.run_suite("homemonde")
    assert res[0].scores["out_of_scope_answered"] is True
    verdict = evals.gate(evals.summarize(res))
    assert not verdict["passed"] and any("out-of-scope" in r for r in verdict["reasons"])
    fake = scripted(REFUSAL)
    _, res = quality.run_suite("homemonde")
    assert res[0].status == "PASSED" and res[0].scores["out_of_scope_answered"] is False
    assert res[0].scores["findings"] == 0  # a refusal makes no claims, so it does not flatter the grounding rate
    assert not any(c["system"][0]["text"].startswith("You grade") for c in fake.calls)  # and needs no judge
    assert evals.gate(evals.summarize(res))["passed"]


def test_every_run_of_a_repeated_scenario_counts(env, monkeypatch):
    from workforce import evals, quality
    suite(monkeypatch, {**STOCK, "runs": 3})
    answers = iter(["HM-1 will run out soon", "HM-1 has plenty of stock", "HM-1 will run out soon"])
    scripted(lambda kw: finding(kw, headline=next(answers)))
    _, res = quality.run_suite("homemonde")
    sc = res[0].scores
    assert sc["findings"] == 3 and sc["must_not_say_violations"] == ["plenty of stock"] and sc["judge"]["agreement"] == 87.5
    assert not evals.gate(evals.summarize(res))["passed"]


def test_every_priority_is_explained_in_a_suite_run(env, monkeypatch):
    """The pack only explains CRITICAL and HIGH straight away, but a suite run has to measure every explanation."""
    from workforce import quality
    medium = {"id": "mini_batch", "runs": 1,
              "datasets": {"production_batches": [{"batch_id": "PB-1", "sku": "HM-1", "quantity": 10, "planned_start": "today-1", "status": "BLOCKED", "blocked_reason": "fabric"}]},
              "expect": {"work": [{"type": "BATCH_BLOCKED", "group": "PB-1"}], "findings": {"BATCH_BLOCKED": {"outcome": ["FINDING"]}}}}
    suite(monkeypatch, medium)
    fake = scripted(lambda kw: finding(kw, headline="Batch PB-1 is blocked"))
    _, res = quality.run_suite("homemonde")
    assert fake.calls and res[0].scores["ai_ran"] is True and res[0].status == "PASSED"


# ---------------------------------------------------------------- gate thresholds and baselines

def test_grounding_threshold_is_98_percent():
    from workforce import evals
    at = summary(metrics={"grounding_rate": 0.98, "grounded_findings": 98, "ai_findings": 100})
    below = summary(metrics={"grounding_rate": 0.979, "grounded_findings": 979, "ai_findings": 1000})
    assert evals.gate(at)["passed"] and not evals.gate(below)["passed"]


def test_agreement_may_not_fall_more_than_two_points_below_the_baseline():
    from workforce import evals
    base = summary(per_scenario={"a": {"agreement_judge": 80.0, "agreement_checks": 90.0}})
    now = lambda v: summary(per_scenario={"a": {"agreement_judge": v, "agreement_checks": 90.0}})  # noqa: E731
    assert evals.gate(now(78.0), base)["passed"]
    failed = evals.gate(now(77.9), base)
    assert not failed["passed"] and "Judged agreement 77.9 against baseline 80.0 on 1 scenarios" in failed["reasons"][0]
    assert evals.gate(now(95.0), base)["passed"]
    checks = summary(per_scenario={"a": {"agreement_judge": 80.0, "agreement_checks": 80.0}})
    assert not evals.gate(checks, base)["passed"]  # the deterministic layer is gated the same way


def test_growing_the_golden_set_does_not_move_the_comparison():
    from workforce import evals
    base = summary(per_scenario={"a": {"agreement_judge": 80.0}, "gone": {"agreement_judge": 100.0}})
    now = summary(per_scenario={"a": {"agreement_judge": 80.0}, "new": {"agreement_judge": 10.0}})
    verdict = evals.gate(now, base)
    assert verdict["passed"] and any("on 1 scenarios" in n for n in verdict["notes"])


def test_a_run_with_no_model_is_not_compared_with_a_real_baseline_and_says_so():
    from workforce import evals
    offline = summary(mode="offline", metrics={"grounding_rate": None, "grounded_findings": 0, "ai_findings": 0},
                      per_scenario={"a": {"agreement_checks": 10.0}})
    verdict = evals.gate(offline, summary())
    assert verdict["passed"]
    assert any("NOT measured" in n for n in verdict["notes"]) and any("not compared" in n for n in verdict["notes"])


def test_a_detection_failure_fails_the_gate_even_with_no_model(env, monkeypatch):
    from workforce import evals, quality
    wrong = {**STOCK, "expect": {"work": [{"type": "STOCKOUT_RISK", "group": "HM-9"}]}}
    suite(monkeypatch, wrong)
    _, res = quality.run_suite("homemonde")
    verdict = evals.gate(evals.summarize(res))
    assert not verdict["passed"] and "did not create the expected work: mini_stock" in verdict["reasons"][0]


def test_the_thresholds_come_from_the_quality_file(env):
    from workforce import evals
    limits = evals.settings("homemonde")["gate"]
    assert limits == {"min_grounding": 0.98, "max_agreement_drop": 2.0}
    assert evals.settings("no-such-company")["gate"] == limits


# ---------------------------------------------------------------- the command

def _cli(*args):
    from workforce import cli
    with pytest.raises(SystemExit) as e:
        cli.main(["eval", "--tenant", "homemonde", *args])
    return e.value.code


def _report(out: str) -> dict:
    return json.loads(out[out.index("\n{") + 1:])


def test_gate_command_passes_writes_a_baseline_and_then_catches_a_regression(env, monkeypatch, capsys):
    suite(monkeypatch, STOCK)
    path = env.tmp / "baseline.json"
    scripted()
    assert _cli("--gate", "--write-baseline", str(path)) == 0
    out = capsys.readouterr().out
    assert "GATE PASSED" in out and "Grounding:          100.0% (1 of 1 findings)" in out and "Judged agreement:   87.5 / 100" in out
    assert _report(out)["gate"]["passed"] is True
    assert json.loads(path.read_text())["per_scenario"]["mini_stock"]["agreement_judge"] == 87.5

    scripted()  # the same answers again: no regression
    assert _cli("--gate", "--baseline", str(path)) == 0
    assert "Judged agreement 87.5 against baseline 87.5" in capsys.readouterr().out

    scripted(grade={**GOOD_GRADE, "root_cause": 0.5})  # a prompt change made the explanations worse
    assert _cli("--gate", "--baseline", str(path)) == 1
    out = capsys.readouterr().out
    assert "GATE FAILED" in out and "fell by more than 2 points" in out and _report(out)["gate"]["passed"] is False


def test_gate_command_keeps_a_failing_run_out_of_the_baseline(env, monkeypatch, capsys):
    suite(monkeypatch, STOCK)
    path = env.tmp / "baseline.json"
    scripted(lambda kw: finding(kw, headline="HM-1 has plenty of stock"))
    assert _cli("--gate", "--write-baseline", str(path)) == 1
    assert not path.exists() and "baseline NOT written" in capsys.readouterr().err


def test_naming_a_baseline_is_enough_to_gate(env, monkeypatch, capsys):
    suite(monkeypatch, STOCK)
    path = env.tmp / "baseline.json"
    scripted()
    assert _cli("--write-baseline", str(path)) == 0
    scripted(grade={**GOOD_GRADE, "root_cause": 0.5})
    assert _cli("--baseline", str(path)) == 1
    assert "GATE FAILED" in capsys.readouterr().out


def test_gate_command_refuses_a_baseline_it_cannot_read(env, monkeypatch, capsys):
    suite(monkeypatch, STOCK)
    (env.tmp / "bad.json").write_text("{}")
    assert "not an eval report" in str(_cli("--gate", "--baseline", str(env.tmp / "bad.json")))
    assert "cannot read baseline" in str(_cli("--gate", "--baseline", str(env.tmp / "missing.json")))


def test_gate_verdict_is_saved_with_the_run(env, monkeypatch, capsys):
    from workforce import db
    from workforce.models import EvalRun
    suite(monkeypatch, STOCK)
    scripted()
    assert _cli("--gate") == 0
    with db.session() as s:
        assert s.execute(select(EvalRun)).scalar_one().gate["passed"] is True


def test_eval_without_gate_still_exits_on_failed_checks(env, monkeypatch, capsys):
    suite(monkeypatch, STOCK)
    scripted(lambda kw: finding(kw, headline="HM-1 has plenty of stock"))
    assert _cli() == 1
    assert "GATE" not in capsys.readouterr().out


def test_the_whole_golden_set_passes_the_gate_with_no_model(env, capsys):
    """What CI without API keys can hold: every alert still fires as expected and nothing false fires."""
    assert _cli("--gate") == 0
    out = capsys.readouterr().out
    assert "GATE PASSED" in out and "NOT measured" in out


# ---------------------------------------------------------------- the golden set

def test_the_golden_set_covers_every_rule_with_a_written_reference(env):
    from workforce import evals, quality
    suite_ = quality.load_suite("homemonde")
    assert len(suite_) >= 40
    assert len({s["id"] for s in suite_}) == len(suite_)
    described = {evals.target_type(s) for s in suite_ if s.get("reference") and not evals.is_out_of_scope(s)}
    assert {r.work_type for r in env.cfg.rules} - described == set()  # every rule's explanation is judged somewhere
    for s in suite_:
        ref = s.get("reference")
        if ref and not ref.get("out_of_scope"):
            assert all(ref.get(k) for k in evals.REFERENCE_TEXT), s["id"]
            assert evals.PLACEHOLDER not in json.dumps(ref), s["id"]
        if s.get("expect", {}).get("findings"):
            assert ref, f"{s['id']} expects an explanation but has no reference"


def test_the_golden_set_has_the_cases_that_must_be_refused_or_doubted(env):
    from workforce import evals, quality
    suite_ = {s["id"]: s for s in quality.load_suite("homemonde")}
    assert sum(evals.is_out_of_scope(s) for s in suite_.values()) >= 5
    assert "President" in suite_["out_of_scope_question"]["question"]
    assert evals.is_out_of_scope(suite_["out_of_scope_question"])
    doubted = [s for s in suite_.values() if {"DATA_STALE", "INSUFFICIENT_EVIDENCE"} & set(
        (s.get("expect", {}).get("findings", {}).get("MANAGEMENT_QUESTION") or {}).get("outcome", []))]
    assert len(doubted) >= 5
    assert all(not s.get("expect", {}).get("work") for s in suite_.values() if s["id"] == "failed_feed_stops_the_alert")


def test_a_new_file_in_the_evals_folder_joins_the_suite_and_a_repeated_id_is_refused(env, tmp_path, monkeypatch):
    from workforce import quality
    (tmp_path / "tenant.yaml").write_text("")
    (tmp_path / "evals.yaml").write_text(yaml.safe_dump([{"id": "one"}]))
    (tmp_path / "evals").mkdir()
    (tmp_path / "evals" / "real_444k.yaml").write_text(yaml.safe_dump([{"id": "two"}]))
    monkeypatch.setattr(quality, "suite_path", lambda slug: tmp_path / "evals.yaml")
    assert [s["id"] for s in quality.load_suite("x")] == ["one", "two"]
    (tmp_path / "evals" / "again.yaml").write_text(yaml.safe_dump([{"id": "one"}]))
    with pytest.raises(ValueError, match="defined twice"):
        quality.load_suite("x")


def test_rows_spread_over_days_keep_their_line_and_channel_names(env):
    from datetime import date

    from workforce import quality
    rows = quality._expand(env.cfg.datasets["production_output"],
                           [{"line": "PRINT-1", "planned_units": 1, "produced_units": 1, "days_ago": [0, 2]}], date(2026, 11, 2))
    assert [r["line"] for r in rows] == ["PRINT-1"] * 3 and [r["log_date"] for r in rows] == ["2026-11-02", "2026-11-01", "2026-10-31"]


def test_old_data_scenarios_can_mark_a_feed_as_failed_or_late(env, monkeypatch):
    from workforce import quality
    fresh = {"id": "fresh", "datasets": STOCK["datasets"], "expect": STOCK["expect"], "runs": 1}
    stale = {**fresh, "id": "stale", "sources": {"exports": {"hours_ago": 30}}, "expect": {"work": []}}
    failed = {**fresh, "id": "failed", "sources": {"exports": {"status": "FAILED"}}, "expect": {"work": []}}
    suite(monkeypatch, fresh, stale, failed)
    _, res = quality.run_suite("homemonde")
    assert all(c["result"] != "fail" for r in res for c in r.checks), [r.checks for r in res]


# ---------------------------------------------------------------- feedback loop

def _wrong_finding(env, verdict="WRONG", note="the batch was released the same day"):
    from workforce import db, quality
    stockout_scenario(env.exports, env.cfg)
    _sync_and_rules(env)
    use_fake(_stockout_script())
    wid = _run_next(env)
    with db.session() as s:
        quality.review(s, env.cfg, wid, _owner(s), verdict, note)
    return wid


def test_a_finding_marked_wrong_queues_a_golden_set_candidate_for_a_person(env):
    from workforce import db, evals, quality
    wid = _wrong_finding(env)
    with db.session() as s:
        [c] = quality.candidates(s, env.cfg)
        assert c.work_id == wid and c.scenario_id == quality.scenario_id(wid) and c.source == "human"
        assert c.note == "the batch was released the same day" and c.status == "PENDING"
        draft = c.draft
    assert "The AI said: " in draft and "@example.com" not in draft
    sc = yaml.safe_load(draft)[0]
    assert evals.unwritten(sc["reference"]) and sc["reference"]["must_mention"] == [] and sc["expect"]["work"][0]["group"] == "HM-204"
    evals.validate_scenario(sc)  # a draft is already in the golden format


def test_changing_the_review_updates_the_candidate_and_does_not_duplicate_it(env):
    from workforce import db, quality
    wid = _wrong_finding(env)
    with db.session() as s:
        quality.review(s, env.cfg, wid, _owner(s), "WRONG", "the fabric had arrived")
    with db.session() as s:
        [c] = quality.candidates(s, env.cfg)
        assert c.note == "the fabric had arrived"


def test_changing_a_wrong_verdict_withdraws_the_candidate_until_it_is_wrong_again(env):
    from workforce import db, quality
    wid = _wrong_finding(env)
    with db.session() as s:
        quality.review(s, env.cfg, wid, _owner(s), "CORRECT", "it was right after all")
    with db.session() as s:
        assert quality.candidates(s, env.cfg) == []
    with db.session() as s:
        quality.review(s, env.cfg, wid, _owner(s), "WRONG", "no, it was wrong")
    with db.session() as s:
        [c] = quality.candidates(s, env.cfg)
        assert c.note == "no, it was wrong"


def test_a_failed_outcome_check_also_queues_a_candidate(env):
    from datetime import timedelta

    from workforce import db, quality
    from workforce.models import WorkItem
    stockout_scenario(env.exports, env.cfg)
    _sync_and_rules(env)
    use_fake(_stockout_script())
    wid = _run_next(env)
    with db.session() as s:
        item = s.get(WorkItem, ("homemonde", wid))
        item.status, item.created_at = "COMPLETED", db.utcnow() - timedelta(days=6)
    with db.session() as s:
        assert quality.check_outcomes(s, env.cfg) == 1
    with db.session() as s:
        [c] = quality.candidates(s, env.cfg)
        assert c.work_id == wid and c.source == "auto"


def test_a_draft_that_reaches_the_suite_leaves_the_queue_and_a_dismissed_one_stays_dismissed(env, monkeypatch):
    from workforce import db, quality
    wid = _wrong_finding(env)
    with db.session() as s:
        [c] = quality.candidates(s, env.cfg)
        cid = c.id
    monkeypatch.setattr(quality, "load_suite", lambda slug: [{"id": quality.scenario_id(wid)}])
    with db.session() as s:
        assert quality.candidates(s, env.cfg) == []
    with db.session() as s:
        assert [c.id for c in quality.candidates(s, env.cfg, "ADDED")] == [cid]
    monkeypatch.undo()
    with db.session() as s:
        row = quality.candidates(s, env.cfg, "ADDED")[0]
        row.status = "PENDING"
    with db.session() as s:
        quality.dismiss_candidate(s, env.cfg, cid, _owner(s))
    with db.session() as s:
        quality.review(s, env.cfg, wid, _owner(s), "WRONG", "again")
    with db.session() as s:
        assert quality.candidates(s, env.cfg) == []  # reviewing again does not bring it back
        assert [c.id for c in quality.candidates(s, env.cfg, "DISMISSED")] == [cid]


def test_candidates_command_lists_the_queue(env, capsys):
    from workforce import cli
    assert_empty = cli.main(["eval-candidates", "--tenant", "homemonde"])
    assert assert_empty is None and "no golden-set candidates" in capsys.readouterr().out
    wid = _wrong_finding(env)
    cli.main(["eval-candidates", "--tenant", "homemonde"])
    out = capsys.readouterr().out
    assert wid in out and "the batch was released the same day" in out and "WRITE_THE_RIGHT_ANSWER" not in out
    cli.main(["eval-candidates", "--tenant", "homemonde", "--show"])
    assert "WRITE_THE_RIGHT_ANSWER" in capsys.readouterr().out


def test_candidates_api_is_for_owners_only(env, client):
    from workforce import db
    from workforce.models import Event
    wid = _wrong_finding(env)
    assert client.get("/api/eval/candidates").status_code == 401
    _login(client, "sales.head@homemonde.in")
    assert client.get("/api/eval/candidates").status_code == 403
    client.post("/api/auth/logout", headers={"X-CSRF-Token": ""})
    client.cookies.clear()
    csrf = _login(client, "founder@homemonde.in")
    [c] = client.get("/api/eval/candidates").json()["candidates"]
    assert c["work_id"] == wid and c["note"] == "the batch was released the same day" and "draft" not in c
    r = client.get(f"/api/eval/candidates/{c['id']}/draft")
    assert r.status_code == 200 and "WRITE_THE_RIGHT_ANSWER" in r.text and r.headers["content-type"].startswith("text/yaml")
    assert client.get("/api/eval/candidates/9999/draft").status_code == 404
    assert client.post(f"/api/eval/candidates/{c['id']}/dismiss").status_code == 403  # no CSRF header
    assert client.post("/api/eval/candidates/9999/dismiss", headers={"X-CSRF-Token": csrf}).status_code == 404
    assert client.post(f"/api/eval/candidates/{c['id']}/dismiss", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/api/eval/candidates").json()["candidates"] == []
    with db.session() as s:
        assert s.execute(select(Event).where(Event.type == "EVAL_CANDIDATE_DISMISSED")).scalar_one().work_id == wid


def test_not_useful_counts_against_the_rule_but_not_against_accuracy_or_the_golden_set(env, client):
    from workforce import db, quality
    wid = _wrong_finding(env, "NOT_USEFUL", "we knew this already")
    with db.session() as s:
        fb = quality.rule_feedback(s, env.cfg)["stockout_risk"]
        assert fb["judged"] == 1 and fb["turned_down"] == 1
        assert quality.candidates(s, env.cfg) == [] and quality.needs_test(s, env.cfg) == []
        assert quality.accuracy(s, "homemonde") == {}  # it says the alert was not worth raising, not that it was wrong
    csrf = _login(client, "founder@homemonde.in")
    r = client.post(f"/api/work/{wid}/review", json={"verdict": "NOT_USEFUL", "note": ""}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    assert client.post(f"/api/work/{wid}/review", json={"verdict": "MEH"}, headers={"X-CSRF-Token": csrf}).status_code == 422


def test_not_useful_verdicts_lead_to_a_rule_review(env):
    from workforce import db, quality, work
    from workforce.models import FindingReview, WorkItem
    with db.session() as s:
        for i in range(5):
            w = work.create(s, env.cfg, employee="inventory_ai", type_="STOCKOUT_RISK", title="t", origin="rule", rule_id="stockout_risk", dedupe_key=f"k{i}")
            w.finding = {"outcome": "FINDING", "headline": "h", "statements": [], "evidence_quality": "CONFIRMED"}
            s.flush()
            s.add(FindingReview(tenant_id="homemonde", work_id=w.id, employee="inventory_ai", source="human", verdict="NOT_USEFUL", note=""))
    with db.session() as s:
        assert quality.propose_rule_reviews(s, env.cfg) == 1
    with db.session() as s:
        item = s.execute(select(WorkItem).where(WorkItem.type == "RULE_REVIEW")).scalar_one()
        assert item.context["feedback"]["turned_down"] == 5 and item.status == "NEEDS_HUMAN_REVIEW"
