"""People fix data through the same checks as everything else; replay, retention and off-boarding are safe."""
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from conftest import write_csv
from test_ingestion import _lines, _sync, _today
from test_workforce import _login


def _sign_in(client):
    client.headers["X-CSRF-Token"] = _login(client, "founder@homemonde.in")


def _bad_file(env, n=40):
    rows = _lines(_today(env), n)
    rows[0]["quantity"] = "two"
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)


def _qid():
    from workforce import db
    from workforce.models import QuarantineRow
    with db.session() as s:
        return s.execute(select(QuarantineRow.id).where(QuarantineRow.status == "OPEN")).scalars().first()


def test_a_person_corrects_a_row_and_it_counts_and_is_audited(env, client):
    from workforce import db, events, gold
    from workforce.models import Event, Record, WorkItem
    _bad_file(env)
    _sign_in(client)
    assert client.get("/api/data/quarantine").json()["total"] == 1
    assert client.post(f"/api/data/quarantine/{_qid()}/correct", json={"values": {"quantity": "not a number"}}).status_code == 400
    r = client.post(f"/api/data/quarantine/{_qid()}/correct", json={"values": {"quantity": "2"}})
    assert r.json()["status"] == "CORRECTED"
    with db.session() as s:
        rec = s.execute(select(Record).where(Record.dataset == "order_lines", Record.key == "O0|1")).scalar_one()
        assert rec.data["quantity"] == 2 and "corrected" in rec.dq_flags
        assert s.execute(select(Event).where(Event.type == "DATA_CORRECTED")).scalars().first()
        assert s.execute(select(WorkItem.status).where(WorkItem.title.like("Rows set aside%"))).scalar_one() == "COMPLETED"
        assert events.verify_chain(s, "homemonde") == (True, None)
        assert gold.ready(s, env.cfg)
    assert client.post(f"/api/data/quarantine/1/correct", json={"values": {}}).status_code == 409


def test_dismissing_needs_a_reason_and_the_row_stays_out(env, client):
    _bad_file(env)
    _sign_in(client)
    assert client.post(f"/api/data/quarantine/{_qid()}/dismiss", json={"reason": ""}).status_code == 422
    assert client.post(f"/api/data/quarantine/{_qid()}/dismiss", json={"reason": "test order"}).json()["status"] == "DISMISSED"
    assert client.get("/api/data/quarantine").json()["total"] == 0


def test_managers_see_only_their_areas_data_and_personal_data_is_masked(env, client):
    rows = _lines(_today(env), 40)
    rows[0].update(quantity="two", customer_email="a@b.in")
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)
    _sign_in(client)
    row = client.get("/api/data/quarantine").json()["rows"][0]
    assert row["values"]["customer_email"] == "•••" and "customer_email" not in row["fields"]
    from workforce import datadesk
    assert set(datadesk.visible_datasets(env.cfg, {"people"})) .isdisjoint({"order_lines"})


def test_upload_is_placed_atomically_and_read_on_the_next_pass(env, client):
    from workforce import db, data
    from workforce.models import SourceState
    write_csv(env.exports / "order_lines.csv", _lines(_today(env), 2))
    _sync(env)
    _sign_in(client)
    body = (env.exports / "order_lines.csv").read_bytes().replace(b"O0", b"O9")
    r = client.post("/api/data/order_lines/upload?filename=whatever.csv", content=body)
    assert r.json()["file"] == "order_lines.csv"
    assert sorted(p.name for p in env.exports.iterdir()) == ["order_lines.csv"]  # no temporary file left
    with db.session() as s:
        assert s.get(SourceState, ("homemonde", "exports")).last_attempt is None
        assert "exports" in data.sources_due(s, env.cfg)
    assert client.post("/api/data/order_lines/upload?filename=x.exe", content=b"MZ").status_code == 400
    assert client.post("/api/data/order_lines/upload?filename=x.csv", content=b"").status_code == 400
    assert client.post("/api/data/nope/upload?filename=x.csv", content=b"a").status_code == 404


def _doc_cfg(env):
    from workforce.tenancy import TenantConfig
    dump = env.cfg.model_dump(mode="json")
    dump["sources"]["papers"] = {"type": "documents", "label": "Papers", "owner": "Accounts"}
    dump["datasets"]["fee_cards"] = {"label": "Fee cards", "source": "papers", "extract": "-", "key": ["channel", "category"],
                                     "max_age_minutes": 99999,
                                     "fields": {"channel": {"required": True}, "category": {"required": True},
                                                "fee_percent": {"type": "number", "required": True, "max": 100}}}
    return TenantConfig.model_validate(dump)


