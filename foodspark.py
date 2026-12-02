"""FoodSpark demo adapter for address-scoped retailer searches."""
import hashlib
import json
import os
import re
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

import deadline
from connector import ConnectorError
from location_context import current_location
from provider_session import request_context_id
from telemetry import emit


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def safe_response_hint(payload):
    """Classify a vendor envelope without logging text, addresses, or credentials."""
    response = payload.get('response') if isinstance(payload, dict) else None
    response_error = response.get('error') if isinstance(response, dict) else None
    # The request log carries the actual upstream HTTP result. Prefer it over
    # the provider's generic error text, which often omits the useful status.
    for node in (payload.get('request_log'), response_error, response, payload):
        if not isinstance(node, dict):
            continue
        for field in ('status', 'status_code', 'statusCode', 'code', 'error_code'):
            value = node.get(field)
            if type(value) is int and 300 <= value <= 599:
                return f'upstream_status_{value}'
            if isinstance(value, str) and re.fullmatch(r'[3-5][0-9]{2}', value.strip()):
                return f'upstream_status_{value.strip()}'
        if node.get('success') is False or str(node.get('status', '')).lower() in ('error', 'failed', 'failure'):
            return 'upstream_failure_envelope'
        if node.get('error') or node.get('errors'):
            return 'upstream_error_field'
    return 'missing_store_details'


def provider_error_for_hint(hint):
    """Translate the vendor's inner HTTP status into the API's stable errors."""
    match = re.fullmatch(r'upstream_status_(\d{3})', str(hint))
    if not match:
        return 'connector_error', 'FoodSpark did not return a valid search result.'
    status = int(match.group(1))
    if status in (401, 403):
        return 'provider_authentication_failed', 'FoodSpark rejected its configured access.'
    if status in (402, 429):
        return 'provider_quota', 'FoodSpark rejected the request because of usage limits.'
    if status in (408, 504):
        return 'provider_timeout', 'FoodSpark timed out during product search.'
    if status in (400, 404, 422):
        return 'location_unsupported', 'FoodSpark could not serve this retailer and location.'
    return 'connector_error', 'FoodSpark did not return a valid search result.'


