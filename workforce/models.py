"""Persistent model. Every business row carries tenant_id; queries must always filter by it."""
from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, utcnow

JsonType = JSON().with_variant(JSONB(), "postgresql")


class Tenant(Base):
    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    config_hash: Mapped[str] = mapped_column(String(64), default="")
    event_seq: Mapped[int] = mapped_column(Integer, default=0)
    last_hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class IdCounter(Base):
    __tablename__ = "id_counters"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    prefix: Mapped[str] = mapped_column(String(16), primary_key=True)
    value: Mapped[int] = mapped_column(Integer, default=0)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20))  # owner | manager
    areas: Mapped[list] = mapped_column(JsonType, default=list)  # manager business scope (area ids)
    approval_limit: Mapped[float | None] = mapped_column(Float, nullable=True)
    password_hash: Mapped[str] = mapped_column(String(300))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notifications_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class UserSession(Base):
    __tablename__ = "sessions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(300), default="")


class SourceState(Base):
    __tablename__ = "source_states"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), default="NEVER")  # OK | FAILED | NEVER
    last_attempt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_success: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    rows: Mapped[int] = mapped_column(Integer, default=0)
    rejected: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    # Datasets of a source that synced whose own file could not be used last time; they are stale, the rest are not.
    failed_datasets: Mapped[list | None] = mapped_column(JsonType, nullable=True)


class Record(Base):
    """One normalised row of a tenant dataset. Snapshot datasets keep one row per key per snapshot date (history)."""
    __tablename__ = "records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    dataset: Mapped[str] = mapped_column(String(64))
    key: Mapped[str] = mapped_column(String(300))
    occurred_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    data: Mapped[dict] = mapped_column(JsonType)
    raw: Mapped[dict | None] = mapped_column(JsonType, nullable=True)  # the row exactly as the source sent it
    synced_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # Lineage (Phase 1): the clean row's content hash (to skip unchanged rows), the Bronze row it came from and the
    # ingestion run that last wrote it, plus soft data-quality flags that lower how much the AI may trust it.
    row_hash: Mapped[str | None] = mapped_column(String(32), nullable=True)
    raw_hash: Mapped[str | None] = mapped_column(String(32), nullable=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dq_flags: Mapped[list | None] = mapped_column(JsonType, nullable=True)
    __table_args__ = (
        UniqueConstraint("tenant_id", "dataset", "key", name="uq_record_key"),
        Index("ix_record_window", "tenant_id", "dataset", "occurred_on"),
    )


class IngestionRun(Base):
    """One read of one dataset: a file, a set of files, an SQL extract or an API pull. Every Silver row points at the
    run that last wrote it, so "which export caused this alert?" is a join, months later."""
    __tablename__ = "ingestion_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    source_id: Mapped[str] = mapped_column(String(64))
    dataset: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="RUNNING")  # RUNNING | LOADED | UNCHANGED | REFUSED | FAILED
    snap_day: Mapped[date | None] = mapped_column(Date, nullable=True)
    files: Mapped[list | None] = mapped_column(JsonType, nullable=True)  # [{name, sha256, bytes}]
    fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)  # content + dataset settings
    rows_in: Mapped[int] = mapped_column(Integer, default=0)
    rows_valid: Mapped[int] = mapped_column(Integer, default=0)
    rows_new: Mapped[int] = mapped_column(Integer, default=0)
    rows_changed: Mapped[int] = mapped_column(Integer, default=0)
    rows_unchanged: Mapped[int] = mapped_column(Integer, default=0)
    rows_quarantined: Mapped[int] = mapped_column(Integer, default=0)
    rows_future: Mapped[int] = mapped_column(Integer, default=0)  # refused as dated after today; may become valid later
    rows_flagged: Mapped[int] = mapped_column(Integer, default=0)  # kept, but with a soft data-quality flag
    min_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    max_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    columns: Mapped[list | None] = mapped_column(JsonType, nullable=True)
    unknown_columns: Mapped[list | None] = mapped_column(JsonType, nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    watermark: Mapped[str | None] = mapped_column(String(64), nullable=True)  # API pulls resume after this value
    __table_args__ = (Index("ix_run_tenant_dataset", "tenant_id", "dataset", "id"),)


class RawRecord(Base):
    """Bronze: a source row exactly as received. Append-only and never updated. An identical row seen again is stored
    once (by hash); snapshot rows include their snapshot day in the hash so each day can be rebuilt."""
    __tablename__ = "raw_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    dataset: Mapped[str] = mapped_column(String(64))
    raw_hash: Mapped[str] = mapped_column(String(32))
    run_id: Mapped[int] = mapped_column(Integer)  # the run that first brought it
    row_no: Mapped[int] = mapped_column(Integer)
    snap_day: Mapped[date | None] = mapped_column(Date, nullable=True)
    payload: Mapped[dict] = mapped_column(JsonType)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("tenant_id", "dataset", "raw_hash", name="uq_raw_hash"),
                      Index("ix_raw_tenant_dataset_run", "tenant_id", "dataset", "run_id"))


