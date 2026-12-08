"""Getting the founder's brief out of the app: email, WhatsApp Cloud API and signed webhooks.

Each (report, channel, recipient) has one row, created before anything is sent, and each send is claimed in its own
committed transaction first. A restart therefore never repeats a sent brief. Failures retry with backoff a bounded
number of times, then raise an event and a notification; a brief is only marked SENT once the service accepted it.
If a send is cut off so that nobody can know whether it went out, the row says UNCONFIRMED and a person decides.

Phone numbers and addresses are personal data: only the configuration holds them. Rows, events, notifications and
logs carry the masked form, and the uniqueness key is an HMAC."""
import hashlib
import hmac
import html
import json
import logging
import re
import time
import urllib.parse
from datetime import datetime, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from . import db as dbm
from . import events, notify
from .db import utcnow
from .models import Delivery, Report, User
from .outbound import OutboundError, app_url, request_json, retry_delay_seconds, scrub, send_mail
from .settings import get_settings
from .tenancy import DeliveryChannel, TenantConfig, resolve_env

log = logging.getLogger(__name__)
BATCH = 20
BUDGET_SECONDS = 120  # a slow service delays the worker's loop by at most about this much each pass
STUCK_AFTER = timedelta(minutes=10)
ENQUEUE_WITHIN = timedelta(days=1)  # a channel added today gets today's brief, not the whole archive
TOO_OLD = timedelta(days=2)  # after an outage a brief this old is reported as not sent rather than sent late
TOP_ORDER = ("attention", "waiting", "data", "good", "decided", "other", "workforce")
PRIORITY_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
# Cloud API limits: a template body is at most 1024 characters including its fixed text; a parameter has no line
# breaks, tabs or runs of more than four spaces, and may not be empty.
WHATSAPP_BODY_BUDGET = 800
WHATSAPP_EMPTY = "Nothing further"
_ENV_NAME = re.compile(r"\$\{([A-Z0-9_]+)")
REPEAT_IS_SAFE = {"webhook"}  # receivers get the same Idempotency-Key on every attempt


# ---------------------------------------------------------------- recipients

def mask_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    return f"+{digits[:2]}{'*' * (len(digits) - 6)}{digits[-4:]}" if len(digits) >= 8 else "***"


def mask_email(value: str) -> str:
    local, _, domain = value.partition("@")
    return f"{local[:2]}***@{domain}" if domain else "***"


def _mask_url(value: str) -> str:
    """Host only: webhook paths and queries often carry tokens."""
    try:
        u = urllib.parse.urlsplit(value)
        return f"{u.scheme}://{u.hostname}" if u.hostname else "***"
    except ValueError:
        return "***"


def _mask(kind: str, value: str) -> str:
    return {"whatsapp": mask_phone, "email": mask_email, "webhook": _mask_url}[kind](value)


def _key(cfg: TenantConfig, value: str) -> str:
    """Recognises a recipient again without storing them. Keyed with the deployment's secret when it has one, so a
    leaked table cannot be reversed by trying every phone number."""
    secret = get_settings().secret_key or f"workforce:{cfg.id}"
    return hmac.new(secret.encode(), f"{cfg.id}:{value}".encode(), hashlib.sha256).hexdigest()


def _recipients(cfg: TenantConfig, channel: DeliveryChannel) -> list[dict]:
    """Each configured recipient: the real value, or an error (never containing it) when it cannot be used."""
    out = []
    for raw in channel.to:
        try:
            real = resolve_env(raw).strip()
        except ValueError as e:  # keep a row for it, so the missing setting becomes a visible failure
            name = _ENV_NAME.search(raw)
            out.append({"key": _key(cfg, raw), "real": None, "masked": f"${{{name.group(1)}}}" if name else "***", "error": str(e)})
            continue
        if channel.kind == "whatsapp":
            real = re.sub(r"\D", "", real)
            bad = "" if re.fullmatch(r"[1-9]\d{7,14}", real) else "not a full international phone number"
        elif channel.kind == "email":
            real = real.lower()
            bad = "" if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", real) else "not an email address"
        else:
            bad = "" if real.startswith(("https://", "http://")) else "not an http(s) URL"
        out.append({"key": _key(cfg, real), "real": None if bad else real, "masked": _mask(channel.kind, real)[:254],
                    "error": f"the recipient is {bad}" if bad else ""})
    return out


# ---------------------------------------------------------------- what is said

