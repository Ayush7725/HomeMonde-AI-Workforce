"""Shared machinery for API presets: the HTTP seam, retries, throttling, the page cap, secret redaction, flattening.

Secrets rule: a credential is only ever sent in a header (or, where a vendor forces it, in a token-request URL that is
never archived). Everything that leaves this package -- exception messages, Page.url, Page.body and row values -- goes
through redaction, which removes every registered secret value (raw, URL-encoded, JSON-escaped), and query parameters
whose name says they carry a credential are blanked in every URL shown."""
from __future__ import annotations

import base64
import email.utils
import hashlib
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

USER_AGENT = "HomeMonde-AI-Workforce/1.0 (Language=Python)"
REDACTED = "REDACTED"
# Query parameters whose value is a credential whatever the vendor; blanked in every URL we show or archive.
SECRET_PARAMS = {"token", "access_token", "refresh_token", "password", "client_secret", "secret", "api_key", "apikey",
                 "key", "signature", "sig", "appsecret_proof", "x-amz-signature", "x-amz-credential",
                 "x-amz-security-token", "awsaccesskeyid", "code", "auth", "authorization"}
# Option keys whose value is a credential; registered for redaction before any request is made.
_SECRET_KEY = re.compile(r"(?i)token|secret|password|passwd|api_?key|signature|credential")
# Header names that carry a credential. Other header values are ordinary text unless the pack reads them from ${ENV}.
_SECRET_HEADER = re.compile(r"(?i)auth|token|key|secret|cookie|session|signature|credential|passw")


# ---------------------------------------------------------------- public contract types

@dataclass
class Page:
    """One raw HTTP response, archived by the caller as Bronze raw data."""
    url: str  # with any secret query params redacted
    status: int
    body: bytes
    received_at: datetime  # UTC, naive


class ConnectorError(Exception):
    """A failure whose message is safe to show users: no tokens, no URLs with secrets."""


class RetryableError(ConnectorError):
    """429/5xx/timeouts after retries were exhausted; the caller should simply try again next schedule."""


