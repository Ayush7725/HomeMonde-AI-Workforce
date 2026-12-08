"""API connectors: pull one dataset from a SaaS API as flat row dicts.

    for row in fetch("shopify", source_options, "orders.line_items", {}, since="2026-10-01T00:00:00Z",
                     on_page=archive):
        ...

Every preset retries 429/5xx/timeouts with exponential backoff (honouring Retry-After), follows its pagination to the
end under a hard page cap, throttles to the vendor's documented rate, and never lets a credential into a log line, an
exception or a Page. See docs/CONNECTORS.md for the tenant-pack configuration of each preset."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any

from ..tenancy import resolve_env
from . import amazon_sp, meta_ads, rest, shiprocket, shopify, unicommerce
from .core import (TOKENS, AuthError, Client, ConnectorError, Http, Page, Preset, RetryableError, UrllibHttp,
                   opt_float, opt_int, scalar)

__all__ = ["Page", "ConnectorError", "RetryableError", "AuthError", "Http", "UrllibHttp", "PRESETS", "fetch",
           "clear_token_cache"]

PRESETS: dict[str, Preset] = {p.name: p for p in (rest.PRESET, shopify.PRESET, shiprocket.PRESET, amazon_sp.PRESET,
                                                  unicommerce.PRESET, meta_ads.PRESET)}


def _resolve(value: Any) -> Any:
    if isinstance(value, str):
        return resolve_env(value)
    if isinstance(value, dict):
        return {k: _resolve(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_resolve(v) for v in value]
    return value


def clear_token_cache():
    """Forget every cached access token (tests; credential rotation)."""
    TOKENS.clear()


def fetch(preset: str, options: dict, resource: str, params: dict, since: str | None, *,
          http: Http | None = None, on_page: Callable[[Page], None] | None = None,
          sleep: Callable[[float], None] | None = None, now: Callable[[], datetime] | None = None) -> Iterator[dict]:
    """Yield flat row dicts (str/int/float/None values only) for one dataset.

    options: the source's options; ${ENV} references in string values are resolved here.
    resource: which endpoint/report of the preset (e.g. "orders.line_items"); for `rest`, the path.
    params: extra dataset-level query params.
    since: ISO-8601 UTC watermark or None (first run), used for incremental pulls.
    http / sleep / now: injectable transport, sleeper and UTC clock (tests).
    on_page: called with every raw data response so the caller can archive it. Responses that are themselves
        credentials (token exchanges, Amazon's presigned document links) are never passed.

    Common options for every preset: max_pages (default 2000), max_attempts (5), min_interval_seconds (preset
    default), max_retry_wait_seconds (300)."""
    impl = PRESETS.get(preset)
    if impl is None:
        raise ConnectorError(f"unknown API preset '{preset}'; known: {', '.join(sorted(PRESETS))}")
    if impl.resources is not None and resource not in impl.resources:
        raise ConnectorError(f"{preset}: unknown resource '{resource}'; known: {', '.join(impl.resources)}")
    return _run(impl, options or {}, resource, params or {}, since, http, on_page, sleep, now)


def _run(impl: Preset, options, resource, params, since, http, on_page, sleep, now) -> Iterator[dict]:
    client = Client(impl.name, http, on_page, sleep, now)
    failure: ConnectorError | None = None
    try:
        client.register_options(options)  # raw values too, in case a secret is written inline rather than as ${ENV}
        opts = _resolve(options)
        client.register_options(opts)
        client.register_headers(options.get("headers"), opts.get("headers"))
        prm = _resolve(params)
        client.max_pages = opt_int(opts, "max_pages", 2000, 1)
        client.max_attempts = opt_int(opts, "max_attempts", 5, 1)
        client.min_interval = opt_float(opts, "min_interval_seconds", impl.min_interval)
        client.max_retry_wait = opt_float(opts, "max_retry_wait_seconds", 300.0)
        for row in impl.run(client, opts, resource, prm, since):
            yield {str(k): client.clean(scalar(v)) for k, v in row.items()}
    except ConnectorError as e:
        e.args = (client.redact(str(e)),)
        failure = e
    except ValueError as e:  # e.g. resolve_env: "environment variable X is not set" -- names, never values
        failure = ConnectorError(f"{impl.name}: {client.redact(str(e))[:300]}")
    except Exception as e:  # noqa: BLE001 -- anything unexpected still leaves with a safe message
        failure = ConnectorError(f"{impl.name}: unexpected {type(e).__name__}: {client.redact(str(e))[:300]}")
    if failure:
        # Raised outside the except blocks with the chain cut, so no underlying exception (whose text may hold a URL
        # or a header) can be printed by a traceback or walked to by a log handler.
        failure.__cause__ = failure.__context__ = None
        raise failure
