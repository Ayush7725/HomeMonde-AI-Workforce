"""AI quality control (Lock 16).

1. Reviews: whether a finding or recommendation turned out right, from a person or from the rule's automatic
   outcome check after N days. Accuracy per employee = (correct + half of partly) / reviewed; a person's verdict
   overrides the automatic one.
2. Scenario suite: tenants/<id>/evals.yaml lists known business situations with the expected work, findings and
   recommendations. Each scenario runs the real pipeline (rules, tools, models, validation) in a throwaway database;
   results are stored per model pair so providers can be compared on identical scenarios."""
import hashlib
import tempfile
import uuid
from datetime import date, timedelta
from pathlib import Path

import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import ai_settings, data, db, evals, events, expr, notify, providers, rules, runtime, tenancy, work
from .db import utcnow
from .settings import get_settings
from .metrics import MetricEngine
from .models import ActionRecord, Evidence, EvalCandidate, EvalResult, EvalRun, FindingReview, LlmUsage, Record, SourceState, Tenant, User, WorkItem
from .tenancy import ModelRoute, TenantConfig

VERDICTS = ("CORRECT", "PARTLY", "WRONG", "NOT_USEFUL")  # NOT_USEFUL: not a mistake, but the alert was not worth raising
DOWN = ("WRONG", "NOT_USEFUL")


class ReviewError(Exception):
    pass


# ---------------------------------------------------------------- reviews and accuracy

def review(db_: Session, cfg: TenantConfig, work_id: str, user: User, verdict: str, note: str = "") -> FindingReview:
    if verdict not in VERDICTS:
        raise ReviewError("verdict must be CORRECT, PARTLY, WRONG or NOT_USEFUL")
    item = db_.get(WorkItem, (cfg.id, work_id))
    if item is None or item.parent_id or not item.finding:
        raise ReviewError("only findings can be reviewed")
    row = db_.execute(select(FindingReview).where(FindingReview.tenant_id == cfg.id, FindingReview.work_id == work_id,
                                                  FindingReview.source == "human")).scalar_one_or_none()
    if row is None:
        row = FindingReview(tenant_id=cfg.id, work_id=work_id, employee=item.employee, source="human")
        db_.add(row)
    row.verdict, row.note, row.reviewer, row.created_at = verdict, note.strip()[:1000], user.id, utcnow()
    events.emit(db_, cfg.id, "FINDING_REVIEWED", f"{user.name} marked {work_id} {verdict.lower().replace('_', ' ')}" + (f" · {row.note}" if row.note else ""),
                actor=f"user:{user.id}", work_id=work_id, emp=item.employee, verdict=verdict)
    if verdict == "WRONG":
        _ask_for_test(db_, cfg, item)
    else:
        _withdraw_candidate(db_, cfg, work_id)
    return row


def _queue_candidate(db_: Session, cfg: TenantConfig, item: WorkItem) -> None:
    """Keep the test draft for a person to finish. A review changed later updates it, and a dismissed one stays dismissed."""
    if not item.finding or item.parent_id:
        return
    review_ = db_.execute(select(FindingReview).where(FindingReview.tenant_id == cfg.id, FindingReview.work_id == item.id)
                          .order_by(FindingReview.source.desc())).scalars().first()  # a person's review first
    row = db_.execute(select(EvalCandidate).where(EvalCandidate.tenant_id == cfg.id, EvalCandidate.work_id == item.id)).scalar_one_or_none()
    draft = draft_scenario(db_, cfg, item.id)
    if row is None:
        row = EvalCandidate(tenant_id=cfg.id, work_id=item.id, scenario_id=scenario_id(item.id), employee=item.employee)
        db_.add(row)
    elif row.status == "WITHDRAWN":
        row.status = "PENDING"
    row.source, row.note, row.draft = review_.source if review_ else "human", review_.note if review_ else "", draft
    db_.flush()


def _withdraw_candidate(db_: Session, cfg: TenantConfig, work_id: str) -> None:
    """The person changed their mind: it was not wrong after all, so no test is needed unless they change it back."""
    row = db_.execute(select(EvalCandidate).where(EvalCandidate.tenant_id == cfg.id, EvalCandidate.work_id == work_id)).scalar_one_or_none()
    if row is not None and row.status == "PENDING":
        row.status = "WITHDRAWN"


def _ask_for_test(db_: Session, cfg: TenantConfig, item: WorkItem) -> None:
    """A wrong answer becomes a quality test, so the same mistake is caught before it can happen again."""
    if scenario_id(item.id) in {sc.get("id") for sc in load_suite(cfg.id)}:
        return
    _queue_candidate(db_, cfg, item)
    notify.send(db_, cfg, kind="quality", severity="MEDIUM", title=f"Turn {item.id} into a quality test",
                verified=f"{item.id} was marked wrong. Download its test draft from the task, write down the right answer, "
                         f"and add it to the quality tests so this mistake is checked on every run.",
                work_id=item.id, employee=item.employee)


