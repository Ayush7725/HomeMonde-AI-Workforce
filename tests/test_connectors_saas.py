"""The named presets against recorded-style responses: Shopify, Shiprocket, Amazon SP-API, Unicommerce, Meta Ads."""
import gzip
import json

import pytest

from connectors_fakes import pull, reply
from workforce.connectors import AuthError, ConnectorError, RetryableError, clear_token_cache
from workforce.connectors.amazon_sp import parse_flat_file


@pytest.fixture(autouse=True)
def _fresh_tokens():
    clear_token_cache()
    yield
    clear_token_cache()


def assert_scalar_rows(rows):
    for row in rows:
        for k, v in row.items():
            assert isinstance(k, str) and (v is None or type(v) in (str, int, float)), (k, v)


def assert_never_leaks(run, *secrets):
    """No credential in rows, archived URLs, archived bodies or the error."""
    blobs = [p.url for p in run.pages] + [p.body.decode("latin-1") for p in run.pages] + [json.dumps(r) for r in run.rows]
    if run.error:
        blobs += [str(run.error), repr(run.error)]
    for secret in secrets:
        assert not any(secret in b for b in blobs), f"{secret} leaked"


# ---------------------------------------------------------------- shopify

SHOP = {"shop": "homemonde.myshopify.com", "token": "shpat_SECRET_abc123"}
ORDER = {
    "id": 5001, "name": "#1001", "created_at": "2026-10-01T10:00:00+05:30", "updated_at": "2026-10-02T11:00:00+05:30",
    "processed_at": "2026-10-01T10:00:00+05:30", "cancelled_at": None, "financial_status": "paid",
    "fulfillment_status": "partial", "currency": "INR", "source_name": "web", "tags": "vip, curtains", "test": False,
    "total_price": "2598.00",
    "shipping_address": {"city": "Jaipur", "province": "Rajasthan", "zip": "302001", "country": "India",
                         "country_code": "IN", "phone": "+919999999999", "name": "A Customer"},
    "line_items": [
        {"id": 1, "sku": "CUR-BLU-7", "variant_id": 11, "product_id": 21, "title": "Blue Curtain", "quantity": 2,
         "price": "1299.00", "total_discount": "100.00", "fulfillment_status": "fulfilled", "fulfillable_quantity": 0,
         "discount_allocations": [{"amount": "60.10"}, {"amount": "39.90"}], "tax_lines": [{"price": "120.50"}]},
        {"id": 2, "sku": "BED-RED-Q", "variant_id": 12, "product_id": 22, "title": "Red Bedsheet", "quantity": 1,
         "price": "999.00", "total_discount": "0.00", "fulfillment_status": None, "fulfillable_quantity": 1},
    ],
    "refunds": [{"id": 900, "created_at": "2026-10-05T09:00:00+05:30", "processed_at": "2026-10-05T09:01:00+05:30",
                 "refund_line_items": [{"id": 77, "line_item_id": 1, "quantity": 1, "subtotal": 1199.0, "total_tax": 60.25,
                                        "restock_type": "return", "location_id": 3, "line_item": {"sku": "CUR-BLU-7"}}]},
                {"id": 901, "created_at": "2026-10-06T09:00:00+05:30", "refund_line_items": []}],
}


def test_shopify_orders_one_row_per_line_item():
    run = pull("shopify", SHOP, "orders.line_items", ("orders.json", reply({"orders": [ORDER]})))
    assert len(run.rows) == 2
    first = run.rows[0]
    assert first["order_id"] == 5001 and first["order_name"] == "#1001" and first["line_item_id"] == 1
    assert first["sku"] == "CUR-BLU-7" and first["quantity"] == 2 and first["price"] == "1299.00"
    assert first["created_at"] == "2026-10-01T10:00:00+05:30" and first["cancelled_at"] is None
    assert first["financial_status"] == "paid" and first["fulfillment_status"] == "partial"
    assert first["line_fulfillment_status"] == "fulfilled" and first["currency"] == "INR"
    assert first["shipping_city"] == "Jaipur" and first["shipping_province"] == "Rajasthan"
    assert first["shipping_zip"] == "302001" and first["shipping_country"] == "India"
    assert first["source_name"] == "web" and first["tags"] == "vip, curtains" and first["test"] == "false"
    assert first["discount_allocated"] == "100.00" and first["tax"] == "120.50"
    assert run.rows[1]["discount_allocated"] is None
    assert_scalar_rows(run.rows)


def test_shopify_rows_carry_no_customer_contact_details():
    run = pull("shopify", SHOP, "orders.line_items", ("orders.json", reply({"orders": [ORDER]})))
    assert "+919999999999" not in json.dumps(run.rows) and "A Customer" not in json.dumps(run.rows)


def test_shopify_request_shape_and_header_only_token():
    run = pull("shopify", SHOP, "orders.line_items", ("orders.json", reply({"orders": []})), since="2026-10-01T00:00:00Z")
    call = run.http.calls[0]
    assert call.url.startswith("https://homemonde.myshopify.com/admin/api/2024-10/orders.json?")
    assert call.query == {"status": "any", "limit": "250", "updated_at_min": "2026-10-01T00:00:00Z"}
    assert call.headers["X-Shopify-Access-Token"] == SHOP["token"] and SHOP["token"] not in call.url


def test_shopify_first_run_sends_no_watermark_and_version_is_configurable():
    run = pull("shopify", {**SHOP, "api_version": "2026-07"}, "orders.line_items", ("/2026-07/orders.json", reply({"orders": []})))
    assert "updated_at_min" not in run.http.calls[0].query


def test_shopify_follows_link_header_exactly():
    # page_info links carry their own query; nothing may be added to them or Shopify answers 400.
    nxt = "https://homemonde.myshopify.com/admin/api/2024-10/orders.json?limit=250&page_info=abc"
    run = pull("shopify", SHOP, "orders.line_items",
               ("orders.json", reply({"orders": [ORDER]}, headers={"Link": f'<{nxt}>; rel="next"'})),
               ("page_info=abc", reply({"orders": [ORDER]})), since="2026-10-01T00:00:00Z")
    assert len(run.rows) == 4 and run.http.calls[1].url == nxt


def test_shopify_429_waits_for_retry_after():
    run = pull("shopify", SHOP, "orders.line_items", ("orders.json", reply(status=429, raw=b"{}", headers={"Retry-After": "2.0"})),
               ("orders.json", reply({"orders": []})))
    assert run.sleeps == [2.0]


def test_shopify_pauses_before_the_bucket_fills():
    run = pull("shopify", SHOP, "orders.line_items",
               ("orders.json", reply({"orders": []}, headers={"X-Shopify-Shop-Api-Call-Limit": "38/40"})))
    assert run.sleeps == [2.0]
    run = pull("shopify", SHOP, "orders.line_items",
               ("orders.json", reply({"orders": []}, headers={"X-Shopify-Shop-Api-Call-Limit": "10/40"})))
    assert run.sleeps == []


