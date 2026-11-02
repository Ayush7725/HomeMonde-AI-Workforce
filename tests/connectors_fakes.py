"""A scripted stand-in for the HTTP transport, so connector tests never touch the network."""
import json
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

from workforce.connectors import fetch

NOW = datetime(2026, 11, 2, 12, 0, 0)


def reply(obj=None, status=200, headers=None, raw=None):
    """One scripted response: JSON from obj, or raw bytes."""
    return status, dict(headers or {}), raw if raw is not None else json.dumps(obj).encode()


@dataclass
class Call:
    method: str
    url: str
    headers: dict
    body: bytes | None

    @property
    def path(self):
        return urlsplit(self.url).path

    @property
    def query(self):
        return {k: v[0] for k, v in parse_qs(urlsplit(self.url).query, keep_blank_values=True).items()}

    @property
    def json(self):
        return json.loads(self.body)

    @property
    def form(self):
        return {k: v[0] for k, v in parse_qs(self.body.decode()).items()}


class ScriptViolation(BaseException):
    """Not an Exception, so the connector's catch-all cannot turn a wrong request into a passing error test."""


class FakeHttp:
    """Serves a script in order. Each entry is (url_fragment, response) or (url_fragment, Exception to raise). A request
    that does not contain the next fragment fails the test, and so does running out of script or leaving some unused."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls: list[Call] = []

    def request(self, method, url, headers, body):
        self.calls.append(Call(method, url, headers, body))
        if not self.script:
            raise ScriptViolation(f"unexpected request {method} {url}")
        fragment, response = self.script.pop(0)
        if fragment not in url:
            raise ScriptViolation(f"expected a request to {fragment}, got {method} {url}")
        if isinstance(response, BaseException):
            raise response
        return response

    def done(self) -> bool:
        return not self.script


@dataclass
class Run:
    http: FakeHttp
    rows: list = field(default_factory=list)
    pages: list = field(default_factory=list)
    sleeps: list = field(default_factory=list)
    error: Exception | None = None


def pull(preset, options, resource, *script, params=None, since=None, expect=None) -> Run:
    """Run one fetch against a script. `expect` names the exception type the run must end in, if any."""
    run = Run(FakeHttp(*script))
    try:
        for row in fetch(preset, options, resource, params or {}, since, http=run.http, on_page=run.pages.append,
                         sleep=run.sleeps.append, now=lambda: NOW):
            run.rows.append(row)
    except Exception as e:  # noqa: BLE001
        if expect is None:
            raise
        assert isinstance(e, expect), f"expected {expect}, got {type(e).__name__}: {e}"
        run.error = e
    else:
        assert expect is None, f"expected {expect} but the run finished"
    assert run.http.done(), f"script not fully used: {run.http.script}"
    return run