class AuthError(ConnectorError):
    """The source rejected the credentials (HTTP 401/403). Presets that mint tokens refresh once on this."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


class Http(Protocol):
    def request(self, method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, dict, bytes]: ...


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within the same host, so auth headers are never replayed to somebody else's server."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not same_host(newurl, req.full_url):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _headers(message) -> dict:
    """Response headers as a dict; a repeated header (several Link lines) is joined, as HTTP defines."""
    out: dict[str, str] = {}
    for k, v in (message.items() if message else ()):
        out[k] = f"{out[k]}, {v}" if k in out else v
    return out


class UrllibHttp:
    """Default transport: urllib with a timeout and a response size cap. HTTP error statuses are returned, not raised;
    network failures (timeouts, DNS, resets) raise OSError, which the client retries."""

    def __init__(self, timeout: float = 60.0, max_bytes: int = 512 * 1024 * 1024):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self._opener = urllib.request.build_opener(_SameHostRedirects())

    def request(self, method, url, headers, body):
        req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": USER_AGENT, **headers})
        try:
            resp = self._opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, _headers(e.headers), self._read(e)
        with resp:
            return resp.status, _headers(resp.headers), self._read(resp)

    def _read(self, fp) -> bytes:
        data = fp.read(self.max_bytes + 1)
        if len(data) > self.max_bytes:
            raise ConnectorError(f"response larger than {self.max_bytes // (1024 * 1024)} MB; refusing to load it")
        return data


# ---------------------------------------------------------------- client

@dataclass
class Response:
    status: int
    headers: dict  # lower-cased names
    body: bytes
    url: str

    def header(self, name: str, default=None):
        return self.headers.get(name.lower(), default)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Client:
    """One fetch's view of the network: retries, throttle, page cap, archive hook and redaction."""

    def __init__(self, preset: str, http: Http | None = None, on_page: Callable[[Page], None] | None = None,
                 sleep: Callable[[float], None] | None = None, now: Callable[[], datetime] | None = None, *,
                 max_attempts: int = 5, max_pages: int = 2000, min_interval: float = 0.0,
                 max_retry_wait: float = 300.0, backoff_base: float = 1.0):
        self.preset = preset
        self.http = http or UrllibHttp()
        self.on_page = on_page
        self.sleep = sleep or time.sleep
        self.now = now or utcnow
        self.max_attempts = max(1, int(max_attempts))
        self.max_pages = max(1, int(max_pages))
        self.min_interval = max(0.0, float(min_interval))
        self.max_retry_wait = float(max_retry_wait)
        self.backoff_base = float(backoff_base)
        self.pages = 0
        self._secrets: set[str] = set()
        self._secret_params = set(SECRET_PARAMS)
        self._patterns: tuple | None = None  # compiled (text, bytes) redaction patterns; rebuilt when a secret is added
        self._last_request: float | None = None

    # ---- secrets

    def secret(self, value):
        """Register a credential for redaction and return it unchanged."""
        if isinstance(value, str) and len(value) >= 4 and value not in self._secrets:
            self._secrets.add(value)
            self._patterns = None
        return value

    def secret_param(self, name: str):
        self._secret_params.add(name.lower())

    def register_options(self, options: Any, key: str = "", force: bool = False):
        """Register every credential-looking value in the source options (and everything under auth). Headers are
        handled by register_headers: treating every header value as secret would blank ordinary words out of the data."""
        if isinstance(options, dict):
            for k, v in options.items():
                if str(k).lower() == "headers" or (key.lower() == "auth" and str(k).lower() in ("type", "name", "username")):
                    continue  # these describe the credential, they are not it
                self.register_options(v, str(k), force or str(k).lower() == "auth" or bool(_SECRET_KEY.search(str(k))))
        elif isinstance(options, (list, tuple)):
            for v in options:
                self.register_options(v, key, force)
        elif isinstance(options, str) and (force or _SECRET_KEY.search(key)):
            self.secret(options)

    def register_headers(self, raw: dict | None, resolved: dict | None):
        """A header value is a secret when its name says so or when the pack reads it from the environment."""
        for name, value in (resolved or {}).items():
            if _SECRET_HEADER.search(str(name)) or "${" in str((raw or {}).get(name, "")):
                self.secret(str(value))

    def _compiled(self) -> tuple:
        if self._patterns is None:
            forms = set()
            for s in self._secrets:
                forms |= {s, urllib.parse.quote(s, safe=""), urllib.parse.quote_plus(s), urllib.parse.quote(s),
                          urllib.parse.quote_plus(s, safe=",:"), s.replace("/", "\\/")}
            ordered = sorted(forms, key=len, reverse=True)
            self._patterns = (re.compile("|".join(map(re.escape, ordered))),
                              re.compile(b"|".join(re.escape(f.encode()) for f in ordered))) if ordered else (None, None)
        return self._patterns

    def redact(self, text: str) -> str:
        pattern = self._compiled()[0]
        return pattern.sub("***", str(text)) if pattern else str(text)

    def clean(self, value):
        """A row value with any credential removed."""
        return self.redact(value) if isinstance(value, str) else value

    def scrub(self, body: bytes) -> bytes:
        """An archived body with any credential removed. Vendors echo them: Graph puts the token in paging.next."""
        pattern = self._compiled()[1]
        return pattern.sub(b"***", body) if pattern else body

    def safe_url(self, url: str) -> str:
        """The URL with credential query params blanked and any secret value removed."""
        parts = urllib.parse.urlsplit(url)
        if parts.query:
            q = [(k, REDACTED if k.lower() in self._secret_params else v)
                 for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)]
            parts = parts._replace(query=urllib.parse.urlencode(q, safe=",:"))
        return self.redact(urllib.parse.urlunsplit(parts._replace(fragment="")))

    def where(self, url: str) -> str:
        """Host and path only, for error messages."""
        p = urllib.parse.urlsplit(url)
        return self.redact(f"{p.netloc}{p.path}")

    # ---- requests

    def _throttle(self):
        if self.min_interval and self._last_request is not None:
            wait = self.min_interval - (time.monotonic() - self._last_request)
            if wait > 0:
                self.sleep(wait)
        self._last_request = time.monotonic()

    def _backoff(self, attempt: int, resp_headers: dict | None) -> float:
        ra = (resp_headers or {}).get("retry-after")
        if ra is not None:
            wait = _parse_retry_after(str(ra), self.now())
            if wait is not None:
                return min(max(wait, 0.0), self.max_retry_wait)
        return min(self.backoff_base * 2 ** (attempt - 1), 60.0)

    def request(self, method: str, url: str, *, headers: dict | None = None, body: bytes | None = None,
                archive: bool = True, retry_if: Callable[[Response], bool] | None = None,
                error_for: Callable[[Response], ConnectorError | None] | None = None) -> Response:
        """Send with retries. Returns a 2xx response; raises AuthError on 401/403, ConnectorError on anything else
        (a redirect we refused to follow included), RetryableError when 429/5xx/network failures outlast the retry
        budget. `retry_if` marks vendor-specific throttling that does not use 429; `error_for` lets a preset word a
        known failure. `archive=False` is for token exchanges and presigned links: their bodies are credentials and
        never reach on_page or the page count."""
        if archive and self.pages >= self.max_pages:
            raise ConnectorError(f"{self.preset}: stopped after {self.max_pages} pages; the source keeps paginating "
                                 f"(raise max_pages if it really is that large)")
        headers = dict(headers or {})
        resp = None
        for attempt in range(1, self.max_attempts + 1):
            self._throttle()
            try:
                status, raw_headers, data = self.http.request(method, url, headers, body)
            except ConnectorError:
                raise
            except (OSError, http.client.HTTPException) as e:  # URLError, timeouts, resets, truncated responses
                if attempt == self.max_attempts:
                    raise RetryableError(f"{self.preset}: {self.where(url)} unreachable ({type(e).__name__}) after "
                                         f"{attempt} attempts") from None
                self.sleep(self._backoff(attempt, None))
                continue
            resp = Response(int(status), {str(k).lower(): v for k, v in (raw_headers or {}).items()},
                            data or b"", url)
            transient = resp.status == 429 or resp.status >= 500 or bool(retry_if and retry_if(resp))
            if not transient:
                break
            if attempt == self.max_attempts:
                self._archive(resp, archive)
                raise RetryableError(f"{self.preset}: {self.where(url)} returned HTTP {resp.status} after {attempt} "
                                     f"attempts; will retry next schedule")
            self.sleep(self._backoff(attempt, resp.headers))
        self._archive(resp, archive)
        known = error_for(resp) if error_for else None
        if known:
            raise known
        if resp.status in (401, 403):
            raise AuthError(f"{self.preset}: {self.where(url)} returned HTTP {resp.status} (credentials rejected or "
                            f"missing permission){self._snippet(resp)}", resp.status)
        if resp.status >= 300:
            raise ConnectorError(f"{self.preset}: {self.where(url)} returned HTTP {resp.status}{self._snippet(resp)}")
        return resp

    def _archive(self, resp: Response, archive: bool):
        if not archive:
            return
        self.pages += 1
        if self.on_page:
            self.on_page(Page(url=self.safe_url(resp.url), status=resp.status, body=self.scrub(resp.body),
                              received_at=self.now()))

    def _snippet(self, resp: Response) -> str:
        text = resp.body[:300].decode("utf-8", "replace").strip()
        text = re.sub(r"\s+", " ", text)
        return f": {self.redact(text)}" if text else ""

    def json(self, resp: Response):
        try:
            return json.loads(resp.body.decode("utf-8-sig") or "null")
        except (UnicodeDecodeError, ValueError):
            raise ConnectorError(f"{self.preset}: {self.where(resp.url)} returned a response that is not JSON") from None

    def get_json(self, url: str, headers: dict | None = None, **kw):
        resp = self.request("GET", url, headers=headers, **kw)
        return resp, self.json(resp)


