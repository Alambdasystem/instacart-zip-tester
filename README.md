# Alambda Grocery API

## Active grocery flow

The API uses only X-Byte and Northfork for store discovery and product search. Northfork handles every checkout resolve and handoff. Store discovery calls both suppliers concurrently and reports per-provider elapsed milliseconds. X-Byte's unified feed distinguishes direct Schnucks from Schnucks through Instacart with `source_platform`.

| Step | Route | Provider behavior |
| --- | --- | --- |
| Discover stores near a ZIP | `GET /api/v1/stores?zip=63131` | Combines X-Byte `/store_discovery` results with eligible Northfork stores. X-Byte records are limited to the configured Schnucks sources and preserve `source_platform`; each row also retains its provider-specific `selection_id`. |
| Search a selected store | `POST /api/v1/search` | Requires that `selection_id`. Walmart and Target use Northfork; Schnucks uses X-Byte `/product_details` with ZIP and keyword, then filters to the selected store and `source_platform`. There is no browser or FoodSpark-hosted fallback. |
| Compare/validate app offers | `POST /api/v1/offers/compare`, `/api/v1/smart-squeeze`, `/api/v1/savings` | Operates on server-issued search/item references and does not fetch another provider. Eligibility depends on the evidence fields returned by suppliers. |
| Choose checkout branch | `GET /api/v1/checkout/stores?zip=63129` | Returns Northfork checkout candidates. These Northfork IDs are distinct from X-Byte store IDs. |
| Resolve products and open cart | `POST /api/v1/checkout/resolve`, then `/api/v1/checkout/handoff` | Northfork resolves the selected products for the chosen Northfork store and returns its retailer-specific handoff URL. The API does not place an order. |

### X-Byte feed behavior

The DL295 API uses `GET /store_discovery?zipcode=…&page=…` and `GET /product_details?zipcode=…&keyword=…&page=…`. Both use the server-side key in the `X-API-Key` header only. Product search is keyword-filtered by X-Byte and returns combined Instacart/Schnucks records; Alambda filters records to the selected store ID and source platform before returning them. Pagination follows `has_next_page` through the final page without a fixed page or product-result cap; an interrupted scan returns its accumulated rows with `coverage_complete: false`. Product matching still requires meaningful requested terms to match the product title; category fallbacks remain review-required, and brand, flavor, type, and package-size qualifiers are preserved. A missing result in an incomplete scan does not prove that the product is unavailable. The initial X-Byte dataset covers ZIPs 63131 and 63139.

#### Source-specific product fields

X-Byte reports that direct Schnucks listings generally include UPCs, while its Instacart Schnucks listings do not expose UPCs. Instacart Schnucks commonly supplies `price_per_unit`; direct Schnucks may omit it. Alambda preserves the UPC as a string (including leading zeroes when present in X-Byte's response) and preserves `price_per_unit` as the provider's raw value. These fields are source-specific: a missing UPC or unit price means that source did not provide it, not that the product lacks one. The regular item price and raw unit-price observation are separate fields; do not infer a verified unit-price basis or savings from the raw value alone.

UPC can strengthen exact product matching across catalogs, but it does not currently change Alambda's Northfork resolution request: that request is still based on the X-Byte product name, brand, and size. The resolve response now carries the source UPC and source platform for review. It does not mean Northfork matched by UPC. Instacart-source products without UPC must be matched using available name, brand, variant, size, and shopper review; do not claim an exact barcode match.

The X-Byte key is server-side only. Configure `XBYTE_DL295_API_KEY`, or reuse the existing `XBYTE_API_KEY` / `XBYTE_GROCERY_API_KEY`. Never put the key in the app, logs, screenshots, or URL query parameters.

ZIP agreement is not proof of branch stock or delivery serviceability. Preserve the provider, selected store IDs, search IDs, warnings, and `X-Request-ID`. Do not relabel X-Byte offers as Northfork prices or infer that a product was added to a cart from a returned handoff URL.

## Client sequence

1. Call `/api/v1/stores?zip=<five-digit ZIP>` and show only returned candidates. Keep each `selection_id` exactly.
2. Send `POST /api/v1/search` with `zip`, `selected_store_id`, and one to sixty `query`/`queries` values. The API derives the retailer and supplier from the selected store.
3. Keep the returned `search_id`, item IDs, price evidence, `source_provider`, warnings, and location fields. Use returned IDs for local cart and offer operations.
4. When the user checks out, call `/api/v1/checkout/stores?zip=...`; let the user choose a matching Northfork store.
5. Resolve the selected search items with `/api/v1/checkout/resolve`, then pass the returned Northfork product IDs and quantities to `/api/v1/checkout/handoff`. Open the returned `handoff_url` for the shopper to review.

## Runtime settings

The main service needs `XBYTE_API_KEY` or `XBYTE_GROCERY_API_KEY` for direct X-Byte reads and `NORTHFORK_API_KEY` for Northfork discovery/search/checkout. Keys remain on the server. `CONNECTOR_ENABLED` is not required for the active selected-store product-search route. The legacy browser ingestion/provider-lab paths are not part of this grocery workflow.

## Validation

Run the focused local contract suite with:

```sh
python -m unittest -v test_xbyte_grocery.py test_store_selection.py test_northfork_checkout.py
```

A passing fixture suite validates routing and response handling, not supplier account access or deployed Render configuration. Verify live operation against `/health`, `/openapi.json`, `/api/v1/stores`, selected-store `/api/v1/search`, and Northfork checkout routes after deploying and configuring the secrets.