def _docx(path, rows):
    import zipfile
    cell = lambda t: f"<w:tc><w:p><w:r><w:t>{t}</w:t></w:r></w:p></w:tc>"  # noqa: E731
    body = "".join("<w:tr>" + "".join(cell(c) for c in r) + "</w:tr>" for r in rows)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("word/document.xml", '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   f"<w:body><w:tbl>{body}</w:tbl></w:body></w:document>")


def test_figures_from_a_document_wait_for_a_person_then_count(env):
    from workforce import data, datadesk, db
    from workforce.models import QuarantineRow, User
    cfg = _doc_cfg(env)
    path = env.tmp / "card.docx"
    _docx(path, [["Channel", "Category", "Fee Percent"], ["amazon", "curtains", "15.5"], ["flipkart", "curtains", "400"]])
    with db.session() as s:
        s.add(User(tenant_id="homemonde", email="o@x.in", name="Owner", role="owner", password_hash="x"))
    with db.session() as s:
        user = s.execute(select(User)).scalars().first()
        res = datadesk.ingest_document(s, cfg, "fee_cards", path, "card.docx", user, use_ai=False)
        assert res["rows"] == 2
    with db.session() as s:
        assert data.rows(s, cfg, "fee_cards") == []  # nothing counts until confirmed
        again = datadesk.ingest_document(s, cfg, "fee_cards", path, "card.docx", s.execute(select(User)).scalars().first(), use_ai=False)
        assert again["rows"] == 0  # the same document again adds nothing
        rows = s.execute(select(QuarantineRow).where(QuarantineRow.dataset == "fee_cards").order_by(QuarantineRow.row_no)).scalars().all()
        assert all(r.status == "PENDING_CONFIRMATION" and r.source_file == "card.docx" for r in rows)
        ids = [r.id for r in rows]
        user = s.execute(select(User)).scalars().first()
        datadesk.correct(s, cfg, ids[0], user, {}, ["fee_cards"])
        with pytest.raises(datadesk.DeskError):  # 400% fails its check: a person cannot confirm a bad value either
            datadesk.correct(s, cfg, ids[1], user, {}, ["fee_cards"])
        datadesk.correct(s, cfg, ids[1], user, {"fee_percent": "4.0"}, ["fee_cards"])
    with db.session() as s:
        assert sorted(r["fee_percent"] for r in data.rows(s, cfg, "fee_cards")) == [4.0, 15.5]
    assert _sync(env, "papers", cfg)["fee_cards"] == 0  # the feed itself never fails or wipes them
    with db.session() as s:
        assert len(data.rows(s, cfg, "fee_cards")) == 2


def test_replay_applies_a_new_rule_to_history_and_dry_run_changes_nothing(env):
    from workforce import data, datadesk, db
    from workforce.metrics import MetricEngine
    from workforce.tenancy import TenantConfig
    rows = _lines(_today(env), 10)
    rows[2]["quantity"] = 5000
    write_csv(env.exports / "order_lines.csv", rows)
    _sync(env)
    dump = env.cfg.model_dump(mode="json")
    dump["datasets"]["order_lines"]["fields"]["quantity"]["max"] = 1000
    cfg = TenantConfig.model_validate(dump)
    with db.session() as s:
        dry = datadesk.replay(s, cfg, "order_lines", dry_run=True)
        assert dry["removed"] == 1 and dry["invalid"] == 1 and dry["dry_run"]
        s.rollback()
    with db.session() as s:
        assert len(data.rows(s, cfg, "order_lines")) == 10
    with db.session() as s:
        assert datadesk.replay(s, cfg, "order_lines")["removed"] == 1
    with db.session() as s:
        assert len(data.rows(s, cfg, "order_lines")) == 9
        assert MetricEngine(s, cfg).for_group("demand_7d", "sku", "HM-1") == pytest.approx(2 * 6 / 7, abs=1e-4)


def test_replay_keeps_the_newest_version_and_corrections_and_leaves_conflicts_out(env):
    from workforce import data, datadesk, db
    from workforce.models import QuarantineRow
    rows = _lines(_today(env), 40)
    rows[0]["quantity"] = "two"
    conflict = {**rows[5], "quantity": 9}
    write_csv(env.exports / "order_lines.csv", rows + [conflict])
    _sync(env)
    with db.session() as s:
        q = s.execute(select(QuarantineRow).where(QuarantineRow.rule == "quantity: invalid integer")).scalar_one()
        q.status, q.correction = "CORRECTED", {"quantity": "2"}
    rows[1]["net_amount"] = 777
    write_csv(env.exports / "order_lines.csv", rows + [conflict])
    _sync(env)
    with db.session() as s:
        before = {r["order_id"]: r for r in data.rows(s, env.cfg, "order_lines")}
    with db.session() as s:
        res = datadesk.replay(s, env.cfg, "order_lines")
        assert res["changed"] == 0 and res["removed"] == 0, res
    with db.session() as s:
        after = {r["order_id"]: r for r in data.rows(s, env.cfg, "order_lines")}
    assert after == before and after["O1"]["net_amount"] == 777 and after["O0"]["quantity"] == 2 and "O5" not in after


def test_retention_archives_then_removes_and_figures_survive(env, monkeypatch):
    import gzip
    import json
    from workforce import data, datadesk, db, settings
    from workforce.models import RawRecord
    write_csv(env.exports / "order_lines.csv", _lines(_today(env), 5))
    _sync(env)
    with db.session() as s:
        for r in s.execute(select(RawRecord).where(RawRecord.dataset == "order_lines")).scalars():
            r.received_at = db.utcnow() - timedelta(days=500)
        assert datadesk.archive_old_raw(s, env.cfg, {}, 12)["order_lines"] == 5  # dry run
        with pytest.raises(datadesk.DeskError):  # no archive folder: nothing is removed
            datadesk.archive_old_raw(s, env.cfg, {}, 12, apply=True)
    monkeypatch.setenv("WORKFORCE_ARCHIVE_DIR", str(env.tmp / "archive"))
    settings.get_settings.cache_clear()
    with db.session() as s:
        datadesk.archive_old_raw(s, env.cfg, {}, 12, apply=True)
    with db.session() as s:
        assert s.execute(select(func.count()).select_from(RawRecord).where(RawRecord.dataset == "order_lines")).scalar() == 0
        assert len(data.rows(s, env.cfg, "order_lines")) == 5
    files = list((env.tmp / "archive" / "bronze" / "homemonde").glob("order_lines-*.gz"))
    with gzip.open(files[0], "rt") as f:
        assert len([json.loads(x) for x in f]) == 5


def test_offboarding_deletes_every_row_of_one_company_only(env):
    from workforce import datadesk, db
    from workforce.db import Base
    from workforce.models import Tenant
    write_csv(env.exports / "order_lines.csv", _lines(_today(env), 5))
    _sync(env)
    with db.session() as s:
        s.add(Tenant(id="other", name="Other", config_hash=""))
    with db.session() as s:
        counts = datadesk.delete_tenant(s, "homemonde")
        assert counts["records"] == 5 and counts["raw_records"] == 5 and counts["tenants"] == 1
    with db.session() as s:
        for t in Base.metadata.sorted_tables:
            if "tenant_id" in t.c:
                assert s.execute(select(func.count()).select_from(t).where(t.c.tenant_id == "homemonde")).scalar() == 0, t.name
        assert s.get(Tenant, "other")


def test_lineage_names_the_export_behind_an_alert(env, client):
    from workforce import db, rules
    from workforce.models import WorkItem
    from conftest import stockout_scenario
    stockout_scenario(env.exports, env.cfg)
    _sync(env)
    with db.session() as s:
        rules.evaluate(s, env.cfg)
        wid = s.execute(select(WorkItem.id).where(WorkItem.type == "STOCKOUT_RISK")).scalar_one()
    _sign_in(client)
    got = {x["dataset"]: x for x in client.get(f"/api/work/{wid}/lineage").json()["lineage"]}
    assert got["order_lines"]["files"][0]["name"] == "order_lines.csv" and len(got["order_lines"]["files"][0]["sha256"]) == 64


def test_soft_flags_stop_a_finding_being_called_confirmed(env):
    from workforce import db, runtime
    from workforce.models import IngestionRun, WorkItem
    from conftest import stockout_scenario
    from workforce import rules
    stockout_scenario(env.exports, env.cfg)
    _sync(env)
    with db.session() as s:
        rules.evaluate(s, env.cfg)
        for r in s.execute(select(IngestionRun).where(IngestionRun.dataset == "order_lines")).scalars():
            r.rows_flagged = 3
    with db.session() as s:
        item = s.execute(select(WorkItem).where(WorkItem.type == "STOCKOUT_RISK")).scalar_one()
        f = {"evidence_quality": "CONFIRMED", "quality_basis": []}
        runtime._apply_data_flags(s, env.cfg, item, f)
        assert f["evidence_quality"] == "LIKELY" and f["data_flags"]


def test_replay_cli_and_secret_lint(env):
    from workforce.tenancy import TenantConfig
    dump = env.cfg.model_dump(mode="json")
    dump["sources"]["shop"] = {"type": "api", "preset": "shopify", "options": {"shop": "x", "token": "shpat_literal"}}
    with pytest.raises(ValueError, match="secret"):
        TenantConfig.model_validate(dump)
    dump["sources"]["shop"]["options"]["token"] = "${SHOPIFY_TOKEN}"
    TenantConfig.model_validate(dump)
    dump["sources"]["db2"] = {"type": "sql", "location": "postgresql://u:hunter2@h/d"}
    with pytest.raises(ValueError, match="secret"):
        TenantConfig.model_validate(dump)


def test_a_queue_falling_behind_is_raised(env):
    from workforce import db, health, work
    from workforce.models import Notification, WorkItem
    with db.session() as s:
        assert health.warn_if_behind(s, env.cfg) is False
        item = work.create(s, env.cfg, employee="inventory_ai", type_="X", priority="LOW", title="t", subject="t", origin="rule",
                           context={}, next_step="x")
        item.created_at = db.utcnow() - timedelta(hours=3)
    with db.session() as s:
        q = health.queue_status(s, env.cfg)
        assert q["queued"] == 1 and q["falling_behind"]
        assert health.warn_if_behind(s, env.cfg) is True
    with db.session() as s:
        assert s.execute(select(Notification).where(Notification.kind == "queue_behind")).scalars().first()
        assert s.get(WorkItem, ("homemonde", item.id)).status == "QUEUED"
