"""Outbound calls for brief delivery and ClickUp: standard library only, and errors that are safe to store.

An error's message can end up in events, notifications and logs, so it carries the status and the service's own short
error, never the request, its headers or the raw response body, and phone-like numbers and secrets are removed.

An error is `ambiguous` when the request went out but no answer came back (a timeout while waiting, a dropped
connection). The other side may have acted on it, so a caller that must not repeat itself may not simply retry."""
import http.client
import json
import re
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

from .settings import get_settings
from .tenancy import TenantConfig, resolve_env

TIMEOUT = 20
_PHONE_LIKE = re.compile(r"(?<!\d)(?<!HTTP )\+?\d[\d\s().-]{6,}\d")  # not an "HTTP 400 (132001" status and error code
_RETRY_DELAYS = (60, 300, 900, 3600, 10800)  # seconds after the 1st, 2nd, ... failed attempt


class OutboundError(Exception):
    """permanent: repeating the same request cannot help (bad credentials, a rejected template, an unknown list)."""

    def __init__(self, message: str, *, permanent: bool = False, ambiguous: bool = False, status: int | None = None):
        super().__init__(message)
        self.permanent, self.ambiguous, self.status = permanent, ambiguous, status


def scrub(text, secrets: tuple[str, ...] = ()) -> str:
    """Make text safe to store: no secrets, no phone numbers, bounded length."""
    out = str(text)
    for s in secrets:
        if s:
            out = out.replace(s, "[secret]")
    return _PHONE_LIKE.sub("[number]", out)[:500]


def retry_delay_seconds(attempts: int) -> int:
    return _RETRY_DELAYS[min(max(attempts, 1), len(_RETRY_DELAYS)) - 1]


def app_url(cfg: TenantConfig, fragment: str) -> str:
    """A link into the app, or "" when the deployment has not said where it lives."""
    base = cfg.delivery.public_url or get_settings().public_url
    try:
        base = resolve_env(base).strip().rstrip("/")
    except ValueError:
        return ""
    return f"{base}/#/{fragment}" if base.startswith(("https://", "http://")) else ""


def _service_error(raw: bytes) -> str:
    """The service's own short error, when it sent one in a shape we know (Graph API or ClickUp)."""
    try:
        data = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    err = data.get("error")
    if isinstance(err, dict):
        return " ".join(str(err[k]) for k in ("code", "message") if err.get(k) is not None)
    return " ".join(str(data[k]) for k in ("ECODE", "err") if data.get(k))


def request_json(method: str, url: str, *, headers: dict | None = None, body: dict | None = None, raw_body: bytes | None = None,
                 service: str = "service", secrets: tuple[str, ...] = ()) -> dict:
    """Send one request and return its JSON object (empty if the answer is not one). Raises OutboundError."""
    data = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={**({"Content-Type": "application/json"} if data is not None else {}), **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310 - URLs come from the tenant pack
            payload = resp.read(1_048_576)
    except urllib.error.HTTPError as e:
        try:
            detail = _service_error(e.read(65536))
        except (OSError, http.client.HTTPException):
            detail = ""
        msg = f"{service} returned HTTP {e.code}" + (f" ({detail})" if detail else "")
        # 408, 425 and 429 mean try later; 5xx is the service's own trouble. Any other 4xx will fail the same way next time.
        permanent = 400 <= e.code < 500 and e.code not in (408, 425, 429)
        raise OutboundError(scrub(msg, secrets), permanent=permanent, status=e.code) from None
    except urllib.error.URLError as e:  # never got as far as asking
        raise OutboundError(scrub(f"{service} unreachable ({type(e.reason).__name__})", secrets)) from None
    except (OSError, http.client.HTTPException) as e:  # asked, and no answer came back
        raise OutboundError(scrub(f"no answer from {service} ({type(e).__name__})", secrets), ambiguous=True) from None
    try:
        parsed = json.loads(payload or b"{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def send_mail(smtp_url: str, msg: EmailMessage) -> None:
    """Send one message. smtp_url is smtp://user:password@host:587 (STARTTLS) or smtps://...:465. Raises OutboundError,
    whose text never contains the server's account or password."""
    try:
        resolved = resolve_env(smtp_url)
    except ValueError as e:  # names the missing variable only
        raise OutboundError(str(e), permanent=True) from None
    try:
        url = urllib.parse.urlsplit(resolved)
        host, port = url.hostname, url.port
    except ValueError:
        url, host, port = None, None, None
    if url is None or url.scheme not in ("smtp", "smtps") or not host:
        raise OutboundError("mail server address must look like smtp://user:password@host:587", permanent=True)
    handing_over = False
    try:
        if url.scheme == "smtps":
            server = smtplib.SMTP_SSL(host, port or 465, timeout=TIMEOUT, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(host, port or 587, timeout=TIMEOUT)
        with server:
            if url.scheme == "smtp":
                server.starttls(context=ssl.create_default_context())
            if url.username:
                server.login(urllib.parse.unquote(url.username), urllib.parse.unquote(url.password or ""))
            handing_over = True
            refused = server.send_message(msg)
    except (smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused) as err:
        raise OutboundError(f"mail server did not accept the message ({type(err).__name__})", permanent=True) from None
    except smtplib.SMTPResponseException as err:  # an explicit refusal: nothing was accepted
        raise OutboundError(f"mail server did not accept the message ({type(err).__name__})", permanent=err.smtp_code >= 500) from None
    except (smtplib.SMTPException, OSError) as err:
        raise OutboundError(f"mail server did not accept the message ({type(err).__name__})", ambiguous=handing_over) from None
    if refused:
        raise OutboundError("the mail server refused the recipient", permanent=True)
