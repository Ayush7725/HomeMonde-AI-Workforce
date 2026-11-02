"""ClickUp handoff and outcome tracking: one task per decision however often it is retried, verified by the task id the
API returned, and a decision's outcome judged by whether the alert behind it actually went away."""
import json
import urllib.parse
import urllib.request
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from conftest import stockout_scenario, write_csv
from test_delivery import FakeHttp, http_error
from test_workforce import _item, _login, _sync_and_rules

TOKEN = "pk_clickup_secret_token"
LIST = "901234"
ACTION = "create_purchase_request"


def ok_task(call):
    if call["method"] == "POST":
        return {"id": "86abc", "url": "https://app.clickup.com/t/86abc", "status": {"status": "to do", "type": "open"}}
    return {"tasks": []}


def _cfg(env, monkeypatch, *, handler=True, **clickup):
    from workforce.tenancy import ClickupConfig
    monkeypatch.setenv("CLICKUP_TOKEN", TOKEN)
    settings = {"token": "${CLICKUP_TOKEN}", "list_id": LIST, "assignees": {"founder@x.in": 11, "procurement": 22}, "default_assignee": 33,
                "due_days": 3, **clickup}
    update = {"clickup": ClickupConfig(**settings)}
    if handler:
        update["actions"] = {**env.cfg.actions, ACTION: env.cfg.actions[ACTION].model_copy(update={"handler": "clickup"})}
    return env.cfg.model_copy(update=update)


def _alert_with_decision(env, cfg, owner_email="founder@x.in"):
    """The real stockout rule fires on real synced data; the AI's finding and suggestion are filled in directly."""
    from workforce import db, work
    from workforce.models import Approval, User, WorkItem
    stockout_scenario(env.exports, env.cfg)
    _sync_and_rules(env)
    with db.session() as s:
        item = s.execute(select(WorkItem).where(WorkItem.rule_id == "stockout_risk")).scalar_one()
        item.finding = {"outcome": "FINDING", "headline": "HM-204 is likely to stock out",
                        "statements": [{"kind": "FACT", "text": "Stock coverage is 2.9 days.", "refs": []},
                                       {"kind": "HYPOTHESIS", "text": "Maybe a promotion.", "refs": []}],
                        "evidence_quality": "LIKELY", "recommendation": {"action": ACTION}}
        s.add(User(tenant_id="homemonde", email=owner_email, name="Founder", role="owner", password_hash="x"))
        ap = Approval(tenant_id="homemonde", id="APR-2026-00001", work_id=item.id, employee=item.employee, action=ACTION,
                      params={"material_code": "FAB-CT-02", "supplier": "Bagru Cotton Mills", "quantity": 800, "unit_price": 162},
                      amount=129600, title="Buy 800 m of FAB-CT-02 from Bagru Cotton Mills", rationale="Bagru delivers in 2 days.")
        s.add(ap)
        s.flush()
        work.transition(s, cfg, item, "NEEDS_HUMAN_REVIEW", "Wait for a human decision")
        return ap.id, item.id


def _approve(cfg, apid, decision="APPROVED", email="founder@x.in", **kw):
    from workforce import actions, db
    from workforce.models import User
    with db.session() as s:
        user = s.execute(select(User).where(User.email == email)).scalar_one()
        actions.decide(s, cfg, apid, user, decision, **kw)


def _retry(cfg, apid, email="founder@x.in"):
    from workforce import actions, db
    from workforce.models import User
    with db.session() as s:
        actions.retry_action(s, cfg, apid, s.execute(select(User).where(User.email == email)).scalar_one())


def _rows():
    from workforce import db
    from workforce.models import ClickupTask
    with db.session() as s:
        rows = s.execute(select(ClickupTask).order_by(ClickupTask.id)).scalars().all()
        s.expunge_all()
        return rows


def _record():
    from workforce import db
    from workforce.models import ActionRecord
    with db.session() as s:
        rec = s.execute(select(ActionRecord)).scalar_one()
        s.expunge(rec)
        return rec


def _events(type_):
    from workforce import db
    from workforce.models import Event
    with db.session() as s:
        rows = s.execute(select(Event).where(Event.type == type_).order_by(Event.seq)).scalars().all()
        s.expunge_all()
        return rows


def _notifications(kind):
    from workforce import db
    from workforce.models import Notification
    with db.session() as s:
        rows = s.execute(select(Notification).where(Notification.kind == kind)).scalars().all()
        s.expunge_all()
        return rows


def _http(monkeypatch, answer=ok_task):
    http = FakeHttp(answer)
    monkeypatch.setattr(urllib.request, "urlopen", http)
    return http


def _posts(http):
    return [c for c in http.calls if c["method"] == "POST"]


def _gets(http):
    return [c for c in http.calls if c["method"] == "GET"]


def _due_now():
    from workforce import db
    from workforce.db import utcnow
    from workforce.models import ClickupTask
    with db.session() as s:
        for r in s.execute(select(ClickupTask).where(ClickupTask.next_attempt_at.isnot(None))).scalars():
            r.next_attempt_at = utcnow() - timedelta(seconds=1)


# ---------------------------------------------------------------- handler