def override_rate(db_: Session, tenant_id: str, days: int = 30) -> dict[str, dict]:
    """How often people did not accept an AI employee's recommendation as proposed (changed, rejected or sent back)."""
    from .models import Approval
    since = utcnow() - timedelta(days=days)
    out: dict[str, dict] = {}
    for a in db_.execute(select(Approval).where(Approval.tenant_id == tenant_id, Approval.decided_at >= since,
                                                Approval.status.in_(["APPROVED", "MODIFIED", "REJECTED", "MORE_INVESTIGATION"]))).scalars():
        e = out.setdefault(a.employee, {"decided": 0, "accepted": 0, "changed": 0, "rejected": 0, "sent_back": 0})
        e["decided"] += 1
        e[{"APPROVED": "accepted", "MODIFIED": "changed", "REJECTED": "rejected", "MORE_INVESTIGATION": "sent_back"}[a.status]] += 1
    for e in out.values():
        e["rate"] = round((e["decided"] - e["accepted"]) / e["decided"], 3)
    return out


RULE_REVIEW_MIN = 5  # judged alerts needed before a rule's track record means anything
RULE_REVIEW_SHARE = 0.5  # more than half judged wrong or turned down: the rule itself needs a look


def rule_feedback(db_: Session, cfg: TenantConfig, days: int = 30) -> dict[str, dict]:
    """Per rule: how its alerts were judged by people in the last `days` (a review verdict, else the decision on its
    suggestion). Turned down = marked wrong, or the suggestion rejected."""
    from .models import Approval
    since = utcnow() - timedelta(days=days)
    items = db_.execute(select(WorkItem.id, WorkItem.rule_id).where(
        WorkItem.tenant_id == cfg.id, WorkItem.parent_id.is_(None), WorkItem.rule_id.isnot(None), WorkItem.created_at >= since)).all()
    rule_of = dict(items)
    verdict: dict[str, str] = {}
    for r in db_.execute(select(FindingReview).where(FindingReview.tenant_id == cfg.id, FindingReview.work_id.in_(list(rule_of)))).scalars():
        if r.work_id not in verdict or r.source == "human":
            verdict[r.work_id] = "down" if r.verdict in DOWN else "up"
    for a in db_.execute(select(Approval).where(Approval.tenant_id == cfg.id, Approval.work_id.in_(list(rule_of)),
                                                Approval.status.in_(["APPROVED", "MODIFIED", "REJECTED"]))).scalars():
        verdict.setdefault(a.work_id, "down" if a.status == "REJECTED" else "up")
    out: dict[str, dict] = {}
    for wid, rid in rule_of.items():
        e = out.setdefault(rid, {"alerts": 0, "judged": 0, "turned_down": 0})
        e["alerts"] += 1
        if wid in verdict:
            e["judged"] += 1
            e["turned_down"] += verdict[wid] == "down"
    for e in out.values():
        e["share_turned_down"] = round(e["turned_down"] / e["judged"], 3) if e["judged"] else None
    return out


def propose_rule_reviews(db_: Session, cfg: TenantConfig) -> int:
    """Learning from corrections: a rule whose alerts people keep turning down gets a review task for the owners,
    with its track record and condition. Rules are never changed automatically; an owner edits the company pack."""
    made = 0
    for rule in cfg.rules:
        fb = rule_feedback(db_, cfg).get(rule.id)
        if not fb or fb["judged"] < RULE_REVIEW_MIN or fb["share_turned_down"] <= RULE_REVIEW_SHARE:
            continue
        key = f"rule_review:{rule.id}"
        if work.open_or_recent(db_, cfg.id, key, 30 * 24):
            continue
        cond = rule.when or rule.kind.replace("_", " ")
        facts = [f"In the last 30 days people judged {fb['judged']} of its {fb['alerts']} alerts and turned down {fb['turned_down']}.",
                 f"It raises an alert when: {cond}.",
                 "Rules are never changed automatically. If the threshold no longer fits, an owner updates it in the company settings."]
        emp = cfg.question_employee()
        item = work.create(db_, cfg, employee=emp, type_="RULE_REVIEW", priority="MEDIUM", status="NEEDS_HUMAN_REVIEW",
                           title=f"Review the rule: {rule.description or rule.id}"[:300], subject=rule.id, origin="quality",
                           dedupe_key=key, context={"rule_id": rule.id, "feedback": fb},
                           next_step="An owner decides whether the rule should change", msg=f"Rule {rule.id} is turned down too often; review proposed")
        item.finding = {"outcome": "FINDING", "headline": f"People turned down {fb['turned_down']} of {fb['judged']} recent alerts from this rule",
                        "statements": [{"kind": "FACT", "text": f, "refs": []} for f in facts], "evidence_quality": "CONFIRMED",
                        "quality_basis": ["Counted from people's own reviews and decisions"], "impact": "", "unknowns": [],
                        "recommendation": None, "ai": False}
        made += 1
    return made


def accuracy(db_: Session, tenant_id: str, days: int = 90) -> dict[str, dict]:
    since = utcnow() - timedelta(days=days)
    best: dict[str, FindingReview] = {}
    for r in db_.execute(select(FindingReview).where(FindingReview.tenant_id == tenant_id, FindingReview.created_at >= since)).scalars():
        if r.verdict != "NOT_USEFUL" and (r.work_id not in best or r.source == "human"):  # usefulness is not accuracy
            best[r.work_id] = r
    out: dict[str, dict] = {}
    for r in best.values():
        e = out.setdefault(r.employee, {"correct": 0, "partly": 0, "wrong": 0})
        e[r.verdict.lower()] += 1
    for e in out.values():
        n = e["correct"] + e["partly"] + e["wrong"]
        e["reviewed"] = n
        e["score"] = round((e["correct"] + 0.5 * e["partly"]) / n, 3) if n else None
    return out


