# NeadZ Grocery and Restaurant API Contract — v0.19.2

This contract describes the active selected-store grocery flow. The only providers used for store discovery and product search are X-Byte and Northfork. Checkout always goes through Northfork. There is no FoodSpark-hosted URL, Instacart browser fallback, or provider retry on failure.

## Routes and supplier rules

| User action | Route | Behavior |
| --- | --- | --- |
| Show stores for ZIP | `GET /api/v1/stores?zip=63131` | Combines X-Byte `/store_discovery` records with eligible Northfork store candidates concurrently. X-Byte's `source_platform` distinguishes direct Schnucks from Schnucks through Instacart. Preserve the returned provider-specific `selection_id`. |
| Search product at selected store | `POST /api/v1/search` | Requires the returned `selected_store_id`. Walmart/Target go to Northfork. Schnucks uses X-Byte `/product_details` with ZIP and keyword, filtered to the selected store ID and `source_platform`. |
| Discover checkout branches | `GET /api/v1/checkout/stores?zip=63129` | Northfork checkout candidates, separate from X-Byte store IDs. |
| Resolve checkout items | `POST /api/v1/checkout/resolve` | Maps selected products to Northfork product IDs for the chosen Northfork store. |
| Open the retailer cart | `POST /api/v1/checkout/handoff` | Sends chosen Northfork IDs and quantities to Northfork and returns its handoff URL. The API does not place an order. |

`POST /api/v1/search` accepts one to sixty queries, a five-digit ZIP, and a `selected_store_id` returned for that ZIP. Do not require a street address. The retailer and supplier come from the selected store; do not let the app silently substitute a different provider or retailer. If supplier search fails, display the returned error and request ID; do not show cached discovery data as a selected-store result.

Search terms are complete strings and may contain spaces (for example, `string cheese` or `chicken wings`); preserve each term as one query. A single request can contain up to 60 item queries, matching the checkout line limit. Walmart and Target searches send each term to Northfork as an ingredient name. Alambda requests `substitute_count: 20`, Northfork's documented maximum (0–20), and returns all valid candidate products present in Northfork's response. Checkout resolution retains the existing `substitute_count: 2` default. Northfork may return fewer than requested; this route has no product-results continuation token, so do not imply more pages are available when none are returned.

## Restaurant discovery and menu flow (Uber Eats / DoorDash)

Use the same Alambda base URL as the grocery API: `https://alambda-grocery-api.onrender.com`. The app calls Alambda; Alambda calls X-Byte's restaurant endpoints server-side. Do not call X-Byte directly from the app or embed its API key.

| User action | Route | Supplier route |
| --- | --- | --- |
| Search restaurants | `GET /api/v1/restaurants/search?provider=ubereats&keyword=burgers&zip=63131&page=1` | `https://dl295.xbyteapi.com/restaurant_list` |
| Load a selected restaurant's menu | `GET /api/v1/restaurants/menu?provider=ubereats&restaurant_url=<URL-encoded restaurant_url>` | `https://dl295.xbyteapi.com/restaurant_menu` |

Use `provider=doordash` for DoorDash. X-Byte's test email specifies restaurant-search coverage for ZIPs 63131, 63103, and 63113; the restaurant-menu endpoint is configured for the 63131 address. Alambda preserves the submitted `keyword` and returns `provider_keyword`, the normalized value sent to X-Byte. Verified `burger`, `burgers`, `hamburger`, and `hamburgers` inputs map to `Burgers`. A simple maximum-price phrase such as `burger under $20` is removed from the upstream search keyword and returned as `menu_price_filter.maximum_menu_item_price` (USD); this is metadata for client-side menu review only and does not filter results or guarantee final prices. Do not invent mappings for unverified synonyms: X-Byte's supported category vocabulary is incomplete. If X-Byte rejects a keyword, Alambda returns HTTP 422 `unsupported_keyword` with sanitized `upstream_status`, `upstream_message`, and `upstream_request_id` where available; this is a provider vocabulary limitation, not an empty result. Search returns the supplier response in `data`; restaurant records are `data.response.results[]` with fields such as `Restaurant Name`, `Restaurant Url`, `Restaurant ID`, `Rating`, `Review Count`, and `Delivery ETA`. The page fields are `data.response['Page Number']` and `data.response['Has Next Page']`. Preserve the returned `Restaurant Url` and pass it URL-encoded to the menu route. Uber Eats menu entries are under `data.response.results.category_list[].['Item List'][]`; DoorDash menu entries are under `data.response.results.Menus[].category_list[].['Item List'][]`. Menu item image URLs and observed price strings are preserved. The API removes supplier diagnostic request URLs from `data` because they echo the API key.

