"""Combined store selection with explicit supplier routing and provenance."""
import hashlib
import json
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from connector import ConnectorError
from location_context import current_location
from northfork_checkout import CheckoutError, NorthforkClient, normalize_store, safe_store
from provider_session import request_context_id

NORTHFORK_SEARCH_RETAILERS = frozenset({'walmart', 'target'})


def product_provider(retailer):
    return 'northfork' if retailer in NORTHFORK_SEARCH_RETAILERS else 'xbyte_foodspark'


def search_requirements(provider):
    """Describe required search inputs without inferring them from retailer names."""
    if provider == 'xbyte_foodspark':
        return {
            'provider': provider,
            'full_address_required': True,
            'required_fields': ['location.address.line1', 'location.address.city',
                                'location.address.region', 'location.postal_code'],
            # Store discovery receives ZIP only, so these fields still need to be
            # supplied on a subsequent product-search request.
            'missing_fields': ['location.address.line1', 'location.address.city',
                               'location.address.region'],
            'address_line2_required': False,
        }
    return {
        'provider': provider,
        'full_address_required': False,
        'required_fields': ['selected_store_id', 'query'],
        'missing_fields': [],
        'address_line2_required': False,
    }


def selection_retailer(selection_id):
    parts = selection_id.split(':') if isinstance(selection_id, str) else []
    if len(parts) != 3 or parts[0] not in ('northfork', 'xbyte_foodspark') or not all(parts):
        raise ValueError('Use a selection_id returned by /api/v1/stores.')
    if parts[0] == 'xbyte_foodspark' and parts[1] != 'schnucks':
        raise ValueError('Unknown Xbyte store directory.')
    return parts[1] if parts[1] != 'instacart' else None