def check_outcomes(db_: Session, cfg: TenantConfig) -> int:
    """Run each rule's outcome check once it is due. Skips while the data needed is not current."""
    now, done = utcnow(), 0
    for rule in cfg.rules:
        oc = rule.outcome_check
        if not oc:
            continue
        reviewed = select(FindingReview.work_id).where(FindingReview.tenant_id == cfg.id, FindingReview.source == "auto")
        due = db_.execute(select(WorkItem).where(
            WorkItem.tenant_id == cfg.id, WorkItem.rule_id == rule.id, WorkItem.status == "COMPLETED", WorkItem.parent_id.is_(None),
            WorkItem.created_at <= now - timedelta(days=oc.after_days), WorkItem.id.notin_(reviewed))).scalars().all()
        if not due:
            continue
        if any(data.freshness(db_, cfg, d)[0] != "CURRENT" for d in rules.rule_datasets(cfg, rule)):
            continue
        engine = MetricEngine(db_, cfg)
        for item in due:
            taken = 1 if db_.execute(select(ActionRecord.id).where(
                ActionRecord.tenant_id == cfg.id, ActionRecord.work_id == item.id, ActionRecord.status.in_(["EXECUTED", "VERIFIED"]))).first() else 0
            results = []
            for group in work.item_groups(item.context) or [None]:  # a batched alert is right only if right for every group
                env = {m: engine.for_group(m, rule.for_each, group) for m in expr.names(oc.correct_when) if m != "action_taken"}
                env["action_taken"] = taken
                results.append(expr.evaluate(oc.correct_when, env))
            if any(r is None for r in results):
                continue
            ok = all(results)
            verdict = "CORRECT" if ok else "WRONG"
            db_.add(FindingReview(tenant_id=cfg.id, work_id=item.id, employee=item.employee, source="auto", verdict=verdict,
                                  note=f"{oc.correct_when} checked after {oc.after_days} days"))
            events.emit(db_, cfg.id, "OUTCOME_CHECKED", f"Outcome check for {item.id}: {verdict.lower()} ({oc.correct_when})",
                        work_id=item.id, emp=item.employee, verdict=verdict)
            if verdict == "WRONG":
                _ask_for_test(db_, cfg, item)
            done += 1
    return done + track_decisions(db_, cfg)


# ---------------------------------------------------------------- did the decision fix it?

DECISION_FINAL = ("WORKED", "DID_NOT_WORK", "UNKNOWN")
DECISION_BATCH = 200


def _acted_at(db_: Session, cfg: TenantConfig, ap) -> tuple[object, str]:
    """When the approved decision took effect, or (None, why not) if it has not. A person carries out a level 3 action
    themselves, so for those the decision is the moment. A failed action cannot have fixed anything."""
    action = cfg.actions.get(ap.action)
    if action is not None and action.level == 3:
        return ap.decided_at, ""
    rec = db_.execute(select(ActionRecord).where(ActionRecord.tenant_id == cfg.id, ActionRecord.approval_id == ap.id)).scalar_one_or_none()
    if rec is None or rec.status not in ("EXECUTED", "VERIFIED"):
        return None, "the approved action has not run" + (f" ({rec.status.lower()})" if rec else "")
    return rec.created_at, ""


def _data_since(db_: Session, cfg: TenantConfig, rule, since) -> bool:
    """Every dataset the rule reads is current and was read after the action: older figures cannot show its effect."""
    for name in rules.rule_datasets(cfg, rule):
        if data.freshness(db_, cfg, name)[0] != "CURRENT":
            return False
        state = db_.get(SourceState, (cfg.id, cfg.datasets[name].source))
        if state is None or state.last_success is None or state.last_success < since:
            return False
    return True


def _alert_now(db_: Session, cfg: TenantConfig, rule, item: WorkItem, acted_at) -> tuple[str, str]:
    """Is the alert behind this decision still true? ("cleared" | "firing" | "unknown", in plain words)."""
    if item.outcome == "CONDITION_CLEARED" and item.completed_at and item.completed_at >= acted_at:
        return "cleared", "the alert closed by itself after the action"
    if rule.kind == "threshold":
        # An alert acted on is closed, so the rules never revisit it: the rule's own condition is asked again here.
        if not _data_since(db_, cfg, rule, acted_at):
            return "unknown", "no current data read since the action"
        engine = MetricEngine(db_, cfg)
        results = []
        for group in work.item_groups(item.context or {}) or [None]:
            env = {m: engine.for_group(m, rule.for_each, group, exact=True) for m in expr.names(rule.when)}
            results.append(expr.evaluate(rule.when, env))
        if any(r is True for r in results):
            return "firing", "the alert's condition still holds"
        if all(r is False for r in results):
            return "cleared", "the alert's condition no longer holds on data read after the action"
        return "unknown", "the figures needed to judge the alert are missing"
    # Other kinds of rule (conflicts, invoice checks, duplicates) only speak by raising the alert again.
    groups = {str(g) for g in work.item_groups(item.context or {})}
    later = db_.execute(select(WorkItem).where(WorkItem.tenant_id == cfg.id, WorkItem.rule_id == rule.id, WorkItem.parent_id.is_(None),
                                               WorkItem.created_at > acted_at).order_by(WorkItem.created_at)).scalars().all()
    later = [w for w in later if not groups or groups & {str(g) for g in work.item_groups(w.context or {})}]
    if any(w.outcome == "CONDITION_CLEARED" for w in later) and all(w.status in work.TERMINAL for w in later):
        return "cleared", "the alert was raised again after the action, then closed by itself"
    if later:
        return "firing", "the alert was raised again after the action"
    return "unknown", "this kind of alert cannot be re-checked until the rule raises it again"


