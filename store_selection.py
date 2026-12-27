"""Combined store selection with explicit supplier routing and provenance."""
import hashlib
import re
import deadline
import contextvars
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from pathlib import Path

from connector import ConnectorError
from location_context import current_location
from northfork_checkout import CheckoutError, NorthforkClient, normalize_store, safe_store
from provider_session import request_context_id
from telemetry import emit
from xbyte_grocery import XbyteError, api_key as xbyte_api_key, chain_name, discover_stores

NORTHFORK_SEARCH_RETAILERS = frozenset({'walmart', 'target'})


def product_provider(retailer):
    return 'northfork' if retailer in NORTHFORK_SEARCH_RETAILERS else 'xbyte'


def selection_retailer(selection_id):
    parts = selection_id.split(':') if isinstance(selection_id, str) else []
    if len(parts) != 3 or parts[0] not in ('northfork', 'xbyte') or not all(parts):
        raise ValueError('Use a selection_id returned by /api/v1/stores.')
    if parts[0] == 'xbyte' and not chain_name(parts[1]):
        raise ValueError('Unknown Xbyte store directory.')
    return parts[1] if parts[1] != 'instacart' else None


def shop_review_options(client, store, query):
    """Packaged shop products for an explicit choice, never a UPC mapping."""
    text = re.sub(r'\s*\([^()]*\d[^()]*\)\s*$', '', query)
    terms = re.findall(r'\w+', text.lower())
    if not terms:
        return []
    hits = client.shop_search(store, ' '.join(terms)[:100])
    choices = []
    for hit in hits:
        if (hit.get('in_stock') is not True or
                hit.get('provider', store['provider']) != store['provider'] or
                str(hit.get('store_identifier', store['identifier'])) != str(store['identifier'])):
            continue
        meta, pack, price = (hit.get(k) for k in ('meta', 'size', 'price'))
        if not all(isinstance(obj, dict) for obj in (meta, pack, price)):
            continue
        sku, title, amount = hit.get('external_id'), meta.get('title'), pack.get('size')
        if (not re.fullmatch(r'[0-9]+', str(sku)) or not isinstance(title, str) or not title.strip()
                or type(amount) not in (float, int) or not 0 < amount < 100000
                or not isinstance(pack.get('unit_name'), str) or not pack['unit_name'] or price.get('order_type') != 'pce'
                or type(price.get('price')) is not int or price['price'] <= 0):
            continue
        brand = meta.get('brand_name')
        if not isinstance(brand, str) or brand.strip().lower() in ('na', 'n/a', 'unknown'):
            brand = ''
        label = title if not brand or title.lower().startswith(brand.lower()) else brand + ' ' + title
        if not set(terms).issubset(re.findall(r'\w+', label.lower())):
            continue
        choices.append(dict(external_id=str(sku), name=label, brand=brand or None, size=f'{amount:g}',
                            unit_of_size=pack['unit_name'], unit_of_order='pce', price=price['price'],
                            currency_code='USD', in_stock=True, pdp_url=hit.get('pdp_url')))
    emit('checkout_shop_review', raw_record_count=len(hits), item_count=len(choices))
    # Prefer the requested pack for review. A matching size never implies
    # barcode identity. X-Byte describes fluid milk gallons as 128 oz.
    wanted = re.search(r'\((\d+(?:\.\d+)?)\s*(fl oz|oz|count|ct|gal)\)$', query.strip(), re.I)
    if wanted:
        def pack(amount, unit):
            value = Decimal(amount)
            unit = unit.lower()
            if 'milk' in terms and unit in ('gal', 'fl oz', 'oz'):
                return ('milk', value * 128 if unit == 'gal' else value)
            return ('count' if unit in ('ct', 'pcs', 'count') else unit, value)
        target = pack(*wanted.groups())
        choices.sort(key=lambda p: pack(p['size'], p['unit_of_size']) != target)
    return choices