def _lines(cfg: TenantConfig, report: Report, channel: DeliveryChannel) -> tuple[list[dict], int]:
    """Sections of verified lines this channel may carry, and how many were withheld. What a sensitive employee (HR)
    found stays in the app, where access is checked per person; a channel's recipients and its carrier are not."""
    sections, withheld = [], 0
    for sec in report.content.get("sections", []):
        items = []
        for i in sec.get("items", []):
            e = cfg.employees.get(i.get("employee") or "")
            if e and e.sensitive and not channel.include_sensitive:
                withheld += 1
            else:
                items.append(i)
        sections.append({**sec, "items": items})
    return sections, withheld


def _title(cfg: TenantConfig, report: Report) -> str:
    return f"{cfg.name} {report.kind} brief, {report.local_date.strftime('%d %b %Y')}"


def _summary(sections: list[dict]) -> str:
    """Counted here rather than taken from the report's overview, which the wording model may have written."""
    n = {s["key"]: len(s["items"]) for s in sections}
    return (f"{n.get('attention', 0)} need attention, {n.get('waiting', 0)} decisions waiting, "
            f"{n.get('good', 0)} good news, {n.get('other', 0)} other findings.")


def _top(sections: list[dict], count: int = 3) -> list[dict]:
    by_key = {s["key"]: s["items"] for s in sections}
    ranked = []
    for key in TOP_ORDER:
        ranked.extend(sorted(by_key.get(key, []), key=lambda i: PRIORITY_RANK.get(i.get("priority"), 9)))
    return ranked[:count]


def _item_link(cfg: TenantConfig, item: dict) -> str:
    return app_url(cfg, f"task/{urllib.parse.quote(item['work_id'], safe='')}") if item.get("work_id") else ""


def _brief_link(cfg: TenantConfig, report: Report) -> str:
    return app_url(cfg, f"reports/{urllib.parse.quote(report.id, safe='')}")


def build_email(cfg: TenantConfig, report: Report, channel: DeliveryChannel, key: str, to: str) -> EmailMessage:
    sections, withheld = _lines(cfg, report, channel)
    title, summary, brief = _title(cfg, report), _summary(sections), _brief_link(cfg, report)
    note = f"{withheld} items are only shown in the app." if withheld else ""
    plain, rich = [title, "", summary, *([note] if note else [])], []
    for sec in sections:
        if not sec["items"]:
            continue
        plain += ["", sec["title"]]
        rows = []
        for item in sec["items"]:
            line, link = item["verified"], _item_link(cfg, item)
            plain.append(f"- {line}" + (f" {link}" if link else ""))
            rows.append(f'<li style="margin:0 0 8px">{html.escape(line)}'
                        + (f' <a href="{html.escape(link, quote=True)}">Open</a>' if link else "") + "</li>")
        rich.append(f'<h3 style="margin:20px 0 8px;font-size:15px">{html.escape(sec["title"])}</h3>'
                    f'<ul style="margin:0;padding-left:20px">{"".join(rows)}</ul>')
    if brief:
        plain += ["", f"Full brief: {brief}"]
    msg = EmailMessage()
    e = channel.email
    msg["From"], msg["To"], msg["Subject"] = resolve_env(e.sender), to, title
    if e.reply_to:
        msg["Reply-To"] = resolve_env(e.reply_to)
    # The same delivery always carries the same id, so mail systems can recognise a repeat.
    msg["Message-ID"] = f"<{hashlib.sha256(key.encode()).hexdigest()[:32]}@workforce>"
    msg.set_content("\n".join(plain))
    msg.add_alternative(
        '<!doctype html><html><body style="font-family:Arial,sans-serif;font-size:14px;line-height:1.45;color:#1a1a1a;max-width:640px">'
        f'<h2 style="font-size:18px;margin:0 0 8px">{html.escape(title)}</h2><p style="margin:0 0 4px">{html.escape(summary)}</p>'
        + (f'<p style="margin:0;color:#555">{html.escape(note)}</p>' if note else "") + "".join(rich)
        + (f'<p style="margin:24px 0 0"><a href="{html.escape(brief, quote=True)}">Open the full brief</a></p>' if brief else "")
        + "</body></html>", subtype="html")
    return msg


def _clean_param(text, limit: int) -> str:
    t = re.sub(r"\s+", " ", str(text)).strip()
    if len(t) > limit:
        t = t[:limit - 1].rstrip() + "…"
    return t or WHATSAPP_EMPTY