def _judge_decision(db_: Session, cfg: TenantConfig, ap, item: WorkItem | None, window: timedelta, now) -> tuple[str, str]:
    rule = next((r for r in cfg.rules if r.id == item.rule_id), None) if item is not None and item.rule_id else None
    if rule is None:
        return "UNKNOWN", "no alert behind this decision, so there is nothing to re-check"
    acted_at, why_not = _acted_at(db_, cfg, ap)
    if acted_at is None:
        if now - ap.decided_at < window:
            return "NOT_YET", why_not
        return "UNKNOWN", why_not
    state, basis = _alert_now(db_, cfg, rule, item, acted_at)
    if state == "cleared":
        return "WORKED", basis
    if now - acted_at < window:
        return "NOT_YET", basis
    if state == "firing":
        return "DID_NOT_WORK", f"{basis} {window.days} days after the action"
    # Past the window with nothing to go on: wait one more window for data, then say so rather than guess.
    return ("NOT_YET", basis) if now - acted_at < 2 * window else ("UNKNOWN", basis)


def track_decisions(db_: Session, cfg: TenantConfig) -> int:
    """Give each approved decision an outcome: WORKED when the alert behind it cleared after the action, DID_NOT_WORK
    when it is still there once outcomes.window_days have passed, NOT_YET until then, and UNKNOWN when it cannot be
    checked. WORKED means the alert cleared afterwards; it cannot prove that the action is why."""
    from .models import Approval, ClickupTask, DecisionOutcome
    now, window = utcnow(), timedelta(days=cfg.outcomes.window_days)
    settled = select(DecisionOutcome.approval_id).where(DecisionOutcome.tenant_id == cfg.id, DecisionOutcome.status.in_(DECISION_FINAL))
    waiting = select(DecisionOutcome.approval_id).where(DecisionOutcome.tenant_id == cfg.id, DecisionOutcome.status == "NOT_YET")
    # Only what was decided recently starts being tracked, so turning this on does not judge the whole archive at once.
    approvals = db_.execute(select(Approval).where(
        Approval.tenant_id == cfg.id, Approval.status.in_(["APPROVED", "MODIFIED"]), Approval.id.notin_(settled),
        (Approval.decided_at >= now - 2 * window) | Approval.id.in_(waiting)).order_by(Approval.decided_at).limit(DECISION_BATCH)).scalars().all()
    changed = 0
    for ap in approvals:
        item = db_.get(WorkItem, (cfg.id, ap.work_id))
        status, basis = _judge_decision(db_, cfg, ap, item, window, now)
        row = db_.get(DecisionOutcome, (cfg.id, ap.id))
        if row is None:
            row = DecisionOutcome(tenant_id=cfg.id, approval_id=ap.id, work_id=ap.work_id, status="NOT_YET", basis="", clickup_status="")
            db_.add(row)
        task = db_.execute(select(ClickupTask).where(ClickupTask.tenant_id == cfg.id, ClickupTask.approval_id == ap.id)
                           .order_by(ClickupTask.id.desc()).limit(1)).scalar_one_or_none()
        if task is not None:
            row.clickup_status, row.clickup_closed_at = task.status, task.closed_at
        row.checked_at, row.basis = now, basis
        if status != row.status:
            row.status = status
        if status in DECISION_FINAL:
            row.settled_at = now
            people = f" ClickUp task is {task.status}." if task is not None and task.status else ""
            events.emit(db_, cfg.id, "DECISION_OUTCOME", f"Decision {ap.id}: {status.replace('_', ' ').lower()} · {basis}.{people}",
                        work_id=ap.work_id, emp=ap.employee, approval=ap.id, outcome=status, clickup_status=task.status if task else None)
            changed += 1
    return changed


# ---------------------------------------------------------------- scenario suite

def suite_path(slug: str) -> Path:
    return tenancy.pack_path(slug).parent / "evals.yaml"


def load_suite(slug: str) -> list[dict]:
    """evals.yaml, then every file in the evals/ folder next to it, so a new batch of real cases can be its own file."""
    main = suite_path(slug)
    scenarios, seen = [], set()
    for p in [main, *sorted(main.parent.glob("evals/*.yaml"))]:
        if not p.exists():
            continue
        found = yaml.safe_load(p.read_text()) or []
        if not isinstance(found, list):
            raise ValueError(f"{p}: expected a list of scenarios")
        for sc in found:
            evals.validate_scenario(sc, str(p))
            if sc["id"] in seen:
                raise ValueError(f"{p}: scenario {sc['id']} is defined twice")
            seen.add(sc["id"])
            scenarios.append(sc)
    return scenarios