class QuarantineRow(Base):
    """A row that failed a hard check, or a figure read from a document that a person must confirm. Rules never see it.
    A person can correct it (the correction is kept and re-applied whenever the same row arrives again) or dismiss it."""
    __tablename__ = "quarantine"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    dataset: Mapped[str] = mapped_column(String(64))
    raw_hash: Mapped[str] = mapped_column(String(32))
    first_run_id: Mapped[int] = mapped_column(Integer)
    last_run_id: Mapped[int] = mapped_column(Integer)
    row_no: Mapped[int] = mapped_column(Integer, default=0)
    rule: Mapped[str] = mapped_column(String(120))  # e.g. "quantity: invalid integer", "check:negative_quantity"
    reason: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(JsonType)
    # OPEN | GONE (no longer in the export) | CORRECTED | DISMISSED | PENDING_CONFIRMATION | CONFIRMED
    status: Mapped[str] = mapped_column(String(24), default="OPEN")
    correction: Mapped[dict | None] = mapped_column(JsonType, nullable=True)
    source_file: Mapped[str | None] = mapped_column(String(300), nullable=True)
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resolved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("tenant_id", "dataset", "raw_hash", name="uq_quarantine_row"),
                      Index("ix_quarantine_tenant_status", "tenant_id", "dataset", "status"))


class GoldDirty(Base):
    """Days whose rows changed since the daily metric rollups were last built. The metrics job rebuilds only these."""
    __tablename__ = "gold_dirty"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    dataset: Mapped[str] = mapped_column(String(64), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)


class MetricDaily(Base):
    """Gold: one metric's partial aggregate for one day and one group. A window value is a sum over its days, done in SQL."""
    __tablename__ = "metric_daily"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    metric: Mapped[str] = mapped_column(String(64), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    group_key: Mapped[str] = mapped_column(Text, primary_key=True)  # JSON list of the group's values
    total: Mapped[float] = mapped_column(Float, default=0.0)
    n: Mapped[int] = mapped_column(Integer, default=0)
    vmin: Mapped[float | None] = mapped_column(Float, nullable=True)
    vmax: Mapped[float | None] = mapped_column(Float, nullable=True)
    unknown: Mapped[int] = mapped_column(Integer, default=0)  # rows whose value could not be worked out
    distinct: Mapped[list | None] = mapped_column(JsonType, nullable=True)
    __table_args__ = (Index("ix_metric_daily_window", "tenant_id", "metric", "day"),)


class GoldState(Base):
    """Which definition each metric's rollups were built with. A changed definition rebuilds that metric's history."""
    __tablename__ = "gold_state"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    metric: Mapped[str] = mapped_column(String(64), primary_key=True)
    definition: Mapped[str] = mapped_column(String(64))
    built_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class WorkItem(Base):
    """Keyed by (tenant_id, id): ids like INV-2026-00001 are numbered per company and never collide across tenants."""
    __tablename__ = "work_items"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    type: Mapped[str] = mapped_column(String(64))
    priority: Mapped[str] = mapped_column(String(10), default="MEDIUM")
    employee: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(300))
    subject: Mapped[str] = mapped_column(String(500), default="")
    context: Mapped[dict] = mapped_column(JsonType, default=dict)
    origin: Mapped[str] = mapped_column(String(20))  # rule | question | request | schedule | check | data | quality
    rule_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(300), nullable=True, index=True)
    parent_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="QUEUED", index=True)
    next_step: Mapped[str] = mapped_column(String(300), default="")
    outcome: Mapped[str | None] = mapped_column(String(40), nullable=True)
    finding: Mapped[dict | None] = mapped_column(JsonType, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    stop_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    __table_args__ = (ForeignKeyConstraint(["tenant_id", "parent_id"], ["work_items.tenant_id", "work_items.id"]),
                      Index("ix_work_tenant_status", "tenant_id", "status"),
                      Index("ix_work_tenant_rule", "tenant_id", "rule_id"))


class Evidence(Base):
    """A verified input the AI may cite: a tool result, a deterministic calculation or a precomputed metric."""
    __tablename__ = "evidence"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    work_id: Mapped[str] = mapped_column(String(40), index=True)  # root work item
    ref: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16))  # tool | calc | metric
    employee: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(100))
    args: Mapped[dict] = mapped_column(JsonType, default=dict)
    result: Mapped[dict | list] = mapped_column(JsonType)
    freshness: Mapped[str] = mapped_column(String(16), default="CURRENT")
    source: Mapped[str] = mapped_column(String(200), default="")
    record_ids: Mapped[list] = mapped_column(JsonType, default=list)  # the source records behind it (drill-down), capped
    record_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("tenant_id", "work_id", "ref", name="uq_evidence_ref"),
                      ForeignKeyConstraint(["tenant_id", "work_id"], ["work_items.tenant_id", "work_items.id"]))


