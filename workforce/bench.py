"""Phase 0 baseline benchmark: how long a sync and a rules pass take, and how much memory they need, at a given
order volume. Later phases (Bronze/Silver/Gold, SQL metrics) are measured against the numbers this records.

Production safety: the benchmark never touches the deployment's database. By default it builds a throwaway SQLite
database in a temporary folder. --database-url may point at a scratch Postgres, but it must be empty and must not be
the database in WORKFORCE_DATABASE_URL. No model is called and nothing is delivered (notifications stay unsent)."""
import csv
import json
import os
import platform
import random
import resource
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

CHANNELS = (("amazon", 0.45), ("d2c", 0.30), ("flipkart", 0.15), ("myntra", 0.10))
SKUS = 1321  # active SKUs seen in the real-data run
DAYS = 60


class UnsafeTarget(Exception):
    pass


def _rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / 1024 if sys.platform != "darwin" else peak / 1024 / 1024, 1)  # KB on Linux, bytes on macOS


def generate(exports: Path, rows: int, today, seed: int = 7) -> None:
    """HomeMonde-shaped order lines and one stock snapshot, written streaming so generation stays small in memory."""
    rng = random.Random(seed)
    skus = [f"HM-{i:04d}" for i in range(SKUS)]
    weights = [1 / (i + 1) ** 0.8 for i in range(SKUS)]  # a long tail, like a real catalogue
    names, shares = zip(*CHANNELS)
    with (exports / "order_lines.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["order_id", "line_no", "order_date", "channel", "sku", "quantity", "net_amount", "status", "customer_email"])
        per_day, order, line = rows / DAYS, 0, 0
        for d in range(DAYS):
            day = (today - timedelta(days=d)).isoformat()
            n = int(per_day) + (1 if d < rows - int(per_day) * DAYS else 0)
            for _ in range(n):
                if line == 0 or rng.random() < 0.6:
                    order, line = order + 1, 0
                line += 1
                q = rng.choice((1, 1, 1, 2, 2, 3))
                w.writerow([f"O{order}", line, day, rng.choices(names, shares)[0], rng.choices(skus, weights)[0], q,
                            q * rng.choice((499, 849, 1299, 1899)), "delivered", ""])
    with (exports / "inventory.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["sku", "location", "product_name", "available", "reserved", "incoming"])
        for s in skus:
            w.writerow([s, "JAIPUR-WH", f"Product {s}", rng.randint(200, 5000), rng.randint(0, 50), 0])


def _empty(url: str) -> bool:
    from sqlalchemy import create_engine, inspect, text
    eng = create_engine(url)
    try:
        with eng.connect() as c:
            if "tenants" not in inspect(c).get_table_names():
                return True
            return c.execute(text("SELECT COUNT(*) FROM tenants")).scalar() == 0
    finally:
        eng.dispose()


def run(rows: int, database_url: str | None = None, keep: bool = False) -> dict:
    live = os.environ.get("WORKFORCE_DATABASE_URL", "")
    if database_url and live and database_url.strip() == live.strip():
        raise UnsafeTarget("refusing to benchmark against the deployment's own database (WORKFORCE_DATABASE_URL)")
    if database_url and not _empty(database_url):
        raise UnsafeTarget("refusing to benchmark against a database that already holds a company; give an empty scratch database")
    work = Path(tempfile.mkdtemp(prefix="workforce-bench-"))
    exports = work / "exports"
    exports.mkdir()
    url = database_url or f"sqlite:///{work / 'bench.db'}"
    os.environ.update(WORKFORCE_DATABASE_URL=url, WORKFORCE_TENANTS="homemonde", HOMEMONDE_EXPORTS_DIR=str(exports))
    from . import db, models, rules, settings, tenancy  # noqa: F401  (models registers the tables)
    from . import data as data_mod
    settings.get_settings.cache_clear()
    tenancy.get.cache_clear()
    db.configure()
    try:
        db.Base.metadata.create_all(db.engine())
        with db.session() as s:
            cfg = tenancy.register_all(s)["homemonde"]
        t0 = time.perf_counter()
        generate(exports, rows, data_mod.today(cfg))
        gen_s = time.perf_counter() - t0
        rss_start = _rss_mb()

        t0 = time.perf_counter()
        with db.session() as s:
            synced = data_mod.sync_source(s, cfg, "exports")
        sync_s = time.perf_counter() - t0
        rss_sync = _rss_mb()

        t0 = time.perf_counter()
        with db.session() as s:
            created = rules.evaluate(s, cfg)
        rules_s = time.perf_counter() - t0
        rss_rules = _rss_mb()

        # The same files again: today every sync re-reads and re-checks everything. Phase 2 should make this near zero.
        t0 = time.perf_counter()
        with db.session() as s:
            data_mod.sync_source(s, cfg, "exports")
        resync_s = time.perf_counter() - t0

        return {
            "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "order_lines": rows, "skus": SKUS, "days": DAYS,
            "database": url.split(":", 1)[0].split("+", 1)[0],
            "python": platform.python_version(), "machine": platform.machine(),
            "generate_seconds": round(gen_s, 1),
            "sync_seconds": round(sync_s, 1),
            "rules_seconds": round(rules_s, 1),
            "resync_unchanged_seconds": round(resync_s, 1),
            "peak_rss_mb": {"before_sync": rss_start, "after_sync": rss_sync, "after_rules": rss_rules},
            "rows_loaded": {k: v for k, v in synced.items() if isinstance(v, int)},
            "work_items_created": created,
        }
    finally:
        db.engine().dispose()
        if not keep:
            shutil.rmtree(work, ignore_errors=True)


def main(rows: int, out: str | None, database_url: str | None, keep: bool) -> None:
    try:
        result = run(rows, database_url, keep)
    except UnsafeTarget as e:
        sys.exit(f"bench: {e}")
    text = json.dumps(result, indent=2)
    print(text)
    if out:
        Path(out).write_text(text + "\n")