def build_whatsapp(cfg: TenantConfig, report: Report, channel: DeliveryChannel, to: str) -> dict:
    """A template message, since only approved templates reach someone who has not written in during the last 24 hours."""
    t = channel.whatsapp.template
    sections, _ = _lines(cfg, report, channel)
    top = _top(sections)
    link = _brief_link(cfg, report) or "Open the Workforce app"
    values = {"title": _title(cfg, report), "overview": _summary(sections),
              **{f"top{i + 1}": (top[i]["verified"] if i < len(top) else WHATSAPP_EMPTY) for i in range(3)}}
    # The link is never cut; the other parameters share what is left of the budget.
    others = [p for p in t.body if p != "link"]
    room = WHATSAPP_BODY_BUDGET - (len(link) if "link" in t.body else 0)
    limit = max(20, room // len(others)) if others else WHATSAPP_BODY_BUDGET
    params = [link if p == "link" else _clean_param(values[p], limit) for p in t.body]
    components = [{"type": "body", "parameters": [{"type": "text", "text": v} for v in params]}] if params else []
    if t.link_button:  # the template's button URL ends in {{1}}, e.g. https://app.example.com/#/reports/{{1}}
        components.append({"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": report.id}]})
    return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "template",
            "template": {"name": t.name, "language": {"code": t.language}, "components": components}}


def build_webhook(cfg: TenantConfig, report: Report, channel: DeliveryChannel, key: str) -> dict:
    sections, withheld = _lines(cfg, report, channel)
    return {"tenant": cfg.id, "report": report.id, "kind": report.kind, "date": report.local_date.isoformat(), "title": _title(cfg, report),
            "summary": _summary(sections), "idempotency_key": key, "withheld": withheld, "link": _brief_link(cfg, report),
            "sections": [{"key": s["key"], "title": s["title"],
                          "items": [{"text": i["verified"], "work_id": i.get("work_id"), "priority": i.get("priority"), "link": _item_link(cfg, i)}
                                    for i in s["items"]]} for s in sections if s["items"]]}


# ---------------------------------------------------------------- sending

def _idempotency_key(cfg: TenantConfig, row: Delivery) -> str:
    return f"{cfg.id}:{row.report_id}:{row.channel}:{row.recipient_key[:16]}"


def _send_email(cfg, report, channel, row, to) -> str:
    try:
        msg = build_email(cfg, report, channel, _idempotency_key(cfg, row), to)
    except ValueError as e:  # a missing setting or an address the message format refuses: the same next time
        raise OutboundError(f"the email could not be built ({type(e).__name__})", permanent=True) from None
    send_mail(channel.email.smtp_url, msg)
    return msg["Message-ID"]


def _send_whatsapp(cfg, report, channel, row, to) -> str:
    w = channel.whatsapp
    try:
        token, number_id = resolve_env(w.token), resolve_env(w.phone_number_id)
    except ValueError as e:  # names the missing variable only
        raise OutboundError(str(e), permanent=True) from None
    url = f"{w.api_url.rstrip('/')}/{w.api_version}/{urllib.parse.quote(number_id, safe='')}/messages"
    data = request_json("POST", url, headers={"Authorization": f"Bearer {token}"}, body=build_whatsapp(cfg, report, channel, to),
                        service="WhatsApp", secrets=(token, to))
    messages = data.get("messages")
    wamid = messages[0].get("id") if isinstance(messages, list) and messages and isinstance(messages[0], dict) else None
    if not wamid:  # it answered yes without saying what it accepted: not proof of sending, and not safe to repeat
        raise OutboundError("WhatsApp returned no message id", ambiguous=True)
    return str(wamid)[:200]


def _send_webhook(cfg, report, channel, row, to) -> str:
    key = _idempotency_key(cfg, row)
    raw = json.dumps(build_webhook(cfg, report, channel, key), sort_keys=True).encode()
    headers, secrets = {"Idempotency-Key": key}, (to,)
    if channel.secret:
        try:
            secret = resolve_env(channel.secret)
        except ValueError as e:
            raise OutboundError(str(e), permanent=True) from None
        secrets = (to, secret)
        headers["X-Workforce-Signature"] = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    data = request_json("POST", to, headers=headers, raw_body=raw, service="webhook", secrets=secrets)
    return str(data.get("reference") or f"accepted-{row.id}")[:200]


SENDERS = {"email": _send_email, "whatsapp": _send_whatsapp, "webhook": _send_webhook}


def _channel(cfg: TenantConfig, key: str) -> DeliveryChannel | None:
    return next((c for c in cfg.delivery.channels if c.key == key), None)