def test_shopify_refund_rows():
    run = pull("shopify", SHOP, "refunds.line_items", ("orders.json", reply({"orders": [ORDER]})), since="2026-10-01T00:00:00Z")
    assert run.rows == [{
        "order_id": 5001, "order_name": "#1001", "order_updated_at": "2026-10-02T11:00:00+05:30", "refund_id": 900,
        "created_at": "2026-10-05T09:00:00+05:30", "processed_at": "2026-10-05T09:01:00+05:30",
        "refund_line_item_id": 77, "line_item_id": 1, "sku": "CUR-BLU-7", "quantity": 1, "subtotal": 1199.0,
        "total_tax": 60.25, "restock_type": "return", "location_id": 3,
    }]
    q = run.http.calls[0].query
    assert q["status"] == "any" and q["updated_at_min"] == "2026-10-01T00:00:00Z" and "refunds" in q["fields"]


def test_shopify_products_variants():
    product = {"id": 21, "title": "Blue Curtain", "product_type": "Curtains", "vendor": "HomeMonde", "status": "active",
               "updated_at": "2026-09-01T00:00:00+05:30",
               "variants": [{"id": 11, "sku": "CUR-BLU-7", "title": "7ft", "price": "1299.00", "inventory_item_id": 31,
                             "updated_at": "2026-09-02T00:00:00+05:30"},
                            {"id": 12, "sku": "CUR-BLU-9", "title": "9ft", "price": "1599.00", "inventory_item_id": 32}]}
    run = pull("shopify", SHOP, "products.variants", ("products.json", reply({"products": [product]})), since="2026-10-01T00:00:00Z")
    assert [r["variant_id"] for r in run.rows] == [11, 12]
    r = run.rows[0]
    assert (r["product_id"], r["sku"], r["title"], r["product_type"], r["price"], r["inventory_item_id"]) == \
        (21, "CUR-BLU-7", "7ft", "Curtains", "1299.00", 31)
    assert run.http.calls[0].query["updated_at_min"] == "2026-10-01T00:00:00Z"
    assert "status" not in run.http.calls[0].query


def test_shopify_inventory_joins_sku_and_batches_item_ids():
    variants = [{"id": 1000 + i, "sku": f"S{i}", "inventory_item_id": 2000 + i} for i in range(60)]
    run = pull("shopify", SHOP, "inventory_levels",
               ("products.json", reply({"products": [{"id": 1, "variants": variants}]})),
               ("inventory_levels.json", reply({"inventory_levels": [{"inventory_item_id": 2000, "location_id": 5, "available": 12, "updated_at": "2026-10-01T00:00:00Z"}]})),
               ("inventory_levels.json", reply({"inventory_levels": [{"inventory_item_id": 2059, "location_id": 5, "available": None, "updated_at": "2026-10-01T00:00:00Z"}]})),
               since="2026-10-01T00:00:00Z")
    assert run.rows[0] == {"sku": "S0", "variant_id": 1000, "product_id": 1, "inventory_item_id": 2000, "location_id": 5,
                           "available": 12, "updated_at": "2026-10-01T00:00:00Z"}
    assert run.rows[1]["sku"] == "S59" and run.rows[1]["available"] is None
    assert len(run.http.calls[1].query["inventory_item_ids"].split(",")) == 50
    assert len(run.http.calls[2].query["inventory_item_ids"].split(",")) == 10
    # A snapshot: the watermark must not narrow it, or SKUs drop out of the day's stock picture.
    assert all("updated_at_min" not in c.query for c in run.http.calls)


@pytest.mark.parametrize("shop", ["evil.example.com", "foo.myshopify.com.evil.example", "a b.myshopify.com"])
def test_shopify_refuses_a_shop_that_is_not_a_myshopify_domain(shop):
    run = pull("shopify", {**SHOP, "shop": shop}, "orders.line_items", expect=ConnectorError)
    assert run.http.calls == []


def test_shopify_accepts_a_bare_shop_name():
    run = pull("shopify", {**SHOP, "shop": "homemonde"}, "orders.line_items", ("homemonde.myshopify.com", reply({"orders": []})))
    assert run.rows == []


def test_shopify_refuses_next_link_to_another_host():
    run = pull("shopify", SHOP, "orders.line_items",
               ("orders.json", reply({"orders": []}, headers={"Link": '<https://evil.example/o>; rel="next"'})), expect=ConnectorError)
    assert len(run.http.calls) == 1


def test_shopify_token_never_leaks():
    token = SHOP["token"]
    run = pull("shopify", SHOP, "orders.line_items", ("orders.json", reply(status=401, raw=f"bad {token}".encode())), expect=AuthError)
    assert token not in str(run.error) and token not in run.pages[0].url


SHOP_APP = {"shop": "homemonde.myshopify.com", "client_id": "cid-123456", "client_secret": "shpss_APP_SECRET"}
SHOP_MINT = ("/admin/oauth/access_token", reply({"access_token": "shpat_MINTED_1", "scope": "read_orders", "expires_in": 86399}))


def test_shopify_dev_dashboard_app_mints_its_token():
    run = pull("shopify", SHOP_APP, "orders.line_items", SHOP_MINT, ("orders.json", reply({"orders": []})))
    mint, call = run.http.calls
    assert mint.method == "POST" and mint.form == {"grant_type": "client_credentials", "client_id": "cid-123456",
                                                   "client_secret": "shpss_APP_SECRET"}
    assert call.headers["X-Shopify-Access-Token"] == "shpat_MINTED_1"
    assert len(run.pages) == 1 and "oauth" not in run.pages[0].url  # the token exchange is never archived
    assert_never_leaks(run, "shpss_APP_SECRET", "shpat_MINTED_1")


def test_shopify_minted_token_is_cached_between_fetches():
    pull("shopify", SHOP_APP, "orders.line_items", SHOP_MINT, ("orders.json", reply({"orders": []})))
    run = pull("shopify", SHOP_APP, "orders.line_items", ("orders.json", reply({"orders": []})))
    assert run.http.calls[0].headers["X-Shopify-Access-Token"] == "shpat_MINTED_1"


def test_shopify_minted_token_is_replaced_once_on_401():
    fresh = ("/admin/oauth/access_token", reply({"access_token": "shpat_MINTED_2", "expires_in": 86399}))
    run = pull("shopify", SHOP_APP, "orders.line_items", SHOP_MINT, ("orders.json", reply(status=401, raw=b"")), fresh,
               ("orders.json", reply({"orders": []})))
    assert run.http.calls[3].headers["X-Shopify-Access-Token"] == "shpat_MINTED_2"
    run = pull("shopify", {**SHOP_APP, "client_id": "other-id"}, "orders.line_items", SHOP_MINT, ("orders.json", reply(status=401, raw=b"")),
               fresh, ("orders.json", reply(status=401, raw=b"")), expect=AuthError)
    assert len(run.http.calls) == 4


def test_shopify_static_token_gets_no_retry_on_401():
    run = pull("shopify", SHOP, "orders.line_items", ("orders.json", reply(status=401, raw=b"")), expect=AuthError)
    assert len(run.http.calls) == 1


@pytest.mark.parametrize("status,error,text", [(400, ConnectorError, "refused"), (500, RetryableError, "HTTP 500")])
def test_shopify_token_request_failures(status, error, text):
    script = [("/admin/oauth/access_token", reply(status=status, raw=b"echo shpss_APP_SECRET"))] * (5 if status >= 500 else 1)
    run = pull("shopify", SHOP_APP, "orders.line_items", *script, expect=error)
    assert text in str(run.error)
    assert_never_leaks(run, "shpss_APP_SECRET")


