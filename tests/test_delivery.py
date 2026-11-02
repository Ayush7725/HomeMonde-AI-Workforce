"""Briefs reach the founder outside the app: once per recipient, retried then surfaced, never claimed if not sent,
and with phone numbers masked everywhere the platform writes anything down."""
import io
import json
import logging
import smtplib
import urllib.error
import urllib.request
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from conftest import use_fake

PHONE = "+919876543210"
RAW_DIGITS = "9876543210"
TOKEN = "EAAG-whatsapp-secret-token"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeHttp:
    """Stands in for urllib's opener. Each call is recorded; `answer(call)` returns a dict to send as JSON or an exception."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def __call__(self, req, timeout=None):
        body = json.loads(req.data) if req.data else None
        call = {"method": req.get_method(), "url": req.full_url, "headers": dict(req.header_items()), "body": body, "raw": req.data}
        self.calls.append(call)
        result = self.answer(call)
        if isinstance(result, Exception):
            raise result
        return FakeResponse(json.dumps(result).encode())


def http_error(url, code, body=b"{}"):
    return urllib.error.HTTPError(url, code, "error", {}, io.BytesIO(body))


def wa_ok(call):
    return {"messaging_product": "whatsapp", "messages": [{"id": "wamid.ABC"}]}


class FakeSMTP:
    sent: list = []

    def __init__(self, host, port, timeout):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)
        return {}


def _whatsapp_cfg(env, monkeypatch, **channel):
    from workforce.tenancy import DeliveryChannel, DeliveryConfig, WhatsAppConfig, WhatsAppTemplate
    monkeypatch.setenv("WA_TOKEN", TOKEN)
    monkeypatch.setenv("FOUNDER_PHONE", PHONE)
    ch = DeliveryChannel(kind="whatsapp", to=["${FOUNDER_PHONE}"], reports=["daily"],
                         whatsapp=WhatsAppConfig(phone_number_id="1234567", token="${WA_TOKEN}",
                                                 template=WhatsAppTemplate(name="founder_brief", language="en_US")), **channel)
    return env.cfg.model_copy(update={"delivery": DeliveryConfig(public_url="https://app.homemonde.example", max_attempts=3, channels=[ch])})


def _email_cfg(env, monkeypatch, **channel):
    from workforce.tenancy import DeliveryChannel, DeliveryConfig, EmailConfig
    monkeypatch.setenv("BRIEF_SMTP", "smtp://brief%40homemonde.in:s3cret@mail.example.com:587")
    FakeSMTP.sent = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    ch = DeliveryChannel(kind="email", to=["founder@homemonde.in"], reports=["daily", "weekly"],
                         email=EmailConfig(smtp_url="${BRIEF_SMTP}", sender="brief@homemonde.in"), **channel)
    return env.cfg.model_copy(update={"delivery": DeliveryConfig(public_url="https://app.homemonde.example", channels=[ch])})


def _finding(s, cfg, employee, headline, fact, priority="HIGH"):
    from workforce import work
    item = work.create(s, cfg, employee=employee, type_="T", title=headline, origin="rule", priority=priority)
    item.finding = {"outcome": "FINDING", "headline": headline, "statements": [{"kind": "FACT", "text": fact, "refs": []}],
                    "evidence_quality": "CONFIRMED", "recommendation": None}
    s.flush()
    return item.id


def _brief(cfg, kind="daily", findings=None):
    from workforce import db, reports
    use_fake([])
    with db.session() as s:
        for f in findings if findings is not None else [("inventory_ai", "HM-204 will run out", "Stock covers 2 days <soon>.")]:
            _finding(s, cfg, *f)
        return reports.generate(s, cfg, kind).id


def _rows():
    from workforce import db
    from workforce.models import Delivery
    with db.session() as s:
        rows = s.execute(select(Delivery).order_by(Delivery.id)).scalars().all()
        s.expunge_all()
        return rows


def _events(type_=None):
    from workforce import db
    from workforce.models import Event
    with db.session() as s:
        q = select(Event).order_by(Event.seq)
        rows = s.execute(q.where(Event.type == type_) if type_ else q).scalars().all()
        s.expunge_all()
        return rows


def _notifications():
    from workforce import db
    from workforce.models import Notification
    with db.session() as s:
        rows = s.execute(select(Notification)).scalars().all()
        s.expunge_all()
        return rows


def _due_now():
    """Move every waiting retry's time to now, as if the backoff had passed."""
    from workforce import db
    from workforce.db import utcnow
    from workforce.models import Delivery
    with db.session() as s:
        for r in s.execute(select(Delivery).where(Delivery.next_attempt_at.isnot(None))).scalars():
            r.next_attempt_at = utcnow() - timedelta(seconds=1)


