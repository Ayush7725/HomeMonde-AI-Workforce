"""`rest`: any JSON REST API, described in the tenant pack.

Options: base_url, headers {name: value}, auth {type: bearer|header|basic|query, ...}.
Endpoint settings may be given in the source options or in the dataset's params (the dataset wins) and are not sent as
query parameters:
  records_path       dotted path to the record list ("data.items"); default: the body itself
  pagination         link (default; RFC 5988 rel="next") | cursor | page | offset | none
  cursor_param, next_cursor_path        cursor style (next_cursor_path may also hold a full next URL)
  page_param, page_start, page_size_param, page_size    page style; stops on an empty page
  offset_param, limit_param, limit      offset style; advances by what came back, stops on an empty page
  since_param        the query parameter that takes the watermark
  explode            field holding a nested list; one row per element, prefixed with the field name
"""
from __future__ import annotations

import urllib.parse
from collections.abc import Iterator

from .core import (Client, ConnectorError, PageGuard, Preset, basic_auth, dig, flatten, link_next, opt_int, require,
                   same_host, with_query)

CONTROL_KEYS = {"records_path", "pagination", "cursor_param", "next_cursor_path", "page_param", "page_start",
                "page_size_param", "page_size", "offset_param", "limit_param", "limit", "since_param", "explode"}
STYLES = {"link", "cursor", "page", "offset", "none"}


def _auth(client: Client, options: dict, headers: dict, query: dict) -> tuple[str, str] | None:
    """Apply the auth settings; returns the (name, value) of query-string auth, which next-page links must also carry."""
    auth = options.get("auth")
    if not auth:
        return None
    kind = auth.get("type")
    if kind == "bearer":
        require(auth, "token", preset="rest auth")
        headers["Authorization"] = f"Bearer {client.secret(auth['token'])}"
    elif kind == "header":
        require(auth, "name", "value", preset="rest auth")
        headers[auth["name"]] = client.secret(auth["value"])
    elif kind == "basic":
        require(auth, "username", "password", preset="rest auth")
        client.secret(auth["password"])
        headers["Authorization"] = client.secret(basic_auth(auth["username"], auth["password"]))
    elif kind == "query":
        require(auth, "name", "value", preset="rest auth")
        client.secret_param(auth["name"])
        query[auth["name"]] = client.secret(auth["value"])
        return auth["name"], auth["value"]
    else:
        raise ConnectorError(f"rest: unknown auth type '{kind}' (use bearer, header, basic or query)")
    return None


def _records(body, path: str | None, first_page: bool) -> list:
    found = dig(body, path, default=None) if path else body
    if found is None:
        if path and first_page and not (isinstance(body, dict) and _has_path_prefix(body, path)):
            raise ConnectorError(f"rest: records_path '{path}' was not found in the response")
        return []
    if isinstance(found, list):
        return found
    if isinstance(found, dict):
        return [found]
    raise ConnectorError(f"rest: records_path '{path or '(body)'}' is not a list of records")


def _has_path_prefix(body: dict, path: str) -> bool:
    """The record key itself is present but null, which is an empty page rather than a misconfiguration."""
    parent, _, leaf = path.rpartition(".")
    holder = dig(body, parent) if parent else body
    return isinstance(holder, dict) and leaf in holder


def _rows(records: list, explode: str | None) -> Iterator[dict]:
    for rec in records:
        if not isinstance(rec, dict):
            yield {"value": rec}
        elif explode:
            nested = rec.get(explode)
            parent = flatten({k: v for k, v in rec.items() if k != explode})
            if isinstance(nested, list) and nested:
                for item in nested:
                    child = item if isinstance(item, dict) else {"value": item}
                    yield {**parent, **flatten(child, prefix=explode)}
            else:
                yield parent
        else:
            yield flatten(rec)


def run(client: Client, options: dict, resource: str, params: dict, since: str | None) -> Iterator[dict]:
    require(options, "base_url", preset="rest")
    if "://" in (resource or ""):
        raise ConnectorError("rest: extract must be a path under base_url, not a full URL")
    conf = {**{k: options[k] for k in CONTROL_KEYS if k in options},
            **{k: params[k] for k in CONTROL_KEYS if k in params}}
    query = {k: v for k, v in params.items() if k not in CONTROL_KEYS}
    style = conf.get("pagination", "link")
    if style not in STYLES:
        raise ConnectorError(f"rest: unknown pagination '{style}' (use {', '.join(sorted(STYLES))})")
    headers = {"Accept": "application/json", **{str(k): str(v) for k, v in (options.get("headers") or {}).items()}}
    query_auth = _auth(client, options, headers, query)
    if conf.get("since_param") and since:
        query[conf["since_param"]] = since

    base = options["base_url"].rstrip("/")
    url = f"{base}/{(resource or '').lstrip('/')}" if resource else base
    path = conf.get("records_path")
    explode = conf.get("explode")
    guard = PageGuard("rest")

    if style == "page":
        param = conf.get("page_param", "page")
        page = opt_int(conf, "page_start", 1)
        if conf.get("page_size_param"):
            query[conf["page_size_param"]] = opt_int(conf, "page_size", 100, 1)
    elif style == "offset":
        param = conf.get("offset_param", "offset")
        offset = 0
        query[conf.get("limit_param", "limit")] = opt_int(conf, "limit", 100, 1)
    elif style == "cursor":
        require(conf, "cursor_param", "next_cursor_path", preset="rest cursor pagination")

    first = True
    target = None  # an absolute next URL (link style, or a cursor that is a URL); replaces url+query when set
    while True:
        if target:
            request_url = target
        else:
            q = dict(query)
            if style == "page":
                q[param] = page
            elif style == "offset":
                q[param] = offset
            request_url = with_query(url, q)
        resp, body = client.get_json(request_url, headers)
        guard.check(resp.body)
        records = _records(body, path, first)
        first = False
        yield from _rows(records, explode)

        if style == "none":
            return
        if style == "link":
            target = link_next(resp.header("link"))
            if not target:
                return
            target = urllib.parse.urljoin(request_url, target)  # RFC 8288 allows relative links
        elif style == "cursor":
            cursor = dig(body, conf["next_cursor_path"])
            if cursor in (None, "", False):
                return
            if isinstance(cursor, str) and cursor.startswith(("http://", "https://")):
                target = cursor
            else:
                target = None
                query[conf["cursor_param"]] = cursor
        elif style == "page":
            if not records:
                return
            page += 1
        elif style == "offset":
            if not records:  # never on a short page: an API may cap the limit below what was asked for
                return
            offset += len(records)
        if target and not same_host(target, base):
            raise ConnectorError("rest: the API's next-page link points at another host; refusing to send credentials there")
        if target and query_auth and query_auth[0] not in dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(target).query)):
            target = with_query(target, {query_auth[0]: query_auth[1]})


PRESET = Preset("rest", run, None)
