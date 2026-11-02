"""Postgres row-level security. Runs only with WORKFORCE_TEST_DATABASE_URL set (an admin connection to an empty test
database): it needs real Postgres and a real non-owner role."""
import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from conftest import TEST_DATABASE_URL, stockout_scenario

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL.startswith("postgresql"), reason="needs Postgres")


@pytest.fixture
def two_companies(env, monkeypatch):
    """HomeMonde synced, a second company's rows beside it, and the app reconnected as a non-owner role with RLS on."""
    from workforce import data, db, models, security, settings, tenancy  # noqa: F401
    from workforce.models import Record, Tenant, User, WorkItem
    stockout_scenario(env.exports, env.cfg)
    for sid in ("exports",):
        with db.session() as s:
            data.sync_source(s, env.cfg, sid)
    from workforce import rules
    with db.session() as s:
        rules.evaluate(s, env.cfg)
    with db.session() as s:
        s.add(Tenant(id="other", name="Other", config_hash=""))
        s.flush()
        s.add(Record(tenant_id="other", dataset="order_lines", key="SECRET", data={"sku": "ZZ-OTHER-SECRET"}, synced_at=db.utcnow()))
        s.add(WorkItem(tenant_id="other", id="OTH-1", type="STOCKOUT_RISK", employee="inventory_ai", title="ZZ-OTHER-SECRET", origin="rule", context={}))
        s.add(User(tenant_id="other", email="o@other.in", name="Other", role="owner", password_hash=security.hash_password("correct horse battery")))
        s.add(User(tenant_id="homemonde", email="founder@homemonde.in", name="Founder", role="owner", password_hash=security.hash_password("correct horse battery")))
    admin = db.engine()
    with admin.begin() as c:
        tables = db.apply_rls(c)
        assert "records" in tables and "work_items" in tables and "raw_records" in tables
        c.execute(text("DROP ROLE IF EXISTS wf_app_test"))
    with admin.begin() as c:
        c.execute(text("CREATE ROLE wf_app_test LOGIN PASSWORD 'x' NOSUPERUSER NOBYPASSRLS"))
        c.execute(text("GRANT ALL ON ALL TABLES IN SCHEMA public TO wf_app_test"))
        c.execute(text("GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO wf_app_test"))
    url = make_url(TEST_DATABASE_URL).set(username="wf_app_test", password="x").render_as_string(hide_password=False)
    monkeypatch.setenv("WORKFORCE_RLS", "true")
    monkeypatch.setenv("WORKFORCE_DATABASE_URL", url)
    settings.get_settings.cache_clear()
    db.configure()
    yield env
    db.engine().dispose()
    monkeypatch.setenv("WORKFORCE_DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setenv("WORKFORCE_RLS", "false")
    settings.get_settings.cache_clear()
    db.configure()
    with db.engine().begin() as c:
        c.execute(text("DROP OWNED BY wf_app_test"))
        c.execute(text("DROP ROLE wf_app_test"))
        for t in tables:
            c.execute(text(f'ALTER TABLE "{t}" DISABLE ROW LEVEL SECURITY'))
            c.execute(text(f'DROP POLICY IF EXISTS tenant_scope ON "{t}"'))


def test_a_query_with_no_tenant_filter_finds_only_its_own_company(two_companies):
    from workforce import db
    from workforce.models import Record, WorkItem
    with db.tenant_scope("homemonde"):
        with db.session() as s:
            rows = s.execute(select(Record)).scalars().all()
            assert rows and {r.tenant_id for r in rows} == {"homemonde"}
            assert {w.tenant_id for w in s.execute(select(WorkItem)).scalars()} == {"homemonde"}
    with db.tenant_scope("other"):
        with db.session() as s:
            assert {r.tenant_id for r in s.execute(select(Record)).scalars()} == {"other"}
    with db.session() as s:  # system scope: the worker's queue across companies
        assert {r.tenant_id for r in s.execute(select(Record)).scalars()} == {"homemonde", "other"}


def test_a_write_into_another_company_is_refused(two_companies):
    from sqlalchemy.exc import DBAPIError
    from workforce import db
    from workforce.models import Record
    with db.tenant_scope("homemonde"):
        with pytest.raises(DBAPIError):
            with db.session() as s:
                s.add(Record(tenant_id="other", dataset="x", key="k", data={}, synced_at=db.utcnow()))
                s.flush()


def test_no_endpoint_shows_another_companys_rows(two_companies):
    from fastapi.testclient import TestClient
    from workforce.api import create_app
    with TestClient(create_app()) as c:
        r = c.post("/api/auth/login", json={"email": "founder@homemonde.in", "password": "correct horse battery"})
        assert r.status_code == 200
        c.headers["X-CSRF-Token"] = r.json()["csrf"]
        checked = 0
        for route in c.app.routes:
            path = getattr(route, "path", "")
            if "GET" in getattr(route, "methods", ()) and path.startswith("/api/") and "{" not in path and "stream" not in path:
                body = c.get(path)
                assert "ZZ-OTHER-SECRET" not in body.text, path
                checked += 1
        assert checked > 15
        assert c.get("/api/work/OTH-1").status_code == 404