def _everything_stored() -> str:
    """Every place the platform writes text down about a delivery."""
    parts = []
    for e in _events():
        parts += [e.msg, json.dumps(e.payload, default=str)]
    for n in _notifications():
        parts += [n.title, n.text]
    for r in _rows():
        parts += [r.recipient, r.recipient_key, r.last_error, r.external_ref]
    return "\n".join(parts)


# ---------------------------------------------------------------- email

def test_email_brief_is_html_and_text_with_links_from_verified_lines_and_sent_once(env, monkeypatch):
    from workforce import db, delivery
    from workforce.models import Report
    cfg = _email_cfg(env, monkeypatch)
    rid = _brief(cfg)
    with db.session() as s:  # the wording model's version of a line must not be what goes out
        r = s.get(Report, ("homemonde", rid))
        content = json.loads(json.dumps(r.content))
        content["overview"] = "A model wrote this overview."
        for sec in content["sections"]:
            for it in sec["items"]:
                it["text"] = "Reworded by a model"
        r.content = content

    assert delivery.deliver_pending(cfg) == 1
    assert len(FakeSMTP.sent) == 1
    msg = FakeSMTP.sent[0]
    assert msg["To"] == "founder@homemonde.in" and "daily brief" in msg["Subject"] and msg["Message-ID"].endswith("@workforce>")
    plain = msg.get_body(("plain",)).get_content()
    rich = msg.get_body(("html",)).get_content()
    assert "HM-204 will run out" in plain and "https://app.homemonde.example/#/task/INV-" in plain
    assert "https://app.homemonde.example/#/reports/" + rid in plain
    assert "HM-204 will run out" in rich and 'href="https://app.homemonde.example/#/task/INV-' in rich
    assert "&lt;soon&gt;" in rich and "<soon>" not in rich  # data is escaped, never markup
    assert "Reworded by a model" not in plain + rich and "A model wrote" not in plain + rich
    assert "s3cret" not in plain + rich

    [row] = _rows()
    assert row.status == "SENT" and row.attempts == 1 and row.external_ref == msg["Message-ID"] and row.sent_at

    # a restart: the worker starts again and asks for the same brief
    assert delivery.deliver_pending(cfg) == 0
    with db.session() as s:
        assert delivery.enqueue(s, cfg) == 0
    assert len(FakeSMTP.sent) == 1 and len(_rows()) == 1
    assert len(_events("BRIEF_DELIVERED")) == 1


def test_only_the_reports_a_channel_asked_for_go_out(env, monkeypatch):
    from workforce import delivery
    cfg = _email_cfg(env, monkeypatch)
    _brief(cfg, "monthly")
    assert delivery.deliver_pending(cfg) == 0 and _rows() == []
    _brief(cfg, "weekly", findings=[])
    assert delivery.deliver_pending(cfg) == 1 and [r.report_id[:5] for r in _rows()] == ["RPT-W"]


