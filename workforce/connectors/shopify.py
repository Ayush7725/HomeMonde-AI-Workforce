"""`shopify`: Admin REST API, cursor pagination through the Link header.

Options: shop (the myshopify domain), api_version (default 2024-10), and either token (a static token from an app
created in the store admin) or client_id + client_secret (a Dev Dashboard app, whose tokens last 24 hours: minted through
the client credentials grant, cached, and minted again once on a 401).
Rate: the leaky bucket (40 calls, 2/s leak on standard plans) is watched through X-Shopify-Shop-Api-Call-Limit, and we
pause before it fills; a 429 that still gets through is retried after its Retry-After."""
from __future__ import annotations

import re
import urllib.parse
from collections.abc import Iterator

from .core import (TOKENS, AuthError, Client, ConnectorError, PageGuard, Preset, RetryableError, link_next, require,
                   same_host, with_query)

RESOURCES = ("orders.line_items", "refunds.line_items", "inventory_levels", "products.variants")
DEFAULT_VERSION = "2024-10"
ITEM_BATCH = 50  # inventory_levels accepts at most 50 inventory_item_ids per call
_SHOP = re.compile(r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$")
_VERSION = re.compile(r"^(\d{4}-\d{2}|unstable)$")


def _base(options: dict) -> str:
    require(options, "shop", preset="shopify")
    if not options.get("token") and not (options.get("client_id") and options.get("client_secret")):
        raise ConnectorError("shopify: missing option(s): token (or client_id and client_secret)")
    shop = str(options["shop"]).strip().lower().removeprefix("https://").rstrip("/")
    if "." not in shop:
        shop += ".myshopify.com"
    if not _SHOP.match(shop):
        raise ConnectorError("shopify: option shop must be the store's myshopify domain, like example.myshopify.com")
    version = str(options.get("api_version", DEFAULT_VERSION))
    if not _VERSION.match(version):
        raise ConnectorError("shopify: option api_version must look like 2024-10")
    return f"https://{shop}/admin/api/{version}"


class _Auth:
    """The access token: static, or minted from the app's client credentials."""

    def __init__(self, client: Client, base: str, options: dict):
        self.client = client
        self.static = options.get("token")
        self.shop_url = base.split("/admin/")[0]
        self.form = {"grant_type": "client_credentials", "client_id": options.get("client_id"),
                     "client_secret": options.get("client_secret")}
        self.key = TOKENS.key("shopify", self.shop_url, str(self.form["client_id"]), str(self.form["client_secret"]))

    def value(self) -> str:
        if self.static:
            return self.client.secret(self.static)
        cached = TOKENS.get(self.key)
        if cached:
            return self.client.secret(cached)
        try:
            resp = self.client.request("POST", f"{self.shop_url}/admin/oauth/access_token", archive=False,
                                       body=urllib.parse.urlencode(self.form).encode(),
                                       headers={"Content-Type": "application/x-www-form-urlencoded",
                                                "Accept": "application/json"})
        except RetryableError:
            raise
        except ConnectorError:
            raise ConnectorError("shopify: the store refused the app's client credentials; check the client id and "
                                 "secret, and that the app is installed on this store") from None
        data = self.client.json(resp) or {}
        token = data.get("access_token")
        if not token:
            raise ConnectorError("shopify: the token request answered without an access token")
        self.client.secret(token)
        TOKENS.put(self.key, token, float(data.get("expires_in") or 86399) - 300)
        return token

    def refresh(self) -> bool:
        """Forget a minted token. False when the token is static, so asking again cannot help."""
        if self.static:
            return False
        TOKENS.drop(self.key)
        return True


def _pages(client: Client, base: str, auth: _Auth, path: str, query: dict, key: str) -> Iterator[list]:
    """Follow rel="next" to the end, yielding each page's record list."""
    guard = PageGuard("shopify")
    url = with_query(f"{base}/{path}", query)
    while url:
        for retry in (True, False):
            headers = {"X-Shopify-Access-Token": auth.value(), "Accept": "application/json"}
            try:
                resp, body = client.get_json(url, headers)
                break
            except AuthError as e:
                if not retry or e.status != 401 or not auth.refresh():
                    raise
        guard.check(url)
        _respect_bucket(client, resp.header("x-shopify-shop-api-call-limit"))
        if not isinstance(body, dict):
            raise ConnectorError(f"shopify: {path} returned an unexpected response shape")
        yield body.get(key) or []
        url = link_next(resp.header("link"))
        if url and not same_host(url, base):
            raise ConnectorError("shopify: next-page link points at another host; refusing to send the token there")


def _respect_bucket(client: Client, header) -> None:
    m = re.match(r"(\d+)/(\d+)", str(header or ""))
    if m and int(m.group(1)) >= int(m.group(2)) - 5:
        client.sleep(2.0)


def _order_query(params: dict, since: str | None, **extra) -> dict:
    return {"status": "any", "limit": 250, **extra, **({"updated_at_min": since} if since else {}), **params}


def _orders_line_items(client, base, auth, params, since) -> Iterator[dict]:
    for orders in _pages(client, base, auth, "orders.json", _order_query(params, since), "orders"):
        for o in orders:
            ship = o.get("shipping_address") or {}
            head = {
                "order_id": o.get("id"), "order_name": o.get("name"), "created_at": o.get("created_at"),
                "processed_at": o.get("processed_at"), "updated_at": o.get("updated_at"),
                "cancelled_at": o.get("cancelled_at"), "cancel_reason": o.get("cancel_reason"),
                "financial_status": o.get("financial_status"), "fulfillment_status": o.get("fulfillment_status"),
                "currency": o.get("currency"), "source_name": o.get("source_name"), "tags": o.get("tags"),
                "test": o.get("test"), "order_total_price": o.get("total_price"),
                "shipping_city": ship.get("city"), "shipping_province": ship.get("province"),
                "shipping_zip": ship.get("zip"), "shipping_country": ship.get("country"),
                "shipping_country_code": ship.get("country_code"),
            }
            for li in o.get("line_items") or []:
                yield {
                    **head,
                    "line_item_id": li.get("id"), "sku": li.get("sku"), "variant_id": li.get("variant_id"),
                    "product_id": li.get("product_id"), "title": li.get("title"), "quantity": li.get("quantity"),
                    "price": li.get("price"), "total_discount": li.get("total_discount"),
                    "discount_allocated": _sum(li.get("discount_allocations"), "amount"),
                    "tax": _sum(li.get("tax_lines"), "price"),
                    "line_fulfillment_status": li.get("fulfillment_status"),
                    "fulfillable_quantity": li.get("fulfillable_quantity"),
                }


def _sum(items, field: str):
    """Add up money strings ('12.50') without float dust; None when there is nothing to add."""
    total = None
    for it in items or []:
        try:
            cents = round(float(it.get(field)) * 100)
        except (TypeError, ValueError):
            continue
        total = (total or 0) + cents
    return None if total is None else f"{total / 100:.2f}"


def _refunds_line_items(client, base, auth, params, since) -> Iterator[dict]:
    query = _order_query(params, since, fields="id,name,updated_at,refunds")
    for orders in _pages(client, base, auth, "orders.json", query, "orders"):
        for o in orders:
            for r in o.get("refunds") or []:
                for rli in r.get("refund_line_items") or []:
                    li = rli.get("line_item") or {}
                    yield {
                        "order_id": o.get("id"), "order_name": o.get("name"), "order_updated_at": o.get("updated_at"),
                        "refund_id": r.get("id"), "created_at": r.get("created_at"),
                        "processed_at": r.get("processed_at"), "refund_line_item_id": rli.get("id"),
                        "line_item_id": rli.get("line_item_id"), "sku": li.get("sku"),
                        "quantity": rli.get("quantity"), "subtotal": rli.get("subtotal"),
                        "total_tax": rli.get("total_tax"), "restock_type": rli.get("restock_type"),
                        "location_id": rli.get("location_id"),
                    }


def _products_variants(client, base, auth, params, since) -> Iterator[dict]:
    query = {"limit": 250, **({"updated_at_min": since} if since else {}), **params}
    for products in _pages(client, base, auth, "products.json", query, "products"):
        for p in products:
            for v in p.get("variants") or []:
                yield {
                    "product_id": p.get("id"), "variant_id": v.get("id"), "sku": v.get("sku"),
                    "title": v.get("title"), "product_title": p.get("title"), "product_type": p.get("product_type"),
                    "vendor": p.get("vendor"), "status": p.get("status"), "price": v.get("price"),
                    "compare_at_price": v.get("compare_at_price"), "barcode": v.get("barcode"),
                    "inventory_item_id": v.get("inventory_item_id"), "updated_at": v.get("updated_at"),
                    "product_updated_at": p.get("updated_at"),
                }


def _inventory_levels(client, base, auth, params, since) -> Iterator[dict]:
    """Every level of every variant: a snapshot, so `since` is deliberately ignored. A stock change does not touch the
    product, so filtering either step by watermark would silently drop SKUs from a snapshot dataset."""
    items: dict[int, dict] = {}
    for products in _pages(client, base, auth, "products.json", {"limit": 250, "fields": "id,variants"}, "products"):
        for p in products:
            for v in p.get("variants") or []:
                if v.get("inventory_item_id"):
                    items[v["inventory_item_id"]] = {"sku": v.get("sku"), "variant_id": v.get("id"),
                                                     "product_id": p.get("id")}
    ids = list(items)
    for i in range(0, len(ids), ITEM_BATCH):
        query = {"inventory_item_ids": ",".join(str(x) for x in ids[i:i + ITEM_BATCH]), "limit": 250, **params}
        for levels in _pages(client, base, auth, "inventory_levels.json", query, "inventory_levels"):
            for lv in levels:
                yield {
                    **items.get(lv.get("inventory_item_id"), {"sku": None, "variant_id": None, "product_id": None}),
                    "inventory_item_id": lv.get("inventory_item_id"), "location_id": lv.get("location_id"),
                    "available": lv.get("available"), "updated_at": lv.get("updated_at"),
                }


_HANDLERS = {"orders.line_items": _orders_line_items, "refunds.line_items": _refunds_line_items,
             "products.variants": _products_variants, "inventory_levels": _inventory_levels}


def run(client: Client, options: dict, resource: str, params: dict, since: str | None) -> Iterator[dict]:
    base = _base(options)
    yield from _HANDLERS[resource](client, base, _Auth(client, base, options), params, since)


PRESET = Preset("shopify", run, RESOURCES)
