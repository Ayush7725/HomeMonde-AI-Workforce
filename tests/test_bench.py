"""The baseline benchmark must never touch a deployment's data."""
import os

import pytest

from conftest import ROOT


@pytest.fixture
def isolated(monkeypatch):
    for k in ("WORKFORCE_DATABASE_URL", "WORKFORCE_TENANTS", "HOMEMONDE_EXPORTS_DIR"):
        monkeypatch.setenv(k, os.environ.get(k, ""))  # bench.run sets these; monkeypatch restores them afterwards
    monkeypatch.setenv("WORKFORCE_TENANTS_DIR", str(ROOT / "tenants"))
    yield
    from workforce import settings, tenancy
    settings.get_settings.cache_clear()
    tenancy.get.cache_clear()


def test_refuses_the_deployments_own_database(isolated, monkeypatch, tmp_path):
    from workforce import bench
    live = f"sqlite:///{tmp_path / 'live.db'}"
    monkeypatch.setenv("WORKFORCE_DATABASE_URL", live)
    with pytest.raises(bench.UnsafeTarget):
        bench.run(100, database_url=live)


def test_refuses_a_database_that_already_holds_a_company(isolated, env):
    from workforce import bench
    from workforce.settings import get_settings
    url = get_settings().database_url  # the env fixture registered homemonde here
    os.environ["WORKFORCE_DATABASE_URL"] = "sqlite:///elsewhere.db"  # not the live one, but still not empty
    with pytest.raises(bench.UnsafeTarget):
        bench.run(100, database_url=url)


def test_a_small_run_measures_every_phase(isolated):
    from workforce import bench
    r = bench.run(3000)
    assert r["rows_loaded"]["order_lines"] == 3000 and r["rows_loaded"]["inventory"] == bench.SKUS
    assert r["database"] == "sqlite" and r["sync_seconds"] >= 0 and r["peak_rss_mb"]["after_rules"] > 0