def _parse_retry_after(value: str, now: datetime) -> float | None:
    try:
        return float(value)
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    return (when - now).total_seconds()


# ---------------------------------------------------------------- shared helpers

class PageGuard:
    """Stops pagination that does not advance (the same body or cursor twice in a row)."""

    def __init__(self, preset: str):
        self.preset = preset
        self._seen: str | None = None

    def check(self, *marks) -> None:
        h = hashlib.sha256(repr(marks).encode()).hexdigest()
        if h == self._seen:
            raise ConnectorError(f"{self.preset}: pagination is not advancing (the same page came back twice)")
        self._seen = h


def link_next(header: str | None) -> str | None:
    """The rel="next" target of an RFC 5988 Link header."""
    if not header:
        return None
    for part in re.finditer(r'<([^>]*)>\s*((?:;\s*[^;,]+)*)', header):
        rel = re.search(r'(?i);\s*rel\s*=\s*(?:"([^"]*)"|([^\s;]+))', part.group(2))
        if rel and "next" in (rel.group(1) or rel.group(2) or "").lower().split():
            return part.group(1).strip()
    return None


def dig(obj, path: str | None, default=None):
    """Follow a dotted path through dicts (and list indexes): 'meta.pagination.next'."""
    if not path:
        return obj
    for part in path.split("."):
        if isinstance(obj, dict) and part in obj:
            obj = obj[part]
        elif isinstance(obj, list) and part.lstrip("-").isdigit() and -len(obj) <= int(part) < len(obj):
            obj = obj[int(part)]
        else:
            return default
    return obj


