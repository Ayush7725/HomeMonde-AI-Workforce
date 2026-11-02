"""ClickUp handoff: people own the follow-through on what they approved, in the tool they already use.

Two ways in. A `clickup` action creates its task during the action, under the usual pre-action checks. With
follow_up_decisions on, every approved decision (any handler) is queued in the deciding transaction and created by the
worker afterwards, so no call to ClickUp ever runs while database locks are held.

No duplicates: every attempt is recorded before ClickUp is called, and the task id is committed as soon as it comes
back. A retry after anything but a clean success first asks ClickUp whether the task exists, by a custom field when
the list has one, otherwise by the key's marker line in the description, and adopts what it finds.

Verification is the API returning a task id. Nothing else counts as the task existing."""
import json
import logging
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, object_session

from . import db as dbm
from . import events, notify
from .db import utcnow
from .models import Approval, ClickupTask, DecisionOutcome, User, WorkItem
from .outbound import OutboundError, app_url, request_json, retry_delay_seconds
from .tenancy import ActionConfig, ClickupConfig, TenantConfig, resolve_env

log = logging.getLogger(__name__)
BATCH = 20
POLL_BATCH = 50
BUDGET_SECONDS = 120  # a slow ClickUp delays the worker's loop by at most about this much each pass
STUCK_AFTER = timedelta(minutes=10)
LOOKBACK = timedelta(minutes=10)  # clock difference allowed when searching for a task an earlier attempt made
STOP_POLLING_AFTER = timedelta(days=90)
CLOSED_TASK_POLL = timedelta(days=1)  # finished tasks are rarely reopened, so they are looked at far less often
CLOSED_TYPES = ("closed", "done")
NAME_LIMIT = 250
MAX_DESCRIPTION = 8000


def _marker(key: str) -> str:
    return f"workforce-key: {key}"


def _ms(dt: datetime) -> int:
    return int(dt.replace(tzinfo=timezone.utc).timestamp() * 1000)


def _from_ms(value) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value) / 1000, timezone.utc).replace(tzinfo=None) if value else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _api(cc: ClickupConfig, method: str, path: str, *, body: dict | None = None, query: dict | None = None) -> dict:
    try:
        token = resolve_env(cc.token)
    except ValueError as e:  # names the missing variable only
        raise OutboundError(str(e), permanent=True) from None
    url = cc.api_url.rstrip("/") + path + (f"?{urllib.parse.urlencode(query)}" if query else "")
    return request_json(method, url, headers={"Authorization": token}, body=body, service="ClickUp", secrets=(token,))


def _list_id(cfg: TenantConfig, action: ActionConfig | None) -> str:
    override = action.clickup.list_id if action is not None and action.clickup else None
    try:
        return resolve_env(override or cfg.clickup.list_id)
    except ValueError as e:
        raise OutboundError(str(e), permanent=True) from None


def _assignee(db: Session, cfg: TenantConfig, ap: Approval | None, action: ActionConfig | None) -> int | None:
    """The approver if they have a mapping, then the action's business area, then the default."""
    cc = cfg.clickup
    who = db.get(User, ap.decided_by) if ap is not None and ap.decided_by else None
    by_email = {k.lower(): v for k, v in cc.assignees.items()}
    if who is not None and who.email.lower() in by_email:
        return by_email[who.email.lower()]
    if action is not None and action.area in cc.assignees:
        return cc.assignees[action.area]
    return cc.default_assignee


