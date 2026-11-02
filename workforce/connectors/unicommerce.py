"""`unicommerce`: Uniware REST API with an OAuth password-grant token.

Options: tenant (subdomain), username, password, facility or facilities; optional initial_minutes (4320),
search_page_size (100), inventory_full_minutes (525600).

The token request carries the password in its query string because that is the only way Unicommerce accepts it. That
URL is never archived, and errors from it are replaced by a fixed message. A search only gives order codes, so each
order costs one further call; a long catch-up is bounded by max_pages and fails visibly rather than loading part."""
from __future__ import annotations

import json
import re
from collections.abc import Iterator

from .core import (TOKENS, AuthError, Client, ConnectorError, Preset, opt_int, parse_iso, require, with_query)

RESOURCES = ("sale_orders", "inventory")
CLIENT_ID = "my-trusted-client"
_TENANT = re.compile(r"^[a-z0-9][a-z0-9-]*$")
SEARCH = "/services/rest/v1/oms/saleOrder/search"
GET_ORDER = "/services/rest/v1/oms/saleorder/get"
SNAPSHOT = "/services/rest/v1/inventory/inventorySnapshot/get"


class _Session:
    def __init__(self, client: Client, options: dict):
        require(options, "tenant", "username", "password", preset="unicommerce")
        tenant = str(options["tenant"]).strip().lower()
        if not _TENANT.match(tenant):
            raise ConnectorError("unicommerce: option tenant must be the account's subdomain")
        self.client = client
        self.base = f"https://{tenant}.unicommerce.com"
        self.username = options["username"]
        self.password = client.secret(options["password"])
        self.key = TOKENS.key("unicommerce", tenant, self.username, self.password)

    def token(self) -> str:
        cached = TOKENS.get(self.key)
        if cached:
            return self.client.secret(cached)
        url = with_query(f"{self.base}/oauth/token", {"grant_type": "password", "client_id": CLIENT_ID,
                                                      "username": self.username, "password": self.password})
        try:
            resp = self.client.request("GET", url, archive=False, headers={"Accept": "application/json"})
        except AuthError as e:
            raise AuthError("unicommerce: login was refused; check the API user's username and password", e.status) from None
        data = self.client.json(resp) or {}
        token = data.get("access_token")
        if not token:
            raise ConnectorError("unicommerce: login answered without an access token")
        self.client.secret(token)
        if data.get("refresh_token"):
            self.client.secret(data["refresh_token"])
        TOKENS.put(self.key, token, float(data.get("expires_in") or 3600) - 60)
        return token

    def post(self, path: str, payload: dict, facility: str | None = None) -> dict:
        """POST with the token; re-login once on a 401. Uniware reports failures inside a 200 as successful=false."""
        for retry in (True, False):
            headers = {"Authorization": f"bearer {self.token()}", "Content-Type": "application/json",
                       "Accept": "application/json"}
            if facility:
                headers["Facility"] = facility
            try:
                resp = self.client.request("POST", f"{self.base}{path}", headers=headers,
                                           body=json.dumps(payload).encode())
            except AuthError as e:
                if not retry or e.status != 401:
                    raise
                TOKENS.drop(self.key)
                continue
            body = self.client.json(resp) or {}
            if isinstance(body, dict) and body.get("successful") is False:
                raise ConnectorError(f"unicommerce: {path} failed: {_errors(body)}")
            return body
        raise AssertionError("unreachable")


def _errors(body: dict) -> str:
    errors = body.get("errors") or []
    text = "; ".join(str(e.get("description") or e.get("message") or e.get("code")) for e in errors
                     if isinstance(e, dict))
    return text[:300] or "no reason given"


def _since_minutes(client: Client, since: str | None, options: dict, default_key: str, default: int) -> int:
    start = parse_iso(since)
    if start is None:
        return opt_int(options, default_key, default, 1)
    return max(int((client.now() - start).total_seconds() // 60) + 1, 1)


def _order_codes(session: _Session, minutes: int, options: dict, params: dict) -> list[str]:
    size = opt_int(options, "search_page_size", 100, 1)
    codes: dict[str, None] = {}
    start = 0
    while True:
        body = session.post(SEARCH, {"updatedSinceInMinutes": minutes, "displayStart": start, "displayLength": size,
                                     **params})
        elements = body.get("elements") or []
        fresh = [e["code"] for e in elements if isinstance(e, dict) and e.get("code") and e["code"] not in codes]
        codes.update(dict.fromkeys(fresh))
        total = body.get("totalRecords")
        if isinstance(total, int):
            if len(codes) >= total:
                return list(codes)
            if not fresh:  # the search stopped short of its own total: loading part of it would look complete
                raise ConnectorError(f"unicommerce: order search returned {len(codes)} of {total} orders")
        elif not fresh or len(elements) < size:
            return list(codes)
        start += len(elements)


def _sale_orders(session: _Session, options: dict, params: dict, since: str | None) -> Iterator[dict]:
    minutes = _since_minutes(session.client, since, options, "initial_minutes", 4320)
    for code in _order_codes(session, minutes, options, params):
        dto = session.post(GET_ORDER, {"code": code}).get("saleOrderDTO") or {}
        head = {
            "order_code": dto.get("code", code), "display_order_code": dto.get("displayOrderCode"),
            "channel": dto.get("channel"), "order_status": dto.get("status"), "order_created": dto.get("created"),
            "order_updated": dto.get("updated"), "display_order_date": dto.get("displayOrderDateTime"),
            "currency": dto.get("currencyCode"), "cod": dto.get("cod", dto.get("cashOnDelivery")),
        }
        for item in dto.get("saleOrderItems") or []:
            yield {
                **head,
                "item_code": item.get("code"), "sku": item.get("itemSku"), "item_name": item.get("itemName"),
                "item_status": item.get("statusCode"), "item_updated": item.get("updated"),
                "selling_price": item.get("sellingPrice"), "total_price": item.get("totalPrice"),
                "discount": item.get("discount"), "shipping_charges": item.get("shippingCharges"),
                "facility_code": item.get("facilityCode"), "channel_product_id": item.get("channelProductId"),
                "shipping_package_code": item.get("shippingPackageCode"),
                "shipping_package_status": item.get("shippingPackageStatus"),
            }


def _facilities(options: dict) -> list[str]:
    raw = options.get("facilities") or options.get("facility")
    if not raw:
        raise ConnectorError("unicommerce: the inventory resource needs option facility (or facilities)")
    return [f.strip() for f in raw.split(",") if f.strip()] if isinstance(raw, str) else [str(f) for f in raw]


def _inventory(session: _Session, options: dict, params: dict, since: str | None) -> Iterator[dict]:
    """Stock per facility: a snapshot, so `since` is ignored unless a dataset explicitly asks for updatedSinceInMinutes
    or names itemTypeSKUs. A wide window stands in for "everything", as the endpoint requires one or the other."""
    payload = dict(params)
    if "itemTypeSKUs" not in payload and "updatedSinceInMinutes" not in payload:
        payload["updatedSinceInMinutes"] = opt_int(options, "inventory_full_minutes", 525600, 1)
    for facility in _facilities(options):
        body = session.post(SNAPSHOT, payload, facility=facility)
        for snap in body.get("inventorySnapshots") or []:
            yield {"facility": facility, **snap}


def run(client: Client, options: dict, resource: str, params: dict, since: str | None) -> Iterator[dict]:
    session = _Session(client, options)
    if resource == "sale_orders":
        yield from _sale_orders(session, options, params, since)
    else:
        yield from _inventory(session, options, params, since)


PRESET = Preset("unicommerce", run, RESOURCES, min_interval=0.2)