class Approval(Base):
    __tablename__ = "approvals"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    work_id: Mapped[str] = mapped_column(String(40))
    employee: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    params: Mapped[dict] = mapped_column(JsonType)
    amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    title: Mapped[str] = mapped_column(String(300))
    rationale: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(30), default="PENDING")  # PENDING | APPROVED | MODIFIED | REJECTED | MORE_INVESTIGATION | EXPIRED
    round: Mapped[int] = mapped_column(Integer, default=1)
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    final_params: Mapped[dict | None] = mapped_column(JsonType, nullable=True)
    assigned_to: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)  # handed to a named approver
    requested_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (ForeignKeyConstraint(["tenant_id", "work_id"], ["work_items.tenant_id", "work_items.id"]),
                      Index("ix_approval_tenant_status", "tenant_id", "status"),
                      Index("ix_approval_tenant_work", "tenant_id", "work_id"))


class ActionRecord(Base):
    __tablename__ = "actions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(100), unique=True)
    approval_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    work_id: Mapped[str] = mapped_column(String(40))
    action: Mapped[str] = mapped_column(String(64))
    params: Mapped[dict] = mapped_column(JsonType)
    status: Mapped[str] = mapped_column(String(20))  # PENDING | EXECUTED | FAILED | VERIFIED
    external_ref: Mapped[str] = mapped_column(String(200), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (ForeignKeyConstraint(["tenant_id", "work_id"], ["work_items.tenant_id", "work_items.id"]),
                      ForeignKeyConstraint(["tenant_id", "approval_id"], ["approvals.tenant_id", "approvals.id"]))


class Event(Base):
    """Append-only, hash-chained audit and activity log. The world view and audit trail both read from here."""
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    seq: Mapped[int] = mapped_column(Integer)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    type: Mapped[str] = mapped_column(String(40))
    category: Mapped[str] = mapped_column(String(16))  # work | data | action | security
    actor: Mapped[str] = mapped_column(String(100))
    work_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    msg: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JsonType, default=dict)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))
    __table_args__ = (UniqueConstraint("tenant_id", "seq", name="uq_event_seq"),
                      Index("ix_event_tenant_type_ts", "tenant_id", "type", "ts"))


class LlmUsage(Base):
    __tablename__ = "llm_usage"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    work_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    employee: Mapped[str] = mapped_column(String(64))
    task: Mapped[str] = mapped_column(String(20), default="investigation")
    tier: Mapped[str] = mapped_column(String(10), default="strong")
    provider: Mapped[str] = mapped_column(String(40), default="anthropic")
    model: Mapped[str] = mapped_column(String(100))
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)  # None when no price is configured
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    prompt_version: Mapped[str | None] = mapped_column(String(16), nullable=True)  # fingerprint of the exact system prompt
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    __table_args__ = (Index("ix_usage_tenant_created", "tenant_id", "created_at"),
                      Index("ix_usage_tenant_work", "tenant_id", "work_id"))