def test_an_approved_clickup_action_creates_one_full_task(env, monkeypatch):
    from workforce import db, events
    from workforce.db import utcnow
    cfg = _cfg(env, monkeypatch, tags=["ai-workforce"])
    cfg = cfg.model_copy(update={"delivery": cfg.delivery.model_copy(update={"public_url": "https://app.homemonde.example"})})
    apid, wid = _alert_with_decision(env, cfg)
    http = _http(monkeypatch)
    before = utcnow()
    _approve(cfg, apid, reason="Go ahead")

    [call] = http.calls  # a first attempt has nothing to look for
    assert call["method"] == "POST" and call["url"] == f"https://api.clickup.com/api/v2/list/{LIST}/task"
    assert call["headers"]["Authorization"] == TOKEN  # ClickUp takes the token itself, with no Bearer prefix
    body = call["body"]
    assert body["name"] == "Buy 800 m of FAB-CT-02 from Bagru Cotton Mills"
    text = body["markdown_content"]
    assert body["description"] == text
    assert "**Finding:** HM-204 is likely to stock out" in text and "- Stock coverage is 2.9 days." in text
    assert "Maybe a promotion" not in text  # verified facts only
    assert "Bagru delivers in 2 days." in text and "approved by Founder" in text and "Note: Go ahead" in text
    assert f"(https://app.homemonde.example/#/task/{wid})" in text
    assert f"workforce-key: homemonde:{apid}:{ACTION}" in text
    assert body["assignees"] == [11] and body["priority"] == 2 and body["tags"] == ["ai-workforce"] and body["due_date_time"] is False
    due = body["due_date"] / 1000 - (before + timedelta(days=3)).replace(tzinfo=__import__("datetime").timezone.utc).timestamp()
    assert 0 <= due < 60
    assert "custom_fields" not in body

    rec = _record()
    assert rec.status == "VERIFIED" and rec.external_ref == "86abc" and "https://app.clickup.com/t/86abc" in rec.detail
    [row] = _rows()
    assert (row.purpose, row.state, row.task_id, row.url, row.status, row.approval_id, row.action_record_id) == \
        ("action", "CREATED", "86abc", "https://app.clickup.com/t/86abc", "to do", apid, rec.id)
    assert _item(wid).outcome == "ACTION_TAKEN"
    assert _events("RESULT_VERIFIED")
    with db.session() as s:
        assert events.verify_chain(s, "homemonde") == (True, None)


@pytest.mark.parametrize("assignees,default,expected", [
    ({"founder@x.in": 11, "procurement": 22}, 33, [11]),   # the approver
    ({"FOUNDER@X.IN": 11}, 33, [11]),                      # however the address is written
    ({"procurement": 22}, 33, [22]),                       # else the action's area
    ({"sales": 44}, 33, [33]),                             # else the default
    ({}, None, None),                                      # else nobody yet: never a guess
])
def test_assignee_mapping(env, monkeypatch, assignees, default, expected):
    cfg = _cfg(env, monkeypatch, assignees=assignees, default_assignee=default)
    apid, _ = _alert_with_decision(env, cfg)
    http = _http(monkeypatch)
    _approve(cfg, apid)
    assert http.calls[0]["body"].get("assignees") == expected


def test_priority_mapping_and_per_action_overrides(env, monkeypatch):
    from workforce.tenancy import ClickupActionConfig
    cfg = _cfg(env, monkeypatch, priorities={"HIGH": 1}, due_days=None)
    act = cfg.actions[ACTION].model_copy(update={"clickup": ClickupActionConfig(list_id="555", due_days=1)})
    cfg = cfg.model_copy(update={"actions": {**cfg.actions, ACTION: act}})
    apid, _ = _alert_with_decision(env, cfg)
    http = _http(monkeypatch)
    _approve(cfg, apid)
    assert "/list/555/task" in http.calls[0]["url"] and http.calls[0]["body"]["priority"] == 1 and "due_date" in http.calls[0]["body"]


def test_a_failed_create_is_not_success_and_the_retry_makes_exactly_one_task(env, monkeypatch):
    from workforce.models import WorkItem  # noqa: F401
    cfg = _cfg(env, monkeypatch)
    apid, wid = _alert_with_decision(env, cfg)
    http = _http(monkeypatch, lambda call: http_error(call["url"], 500, b'{"err":"Server trouble","ECODE":"SRV_001"}'))
    _approve(cfg, apid)
    rec = _record()
    assert rec.status == "FAILED" and "HTTP 500" in rec.detail and "SRV_001" in rec.detail and rec.external_ref == ""
    assert _rows()[0].state == "FAILED" and _rows()[0].task_id == ""
    assert _item(wid).status == "NEEDS_HUMAN_REVIEW" and _events("ACTION_FAILED") and not _events("RESULT_VERIFIED")

    http = _http(monkeypatch)
    _retry(cfg, apid)
    assert [c["method"] for c in http.calls] == ["GET", "POST"]  # it looks before it creates
    assert "include_closed=true" in http.calls[0]["url"] and "date_created_gt=" in http.calls[0]["url"]
    assert _record().status == "VERIFIED" and _rows()[0].task_id == "86abc" and len(_rows()) == 1
    assert _item(wid).outcome == "ACTION_TAKEN"