def test_shopify_missing_options():
    run = pull("shopify", {"shop": "x"}, "orders.line_items", expect=ConnectorError)
    assert "token" in str(run.error)


# ---------------------------------------------------------------- shiprocket

SR = {"email": "ops@homemonde.com", "password": "sr-PASSWORD-1"}
LOGIN = ("auth/login", reply({"token": "sr-TOKEN-1"}))
SR_ORDER = {
    "id": 7001, "channel_order_id": "#1001", "channel_name": "Shopify", "customer_name": "A Customer",
    "customer_email": "a@b.example", "customer_phone": "9999999999", "customer_address": "1 MI Road",
    "customer_city": "Jaipur", "customer_state": "Rajasthan", "customer_pincode": "302001", "status": "DELIVERED",
    "status_code": 7, "payment_method": "cod", "total": 1299.0, "created_at": "01 Oct 2026, 10:15 AM",
    "updated_at": "05 Oct 2026, 06:00 PM", "activities": [{"note": "called A Customer"}],
    "pickup_address_detail": {"phone": "8888888888", "city": "Jaipur"},
    "products": [{"id": 1, "channel_sku": "CUR-BLU-7", "name": "Blue Curtain", "quantity": 2, "selling_price": 649.5},
                 {"id": 2, "channel_sku": "BED-RED-Q", "name": "Red Bedsheet", "quantity": 1, "price": 999}],
    "shipments": [{"id": 8001, "awb": "AWB123", "courier": "Delhivery", "weight": 1.5, "pickup_scheduled_date": "2026-10-01 18:00:00",
                   "pickedup_timestamp": "2026-10-02 10:00:00", "shipped_date": "2026-10-02 12:00:00",
                   "delivered_date": "2026-10-05 17:00:00", "rto_initiated_date": None, "is_rto": False}],
    "awb_data": {"awb": "AWB123", "charges": {"zone": "z_b", "freight_charges": "95.5", "cod_charges": "40",
                                              "applied_weight": "1.5", "charged_weight": "2"}},
}


def test_shiprocket_shipment_rows():
    run = pull("shiprocket", SR, "shipments", LOGIN, ("external/orders", reply({"data": [SR_ORDER], "meta": {"pagination": {"total_pages": 1}}})))
    r = run.rows[0]
    assert (r["awb"], r["shipment_id"], r["order_id"], r["channel_order_id"], r["courier"]) == ("AWB123", 8001, 7001, "#1001", "Delhivery")
    assert (r["status"], r["pickup_date"], r["shipped_date"], r["delivered_date"]) == \
        ("DELIVERED", "2026-10-02 10:00:00", "2026-10-02 12:00:00", "2026-10-05 17:00:00")
    assert (r["is_rto"], r["rto_initiated_date"], r["pincode"], r["weight"], r["freight_charges"]) == ("false", None, "302001", 1.5, "95.5")
    assert run.http.calls[1].headers["Authorization"] == "Bearer sr-TOKEN-1"
    assert_scalar_rows(run.rows)


def test_shiprocket_order_rows_are_per_line_and_drop_personal_data():
    run = pull("shiprocket", SR, "orders", LOGIN, ("external/orders", reply({"data": [SR_ORDER], "meta": {"pagination": {"total_pages": 1}}})))
    assert [r["sku"] for r in run.rows] == ["CUR-BLU-7", "BED-RED-Q"]
    assert run.rows[0]["order_id"] == 7001 and run.rows[0]["quantity"] == 2 and run.rows[1]["selling_price"] == 999
    assert run.rows[0]["customer_city"] == "Jaipur" and run.rows[0]["customer_pincode"] == "302001"
    text = json.dumps(run.rows)
    for private in ("A Customer", "a@b.example", "9999999999", "1 MI Road", "8888888888"):
        assert private not in text
    assert_scalar_rows(run.rows)


def test_shiprocket_personal_data_only_on_request():
    run = pull("shiprocket", {**SR, "include_pii": True}, "orders", LOGIN, ("external/orders", reply({"data": [SR_ORDER], "meta": {"pagination": {"total_pages": 1}}})))
    assert run.rows[0]["customer_name"] == "A Customer"


def test_shiprocket_returns_endpoint():
    ret = {"id": 9001, "channel_order_id": "#1001", "status": "RETURN DELIVERED", "customer_phone": "9999999999",
           "products": [{"id": 3, "sku": "CUR-BLU-7", "quantity": 1}]}
    run = pull("shiprocket", SR, "returns", LOGIN, ("/v1/external/orders/processing/return", reply({"data": [ret], "meta": {"pagination": {"total_pages": 1}}})))
    assert run.rows[0]["order_id"] == 9001 and run.rows[0]["sku"] == "CUR-BLU-7" and "customer_phone" not in run.rows[0]


def test_shiprocket_paginates_by_total_pages():
    meta = lambda n: {"pagination": {"total_pages": n, "current_page": 1}}  # noqa: E731
    run = pull("shiprocket", SR, "orders", LOGIN,
               ("page=1", reply({"data": [{"id": 1}], "meta": meta(2)})), ("page=2", reply({"data": [{"id": 2}], "meta": meta(2)})))
    assert [r["order_id"] for r in run.rows] == [1, 2] and run.http.calls[1].query["per_page"] == "100"


def test_shiprocket_stops_on_empty_data_without_meta():
    run = pull("shiprocket", SR, "orders", LOGIN, ("page=1", reply({"data": [{"id": 1}]})), ("page=2", reply({"data": []})))
    assert len(run.rows) == 1


def test_shiprocket_goes_back_before_the_watermark_because_shipments_keep_changing():
    run = pull("shiprocket", SR, "shipments", LOGIN, ("external/orders", reply({"data": []})), since="2026-10-20T00:00:00Z")
    assert run.http.calls[1].query["from"] == "2026-09-05" and run.http.calls[1].query["to"] == "2026-11-02"
    run = pull("shiprocket", {**SR, "lookback_days": 0}, "shipments", ("external/orders", reply({"data": []})), since="2026-10-20T00:00:00Z")
    assert run.http.calls[0].query["from"] == "2026-10-20"


def test_shiprocket_login_is_cached_between_fetches():
    pull("shiprocket", SR, "orders", LOGIN, ("external/orders", reply({"data": []})))
    run = pull("shiprocket", SR, "orders", ("external/orders", reply({"data": []})))
    assert len(run.http.calls) == 1 and run.http.calls[0].headers["Authorization"] == "Bearer sr-TOKEN-1"


def test_shiprocket_cache_is_per_credential():
    pull("shiprocket", SR, "orders", LOGIN, ("external/orders", reply({"data": []})))
    run = pull("shiprocket", {**SR, "email": "other@x.example"}, "orders", ("auth/login", reply({"token": "other-TOKEN"})),
               ("external/orders", reply({"data": []})))
    assert run.http.calls[1].headers["Authorization"] == "Bearer other-TOKEN"