def test_a_channel_with_an_hour_waits_until_that_local_hour(env, monkeypatch):
    from datetime import datetime as real

    from workforce import delivery
    cfg = _email_cfg(env, monkeypatch, hour=9)
    _brief(cfg)

    class At:
        def __init__(self, hour):
            self.hour = hour

        def now(self, tz=None):
            return real(2026, 11, 2, self.hour, 0, tzinfo=tz)

    monkeypatch.setattr(delivery, "datetime", At(8))
    assert delivery.deliver_pending(cfg) == 0 and FakeSMTP.sent == [] and _rows()[0].status == "PENDING"
    monkeypatch.setattr(delivery, "datetime", At(9))
    assert delivery.deliver_pending(cfg) == 1 and len(FakeSMTP.sent) == 1


def test_an_email_the_server_refused_is_failed_and_says_so_without_the_password(env, monkeypatch):
    from workforce import delivery
    cfg = _email_cfg(env, monkeypatch)
    _brief(cfg)

    class Refuses(FakeSMTP):
        def send_message(self, msg):
            raise smtplib.SMTPRecipientsRefused({"founder@homemonde.in": (550, b"no such user")})

    monkeypatch.setattr(smtplib, "SMTP", Refuses)
    delivery.deliver_pending(cfg)
    [row] = _rows()
    assert row.status == "FAILED" and row.sent_at is None and "SMTPRecipientsRefused" in row.last_error
    assert [e.type for e in _events("DELIVERY_FAILED")] == ["DELIVERY_FAILED"] and _events("BRIEF_DELIVERED") == []
    assert any(n.kind == "delivery_failed" for n in _notifications())
    assert "s3cret" not in _everything_stored()


def test_a_cut_off_email_is_not_repeated_or_called_sent(env, monkeypatch):
    from workforce import delivery
    cfg = _email_cfg(env, monkeypatch)
    _brief(cfg)

    class DropsMidSend(FakeSMTP):
        def send_message(self, msg):
            raise smtplib.SMTPServerDisconnected("connection lost")

    monkeypatch.setattr(smtplib, "SMTP", DropsMidSend)
    delivery.deliver_pending(cfg)
    assert _rows()[0].status == "UNCONFIRMED" and _events("DELIVERY_UNCONFIRMED") and _events("BRIEF_DELIVERED") == []
    _due_now()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    assert delivery.deliver_pending(cfg) == 0 and FakeSMTP.sent == []


def test_a_mail_server_that_cannot_be_reached_is_retried(env, monkeypatch):
    from workforce import delivery
    cfg = _email_cfg(env, monkeypatch)
    _brief(cfg)

    class Down:
        def __init__(self, host, port, timeout):
            raise OSError("connection refused")

    monkeypatch.setattr(smtplib, "SMTP", Down)
    delivery.deliver_pending(cfg)
    [row] = _rows()
    assert row.status == "PENDING" and row.attempts == 1 and row.next_attempt_at is not None and _events("DELIVERY_RETRY")
    _due_now()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    assert delivery.deliver_pending(cfg) == 1 and _rows()[0].status == "SENT" and len(FakeSMTP.sent) == 1


# ---------------------------------------------------------------- WhatsApp