def test_a_task_made_by_an_attempt_whose_answer_was_lost_is_found_not_duplicated(env, monkeypatch):
    cfg = _cfg(env, monkeypatch)
    apid, _ = _alert_with_decision(env, cfg)
    made = []

    def lost_answer(call):  # ClickUp makes the task; the connection drops before it can say so
        made.append(call["body"])
        return TimeoutError("timed out")

    http = _http(monkeypatch, lost_answer)
    _approve(cfg, apid)
    assert _record().status == "FAILED" and "no answer from ClickUp" in _record().detail and len(_posts(http)) == 1

    other = {"id": "other", "url": "https://app.clickup.com/t/other", "text_content": "Someone else's task"}
    mine = {"id": "86lost", "url": "https://app.clickup.com/t/86lost", "text_content": made[0]["description"], "status": {"status": "to do", "type": "open"}}
    http = _http(monkeypatch, lambda call: {"tasks": [other, mine]})
    _retry(cfg, apid)
    assert _posts(http) == [] and len(_gets(http)) == 1
    assert _record().status == "VERIFIED" and _record().external_ref == "86lost" and _rows()[0].url == "https://app.clickup.com/t/86lost"


def test_a_stored_task_is_never_recreated_after_a_crash(env, monkeypatch):
    from workforce import actions, db
    from workforce.db import utcnow
    from workforce.models import ActionRecord
    cfg = _cfg(env, monkeypatch)
    apid, _ = _alert_with_decision(env, cfg)
    _http(monkeypatch)
    _approve(cfg, apid)
    with db.session() as s:  # as if the process died after ClickUp answered, before the action was recorded as done
        rec = s.execute(select(ActionRecord)).scalar_one()
        rec.status, rec.external_ref, rec.created_at = "PENDING", "", utcnow() - timedelta(minutes=11)
    with db.session() as s:
        assert actions.fail_unconfirmed(s, cfg) == 1
    assert _record().status == "FAILED"
    http = _http(monkeypatch)
    _retry(cfg, apid)
    assert http.calls == []
    assert _record().status == "VERIFIED" and _record().external_ref == "86abc" and len(_rows()) == 1


def test_when_the_search_fails_nothing_is_created_on_a_guess(env, monkeypatch):
    cfg = _cfg(env, monkeypatch)
    apid, _ = _alert_with_decision(env, cfg)
    _http(monkeypatch, lambda call: http_error(call["url"], 500))
    _approve(cfg, apid)
    http = _http(monkeypatch, lambda call: http_error(call["url"], 502) if call["method"] == "GET" else ok_task(call))
    _retry(cfg, apid)
    assert _posts(http) == [] and _record().status == "FAILED" and _rows()[0].task_id == ""


def test_a_custom_field_makes_the_search_exact(env, monkeypatch):
    cfg = _cfg(env, monkeypatch, idempotency_field="field-uuid")
    apid, _ = _alert_with_decision(env, cfg)
    key = f"homemonde:{apid}:{ACTION}"
    http = _http(monkeypatch, lambda call: http_error(call["url"], 503))
    _approve(cfg, apid)
    assert http.calls[0]["body"]["custom_fields"] == [{"id": "field-uuid", "value": key}]

    found = {"id": "86cf", "url": "https://app.clickup.com/t/86cf", "custom_fields": [{"id": "field-uuid", "value": key}]}
    http = _http(monkeypatch, lambda call: {"tasks": [found]})
    _retry(cfg, apid)
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(http.calls[0]["url"]).query)
    assert json.loads(query["custom_fields"][0]) == [{"field_id": "field-uuid", "operator": "=", "value": key}]
    assert _posts(http) == [] and _record().external_ref == "86cf"


@pytest.mark.parametrize("answer", [{}, {"id": ""}, {"err": "odd"}])
def test_without_a_task_id_the_action_is_not_verified(env, monkeypatch, answer):
    cfg = _cfg(env, monkeypatch)
    apid, wid = _alert_with_decision(env, cfg)
    _http(monkeypatch, lambda call: answer)
    _approve(cfg, apid)
    assert _record().status == "FAILED" and "no task id" in _record().detail and not _events("RESULT_VERIFIED")
    assert _item(wid).outcome == "ACTION_FAILED"


def test_pre_action_checks_still_apply(env, monkeypatch):
    from workforce import actions, db, health
    from workforce.models import Control
    cfg = _cfg(env, monkeypatch)
    apid, _ = _alert_with_decision(env, cfg)
    http = _http(monkeypatch)
    with db.session() as s:
        s.add(Control(tenant_id="homemonde", kind="action", target=ACTION, paused=True))
    with pytest.raises(actions.DecisionError, match="paused"):
        _approve(cfg, apid)
    assert http.calls == [] and _rows() == []
    with db.session() as s:
        assert ACTION in health.paused_set(s, "homemonde", "action")
        s.execute(select(Control)).scalar_one().paused = False
    _approve(cfg, apid)
    assert len(http.calls) == 1 and _events("PRE_ACTION_CHECKS")
    with pytest.raises(actions.DecisionError):
        _approve(cfg, apid)  # decisions are final
    assert len(http.calls) == 1