class StoreSelection:
    def __init__(self, client_factory=NorthforkClient, clock=time.time, directory=None):
        self.client_factory, self.clock = client_factory, clock
        self.directory = directory if directory is not None else json.loads(
            Path(__file__).with_name('xbyte-store-directory.json').read_text())
        self.cache = {}
        self.lock = threading.RLock()

    def discover(self, zip_code):
        now = self.clock()
        with self.lock:
            cached = self.cache.get(zip_code)
            if cached and now - cached[0] < 300:
                return {**cached[1], 'cache': {'hit': True, 'age_seconds': int(now - cached[0])}}
        stores = []
        for row in self.directory['stores']:
            if row['zip'] == zip_code:
                provider = 'xbyte_foodspark'
                stores.append({**row, 'selection_id': 'xbyte_foodspark:schnucks:' + row['identifier'],
                    'provider': provider, 'source_provider': provider,
                    'source_kind': 'vendor_directory', 'supplied_on': self.directory['supplied_on'],
                    'product_provider': provider, 'checkout_provider': 'northfork',
                    'requested_zip': zip_code, 'physical_branch_zip': str(row['zip']),
                    'store_branch_verified': False,
                    'search_requirements': search_requirements(provider)})
        errors = []
        try:
            payload = self.client_factory().stores(zip_code)
            rows = payload.get('data')
            if not isinstance(rows, list):
                raise CheckoutError('invalid_provider_response', 'Northfork returned an invalid store list.')
            for raw in rows:
                row = normalize_store(raw)
                if not isinstance(row, dict) or not all(row.get(k) for k in ('identifier', 'name', 'provider', 'retailer_key')):
                    continue
                safe = safe_store(row, zip_code)
                provider = product_provider(row['retailer_key'])
                stores.append({**safe,
                    'selection_id': 'northfork:' + row['provider'] + ':' + str(row['identifier']),
                    'source_provider': 'northfork', 'source_kind': 'live',
                    'product_provider': provider,
                    'checkout_provider': 'northfork', 'requested_zip': zip_code,
                    'physical_branch_zip': str(safe.get('zip') or zip_code),
                    'store_branch_verified': False,
                    'search_requirements': search_requirements(provider)})
            if payload.get('pagination_truncated'):
                errors.append({'provider': 'northfork', 'code': 'pagination_truncated'})
        except CheckoutError as error:
            errors.append({'provider': 'northfork', 'code': error.code})
        # Cross-provider IDs and incomplete branch labels are kept distinct.
        unique = {row['selection_id']: row for row in stores}
        source_provider_counts = {'xbyte_foodspark': 0, 'northfork': 0}
        source_kind_counts = {'vendor_directory': 0, 'live': 0}
        for row in unique.values():
            source_provider_counts[row['source_provider']] = source_provider_counts.get(row['source_provider'], 0) + 1
            source_kind_counts[row['source_kind']] = source_kind_counts.get(row['source_kind'], 0) + 1
        result = {'status': 'partial' if errors else 'ok', 'zip': zip_code,
            'requested_zip': zip_code,
            'retrieved_at': datetime.fromtimestamp(now, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z'),
            'total_count': len(unique),
            'counts_by_source': source_provider_counts,
            'counts_by_source_kind': source_kind_counts,
            'stores': list(unique.values()), 'provider_errors': errors,
            'sources': [{'provider': 'xbyte_foodspark', 'mode': 'vendor_directory',
                         'supplied_on': self.directory['supplied_on']},
                        {'provider': 'northfork', 'mode': 'live'}],
            'cache': {'hit': False, 'age_seconds': 0},
            'delivery_serviceability_verified': False}
        if not errors:
            with self.lock:
                self.cache[zip_code] = (now, result)
                while len(self.cache) > 100:
                    self.cache.pop(next(iter(self.cache)))
        return result

    def selected(self, zip_code, selection_id):
        selection_retailer(selection_id)
        result = self.discover(zip_code)
        store = next((s for s in result['stores'] if s['selection_id'] == selection_id), None)
        if store is None:
            raise ConnectorError('store_not_found', 'Select a store returned for this ZIP code.')
        return store

    def search(self, zip_code, queries, retailer, allow, xbyte_search, browser_search):
        location = current_location(zip_code)
        selection_id = location.get('selected_store_id')
        if not selection_id:
            # Preserve existing callers until they adopt explicit store selection.
            return xbyte_search(zip_code, queries, retailer, allow, browser_search)
        store = self.selected(zip_code, selection_id)
        if retailer and retailer != store['retailer_key']:
            raise ConnectorError('store_mismatch', 'The retailer conflicts with the selected store.')
        if store['product_provider'] == 'xbyte_foodspark':
            if not location.get('address'):
                raise ConnectorError('location_required', 'Supply a delivery address to search this Xbyte store.')
            import os
            if not os.getenv('FOODSPARK_API_KEY', '').strip():
                raise ConnectorError('not_configured', 'Xbyte product search is not configured.')
            result = xbyte_search(zip_code, queries, store['retailer_key'], allow, browser_search)
        else:
            result = self._northfork_products(zip_code, queries, store, location)
        return {**result, 'selected_store': store,
                'items': [{**item, 'selected_store_id': selection_id} for item in result['items']]}

    def _northfork_products(self, zip_code, queries, store, location):
        try:
            response = self.client_factory().resolve(store, [{'name': q} for q in queries])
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
        items = {}
        for query, ingredient in zip(queries, ingredients):
            if not isinstance(ingredient, dict) or not isinstance(ingredient.get('products'), list):
                raise ConnectorError('connector_error', 'Northfork returned invalid product candidates.')
            for product in ingredient['products']:
                if not isinstance(product, dict):
                    continue
                external_id = product.get('item_id') if store['provider'] == 'walmart' else None
                external_id = external_id or product.get('external_id')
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
                items[(query, item_id)] = {'id': item_id, 'name': product['name'],
                    'brand': product.get('brand'), 'size': ' '.join(str(product[k]) for k in ('size', 'unit_of_size') if product.get(k) is not None),
                    'price': float(cents / 100), 'currency': 'USD', 'query': query,
                    'retailer': store['retailer_key'], 'source': 'northfork', 'source_provider': 'northfork',
                    'provider_location_id': store['identifier'], 'northfork_provider': store['provider'],
                    'external_id': str(external_id), 'image_url': product.get('image_url'),
                    'url': product.get('pdp_url'), 'availability': 'in_stock',
                    'price_basis': 'per_item' if unit == 'pce' else 'unspecified',
                    'price_basis_verified': unit == 'pce', 'price_unit': 'item' if unit == 'pce' else None}
        return {'items': list(items.values()), 'source_provider': 'northfork',
            'location': {'requested_zip': zip_code, 'observed_zip': None, 'verified': False,
                         'context_id': request_context_id(location), 'store_branch_verified': True,
                         'delivery_serviceability_verified': False},
            'warnings': ['Northfork ingredient matches require shopper review. Delivery eligibility is checked by the retailer.'],
            'retailers': [{'id': store['retailer_key'], 'name': store['name'], 'products_returned': len(items)}]}
