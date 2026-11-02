# API connectors

`workforce/connectors` pulls one dataset from a SaaS API as flat rows. It only reads. Each dataset names a `preset`
(through its source) and a resource (its `extract`).

```python
from workforce.connectors import fetch, ConnectorError, RetryableError

for row in fetch("shopify", options, "orders.line_items", params, since="2026-10-01T00:00:00Z", on_page=archive):
    ...
```

Packs below assume the source type `api` with `preset:` and `options:`, plus a dataset `params:` key. Those pack fields
are added by the `data.py` integration, not by this package. Secrets are always `${ENV}` references.

**Status: tested against scripted responses only. No preset has yet run against a live account.** The scripted responses
were written from knowledge of each vendor's API, not recorded from it, so passing tests do not prove a vendor's field
names, limits or paging. Shopify, Amazon and Meta are the better-documented APIs. Shiprocket and Unicommerce response
shapes could not be confirmed against an official schema, so check their rows against the first real pull before relying
on them (see "Known dirt").

## Behaviour common to every preset

| Topic | Behaviour |
|---|---|
| Retries | 429, 5xx and network failures: up to 5 attempts, exponential backoff, `Retry-After` honoured (capped at 300 s), then `RetryableError` |
| Other errors | `AuthError` (401/403, a `ConnectorError`) or `ConnectorError`; message is safe to show users |
| Page cap | 2000 archived responses per fetch, then `ConnectorError` |
| Partial runs | Rows yielded before an exception are real but incomplete. Do not advance the watermark, and discard a partial snapshot |
| Values | `str`, `int`, `float` or `None`. Booleans become `"true"`/`"false"`. Timestamps and money are left as the API wrote them |
| Secrets | Removed from exceptions, `Page.url`, `Page.body` and row values |
| Archive | `on_page` gets every data response, including a final error response. Token exchanges and Amazon's presigned links are not passed |

Common options: `max_pages`, `max_attempts`, `min_interval_seconds`, `max_retry_wait_seconds`.

**Bronze holds personal data.** Rows are curated, but archived bodies are the vendor's raw response, with customer names,
phones and addresses from Shopify and Shiprocket. Restrict access to the archive and give it a retention limit.

**Choosing `since`.** Use the UTC start time of the last successful pull, not the largest timestamp in the rows. Several
sources do not write ISO timestamps (Shiprocket, Unicommerce) and `since` must be ISO-8601.

## Natural keys and dates

| Preset / resource | Mode | Key | Date field | Notes |
|---|---|---|---|---|
| `shopify` `orders.line_items` | upsert | `line_item_id` | `created_at` | `since` filters on the order's `updated_at` |
| `shopify` `refunds.line_items` | upsert | `refund_line_item_id` | `created_at` | `since` filters on the order's `updated_at` |
| `shopify` `products.variants` | upsert | `variant_id` | | `since` filters on the product's `updated_at` |
| `shopify` `inventory_levels` | snapshot | `inventory_item_id`, `location_id` | | Ignores `since` |
| `shiprocket` `shipments` | upsert | `shipment_id` | `order_created_at` | `awb` is blank until assigned and can change |
| `shiprocket` `orders`, `returns` | upsert | `order_id`, `line_id` | `created_at` | |
| `amazon_sp` `orders` | upsert | `amazon-order-id`, `sku` | `purchase-date` | |
| `amazon_sp` `returns` | upsert | `order-id`, `sku`, `license-plate-number`, `return-date` | `return-date` | |
| `amazon_sp` `settlements` | upsert | none reliable | `posted-date-time` | Replace whole settlements by `settlement-id`; see dirt |
| `amazon_sp` `fba_inventory` | snapshot | `sku` | | Ignores `since` |
| `amazon_sp` `listings` | snapshot | `seller-sku` | | Ignores `since` |
| `unicommerce` `sale_orders` | upsert | `order_code`, `item_code` | `order_created` | Epoch milliseconds |
| `unicommerce` `inventory` | snapshot | `facility`, `itemTypeSKU` | | Ignores `since` |
| `meta_ads` `insights` | upsert | `date_start`, `campaign_id` | `date_start` | Recent days are restated, so always upsert |

Pulls that re-read history must upsert, or they double count: Shiprocket (`lookback_days`, 45), Amazon orders (28) and
returns (7), Meta (28).

## `rest`: any JSON API

