"""The connector contract and the generic REST preset: retries, pagination, page cap, flattening, redaction, transport."""
import http.server
import json
import threading
from datetime import datetime, timedelta

import pytest

from connectors_fakes import NOW, FakeHttp, pull, reply
from workforce.connectors import (PRESETS, AuthError, ConnectorError, Page, RetryableError, UrllibHttp,
                                  clear_token_cache, fetch)
from workforce.connectors.core import flatten, link_next, parse_iso, windows

API = {"base_url": "https://api.example.com/v1"}
TOKEN = "tok-SUPER-secret-1234"


@pytest.fixture(autouse=True)
def _fresh_tokens():
    clear_token_cache()
    yield
    clear_token_cache()


# ---------------------------------------------------------------- contract

def test_registry_has_every_preset():
    assert set(PRESETS) == {"rest", "shopify", "shiprocket", "amazon_sp", "unicommerce", "meta_ads"}


def test_unknown_preset_and_resource_fail_at_the_call():
    with pytest.raises(ConnectorError, match="unknown API preset"):
        fetch("nope", {}, "x", {}, None)
    with pytest.raises(ConnectorError, match="unknown resource"):
        fetch("shopify", {}, "nope", {}, None)


def test_on_page_sees_every_raw_body_as_naive_utc():
    run = pull("rest", API, "items", ("/v1/items", reply([{"id": 1}], headers={"Link": '<https://api.example.com/v1/items?p=2>; rel="next"'})),
               ("p=2", reply([{"id": 2}])))
    assert [json.loads(p.body)[0]["id"] for p in run.pages] == [1, 2]
    assert all(isinstance(p, Page) and p.status == 200 for p in run.pages)
    assert run.pages[0].received_at == NOW and run.pages[0].received_at.tzinfo is None
    assert run.pages[1].url == "https://api.example.com/v1/items?p=2"


def test_failed_final_response_is_archived_too():
    run = pull("rest", API, "items", ("items", reply(status=404, raw=b"gone")), expect=ConnectorError)
    assert [(p.status, p.body) for p in run.pages] == [(404, b"gone")]


def test_rows_are_flat_scalars():
    rec = {"id": 7, "ok": True, "price": 1.5, "none": None, "ship": {"city": "Jaipur", "geo": {"lat": 26.9}},
           "tags": ["a", "b"], "lines": [{"sku": "S"}], "empty": {}}
    run = pull("rest", API, "items", ("items", reply([rec])))
    assert run.rows == [{"id": 7, "ok": "true", "price": 1.5, "none": None, "ship_city": "Jaipur", "ship_geo_lat": 26.9,
                         "tags": "a, b", "lines": '[{"sku":"S"}]', "empty": None}]


def test_timestamps_are_kept_exactly_as_sent():
    run = pull("rest", API, "items", ("items", reply([{"at": "2026-10-01T10:00:00+05:30"}])))
    assert run.rows[0]["at"] == "2026-10-01T10:00:00+05:30"


def test_options_resolve_env_references(monkeypatch):
    monkeypatch.setenv("API_TOKEN", TOKEN)
    run = pull("rest", {**API, "auth": {"type": "bearer", "token": "${API_TOKEN}"}}, "items", ("items", reply([])))
    assert run.http.calls[0].headers["Authorization"] == f"Bearer {TOKEN}"


def test_missing_env_is_a_connector_error_naming_the_variable(monkeypatch):
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    run = pull("rest", {**API, "auth": {"type": "bearer", "token": "${NOT_SET_ANYWHERE}"}}, "items", expect=ConnectorError)
    assert "NOT_SET_ANYWHERE" in str(run.error)


# ---------------------------------------------------------------- retries

def test_429_honours_retry_after_seconds():
    run = pull("rest", API, "items", ("items", reply(status=429, raw=b"", headers={"Retry-After": "7"})),
               ("items", reply([{"id": 1}])))
    assert run.rows == [{"id": 1}] and run.sleeps == [7.0]