def search_live(zip_code, queries, retailer, allow, browser_search):
    key = os.getenv('FOODSPARK_API_KEY', '').strip()
    location = current_location(zip_code)
    address = location.get('address')
    if not key or not retailer or not address:
        payload = browser_search(zip_code, queries, retailer, allow)
        return {**payload, 'source_provider': 'instacart_browser',
                'items': [{**item, 'source_provider': 'instacart_browser'}
                          for item in payload['items']]}

    # Suppliers can acknowledge the street (including unit) or the complete
    # address we sent. Accept only those exact contexts, ignoring case/spacing.
    def normalize_address(value):
        tokens = re.findall(r'[a-z0-9]+', str(value or '').casefold())
        aliases = {'ctr': 'center', 'centre': 'center', 'rd': 'road', 'ave': 'avenue',
                   'blvd': 'boulevard', 'dr': 'drive', 'ln': 'lane', 'hwy': 'highway'}
        normalized = []
        for index, token in enumerate(tokens):
            if token == 'st':
                token = 'saint' if index + 1 < len(tokens) and tokens[index + 1] == 'louis' else 'street'
            normalized.append(aliases.get(token, token))
        return ' '.join(normalized)
    street_address = ', '.join(filter(None, (address['line1'], address.get('line2'))))
    full_address = ', '.join((street_address, address['city'], address['region'] + ' ' + zip_code))
    expected_addresses = {normalize_address(street_address), normalize_address(full_address)}

    items = {}
    for query in queries:
        params = {
            'country': 'usa', 'platform': 'web', 'domain': 'instacart',
            'endpoint_type': 'dl295_search_by_addr_brand_slug_and_keyword',
            'brand_slug': retailer, 'search_term': query, 'zipcode': zip_code,
            'address': full_address,
            'api_key': key,
        }
        request = Request('https://foodsparkfastapiframework.xbyte.io/search?' + urlencode(params))
        stage = 'upstream_request'
        upstream_http_status = None
        try:
            with build_opener(NoRedirect()).open(request, timeout=deadline.bounded_seconds(30)) as response:
                status = getattr(response, 'status', None)
                if type(status) is int and 100 <= status <= 599:
                    upstream_http_status = status
                stage = 'response_read'
                raw = response.read(1_000_001)
            stage = 'response_size'
            if len(raw) > 1_000_000:
                raise ValueError('Oversized response')
            stage = 'json_decode'
            payload = json.loads(raw)
            hint = safe_response_hint(payload)
            request_log = payload.get('request_log') if isinstance(payload, dict) else None
            inner_status = str(request_log.get('status', '')) if isinstance(request_log, dict) else ''
            if inner_status != '200' or hint.startswith('upstream_status_'):
                emit('foodspark_response_rejected', provider='xbyte_foodspark', stage='request_log_status',
                     status=hint, http_status=upstream_http_status)
                code, message = provider_error_for_hint(hint)
                raise ConnectorError(code, message)
            stage = 'response_envelope'
            result = payload['response']
            stage = 'store_details'
            if not isinstance(result, dict) or not isinstance(result.get('store_details'), dict):
                emit('foodspark_response_rejected', provider='xbyte_foodspark', stage=stage,
                     status=safe_response_hint(payload), http_status=upstream_http_status)
                raise ConnectorError('connector_error', 'FoodSpark did not return store details for this search.')
            store = result['store_details']
            stage = 'product_results'
            rows = result['results']
            stage = 'request_log_status'
            if not isinstance(rows, list):
                raise ValueError('Unexpected provider result')
        except HTTPError as error:
            emit('foodspark_failure', provider='xbyte_foodspark', stage='upstream_http', http_status=error.code)
            code = 'provider_quota' if error.code in (402, 429) else 'connector_error'
            raise ConnectorError(code, f'FoodSpark returned HTTP {error.code}.') from None
        except TimeoutError:
            emit('foodspark_failure', provider='xbyte_foodspark', stage=stage, error_type='TimeoutError')
            raise ConnectorError('provider_timeout', 'FoodSpark search timed out.') from None
        except (OSError, ValueError, KeyError, TypeError) as error:
            emit('foodspark_failure', provider='xbyte_foodspark', stage=stage,
                 error_type=type(error).__name__, http_status=upstream_http_status)
            raise ConnectorError('connector_error', 'FoodSpark did not return a valid search result.') from None

        mismatches = []
        if str(store.get('Delivery Zip Code')) != zip_code:
            mismatches.append('ZIP')
        if store.get('Store Slug') != retailer:
            mismatches.append('retailer')
        if normalize_address(store.get('Delivery Address')) not in expected_addresses:
            mismatches.append('street address')
        if mismatches:
            # Report field names only, never supplier payloads or address values.
            raise ConnectorError('location_unsupported', 'FoodSpark did not confirm the requested ' + ', '.join(mismatches) + '.')

        for row in rows:
            if not isinstance(row, dict):
                continue
            name, size = row.get('Product Name'), row.get('Unit Size')
            price = re.fullmatch(r'\$([0-9]+(?:\.[0-9]{2})?)', str(row.get('Price')))
            if not isinstance(name, str) or not name.strip() or not price:
                continue
            identity = json.dumps([retailer, store.get('Store Location ID'), name, size])
            item_id = hashlib.sha256(identity.encode()).hexdigest()[:24]
            items[(query, item_id)] = {
                'id': item_id, 'name': name, 'size': size, 'price': float(price[1]),
                'currency': 'USD', 'query': query, 'retailer': retailer,
                'source': 'foodspark', 'source_provider': 'xbyte_foodspark',
                'observed_zip': zip_code, 'image_url': None,
                'url': None, 'price_basis': 'unspecified', 'price_basis_verified': False,
                'availability': row.get('Availability'),
            }

    return {
        'items': list(items.values()), 'source_provider': 'xbyte_foodspark',
        'location': {
            'requested_zip': zip_code, 'observed_zip': zip_code, 'verified': True,
            'context_id': request_context_id(location), 'address_selected': True,
            'verification_method': 'foodspark_delivery_address', 'verification_scope': 'zip_only',
            'delivery_serviceability_verified': False, 'store_branch_verified': False,
        },
        'retailers': [{'id': retailer, 'name': retailer, 'products_returned': len(items)}],
        'warnings': [], 'coverage_complete': False,
    }
