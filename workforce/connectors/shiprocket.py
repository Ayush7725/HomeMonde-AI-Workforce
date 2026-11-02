"""`shiprocket`: the external API, with a login token cached for its validity and refreshed once on a 401.

Options: email, password; optional lookback_days (45), per_page (100), include_pii (false).

Shiprocket filters orders by creation date only, while a shipment keeps changing for weeks after that (delivered, RTO),
so every pull goes back `lookback_days` before the watermark. Rows must therefore be upserted on their key.
Customer name, phone, email and street address are dropped unless include_pii is true: pincode and city are enough
for courier and RTO analysis, and the rest is personal data the workforce has no use for."""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import timedelta

from .core import (TOKENS, AuthError, Client, ConnectorError, PageGuard, Preset, dig, flatten, opt_int, parse_iso,
                   require, with_query)

RESOURCES = ("shipments", "orders", "returns")
BASE = "https://apiv2.shiprocket.in"
TOKEN_TTL = 9 * 24 * 3600  # tokens live 10 days; refresh a day early
_PII = re.compile(r"(?i)phone|mobile|e?mail|address|customer_name|billing_name|shipping_name|name_of_customer")


class _Session:
    def __init__(self, client: Client, options: dict):
        require(options, "email", "password", preset="shiprocket")
        self.client = client
        self.base = BASE
        self.email = options["email"]
        self.password = client.secret(options["password"])
        self.key = TOKENS.key("shiprocket", self.base, self.email, self.password)

    def token(self) -> str:
        cached = TOKENS.get(self.key)
        if cached:
            return self.client.secret(cached)
        body = json.dumps({"email": self.email, "password": self.password}).encode()
        try:
            resp = self.client.request("POST", f"{self.base}/v1/external/auth/login", body=body, archive=False,
                                       headers={"Content-Type": "application/json", "Accept": "application/json"})
        except AuthError as e:
            raise AuthError("shiprocket: login was refused; check the API user's email and password", e.status) from None
        token = (self.client.json(resp) or {}).get("token")
        if not token:
            raise ConnectorError("shiprocket: login answered without a token")
        self.client.secret(token)
        TOKENS.put(self.key, token, TOKEN_TTL)
        return token

    def get(self, url: str):
        """GET with the token, logging in again once if it was rejected."""
        for retry in (True, False):
            headers = {"Authorization": f"Bearer {self.token()}", "Accept": "application/json"}
            try:
                return self.client.get_json(url, headers)
            except AuthError as e:
                if not retry or e.status != 401:
                    raise
                TOKENS.drop(self.key)


def _pages(session: _Session, path: str, query: dict) -> Iterator[list]:
    guard = PageGuard("shiprocket")
    page = 1
    while True:
        resp, body = session.get(with_query(f"{session.base}{path}", {**query, "page": page}))
        guard.check(resp.body)
        data = (body or {}).get("data") if isinstance(body, dict) else body
        if not data or not isinstance(data, list):
            return
        yield data
        total = dig(body, "meta.pagination.total_pages") if isinstance(body, dict) else None
        if isinstance(total, int) and page >= total:
            return
        page += 1


def _window(client: Client, options: dict, params: dict, since: str | None) -> dict:
    query = {"per_page": opt_int(options, "per_page", 100, 1)}
    start = parse_iso(since)
    if start:
        start -= timedelta(days=opt_int(options, "lookback_days", 45))
        query["from"] = start.date().isoformat()
        query["to"] = client.now().date().isoformat()
    return {**query, **params}


def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return None


def _shipment_rows(orders: list) -> Iterator[dict]:
    for o in orders:
        awb_data = o.get("awb_data") or {}
        charges = awb_data.get("charges") or {}
        others = o.get("others") or {}
        for s in o.get("shipments") or []:
            yield {
                "shipment_id": s.get("id"), "awb": _first(s, "awb", "awb_code") or awb_data.get("awb"),
                "order_id": o.get("id"), "channel_order_id": o.get("channel_order_id"),
                "channel_name": o.get("channel_name"), "courier": _first(s, "courier", "courier_name"),
                "status": _first(s, "status") or o.get("status"), "status_code": o.get("status_code"),
                "order_created_at": o.get("created_at"), "updated_at": o.get("updated_at"),
                "pickup_scheduled_date": s.get("pickup_scheduled_date"),
                "pickup_date": _first(s, "pickedup_timestamp", "pickup_date", "pickup_generated_date"),
                "shipped_date": _first(s, "shipped_date", "shipped_at"),
                "delivered_date": _first(s, "delivered_date") or o.get("delivered_date"),
                "edd": _first(s, "etd", "edd") or o.get("etd"),
                "is_rto": _first(s, "is_rto") if s.get("is_rto") is not None else o.get("is_rto"),
                "rto_initiated_date": _first(s, "rto_initiated_date"), "rto_delivered_date": _first(s, "rto_delivered_date"),
                "pincode": _first(o, "customer_pincode") or others.get("shipping_pincode"),
                "city": o.get("customer_city"), "state": o.get("customer_state"),
                "payment_method": o.get("payment_method"), "total": o.get("total"),
                "weight": s.get("weight"), "applied_weight": _first(charges, "applied_weight") or awb_data.get("applied_weight"),
                "charged_weight": _first(charges, "charged_weight") or awb_data.get("charged_weight"),
                "freight_charges": charges.get("freight_charges"), "cod_charges": charges.get("cod_charges"),
                "rto_charges": _first(charges, "applied_weight_amount_rto", "charged_weight_amount_rto"),
                "zone": charges.get("zone"),
            }


def _line_rows(orders: list, include_pii: bool) -> Iterator[dict]:
    """One row per product of an order or return, with the order's own scalar fields beside it."""
    for o in orders:
        head = {k: v for k, v in o.items() if k not in ("products", "shipments", "awb_data", "others", "order_items")}
        if not include_pii:  # lists of objects are dropped too: they would carry personal data inside JSON text
            head = {k: v for k, v in head.items() if not isinstance(v, list)}
        head = flatten(head)
        if not include_pii:
            head = {k: v for k, v in head.items() if not _PII.search(k)}
        head["order_id"] = o.get("id", head.get("order_id"))
        products = o.get("products") or o.get("order_items") or []
        if not products:
            yield head
            continue
        for p in products:
            yield {
                **head,
                "line_id": p.get("id"), "sku": _first(p, "channel_sku", "sku"),
                "product_name": _first(p, "name", "product_name"), "quantity": _first(p, "quantity", "units"),
                "selling_price": _first(p, "selling_price", "price"), "discount": p.get("discount"),
                "tax": _first(p, "tax_percentage", "tax"), "hsn": p.get("hsn"),
            }


def run(client: Client, options: dict, resource: str, params: dict, since: str | None) -> Iterator[dict]:
    session = _Session(client, options)
    include_pii = str(options.get("include_pii", "false")).lower() == "true"
    query = _window(client, options, params, since)
    path = "/v1/external/orders/processing/return" if resource == "returns" else "/v1/external/orders"
    for page in _pages(session, path, query):
        yield from (_shipment_rows(page) if resource == "shipments" else _line_rows(page, include_pii))


PRESET = Preset("shiprocket", run, RESOURCES, min_interval=0.25)
