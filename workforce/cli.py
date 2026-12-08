"""Operator CLI: validate packs, migrate, manage users, sync on demand, run the API and the worker."""
import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from sqlalchemy import select


def _alembic_cfg():
    from alembic.config import Config
    # Repository checkout or container workdir (/app) both keep alembic.ini next to migrations/.
    root = Path.cwd() if (Path.cwd() / "alembic.ini").exists() else Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    return cfg


def cmd_check(a):
    from . import tenancy
    slugs = [a.tenant] if a.tenant else tenancy.available()
    if not slugs:
        sys.exit("no tenant packs found")
    failed = False
    for slug in slugs:
        try:
            cfg, _ = tenancy.load_file(tenancy.pack_path(slug))
            print(f"✓ {slug}: {len(cfg.employees)} employees, {len(cfg.datasets)} datasets, {len(cfg.metrics)} metrics, {len(cfg.rules)} rules")
        except Exception as e:  # report every pack, then fail
            failed = True
            print(f"✗ {slug}: {e}")
    sys.exit(1 if failed else 0)


def cmd_migrate(_a):
    from alembic import command
    command.upgrade(_alembic_cfg(), "head")
    print("database is up to date")


def cmd_user_add(a):
    from . import db, security, tenancy
    from .models import User
    password = os.environ.get("WORKFORCE_NEW_PASSWORD") or getpass.getpass("Password (min 12 chars): ")
    with db.session() as s:
        cfgs = tenancy.register_all(s)
        if a.tenant not in cfgs:
            sys.exit(f"unknown tenant {a.tenant}")
        areas = [x.strip() for x in (a.areas or "").split(",") if x.strip()]
        bad = set(areas) - set(cfgs[a.tenant].layout.areas)
        if bad:
            sys.exit(f"unknown areas {sorted(bad)}")
        if a.role == "manager" and not areas:
            sys.exit("managers need --areas (their business scope)")
        if s.execute(select(User).where(User.email == a.email.lower())).scalar_one_or_none():
            sys.exit("a user with that email already exists")
        s.add(User(tenant_id=a.tenant, email=a.email.lower(), name=a.name, role=a.role, areas=areas,
                   approval_limit=a.approval_limit, password_hash=security.hash_password(password)))
    print(f"added {a.role} {a.email} to {a.tenant}")


def cmd_user_disable(a):
    from . import db
    from .models import User, UserSession
    with db.session() as s:
        u = s.execute(select(User).where(User.email == a.email.lower())).scalar_one_or_none()
        if not u:
            sys.exit("no such user")
        u.active = False
        s.query(UserSession).filter(UserSession.user_id == u.id).delete()
    print(f"disabled {a.email} and ended their sessions")


def cmd_sync(a):
    from . import data, db, rules, tenancy
    with db.session() as s:
        cfg = tenancy.register_all(s)[a.tenant]
    for sid in ([a.source] if a.source else list(cfg.sources)):
        with db.session() as s:
            print(sid, data.sync_source(s, cfg, sid))
    with db.session() as s:
        print("new work items:", rules.evaluate(s, cfg))


def cmd_serve(a):
    from .api import main as serve
    serve(a.host, a.port)


def cmd_worker(_a):
    from .worker import main as run
    run()


def cmd_worker_health(_a):
    """Container health check for the worker: fails when no worker has looped recently."""
    from . import db, health
    with db.session() as s:
        st = health.worker_status(s)
    print(f"worker {st['status']}" + (f" · last beat {st['seconds_since_beat']}s ago" if st["seconds_since_beat"] is not None else ""))
    sys.exit(0 if st["status"] == "ok" else 1)


def cmd_report(a):
    from . import db, reports, tenancy
    with db.session() as s:
        cfg = tenancy.register_all(s)[a.tenant]
        r = reports.generate(s, cfg, a.kind)
        print(f"{r.id}: {r.content['overview']}")