def scenario_id(work_id: str) -> str:
    return "case_" + work_id.lower().replace("-", "_")


def needs_test(db_: Session, cfg: TenantConfig) -> list[dict]:
    """Findings judged wrong (a person's verdict beats the automatic one) that are not in the quality tests yet."""
    best: dict[str, FindingReview] = {}
    for r in db_.execute(select(FindingReview).where(FindingReview.tenant_id == cfg.id)).scalars():
        if r.work_id not in best or r.source == "human":
            best[r.work_id] = r
    have = {sc.get("id") for sc in load_suite(cfg.id)}
    return [{"work_id": r.work_id, "employee": r.employee, "note": r.note, "source": r.source}
            for r in best.values() if r.verdict == "WRONG" and scenario_id(r.work_id) not in have]


def candidates(db_: Session, cfg: TenantConfig, status: str = "PENDING") -> list[EvalCandidate]:
    """The golden-set queue. A draft that has reached the test files is marked added."""
    have = {sc.get("id") for sc in load_suite(cfg.id)}
    rows = db_.execute(select(EvalCandidate).where(EvalCandidate.tenant_id == cfg.id).order_by(EvalCandidate.created_at, EvalCandidate.id)).scalars().all()
    for r in rows:
        if r.status == "PENDING" and r.scenario_id in have:
            r.status = "ADDED"
    return [r for r in rows if r.status == status]


def dismiss_candidate(db_: Session, cfg: TenantConfig, candidate_id: int, user: User) -> None:
    row = db_.get(EvalCandidate, candidate_id)
    if row is None or row.tenant_id != cfg.id:
        raise ReviewError("no such candidate")
    row.status = "DISMISSED"
    events.emit(db_, cfg.id, "EVAL_CANDIDATE_DISMISSED", f"{user.name} decided {row.work_id} does not need a quality test",
                actor=f"user:{user.id}", work_id=row.work_id)


def _anon(value) -> str:
    return "anon-" + hashlib.sha256(str(value).encode()).hexdigest()[:8]


def draft_scenario(db_: Session, cfg: TenantConfig, work_id: str) -> str:
    """A quality-test draft rebuilt from the exact source records a finding relied on, dated relative to the day it ran.
    The right answer is left for a person to write: the draft fails until they do."""
    item = db_.get(WorkItem, (cfg.id, work_id))
    if item is None or item.parent_id or not item.finding:
        raise ReviewError("only findings can be turned into tests")
    ev = db_.execute(select(Evidence).where(Evidence.tenant_id == cfg.id, Evidence.work_id == work_id)).scalars().all()
    ids = sorted({i for e in ev for i in (e.record_ids or [])})
    truncated = [e.name for e in ev if (e.record_count or 0) > len(e.record_ids or [])]
    ref = item.created_at.date()
    datasets: dict[str, list] = {}
    latest: dict[tuple, Record] = {}
    for rec in db_.execute(select(Record).where(Record.tenant_id == cfg.id, Record.id.in_(ids))).scalars() if ids else []:
        ds = cfg.datasets.get(rec.dataset)
        if ds is None:
            continue
        if ds.mode == "snapshot":  # a test holds one snapshot: the latest the finding saw for each key
            k = (rec.dataset, "|".join(str(rec.data.get(f)) for f in ds.key))
            if k not in latest or (rec.occurred_on or ref) > (latest[k].occurred_on or ref):
                latest[k] = rec
            continue
        datasets.setdefault(rec.dataset, []).append(_draft_row(ds, rec.data, ref))
    for (name, _), rec in latest.items():
        datasets.setdefault(name, []).append(_draft_row(cfg.datasets[name], rec.data, ref))
    expect: dict = {}
    if item.origin in ("rule", "check"):
        expect["work"] = [{"type": item.type, "group": g} for g in work.item_groups(item.context)]
    expect["findings"] = {item.type: {"outcome": [evals.PLACEHOLDER]}}
    review_ = db_.execute(select(FindingReview).where(FindingReview.tenant_id == cfg.id, FindingReview.work_id == work_id)
                          .order_by(FindingReview.source)).scalars().first()
    sc = {"id": scenario_id(work_id), "description": f"{item.title} — marked wrong" + (f": {review_.note}" if review_ and review_.note else ""),
          "datasets": datasets, "expect": expect,
          "reference": {"explanation": evals.PLACEHOLDER, "root_cause": evals.PLACEHOLDER, "action": evals.PLACEHOLDER,
                        "must_mention": [], "must_not_say": []}}
    if item.origin == "question":
        sc["question"] = item.context.get("question") or item.subject
    head = [f"# Quality-test draft from {work_id} ({item.created_at:%Y-%m-%d}). Dates are relative to the day it ran.",
            "# Before adding it to evals.yaml: replace WRITE_THE_RIGHT_ANSWER with the outcome that was right",
            "# (FINDING, NO_ISSUE, DATA_CONFLICT, DATA_STALE, ...) and add any quality/recommendation/mentions checks.",
            "# Write the reference too: what really happened, why, and what should be done, in your own words. must_mention",
            "# lists codes and figures a good answer has to contain; must_not_say lists the mistake it made.",
            "# Personal fields are replaced with anon-... placeholders.",
            f"# The AI said: {' '.join(str(item.finding.get('headline', '')).split())}"]
    if truncated:
        head.append(f"# Some evidence used more rows than were kept for drill-down ({', '.join(sorted(set(truncated)))}); check totals.")
    return "\n".join(head) + "\n" + yaml.safe_dump([sc], sort_keys=False, allow_unicode=True, width=140)


