# Alambda Grocery API

## Active grocery flow

The API uses only X-Byte and Northfork for store discovery and product search. Northfork handles every checkout resolve and handoff. Store discovery calls the independent providers concurrently and reports per-provider elapsed milliseconds; X-Byte page counts aggregate across configured chains.

| Step | Route | Provider behavior |
| --- | --- | --- |
| Discover stores near a ZIP | `GET /api/v1/stores?zip=63129` | Combines live branches derived from X-Byte's DL295 `grocery_Store_list` feed and eligible Northfork stores. Each row preserves its `selection_id`, `source_provider`, `product_provider`, and `checkout_provider`. |
| Search a selected store | `POST /api/v1/search` | Requires that `selection_id`. Walmart and Target use Northfork; supported X-Byte chains use `https://dl295.xbyteapi.com/grocery_Store_list`. There is no browser or FoodSpark-hosted fallback. |
| Compare/validate app offers | `POST /api/v1/offers/compare`, `/api/v1/smart-squeeze`, `/api/v1/savings` | Operates on server-issued search/item references and does not fetch another provider. Eligibility depends on the evidence fields returned by suppliers. |
| Choose checkout branch | `GET /api/v1/checkout/stores?zip=63129` | Returns Northfork checkout candidates. These Northfork IDs are distinct from X-Byte store IDs. |
| Resolve products and open cart | `POST /api/v1/checkout/resolve`, then `/api/v1/checkout/handoff` | Northfork resolves the selected products for the chosen Northfork store and returns its retailer-specific handoff URL. The API does not place an order. |

### X-Byte feed behavior

The supplied DL295 endpoint accepts `apikey`, `Chain`, `zipcode`, and `Page`. It returns a paginated feed; keyword parameters are not relied on. The API locally matches product terms across up to eight pages. It first requires all meaningful query terms to match the product title; if a long basket label does not match exactly, it retries locally using the title-ending core product/category term plus all matching query qualifiers, including brand, flavor, type, and size percentages. Candidates missing any requested brand, flavor, type, or package-size qualifier are excluded. Matching fallback results are labeled `query_match_type: category_fallback` so the shopper can review them. Responses disclose `coverage_complete` and warnings when the feed was not exhausted. A missing result in an incomplete scan does not prove that the product is unavailable. X-Byte has not confirmed a server-side product filter; deeper searches require an indexed feed or a vendor-supported product filter.

The X-Byte key is server-side only. Configure `XBYTE_API_KEY` (or `XBYTE_GROCERY_API_KEY`). Never put the key in the app, logs, screenshots, or URLs shared with users.

ZIP agreement is not proof of branch stock or delivery serviceability. Preserve the provider, selected store IDs, search IDs, warnings, and `X-Request-ID`. Do not relabel X-Byte offers as Northfork prices or infer that a product was added to a cart from a returned handoff URL.

## Client sequence

1. Call `/api/v1/stores?zip=<five-digit ZIP>` and show only returned candidates. Keep each `selection_id` exactly.
2. Send `POST /api/v1/search` with `zip`, `selected_store_id`, and one to three `query`/`queries` values. The API derives the retailer and supplier from the selected store.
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