```yaml
sources:
  wms:
    type: api
    preset: rest
    options:
      base_url: https://wms.example.com/api
      headers: {X-Tenant: homemonde}
      auth: {type: bearer, token: "${WMS_TOKEN}"}   # or header{name,value}, basic{username,password}, query{name,value}
datasets:
  stock:
    source: wms
    extract: v2/stock
    params:
      records_path: data.items
      pagination: cursor        # link (default), cursor, page, offset, none
      cursor_param: after
      next_cursor_path: meta.next
      since_param: updated_after
      warehouse: JPR            # anything else is sent as a query parameter
```

Other settings: `page_param`, `page_start`, `page_size_param`, `page_size`; `offset_param`, `limit_param`, `limit`;
`explode` (one row per element of a nested list). They may sit in `options` or `params`; `params` wins. `auth: query`
puts a secret in the URL, so use it only when the API offers nothing else. Next-page links to another host, or from https
to http, are refused.

## `shopify`

```yaml
sources:
  shopify:
    type: api
    preset: shopify
    # A Dev Dashboard app. For an app already created in the store admin, use token: "${SHOPIFY_ADMIN_TOKEN}" instead.
    options: {shop: homemonde.myshopify.com, client_id: "${SHOPIFY_CLIENT_ID}", client_secret: "${SHOPIFY_CLIENT_SECRET}", api_version: "2026-07"}
datasets:
  shopify_order_lines: {source: shopify, extract: orders.line_items}
```

Resources: `orders.line_items`, `refunds.line_items`, `inventory_levels`, `products.variants`.

**Getting credentials.** The app needs `read_orders`, `read_all_orders`, `read_inventory` and `read_products`. Without
`read_all_orders` only the last 60 days of orders are returned. There are two routes:
- **New app:** create it in the Shopify Dev Dashboard, in the organization that owns the store, and install it. Use
  `client_id` and `client_secret`. Its tokens last 24 hours, and the preset mints and refreshes them. Reportedly, apps can
  no longer be newly created in the store admin since January 2026, so expect this route.
- **Existing admin-created custom app:** use its static `token`.

**Known dirt**
- Set `api_version` to a supported release. The default `2024-10` is past Shopify's support window, and Shopify then
  serves the oldest supported version instead.
- Shopify treats REST Admin as legacy in favour of GraphQL. Custom apps can still use it, but plan for a move.
- `sku` can be blank, on both lines and variants.
- Shipping fields can be null where the app lacks protected customer data access.
- Refunds with no line items (shipping or goodwill) produce no row, so summing these rows understates refunds.
- `available` is null for untracked inventory. REST returns at most 100 variants per product, so check this against
  large size and colour ranges.
- `test` orders are included, marked `test: "true"`.

## `shiprocket`

```yaml
sources:
  shiprocket:
    type: api
    preset: shiprocket
    options: {email: "${SHIPROCKET_API_EMAIL}", password: "${SHIPROCKET_API_PASSWORD}"}
datasets:
  shipments: {source: shiprocket, extract: shipments, key: [shipment_id]}
```

Resources: `shipments`, `orders`, `returns`. Options: `lookback_days` (45), `per_page` (100), `include_pii` (false).

**Getting credentials.** Shiprocket > Settings > API > Configure > create an API user. It must be a separate email from
the login account.

**Known dirt**
- Orders can only be filtered by creation date, while a shipment keeps changing for weeks. That is why every pull goes
  back `lookback_days`.
- `shipments` is built from the orders endpoint, which nests shipments and charges.
- Dates are not ISO and vary by field (`05 Oct 2026, 06:00 PM`, `2026-10-02 12:00:00`). Declare a `format` per field.
- Fields can be blank or `0000-00-00 00:00:00` before an event happens.
- **Check on the first live pull:** field names for pickup, RTO and charges (`awb_data`, `rto_initiated_date` and others)
  could not be confirmed against an official schema. A wrong name comes through as `None` rather than failing, so a
  column that is always empty means the mapping needs correcting.
- Customer name, phone, email and address are dropped from rows unless `include_pii: true`.

## `amazon_sp`

Amazon.in and Amazon.com are separate regions, so they are separate sources.

```yaml
sources:
  amazon_in:
    type: api
    preset: amazon_sp
    options:
      client_id: "${SPAPI_CLIENT_ID}"
      client_secret: "${SPAPI_CLIENT_SECRET}"
      refresh_token: "${SPAPI_IN_REFRESH_TOKEN}"
      region: eu                         # India is served from the EU endpoint
      marketplace_ids: [A21TJRUUN4KGV]
  amazon_us:
    type: api
    preset: amazon_sp
    options:
      client_id: "${SPAPI_CLIENT_ID}"
      client_secret: "${SPAPI_CLIENT_SECRET}"
      refresh_token: "${SPAPI_US_REFRESH_TOKEN}"
      region: na
      marketplace_ids: [ATVPDKIKX0DER]
datasets:
  amazon_in_orders: {source: amazon_in, extract: orders}
```