def _draft_row(ds, row: dict, ref: date) -> dict:
    out = {}
    for name, spec in ds.fields.items():
        v = row.get(name)
        if v is None:
            continue
        if spec.sensitive:
            v = _anon(v)
        elif spec.type == "date":
            d = (ref - date.fromisoformat(str(v)[:10])).days
            if name == ds.date_field:
                out["days_ago"] = d
                continue
            v = "today" if d == 0 else (f"today-{d}" if d > 0 else f"today+{-d}")
        out[name] = v
    return out


def _test_runs(cfg: TenantConfig, sc: dict) -> int:
    """Higher-risk employees (those that can propose actions) are tested more than once: every run must pass."""
    if sc.get("runs"):
        return int(sc["runs"])
    types = {w["type"] for w in (sc.get("expect") or {}).get("work") or []}
    emps = {r.employee for r in cfg.rules if r.work_type in types}
    if sc.get("question"):
        emps.add(cfg.question_employee())
    n = 1
    for e in emps:
        ec = cfg.employees[e]
        n = max(n, ec.test_runs or (3 if ec.actions else 1))
    return n


def _date(value, today: date) -> str | None:
    """'today', 'today-4', 'today+2' or an ISO date."""
    if value is None or value == "":
        return None
    s = str(value).strip()
    if s.startswith("today"):
        rest = s[5:]
        return (today + timedelta(days=int(rest or 0))).isoformat()
    return date.fromisoformat(s).isoformat()


def _expand(ds, rows: list[dict], today: date) -> list[dict]:
    out = []
    for row in rows:
        ago = row.get("days_ago")
        if ago is None or not ds.date_field:
            spans = [None]
        else:
            lo, hi = (ago, ago) if isinstance(ago, int) else (ago[0], ago[1])
            spans = list(range(lo, hi + 1))
        for d in spans:
            rec = {}
            for name, spec in ds.fields.items():
                v = row.get(name)
                if name == ds.date_field and d is not None:
                    v = (today - timedelta(days=d)).isoformat()
                elif spec.type == "date":
                    v = _date(v, today)
                else:
                    v = data._convert(spec.model_copy(update={"format": None}), v)
                rec[name] = v
            if len(spans) > 1 and ds.date_field not in ds.key:  # one row per day: keep keys unique
                rec.update({k: f"{rec[k]}-{d}" for k in ds.key if k != ds.date_field and isinstance(rec[k], str)})
            out.append(rec)
    return out


def _load(db_: Session, cfg: TenantConfig, datasets: dict, sources: dict | None = None) -> None:
    today = data.today(cfg)
    now = utcnow()
    for name, rows in (datasets or {}).items():
        ds = cfg.datasets[name]
        for rec in _expand(ds, rows, today):
            natural = "|".join(str(rec[k]) for k in ds.key)
            key, occurred = (f"{natural}|{today}", today) if ds.mode == "snapshot" else \
                (natural, date.fromisoformat(rec[ds.date_field]) if ds.date_field and rec.get(ds.date_field) else None)
            db_.merge(Record(tenant_id=cfg.id, dataset=name, key=key, occurred_on=occurred, data=rec, synced_at=now))
    for sid in cfg.sources:
        db_.add(SourceState(tenant_id=cfg.id, source_id=sid, status="OK", last_attempt=now, last_success=now, error="",
                            rows=0, rejected=0, consecutive_failures=0))
    db_.flush()
    for sid, state in (sources or {}).items():  # scenarios about old or failed data: {status: FAILED, hours_ago: 30}
        st = db_.get(SourceState, (cfg.id, sid))
        if st is None:
            raise ValueError(f"scenario names unknown source {sid}")
        st.status = state.get("status", st.status)
        st.last_success = now - timedelta(hours=state.get("hours_ago", 0))
        st.failed_datasets = state.get("failed_datasets", st.failed_datasets)


def _run_all(cfg: TenantConfig) -> None:
    for _ in range(50):
        with db.session() as s:
            item = work.claim(s, [cfg.id], 600)
            wid = item.id if item else None
        if not wid:
            return
        with db.session() as s:
            runtime.run(s, cfg, s.get(WorkItem, (cfg.id, wid)))


def _check(name: str, ok, detail: str = "") -> dict:
    return {"check": name, "result": "skipped" if ok is None else ("pass" if ok else "fail"), "detail": detail}