def enqueue(db: Session, cfg: TenantConfig) -> int:
    """Promise each recent brief to each recipient of each channel that wants it. Safe to repeat: one row per trio."""
    if not cfg.delivery.channels:
        return 0
    reports = db.execute(select(Report).where(Report.tenant_id == cfg.id, Report.created_at >= utcnow() - ENQUEUE_WITHIN)).scalars().all()
    if not reports:
        return 0
    have = {tuple(r) for r in db.execute(select(Delivery.report_id, Delivery.channel, Delivery.recipient_key).where(
        Delivery.tenant_id == cfg.id, Delivery.report_id.in_([r.id for r in reports])))}
    made = 0
    for report in reports:
        for channel in cfg.delivery.channels:
            if report.kind not in channel.reports:
                continue
            for r in _recipients(cfg, channel):
                if (report.id, channel.key, r["key"]) not in have:
                    have.add((report.id, channel.key, r["key"]))
                    db.add(Delivery(tenant_id=cfg.id, report_id=report.id, channel=channel.key, kind=channel.kind,
                                    recipient_key=r["key"], recipient=r["masked"], status="PENDING", attempts=0))
                    made += 1
    db.flush()
    return made


def _surface(db: Session, cfg: TenantConfig, row: Delivery, status: str, why: str) -> None:
    """A brief that did not go out, or may not have, is an event and a notification; never a silent stop."""
    row.status, row.last_error, row.next_attempt_at = status, why[:500], None
    where = f"Brief {row.report_id} on {row.channel} to {row.recipient}"
    if status == "UNCONFIRMED":
        type_, title = "DELIVERY_UNCONFIRMED", f"Brief not confirmed · {row.channel}"
        msg = f"{where} may or may not have gone out: {row.last_error}. Check with them, then resend it from the brief if needed."
    else:
        type_, title = "DELIVERY_FAILED", f"Brief not delivered · {row.channel}"
        msg = f"{where} did not go through after {row.attempts} attempts: {row.last_error}."
    events.emit(db, cfg.id, type_, msg, report=row.report_id, channel=row.channel, kind=row.kind, recipient=row.recipient, attempts=row.attempts)
    notify.send(db, cfg, kind="delivery_failed", severity="HIGH", title=title, verified=msg)


def _recover_stuck(db: Session, cfg: TenantConfig) -> int:
    """A send that was claimed but never finished (crash, restart). It may have gone out, so it is not repeated."""
    stuck = db.execute(select(Delivery).where(Delivery.tenant_id == cfg.id, Delivery.status == "SENDING",
                                              Delivery.attempted_at < utcnow() - STUCK_AFTER)).scalars().all()
    for row in stuck:
        if row.kind in REPEAT_IS_SAFE and row.attempts < cfg.delivery.max_attempts:
            row.status, row.next_attempt_at = "PENDING", None
        else:
            _surface(db, cfg, row, "UNCONFIRMED", "the send was cut off before an answer came back")
    return len(stuck)