def test_shiprocket_refreshes_once_on_401():
    pull("shiprocket", SR, "orders", LOGIN, ("external/orders", reply({"data": []})))
    run = pull("shiprocket", SR, "orders", ("external/orders", reply(status=401, raw=b"expired")),
               ("auth/login", reply({"token": "sr-TOKEN-2"})), ("external/orders", reply({"data": [{"id": 1}]})),
               ("external/orders", reply({"data": []})))
    assert run.http.calls[2].headers["Authorization"] == "Bearer sr-TOKEN-2" and len(run.rows) == 1


def test_shiprocket_gives_up_after_one_refresh():
    run = pull("shiprocket", SR, "orders", LOGIN, ("external/orders", reply(status=401, raw=b"")),
               ("auth/login", reply({"token": "sr-TOKEN-2"})), ("external/orders", reply(status=401, raw=b"")), expect=AuthError)
    assert len(run.http.calls) == 4


def test_shiprocket_refused_login_names_no_credentials():
    run = pull("shiprocket", SR, "orders", ("auth/login", reply(status=403, raw=b'{"message": "denied sr-PASSWORD-1"}')), expect=AuthError)
    assert_never_leaks(run, SR["password"])
    assert "login was refused" in str(run.error)


def test_shiprocket_login_answer_without_a_token():
    run = pull("shiprocket", SR, "orders", ("auth/login", reply({"message": "wrong"})), expect=ConnectorError)
    assert "without a token" in str(run.error)


def test_shiprocket_login_retries_like_anything_else_and_goes_unarchived():
    run = pull("shiprocket", SR, "orders", ("auth/login", reply(status=502, raw=b"")), LOGIN, ("external/orders", reply({"data": []})))
    assert len(run.pages) == 1 and "auth/login" not in run.pages[0].url
    assert_never_leaks(run, SR["password"], "sr-TOKEN-1")


def test_shiprocket_token_in_an_error_body_is_redacted():
    run = pull("shiprocket", SR, "orders", LOGIN, ("external/orders", reply(status=400, raw=b"bad token sr-TOKEN-1")), expect=ConnectorError)
    assert "sr-TOKEN-1" not in str(run.error)


# ---------------------------------------------------------------- amazon sp-api

SP = {"client_id": "amzn1.application-oa2-client.abc", "client_secret": "LWA-CLIENT-SECRET", "refresh_token": "Atzr|REFRESH-TOKEN",
      "region": "eu", "marketplace_ids": ["A21TJRUUN4KGV"], "poll_interval_seconds": 11, "min_interval_seconds": 0}
LWA = ("api.amazon.com/auth/o2/token", reply({"access_token": "Atza|ACCESS-TOKEN", "expires_in": 3600}))
S3 = "https://tortuga-prod-eu.s3.amazonaws.com/doc1?X-Amz-Signature=SIGSECRET&X-Amz-Credential=CREDSECRET&X-Amz-Expires=300"
TSV = ("amazon-order-id\tmerchant-order-id\tpurchase-date\tlast-updated-date\torder-status\tsku\tquantity\titem-price\tcurrency\n"
       "402-111\t\t2026-10-01T10:00:00+00:00\t2026-10-02T10:00:00+00:00\tShipped\tCUR-BLU-7\t2\t2598.00\tINR\n"
       "402-222\t\t2026-10-03T10:00:00+00:00\t2026-10-03T12:00:00+00:00\tPending\tBED-RED-Q\t1\t999.00\tINR\n")


def report_script(doc_bytes, doc_meta=None, polls=("IN_QUEUE", "IN_PROGRESS")):
    return [
        LWA,
        ("/reports/2021-06-30/reports", reply({"reportId": "R1"}, status=202)),
        *[("/reports/2021-06-30/reports/R1", reply({"processingStatus": s})) for s in polls],
        ("/reports/2021-06-30/reports/R1", reply({"processingStatus": "DONE", "reportDocumentId": "D1"})),
        ("/reports/2021-06-30/documents/D1", reply({"reportDocumentId": "D1", "url": S3, **(doc_meta or {})})),
        ("tortuga-prod", reply(raw=doc_bytes)),
    ]


def test_amazon_report_flow_end_to_end():
    run = pull("amazon_sp", SP, "orders", *report_script(TSV.encode()), since="2026-11-01T00:00:00Z")
    assert len(run.rows) == 2 and run.http.done()
    r = run.rows[0]
    assert r["amazon-order-id"] == "402-111" and r["purchase-date"] == "2026-10-01T10:00:00+00:00" and r["quantity"] == "2"
    assert r["merchant-order-id"] is None and r["_report_id"] == "R1"
    assert_scalar_rows(run.rows)
    token_call, create = run.http.calls[0], run.http.calls[1]
    assert token_call.form["grant_type"] == "refresh_token" and token_call.form["refresh_token"] == SP["refresh_token"]
    assert create.method == "POST" and create.url.startswith("https://sellingpartnerapi-eu.amazon.com/")
    assert create.headers["x-amz-access-token"] == "Atza|ACCESS-TOKEN"
    assert create.json["reportType"] == "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL"
    assert create.json["marketplaceIds"] == ["A21TJRUUN4KGV"]


def test_amazon_orders_go_back_before_the_watermark_because_orders_keep_changing():
    run = pull("amazon_sp", SP, "orders", *report_script(TSV.encode()), since="2026-11-01T00:00:00Z")
    assert run.http.calls[1].json["dataStartTime"] == "2026-10-04T00:00:00Z"
    assert run.http.calls[1].json["dataEndTime"] == "2026-11-02T11:58:00Z"


def test_amazon_lookback_zero_uses_the_watermark_as_is():
    run = pull("amazon_sp", {**SP, "lookback_days": 0}, "orders", *report_script(TSV.encode()), since="2026-10-25T00:00:00Z")
    assert run.http.calls[1].json["dataStartTime"] == "2026-10-25T00:00:00Z"


def test_amazon_long_ranges_are_split_into_one_report_per_window():
    script = [LWA]
    for i in (1, 2, 3):
        script += [("/reports/2021-06-30/reports", reply({"reportId": f"R{i}"}, status=202)),
                   (f"/reports/R{i}", reply({"processingStatus": "CANCELLED"}))]
    run = pull("amazon_sp", {**SP, "initial_days": 70}, "orders", *script)  # first run: 30 days per report
    starts = [c.json["dataStartTime"] for c in run.http.calls if c.method == "POST" and "reportType" in (c.body or b"").decode()]
    assert len(starts) == 3 and starts[0] == "2026-08-24T11:58:00Z" and run.rows == []


def test_amazon_polling_uses_the_configured_interval():
    run = pull("amazon_sp", SP, "orders", *report_script(TSV.encode()), since="2026-11-01T00:00:00Z")
    assert run.sleeps.count(11.0) == 2


def test_amazon_gzip_document():
    run = pull("amazon_sp", SP, "orders", *report_script(gzip.compress(TSV.encode()), {"compressionAlgorithm": "GZIP"}, polls=()),
               since="2026-11-01T00:00:00Z")
    assert len(run.rows) == 2


def test_amazon_gzip_without_the_flag_is_still_read():
    run = pull("amazon_sp", SP, "orders", *report_script(gzip.compress(TSV.encode()), polls=()), since="2026-11-01T00:00:00Z")
    assert len(run.rows) == 2