def _description(db: Session, cfg: TenantConfig, item: WorkItem, ap: Approval | None, label: str, params: dict, key: str) -> str:
    """Markdown from verified parts only: the finding's headline and FACT statements, and the decision as recorded. What
    a sensitive employee (HR) found stays in the app, where access is checked per person."""
    finding = item.finding or {}
    employee = cfg.employees.get(item.employee)
    sensitive = bool(employee and employee.sensitive)
    who = db.get(User, ap.decided_by) if ap is not None and ap.decided_by else None
    out = [f"**Finding:** {finding.get('headline') or item.title}" if not sensitive else "**Finding:** details are only shown in the app.", ""]
    facts = [s.get("text", "") for s in finding.get("statements", []) if s.get("kind") == "FACT"] if not sensitive else []
    if facts:
        out += ["**Verified facts**", *[f"- {f}" for f in facts], ""]
    if ap is not None:
        out.append(f"**Recommendation:** {ap.title}" if not sensitive else f"**Recommendation:** {label}")
        if ap.rationale and not sensitive:
            out.append(f"{ap.rationale}")
        changed = " with changes" if ap.status == "MODIFIED" else ""
        out += ["", f"**Decision:** approved{changed} by {who.name if who else 'an authorised person'} ({ap.id})."]
        if ap.reason and not sensitive:
            out.append(f"Note: {ap.reason}")
    else:
        out.append(f"**Action:** {label}, run automatically under its approved rule.")
    if params and not sensitive:
        out += ["", "**Details**", *[f"- {k}: {v}" for k, v in params.items()]]
    link = app_url(cfg, f"task/{urllib.parse.quote(item.id, safe='')}")
    if link:
        out += ["", f"[Open {item.id} in the Workforce app]({link})"]
    else:
        out += ["", f"Workforce task: {item.id}"]
    body = "\n".join(out)
    if len(body) > MAX_DESCRIPTION:
        body = body[:MAX_DESCRIPTION].rstrip() + "\n\n(cut short; the full finding is in the app)"
    return f"{body}\n\n---\n{_marker(key)}"


def _build(db: Session, cfg: TenantConfig, item: WorkItem, ap: Approval | None, action: ActionConfig | None, action_id: str,
           params: dict, key: str) -> dict:
    cc = cfg.clickup
    label = action.label if action is not None else action_id
    employee = cfg.employees.get(item.employee)
    plain_title = ap.title if ap is not None else f"{label}: {item.title}"
    title = f"{label} ({item.id})" if employee is not None and employee.sensitive else plain_title
    markdown = _description(db, cfg, item, ap, label, params, key)
    body = {"name": title[:NAME_LIMIT], "description": markdown, "markdown_content": markdown}
    assignee = _assignee(db, cfg, ap, action)
    if assignee is not None:
        body["assignees"] = [assignee]
    days = action.clickup.due_days if action is not None and action.clickup and action.clickup.due_days is not None else cc.due_days
    if days is not None:
        start = ap.decided_at if ap is not None and ap.decided_at else utcnow()
        body["due_date"], body["due_date_time"] = _ms(start + timedelta(days=days)), False
    priority = cc.priorities.get(item.priority)
    if priority is not None:
        body["priority"] = priority
    if cc.tags:
        body["tags"] = list(cc.tags)
    if cc.idempotency_field:
        body["custom_fields"] = [{"id": cc.idempotency_field, "value": key}]
    return body


def _create(cc: ClickupConfig, list_id: str, body: dict) -> dict:
    task = _api(cc, "POST", f"/api/v2/list/{urllib.parse.quote(list_id, safe='')}/task", body=body)
    if not task.get("id"):  # not verified; the next attempt looks before making another
        raise OutboundError("ClickUp returned no task id", ambiguous=True)
    return task


def _carries_key(cc: ClickupConfig, task: dict, key: str) -> bool:
    if cc.idempotency_field and any(f.get("id") == cc.idempotency_field and f.get("value") == key
                                    for f in task.get("custom_fields") or [] if isinstance(f, dict)):
        return True
    return any(_marker(key) in str(task.get(k) or "") for k in ("description", "text_content", "markdown_description"))


def _find_existing(cc: ClickupConfig, list_id: str, key: str, since: datetime) -> dict | None:
    """The task an earlier attempt may have made. A failed search raises, so nothing is created on a guess."""
    path = f"/api/v2/list/{urllib.parse.quote(list_id, safe='')}/task"
    query = {"include_closed": "true", "subtasks": "true", "date_created_gt": str(_ms(since - LOOKBACK))}
    if cc.idempotency_field:
        query["custom_fields"] = json.dumps([{"field_id": cc.idempotency_field, "operator": "=", "value": key}])
    for page in range(5):
        tasks = _api(cc, "GET", path, query={**query, "page": str(page)}).get("tasks") or []
        found = next((t for t in tasks if isinstance(t, dict) and t.get("id") and _carries_key(cc, t, key)), None)
        if found or len(tasks) < 100:
            return found
    raise OutboundError("ClickUp has too many recent tasks to check for an earlier attempt")