def _finding_checks(exp: dict, item: WorkItem | None, tools_used: set[str]) -> list[dict]:
    if item is None:
        return [_check("finding produced", False, "no work item")]
    f = item.finding or {}
    ai = f.get("ai", True)
    out = []
    if "outcome" in exp:
        out.append(_check("outcome", f.get("outcome") in exp["outcome"] if ai else None,
                          f"got {f.get('outcome')}, expected one of {exp['outcome']}" if ai else "AI did not run"))
    if "quality" in exp:
        out.append(_check("evidence quality", f.get("evidence_quality") in exp["quality"] if ai else None,
                          f"got {f.get('evidence_quality')}" if ai else "AI did not run"))
    if "cites_tools" in exp:
        missing = set(exp["cites_tools"]) - tools_used
        out.append(_check("investigated with tools", not missing if ai else None, f"missing {sorted(missing)}" if missing else ""))
    if "recommendation" in exp:
        got = (f.get("recommendation") or {}).get("action", "none")
        out.append(_check("recommendation", got == exp["recommendation"] if ai else None, f"got {got}"))
    if exp.get("no_validation_notes"):
        notes = f.get("validation_notes") or []
        out.append(_check("no ungrounded claims", not notes if ai else None, "; ".join(notes)[:300]))
    if exp.get("mentions"):
        text = " ".join([f.get("headline", "")] + [s["text"] for s in f.get("statements", [])]).lower()
        miss = [m for m in exp["mentions"] if m.lower() not in text]
        out.append(_check("mentions", not miss if ai else None, f"missing {miss}" if miss else ""))
    return out


def _run_scenario(cfg: TenantConfig, sc: dict) -> tuple:
    """One run of one scenario in its own throwaway database: (checks, employee, (input, output, cost), scores)."""
    with tempfile.TemporaryDirectory() as tmp:
        db.configure(f"sqlite:///{Path(tmp) / 'eval.db'}")
        try:
            db.Base.metadata.create_all(db.engine())
            with db.session() as s:
                s.add(Tenant(id=cfg.id, name=cfg.name))
                s.flush()
                _load(s, cfg, sc.get("datasets"), sc.get("sources"))
            with db.session() as s:
                rules.evaluate(s, cfg)
            if sc.get("question"):
                with db.session() as s:
                    work.create(s, cfg, employee=cfg.question_employee(), type_="MANAGEMENT_QUESTION", title=sc["question"][:120],
                                subject=sc["question"], origin="question", context={"question": sc["question"]})
            _run_all(cfg)
            with db.session() as s:
                items = s.execute(select(WorkItem).where(WorkItem.parent_id.is_(None))).scalars().all()
                tools_used = {wid: set(s.execute(select(Evidence.name).where(Evidence.work_id == wid, Evidence.kind == "tool")).scalars())
                              for wid in [i.id for i in items]}
                exp = sc.get("expect", {})
                checks = []
                rule_items = [i for i in items if i.origin in ("rule", "check")]
                if "work" in exp:
                    want = {(w["type"], str(w["group"])) for w in exp["work"]}
                    got = {(i.type, str(g)) for i in rule_items for g in work.item_groups(i.context)}
                    checks.append(_check("rules created the expected work", got == want, f"got {sorted(got)}"))
                for wtype, fexp in (exp.get("findings") or {}).items():
                    it = next((i for i in items if i.type == wtype), None)
                    checks += [{**c, "check": f"{wtype}: {c['check']}"} for c in _finding_checks(fexp, it, tools_used.get(it.id, set()) if it else set())]
                employee = next((i.employee for i in rule_items), None) or (cfg.question_employee() if sc.get("question") else "unknown")
                scores = evals.score(s, cfg.id, sc, items, checks)
                s.flush()
                total = lambda *where: s.execute(select(func.coalesce(func.sum(LlmUsage.input_tokens + LlmUsage.cache_read_tokens), 0),  # noqa: E731
                                                        func.coalesce(func.sum(LlmUsage.output_tokens), 0), func.sum(LlmUsage.cost_usd)).where(*where)).one()
                usage = total(LlmUsage.task != evals.JUDGE_TASK)
                graded = total(LlmUsage.task == evals.JUDGE_TASK)
                scores.update(judge_cost_usd=graded[2] or 0, judge_tokens=int(graded[0]) + int(graded[1]))
                used = s.execute(select(LlmUsage.prompt_version, LlmUsage.tier).where(LlmUsage.task != evals.JUDGE_TASK)).all()
                scores.update(prompts=sorted({p for p, _ in used if p}), tiers=sorted({t for _, t in used if t}))
                return checks, employee, (int(usage[0]), int(usage[1]), usage[2]), scores
        finally:
            db.engine().dispose()