def test_amazon_corrupt_gzip_is_a_connector_error():
    run = pull("amazon_sp", SP, "orders", *report_script(b"\x1f\x8bnot gzip at all", {"compressionAlgorithm": "GZIP"}, polls=()),
               since="2026-10-25T00:00:00Z", expect=ConnectorError)
    assert "decompressed" in str(run.error)


def test_amazon_cp1252_file_falls_back_cleanly():
    tsv = "sku\titem-name\nCUR-1\tCafé Curtain – 7’\n".encode("cp1252")
    run = pull("amazon_sp", SP, "listings", *report_script(tsv, polls=()))
    assert run.rows[0]["item-name"] == "Café Curtain – 7’"


def test_amazon_utf8_with_bom_keeps_the_first_column_name_clean():
    run = pull("amazon_sp", SP, "listings", *report_script("﻿sku\titem-name\nA\tकर्टन\n".encode(), polls=()))
    assert run.rows[0]["sku"] == "A" and run.rows[0]["item-name"] == "कर्टन"


def test_flat_file_edge_cases():
    rows = list(parse_flat_file(b'sku\ttitle\tqty\n"A\t7" curtain "blue\t1\nB\tshort\nC\tt\t2\textra\tmore\n\n\t\t\n'))
    assert rows[0] == {"sku": '"A', "title": '7" curtain "blue', "qty": "1"}  # quotes are just characters
    assert rows[1] == {"sku": "B", "title": "short", "qty": None}
    assert rows[2] == {"sku": "C", "title": "t", "qty": "2", "_extra": "extra\tmore"}
    assert len(rows) == 3


def test_flat_file_crlf_and_empty_body():
    assert list(parse_flat_file(b"a\tb\r\n1\t2\r\n")) == [{"a": "1", "b": "2"}]
    assert list(parse_flat_file(b"")) == []


@pytest.mark.parametrize("resource,report_type", [("fba_inventory", "GET_FBA_MYI_UNSUPPRESSED_INVENTORY_DATA"), ("listings", "GET_MERCHANT_LISTINGS_ALL_DATA")])
def test_amazon_snapshot_reports_take_no_dates(resource, report_type):
    run = pull("amazon_sp", SP, resource, *report_script(b"sku\nA\n", polls=()), since="2026-10-25T00:00:00Z")
    payload = run.http.calls[1].json
    assert payload["reportType"] == report_type and "dataStartTime" not in payload and len(run.rows) == 1


def test_amazon_returns_report_type():
    run = pull("amazon_sp", SP, "returns", *report_script(b"sku\nA\n", polls=()), since="2026-10-25T00:00:00Z")
    assert run.http.calls[1].json["reportType"] == "GET_FBA_FULFILLMENT_CUSTOMER_RETURNS_DATA"
    assert run.http.calls[1].json["dataStartTime"] == "2026-10-18T00:00:00Z"


def test_amazon_fatal_report_quotes_its_error_document():
    run = pull("amazon_sp", SP, "orders", LWA, ("/reports/2021-06-30/reports", reply({"reportId": "R1"}, status=202)),
               ("/reports/R1", reply({"processingStatus": "FATAL", "reportDocumentId": "E1"})),
               ("/documents/E1", reply({"url": S3})), ("tortuga-prod", reply(raw=gzip.compress(b'{"errorDetails": "date range too long"}'))),
               since="2026-10-25T00:00:00Z", expect=ConnectorError)
    assert not isinstance(run.error, RetryableError) and "date range too long" in str(run.error)


def test_amazon_fatal_without_a_document():
    run = pull("amazon_sp", SP, "orders", LWA, ("/reports/2021-06-30/reports", reply({"reportId": "R1"}, status=202)),
               ("/reports/R1", reply({"processingStatus": "FATAL"})), since="2026-10-25T00:00:00Z", expect=ConnectorError)
    assert "could not produce" in str(run.error)


def test_amazon_cancelled_report_means_no_rows():
    run = pull("amazon_sp", SP, "listings", LWA, ("/reports/2021-06-30/reports", reply({"reportId": "R1"}, status=202)),
               ("/reports/R1", reply({"processingStatus": "CANCELLED"})))
    assert run.rows == []


def test_amazon_polling_is_bounded_and_retryable():
    polls = [("/reports/R1", reply({"processingStatus": "IN_PROGRESS"}))] * 3
    run = pull("amazon_sp", {**SP, "max_polls": 3}, "listings", LWA, ("/reports/2021-06-30/reports", reply({"reportId": "R1"}, status=202)),
               *polls, expect=RetryableError)
    assert "still not finished" in str(run.error) and run.sleeps.count(11.0) == 2


def test_amazon_settlements_are_listed_never_created():
    report = lambda i, t: {"reportId": f"S{i}", "reportDocumentId": f"D{i}", "processingStatus": "DONE", "createdTime": t}  # noqa: E731
    run = pull("amazon_sp", SP, "settlements", LWA,
               ("/reports/2021-06-30/reports?", reply({"reports": [report(2, "2026-10-20T00:00:00Z")], "nextToken": "NXT"})),
               ("nextToken=NXT", reply({"reports": [report(1, "2026-10-10T00:00:00Z")]})),
               ("/documents/D1", reply({"url": S3})), ("tortuga-prod", reply(raw=b"settlement-id\ttotal-amount\n111\t500.00\n")),
               ("/documents/D2", reply({"url": S3})), ("tortuga-prod", reply(raw=b"settlement-id\ttotal-amount\n222\t700.00\n")),
               since="2026-10-01T00:00:00Z")
    assert [r["settlement-id"] for r in run.rows] == ["111", "222"]  # oldest first
    assert not any(c.method == "POST" and "/reports" in c.path for c in run.http.calls)
    q = run.http.calls[1].query
    assert q["reportTypes"] == "GET_V2_SETTLEMENT_REPORT_DATA_FLAT_FILE_V2" and q["createdSince"] == "2026-10-01T00:00:00Z"
    assert run.http.calls[2].query == {"nextToken": "NXT"}  # Amazon allows nothing else beside a continuation


def test_amazon_settlement_watermark_is_clamped_to_what_amazon_keeps():
    run = pull("amazon_sp", SP, "settlements", LWA, ("/reports", reply({"reports": []})), since="2025-01-01T00:00:00Z")
    assert run.http.calls[1].query["createdSince"] == "2026-08-05T12:00:00Z"


def test_amazon_first_settlement_run_omits_created_since():
    run = pull("amazon_sp", SP, "settlements", LWA, ("/reports", reply({"reports": []})))
    assert "createdSince" not in run.http.calls[1].query


def test_amazon_refreshes_the_token_once_on_403():
    run = pull("amazon_sp", SP, "listings", LWA,
               ("/reports/2021-06-30/reports", reply({"errors": [{"code": "Unauthorized"}]}, status=403)),
               ("api.amazon.com", reply({"access_token": "Atza|ACCESS-2", "expires_in": 3600})),
               ("/reports/2021-06-30/reports", reply({"reportId": "R1"}, status=202)),
               ("/reports/R1", reply({"processingStatus": "CANCELLED"})))
    assert run.http.calls[3].headers["x-amz-access-token"] == "Atza|ACCESS-2"