class Control(Base):
    """Pause switches (Locks 06 and 17): an AI employee, one action type, or one data feed.
    A paused employee takes no new work and runs no actions; a paused action never executes;
    a paused feed is not synced (its data becomes out of date and rules over it stop firing)."""
    __tablename__ = "controls"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), primary_key=True)  # employee | action | source
    target: Mapped[str] = mapped_column(String(64), primary_key=True)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str] = mapped_column(Text, default="")
    changed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    changed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class FindingReview(Base):
    """Whether a finding or recommendation later turned out right: from a person, or from an automatic outcome check."""
    __tablename__ = "finding_reviews"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    work_id: Mapped[str] = mapped_column(String(40))
    employee: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(10))  # human | auto
    verdict: Mapped[str] = mapped_column(String(10))  # CORRECT | PARTLY | WRONG
    note: Mapped[str] = mapped_column(Text, default="")
    reviewer: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("tenant_id", "work_id", "source", name="uq_review"),
                      ForeignKeyConstraint(["tenant_id", "work_id"], ["work_items.tenant_id", "work_items.id"]))


class EvalResult(Base):
    """One scenario of an AI-quality run, with the models used, so providers can be compared on the same scenarios."""
    __tablename__ = "eval_results"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    run_id: Mapped[str] = mapped_column(String(40), index=True)
    scenario: Mapped[str] = mapped_column(String(100))
    employee: Mapped[str] = mapped_column(String(64))
    strong_model: Mapped[str] = mapped_column(String(150))
    cheap_model: Mapped[str] = mapped_column(String(150))
    status: Mapped[str] = mapped_column(String(10))  # PASSED | FAILED | SKIPPED
    checks: Mapped[list] = mapped_column(JsonType, default=list)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(200), nullable=True)  # fingerprints of the prompts used
    tier: Mapped[str | None] = mapped_column(String(60), nullable=True)  # tiers used, e.g. "cheap,strong"
    scores: Mapped[dict | None] = mapped_column(JsonType, nullable=True)  # grounding, agreement, judge, usefulness (see evals.py)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class EvalRun(Base):
    """One AI-quality run as a whole: its summary and, when it was gated, the verdict."""
    __tablename__ = "eval_runs"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    strong_model: Mapped[str] = mapped_column(String(150))
    cheap_model: Mapped[str] = mapped_column(String(150))
    judge_model: Mapped[str | None] = mapped_column(String(150), nullable=True)
    summary: Mapped[dict] = mapped_column(JsonType, default=dict)
    gate: Mapped[dict | None] = mapped_column(JsonType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class EvalCandidate(Base):
    """A finding judged wrong, queued for a person to write the right answer and add it to the golden set."""
    __tablename__ = "eval_candidates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    work_id: Mapped[str] = mapped_column(String(40))
    scenario_id: Mapped[str] = mapped_column(String(100))
    employee: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(10))  # human | auto
    note: Mapped[str] = mapped_column(Text, default="")
    draft: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), default="PENDING")  # PENDING | ADDED | DISMISSED | WITHDRAWN
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("tenant_id", "work_id", name="uq_eval_candidate"),
                      ForeignKeyConstraint(["tenant_id", "work_id"], ["work_items.tenant_id", "work_items.id"]))


class Report(Base):
    """Daily, weekly or monthly brief built from verified findings; wording may be polished by the cheap model."""
    __tablename__ = "reports"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))  # daily | weekly | monthly
    period_start: Mapped[datetime] = mapped_column(DateTime)
    period_end: Mapped[datetime] = mapped_column(DateTime)
    local_date: Mapped[date] = mapped_column(Date)
    content: Mapped[dict] = mapped_column(JsonType)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Notification(Base):
    """A material event worth interrupting someone for (Lock 14). Everything else stays in reports."""
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    severity: Mapped[str] = mapped_column(String(10))  # CRITICAL | HIGH | MEDIUM
    title: Mapped[str] = mapped_column(String(300))
    text: Mapped[str] = mapped_column(Text)
    work_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    employee: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivered: Mapped[str] = mapped_column(String(20), default="in_app")  # pending | in_app | in_app+webhook | webhook_failed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    __table_args__ = (Index("ix_notification_tenant_delivered", "tenant_id", "delivered"),)