def _adopt(row: ClickupTask, task: dict) -> None:
    status = task.get("status") if isinstance(task.get("status"), dict) else {}
    tid = str(task["id"])[:64]
    row.state, row.task_id, row.last_error, row.next_attempt_at = "CREATED", tid, "", None
    row.url = str(task.get("url") or f"https://app.clickup.com/t/{tid}")[:300]
    row.status, row.status_type = str(status.get("status") or "")[:64], str(status.get("type") or "")[:20]


def _attempt(s: Session, cfg: TenantConfig, row: ClickupTask, list_id: str, body: dict) -> None:
    """Record the attempt, look for an earlier one's task, create if there is none, and record the id at once."""
    prior = row.attempts > 0
    row.state, row.attempts, row.attempted_at = "CREATING", row.attempts + 1, utcnow()
    s.commit()  # on record before ClickUp hears about it, and nothing is held during the call
    task = _find_existing(cfg.clickup, list_id, row.idempotency_key, row.created_at) if prior else None
    if task is None:
        task = _create(cfg.clickup, list_id, body)
    _adopt(row, task)
    s.commit()


# ---------------------------------------------------------------- handler: clickup

def handle_action(cfg, action, action_id, params, rec, ap, item):
    """Action handler (see actions.HANDLERS). Called after the decision and pre-action checks are committed."""
    s = object_session(rec)
    row = s.execute(select(ClickupTask).where(ClickupTask.idempotency_key == rec.idempotency_key)).scalar_one_or_none()
    if row is None:
        row = ClickupTask(tenant_id=cfg.id, idempotency_key=rec.idempotency_key, purpose="action", work_id=item.id, approval_id=ap.id if ap else None,
                          action_record_id=rec.id, list_id=_list_id(cfg, action), state="PENDING", attempts=0, task_id="", url="", status="",
                          status_type="", last_error="")
        s.add(row)
        s.flush()
    if not row.task_id:
        try:
            _attempt(s, cfg, row, row.list_id, _build(s, cfg, item, ap, action, action_id, params, rec.idempotency_key))
        except OutboundError as e:
            row.state, row.last_error = "FAILED", str(e)
            s.commit()  # the attempt stays on record: the retry will look before creating
            raise
    return row.task_id, True, f"ClickUp task {row.task_id} confirmed · {row.url}"


# ---------------------------------------------------------------- every approved decision as a follow-up

def follow_up_key(cfg: TenantConfig, ap: Approval) -> str:
    return f"{cfg.id}:{ap.id}:follow_up"


def enqueue_follow_up(db: Session, cfg: TenantConfig, ap: Approval, item: WorkItem, action: ActionConfig) -> ClickupTask | None:
    """Inside the deciding transaction: only a row, nothing is sent. A clickup action already is the follow-up."""
    if cfg.clickup is None or not cfg.clickup.follow_up_decisions or action.handler == "clickup":
        return None
    key = follow_up_key(cfg, ap)
    if db.execute(select(ClickupTask.id).where(ClickupTask.idempotency_key == key)).first():
        return None
    try:
        list_id = _list_id(cfg, None)
    except OutboundError as e:
        list_id = cfg.clickup.list_id[:64]
        log.warning("tenant %s: clickup list id for %s not available: %s", cfg.id, ap.id, e)
    row = ClickupTask(tenant_id=cfg.id, idempotency_key=key, purpose="follow_up", work_id=item.id, approval_id=ap.id, list_id=list_id, state="PENDING",
                      attempts=0, task_id="", url="", status="", status_type="", last_error="")
    db.add(row)
    db.flush()
    return row