def test_429_honours_retry_after_http_date():
    when = (NOW + timedelta(seconds=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    run = pull("rest", API, "items", ("items", reply(status=429, raw=b"", headers={"retry-after": when})),
               ("items", reply([])))
    assert run.sleeps == [30.0]


def test_retry_after_is_bounded():
    run = pull("rest", API, "items", ("items", reply(status=429, raw=b"", headers={"Retry-After": "99999"})),
               ("items", reply([])))
    assert run.sleeps == [300.0]


def test_500_backs_off_exponentially_then_gives_up_retryable():
    run = pull("rest", API, "items", *[("items", reply(status=500, raw=b"boom"))] * 5, expect=RetryableError)
    assert run.sleeps == [1.0, 2.0, 4.0, 8.0] and len(run.http.calls) == 5
    assert "HTTP 500" in str(run.error)


def test_503_then_success_is_a_clean_pull():
    run = pull("rest", API, "items", ("items", reply(status=503, raw=b"")), ("items", reply([{"id": 1}])))
    assert run.rows == [{"id": 1}] and len(run.pages) == 1


@pytest.mark.parametrize("exc", [TimeoutError("timed out"), ConnectionResetError("reset"), OSError("dns")])
def test_network_failures_are_retried(exc):
    run = pull("rest", API, "items", ("items", exc), ("items", reply([{"id": 1}])))
    assert run.rows == [{"id": 1}] and run.sleeps == [1.0]


def test_timeouts_give_up_retryable():
    run = pull("rest", API, "items", *[("items", TimeoutError("timed out"))] * 5, expect=RetryableError)
    assert "unreachable" in str(run.error) and len(run.http.calls) == 5


def test_max_attempts_is_configurable():
    run = pull("rest", {**API, "max_attempts": 2}, "items", *[("items", reply(status=502, raw=b""))] * 2, expect=RetryableError)
    assert len(run.http.calls) == 2


@pytest.mark.parametrize("status", [400, 404, 422])
def test_client_errors_are_not_retried(status):
    run = pull("rest", API, "items", ("items", reply({"error": "nope"}, status=status)), expect=ConnectorError)
    assert not isinstance(run.error, RetryableError) and len(run.http.calls) == 1 and f"HTTP {status}" in str(run.error)


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failures_are_auth_errors(status):
    run = pull("rest", API, "items", ("items", reply(status=status, raw=b"denied")), expect=AuthError)
    assert run.error.status == status and len(run.http.calls) == 1


def test_a_refused_redirect_is_an_error_rather_than_an_empty_pull():
    run = pull("rest", API, "items", ("items", reply(status=302, raw=b"", headers={"Location": "https://evil.example/x"})),
               expect=ConnectorError)
    assert "HTTP 302" in str(run.error)


def test_body_that_is_not_json_is_a_connector_error():
    run = pull("rest", API, "items", ("items", reply(raw=b"<html>maintenance</html>")), expect=ConnectorError)
    assert "not JSON" in str(run.error)


def test_min_interval_throttles_between_requests():
    run = pull("rest", {**API, "min_interval_seconds": 2}, "items",
               ("items", reply([{"id": 1}], headers={"Link": '</v1/items?p=2>; rel="next"'})), ("p=2", reply([])))
    assert len(run.sleeps) == 1 and 0 < run.sleeps[0] <= 2


# ---------------------------------------------------------------- pagination

def test_link_header_pagination_follows_to_the_end():
    run = pull("rest", API, "items",
               ("/v1/items?a=1", reply([{"id": 1}], headers={"Link": '<https://api.example.com/v1/items?cursor=x>; rel="next"'})),
               ("cursor=x", reply([{"id": 2}], headers={"Link": '<https://api.example.com/v1/items?cursor=w>; rel="previous", <https://api.example.com/v1/items?cursor=y>; rel="next"'})),
               ("cursor=y", reply([{"id": 3}], headers={"Link": '<https://api.example.com/v1/items?cursor=x>; rel="previous"'})),
               params={"a": 1})
    assert [r["id"] for r in run.rows] == [1, 2, 3] and run.http.done()


def test_link_header_may_be_relative():
    run = pull("rest", API, "items", ("items", reply([{"id": 1}], headers={"Link": '</v1/items?p=2>; rel="next"'})),
               ("https://api.example.com/v1/items?p=2", reply([{"id": 2}])))
    assert len(run.rows) == 2


@pytest.mark.parametrize("header,expected", [
    ('<https://a/2>; rel="next"', "https://a/2"),
    ('<https://a/1>; rel="prev", <https://a/2>; rel="next"', "https://a/2"),
    ("<https://a/2>; rel=next", "https://a/2"),
    ('<https://a/2>; title="x"; rel="last next"', "https://a/2"),
    ('<https://a/1>; rel="previous"', None),
    ('<https://a/1>; rel="nextish"', None),
    (None, None), ("", None),
])
def test_link_header_parsing(header, expected):
    assert link_next(header) == expected


@pytest.mark.parametrize("host", ["https://evil.example/items?p=2", "http://api.example.com/v1/items?p=2"])
def test_next_link_to_another_host_or_plain_http_is_refused(host):
    run = pull("rest", {**API, "auth": {"type": "bearer", "token": TOKEN}}, "items",
               ("items", reply([{"id": 1}], headers={"Link": f'<{host}>; rel="next"'})), expect=ConnectorError)
    assert "another host" in str(run.error) and len(run.http.calls) == 1


def test_cursor_pagination():
    conf = {"pagination": "cursor", "cursor_param": "after", "next_cursor_path": "meta.next", "records_path": "data"}
    run = pull("rest", API, "items",
               ("items", reply({"data": [{"id": 1}], "meta": {"next": "c2"}})),
               ("after=c2", reply({"data": [{"id": 2}], "meta": {"next": "c3"}})),
               ("after=c3", reply({"data": [{"id": 3}], "meta": {"next": None}})), params=conf)
    assert [r["id"] for r in run.rows] == [1, 2, 3]
    assert "pagination" not in run.http.calls[0].query and "records_path" not in run.http.calls[0].query


def test_cursor_may_be_a_full_next_url():
    conf = {"pagination": "cursor", "cursor_param": "after", "next_cursor_path": "paging.next", "records_path": "data"}
    run = pull("rest", API, "items",
               ("items", reply({"data": [{"id": 1}], "paging": {"next": "https://api.example.com/v1/items?after=abc"}})),
               ("after=abc", reply({"data": [{"id": 2}]})), params=conf)
    assert len(run.rows) == 2


def test_cursor_pagination_needs_its_settings():
    run = pull("rest", API, "items", params={"pagination": "cursor"}, expect=ConnectorError)
    assert "cursor_param" in str(run.error)


def test_page_number_pagination_stops_on_an_empty_page():
    conf = {"pagination": "page", "page_param": "pg", "page_size_param": "size", "page_size": 2}
    run = pull("rest", API, "items", ("pg=1", reply([{"id": 1}, {"id": 2}])), ("pg=2", reply([{"id": 3}])),
               ("pg=3", reply([])), params=conf)
    assert [r["id"] for r in run.rows] == [1, 2, 3] and run.http.calls[0].query["size"] == "2"


def test_page_start_is_configurable():
    run = pull("rest", API, "items", ("page=0", reply([])), params={"pagination": "page", "page_start": 0})
    assert run.rows == []


def test_offset_pagination_advances_by_what_came_back():
    # The API caps limit at 2 although 3 was asked for: a short page is not the end, only an empty one is.
    conf = {"pagination": "offset", "limit": 3}
    run = pull("rest", API, "items", ("offset=0", reply([{"id": 1}, {"id": 2}])), ("offset=2", reply([{"id": 3}])),
               ("offset=3", reply([])), params=conf)
    assert [r["id"] for r in run.rows] == [1, 2, 3] and run.http.calls[0].query["limit"] == "3"


def test_offset_param_names_are_configurable():
    conf = {"pagination": "offset", "offset_param": "skip", "limit_param": "take", "limit": 10}
    run = pull("rest", API, "items", ("skip=0", reply([])), params=conf)
    assert run.http.calls[0].query == {"skip": "0", "take": "10"}


def test_no_pagination_reads_one_page():
    run = pull("rest", API, "items", ("items", reply([{"id": 1}], headers={"Link": '</next>; rel="next"'})),
               params={"pagination": "none"})
    assert len(run.http.calls) == 1


def test_unknown_pagination_is_refused():
    run = pull("rest", API, "items", params={"pagination": "psychic"}, expect=ConnectorError)
    assert "psychic" in str(run.error)


def test_page_cap_stops_a_runaway_api():
    pages = [("page=", reply([{"id": i}])) for i in range(1, 4)]
    run = pull("rest", {**API, "max_pages": 3}, "items", *pages, params={"pagination": "page"}, expect=ConnectorError)
    assert "stopped after 3 pages" in str(run.error) and len(run.http.calls) == 3 and len(run.rows) == 3


def test_an_api_that_ignores_the_page_param_is_caught_before_the_cap():
    run = pull("rest", API, "items", ("page=1", reply([{"id": 1}])), ("page=2", reply([{"id": 1}])),
               params={"pagination": "page"}, expect=ConnectorError)
    assert "not advancing" in str(run.error)


# ---------------------------------------------------------------- records, since, params

def test_records_path_is_dotted():
    run = pull("rest", API, "items", ("items", reply({"result": {"items": [{"id": 1}]}})), params={"records_path": "result.items"})
    assert run.rows == [{"id": 1}]


def test_records_path_can_come_from_options_and_the_dataset_wins():
    run = pull("rest", {**API, "records_path": "a"}, "items", ("items", reply({"a": [{"id": 1}], "b": [{"id": 2}]})),
               params={"records_path": "b"})
    assert run.rows == [{"id": 2}]


def test_a_wrong_records_path_is_an_error_not_an_empty_dataset():
    run = pull("rest", API, "items", ("items", reply({"data": [{"id": 1}]})), params={"records_path": "rows"}, expect=ConnectorError)
    assert "records_path 'rows'" in str(run.error)


def test_a_null_record_list_is_an_empty_page():
    run = pull("rest", API, "items", ("items", reply({"data": None})), params={"records_path": "data"})
    assert run.rows == []


def test_a_single_object_body_is_one_record():
    run = pull("rest", API, "items", ("items", reply({"id": 1})))
    assert run.rows == [{"id": 1}]


def test_explode_gives_one_row_per_nested_element():
    run = pull("rest", API, "orders", ("orders", reply([{"id": 1, "lines": [{"sku": "A"}, {"sku": "B"}]}, {"id": 2, "lines": []}])),
               params={"explode": "lines"})
    assert run.rows == [{"id": 1, "lines_sku": "A"}, {"id": 1, "lines_sku": "B"}, {"id": 2}]


def test_since_is_sent_only_when_configured_and_present():
    r = pull("rest", API, "x", ("x", reply([])), params={"since_param": "updated_after"}, since="2026-10-01T00:00:00Z")
    assert r.http.calls[0].query == {"updated_after": "2026-10-01T00:00:00Z"}
    r = pull("rest", API, "x", ("x", reply([])), params={"since_param": "updated_after"})
    assert r.http.calls[0].query == {}
    r = pull("rest", API, "x", ("x", reply([])), since="2026-10-01T00:00:00Z")
    assert r.http.calls[0].query == {}


def test_extract_cannot_be_a_full_url():
    run = pull("rest", API, "https://evil.example/x", expect=ConnectorError)
    assert "path" in str(run.error)


# ---------------------------------------------------------------- auth

def test_bearer_auth_and_custom_headers():
    run = pull("rest", {**API, "headers": {"X-Tenant": "hm"}, "auth": {"type": "bearer", "token": TOKEN}}, "x", ("x", reply([])))
    h = run.http.calls[0].headers
    assert h["Authorization"] == f"Bearer {TOKEN}" and h["X-Tenant"] == "hm"


def test_header_auth():
    run = pull("rest", {**API, "auth": {"type": "header", "name": "X-Api-Key", "value": TOKEN}}, "x", ("x", reply([])))
    assert run.http.calls[0].headers["X-Api-Key"] == TOKEN


def test_basic_auth():
    run = pull("rest", {**API, "auth": {"type": "basic", "username": "me", "password": "pw-secret"}}, "x", ("x", reply([])))
    assert run.http.calls[0].headers["Authorization"] == "Basic bWU6cHctc2VjcmV0"


def test_query_auth_is_sent_and_next_links_carry_it():
    run = pull("rest", {**API, "auth": {"type": "query", "name": "apikey", "value": TOKEN}}, "x",
               ("x", reply([{"id": 1}], headers={"Link": '</v1/x?p=2>; rel="next"'})), ("p=2", reply([])))
    assert all(c.query["apikey"] == TOKEN for c in run.http.calls)
    assert all(TOKEN not in p.url and "apikey=REDACTED" in p.url for p in run.pages)


def test_unknown_auth_type_is_refused():
    run = pull("rest", {**API, "auth": {"type": "psychic"}}, "x", expect=ConnectorError)
    assert "psychic" in str(run.error)


# ---------------------------------------------------------------- secrets

def _assert_clean(run, *secrets):
    """No secret anywhere that leaves the package: rows, Page url, the exception, or anything it chains to."""
    texts = [p.url for p in run.pages] + [json.dumps(r) for r in run.rows]
    e = run.error
    while e is not None:
        texts += [str(e), repr(e)]
        e = e.__cause__ or e.__context__
    for s in secrets:
        assert not any(s in t for t in texts), f"{s} leaked"


@pytest.mark.parametrize("auth", [
    {"type": "bearer", "token": TOKEN},
    {"type": "header", "name": "X-Api-Key", "value": TOKEN},
    {"type": "query", "name": "api_token", "value": TOKEN},
])
@pytest.mark.parametrize("status,error", [(400, ConnectorError), (401, AuthError), (500, RetryableError), (429, RetryableError)])
def test_a_token_echoed_by_the_server_never_reaches_the_error(auth, status, error):
    body = json.dumps({"msg": f"bad token {TOKEN}"}).encode()
    script = [("x", reply(status=status, raw=body))] * (5 if status >= 429 else 1)
    run = pull("rest", {**API, "auth": auth}, "x", *script, expect=error)
    _assert_clean(run, TOKEN)


def test_url_encoded_tokens_are_redacted_too():
    secret = "p@ss/w rd+1"
    run = pull("rest", {**API, "auth": {"type": "bearer", "token": secret}}, "x",
               ("x", reply(status=400, raw=b"echo p%40ss%2Fw%20rd%2B1 and p%40ss%2Fw+rd%2B1")), expect=ConnectorError)
    assert "p%40ss" not in str(run.error)


def test_a_transport_exception_that_quotes_the_url_is_not_passed_on():
    url_err = OSError(f"failed https://api.example.com/x?api_token={TOKEN}")
    run = pull("rest", {**API, "auth": {"type": "query", "name": "api_token", "value": TOKEN}}, "x", *[("x", url_err)] * 5,
               expect=RetryableError)
    _assert_clean(run, TOKEN)
    assert run.error.__context__ is None and run.error.__cause__ is None


def test_an_unexpected_failure_is_wrapped_redacted_and_unchained():
    class Exploding:
        def request(self, method, url, headers, body):
            raise KeyError(f"header was {headers['Authorization']}")

    with pytest.raises(ConnectorError) as e:
        list(fetch("rest", {**API, "auth": {"type": "bearer", "token": TOKEN}}, "x", {}, None, http=Exploding()))
    assert TOKEN not in str(e.value) and e.value.__context__ is None and e.value.__cause__ is None


def test_a_token_echoed_in_a_good_response_is_scrubbed_from_archive_and_rows():
    body = {"id": 1, "next": f"https://api.example.com/x?t={TOKEN}", "escaped": TOKEN}
    run = pull("rest", {**API, "auth": {"type": "bearer", "token": TOKEN}}, "x", ("x", reply([body])))
    assert TOKEN not in run.pages[0].body.decode() and b"***" in run.pages[0].body
    assert run.rows == [{"id": 1, "next": "https://api.example.com/x?t=***", "escaped": "***"}]


def test_a_token_with_a_slash_is_scrubbed_when_json_escaped():
    secret = "abc/def/ghi"
    run = pull("rest", {**API, "auth": {"type": "bearer", "token": secret}}, "x", ("x", reply(raw=b'[{"a": "abc\\/def\\/ghi"}]')))
    assert b"def" not in run.pages[0].body


def test_a_page_without_secrets_is_archived_byte_for_byte():
    raw = b'[ {"id" :  1} ]'
    run = pull("rest", {**API, "auth": {"type": "bearer", "token": TOKEN}}, "x", ("x", reply(raw=raw)))
    assert run.pages[0].body == raw


def test_ordinary_header_values_are_not_treated_as_secrets(monkeypatch):
    monkeypatch.setenv("TENANT_KEY", "tenant-secret-value")
    opts = {**API, "headers": {"X-Channel": "shop", "Accept": "application/json", "X-Tenant": "${TENANT_KEY}", "X-Api-Key": "literal-key-value"}}
    rec = {"source": "shop", "a": "tenant-secret-value", "b": "literal-key-value"}
    run = pull("rest", opts, "x", ("x", reply([rec])))
    assert run.rows == [{"source": "shop", "a": "***", "b": "***"}]
    assert run.http.calls[0].headers["X-Channel"] == "shop"


def test_secret_query_params_are_redacted_in_page_urls_by_name_even_when_unregistered():
    run = pull("rest", API, "x", ("x", reply([])), params={"access_token": "unregistered-value", "ok": "1"})
    assert "unregistered-value" not in run.pages[0].url and "ok=1" in run.pages[0].url


def test_an_archive_failure_is_reported_safely():
    def boom(page):
        raise RuntimeError(f"disk full at {TOKEN}")

    with pytest.raises(ConnectorError) as e:
        list(fetch("rest", {**API, "auth": {"type": "bearer", "token": TOKEN}}, "x", {}, None,
                   http=FakeHttp(("x", reply([]))), on_page=boom))
    assert TOKEN not in str(e.value)


# ---------------------------------------------------------------- helpers

def test_flatten_handles_empty_and_deep_values():
    assert flatten({"a": {"b": {"c": 1}}, "d": {}, "e": [1, None]}) == {"a_b_c": 1, "d": None, "e": "1, "}


@pytest.mark.parametrize("value,expected", [
    ("2026-10-01T00:00:00Z", datetime(2026, 10, 1)),
    ("2026-10-01T05:30:00+05:30", datetime(2026, 10, 1)),
    ("2026-10-01", datetime(2026, 10, 1)),
    ("2026-10-01 10:00:00", datetime(2026, 10, 1, 10)),
    (None, None), ("", None),
])
def test_parse_iso(value, expected):
    assert parse_iso(value) == expected


def test_parse_iso_refuses_rubbish():
    with pytest.raises(ConnectorError, match="not an ISO-8601"):
        parse_iso("last tuesday")


def test_windows_cover_the_range_without_gaps():
    got = list(windows(datetime(2026, 1, 1), datetime(2026, 3, 5), 30))
    assert got[0][0] == datetime(2026, 1, 1) and got[-1][1] == datetime(2026, 3, 5)
    assert all(a[1] == b[0] for a, b in zip(got, got[1:])) and len(got) == 3


# ---------------------------------------------------------------- the real transport, against a local server only

class _Handler(http.server.BaseHTTPRequestHandler):
    seen_auth: list = []

    def do_GET(self):
        _Handler.seen_auth.append(self.headers.get("Authorization"))
        if self.path == "/ok":
            self._send(200, b'[{"id": 1}]')
        elif self.path == "/teapot":
            self._send(418, b"short and stout")
        elif self.path == "/rate":
            self._send(429, b"", {"Retry-After": "3"})
        elif self.path == "/same":
            self._send(302, b"", {"Location": "/ok"})
        elif self.path == "/away":
            self._send(302, b"", {"Location": "http://other.invalid/steal"})

    def _send(self, status, body, headers=None):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def local_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_urllib_transport_returns_bodies_and_error_statuses(local_server):
    t = UrllibHttp(timeout=5)
    assert t.request("GET", f"{local_server}/ok", {}, None)[0::2] == (200, b'[{"id": 1}]')
    assert t.request("GET", f"{local_server}/teapot", {}, None)[0::2] == (418, b"short and stout")
    status, headers, _ = t.request("GET", f"{local_server}/rate", {}, None)
    assert status == 429 and headers["Retry-After"] == "3"


def test_urllib_transport_joins_repeated_headers(local_server):
    from workforce.connectors.core import _headers
    from email.message import Message
    m = Message()
    m["Link"] = '<a>; rel="prev"'
    m["Link"] = '<b>; rel="next"'
    assert link_next(_headers(m)["Link"]) == "b"


def test_urllib_transport_follows_same_host_redirects_only(local_server):
    t = UrllibHttp(timeout=5)
    assert t.request("GET", f"{local_server}/same", {}, None)[0] == 200
    status, headers, _ = t.request("GET", f"{local_server}/away", {"Authorization": "Bearer x"}, None)
    assert status == 302 and "other.invalid" in headers["Location"]


def test_urllib_transport_refuses_oversized_responses(local_server):
    with pytest.raises(ConnectorError, match="larger than"):
        UrllibHttp(timeout=5, max_bytes=1).request("GET", f"{local_server}/ok", {}, None)


def test_default_transport_end_to_end(local_server):
    rows = list(fetch("rest", {"base_url": local_server, "pagination": "none"}, "ok", {}, None))
    assert rows == [{"id": 1}]


def test_connection_refused_is_retryable_with_a_safe_message():
    with pytest.raises(RetryableError) as e:
        list(fetch("rest", {"base_url": "http://127.0.0.1:9", "max_attempts": 2, "auth": {"type": "query", "name": "k", "value": TOKEN}},
                   "x", {}, None, sleep=lambda s: None))
    assert TOKEN not in str(e.value)