class AccessGrant(Base):
    """Temporary extra access to business areas (Lock 09): explicit, time-limited and audited. Expires on its own."""
    __tablename__ = "access_grants"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    areas: Mapped[list] = mapped_column(JsonType)
    reason: Mapped[str] = mapped_column(Text)
    granted_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AiRoute(Base):
    """A model choice made by an owner in the panel. Overrides the tenant pack's ai.strong / ai.cheap."""
    __tablename__ = "ai_routes"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    tier: Mapped[str] = mapped_column(String(10), primary_key=True)  # strong | cheap
    provider: Mapped[str] = mapped_column(String(40))
    model: Mapped[str] = mapped_column(String(100))
    effort: Mapped[str] = mapped_column(String(10), default="medium")
    price_input: Mapped[float | None] = mapped_column(Float, nullable=True)  # USD per million tokens
    price_output: Mapped[float | None] = mapped_column(Float, nullable=True)
    changed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    changed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ProviderKey(Base):
    """A model provider API key entered in the panel, encrypted with the deployment's secret key. Never returned."""
    __tablename__ = "provider_keys"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    provider: Mapped[str] = mapped_column(String(40), primary_key=True)
    secret: Mapped[str] = mapped_column(Text)
    hint: Mapped[str] = mapped_column(String(8), default="")  # last 4 characters, to recognise it
    set_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    set_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Delivery(Base):
    """One brief to one recipient on one channel. The row is the promise that it is sent at most once: it exists before
    any send, and a restart picks up from what it says. recipient is masked; recipient_key is an HMAC, so the real
    address or phone number is only ever in the tenant's configuration."""
    __tablename__ = "deliveries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    report_id: Mapped[str] = mapped_column(String(40))
    channel: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))  # email | whatsapp | webhook
    recipient_key: Mapped[str] = mapped_column(String(64))
    recipient: Mapped[str] = mapped_column(String(254))
    status: Mapped[str] = mapped_column(String(20), default="PENDING")  # PENDING | SENDING | SENT | FAILED | UNCONFIRMED
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    external_ref: Mapped[str] = mapped_column(String(200), default="")
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("tenant_id", "report_id", "channel", "recipient_key", name="uq_delivery"),
                      ForeignKeyConstraint(["tenant_id", "report_id"], ["reports.tenant_id", "reports.id"]),
                      Index("ix_delivery_tenant_status", "tenant_id", "status"))


class ClickupTask(Base):
    """A task made in ClickUp for a decision: by a clickup action (purpose action) or as the follow-up to any approved
    decision (purpose follow_up). The row records each attempt before ClickUp is called, so a retry after a crash
    looks for the task it may already have made instead of making a second one."""
    __tablename__ = "clickup_tasks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    idempotency_key: Mapped[str] = mapped_column(String(120), unique=True)
    purpose: Mapped[str] = mapped_column(String(16))  # action | follow_up
    work_id: Mapped[str] = mapped_column(String(40))
    approval_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    action_record_id: Mapped[int | None] = mapped_column(ForeignKey("actions.id"), nullable=True)
    list_id: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20), default="PENDING")  # PENDING | CREATING | CREATED | FAILED
    task_id: Mapped[str] = mapped_column(String(64), default="")
    url: Mapped[str] = mapped_column(String(300), default="")
    status: Mapped[str] = mapped_column(String(64), default="")  # the task's status name in ClickUp
    status_type: Mapped[str] = mapped_column(String(20), default="")  # open | custom | done | closed | deleted
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    polled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (ForeignKeyConstraint(["tenant_id", "work_id"], ["work_items.tenant_id", "work_items.id"]),
                      ForeignKeyConstraint(["tenant_id", "approval_id"], ["approvals.tenant_id", "approvals.id"]),
                      Index("ix_clickup_tenant_state", "tenant_id", "state"),
                      Index("ix_clickup_tenant_approval", "tenant_id", "approval_id"))


class DecisionOutcome(Base):
    """Did an approved decision fix what it was for? WORKED: the alert's condition cleared after the decision.
    DID_NOT_WORK: still there when the window ended. NOT_YET: inside the window. UNKNOWN: it cannot be checked."""
    __tablename__ = "decision_outcomes"
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    approval_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    work_id: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(16))  # NOT_YET | WORKED | DID_NOT_WORK | UNKNOWN
    basis: Mapped[str] = mapped_column(Text, default="")
    clickup_status: Mapped[str] = mapped_column(String(64), default="")
    clickup_closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    __table_args__ = (ForeignKeyConstraint(["tenant_id", "approval_id"], ["approvals.tenant_id", "approvals.id"]),
                      Index("ix_decision_outcome_status", "tenant_id", "status"))


class Heartbeat(Base):
    """Liveness of background processes (one row per worker), so health checks can tell a stalled worker from an idle one."""
    __tablename__ = "heartbeats"
    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    beat_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