def test_whatsapp_uses_an_approved_template_with_a_short_top_three(env, monkeypatch):
    from workforce import delivery
    cfg = _whatsapp_cfg(env, monkeypatch)
    long_fact = "Stock covers 2 days\nand\tthe    next batch is blocked " + "because of fabric " * 60
    _brief(cfg, findings=[("sales_ai", "Other high item", "Fact m.", "HIGH"), ("inventory_ai", "Critical item", long_fact, "CRITICAL"),
                          ("procurement_ai", "High item", "Fact h.", "HIGH"), ("finance_ai", "Low item", "Fact l.", "LOW")])
    http = FakeHttp(wa_ok)
    monkeypatch.setattr(urllib.request, "urlopen", http)
    assert delivery.deliver_pending(cfg) == 1

    [call] = http.calls
    assert call["url"] == "https://graph.facebook.com/v25.0/1234567/messages" and call["method"] == "POST"
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
    body = call["body"]
    assert body["messaging_product"] == "whatsapp" and body["type"] == "template" and body["to"] == "919876543210"
    assert body["template"]["name"] == "founder_brief" and body["template"]["language"] == {"code": "en_US"}
    [component] = body["template"]["components"]
    assert component["type"] == "body"
    texts = [p["text"] for p in component["parameters"]]
    assert all(p["type"] == "text" for p in component["parameters"]) and len(texts) == 5
    assert "daily brief" in texts[0] and texts[4].startswith("https://app.homemonde.example/#/reports/RPT-D-")
    # the most urgent three, not the whole report, in the order of urgency
    assert texts[1].startswith("Critical item") and {texts[2][:9], texts[3][:9]} == {"High item", "Other hig"}
    assert "Low item" not in json.dumps(body)
    # Cloud API limits: no line breaks, tabs or long runs of spaces; a body of at most 1024 with the template's own text
    assert all(t and "\n" not in t and "\t" not in t and "    " not in t for t in texts)
    assert sum(len(t) for t in texts) <= 800 and texts[1].endswith("…")

    [row] = _rows()
    assert row.status == "SENT" and row.external_ref == "wamid.ABC" and row.recipient == "+91******3210"
    assert delivery.deliver_pending(cfg) == 0 and len(http.calls) == 1