def test_amazon_second_403_is_an_auth_error():
    run = pull("amazon_sp", SP, "listings", LWA, ("/reports", reply(status=403, raw=b"{}")),
               ("api.amazon.com", reply({"access_token": "Atza|ACCESS-2", "expires_in": 3600})),
               ("/reports", reply(status=403, raw=b"{}")), expect=AuthError)
    assert len(run.http.calls) == 4


def test_amazon_token_is_cached_between_fetches_until_it_expires():
    pull("amazon_sp", SP, "listings", LWA, ("/reports", reply({"reportId": "R1"}, status=202)), ("/R1", reply({"processingStatus": "CANCELLED"})))
    run = pull("amazon_sp", SP, "listings", ("/reports", reply({"reportId": "R2"}, status=202)), ("/R2", reply({"processingStatus": "CANCELLED"})))
    assert run.http.calls[0].headers["x-amz-access-token"] == "Atza|ACCESS-TOKEN"


@pytest.mark.parametrize("status", [400, 401])
def test_amazon_lwa_refusal_is_a_plain_message(status):
    run = pull("amazon_sp", SP, "listings", ("api.amazon.com", reply(status=status, raw=b'{"error": "invalid_grant", "echo": "Atzr|REFRESH-TOKEN"}')),
               expect=ConnectorError)
    assert "refused the credentials" in str(run.error)
    assert_never_leaks(run, SP["refresh_token"], SP["client_secret"])


def test_amazon_lwa_outage_stays_retryable():
    run = pull("amazon_sp", SP, "listings", *[("api.amazon.com", reply(status=503, raw=b""))] * 5, expect=RetryableError)
    assert run.sleeps == [5.0, 10.0, 20.0, 40.0]


def test_amazon_429_honours_retry_after_during_create():
    run = pull("amazon_sp", SP, "listings", LWA, ("/reports", reply(status=429, raw=b"", headers={"Retry-After": "61"})),
               ("/reports", reply({"reportId": "R1"}, status=202)), ("/R1", reply({"processingStatus": "CANCELLED"})))
    assert 61.0 in run.sleeps


def test_amazon_access_token_never_goes_to_the_download_host():
    run = pull("amazon_sp", SP, "listings", *report_script(b"sku\nA\n", polls=()))
    download = run.http.calls[-1]
    assert "tortuga-prod" in download.url and "x-amz-access-token" not in download.headers


def test_amazon_presigned_link_is_neither_archived_nor_shown():
    run = pull("amazon_sp", SP, "listings", *report_script(b"sku\nA\n", polls=()))
    assert_never_leaks(run, "SIGSECRET", "CREDSECRET", SP["client_secret"], SP["refresh_token"], "Atza|ACCESS-TOKEN")
    assert "X-Amz-Signature=REDACTED" in run.pages[-1].url and run.pages[-1].body == b"sku\nA\n"


def test_amazon_every_data_response_is_archived():
    run = pull("amazon_sp", SP, "listings", *report_script(b"sku\nA\n", polls=("IN_QUEUE",)))
    assert len(run.pages) == 4  # create, poll, done, file; the token and the presigned link stay out


@pytest.mark.parametrize("region,host", [("eu", "sellingpartnerapi-eu"), ("na", "sellingpartnerapi-na"), ("fe", "sellingpartnerapi-fe")])
def test_amazon_regions(region, host):
    run = pull("amazon_sp", {**SP, "region": region}, "listings", LWA, (host, reply({"reportId": "R1"}, status=202)),
               (host, reply({"processingStatus": "CANCELLED"})))
    assert run.http.done()


def test_amazon_bad_options():
    assert "region" in str(pull("amazon_sp", {**SP, "region": "in"}, "listings", expect=ConnectorError).error)
    assert "marketplace_ids" in str(pull("amazon_sp", {**SP, "marketplace_ids": []}, "listings", expect=ConnectorError).error)


def test_amazon_marketplace_ids_may_be_a_comma_list():
    run = pull("amazon_sp", {**SP, "marketplace_ids": "A21TJRUUN4KGV, ATVPDKIKX0DER"}, "listings", LWA,
               ("/reports", reply({"reportId": "R1"}, status=202)), ("/R1", reply({"processingStatus": "CANCELLED"})))
    assert run.http.calls[1].json["marketplaceIds"] == ["A21TJRUUN4KGV", "ATVPDKIKX0DER"]


# ---------------------------------------------------------------- unicommerce

UC = {"tenant": "homemonde", "username": "api@homemonde.com", "password": "UC-PASS&WORD=1", "facility": "JPR01"}
UC_TOKEN = ("/oauth/token", reply({"access_token": "uc-TOKEN-1", "refresh_token": "uc-REFRESH-1", "expires_in": 3600}))
UC_ORDER = {"successful": True, "saleOrderDTO": {
    "code": "SO1", "displayOrderCode": "#1001", "channel": "FLIPKART", "status": "COMPLETE", "created": 1790000000000,
    "updated": 1790000100000, "currencyCode": "INR", "cod": True,
    "addresses": [{"name": "A Customer", "phone": "9999999999"}],
    "saleOrderItems": [{"code": "I1", "itemSku": "CUR-BLU-7", "itemName": "Blue Curtain", "statusCode": "DISPATCHED",
                        "sellingPrice": 649.5, "totalPrice": 649.5, "discount": 0, "shippingCharges": 0, "facilityCode": "JPR01",
                        "channelProductId": "FK1", "shippingPackageCode": "P1", "shippingPackageStatus": "SHIPPED"},
                       {"code": "I2", "itemSku": "BED-RED-Q", "statusCode": "CANCELLED"}]}}


def test_unicommerce_sale_orders_search_then_get_per_code():
    run = pull("unicommerce", UC, "sale_orders", UC_TOKEN,
               ("oms/saleOrder/search", reply({"successful": True, "elements": [{"code": "SO1"}], "totalRecords": 1})),
               ("oms/saleorder/get", reply(UC_ORDER)), since="2026-11-02T11:00:00Z")
    assert [r["sku"] for r in run.rows] == ["CUR-BLU-7", "BED-RED-Q"]
    r = run.rows[0]
    assert (r["order_code"], r["display_order_code"], r["channel"], r["order_status"], r["item_code"], r["item_status"], r["cod"]) == \
        ("SO1", "#1001", "FLIPKART", "COMPLETE", "I1", "DISPATCHED", "true")
    assert r["order_updated"] == 1790000100000
    assert run.http.calls[1].json["updatedSinceInMinutes"] == 61
    assert run.http.calls[2].json == {"code": "SO1"}
    assert run.http.calls[1].headers["Authorization"] == "bearer uc-TOKEN-1"
    assert "A Customer" not in json.dumps(run.rows)
    assert_scalar_rows(run.rows)


def test_unicommerce_token_request_and_password_never_archived():
    run = pull("unicommerce", UC, "inventory", UC_TOKEN, ("inventorySnapshot/get", reply({"successful": True, "inventorySnapshots": []})))
    q = run.http.calls[0].query
    assert run.http.calls[0].url.startswith("https://homemonde.unicommerce.com/oauth/token?")
    assert q == {"grant_type": "password", "client_id": "my-trusted-client", "username": UC["username"], "password": UC["password"]}
    assert_never_leaks(run, UC["password"], "uc-TOKEN-1", "uc-REFRESH-1")