def cmd_eval(a):
    from . import db, evals, quality, tenancy
    from .models import EvalRun
    from .tenancy import ModelRoute
    with db.session() as s:
        tenancy.register_all(s)
    strong = ModelRoute.model_validate(a.strong) if a.strong else None
    cheap = ModelRoute.model_validate(a.cheap) if a.cheap else None
    grader = ModelRoute.model_validate(a.judge) if a.judge else None
    baseline = None
    if a.baseline:
        try:
            baseline = evals.read_baseline(a.baseline)
        except ValueError as e:
            sys.exit(str(e))
    run_id, results = quality.run_suite(a.tenant, strong, cheap, a.scenario, judge=grader, use_judge=not a.no_judge)
    if not results:
        sys.exit(f"no scenarios in {quality.suite_path(a.tenant)}")
    for r in results:
        print(f"{r.status:<8} {r.scenario:<36} {r.employee:<16} tokens {r.input_tokens + r.output_tokens:>7}  "
              f"cost {'$%.4f' % r.cost_usd if r.cost_usd is not None else 'n/a'}")
        for c in r.checks:
            if c["result"] != "pass":
                print(f"         {c['result']:<7} {c['check']} {c['detail']}")
    print(f"run {run_id}: {sum(r.status == 'PASSED' for r in results)} passed, {sum(r.status == 'FAILED' for r in results)} failed, "
          f"{sum(r.status == 'SKIPPED' for r in results)} skipped (AI checks skipped when no model credentials are set)")
    if not (a.gate or a.baseline or a.write_baseline):
        sys.exit(1 if any(r.status == "FAILED" for r in results) else 0)
    with db.session() as s:
        run = s.get(EvalRun, (a.tenant, run_id))
        summary = run.summary
        limits = evals.settings(a.tenant)["gate"]
        verdict = evals.gate(summary, baseline, limits["min_grounding"], limits["max_agreement_drop"])
        run.gate = verdict
    print()
    print(evals.report_text(summary, verdict))
    report = {**summary, "gate": verdict}
    print()
    print(json.dumps(report, indent=2, sort_keys=True))
    if a.write_baseline:
        if verdict["passed"]:
            Path(a.write_baseline).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
            print(f"baseline written to {a.write_baseline}", file=sys.stderr)
        else:
            print("baseline NOT written: this run did not pass the gate", file=sys.stderr)
    sys.exit(0 if verdict["passed"] else 1)


def cmd_eval_candidates(a):
    from . import db, quality, tenancy
    with db.session() as s:
        cfg = tenancy.register_all(s)[a.tenant]
        rows = quality.candidates(s, cfg)
        if not rows:
            print("no golden-set candidates waiting")
        for r in rows:
            print(f"{r.id:<5} {r.work_id:<20} {r.employee:<18} {r.source:<6} {r.scenario_id}" + (f"  \"{r.note}\"" if r.note else ""))
            if a.show:
                print(r.draft)
        if rows and not a.show:
            print("Use --show to print the drafts. Write the right answer, then add a draft to the evals/ folder.")


def cmd_cost_report(a):
    from . import costs, db, tenancy
    with db.session() as s:
        tenancy.register_all(s)
        try:
            r = costs.report(s, a.tenant, a.month)
        except ValueError as e:
            sys.exit(str(e))
    print(json.dumps(r, indent=2, sort_keys=True) if a.json else costs.report_text(r))


def cmd_eval_draft(a):
    from . import db, quality, tenancy
    with db.session() as s:
        cfg = tenancy.register_all(s)[a.tenant]
        print(quality.draft_scenario(s, cfg, a.work), end="")


def cmd_verify(a):
    from . import db, events
    with db.session() as s:
        ok, bad = events.verify_chain(s, a.tenant)
    print("audit chain intact" if ok else f"audit chain broken at event {bad}")
    sys.exit(0 if ok else 1)


def cmd_replay(a):
    from datetime import date
    from . import datadesk, db, tenancy
    with db.session() as s:
        cfg = tenancy.register_all(s)[a.tenant]
        names = [a.dataset] if a.dataset else list(cfg.datasets)
        for name in names:
            print(name, datadesk.replay(s, cfg, name, date.fromisoformat(a.since) if a.since else None, a.dry_run))
        if a.dry_run:
            s.rollback()


def cmd_retention(a):
    from . import datadesk, db, tenancy
    keep = dict(p.split("=", 1) for p in (a.keep or []))
    with db.session() as s:
        cfg = tenancy.register_all(s)[a.tenant]
        print(datadesk.archive_old_raw(s, cfg, {k: int(v) for k, v in keep.items()}, a.months, a.apply))
    if not a.apply:
        print("nothing removed; add --apply to archive and remove these rows")


def cmd_tenant_delete(a):
    from . import datadesk, db
    if a.confirm != a.tenant:
        sys.exit("this deletes every row of the company; pass --confirm with the company id to go ahead")
    with db.session() as s:
        print(datadesk.delete_tenant(s, a.tenant))


def cmd_bench(a):
    from . import bench
    bench.main(a.rows, a.out, a.database_url, a.keep)