def _push_one(cfg: TenantConfig, row_id: int) -> bool:
    with dbm.session() as s:
        row = s.get(ClickupTask, row_id)
        if row is None or row.state != "PENDING" or row.task_id:
            return False
        ap = s.get(Approval, (cfg.id, row.approval_id)) if row.approval_id else None
        item = s.get(WorkItem, (cfg.id, row.work_id))
        action = cfg.actions.get(ap.action) if ap is not None else None
        try:
            params = (ap.final_params or ap.params) if ap is not None else {}
            body = _build(s, cfg, item, ap, action, ap.action if ap is not None else row.purpose, params, row.idempotency_key)
            _attempt(s, cfg, row, _list_id(cfg, None), body)
        except OutboundError as e:
            s.rollback()  # the attempt itself was committed before the call
            s.refresh(row)
            _note_failure(s, cfg, row, e)
            return True
        except Exception as e:  # unexpected: its text could hold anything, so only its type is kept
            log.warning("tenant %s: clickup follow-up %s failed unexpectedly: %s", cfg.id, row_id, type(e).__name__)
            s.rollback()
            s.refresh(row)
            _note_failure(s, cfg, row, OutboundError(f"internal error ({type(e).__name__})"))
            return True
        events.emit(s, cfg.id, "CLICKUP_TASK_CREATED", f"Follow-up for {row.approval_id} is ClickUp task {row.task_id}", work_id=row.work_id,
                    approval=row.approval_id, ref=row.task_id, url=row.url)
        return True


def _note_failure(s: Session, cfg: TenantConfig, row: ClickupTask, e: OutboundError) -> None:
    row.last_error = str(e)[:500]
    if e.permanent or row.attempts >= cfg.clickup.max_attempts:
        row.state, row.next_attempt_at = "FAILED", None
        msg = f"The ClickUp follow-up for {row.approval_id} was not created after {row.attempts} attempts: {row.last_error}."
        events.emit(s, cfg.id, "CLICKUP_TASK_FAILED", msg, work_id=row.work_id, approval=row.approval_id, attempts=row.attempts)
        notify.send(s, cfg, kind="clickup_failed", severity="HIGH", title=f"ClickUp follow-up not created · {row.approval_id}", verified=msg, work_id=row.work_id)
    else:
        row.state, row.next_attempt_at = "PENDING", utcnow() + timedelta(seconds=retry_delay_seconds(row.attempts))
        events.emit(s, cfg.id, "CLICKUP_TASK_RETRY", f"The ClickUp follow-up for {row.approval_id} failed (attempt {row.attempts} of "
                    f"{cfg.clickup.max_attempts}): {row.last_error}. It will be tried again.", work_id=row.work_id, approval=row.approval_id, attempts=row.attempts)


def push_pending(cfg: TenantConfig) -> int:
    """Called on every worker loop; quiet unless something is due."""
    if cfg.clickup is None:
        return 0
    with dbm.session() as s:  # an attempt cut off by a crash goes back in line; its retry looks before creating
        for row in s.execute(select(ClickupTask).where(ClickupTask.tenant_id == cfg.id, ClickupTask.purpose == "follow_up",
                                                       ClickupTask.state == "CREATING",
                                                       ClickupTask.attempted_at < utcnow() - STUCK_AFTER)).scalars():
            row.state = "PENDING"
    with dbm.session() as s:
        ids = s.execute(select(ClickupTask.id).where(ClickupTask.tenant_id == cfg.id, ClickupTask.purpose == "follow_up", ClickupTask.state == "PENDING",
                                                     or_(ClickupTask.next_attempt_at.is_(None), ClickupTask.next_attempt_at <= utcnow()))
                        .order_by(ClickupTask.id).limit(BATCH)).scalars().all()
    started, attempted = time.monotonic(), 0
    for row_id in ids:
        if time.monotonic() - started > BUDGET_SECONDS:
            break
        attempted += _push_one(cfg, row_id)
    return attempted


def retry_follow_up(db: Session, cfg: TenantConfig, approval_id: str, user: User) -> ClickupTask:
    """A person asks for a failed follow-up to be tried again. Its earlier attempts are remembered, so it looks first."""
    events.lock_tenant(db, cfg.id)
    row = db.execute(select(ClickupTask).where(ClickupTask.tenant_id == cfg.id, ClickupTask.approval_id == approval_id,
                                               ClickupTask.purpose == "follow_up").with_for_update()).scalar_one_or_none()
    if row is None or row.state != "FAILED":
        raise ValueError("this follow-up did not fail, so there is nothing to retry")
    row.state, row.next_attempt_at, row.last_error = "PENDING", None, ""
    events.emit(db, cfg.id, "CLICKUP_TASK_RETRY", f"{user.name} asked to retry the ClickUp follow-up for {approval_id}", actor=f"user:{user.id}",
                work_id=row.work_id, approval=approval_id, by=user.name)
    return row