def test_the_token_never_appears_in_anything_stored(env, monkeypatch):
    from workforce import db
    from workforce.models import ActionRecord, Event, Notification
    cfg = _cfg(env, monkeypatch)
    apid, _ = _alert_with_decision(env, cfg)
    _http(monkeypatch, lambda call: http_error(call["url"], 401, json.dumps({"err": f"bad token {TOKEN}", "ECODE": "OAUTH_019"}).encode()))
    _approve(cfg, apid)
    assert "OAUTH_019" in _record().detail
    with db.session() as s:
        text = [e.msg + json.dumps(e.payload, default=str) for e in s.execute(select(Event)).scalars()]
        text += [n.text for n in s.execute(select(Notification)).scalars()]
        text += [r.detail for r in s.execute(select(ActionRecord)).scalars()]
    text += [r.last_error for r in _rows()]
    assert TOKEN not in "\n".join(text)


def test_a_missing_token_setting_is_a_clear_failure(env, monkeypatch):
    cfg = _cfg(env, monkeypatch)
    monkeypatch.delenv("CLICKUP_TOKEN")
    apid, _ = _alert_with_decision(env, cfg)
    http = _http(monkeypatch)
    _approve(cfg, apid)
    assert http.calls == [] and _record().status == "FAILED" and "CLICKUP_TOKEN" in _record().detail


def test_what_a_sensitive_employee_found_is_not_copied_to_clickup(env, monkeypatch):
    from workforce import clickup, db
    from workforce.models import Approval, User, WorkItem
    cfg = _cfg(env, monkeypatch, handler=False, follow_up_decisions=True)
    apid, wid = _alert_with_decision(env, cfg)
    with db.session() as s:
        s.get(WorkItem, ("homemonde", wid)).employee = "hr_ai"
        s.get(Approval, ("homemonde", apid)).title = "Warn Ramesh about his absences"
        s.get(Approval, ("homemonde", apid)).rationale = "Ramesh was absent 9 days."
        assert s.execute(select(User)).scalars().first()
    http = _http(monkeypatch)
    _approve(cfg, apid)
    clickup.push_pending(cfg)
    sent = json.dumps(_posts(http)[0]["body"])
    assert "Ramesh" not in sent and "stock out" not in sent and "only shown in the app" in sent and wid in sent


def test_pack_validation(env):
    from workforce.tenancy import ClickupConfig
    with pytest.raises(ValidationError, match="must come from the environment"):
        ClickupConfig(token="pk_plain", list_id="1")
    with pytest.raises(ValidationError, match="1 \\(urgent\\) to 4"):
        ClickupConfig(token="${T}", list_id="1", priorities={"HIGH": 9})
    raw = env.cfg.model_dump()
    raw["actions"][ACTION]["handler"] = "clickup"
    with pytest.raises(ValidationError, match="needs a clickup section"):
        type(env.cfg).model_validate(raw)


# ---------------------------------------------------------------- every approved decision

def test_every_approved_decision_becomes_a_follow_up_without_calling_clickup_inside_the_decision(env, monkeypatch):
    from workforce import clickup, db, events
    cfg = _cfg(env, monkeypatch, handler=False, follow_up_decisions=True)
    apid, wid = _alert_with_decision(env, cfg)
    http = _http(monkeypatch)
    _approve(cfg, apid, decision="MODIFIED", params={"quantity": 600})
    assert http.calls == []  # the decision and its action never wait on ClickUp
    assert _record().status == "VERIFIED" and _record().action == ACTION  # the record handler ran as usual
    [row] = _rows()
    assert (row.purpose, row.state, row.task_id) == ("follow_up", "PENDING", "")

    assert clickup.push_pending(cfg) == 1
    [call] = http.calls
    assert "- quantity: 600" in call["body"]["markdown_content"] and "approved with changes by Founder" in call["body"]["markdown_content"]
    [row] = _rows()
    assert (row.state, row.task_id, row.url) == ("CREATED", "86abc", "https://app.clickup.com/t/86abc")
    assert len(_events("CLICKUP_TASK_CREATED")) == 1

    assert clickup.push_pending(cfg) == 0 and len(http.calls) == 1  # a restart changes nothing
    with db.session() as s:
        assert events.verify_chain(s, "homemonde") == (True, None)


def test_a_rejected_decision_has_no_follow_up_and_a_clickup_action_only_one_task(env, monkeypatch):
    from workforce import clickup
    cfg = _cfg(env, monkeypatch, handler=False, follow_up_decisions=True)
    apid, _ = _alert_with_decision(env, cfg)
    http = _http(monkeypatch)
    _approve(cfg, apid, decision="REJECTED", reason="Not now")
    clickup.push_pending(cfg)
    assert _rows() == [] and http.calls == []


def test_a_clickup_action_is_its_own_follow_up(env, monkeypatch):
    from workforce import clickup
    cfg = _cfg(env, monkeypatch, handler=True, follow_up_decisions=True)
    apid, _ = _alert_with_decision(env, cfg)
    http = _http(monkeypatch)
    _approve(cfg, apid)
    clickup.push_pending(cfg)
    assert len(_rows()) == 1 and _rows()[0].purpose == "action" and len(_posts(http)) == 1