@pytest.mark.parametrize("status,error", [(400, ConnectorError), (401, AuthError), (500, RetryableError)])
def test_unicommerce_token_failure_never_shows_the_password(status, error):
    from urllib.parse import quote_plus
    echo = f"bad {UC['password']} {quote_plus(UC['password'])}".encode()
    run = pull("unicommerce", UC, "inventory", *[("/oauth/token", reply(status=status, raw=echo))] * (5 if status >= 500 else 1), expect=error)
    assert_never_leaks(run, UC["password"], quote_plus(UC["password"]))


def test_unicommerce_network_failure_during_login_never_shows_the_password():
    run = pull("unicommerce", UC, "inventory", *[("/oauth/token", OSError("connect failed"))] * 5, expect=RetryableError)
    assert "oauth/token" in str(run.error) and "PASS" not in str(run.error)


def test_unicommerce_first_run_uses_a_small_window():
    run = pull("unicommerce", UC, "sale_orders", UC_TOKEN, ("search", reply({"successful": True, "elements": [], "totalRecords": 0})))
    assert run.http.calls[1].json["updatedSinceInMinutes"] == 4320


def test_unicommerce_search_pages_until_the_reported_total():
    els = lambda *c: [{"code": x} for x in c]  # noqa: E731
    run = pull("unicommerce", {**UC, "search_page_size": 2}, "sale_orders", UC_TOKEN,
               ("search", reply({"successful": True, "elements": els("A", "B"), "totalRecords": 3})),
               ("search", reply({"successful": True, "elements": els("C"), "totalRecords": 3})),
               *[("saleorder/get", reply({"successful": True, "saleOrderDTO": {"code": c, "saleOrderItems": [{"code": "i"}]}})) for c in "ABC"])
    assert [r["order_code"] for r in run.rows] == ["A", "B", "C"]
    assert [c.json["displayStart"] for c in run.http.calls[1:3]] == [0, 2]


def test_unicommerce_search_capped_below_the_asked_page_size_still_finishes():
    run = pull("unicommerce", {**UC, "search_page_size": 100}, "sale_orders", UC_TOKEN,
               ("search", reply({"successful": True, "elements": [{"code": "A"}], "totalRecords": 2})),
               ("search", reply({"successful": True, "elements": [{"code": "B"}], "totalRecords": 2})),
               *[("saleorder/get", reply({"successful": True, "saleOrderDTO": {"code": c, "saleOrderItems": [{"code": "i"}]}})) for c in "AB"])
    assert len(run.rows) == 2 and run.http.calls[2].json["displayStart"] == 1


def test_unicommerce_search_that_stalls_short_of_its_total_fails_visibly():
    same = ("search", reply({"successful": True, "elements": [{"code": "A"}], "totalRecords": 5}))
    run = pull("unicommerce", UC, "sale_orders", UC_TOKEN, same, same, expect=ConnectorError)
    assert "1 of 5" in str(run.error) and run.rows == []


def test_unicommerce_without_a_total_stops_on_a_short_page():
    run = pull("unicommerce", {**UC, "search_page_size": 2}, "sale_orders", UC_TOKEN,
               ("search", reply({"successful": True, "elements": [{"code": "A"}]})),
               ("saleorder/get", reply({"successful": True, "saleOrderDTO": {"code": "A", "saleOrderItems": []}})))
    assert run.http.done()


def test_unicommerce_order_gets_are_bounded_by_the_page_cap():
    run = pull("unicommerce", {**UC, "max_pages": 3}, "sale_orders", UC_TOKEN,
               ("search", reply({"successful": True, "elements": [{"code": c} for c in "ABCDE"], "totalRecords": 5})),
               *[("saleorder/get", reply({"successful": True, "saleOrderDTO": {"code": c, "saleOrderItems": []}})) for c in "AB"],
               expect=ConnectorError)
    assert "stopped after 3 pages" in str(run.error)


def test_unicommerce_inventory_per_facility():
    run = pull("unicommerce", {**UC, "facility": None, "facilities": ["JPR01", "DEL02"]}, "inventory", UC_TOKEN,
               ("inventorySnapshot/get", reply({"successful": True, "inventorySnapshots": [{"itemTypeSKU": "A", "inventory": 5, "openSale": 1}]})),
               ("inventorySnapshot/get", reply({"successful": True, "inventorySnapshots": [{"itemTypeSKU": "A", "inventory": 2, "openSale": 0}]})),
               since="2026-11-02T11:00:00Z")
    assert run.rows == [{"facility": "JPR01", "itemTypeSKU": "A", "inventory": 5, "openSale": 1},
                        {"facility": "DEL02", "itemTypeSKU": "A", "inventory": 2, "openSale": 0}]
    assert run.http.calls[1].headers["Facility"] == "JPR01" and run.http.calls[2].headers["Facility"] == "DEL02"
    # A snapshot: the watermark must not narrow it.
    assert run.http.calls[1].json["updatedSinceInMinutes"] == 525600


def test_unicommerce_inventory_can_name_skus():
    run = pull("unicommerce", UC, "inventory", UC_TOKEN, ("inventorySnapshot/get", reply({"successful": True, "inventorySnapshots": []})),
               params={"itemTypeSKUs": ["A", "B"]})
    assert run.http.calls[1].json == {"itemTypeSKUs": ["A", "B"]}


def test_unicommerce_inventory_needs_a_facility():
    run = pull("unicommerce", {**UC, "facility": None}, "inventory", expect=ConnectorError)
    assert "facility" in str(run.error)


def test_unicommerce_failure_inside_a_200_is_an_error():
    run = pull("unicommerce", UC, "sale_orders", UC_TOKEN,
               ("search", reply({"successful": False, "errors": [{"code": 1, "description": "Invalid date range"}]})), expect=ConnectorError)
    assert "Invalid date range" in str(run.error)


def test_unicommerce_refreshes_once_on_401():
    run = pull("unicommerce", UC, "inventory", UC_TOKEN, ("inventorySnapshot", reply(status=401, raw=b"")),
               ("/oauth/token", reply({"access_token": "uc-TOKEN-2", "expires_in": 3600})),
               ("inventorySnapshot", reply({"successful": True, "inventorySnapshots": []})))
    assert run.http.calls[3].headers["Authorization"] == "bearer uc-TOKEN-2"


def test_unicommerce_gives_up_after_one_refresh():
    run = pull("unicommerce", UC, "inventory", UC_TOKEN, ("inventorySnapshot", reply(status=401, raw=b"")),
               ("/oauth/token", reply({"access_token": "uc-TOKEN-2", "expires_in": 3600})), ("inventorySnapshot", reply(status=401, raw=b"")), expect=AuthError)
    assert len(run.http.calls) == 4


def test_unicommerce_refuses_a_tenant_that_would_change_the_host():
    run = pull("unicommerce", {**UC, "tenant": "evil.example.com/x"}, "inventory", expect=ConnectorError)
    assert run.http.calls == []


# ---------------------------------------------------------------- meta ads