def scalar(v):
    """A value the platform stores: str/int/float/None. Booleans become 'true'/'false'; anything else is JSON text."""
    if v is None or isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, (list, tuple)) and all(x is None or isinstance(x, (str, int, float)) for x in v):
        return ", ".join("" if x is None else str(x) for x in v)
    return json.dumps(v, separators=(",", ":"), ensure_ascii=False, default=str)


def flatten(obj: dict, prefix: str = "", sep: str = "_", out: dict | None = None) -> dict:
    """Nested objects become prefixed keys (shipping_address.city -> shipping_address_city); lists of scalars become
    comma-joined text and lists of objects compact JSON, so every value is a scalar."""
    out = {} if out is None else out
    for k, v in (obj or {}).items():
        name = f"{prefix}{sep}{k}" if prefix else str(k)
        if isinstance(v, dict):
            if v:
                flatten(v, name, sep, out)
            else:
                out[name] = None
        else:
            out[name] = scalar(v)
    return out


def parse_iso(value: str | None) -> datetime | None:
    """A watermark as naive UTC. Accepts 'Z', offsets, plain dates."""
    if not value:
        return None
    s = str(value).strip()
    if s[-1:] in ("Z", "z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise ConnectorError(f"watermark '{value}' is not an ISO-8601 timestamp") from None
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def iso_z(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat() + "Z"


def windows(start: datetime, end: datetime, max_days: int) -> Iterable[tuple[datetime, datetime]]:
    """Split [start, end) into consecutive windows of at most max_days."""
    step = timedelta(days=max_days)
    cur = start
    while cur < end:
        nxt = min(cur + step, end)
        yield cur, nxt
        cur = nxt


def basic_auth(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def same_host(target: str, origin: str) -> bool:
    """May credentials sent to `origin` also go to `target`? Same host, and never downgraded from https to http."""
    t, o = urllib.parse.urlsplit(target), urllib.parse.urlsplit(origin)
    return t.netloc.lower() == o.netloc.lower() and not (o.scheme == "https" and t.scheme != "https")


def with_query(url: str, params: dict) -> str:
    """Append params to a URL (lists repeat the key)."""
    clean = {k: v for k, v in params.items() if v is not None}
    if not clean:
        return url
    q = urllib.parse.urlencode({k: scalar(v) if isinstance(v, bool) else v for k, v in clean.items()},
                               doseq=True, safe=",:")
    return url + ("&" if urllib.parse.urlsplit(url).query else "?") + q


def without_params(url: str, names: set[str]) -> str:
    """The URL with these query params removed."""
    parts = urllib.parse.urlsplit(url)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k not in names]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q, safe=",:")))


def opt_int(options: dict, key: str, default: int, lo: int = 0) -> int:
    try:
        return max(lo, int(options.get(key, default)))
    except (TypeError, ValueError):
        raise ConnectorError(f"option {key} must be a whole number") from None


def opt_float(options: dict, key: str, default: float) -> float:
    try:
        return max(0.0, float(options.get(key, default)))
    except (TypeError, ValueError):
        raise ConnectorError(f"option {key} must be a number") from None


def require(options: dict, *keys: str, preset: str):
    missing = [k for k in keys if options.get(k) in (None, "")]
    if missing:
        raise ConnectorError(f"{preset}: missing option(s): {', '.join(missing)}")


# ---------------------------------------------------------------- in-process token cache

class TokenCache:
    """Access tokens minted from long-lived credentials, cached for their validity. Keys are hashes of the
    credentials, never the credentials themselves."""

    def __init__(self):
        self._lock = threading.Lock()
        self._tokens: dict[str, tuple[str, float]] = {}

    @staticmethod
    def key(*parts: str) -> str:
        return hashlib.sha256("\x00".join(parts).encode()).hexdigest()

    def get(self, key: str) -> str | None:
        with self._lock:
            hit = self._tokens.get(key)
            if hit and hit[1] > time.time():
                return hit[0]
            self._tokens.pop(key, None)
            return None

    def put(self, key: str, token: str, ttl_seconds: float):
        with self._lock:
            self._tokens[key] = (token, time.time() + max(0.0, ttl_seconds))

    def drop(self, key: str):
        with self._lock:
            self._tokens.pop(key, None)

    def clear(self):
        with self._lock:
            self._tokens.clear()


TOKENS = TokenCache()


# ---------------------------------------------------------------- preset registry entry

@dataclass(frozen=True)
class Preset:
    """A registered API preset. `run(client, options, resource, params, since)` yields row dicts; `resources` is the
    closed list of resources (None: any path, for the generic rest preset)."""
    name: str
    run: Callable[..., Iterable[dict]]
    resources: tuple[str, ...] | None
    min_interval: float = 0.0
