"""Version stamps. Every finding records which code, tenant pack, rule and prompts produced it, so a finding can be
traced months later and a change in AI quality can be tied to the change that caused it. Rule and metric versions
already live in the work item's context; this adds the rest."""
import hashlib
from functools import lru_cache
from importlib import metadata

from sqlalchemy import select
from sqlalchemy.orm import Session


@lru_cache
def app_version() -> str:
    try:
        return metadata.version("ai-workforce")
    except metadata.PackageNotFoundError:  # running from a source checkout that was never installed
        return "dev"


def fingerprint(text: str) -> str:
    """Short, stable id of an exact prompt text. Any wording change gives a new id."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def stamp(db: Session, tenant_id: str, item) -> dict:
    from .models import LlmUsage, Tenant
    tenant = db.get(Tenant, tenant_id)
    rows = db.execute(select(LlmUsage.prompt_version, LlmUsage.model).where(
        LlmUsage.tenant_id == tenant_id, LlmUsage.work_id == item.id).order_by(LlmUsage.id)).all()
    rule = (item.context or {}).get("rule") or {}
    return {
        "app": app_version(),
        "pack": (tenant.config_hash or "")[:12] if tenant else "",
        "rule": f"{rule['id']}@{rule.get('version', '')}" if rule.get("id") else None,
        "prompts": sorted({p for p, _ in rows if p}),
        "models": sorted({m for _, m in rows if m}),
    }