def main(argv=None):
    p = argparse.ArgumentParser(prog="workforce")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="validate tenant packs")
    c.add_argument("--tenant")
    c.set_defaults(fn=cmd_check)
    sub.add_parser("migrate", help="apply database migrations").set_defaults(fn=cmd_migrate)
    sv = sub.add_parser("serve", help="run the API and web app")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8000)
    sv.set_defaults(fn=cmd_serve)
    sub.add_parser("worker", help="run the background worker").set_defaults(fn=cmd_worker)
    sub.add_parser("worker-health", help="exit non-zero if no worker has looped recently").set_defaults(fn=cmd_worker_health)
    u = sub.add_parser("user-add", help="add an owner or manager")
    u.add_argument("--tenant", required=True)
    u.add_argument("--email", required=True)
    u.add_argument("--name", required=True)
    u.add_argument("--role", choices=["owner", "manager"], required=True)
    u.add_argument("--areas", help="comma-separated area ids (managers)")
    u.add_argument("--approval-limit", type=float, help="maximum amount this manager may approve")
    u.set_defaults(fn=cmd_user_add)
    d = sub.add_parser("user-disable", help="disable a user and end their sessions")
    d.add_argument("--email", required=True)
    d.set_defaults(fn=cmd_user_disable)
    sy = sub.add_parser("sync", help="sync sources now and run rules")
    sy.add_argument("--tenant", required=True)
    sy.add_argument("--source")
    sy.set_defaults(fn=cmd_sync)
    rp = sub.add_parser("report", help="generate a daily, weekly or monthly brief now")
    rp.add_argument("--tenant", required=True)
    rp.add_argument("--kind", choices=["daily", "weekly", "monthly"], default="daily")
    rp.set_defaults(fn=cmd_report)
    ev = sub.add_parser("eval", help="run the AI-quality scenario suite (makes real model calls when credentials are set)")
    ev.add_argument("--tenant", required=True)
    ev.add_argument("--strong", help="override the strong model as provider:model, e.g. anthropic:claude-sonnet-5-5")
    ev.add_argument("--cheap", help="override the cheap model as provider:model")
    ev.add_argument("--scenario", action="append", help="run only this scenario id (repeatable)")
    ev.add_argument("--gate", action="store_true", help="exit non-zero unless the run passes the quality gate; prints a summary and a JSON report")
    ev.add_argument("--baseline", help="eval report to compare agreement with (written by --write-baseline)")
    ev.add_argument("--write-baseline", help="save this run as the baseline, if it passes the gate")
    ev.add_argument("--judge", help="grade with this model as provider:model (default: the company's strong model)")
    ev.add_argument("--no-judge", action="store_true", help="deterministic checks only, no judge calls")
    ev.set_defaults(fn=cmd_eval)
    ec = sub.add_parser("eval-candidates", help="list findings judged wrong that are waiting to join the golden set")
    ec.add_argument("--tenant", required=True)
    ec.add_argument("--show", action="store_true", help="also print each test draft")
    ec.set_defaults(fn=cmd_eval_candidates)
    cr = sub.add_parser("cost-report", help="AI cost and tokens for a month, by employee, task, tier, model and prompt version")
    cr.add_argument("--tenant", required=True)
    cr.add_argument("--month", required=True, help="YYYY-MM")
    cr.add_argument("--json", action="store_true")
    cr.set_defaults(fn=cmd_cost_report)
    ed = sub.add_parser("eval-draft", help="print a quality-test draft built from a finding's source records")
    ed.add_argument("--tenant", required=True)
    ed.add_argument("--work", required=True, help="work item id, e.g. INV-2026-00012")
    ed.set_defaults(fn=cmd_eval_draft)
    v = sub.add_parser("verify-audit", help="verify the tamper-evident audit chain")
    v.add_argument("--tenant", required=True)
    v.set_defaults(fn=cmd_verify)
    r = sub.add_parser("replay", help="rebuild clean rows from raw data with the current cleaning rules")
    r.add_argument("--tenant", required=True)
    r.add_argument("--dataset", help="one dataset; default every dataset")
    r.add_argument("--since", dest="since", help="only rows dated on or after YYYY-MM-DD")
    r.add_argument("--dry-run", action="store_true", help="report what would change and change nothing")
    r.set_defaults(fn=cmd_replay)
    rt = sub.add_parser("retention", help="archive raw rows older than the retention window (dry run unless --apply)")
    rt.add_argument("--tenant", required=True)
    rt.add_argument("--months", type=int, default=36, help="default window, months")
    rt.add_argument("--keep", action="append", help="per dataset, e.g. marketing_spend=12 (repeatable)")
    rt.add_argument("--apply", action="store_true")
    rt.set_defaults(fn=cmd_retention)
    td = sub.add_parser("tenant-delete", help="delete every row of a company in one transaction")
    td.add_argument("--tenant", required=True)
    td.add_argument("--confirm", required=True, help="repeat the company id")
    td.set_defaults(fn=cmd_tenant_delete)
    b = sub.add_parser("bench", help="measure sync and rules speed and memory on generated data (never the live database)")
    b.add_argument("--rows", type=int, default=410_000, help="order lines to generate")
    b.add_argument("--out", help="also write the result as JSON to this file")
    b.add_argument("--database-url", help="an EMPTY scratch database; default is a throwaway SQLite file")
    b.add_argument("--keep", action="store_true", help="keep the generated files and database for inspection")
    b.set_defaults(fn=cmd_bench)
    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