# ---------------------------------------------------------------- tracking what happened to the tasks

def poll(cfg: TenantConfig) -> int:
    """Record status and closed date of the tasks made here. Each task is asked about at most every poll_minutes, and the
    timing is kept in the database, so a restart does not start over. Polling never changes anything in ClickUp."""
    if cfg.clickup is None:
        return 0
    now = utcnow()
    with dbm.session() as s:
        due = s.execute(select(ClickupTask.id, ClickupTask.task_id).where(
            ClickupTask.tenant_id == cfg.id, ClickupTask.state == "CREATED", ClickupTask.status_type != "deleted",
            ClickupTask.created_at >= now - STOP_POLLING_AFTER,
            or_(ClickupTask.polled_at.is_(None),
                (ClickupTask.status_type.notin_(CLOSED_TYPES)) & (ClickupTask.polled_at < now - timedelta(minutes=cfg.clickup.poll_minutes)),
                ClickupTask.polled_at < now - CLOSED_TASK_POLL))
            .order_by(ClickupTask.polled_at.is_not(None), ClickupTask.polled_at).limit(POLL_BATCH)).all()
    started, done, broken = time.monotonic(), 0, None
    for row_id, task_id in due:
        if time.monotonic() - started > BUDGET_SECONDS:
            break
        try:
            task = _api(cfg.clickup, "GET", f"/api/v2/task/{urllib.parse.quote(task_id, safe='')}")
            failure = None
        except OutboundError as e:
            task, failure = None, e
        with dbm.session() as s:
            row = s.get(ClickupTask, row_id)
            row.polled_at = utcnow()
            if failure is not None and failure.status == 404:
                task = {"status": {"status": "deleted", "type": "deleted"}, "date_closed": None}
            elif failure is not None:
                fresh = not row.last_error
                row.last_error = str(failure)[:500]
                log.warning("tenant %s: could not read ClickUp task %s: %s", cfg.id, task_id, row.last_error)
                if fresh and failure.permanent:
                    broken = row.last_error
                continue
            row.last_error = ""
            _record_status(s, cfg, row, task)
            done += 1
    if broken:  # bad credentials affect every task: one notice, not one per task
        with dbm.session() as s:
            msg = f"ClickUp tasks cannot be read, so their status is out of date: {broken}."
            events.emit(s, cfg.id, "CLICKUP_POLL_FAILED", msg)
            notify.send(s, cfg, kind="clickup_failed", severity="MEDIUM", title="ClickUp status not updating", verified=msg)
    return done


def _record_status(s: Session, cfg: TenantConfig, row: ClickupTask, task: dict) -> None:
    status = task.get("status") if isinstance(task.get("status"), dict) else {}
    name, type_ = str(status.get("status") or row.status)[:64], str(status.get("type") or row.status_type)[:20]
    closed = _from_ms(task.get("date_closed")) or _from_ms(task.get("date_done"))
    if type_ not in CLOSED_TYPES:
        closed = None  # reopened
    changed = (name, type_, closed) != (row.status, row.status_type, row.closed_at)
    row.status, row.status_type, row.closed_at = name, type_, closed
    if not changed:
        return
    events.emit(s, cfg.id, "CLICKUP_TASK_UPDATED", f"ClickUp task {row.task_id} is now {name}" + (" and closed" if closed else ""),
                work_id=row.work_id, approval=row.approval_id, ref=row.task_id, clickup_status=name)
    if row.approval_id:
        outcome = s.get(DecisionOutcome, (cfg.id, row.approval_id))
        if outcome is not None:
            outcome.clickup_status, outcome.clickup_closed_at = name, closed


def for_approval(db: Session, cfg: TenantConfig, approval_id: str) -> dict | None:
    row = db.execute(select(ClickupTask).where(ClickupTask.tenant_id == cfg.id, ClickupTask.approval_id == approval_id)
                     .order_by(ClickupTask.id.desc()).limit(1)).scalar_one_or_none()
    if row is None:
        return None
    return {"purpose": row.purpose, "state": row.state, "task_id": row.task_id or None, "url": row.url or None, "status": row.status or None,
            "closed_at": row.closed_at.isoformat() + "Z" if row.closed_at else None, "attempts": row.attempts, "error": row.last_error or None}