class StoreSelection:
    def __init__(self, client_factory=NorthforkClient, clock=time.time, directory=None):
        self.client_factory, self.clock = client_factory, clock
        self.directory = directory if directory is not None else json.loads(
            Path(__file__).with_name('xbyte-store-directory.json').read_text())
        self.cache = {}
        self.lock = threading.RLock()

    def _discover_xbyte(self, zip_code, chains):
        stores, errors, pages_scanned = [], [], 0
        coverage_complete = 'schnucks' not in chains
        started = time.monotonic()
        if 'schnucks' in chains:
            try:
                live_rows, _, pages, has_more = discover_stores(zip_code)
                stores.extend(live_rows)
                pages_scanned += pages
                coverage_complete = True
                if has_more:
                    coverage_complete = False
                    errors.append({'provider': 'xbyte', 'code': 'pagination_truncated'})
            except XbyteError as error:
                coverage_complete = False
                errors.append({'provider': 'xbyte', 'code': error.code})
        return stores, errors, pages_scanned, coverage_complete, round((time.monotonic() - started) * 1000)

    def _discover_northfork(self, zip_code, *, checkout_schnucks=False):
        stores, errors = [], []
        started = time.monotonic()
        try:
            payload = self.client_factory().stores(zip_code)
            rows = payload.get('data')
            if not isinstance(rows, list):
                raise CheckoutError('invalid_provider_response', 'Northfork returned an invalid store list.')
            for raw in rows:
                row = normalize_store(raw)
                if not isinstance(row, dict) or not all(row.get(k) for k in ('identifier', 'name', 'provider', 'retailer_key')):
                    continue
                if checkout_schnucks:
                    if row['provider'] != 'instacart' or row['retailer_key'] != 'schnucks':
                        continue
                elif product_provider(row['retailer_key']) == 'xbyte':
                    continue
                stores.append({**safe_store(row, zip_code),
                    'selection_id': 'northfork:' + row['provider'] + ':' + str(row['identifier']),
                    'source_provider': 'northfork', 'source_kind': 'live',
                    'product_provider': 'northfork',
                    'checkout_provider': 'northfork', 'requested_zip': zip_code,
                    'store_branch_verified': False})
            if payload.get('pagination_truncated'):
                errors.append({'provider': 'northfork', 'code': 'pagination_truncated'})
        except CheckoutError as error:
            errors.append({'provider': 'northfork', 'code': error.code})
        return stores, errors, round((time.monotonic() - started) * 1000)

    def discover(self, zip_code):
        now = self.clock()
        with self.lock:
            cached = self.cache.get(zip_code)
            if cached and now - cached[0] < 300:
                return {**cached[1], 'cache': {'hit': True, 'age_seconds': int(now - cached[0])}}
        chains = sorted({str(row.get('retailer_key') or '').casefold()
                         for row in self.directory.get('stores', [])
                         if chain_name(row.get('retailer_key'))})
        # These suppliers are independent. Carry the request context into both
        # workers so request ID and deadline behavior remain consistent.
        with ThreadPoolExecutor(max_workers=2) as executor:
            xbyte_context = contextvars.copy_context()
            northfork_context = contextvars.copy_context()
            xbyte_future = executor.submit(xbyte_context.run, self._discover_xbyte, zip_code, chains)
            northfork_future = executor.submit(northfork_context.run, self._discover_northfork, zip_code)
            xbyte_stores, xbyte_errors, pages_scanned, xbyte_coverage_complete, xbyte_elapsed_ms = xbyte_future.result()
            northfork_stores, northfork_errors, northfork_elapsed_ms = northfork_future.result()
        stores = xbyte_stores + northfork_stores
        errors = xbyte_errors + northfork_errors
        # Cross-provider IDs and incomplete branch labels are kept distinct.
        unique = {row['selection_id']: row for row in stores}
        result = {'status': 'partial' if errors else 'ok', 'zip': zip_code,
            'stores': list(unique.values()), 'provider_errors': errors,
            'sources': [{'provider': 'xbyte', 'mode': 'dl295_store_discovery',
                         'pages_scanned': pages_scanned,
                         'coverage_complete': xbyte_coverage_complete,
                         'elapsed_ms': xbyte_elapsed_ms},
                        {'provider': 'northfork', 'mode': 'live',
                         'elapsed_ms': northfork_elapsed_ms}],
            'cache': {'hit': False, 'age_seconds': 0},
            'delivery_serviceability_verified': False}
        if not any(error['code'] != 'pagination_truncated' for error in errors):
            with self.lock:
                self.cache[zip_code] = (now, result)
                while len(self.cache) > 100:
                    self.cache.pop(next(iter(self.cache)))
        return result

    def selected(self, zip_code, selection_id):
        selection_retailer(selection_id)
        # A shopper may explicitly start a separate search at a checkout shop.
        # Never reinterpret an X-Byte selection as a Northfork product.
        if selection_id.startswith('northfork:instacart:'):
            shops, errors, _ = self._discover_northfork(zip_code, checkout_schnucks=True)
            matches = [shop for shop in shops if shop['selection_id'] == selection_id]
            if errors:
                raise ConnectorError(errors[0]['code'], 'Could not verify the checkout shop.')
            if len(matches) != 1:
                raise ConnectorError('store_not_found', 'Choose a unique Schnucks shop for this ZIP.')
            return matches[0]
        result = self.discover(zip_code)
        store = next((s for s in result['stores'] if s['selection_id'] == selection_id), None)
        if store is None:
            raise ConnectorError('store_not_found', 'Select a store returned for this ZIP code.')
        return store

    def search(self, zip_code, queries, retailer, allow, xbyte_search):
        location = current_location(zip_code)
        selection_id = location.get('selected_store_id')
        if not selection_id:
            raise ConnectorError('store_required', 'Choose a store from ZIP-based discovery before searching products.')
        store = self.selected(zip_code, selection_id)
        if retailer and retailer != store['retailer_key']:
            raise ConnectorError('store_mismatch', 'The retailer conflicts with the selected store.')
        if store['product_provider'] == 'xbyte':
            if not xbyte_api_key():
                raise ConnectorError('not_configured', 'X-Byte grocery access is not configured.')
            result = xbyte_search(zip_code, queries, store['retailer_key'], allow, selected_store=store)
        else:
            result = self._northfork_products(zip_code, queries, store, location)
        return {**result, 'selected_store': store,
                'items': [{**item, 'selected_store_id': selection_id} for item in result['items']]}

    def _northfork_products(self, zip_code, queries, store, location):
        schnucks = store['retailer_key'] == 'schnucks'
        try:
            client = self.client_factory()
            response = client.resolve(
                store, [{'name': q} for q in queries], substitute_count=2 if schnucks else 20)
        except CheckoutError as error:
            raise ConnectorError(error.code, error.message) from None
        data = response.get('data') if isinstance(response, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get('store'), dict):
            raise ConnectorError('connector_error', 'Northfork returned an invalid product response.')
        resolved_store = data.get('store', {})
        if (str(resolved_store.get('identifier')) != store['identifier']
                or resolved_store.get('provider') != store['provider']):
            raise ConnectorError('store_mismatch', 'Northfork returned products for a different store.')
        ingredients = data.get('ingredients')
        if not isinstance(ingredients, list) or len(ingredients) != len(queries):
            raise ConnectorError('connector_error', 'Northfork returned an incomplete product response.')
        # Only supplement the explicit Schnucks alternatives screen. Retain
        # ingredient results if keyword discovery is slow or unavailable.
        if schnucks and store['provider'] == 'instacart' and isinstance(client, NorthforkClient):
            token = deadline.begin(min(8, deadline.remaining()))
            try:
                for query, ingredient in zip(queries, ingredients):
                    if deadline.remaining() < 0.5:
                        break
                    if not isinstance(ingredient, dict) or not isinstance(ingredient.get('products'), list):
                        continue
                    try:
                        extra = shop_review_options(client, store, query)
                    except CheckoutError as error:
                        emit('checkout_review_incomplete', error_code=error.code)
                        continue
                    existing = {str(p.get('external_id')) for p in ingredient['products'] if isinstance(p, dict)}
                    ingredient['products'] = [p for p in extra if p['external_id'] not in existing] + ingredient['products']
            finally:
                deadline.reset(token)
        items = {}
        for query, ingredient in zip(queries, ingredients):
            if not isinstance(ingredient, dict) or not isinstance(ingredient.get('products'), list):
                raise ConnectorError('connector_error', 'Northfork returned invalid product candidates.')
            candidates=ingredient['products']
            before=len(items)
            for product in ingredient['products']:
                if not isinstance(product, dict):
                    continue
                external_id = product.get('item_id') if store['provider'] == 'walmart' else None
                external_id = external_id or product.get('external_id')
                emit('provider_product',provider='northfork',zip=zip_code,
                     selected_store_id=store['selection_id'],search_query=query,
                     product_id=external_id,product_name=product.get('name'),
                     brand=product.get('brand'),size=' '.join(str(product[k]) for k in ('size','unit_of_size') if product.get(k) is not None),
                     price=product.get('price'),currency=product.get('currency_code'),
                     in_stock=product.get('in_stock'),availability=product.get('availability'),
                     image_present=bool(product.get('image_url')),image_url=product.get('image_url'),
                     product_url=product.get('pdp_url'))
                if not external_id or not product.get('name') or product.get('in_stock') is not True:
                    continue
                raw_price = product.get('price')
                if isinstance(raw_price, bool) or raw_price is None or product.get('currency_code') != 'USD':
                    continue
                try:
                    cents = Decimal(str(raw_price))
                    if not cents.is_finite() or cents <= 0 or cents != cents.to_integral_value():
                        continue
                except InvalidOperation:
                    continue
                item_id = hashlib.sha256(json.dumps([store['selection_id'], str(external_id)]).encode()).hexdigest()[:24]
                unit = product.get('unit_of_order')
                if schnucks and (unit != 'pce' or not str(external_id).isascii() or not str(external_id).isdigit()):
                    continue
                items[(query, item_id)] = {'id': item_id, 'name': product['name'],
                    'brand': product.get('brand'), 'size': ' '.join(str(product[k]) for k in ('size', 'unit_of_size') if product.get(k) is not None),
                    'price': float(cents / 100), 'currency': 'USD', 'query': query,
                    'retailer': store['retailer_key'], 'source': 'northfork', 'source_provider': 'northfork',
                    'provider_location_id': store['identifier'], 'northfork_provider': store['provider'],
                    'external_id': str(external_id), 'image_url': product.get('image_url'),
                    'url': product.get('pdp_url'), 'availability': 'in_stock',
                    'price_basis': 'per_item' if unit == 'pce' else 'unspecified',
                    'price_basis_verified': unit == 'pce', 'price_unit': 'item' if unit == 'pce' else None}
            accepted=len(items)-before
            images=[product.get('image_url') for product in candidates if isinstance(product,dict) and product.get('image_url')]
            emit('provider_query_result',provider='northfork',zip=zip_code,
                 selected_store_id=store['selection_id'],retailer=store['retailer_key'],
                 queries=[query],query_count=1,raw_record_count=len(candidates),
                 matched_count=accepted,filtered_count=max(0,len(candidates)-accepted),
                 image_count=len(images),missing_image_count=max(0,len(candidates)-len(images)),
                 status='ok')
        return {'items': list(items.values()), 'source_provider': 'northfork',
            'location': {'requested_zip': zip_code, 'observed_zip': None, 'verified': False,
                         'context_id': request_context_id(location), 'store_branch_verified': not schnucks,
                         'delivery_serviceability_verified': False},
            'warnings': ['Northfork ingredient matches require shopper review. Delivery eligibility is checked by the retailer.'],
            'retailers': [{'id': store['retailer_key'], 'name': store['name'], 'products_returned': len(items)}]}