Resources: `orders`, `fba_inventory`, `returns`, `settlements`, `listings`. Options: `poll_interval_seconds` (30),
`max_polls` (120), `initial_days` (60), `lookback_days`, `window_days` (30), `backoff_base_seconds` (5).

**Getting credentials.** Apply early, because this takes weeks. Register as a private developer in Seller Central (Apps
and Services > Develop Apps), complete the developer profile, and request the roles for reports, including Finance and
Accounting for settlements and Inventory and Order Tracking. Then self-authorise the app for a refresh token, once per
region. Reports that contain buyer data need extra approval (restricted roles); the orders report's address columns may
be empty without it.

**Known dirt**
- Column names are kept exactly as Amazon sends them, hyphens included. Blank cells become `None`. Each row gains
  `_report_id`, and `_extra` if a line had more cells than the header.
- Reports take minutes, and a dataset's pull blocks while polling. Give these sources a long `schedule_minutes`, since
  `createReport` refills about one call a minute.
- `CANCELLED` means no data for the range and gives zero rows. `FATAL` is a `ConnectorError`. A report still unfinished
  after `max_polls` is a `RetryableError`.
- Date ranges are split into one report per `window_days`, so a long catch-up costs one report per window.
- Pending orders often have blank prices, so a later pull fills them in. Amounts on `amazon_us` are USD.
- `settlements` are listed, never created, and Amazon keeps them 90 days. The first row of each file is a summary with
  most columns blank. Rows have no reliable unique key, so replace by `settlement-id`.

## `unicommerce`

Also the route to Flipkart and Myntra orders, which have no preset of their own: they appear under `channel`.

```yaml
sources:
  unicommerce:
    type: api
    preset: unicommerce
    options:
      tenant: homemonde
      username: "${UNICOMMERCE_API_USER}"
      password: "${UNICOMMERCE_API_PASSWORD}"
      facilities: [JPR01]
datasets:
  uc_order_items: {source: unicommerce, extract: sale_orders}
  uc_inventory: {source: unicommerce, extract: inventory, mode: snapshot}
```

Options: `initial_minutes` (4320), `search_page_size` (100), `inventory_full_minutes` (525600).

**Getting credentials.** Create a dedicated API user in Uniware (Settings > Users) and have the account manager confirm
API access. `tenant` is the subdomain of the login URL.

**Known dirt**
- The token request carries the password in its query string, as this is the only form Unicommerce accepts. That URL is
  never archived or shown.
- Timestamps are epoch milliseconds (`order_created`, `order_updated`). Convert them before use as a date.
- Each order costs one extra call, so a long catch-up hits the page cap and fails visibly. Raise `max_pages`, or start
  from a recent `since`.
- Failures can arrive as HTTP 200 with `successful: false`; these are raised as errors.
- **Check on a sandbox or first live pull:** `displayStart`/`displayLength` paging on the search, and using a one-year
  `updatedSinceInMinutes` to mean "all stock" on `inventory`. If that window is refused, name SKUs in `params`
  (`itemTypeSKUs`) instead. A search that stops short of its own `totalRecords` fails rather than loading part.

## `meta_ads`

```yaml
sources:
  meta:
    type: api
    preset: meta_ads
    options: {access_token: "${META_SYSTEM_USER_TOKEN}", ad_account_id: "act_1234567890", api_version: v24.0}
datasets:
  meta_campaign_days: {source: meta, extract: insights, key: [date_start, campaign_id]}
```

Options: `lookback_days` (28), `initial_days` (90), `window_days` (30), `app_secret`.

**Getting credentials.** Business Settings > System Users > generate a token with `ads_read` for the ad account. System
user tokens can be issued without an expiry.

**Known dirt**
- Every pull re-reads the last `lookback_days` because Meta restates attribution.
- `purchase_value` takes the first of `purchase`, `offsite_conversion.fb_pixel_purchase`, `omni_purchase`. They overlap,
  so they are never added together. Meta's attributed value will not match Shopify revenue.
- Windows are computed in UTC, and `date_start` is in the ad account's timezone.
- Throttling arrives as HTTP 400/403 with codes such as 4, 17 and 613, and is retried like a 429. An expired token
  (190) gets a plain message and is not retried.
- Graph versions expire, so keep `api_version` current. Very large accounts may need Meta's async insights jobs, which
  are not implemented here.