def test_a_human_only_decision_gets_a_follow_up_too(env, monkeypatch):
    from workforce import clickup, db
    from workforce.models import Approval
    action_id = next(k for k, a in env.cfg.actions.items() if a.level == 3)
    cfg = _cfg(env, monkeypatch, handler=False, follow_up_decisions=True)
    apid, wid = _alert_with_decision(env, cfg)
    with db.session() as s:
        s.get(Approval, ("homemonde", apid)).action = action_id
    http = _http(monkeypatch)
    _approve(cfg, apid)
    assert _item(wid).outcome == "HUMAN_ACTION"
    clickup.push_pending(cfg)
    assert len(_posts(http)) == 1 and _rows()[0].state == "CREATED"


def test_follow_up_failures_retry_with_backoff_then_surface_and_can_be_retried(env, client, monkeypatch):
    from workforce import clickup, db
    from workforce.db import utcnow
    from workforce.models import User
    cfg = _cfg(env, monkeypatch, handler=False, follow_up_decisions=True, max_attempts=2)
    apid, wid = _alert_with_decision(env, cfg, owner_email="founder2@x.in")
    with db.session() as s:
        s.execute(select(User).where(User.email == "founder2@x.in")).scalar_one().role = "owner"
    http = _http(monkeypatch, lambda call: http_error(call["url"], 503))
    _approve(cfg, apid, email="founder2@x.in")

    clickup.push_pending(cfg)
    [row] = _rows()
    assert row.state == "PENDING" and row.attempts == 1 and row.next_attempt_at > utcnow() and len(_events("CLICKUP_TASK_RETRY")) == 1
    assert clickup.push_pending(cfg) == 0  # waits out the backoff
    _due_now()
    clickup.push_pending(cfg)
    [row] = _rows()
    assert row.state == "FAILED" and row.attempts == 2 and row.task_id == "" and len(_events("CLICKUP_TASK_FAILED")) == 1
    assert len(_notifications("clickup_failed")) == 1 and not _events("CLICKUP_TASK_CREATED")

    # shown where decisions are listed, and a person can ask again; the retry still looks before creating
    csrf = _login(client, "founder@homemonde.in")
    listed = client.get("/api/decisions").json()["decisions"]
    assert listed[0]["id"] == apid and listed[0]["follow_up"]["state"] == "FAILED" and "HTTP 503" in listed[0]["follow_up"]["error"]
    assert client.post(f"/api/approvals/{apid}/follow-up/retry", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.post(f"/api/approvals/{apid}/follow-up/retry", headers={"X-CSRF-Token": csrf}).status_code == 409
    http = _http(monkeypatch)
    clickup.push_pending(cfg)
    assert [c["method"] for c in http.calls] == ["GET", "POST"] and _rows()[0].state == "CREATED"


def test_a_follow_up_cut_off_by_a_crash_looks_before_it_creates(env, monkeypatch):
    from workforce import clickup, db
    from workforce.db import utcnow
    from workforce.models import ClickupTask
    cfg = _cfg(env, monkeypatch, handler=False, follow_up_decisions=True)
    apid, _ = _alert_with_decision(env, cfg)
    http = _http(monkeypatch)
    _approve(cfg, apid)
    with db.session() as s:
        row = s.execute(select(ClickupTask)).scalar_one()
        row.state, row.attempts, row.attempted_at = "CREATING", 1, utcnow()
    assert clickup.push_pending(cfg) == 0 and http.calls == []  # may still be running
    with db.session() as s:
        s.execute(select(ClickupTask)).scalar_one().attempted_at = utcnow() - timedelta(minutes=11)
    mine = {"id": "86crash", "description": f"x workforce-key: homemonde:{apid}:follow_up"}
    http = _http(monkeypatch, lambda call: {"tasks": [mine]})
    clickup.push_pending(cfg)
    assert _posts(http) == [] and _rows()[0].task_id == "86crash" and _rows()[0].url == "https://app.clickup.com/t/86crash"


def test_nothing_happens_without_a_clickup_section(env, monkeypatch):
    from workforce import clickup
    apid, _ = _alert_with_decision(env, env.cfg)
    http = _http(monkeypatch)
    _approve(env.cfg, apid)
    assert clickup.push_pending(env.cfg) == 0 and clickup.poll(env.cfg) == 0 and _rows() == [] and http.calls == []


# ---------------------------------------------------------------- polling

def _created(env, monkeypatch, **clickup_settings):
    cfg = _cfg(env, monkeypatch, **clickup_settings)
    apid, wid = _alert_with_decision(env, cfg)
    _http(monkeypatch)
    _approve(cfg, apid)
    return cfg, apid, wid


def _age_polls(minutes):
    from workforce import db
    from workforce.db import utcnow
    from workforce.models import ClickupTask
    with db.session() as s:
        for r in s.execute(select(ClickupTask)).scalars():
            r.polled_at = utcnow() - timedelta(minutes=minutes)


def test_polling_records_status_and_closed_date_and_is_throttled(env, monkeypatch):
    from workforce import clickup, db, events
    cfg, apid, wid = _created(env, monkeypatch, poll_minutes=30)
    closed_ms = 1793000000000
    answer = {"id": "86abc", "status": {"status": "in progress", "type": "custom"}, "date_closed": None}
    http = _http(monkeypatch, lambda call: answer)

    assert clickup.poll(cfg) == 1
    assert http.calls[0]["url"] == "https://api.clickup.com/api/v2/task/86abc" and http.calls[0]["method"] == "GET"
    assert http.calls[0]["headers"]["Authorization"] == TOKEN
    [row] = _rows()
    assert row.status == "in progress" and row.closed_at is None and row.polled_at is not None
    assert len(_events("CLICKUP_TASK_UPDATED")) == 1

    assert clickup.poll(cfg) == 0 and len(http.calls) == 1  # throttled, and the clock survives a restart (it is in the database)
    _age_polls(31)
    assert clickup.poll(cfg) == 1 and len(_events("CLICKUP_TASK_UPDATED")) == 1  # no change, no new event

    answer = {"id": "86abc", "status": {"status": "complete", "type": "closed"}, "date_closed": str(closed_ms)}
    _age_polls(31)
    clickup.poll(cfg)
    [row] = _rows()
    assert row.status == "complete" and row.status_type == "closed"
    assert row.closed_at.replace(tzinfo=__import__("datetime").timezone.utc).timestamp() == closed_ms / 1000
    assert len(_events("CLICKUP_TASK_UPDATED")) == 2

    # closed tasks are only looked at daily, and a reopened one loses its closed date
    calls = len(http.calls)
    _age_polls(31)
    assert clickup.poll(cfg) == 0 and len(http.calls) == calls
    answer = {"id": "86abc", "status": {"status": "to do", "type": "open"}, "date_closed": None}
    _age_polls(60 * 25)
    clickup.poll(cfg)
    assert _rows()[0].closed_at is None and _rows()[0].status == "to do"
    with db.session() as s:
        assert events.verify_chain(s, "homemonde") == (True, None)


def test_a_deleted_task_is_recorded_and_no_longer_polled(env, monkeypatch):
    from workforce import clickup
    cfg, *_ = _created(env, monkeypatch)
    http = _http(monkeypatch, lambda call: http_error(call["url"], 404))
    clickup.poll(cfg)
    assert _rows()[0].status_type == "deleted"
    _age_polls(60 * 25)
    assert clickup.poll(cfg) == 0 and len(http.calls) == 1


def test_a_read_failure_keeps_what_is_known_and_bad_credentials_notify_once(env, monkeypatch):
    from workforce import clickup
    cfg, *_ = _created(env, monkeypatch)
    _http(monkeypatch, lambda call: http_error(call["url"], 500))
    assert clickup.poll(cfg) == 0
    assert _rows()[0].status == "to do" and "HTTP 500" in _rows()[0].last_error and _notifications("clickup_failed") == []

    _age_polls(31)
    from workforce import db
    from workforce.models import ClickupTask
    with db.session() as s:
        s.execute(select(ClickupTask)).scalar_one().last_error = ""
    _http(monkeypatch, lambda call: http_error(call["url"], 401, b'{"err":"Token invalid","ECODE":"OAUTH_025"}'))
    clickup.poll(cfg)
    _age_polls(31)
    clickup.poll(cfg)
    [n] = _notifications("clickup_failed")
    assert "OAUTH_025" in n.text and len(_events("CLICKUP_POLL_FAILED")) == 1

    _age_polls(31)
    _http(monkeypatch, lambda call: {"id": "86abc", "status": {"status": "to do", "type": "open"}})
    clickup.poll(cfg)
    assert _rows()[0].last_error == ""


# ---------------------------------------------------------------- outcomes

def _outcome(apid):
    from workforce import db
    from workforce.models import DecisionOutcome
    with db.session() as s:
        row = s.get(DecisionOutcome, ("homemonde", apid))
        if row is not None:
            s.expunge(row)
        return row


def _check(cfg):
    from workforce import db, quality
    with db.session() as s:
        return quality.check_outcomes(s, cfg)


def _resync(env, available=None):
    from workforce import data, db
    if available is not None:
        import csv
        with (env.exports / "inventory.csv").open() as f:
            rows = list(csv.DictReader(f))
        write_csv(env.exports / "inventory.csv", [{**r, "available": available} if r["sku"] == "HM-204" else r for r in rows])
    with db.session() as s:
        data.sync_source(s, env.cfg, "exports")


def _age_decision(apid, days):
    from workforce import db
    from workforce.models import ActionRecord, Approval
    with db.session() as s:
        ap = s.get(Approval, ("homemonde", apid))
        ap.decided_at -= timedelta(days=days)
        ap.requested_at -= timedelta(days=days)
        for r in s.execute(select(ActionRecord).where(ActionRecord.approval_id == apid)).scalars():
            r.created_at -= timedelta(days=days)


def test_worked_when_the_alert_clears_after_the_action(env, monkeypatch):
    cfg = _cfg(env, monkeypatch, handler=False)
    apid, wid = _alert_with_decision(env, cfg)
    _approve(cfg, apid)
    _check(cfg)
    assert _outcome(apid).status == "NOT_YET" and "no current data" in _outcome(apid).basis  # no data read since the action yet
    _resync(env)
    _check(cfg)
    assert _outcome(apid).status == "NOT_YET" and "still holds" in _outcome(apid).basis
    _resync(env, available=9000)  # the stock arrived
    assert _check(cfg) == 1
    row = _outcome(apid)
    assert row.status == "WORKED" and "no longer holds" in row.basis and row.settled_at is not None
    [ev] = _events("DECISION_OUTCOME")
    assert ev.payload["outcome"] == "WORKED" and ev.work_id == wid and ev.category == "action"
    settled = row.settled_at
    _resync(env, available=320)  # a verdict stands; the stock falling later is a new alert, not a rewrite of history
    assert _check(cfg) == 0 and _outcome(apid).status == "WORKED" and _outcome(apid).settled_at == settled


def test_did_not_work_when_the_alert_is_still_there_after_the_window(env, monkeypatch):
    cfg = _cfg(env, monkeypatch, handler=False)
    cfg = cfg.model_copy(update={"outcomes": cfg.outcomes.model_copy(update={"window_days": 4})})
    apid, _ = _alert_with_decision(env, cfg)
    _approve(cfg, apid)
    _age_decision(apid, 3)
    _resync(env)
    _check(cfg)
    assert _outcome(apid).status == "NOT_YET"
    _age_decision(apid, 2)
    assert _check(cfg) == 1
    row = _outcome(apid)
    assert row.status == "DID_NOT_WORK" and "still holds 4 days after the action" in row.basis
    assert _events("DECISION_OUTCOME")[0].payload["outcome"] == "DID_NOT_WORK"


def test_an_action_that_failed_cannot_have_worked(env, monkeypatch):
    cfg = _cfg(env, monkeypatch)
    apid, _ = _alert_with_decision(env, cfg)
    _http(monkeypatch, lambda call: http_error(call["url"], 500))
    _approve(cfg, apid)
    _resync(env, available=9000)  # the alert cleared, but not because of anything done here
    _check(cfg)
    assert _outcome(apid).status == "NOT_YET" and "has not run" in _outcome(apid).basis
    _age_decision(apid, 8)
    _check(cfg)
    assert _outcome(apid).status == "UNKNOWN" and "has not run (failed)" in _outcome(apid).basis


def test_data_from_before_the_action_says_nothing_about_it(env, monkeypatch):
    cfg = _cfg(env, monkeypatch, handler=False)
    apid, _ = _alert_with_decision(env, cfg)
    _approve(cfg, apid)
    _check(cfg)  # the last read was before the approval, even though it is still fresh
    assert _outcome(apid).status == "NOT_YET" and "no current data" in _outcome(apid).basis

    def feeds_silent_since_before_the_action():
        from workforce import db
        from workforce.models import ActionRecord, SourceState
        with db.session() as s:
            acted = s.execute(select(ActionRecord)).scalar_one().created_at
            s.get(SourceState, ("homemonde", "exports")).last_success = acted - timedelta(minutes=1)

    _age_decision(apid, 8)  # past the window with nothing to go on: not a failure of the decision
    feeds_silent_since_before_the_action()
    assert _check(cfg) == 0 and _outcome(apid).status == "NOT_YET"
    _age_decision(apid, 7)  # after two windows it says so rather than guess
    feeds_silent_since_before_the_action()
    assert _check(cfg) == 1
    assert _outcome(apid).status == "UNKNOWN" and "no current data" in _outcome(apid).basis


def test_a_decision_without_an_alert_cannot_be_judged(env, monkeypatch):
    from workforce import db
    from workforce.models import WorkItem
    cfg = _cfg(env, monkeypatch, handler=False)
    apid, wid = _alert_with_decision(env, cfg)
    with db.session() as s:
        s.get(WorkItem, ("homemonde", wid)).rule_id = None
    _approve(cfg, apid)
    assert _check(cfg) == 1
    assert _outcome(apid).status == "UNKNOWN" and "no alert" in _outcome(apid).basis


def test_rejected_decisions_get_no_outcome(env, monkeypatch):
    cfg = _cfg(env, monkeypatch, handler=False)
    apid, _ = _alert_with_decision(env, cfg)
    _approve(cfg, apid, decision="REJECTED", reason="No")
    _check(cfg)
    assert _outcome(apid) is None


def test_an_old_archive_is_not_judged_all_at_once(env, monkeypatch):
    cfg = _cfg(env, monkeypatch, handler=False)
    apid, _ = _alert_with_decision(env, cfg)
    _approve(cfg, apid)
    _age_decision(apid, 15)
    _resync(env)
    _check(cfg)
    assert _outcome(apid) is None and _events("DECISION_OUTCOME") == []


def _other_rule_item(env, cfg):
    """Move the decision onto a rule that cannot be re-asked, like a duplicate-invoice check."""
    from workforce import db
    from workforce.models import WorkItem
    rule = next(r for r in cfg.rules if r.kind != "threshold")
    apid, wid = _alert_with_decision(env, cfg)
    with db.session() as s:
        item = s.get(WorkItem, ("homemonde", wid))
        item.rule_id = rule.id
        item.context = {"group": "G1"}
    return rule, apid, wid


def _later_alert(cfg, rule, group, status, outcome):
    from workforce import db, work
    with db.session() as s:
        later = work.create(s, cfg, employee=rule.employee, type_="T", title="Again", origin="check", rule_id=rule.id, context={"group": group})
        work.transition(s, cfg, later, status, "x", outcome=outcome)


def test_other_kinds_of_rule_are_judged_by_whether_the_alert_comes_back(env, monkeypatch):
    cfg = _cfg(env, monkeypatch, handler=False)
    rule, apid, _ = _other_rule_item(env, cfg)
    _approve(cfg, apid)
    _check(cfg)
    assert _outcome(apid).status == "NOT_YET" and "cannot be re-checked" in _outcome(apid).basis

    _later_alert(cfg, rule, "OTHER", "NEEDS_HUMAN_REVIEW", None)  # another group's alert says nothing about this one
    _check(cfg)
    assert _outcome(apid).status == "NOT_YET" and "cannot be re-checked" in _outcome(apid).basis

    _later_alert(cfg, rule, "G1", "NEEDS_HUMAN_REVIEW", None)
    _check(cfg)
    assert _outcome(apid).status == "NOT_YET" and "raised again" in _outcome(apid).basis
    _age_decision(apid, 8)
    _check(cfg)
    assert _outcome(apid).status == "DID_NOT_WORK"


def test_a_returned_alert_that_then_clears_counts_as_worked(env, monkeypatch):
    cfg = _cfg(env, monkeypatch, handler=False)
    rule, apid, _ = _other_rule_item(env, cfg)
    _approve(cfg, apid)
    _later_alert(cfg, rule, "G1", "COMPLETED", "CONDITION_CLEARED")
    _check(cfg)
    assert _outcome(apid).status == "WORKED" and "closed by itself" in _outcome(apid).basis


def test_an_alert_that_closed_by_itself_after_the_action_counts_as_worked(env, monkeypatch):
    from workforce import db, work
    from workforce.models import WorkItem
    cfg = _cfg(env, monkeypatch, handler=False)
    rule, apid, wid = _other_rule_item(env, cfg)
    _approve(cfg, apid)
    with db.session() as s:
        work.transition(s, cfg, s.get(WorkItem, ("homemonde", wid)), "COMPLETED", "Closed by itself", outcome="CONDITION_CLEARED")
    _check(cfg)
    assert _outcome(apid).status == "WORKED" and "closed by itself" in _outcome(apid).basis


def test_clickup_status_is_recorded_alongside_and_shown_in_the_api(env, client, monkeypatch):
    from workforce import clickup, db
    from workforce.models import Approval
    cfg = _cfg(env, monkeypatch, handler=False, follow_up_decisions=True)
    apid, wid = _alert_with_decision(env, cfg)
    with db.session() as s:  # the app reads the real pack, whose action is the same
        s.get(Approval, ("homemonde", apid))
    http = _http(monkeypatch)
    _approve(cfg, apid)
    clickup.push_pending(cfg)
    closed_ms = 1793000000000
    _http(monkeypatch, lambda call: {"id": "86abc", "status": {"status": "complete", "type": "closed"}, "date_closed": str(closed_ms)})
    clickup.poll(cfg)
    _resync(env, available=9000)
    _check(cfg)
    row = _outcome(apid)
    assert row.status == "WORKED" and row.clickup_status == "complete" and row.clickup_closed_at is not None
    assert "ClickUp task is complete" in _events("DECISION_OUTCOME")[0].msg
    assert len(http.calls) == 1

    # a later change in ClickUp still reaches a settled outcome
    _age_polls(60 * 25)
    _http(monkeypatch, lambda call: {"id": "86abc", "status": {"status": "reopened", "type": "custom"}})
    clickup.poll(cfg)
    assert _outcome(apid).clickup_status == "reopened" and _outcome(apid).clickup_closed_at is None and _outcome(apid).status == "WORKED"

    _login(client, "founder@homemonde.in")
    detail = client.get(f"/api/work/{wid}").json()
    ap = detail["approvals"][0]
    assert ap["decision_outcome"]["status"] == "WORKED" and "no longer holds" in ap["decision_outcome"]["basis"]
    assert ap["decision_outcome"]["clickup_status"] == "reopened"
    assert ap["follow_up"]["task_id"] == "86abc" and ap["follow_up"]["url"] == "https://app.clickup.com/t/86abc"
    assert ap["follow_up"]["status"] == "reopened" and ap["follow_up"]["purpose"] == "follow_up"
    assert ap["status"] == "APPROVED" and ap["title"]  # the existing fields are all still there
    listed = client.get("/api/decisions").json()["decisions"]
    assert [d["id"] for d in listed] == [apid] and listed[0]["decision_outcome"]["status"] == "WORKED"


def test_new_fields_are_empty_for_waiting_decisions(env, client):
    from workforce.tenancy import ClickupConfig  # noqa: F401
    apid, wid = _alert_with_decision(env, env.cfg)
    _login(client, "founder@homemonde.in")
    [ap] = client.get("/api/state").json()["approvals"]
    assert ap["id"] == apid and ap["follow_up"] is None and ap["decision_outcome"] is None
    assert client.get("/api/decisions").json()["decisions"] == []


def test_managers_only_see_decisions_from_their_own_areas(env, client, monkeypatch):
    cfg = _cfg(env, monkeypatch, handler=False)
    apid, _ = _alert_with_decision(env, cfg)
    _approve(cfg, apid)
    _login(client, "sales.head@homemonde.in")
    assert client.get("/api/decisions").json()["decisions"] == []