META = {"access_token": "EAAB-META-TOKEN", "ad_account_id": "act_12345"}
INSIGHT = {"date_start": "2026-10-20", "date_stop": "2026-10-20", "account_id": "12345", "account_currency": "INR",
           "campaign_id": "c1", "campaign_name": "Diwali Curtains", "spend": "1500.50", "impressions": "90000", "clicks": "1200",
           "actions": [{"action_type": "purchase", "value": "12"}, {"action_type": "offsite_conversion.fb_pixel_purchase", "value": "12"}, {"action_type": "link_click", "value": "1000"}],
           "action_values": [{"action_type": "offsite_conversion.fb_pixel_purchase", "value": "40000.00"}, {"action_type": "purchase", "value": "40000.00"}]}


def test_meta_daily_rows_do_not_double_count_purchases():
    run = pull("meta_ads", META, "insights", ("act_12345/insights", reply({"data": [INSIGHT]})), since="2026-10-30T00:00:00Z")
    assert run.rows == [{"date_start": "2026-10-20", "date_stop": "2026-10-20", "account_id": "12345", "currency": "INR",
                         "campaign_id": "c1", "campaign_name": "Diwali Curtains", "spend": "1500.50", "impressions": "90000",
                         "clicks": "1200", "purchase_value": "40000.00", "purchases": "12"}]
    assert_scalar_rows(run.rows)


def test_meta_purchase_value_falls_back_to_the_pixel_action_and_is_none_without_one():
    pixel = {**INSIGHT, "action_values": [{"action_type": "offsite_conversion.fb_pixel_purchase", "value": "7.00"}], "actions": []}
    none = {**INSIGHT, "action_values": None, "actions": None}
    run = pull("meta_ads", META, "insights", ("insights", reply({"data": [pixel, none]})), since="2026-10-30T00:00:00Z")
    assert run.rows[0]["purchase_value"] == "7.00" and run.rows[1]["purchase_value"] is None


def test_meta_request_shape_and_header_only_token():
    run = pull("meta_ads", META, "insights", ("insights", reply({"data": []})), since="2026-10-30T00:00:00Z")
    call = run.http.calls[0]
    assert call.url.startswith("https://graph.facebook.com/v24.0/act_12345/insights?")
    assert call.query["time_increment"] == "1" and call.query["level"] == "campaign"
    assert "action_values" in call.query["fields"] and "campaign_name" in call.query["fields"]
    assert call.headers["Authorization"] == "Bearer EAAB-META-TOKEN" and META["access_token"] not in call.url
    assert json.loads(call.query["time_range"]) == {"since": "2026-10-05", "until": "2026-11-02"}  # the 28-day re-pull


def test_meta_lookback_is_configurable():
    run = pull("meta_ads", {**META, "lookback_days": 7}, "insights", ("insights", reply({"data": []})), since="2026-11-01T00:00:00Z")
    assert json.loads(run.http.calls[0].query["time_range"])["since"] == "2026-10-26"


def test_meta_windows_cover_every_day_once():
    run = pull("meta_ads", META, "insights", *[("insights", reply({"data": []}))] * 3, since="2026-09-01T00:00:00Z")
    spans = [json.loads(c.query["time_range"]) for c in run.http.calls]
    assert spans == [{"since": "2026-09-01", "until": "2026-09-30"}, {"since": "2026-10-01", "until": "2026-10-30"},
                     {"since": "2026-10-31", "until": "2026-11-02"}]


def test_meta_first_run_reads_the_initial_history():
    run = pull("meta_ads", {**META, "initial_days": 10}, "insights", ("insights", reply({"data": []})))
    assert json.loads(run.http.calls[0].query["time_range"]) == {"since": "2026-10-23", "until": "2026-11-02"}


def test_meta_follows_paging_next_with_the_token_only_in_the_header():
    nxt = "https://graph.facebook.com/v24.0/act_12345/insights?access_token=EAAB-META-TOKEN&after=abc"
    run = pull("meta_ads", META, "insights", ("insights", reply({"data": [INSIGHT], "paging": {"next": nxt}})),
               ("after=abc", reply({"data": [INSIGHT]})), since="2026-10-30T00:00:00Z")
    assert len(run.rows) == 2 and "after=abc" in run.http.calls[1].url
    assert "access_token" not in run.http.calls[1].url
    assert run.http.calls[1].headers["Authorization"] == "Bearer EAAB-META-TOKEN"
    assert_never_leaks(run, "EAAB-META-TOKEN")  # the raw body carried it in paging.next


def test_meta_refuses_paging_to_another_host():
    run = pull("meta_ads", META, "insights", ("insights", reply({"data": [], "paging": {"next": "https://evil.example/x"}})),
               since="2026-10-30T00:00:00Z", expect=ConnectorError)
    assert len(run.http.calls) == 1


@pytest.mark.parametrize("code", [4, 17, 613, 80004])
def test_meta_throttling_codes_are_retried(code):
    run = pull("meta_ads", META, "insights", ("insights", reply({"error": {"code": code, "message": "too many"}}, status=400)),
               ("insights", reply({"data": []})), since="2026-10-30T00:00:00Z")
    assert 1.0 in run.sleeps and run.http.done()


def test_meta_transient_flag_is_retried():
    run = pull("meta_ads", META, "insights", ("insights", reply({"error": {"code": 2, "is_transient": True}}, status=400)),
               ("insights", reply({"data": []})), since="2026-10-30T00:00:00Z")
    assert run.http.done()


def test_meta_throttling_that_never_ends_is_retryable():
    run = pull("meta_ads", META, "insights", *[("insights", reply({"error": {"code": 17}}, status=400))] * 5, since="2026-10-30T00:00:00Z", expect=RetryableError)
    assert len(run.http.calls) == 5


def test_meta_expired_token_has_a_plain_message():
    run = pull("meta_ads", META, "insights", ("insights", reply({"error": {"code": 190, "message": "Error validating EAAB-META-TOKEN"}}, status=400)),
               since="2026-10-30T00:00:00Z", expect=ConnectorError)
    assert not isinstance(run.error, RetryableError) and "system-user token" in str(run.error)
    assert "EAAB-META-TOKEN" not in str(run.error)


def test_meta_other_bad_requests_fail_without_retry():
    run = pull("meta_ads", META, "insights", ("insights", reply({"error": {"code": 100, "message": "bad field"}}, status=400)),
               since="2026-10-30T00:00:00Z", expect=ConnectorError)
    assert len(run.http.calls) == 1 and "bad field" in str(run.error)


def test_meta_appsecret_proof_is_computed_and_redacted():
    run = pull("meta_ads", {**META, "app_secret": "APP-SECRET-1"}, "insights", ("insights", reply({"data": []})), since="2026-10-30T00:00:00Z")
    assert len(run.http.calls[0].query["appsecret_proof"]) == 64 and "appsecret_proof=REDACTED" in run.pages[0].url
    assert_never_leaks(run, "APP-SECRET-1", run.http.calls[0].query["appsecret_proof"])


@pytest.mark.parametrize("bad", [{"ad_account_id": "x/y"}, {"api_version": "21"}])
def test_meta_bad_options_are_refused_before_any_request(bad):
    run = pull("meta_ads", {**META, **bad}, "insights", expect=ConnectorError)
    assert run.http.calls == []