The API uses its server-side `XBYTE_RESTAURANT_API_KEY`, or the existing `XBYTE_API_KEY` / `XBYTE_GROCERY_API_KEY` credential if the dedicated key is unset. The credential is sent upstream only in the `X-API-Key` header for listings and menus; it never belongs in the mobile app.

ZIP is search context only. Restaurant branch location and delivery eligibility are not verified. Menu prices are observations and may change; options, fees, taxes, and checkout totals are not represented as verified. These routes discover listings and menus only: they do not create an Uber Eats/DoorDash cart or place an order. The restaurant search path is separate from Northfork grocery checkout.

## X-Byte feed and coverage

The server calls `https://dl295.xbyteapi.com/store_discovery?zipcode=…&page=…` and `https://dl295.xbyteapi.com/product_details?zipcode=…&keyword=…&page=…`. It sends the server-side key in the `X-API-Key` header only. The product endpoint returns a combined ZIP feed; Alambda filters it to the selected store and `source_platform` before returning app results. Pagination is reported through `has_next_page`. A basket label may return candidates tagged `query_match_type: category_fallback` when only a category-level match is found or the title includes an unrequested variant (for example, Plantain Bananas for a bananas query). These are not exact identity matches and require shopper review. Rows missing requested brand, flavor, type, or package-size qualifiers are excluded; shoppers must still review the returned title and size before selecting. Preserve `coverage_complete`, `warnings`, and provider diagnostics. An incomplete scan means missing products are unknown, not unavailable.

Configure the credential on the server as `XBYTE_DL295_API_KEY`, or reuse the existing `XBYTE_API_KEY` / `XBYTE_GROCERY_API_KEY`. Never place credentials in the mobile app, URL query parameters, or logs.

## Client sequence

1. Call `/api/v1/stores?zip=<ZIP>` and display returned stores. Save the exact `selection_id`, `retailer_key`, `product_provider`, and `checkout_provider`.
2. Search with `POST /api/v1/search`:

```json
{
  "zip": "63129",
  "selected_store_id": "xbyte:schnucks:209",
  "queries": ["milk", "eggs", "bananas"]
}
```

3. Keep `search_id` and each item `id`. Preserve `source_provider`, price, availability, ZIP evidence, branch verification, coverage warnings, and request ID. Do not claim on-shelf stock or delivery eligibility from a ZIP match.
4. For checkout, call `/api/v1/checkout/stores?zip=<ZIP>`. Choose a Northfork candidate for the same retailer/ZIP. Do not pass an X-Byte store ID as a Northfork store ID.
5. Submit chosen `search_id`, product item IDs, and Northfork store identity to `/api/v1/checkout/resolve`. Review the Northfork product mapping and quantities. Then call `/api/v1/checkout/handoff` with the Northfork IDs returned by resolve and open the resulting `handoff_url`.
6. Treat `handoff_url` as a handoff only. The user must review the retailer cart; `cart_updated:false` and `order_placed:false` remain meaningful until independently verified.

## Local app basket, compare, and Smart Squeeze

`POST /api/v1/cart` updates only the app-owned basket. `/api/v1/offers/compare`, `/api/v1/smart-squeeze`, and `/api/v1/savings` operate on current server-issued search/item references and do not call another provider. Only report savings when the API marks offers eligible with the required identity, price-unit, freshness, and location evidence. Keep exact item/search IDs for Undo and checkout.

`/api/v1/compare` is a legacy catalog inspection route; it is not the active live search route. Live modes return HTTP 410. Historical catalog rows may use legacy provider labels and must not be rendered as fresh selected-store offers.

## Error and deployment handling

A provider error is not an empty result and must not trigger a fallback. Restaurant provider HTTP failures include `upstream_status` and a sanitized `upstream_message` when supplied; use these to distinguish authentication/permission failures from request errors. Diagnostic request URLs are removed and the key is redacted. Keep the HTTP status, error code/message, request ID, ZIP, selected store ID, app build, and timestamp for diagnosis. Never log API keys, authorization headers, or full street addresses.

The API contract can be verified locally with `python -m unittest -v test_xbyte_grocery.py test_store_selection.py test_northfork_checkout.py`. Fixture tests do not prove deployed credentials or live supplier availability; verify the deployed `/openapi.json`, `/api/v1/stores`, selected-store `/api/v1/search`, Northfork resolve, and handoff separately.
