# Provider Lab

The provider lab is isolated from normal grocery search and checkout. Fixture mode returns synthetic schema examples and makes no supplier calls. It does not prove a provider account, store, product, price, or cart is available.

The active X-Byte grocery integration is tested through the selected-store flow:

1. `GET /api/v1/stores?zip=<ZIP>`
2. `POST /api/v1/search` with the returned `selected_store_id`
3. Northfork `/api/v1/checkout/stores`, `/resolve`, and `/handoff`

Normal search sends X-Byte requests to the DL295 `/store_discovery` and `/product_details` endpoints with the server-side `X-API-Key` header. It uses `XBYTE_DL295_API_KEY`, falling back to the existing `XBYTE_API_KEY` or `XBYTE_GROCERY_API_KEY`. Walmart and Target product search use Northfork. All checkout uses Northfork. Live X-Byte provider-lab reads are disabled; fixture results must never be presented as current offers.

The lab uses a legacy internal X-Byte fixture identifier for backwards-compatible synthetic samples. That identifier does not select a FoodSpark host or enable any live call. No supplier key belongs in an app, browser, log, or shared URL.
