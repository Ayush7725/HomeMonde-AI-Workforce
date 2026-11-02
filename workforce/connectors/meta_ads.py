"""`meta_ads`: Graph API insights, one row per campaign per day.

Options: access_token, ad_account_id, api_version (default v24.0); optional lookback_days (28), initial_days (90),
window_days (30), app_secret (adds appsecret_proof).

Meta restates recent days as attribution matures, so every pull re-reads at least the last `lookback_days`; rows must
be upserted on (date_start, campaign_id). The token travels in the Authorization header. Graph signals throttling as
HTTP 400/403 with a throttling code rather than 429, and those are retried like a 429."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Iterator
from datetime import timedelta

from .core import (Client, ConnectorError, PageGuard, Preset, Response, dig, opt_int, parse_iso, require,
                   same_host, windows, with_query, without_params)

RESOURCES = ("insights",)
GRAPH = "https://graph.facebook.com"
DEFAULT_VERSION = "v24.0"
FIELDS = "date_start,date_stop,account_id,account_currency,campaign_id,campaign_name,spend,impressions,clicks,actions,action_values"
# Meta's "purchase" already includes pixel purchases, so these are alternatives in preference order, never added up.
PURCHASE_TYPES = ("purchase", "offsite_conversion.fb_pixel_purchase", "omni_purchase")
THROTTLE_CODES = {4, 17, 32, 613, 80000, 80001, 80002, 80003, 80004, 80005, 80006, 80008, 80009, 80014}
TOKEN_CODES = {102, 190}
_VERSION = re.compile(r"^v\d+\.\d+$")


def _error(resp: Response) -> dict:
    try:
        return (json.loads(resp.body.decode("utf-8", "replace")) or {}).get("error") or {}
    except (ValueError, AttributeError):
        return {}


def _throttled(resp: Response) -> bool:
    if resp.status not in (400, 403):
        return False
    err = _error(resp)
    return err.get("code") in THROTTLE_CODES or err.get("is_transient") is True


def _known_error(resp: Response) -> ConnectorError | None:
    if resp.status >= 400 and _error(resp).get("code") in TOKEN_CODES:
        return ConnectorError("meta_ads: the access token has expired or been revoked; generate a new system-user token")
    return None


def _pick(actions, *types):
    by_type = {a.get("action_type"): a.get("value") for a in actions or [] if isinstance(a, dict)}
    for t in types:
        if t in by_type:
            return by_type[t]
    return None


def _row(rec: dict) -> dict:
    return {
        "date_start": rec.get("date_start"), "date_stop": rec.get("date_stop"), "account_id": rec.get("account_id"),
        "currency": rec.get("account_currency"), "campaign_id": rec.get("campaign_id"),
        "campaign_name": rec.get("campaign_name"), "spend": rec.get("spend"), "impressions": rec.get("impressions"),
        "clicks": rec.get("clicks"), "purchase_value": _pick(rec.get("action_values"), *PURCHASE_TYPES),
        "purchases": _pick(rec.get("actions"), *PURCHASE_TYPES),
    }


def _start(client: Client, options: dict, since: str | None):
    today = _midnight(client.now())
    recent = today - timedelta(days=opt_int(options, "lookback_days", 28))
    wm = parse_iso(since)
    if wm is None:
        return today - timedelta(days=opt_int(options, "initial_days", 90, 1))
    return min(_midnight(wm), recent)


def _midnight(dt):
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def run(client: Client, options: dict, resource: str, params: dict, since: str | None) -> Iterator[dict]:
    require(options, "access_token", "ad_account_id", preset="meta_ads")
    token = client.secret(options["access_token"])
    version = str(options.get("api_version", DEFAULT_VERSION))
    if not _VERSION.match(version):
        raise ConnectorError("meta_ads: option api_version must look like v24.0")
    account = str(options["ad_account_id"]).strip().removeprefix("act_")
    if not account.isdigit():
        raise ConnectorError("meta_ads: option ad_account_id must be the numeric account id")
    base = f"{GRAPH}/{version}/act_{account}/insights"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    query = {"level": "campaign", "time_increment": 1, "fields": FIELDS, "limit": 500, **params}
    if options.get("app_secret"):
        query["appsecret_proof"] = hmac.new(client.secret(options["app_secret"]).encode(), token.encode(),
                                            hashlib.sha256).hexdigest()

    # time_range is inclusive on both ends, so a window ending at day N is followed by one starting at day N+1.
    tomorrow = _midnight(client.now()) + timedelta(days=1)
    for start, end in windows(_start(client, options, since), tomorrow, opt_int(options, "window_days", 30, 1)):
        span = {"since": start.date().isoformat(), "until": (end - timedelta(days=1)).date().isoformat()}
        url = with_query(base, {**query, "time_range": json.dumps(span, separators=(",", ":"))})
        guard = PageGuard("meta_ads")
        while url:
            resp = client.request("GET", url, headers=headers, retry_if=_throttled, error_for=_known_error)
            guard.check(url)
            body = client.json(resp) or {}
            for rec in body.get("data") or []:
                yield _row(rec)
            url = dig(body, "paging.next")
            if url and not same_host(url, GRAPH):
                raise ConnectorError("meta_ads: next-page link points at another host; refusing to follow it")
            if url:  # Graph writes the token into its next link; ours stays in the header
                url = without_params(url, {"access_token"})


PRESET = Preset("meta_ads", run, RESOURCES, min_interval=0.2)
