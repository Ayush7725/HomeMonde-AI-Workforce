"""Gold: daily rollups of windowed metrics. Each metric's partial aggregate is stored per day and group, so a window is
a sum over a few stored rows, however long the history gets, and a sync recomputes only the days it touched.

The rollup applies the same filters and expressions as the row-by-row engine, one day at a time, so memory is bounded
by one day's rows and there is one definition of every metric on every database. Silver and Gold commit in one
transaction. A metric whose rollups are missing, out of date or have pending days falls back to reading rows: slower,
never wrong."""
import ast
import hashlib
import json
import logging
import math
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import data, expr
from .db import utcnow
from .models import GoldDirty, GoldState, MetricDaily, Record
from .tenancy import MetricConfig, TenantConfig

log = logging.getLogger(__name__)
BATCH = 500
# Date differences are worked out from this fixed day. A difference of two dates does not depend on it, and a single
# date's "days until" is shifted to the real today when it is read.
REFERENCE_DAY = date(2000, 1, 1)


def _day_names(value: str) -> set[str]:
    return {n for n in expr.names(value) if n.startswith("days_until_")}


def _only_differences(value: str) -> bool:
    """True when every days_until_ name is one side of a subtraction of two such names: the result ignores today."""
    tree = expr.parse(value)
    paired: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub):
            sides = (node.left, node.right)
            if all(isinstance(x, ast.Name) and x.id.startswith("days_until_") for x in sides):
                paired |= {id(x) for x in sides}
    return all(id(n) in paired for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id.startswith("days_until_"))


def shift_of(m: MetricConfig) -> bool:
    """A metric that is simply the min or max of one date's days_until: stored from the fixed day, shifted on reading."""
    return bool(m.value) and m.agg in ("min", "max") and m.value.strip() in _day_names(m.value)


def rollable(cfg: TenantConfig, name: str) -> bool:
    m = cfg.metrics[name]
    if not (m.dataset and m.window_days):
        return False
    ds = cfg.datasets[m.dataset]
    if ds.mode == "snapshot" or not ds.date_field:
        return False
    if m.agg == "count" or m.agg == "count_distinct" or not _day_names(m.value):
        return True
    return shift_of(m) or _only_differences(m.value)


def definition(cfg: TenantConfig, name: str) -> str:
    m = cfg.metrics[name]
    ds = cfg.datasets[m.dataset]
    used = {f: ds.fields[f].type for f in ds.fields}  # a field's type changes how every row is read
    parts = [m.agg, m.value, sorted(m.where.items(), key=str), m.by, used, ds.date_field]
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:32]


def _rollups_by_dataset(cfg: TenantConfig) -> dict[str, list[str]]:
    out: dict[str, list[str]] = defaultdict(list)
    for name in cfg.metrics:
        if rollable(cfg, name):
            out[cfg.metrics[name].dataset].append(name)
    return out