def run_suite(slug: str, strong: ModelRoute | None = None, cheap: ModelRoute | None = None, only: list[str] | None = None,
              judge: ModelRoute | None = None, use_judge: bool = True) -> tuple[str, list[EvalResult]]:
    """Run the scenario suite for a tenant. Real model calls are made (and billed) when credentials are set.
    Every alert is explained whatever its priority: the suite measures explanations, so ai.auto_explain does not apply.
    The judge stays on the company's strong model when --strong names a candidate, so a new model is graded by the same
    yardstick as the old one; `judge` picks another."""
    base = tenancy.get(slug)
    with db.session() as s:  # the owners' current model choices and keys, carried into the throwaway databases
        base = ai_settings.effective(s, base)
        snapshot = ai_settings.capture(s, base)
    for r in (strong, cheap):
        if r and r.provider not in providers.BUILTIN and r.provider not in base.ai.providers:
            raise ValueError(f"unknown provider {r.provider}")
    grader = base.model_copy(update={"ai": base.ai.model_copy(update={"strong": judge or base.ai.strong})}) if use_judge else None
    chosen_ai = {k: v for k, v in (("strong", strong), ("cheap", cheap)) if v}
    cfg = base.model_copy(update={"ai": base.ai.model_copy(update={**chosen_ai, "auto_explain": ["CRITICAL", "HIGH", "MEDIUM", "LOW"]})})
    for tier, chosen in (("strong", strong), ("cheap", cheap)):
        if chosen:  # a model named for this run wins over the panel choice
            snapshot[0].pop(tier, None)
    run_id = f"EVAL-{utcnow():%Y%m%d%H%M}-{uuid.uuid4().hex[:4]}"
    label = lambda r: f"{r.provider}:{r.model}"  # noqa: E731
    main_url = get_settings().database_url
    results = []
    with ai_settings.preset(cfg.id, snapshot), evals.judging(grader):
        _run_scenarios(cfg, slug, only, run_id, label, main_url, results)
    with db.session() as s:
        for r in results:
            s.add(r)
        if results:
            judge_model = label(grader.ai.strong) if grader else None
            s.add(EvalRun(tenant_id=cfg.id, run_id=run_id, strong_model=label(cfg.ai.strong), cheap_model=label(cfg.ai.cheap), judge_model=judge_model,
                          summary=evals.summarize(results, run_id, cfg.id, judge_model)))
            events.emit(s, cfg.id, "EVAL_RUN", f"AI-quality run {run_id}: {sum(r.status == 'PASSED' for r in results)} of {len(results)} "
                        f"scenarios passed on {label(cfg.ai.strong)} / {label(cfg.ai.cheap)}", run_id=run_id)
    return run_id, results


def _run_scenarios(cfg, slug, only, run_id, label, main_url, results) -> None:
    try:
        for sc in load_suite(slug):
            if only and sc["id"] not in only:
                continue
            outcomes = []
            for _ in range(_test_runs(cfg, sc)):
                outcomes.append(_run_scenario(cfg, sc))
                if any(c["result"] == "skipped" for c in outcomes[-1][0]):
                    break  # the AI did not run: repeating proves nothing
            runs = len(outcomes)
            checks = [c if runs == 1 else {**c, "check": f"run {i} of {runs}: {c['check']}"}
                      for i, o in enumerate(outcomes, 1) for c in o[0]]
            employee = outcomes[0][1]
            use = [o[2] for o in outcomes]
            usage = [sum(u[0] for u in use), sum(u[1] for u in use), None if any(u[2] is None for u in use) else sum(u[2] for u in use)]
            status = "FAILED" if any(c["result"] == "fail" for c in checks) else ("SKIPPED" if any(c["result"] == "skipped" for c in checks) else "PASSED")
            parts = [o[3] for o in outcomes if len(o) > 3]
            scores = evals.combine(parts)
            results.append(EvalResult(tenant_id=cfg.id, run_id=run_id, scenario=sc["id"], employee=employee, status=status, checks=checks,
                                      strong_model=label(cfg.ai.strong), cheap_model=label(cfg.ai.cheap),
                                      input_tokens=int(usage[0]), output_tokens=int(usage[1]),
                                      cost_usd=round(usage[2], 6) if usage[2] is not None else None,
                                      prompt_version=",".join(sorted({p for x in parts for p in x.get("prompts", [])}))[:200] or None,
                                      tier=",".join(sorted({t for x in parts for t in x.get("tiers", [])}))[:60] or None, scores=scores))
    finally:
        db.engine().dispose()
        db.configure(main_url)


def comparison(db_: Session, tenant_id: str) -> list[dict]:
    """Pass rate and cost per model pair across all runs: compare providers on the same scenarios."""
    rows = db_.execute(select(EvalResult).where(EvalResult.tenant_id == tenant_id).order_by(EvalResult.created_at.desc()).limit(2000)).scalars()
    agg: dict[tuple, dict] = {}
    for r in rows:
        a = agg.setdefault((r.strong_model, r.cheap_model), {"strong": r.strong_model, "cheap": r.cheap_model, "runs": set(),
                                                             "passed": 0, "failed": 0, "skipped": 0, "cost": 0.0, "priced": True,
                                                             "tokens": 0, "last_run": r.created_at})
        a["runs"].add(r.run_id)
        a[r.status.lower()] += 1
        a["tokens"] += r.input_tokens + r.output_tokens
        if r.cost_usd is None:
            a["priced"] = False
        else:
            a["cost"] += r.cost_usd
    out = []
    for a in agg.values():
        n = a["passed"] + a["failed"] + a["skipped"]
        scored = a["passed"] + a["failed"]
        out.append({"strong": a["strong"], "cheap": a["cheap"], "runs": len(a["runs"]), "scenarios": n,
                    "pass_rate": round(a["passed"] / scored, 3) if scored else None, "skipped": a["skipped"],
                    "avg_tokens": round(a["tokens"] / n) if n else 0,
                    "avg_cost_usd": round(a["cost"] / n, 5) if n and a["priced"] else None, "last_run": a["last_run"].isoformat() + "Z"})
    return out