def _send_one(cfg: TenantConfig, row_id: int) -> bool:
    """One delivery from claim to result. Returns whether it attempted a send."""
    with dbm.session() as s:
        row = s.get(Delivery, row_id)
        if row is None or row.status != "PENDING":
            return False
        channel = _channel(cfg, row.channel)
        if channel is None or channel.kind != row.kind:
            _surface(s, cfg, row, "FAILED", "this channel is no longer configured")
            return False
        if channel.hour is not None and datetime.now(ZoneInfo(cfg.timezone)).hour < channel.hour:
            return False
        report = s.get(Report, (cfg.id, row.report_id))
        if report is None or utcnow() - report.created_at > TOO_OLD:
            _surface(s, cfg, row, "FAILED", "the brief is too old to send now")
            return False
        recipient = next((r for r in _recipients(cfg, channel) if r["key"] == row.recipient_key), None)
        if recipient is None:
            _surface(s, cfg, row, "FAILED", "this recipient is no longer configured")
            return False
        if recipient["real"] is None:
            _surface(s, cfg, row, "FAILED", recipient["error"])
            return False
        claimed = s.execute(update(Delivery).where(Delivery.id == row_id, Delivery.status == "PENDING").values(
            status="SENDING", attempts=Delivery.attempts + 1, attempted_at=utcnow())).rowcount
        if claimed != 1:
            return False
        s.commit()  # on record before anything leaves
        s.refresh(row)
        s.commit()  # and nothing is held during the call
        try:
            ref, failure = SENDERS[row.kind](cfg, report, channel, row, recipient["real"]), None
        except OutboundError as e:
            ref, failure = "", e
        except Exception as e:  # unexpected: its text could hold anything, so only its type is kept
            log.warning("tenant %s: delivery %s failed unexpectedly: %s", cfg.id, row_id, type(e).__name__)
            ref, failure = "", OutboundError(f"internal error ({type(e).__name__})", ambiguous=True)
        if failure is None:
            row.status, row.sent_at, row.external_ref, row.last_error, row.next_attempt_at = "SENT", utcnow(), ref, "", None
            events.emit(s, cfg.id, "BRIEF_DELIVERED", f"Brief {row.report_id} accepted for delivery on {row.channel} to {row.recipient}",
                        report=row.report_id, channel=row.channel, kind=row.kind, recipient=row.recipient, ref=ref[:100])
            log.info("tenant %s: brief %s sent on %s to %s", cfg.id, row.report_id, row.channel, row.recipient)
            return True
        why = scrub(failure, (recipient["real"],))
        log.warning("tenant %s: brief %s on %s to %s failed (attempt %d): %s", cfg.id, row.report_id, row.channel, row.recipient, row.attempts, why)
        if failure.ambiguous and row.kind not in REPEAT_IS_SAFE:
            _surface(s, cfg, row, "UNCONFIRMED", why)
        elif failure.permanent or row.attempts >= cfg.delivery.max_attempts:
            _surface(s, cfg, row, "FAILED", why)
        else:
            row.status, row.last_error = "PENDING", why
            row.next_attempt_at = utcnow() + timedelta(seconds=retry_delay_seconds(row.attempts))
            events.emit(s, cfg.id, "DELIVERY_RETRY", f"Brief {row.report_id} on {row.channel} to {row.recipient} failed (attempt {row.attempts} of "
                        f"{cfg.delivery.max_attempts}): {why}. It will be tried again.",
                        report=row.report_id, channel=row.channel, kind=row.kind, recipient=row.recipient, attempts=row.attempts)
        return True


def deliver_pending(cfg: TenantConfig) -> int:
    """Called on every worker loop; quiet unless something is due. Each send is its own transaction."""
    with dbm.session() as s:
        enqueue(s, cfg)
    with dbm.session() as s:
        _recover_stuck(s, cfg)
    with dbm.session() as s:
        ids = s.execute(select(Delivery.id).where(Delivery.tenant_id == cfg.id, Delivery.status == "PENDING",
                                                  or_(Delivery.next_attempt_at.is_(None), Delivery.next_attempt_at <= utcnow()))
                        .order_by(Delivery.id).limit(BATCH)).scalars().all()
    started, attempted = time.monotonic(), 0
    for row_id in ids:
        if time.monotonic() - started > BUDGET_SECONDS:
            break
        attempted += _send_one(cfg, row_id)
    return attempted


def resend(db: Session, cfg: TenantConfig, delivery_id: int, user: User) -> Delivery:
    """A person looked into a failed or unconfirmed delivery and wants it sent again."""
    events.lock_tenant(db, cfg.id)
    row = db.execute(select(Delivery).where(Delivery.id == delivery_id, Delivery.tenant_id == cfg.id).with_for_update()).scalar_one_or_none()
    if row is None:
        raise LookupError("delivery not found")
    if row.status not in ("FAILED", "UNCONFIRMED"):
        raise ValueError(f"this delivery is {row.status.lower()}, so there is nothing to resend")
    row.status, row.attempts, row.next_attempt_at = "PENDING", 0, None
    events.emit(db, cfg.id, "DELIVERY_RESEND", f"{user.name} asked to resend brief {row.report_id} on {row.channel} to {row.recipient}",
                actor=f"user:{user.id}", report=row.report_id, channel=row.channel, recipient=row.recipient, by=user.name)
    return row


def for_report(db: Session, cfg: TenantConfig, report_id: str) -> list[dict]:
    rows = db.execute(select(Delivery).where(Delivery.tenant_id == cfg.id, Delivery.report_id == report_id).order_by(Delivery.id)).scalars()
    return [{"id": r.id, "channel": r.channel, "kind": r.kind, "recipient": r.recipient, "status": r.status, "attempts": r.attempts,
             "error": r.last_error, "sent_at": r.sent_at.isoformat() + "Z" if r.sent_at else None} for r in rows]