def test_whatsapp_fills_missing_top_lines_because_a_template_needs_every_parameter(env, monkeypatch):
    from workforce import delivery
    from workforce.tenancy import DeliveryChannel, DeliveryConfig, WhatsAppConfig, WhatsAppTemplate
    monkeypatch.setenv("WA_TOKEN", TOKEN)
    ch = DeliveryChannel(kind="whatsapp", to=[PHONE], whatsapp=WhatsAppConfig(phone_number_id="1", token="${WA_TOKEN}", api_version="v22.0", template=WhatsAppTemplate(
        name="brief", body=["overview", "top1", "top2", "top3"], link_button=True)))
    cfg = env.cfg.model_copy(update={"delivery": DeliveryConfig(channels=[ch])})
    rid = _brief(cfg, findings=[("inventory_ai", "Only item", "One fact.")])
    http = FakeHttp(wa_ok)
    monkeypatch.setattr(urllib.request, "urlopen", http)
    delivery.deliver_pending(cfg)
    assert "/v22.0/1/messages" in http.calls[0]["url"]
    body, button = http.calls[0]["body"]["template"]["components"]
    texts = [p["text"] for p in body["parameters"]]
    assert "1 need attention" in texts[0] and texts[1].startswith("Only item") and all(texts)
    assert button == {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": rid}]}


def test_phone_numbers_are_masked_in_rows_events_notifications_and_logs(env, monkeypatch, caplog):
    from workforce import delivery
    cfg = _whatsapp_cfg(env, monkeypatch)
    _brief(cfg)
    # the service echoes the number and the token in its error, as real APIs may
    error = json.dumps({"error": {"code": 131026, "message": f"Message to {PHONE} (+91 98765 43210) undeliverable with {TOKEN}"}}).encode()
    http = FakeHttp(lambda call: http_error(call["url"], 500, error))
    monkeypatch.setattr(urllib.request, "urlopen", http)
    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            delivery.deliver_pending(cfg)
            _due_now()
    [row] = _rows()
    assert row.status == "FAILED" and row.recipient == "+91******3210" and "131026" in row.last_error
    assert "+91******3210" in _everything_stored()
    for text in (_everything_stored(), caplog.text):
        assert RAW_DIGITS not in text and "98765 43210" not in text and PHONE not in text
        assert TOKEN not in text


def test_failures_retry_with_backoff_a_bounded_number_of_times_then_surface(env, monkeypatch):
    from workforce import db, delivery
    from workforce.db import utcnow
    from workforce.models import Delivery
    cfg = _whatsapp_cfg(env, monkeypatch)
    _brief(cfg)
    http = FakeHttp(lambda call: http_error(call["url"], 503))
    monkeypatch.setattr(urllib.request, "urlopen", http)

    assert delivery.deliver_pending(cfg) == 1
    [row] = _rows()
    assert row.status == "PENDING" and row.attempts == 1 and "HTTP 503" in row.last_error
    assert timedelta(seconds=50) < row.next_attempt_at - utcnow() < timedelta(seconds=70)
    assert delivery.deliver_pending(cfg) == 0 and len(http.calls) == 1  # waits out the backoff

    _due_now()
    delivery.deliver_pending(cfg)
    [row] = _rows()
    assert row.attempts == 2 and timedelta(minutes=4) < row.next_attempt_at - utcnow() < timedelta(minutes=6)
    assert _notifications() == []  # a retry is an event, not an interruption
    assert len(_events("DELIVERY_RETRY")) == 2

    _due_now()
    delivery.deliver_pending(cfg)
    [row] = _rows()
    assert row.status == "FAILED" and row.attempts == 3 and row.sent_at is None and row.next_attempt_at is None
    assert len(_events("DELIVERY_FAILED")) == 1 and _events("BRIEF_DELIVERED") == []
    [n] = _notifications()
    assert n.kind == "delivery_failed" and n.severity == "HIGH" and "+91******3210" in n.text

    with db.session() as s:
        assert s.execute(select(Delivery).where(Delivery.status == "SENT")).first() is None
    delivery.deliver_pending(cfg)
    assert len(http.calls) == 3  # bounded: it stops


def test_a_rejected_request_is_not_retried(env, monkeypatch):
    from workforce import delivery
    cfg = _whatsapp_cfg(env, monkeypatch)
    _brief(cfg)
    error = json.dumps({"error": {"code": 132001, "message": "Template name does not exist"}}).encode()
    http = FakeHttp(lambda call: http_error(call["url"], 400, error))
    monkeypatch.setattr(urllib.request, "urlopen", http)
    delivery.deliver_pending(cfg)
    [row] = _rows()
    assert row.status == "FAILED" and row.attempts == 1 and "132001" in row.last_error and "Template name" in row.last_error
    _due_now()
    delivery.deliver_pending(cfg)
    assert len(http.calls) == 1


def test_rate_limits_are_retried(env, monkeypatch):
    from workforce import delivery
    cfg = _whatsapp_cfg(env, monkeypatch)
    _brief(cfg)
    answers = [http_error("u", 429), {"messages": [{"id": "wamid.LATER"}]}]
    monkeypatch.setattr(urllib.request, "urlopen", FakeHttp(lambda call: answers.pop(0)))
    delivery.deliver_pending(cfg)
    assert _rows()[0].status == "PENDING"
    _due_now()
    delivery.deliver_pending(cfg)
    assert _rows()[0].status == "SENT" and _rows()[0].external_ref == "wamid.LATER"


@pytest.mark.parametrize("answer", [TimeoutError("timed out"), {"messages": []}, {}])
def test_no_clear_answer_from_whatsapp_is_neither_sent_nor_repeated(env, monkeypatch, answer):
    from workforce import delivery
    cfg = _whatsapp_cfg(env, monkeypatch)
    _brief(cfg)
    http = FakeHttp(lambda call: answer)
    monkeypatch.setattr(urllib.request, "urlopen", http)
    delivery.deliver_pending(cfg)
    [row] = _rows()
    assert row.status == "UNCONFIRMED" and row.sent_at is None and _events("BRIEF_DELIVERED") == []
    assert _events("DELIVERY_UNCONFIRMED") and any(n.kind == "delivery_failed" for n in _notifications())
    _due_now()
    delivery.deliver_pending(cfg)
    assert len(http.calls) == 1


def test_whatsapp_that_never_connected_is_retried(env, monkeypatch):
    from workforce import delivery
    cfg = _whatsapp_cfg(env, monkeypatch)
    _brief(cfg)
    monkeypatch.setattr(urllib.request, "urlopen", FakeHttp(lambda call: urllib.error.URLError(ConnectionRefusedError("refused"))))
    delivery.deliver_pending(cfg)
    assert _rows()[0].status == "PENDING" and "unreachable" in _rows()[0].last_error


def test_a_crash_during_a_send_does_not_send_again_after_restart(env, monkeypatch):
    from workforce import db, delivery
    from workforce.db import utcnow
    from workforce.models import Delivery
    cfg = _whatsapp_cfg(env, monkeypatch)
    _brief(cfg)
    http = FakeHttp(wa_ok)
    monkeypatch.setattr(urllib.request, "urlopen", http)
    with db.session() as s:
        delivery.enqueue(s, cfg)
    with db.session() as s:  # the process died between claiming the send and recording the answer
        row = s.execute(select(Delivery)).scalar_one()
        row.status, row.attempts, row.attempted_at = "SENDING", 1, utcnow()
    assert delivery.deliver_pending(cfg) == 0 and http.calls == []  # may still be in flight: left alone
    with db.session() as s:
        s.execute(select(Delivery)).scalar_one().attempted_at = utcnow() - timedelta(minutes=11)
    assert delivery.deliver_pending(cfg) == 0 and http.calls == []
    [row] = _rows()
    assert row.status == "UNCONFIRMED" and _events("DELIVERY_UNCONFIRMED")


def test_a_missing_setting_is_a_visible_failure_not_silence(env, monkeypatch):
    from workforce import delivery
    cfg = _whatsapp_cfg(env, monkeypatch)
    monkeypatch.delenv("FOUNDER_PHONE")
    _brief(cfg)
    http = FakeHttp(wa_ok)
    monkeypatch.setattr(urllib.request, "urlopen", http)
    delivery.deliver_pending(cfg)
    [row] = _rows()
    assert row.status == "FAILED" and "FOUNDER_PHONE" in row.last_error and row.recipient == "${FOUNDER_PHONE}" and http.calls == []
    assert any(n.kind == "delivery_failed" for n in _notifications())


def test_a_removed_recipient_gets_nothing_and_it_is_recorded(env, monkeypatch):
    from workforce import db, delivery
    cfg = _whatsapp_cfg(env, monkeypatch)
    _brief(cfg)
    with db.session() as s:
        delivery.enqueue(s, cfg)
    monkeypatch.setenv("FOUNDER_PHONE", "+919000000001")
    http = FakeHttp(wa_ok)
    monkeypatch.setattr(urllib.request, "urlopen", http)
    delivery._send_one(cfg, _rows()[0].id)
    assert _rows()[0].status == "FAILED" and "no longer configured" in _rows()[0].last_error and http.calls == []


# ---------------------------------------------------------------- webhook and what may leave the app

def test_webhook_delivery_is_signed_and_repeats_are_recognisable(env, monkeypatch):
    import hashlib
    import hmac

    from workforce import delivery
    from workforce.tenancy import DeliveryChannel, DeliveryConfig
    monkeypatch.setenv("HOOK_SECRET", "hook-secret")
    monkeypatch.setenv("HOOK_URL", "https://hooks.example.com/services/T0K3N/abc")
    ch = DeliveryChannel(kind="webhook", to=["${HOOK_URL}"], secret="${HOOK_SECRET}")
    cfg = env.cfg.model_copy(update={"delivery": DeliveryConfig(channels=[ch])})
    _brief(cfg)
    answers = [http_error("u", 500), TimeoutError("timed out"), {"reference": "R-9"}]
    http = FakeHttp(lambda call: answers.pop(0))
    monkeypatch.setattr(urllib.request, "urlopen", http)
    for _ in range(3):
        delivery.deliver_pending(cfg)
        _due_now()
    assert len(http.calls) == 3
    first, last = http.calls[0], http.calls[-1]
    assert first["headers"]["Idempotency-key"] == last["headers"]["Idempotency-key"]
    assert last["headers"]["X-workforce-signature"] == "sha256=" + hmac.new(b"hook-secret", last["raw"], hashlib.sha256).hexdigest()
    assert last["body"]["sections"][0]["items"][0]["text"].startswith("HM-204 will run out")
    [row] = _rows()
    assert row.status == "SENT" and row.external_ref == "R-9" and row.recipient == "https://hooks.example.com"
    assert "T0K3N" not in _everything_stored()


def test_what_a_sensitive_employee_found_stays_in_the_app_unless_asked(env, monkeypatch):
    from workforce import delivery
    cfg = _email_cfg(env, monkeypatch)
    _brief(cfg, findings=[("hr_ai", "Absence in the dyeing unit doubled", "Absence is 18%."), ("sales_ai", "Sales rose", "Sales rose 4%.")])
    delivery.deliver_pending(cfg)
    plain = FakeSMTP.sent[0].get_body(("plain",)).get_content()
    assert "Absence" not in plain and "Sales rose" in plain and "1 items are only shown in the app" in plain

    cfg2 = _email_cfg(env, monkeypatch, include_sensitive=True, id="everything")
    delivery.deliver_pending(cfg2)
    assert "Absence in the dyeing unit" in FakeSMTP.sent[0].get_body(("plain",)).get_content()


def test_without_a_public_url_the_brief_still_goes_without_links(env, monkeypatch):
    from workforce import delivery
    cfg = _email_cfg(env, monkeypatch)
    cfg = cfg.model_copy(update={"delivery": cfg.delivery.model_copy(update={"public_url": None})})
    _brief(cfg)
    delivery.deliver_pending(cfg)
    assert "http" not in FakeSMTP.sent[0].get_body(("plain",)).get_content()


def test_public_url_can_come_from_the_setting(env, monkeypatch):
    from workforce import delivery, settings
    monkeypatch.setenv("WORKFORCE_PUBLIC_URL", "https://ops.homemonde.example/")
    settings.get_settings.cache_clear()
    cfg = _email_cfg(env, monkeypatch)
    cfg = cfg.model_copy(update={"delivery": cfg.delivery.model_copy(update={"public_url": None})})
    _brief(cfg)
    delivery.deliver_pending(cfg)
    assert "https://ops.homemonde.example/#/task/INV-" in FakeSMTP.sent[0].get_body(("plain",)).get_content()


def test_an_old_brief_is_reported_not_sent_late(env, monkeypatch):
    from workforce import db, delivery
    from workforce.db import utcnow
    from workforce.models import Report
    cfg = _email_cfg(env, monkeypatch)
    rid = _brief(cfg)
    with db.session() as s:
        delivery.enqueue(s, cfg)
    with db.session() as s:
        s.get(Report, ("homemonde", rid)).created_at = utcnow() - timedelta(days=3)
    delivery.deliver_pending(cfg)
    assert FakeSMTP.sent == [] and _rows()[0].status == "FAILED" and "too old" in _rows()[0].last_error


# ---------------------------------------------------------------- configuration

def test_pack_validation_keeps_secrets_out_and_channels_distinct(env):
    from workforce.tenancy import DeliveryChannel, DeliveryConfig, EmailConfig, WhatsAppConfig, WhatsAppTemplate
    template = WhatsAppTemplate(name="brief")
    with pytest.raises(ValidationError, match="must come from the environment"):
        WhatsAppConfig(phone_number_id="1", token="plain-token", template=template)
    with pytest.raises(ValidationError, match="needs whatsapp settings"):
        DeliveryChannel(kind="whatsapp", to=[PHONE])
    with pytest.raises(ValidationError, match="international number") as e:
        DeliveryChannel(kind="whatsapp", to=["98765"], whatsapp=WhatsAppConfig(phone_number_id="1", token="${T}", template=template))
    assert "98765" not in str(e.value).split("input_value")[0]
    email = EmailConfig(smtp_url="${S}", sender="a@b.in")
    with pytest.raises(ValidationError, match="not an email"):
        DeliveryChannel(kind="email", to=["nobody"], email=email)
    one = DeliveryChannel(kind="email", to=["a@b.in"], email=email)
    with pytest.raises(ValidationError, match="distinct ids"):
        DeliveryConfig(channels=[one, one])
    DeliveryConfig(channels=[one, one.model_copy(update={"id": "second"})])


def test_the_real_pack_still_loads_and_delivers_nothing_by_default(env):
    from workforce import delivery
    assert env.cfg.delivery.channels == [] and env.cfg.clickup is None
    _brief(env.cfg)
    assert delivery.deliver_pending(env.cfg) == 0 and _rows() == []


# ---------------------------------------------------------------- API and worker

def test_owners_see_where_a_brief_went_and_can_resend_managers_cannot(env, client, monkeypatch):
    from test_workforce import _login
    from workforce import delivery
    cfg = _whatsapp_cfg(env, monkeypatch)
    rid = _brief(cfg)
    monkeypatch.setattr(urllib.request, "urlopen", FakeHttp(lambda call: http_error(call["url"], 400)))
    delivery.deliver_pending(cfg)

    csrf = _login(client, "sales.head@homemonde.in")
    assert "deliveries" not in client.get(f"/api/reports/{rid}").json()
    row_id = _rows()[0].id
    assert client.post(f"/api/deliveries/{row_id}/resend", headers={"X-CSRF-Token": csrf}).status_code == 403
    client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})

    csrf = _login(client, "founder@homemonde.in")
    r = client.get(f"/api/reports/{rid}")
    assert r.status_code == 200 and "sections" in r.json()
    [d] = r.json()["deliveries"]
    assert d["recipient"] == "+91******3210" and d["status"] == "FAILED" and d["kind"] == "whatsapp" and RAW_DIGITS not in r.text
    assert client.post(f"/api/deliveries/{row_id}/resend", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.post(f"/api/deliveries/{row_id}/resend", headers={"X-CSRF-Token": csrf}).status_code == 409
    assert client.post("/api/deliveries/99999/resend", headers={"X-CSRF-Token": csrf}).status_code == 404
    assert _rows()[0].status == "PENDING" and _events("DELIVERY_RESEND")

    monkeypatch.setattr(urllib.request, "urlopen", FakeHttp(wa_ok))
    delivery.deliver_pending(cfg)
    assert _rows()[0].status == "SENT"


def test_a_broken_outside_service_does_not_stop_the_workers_other_duties(env, caplog):
    from sqlalchemy.exc import OperationalError

    from workforce.worker import Worker

    def boom(cfg):
        raise RuntimeError("the service fell over")

    Worker._isolated("homemonde", boom, env.cfg)
    assert "failed; retrying next loop" in caplog.text

    def db_down(cfg):
        raise OperationalError("select 1", {}, Exception("db down"))

    with pytest.raises(OperationalError):  # the main loop knows how to wait for the database
        Worker._isolated("homemonde", db_down, env.cfg)


def test_audit_chain_stays_valid_through_delivery(env, monkeypatch):
    from workforce import db, delivery, events
    cfg = _whatsapp_cfg(env, monkeypatch)
    _brief(cfg)
    monkeypatch.setattr(urllib.request, "urlopen", FakeHttp(wa_ok))
    delivery.deliver_pending(cfg)
    with db.session() as s:
        assert events.verify_chain(s, "homemonde") == (True, None)
