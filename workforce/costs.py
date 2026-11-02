"""Cost discipline for model use: reusing an explanation when the evidence is exactly the same, the monthly report of
where the money went, and explaining the lower-priority alerts in one nightly batch."""
import hashlib
import json
from calendar import monthrange
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import evals, events, work
from .db import utcnow
from .llm import LLM
from .models import Event, LlmUsage, WorkItem
from .tenancy import TenantConfig


# ---------------------------------------------------------------- exact-evidence cache

def evidence_hash(context: dict, prompt: str) -> str | None:
    """Same figures, same rule version and same prompt give the same id. None when the alert has no evidence to compare."""
    keys = {k: context[k] for k in ("evidence_pack", "evidence_packs", "conflict") if context.get(k)}
    if context.get("check"):
        keys["check"] = {k: v for k, v in context["check"].items() if k != "record_ids"}
    if not keys:
        return None
    rule = context.get("rule") or {}
    canonical = json.dumps({"evidence": keys, "group": context.get("group"), "groups": context.get("groups"),
                            "rule": [rule.get("id"), rule.get("version")], "prompt": prompt},
                           sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def exact_reuse_days(cfg: TenantConfig) -> int:
    """ai_quality.yaml exact_reuse_days, else ai.reuse_unchanged_days. A company that switched reuse off keeps it off."""
    if not cfg.ai.reuse_unchanged_days:
        return 0
    days = evals.settings(cfg.id)["exact_reuse_days"]
    return cfg.ai.reuse_unchanged_days if days is None else int(days)


# ---------------------------------------------------------------- monthly report

def _month(month: str) -> tuple[datetime, datetime]:
    try:
        first = date.fromisoformat(f"{month}-01")
    except ValueError:
        raise ValueError(f"month must be YYYY-MM, got {month!r}") from None
    start = datetime(first.year, first.month, 1)
    return start, start + timedelta(days=monthrange(first.year, first.month)[1])


def report(db: Session, tenant_id: str, month: str) -> dict:
    """Cost and tokens by employee, task, tier, model and prompt version, and how many explanations were reused."""
    start, end = _month(month)
    rows = db.execute(select(LlmUsage.employee, LlmUsage.task, LlmUsage.tier, LlmUsage.model, LlmUsage.prompt_version, LlmUsage.input_tokens,
                             LlmUsage.output_tokens, LlmUsage.cache_read_tokens, LlmUsage.cache_write_tokens, LlmUsage.cost_usd)
                      .where(LlmUsage.tenant_id == tenant_id, LlmUsage.created_at >= start, LlmUsage.created_at < end)).all()
    dims = ("employee", "task", "tier", "model", "prompt_version")
    blank = lambda: {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "cost_usd": 0.0, "unpriced_calls": 0}  # noqa: E731
    total, by = blank(), {d: {} for d in dims}
    for r in rows:
        for bucket in (total, *(by[d].setdefault(getattr(r, d) or "not recorded", blank()) for d in dims)):
            bucket["calls"] += 1
            bucket["input_tokens"] += r.input_tokens or 0
            bucket["output_tokens"] += r.output_tokens or 0
            bucket["cached_tokens"] += (r.cache_read_tokens or 0) + (r.cache_write_tokens or 0)
            if r.cost_usd is None:
                bucket["unpriced_calls"] += 1
            else:
                bucket["cost_usd"] += r.cost_usd
    for bucket in (total, *(b for d in dims for b in by[d].values())):
        bucket["cost_usd"] = round(bucket["cost_usd"], 6)
    explained = reused = figures = 0
    for finding, in db.execute(select(WorkItem.finding).where(
            WorkItem.tenant_id == tenant_id, WorkItem.origin.in_(["rule", "check"]), WorkItem.parent_id.is_(None),
            WorkItem.created_at >= start, WorkItem.created_at < end)):
        f = finding or {}
        if not f:
            continue
        if f.get("repeat_of"):
            reused += 1
        elif f.get("ai"):
            explained += 1
        else:
            figures += 1
    paid_or_saved = explained + reused
    return {"tenant": tenant_id, "month": month, "total": total,
            "by": {d: dict(sorted(by[d].items(), key=lambda kv: -kv[1]["cost_usd"])) for d in dims},
            "explanations": {"explained": explained, "reused": reused, "figures_only": figures,
                             "reused_share": round(reused / paid_or_saved, 3) if paid_or_saved else None}}


def report_text(r: dict) -> str:
    t, e = r["total"], r["explanations"]
    head = f"{'':<34}{'calls':>7}{'input':>11}{'output':>10}{'cached':>10}{'cost USD':>11}"
    lines = [f"AI cost for {r['tenant']}, {r['month']}: ${t['cost_usd']:.4f} over {t['calls']} calls"
             + (f" ({t['unpriced_calls']} calls have no price set)" if t["unpriced_calls"] else "")]
    for dim, rows in r["by"].items():
        lines += ["", f"By {dim.replace('_', ' ')}", head]
        lines += [f"{k[:33]:<34}{v['calls']:>7}{v['input_tokens']:>11}{v['output_tokens']:>10}{v['cached_tokens']:>10}{v['cost_usd']:>11.4f}" for k, v in rows.items()]
    share = "not measured" if e["reused_share"] is None else f"{e['reused_share']:.0%}"
    lines += ["", f"Explanations: {e['explained']} paid for, {e['reused']} reused ({share}), {e['figures_only']} figures only"]
    return "\n".join(lines)


# ---------------------------------------------------------------- nightly batch

def nightly_explain(db: Session, cfg: TenantConfig, now: datetime | None = None) -> int:
    """Alerts below ai.auto_explain report figures at once and wait for someone to press Explain. For the priorities a
    company lists under nightly_explain, the overnight hour explains the newest ones instead, up to its cap, once a
    local day. The usual budgets still apply. Returns how many were queued."""
    conf = evals.settings(cfg.id)["nightly_explain"]
    if not conf["priorities"] or not conf["max_per_night"]:
        return 0
    now = now or utcnow()
    local = now.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(cfg.timezone))
    if local.hour != conf["hour"]:
        return 0
    if db.execute(select(func.count()).select_from(Event).where(Event.tenant_id == cfg.id, Event.type == "NIGHTLY_EXPLAIN",
                                                                Event.ts >= now - timedelta(hours=20))).scalar():
        return 0
    if LLM.load(db, cfg).unavailable_reason(db, "strong"):
        return 0
    waiting = db.execute(select(WorkItem).where(
        WorkItem.tenant_id == cfg.id, WorkItem.parent_id.is_(None), WorkItem.status == "COMPLETED", WorkItem.priority.in_(conf["priorities"]),
        WorkItem.created_at >= now - timedelta(hours=conf["lookback_hours"])).order_by(WorkItem.created_at.desc())).scalars().all()
    queued = 0
    for item in waiting:
        f = item.finding or {}
        if queued >= conf["max_per_night"] or not f.get("explain_available") or f.get("ai") or f.get("repeat_of"):
            continue
        item.context = {**item.context, "explain_requested": True, "explained_by": "nightly_batch"}
        item.attempts, item.next_attempt_at, item.completed_at, item.outcome = 0, None, None, None
        work.transition(db, cfg, item, "QUEUED", "Explain in the nightly batch")
        queued += 1
    events.emit(db, cfg.id, "NIGHTLY_EXPLAIN", f"Nightly batch: {queued} lower-priority alerts queued for an AI explanation", queued=queued)
    return queued