def _compute_day(db: Session, cfg: TenantConfig, dataset: str, names: list[str], day: date) -> None:
    from .metrics import _matches
    ds = cfg.datasets[dataset]
    metrics = [(n, cfg.metrics[n]) for n in names]
    needs_days = any(m.value and _day_names(m.value) for _, m in metrics)
    acc: dict[str, dict] = {n: {} for n in names}
    q = select(Record.data).where(Record.tenant_id == cfg.id, Record.dataset == dataset, Record.occurred_on == day)
    for row in db.execute(q.execution_options(yield_per=2000)).scalars():
        env = data.row_env(ds, row, REFERENCE_DAY) if needs_days else None
        if env is None:
            env = {k: v for k, v in row.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
        for n, m in metrics:
            if not _matches(row, m.where):
                continue
            g = json.dumps([row.get(b) for b in m.by], default=str)
            slot = acc[n].setdefault(g, {"vals": [], "unknown": 0, "distinct": set()})
            if m.agg == "count":
                slot["vals"].append(1.0)
                continue
            v = row.get(m.value) if m.agg == "count_distinct" else expr.evaluate(m.value, env)
            if v is None:
                slot["unknown"] += 1
            elif m.agg == "count_distinct":
                slot["distinct"].add(v)
                slot["vals"].append(1.0)
            else:
                slot["vals"].append(float(v))
    db.execute(delete(MetricDaily).where(MetricDaily.tenant_id == cfg.id, MetricDaily.metric.in_(names), MetricDaily.day == day))
    batch = []
    for n in names:
        for g, slot in acc[n].items():
            vals = slot["vals"]
            batch.append({"tenant_id": cfg.id, "metric": n, "day": day, "group_key": g, "total": math.fsum(vals), "n": len(vals),
                          "vmin": min(vals) if vals else None, "vmax": max(vals) if vals else None, "unknown": slot["unknown"],
                          "distinct": sorted(slot["distinct"], key=str) if slot["distinct"] else None})
            if len(batch) >= BATCH:
                db.execute(MetricDaily.__table__.insert(), batch)
                batch = []
    if batch:
        db.execute(MetricDaily.__table__.insert(), batch)


def refresh(db: Session, cfg: TenantConfig) -> dict:
    """Bring the rollups up to date: every metric for the days that changed, plus the whole history of any metric whose
    definition is new. Nothing to do costs one query per dataset."""
    groups = _rollups_by_dataset(cfg)
    configured = {n for names in groups.values() for n in names}
    stored = dict(db.execute(select(GoldState.metric, GoldState.definition).where(GoldState.tenant_id == cfg.id)).all())
    gone = set(stored) - configured
    if gone:
        db.execute(delete(MetricDaily).where(MetricDaily.tenant_id == cfg.id, MetricDaily.metric.in_(gone)))
        db.execute(delete(GoldState).where(GoldState.tenant_id == cfg.id, GoldState.metric.in_(gone)))
    days_done = 0
    for dataset, names in groups.items():
        stale = [n for n in names if stored.get(n) != definition(cfg, n)]
        dirty = set(db.execute(select(GoldDirty.day).where(GoldDirty.tenant_id == cfg.id, GoldDirty.dataset == dataset)).scalars())
        if stale:
            db.execute(delete(MetricDaily).where(MetricDaily.tenant_id == cfg.id, MetricDaily.metric.in_(stale)))
            history = set(db.execute(select(Record.occurred_on).where(Record.tenant_id == cfg.id, Record.dataset == dataset,
                                                                      Record.occurred_on.isnot(None)).distinct()).scalars())
            for day in sorted(history - dirty):
                _compute_day(db, cfg, dataset, stale, day)
                days_done += 1
        for day in sorted(dirty):
            _compute_day(db, cfg, dataset, names, day)
            days_done += 1
        if dirty:
            db.execute(delete(GoldDirty).where(GoldDirty.tenant_id == cfg.id, GoldDirty.dataset == dataset))
        for n in stale:
            row = db.get(GoldState, (cfg.id, n))
            if row is None:
                db.add(GoldState(tenant_id=cfg.id, metric=n, definition=definition(cfg, n), built_at=utcnow()))
            else:
                row.definition, row.built_at = definition(cfg, n), utcnow()
    # dirty days of datasets with no rollable metric are of no use to anyone
    other = db.execute(select(GoldDirty.dataset).where(GoldDirty.tenant_id == cfg.id).distinct()).scalars().all()
    leftover = [d for d in other if d not in groups]
    if leftover:
        db.execute(delete(GoldDirty).where(GoldDirty.tenant_id == cfg.id, GoldDirty.dataset.in_(leftover)))
    db.flush()
    return {"days": days_done, "rebuilt": sum(1 for n in configured if stored.get(n) != definition(cfg, n))}


def ready(db: Session, cfg: TenantConfig) -> set[str]:
    """Metrics that may be read from rollups right now."""
    stored = dict(db.execute(select(GoldState.metric, GoldState.definition).where(GoldState.tenant_id == cfg.id)).all())
    if not stored:
        return set()
    pending = set(db.execute(select(GoldDirty.dataset).where(GoldDirty.tenant_id == cfg.id).distinct()).scalars())
    return {n for n, d in stored.items() if n in cfg.metrics and rollable(cfg, n) and d == definition(cfg, n)
            and cfg.metrics[n].dataset not in pending}


def window(db: Session, cfg: TenantConfig, name: str, today: date) -> dict[tuple, dict]:
    """{group: {total, n, vmin, vmax, unknown, distinct}} over the metric's window ending at `today`."""
    m = cfg.metrics[name]
    until = today - timedelta(days=m.window_offset_days)
    since = until - timedelta(days=m.window_days - 1)
    q = select(MetricDaily.group_key, MetricDaily.total, MetricDaily.n, MetricDaily.vmin, MetricDaily.vmax, MetricDaily.unknown,
               MetricDaily.distinct).where(MetricDaily.tenant_id == cfg.id, MetricDaily.metric == name,
                                           MetricDaily.day >= since, MetricDaily.day <= until)
    parts: dict[str, list] = defaultdict(list)
    for row in db.execute(q):
        parts[row[0]].append(row)
    out = {}
    for g, rows in parts.items():
        lows = [r[3] for r in rows if r[3] is not None]
        highs = [r[4] for r in rows if r[4] is not None]
        distinct = set()
        for r in rows:
            distinct |= set(r[6] or [])
        out[tuple(json.loads(g))] = {"total": math.fsum(r[1] for r in rows), "n": sum(r[2] for r in rows),
                                     "vmin": min(lows) if lows else None, "vmax": max(highs) if highs else None,
                                     "unknown": sum(r[5] for r in rows), "distinct": distinct}
    return out
