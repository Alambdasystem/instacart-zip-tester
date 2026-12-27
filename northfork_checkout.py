"""Northfork retailer discovery, product resolution and cart handoff.

Northfork returns the retailers and stores enabled for a requested ZIP. X-Byte
product selections are re-resolved for the chosen Northfork store, and the
returned retailer-specific URL is opened by the app. This module never follows
the 302 and never places an order.
"""
import json
import os
import re
import socket
import threading
import time
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import deadline
from telemetry import emit

BASE = 'https://api.northfork.se'
MAX_RESPONSE_BYTES = 1_000_000
REQUEST_TIMEOUT_SECONDS = 30
# Northfork documents substitute_count in the inclusive range 0–20. Search
# requests ask for the maximum; checkout resolution keeps its conservative
# default unless a caller explicitly asks for more candidates.
MAX_SUBSTITUTE_COUNT = 20
DEFAULT_SUBSTITUTE_COUNT = 2
DIRECT_NORTHFORK_ONLY_RETAILERS = frozenset({'walmart', 'kroger', 'target'})


class CheckoutError(Exception):
    def __init__(self, code, message, http_status=502, details=None):
        self.code, self.message, self.http_status = code, message, http_status
        self.details = details or {}
        super().__init__(message)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _key():
    key = os.environ.get('NORTHFORK_API_KEY', '').strip()
    if not key or '\n' in key or '\r' in key:
        raise CheckoutError('checkout_not_configured', 'Northfork checkout access is not configured.', 503)
    return key


class NorthforkClient:
    """Small allowlisted HTTPS client; redirects are never followed."""
    def __init__(self, api_key=None):
        self.api_key = api_key or _key()

    def _request(self, path, params=None, body=None, allow_cart_redirect=False):
        if path not in ('/api/stores', '/api/smart-cart/ingredients/resolve', '/api/carts/push', '/api/discovery/products', '/api/product/lookup'):
            raise CheckoutError('unsupported_operation', 'Northfork operation is not supported.', 422)
        if path == '/api/carts/push' and not allow_cart_redirect:
            raise CheckoutError('unsupported_operation', 'Cart handoff is not allowed for this request.', 422)
        url = BASE + path
        if params:
            url += '?' + urlencode(params)
        headers = {'Accept': 'application/json', 'X-Custom-Auth': self.api_key}
        data = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
        method = 'POST' if body is not None else 'GET'
        request = Request(url, data=data, headers=headers, method=method)
        started=time.monotonic()
        ingredients=body.get('ingredients',[]) if isinstance(body,dict) else []
        queries=[str(row.get('name')) for row in ingredients if isinstance(row,dict) and row.get('name')]
        log_context={'provider':'northfork','method':method,'path':path,
                     'zip':(params or {}).get('zip'), 'offset':(params or {}).get('offset'),
                     'limit':(params or {}).get('limit'), 'queries':queries,
                     'query_count':len(queries),'line_count':len(ingredients) if isinstance(ingredients,list) else 0,
                     'request_bytes':len(data) if data else 0}
        emit('provider_request',**log_context,status='started')
        remaining = min(REQUEST_TIMEOUT_SECONDS, deadline.remaining())
        if remaining <= 0:
            emit('provider_error',**log_context,status='provider_timeout',upstream_status=504,
                 duration_ms=round((time.monotonic()-started)*1000))
            raise CheckoutError('provider_timeout', 'Northfork request exceeded its time budget.', 504)
        opener = build_opener(_NoRedirect())
        try:
            with opener.open(request, timeout=remaining) as response:
                status = getattr(response, 'status', None)
                if path == '/api/carts/push':
                    raise CheckoutError('invalid_handoff_response', 'Northfork cart handoff returned an unexpected response.', 502)
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise CheckoutError('provider_response_too_large', 'Northfork response exceeded the size limit.', 502)
            if not isinstance(status, int) or not 200 <= status < 300:
                raise CheckoutError('northfork_error', 'Northfork rejected the checkout request.', 502)
            try:
                payload = json.loads(raw, parse_constant=lambda _: None)
            except (ValueError, TypeError):
                emit('provider_error',**log_context,status='invalid_provider_response',upstream_status=status,
                     duration_ms=round((time.monotonic()-started)*1000))
                raise CheckoutError('invalid_provider_response', 'Northfork returned invalid JSON.', 502) from None
            if path in ('/api/discovery/products', '/api/product/lookup') and isinstance(payload, list):
                payload = {'data': payload}
            if not isinstance(payload, dict):
                emit('provider_error',**log_context,status='invalid_provider_response',upstream_status=status,
                     duration_ms=round((time.monotonic()-started)*1000))
                raise CheckoutError('invalid_provider_response', 'Northfork returned an invalid response.', 502)
            response_data=payload.get('data')
            product_rows=[]
            if isinstance(response_data,list):
                store_count=len(response_data)
            else:
                store_count=None
                if isinstance(response_data,dict):
                    for ingredient in response_data.get('ingredients',[]) if isinstance(response_data.get('ingredients'),list) else []:
                        if isinstance(ingredient,dict) and isinstance(ingredient.get('products'),list):
                            product_rows.extend(row for row in ingredient['products'] if isinstance(row,dict))
            images=[row.get('image_url') for row in product_rows if row.get('image_url')]
            image_hosts={}
            for image in images:
                try:
                    host=urlsplit(str(image)).hostname
                    if host:image_hosts[host]=image_hosts.get(host,0)+1
                except ValueError:pass
            response_fields={**log_context,'http_status':status,'status':'ok',
                             'duration_ms':round((time.monotonic()-started)*1000),
                             'item_count':len(product_rows),'image_count':len(images),
                             'missing_image_count':max(0,len(product_rows)-len(images)),
                             'image_hosts':image_hosts}
            if store_count is not None:response_fields['store_count']=store_count
            emit('provider_response',**response_fields)
            return payload
        except CheckoutError as error:
            emit('provider_error',**log_context,status=error.code,
                 upstream_status=error.details.get('upstream_http_status'),
                 duration_ms=round((time.monotonic()-started)*1000))
            raise
        except HTTPError as error:
            status = error.code
            location = error.headers.get('Location') if error.headers else None
            error.close()
            if path == '/api/carts/push' and status in (301, 302, 303, 307, 308):
                emit('provider_response',**log_context,status='handoff_redirect',http_status=status,
                     duration_ms=round((time.monotonic()-started)*1000))
                return {'handoff_status': status, 'location': location}
            emit('provider_error',**log_context,status='northfork_error',upstream_status=status,
                 duration_ms=round((time.monotonic()-started)*1000))
            if status in (401, 403):
                raise CheckoutError('provider_authentication_failed', 'Northfork rejected its configured access.', 502) from None
            if status in (402, 429):
                raise CheckoutError('provider_quota', 'Northfork rejected the request because of usage limits.', 429) from None
            raise CheckoutError('northfork_error', 'Northfork rejected the checkout request.', 502, {'upstream_http_status': status}) from None
        except (TimeoutError, socket.timeout):
            emit('provider_error',**log_context,status='provider_timeout',upstream_status=504,
                 duration_ms=round((time.monotonic()-started)*1000))
            raise CheckoutError('provider_timeout', 'Northfork timed out during checkout.', 504) from None
        except URLError:
            emit('provider_error',**log_context,status='provider_unavailable',upstream_status=502,
                 duration_ms=round((time.monotonic()-started)*1000))
            raise CheckoutError('provider_unavailable', 'Northfork could not be reached.', 502) from None

    def stores(self, zip_code):
        # Northfork requires explicit `providers=all`; omitting providers can
        # return no rows. Its documented page size is 10, so walk every page.
        rows = []
        page_size = 10
        for page in range(50):
            payload = self._request('/api/stores', {
                'providers': 'all', 'offset': page * page_size,
                'limit': page_size, 'zip': zip_code,
            })
            data = payload.get('data') if isinstance(payload, dict) else None
            if not isinstance(data, list):
                return payload
            rows.extend(data)
            if len(data) < page_size:
                return {'data': rows}
        return {'data': rows, 'pagination_truncated': True}

    def exact_products(self, store, codes):
        # Discovery accepts comma-separated UPCs and scopes them to one shop.
        schnucks = store.get('retailer_key') == 'schnucks' and store.get('provider') == 'instacart'
        variants = dict.fromkeys(codes)
        if schnucks:
            for code in codes:
                if len(code) == 14 and code.startswith('00'):
                    variants[code[2:]] = None
        data = self._request('/api/discovery/products', params={
            'store_identifier': str(store['identifier']), 'provider': store['provider'],
            'upc': ','.join(variants), 'in_stock': 'true'
        }).get('data')
        if not isinstance(data, list):
            raise CheckoutError('invalid_provider_response', 'Invalid shop product list.', 502)
        if not schnucks:
            return data
        present = {barcode(row).zfill(14) for row in data if isinstance(row, dict) and barcode(row)}
        missing = [code for code in codes if code.zfill(14) not in present]
        if not missing:
            return data
        # Bound extra calls under the app's 24-second resolve timeout. Never
        # forward lookup SKUs directly to the cart. Recheck shop and barcode.
        token = deadline.begin(min(8, deadline.remaining()))
        try:
            ids = {}
            for code in missing:
                if deadline.remaining() < 0.5:
                    break
                matches = self._request('/api/product/lookup', params={'barcode': code}).get('data')
                if matches == [] and len(code) == 14 and code.startswith('00'):
                    matches = self._request('/api/product/lookup', params={'barcode': code[2:]}).get('data')
                if not isinstance(matches, list):
                    raise CheckoutError('invalid_provider_response', 'Invalid barcode lookup.', 502)
                for match in matches:
                    product = match.get('product') if isinstance(match, dict) else None
                    if not isinstance(match, dict):
                        continue
                    product = product if isinstance(product, dict) else {}
                    def catalog_tag(value):
                        return value.lower() if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9 _-]{1,50}', value) else 'unknown'
                    provider = catalog_tag(product.get('provider'))
                    chain = catalog_tag(match.get('retailer'))
                    emit('checkout_lookup_catalog', provider=provider, retailer=chain,
                         status='sku_present' if product.get('sku') or match.get('sku') else 'no_sku')
                    if provider != store['provider'] and not (chain == 'schnucks' and provider in ('unknown', 'schnucks')):
                        continue
                    sku = product.get('sku') or match.get('sku')
                    if isinstance(sku, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', sku):
                        ids.setdefault(sku, set()).add(code.zfill(14))
            emit('checkout_barcode_lookup', line_count=len(missing), item_count=len(ids))
            if not ids:
                return data
            rows = self._request('/api/discovery/products', params={
                'store_identifier': str(store['identifier']), 'provider': store['provider'],
                'external_product_ids': ','.join(list(ids)[:20]), 'in_stock': 'true'
            }).get('data')
            if not isinstance(rows, list):
                raise CheckoutError('invalid_provider_response', 'Invalid shop products.', 502)
            return data + [row for row in rows if isinstance(row, dict) and barcode(row)
                           and barcode(row).zfill(14) in ids.get(str(row.get('external_id')), ())]
        except CheckoutError as error:
            if not data and error.code != 'provider_timeout':
                raise
            emit('checkout_lookup_incomplete', error_code=error.code)
            return data
        finally:
            deadline.reset(token)

    def shop_search(self, store, query, *, product_url=None):
        rows = self._request('/api/discovery/products', params={
            'store_identifier': str(store['identifier']), 'provider': store['provider'],
            **({'pdp_url': product_url} if product_url else {'search_query': query}),
            'limit': 50, 'offset': 0, 'in_stock': 'true',
        }).get('data')
        if not isinstance(rows, list):
            raise CheckoutError('invalid_provider_response', 'Invalid shop search.', 502)
        return [r for r in rows if isinstance(r, dict)]

    def resolve(self, store, ingredients, substitute_count=DEFAULT_SUBSTITUTE_COUNT):
        if type(substitute_count) is not int or not 0 <= substitute_count <= MAX_SUBSTITUTE_COUNT:
            raise CheckoutError('invalid_request', 'substitute_count must be between 0 and 20.', 422)
        return self._request('/api/smart-cart/ingredients/resolve', body={
            'store': {key: store[key] for key in ('provider', 'identifier', 'name')},
            'ingredients': ingredients,
            'options': {'in_stock': True, 'substitute_count': substitute_count},
        })

    def push(self, store, zip_code, product_quantities):
        params = {
            'partner': 'remind-me-app',
            'storeProvider': store['provider'],
            'storeId': str(store['identifier']),
            'retailerKey': store['retailer_key'],
            'zip': zip_code,
            'extraProductIds': ','.join(f'{product_id}_{quantity}' for product_id, quantity in product_quantities),
        }
        return self._request('/api/carts/push', params, allow_cart_redirect=True)


def safe_store(store, zip_code):
    allowed = ('identifier', 'name', 'provider', 'retailer_key', 'zip', 'country', 'city', 'state', 'address', 'fulfillment_type')
    result = {key: store[key] for key in allowed if key in store}
    if result.get('identifier') is not None:
        result['identifier'] = str(result['identifier'])
    result['zip'] = str(result.get('zip') or zip_code)
    return result


def normalize_store(store):
    """Direct retailers identify their chain through provider, even without a key."""
    if not isinstance(store, dict):
        return store
    provider = str(store.get('provider') or '').strip().casefold()
    if provider in DIRECT_NORTHFORK_ONLY_RETAILERS and not str(store.get('retailer_key') or '').strip():
        return {**store, 'retailer_key': provider}
    return store


def retailer_handoff_url(value):
    if not isinstance(value, str) or len(value) > 4096:
        return False
    try:
        parsed = urlsplit(value)
        return (parsed.scheme == 'https' and bool(parsed.hostname)
                and not parsed.username and not parsed.password)
    except ValueError:
        return False


def barcode(item):
    code = item.get('gtin') or item.get('upc')
    if isinstance(code, str) and re.fullmatch(r'(?:[0-9]{8}|[0-9]{12,14})', code) and code.strip('0'):
        return code


def exact_instacart_lines(client, store, chosen):
    codes = list(dict.fromkeys(filter(None, (barcode(line['item']) for line in chosen))))
    rows = client.exact_products(store, codes) if codes else []
    def words(value):
        return ' '.join(re.findall(r'\w+|%', value.casefold())) if isinstance(value, str) else ''

    def matches(item):
        code = barcode(item)
        if not code:
            return []
        found = {}
        for row in rows:
            if not isinstance(row, dict) or row.get('in_stock') is not True or not barcode(row):
                continue
            if barcode(row).zfill(14) != code.zfill(14):
                continue
            if (str(row.get('store_identifier', store['identifier'])) != str(store['identifier'])
                    or row.get('provider', store['provider']) != store['provider']):
                continue
            meta, pack, price = (row.get(k) for k in ('meta','size','price'))
            if not isinstance(meta, dict) or not isinstance(pack, dict):
                continue
            external = row.get('external_id')
            if not isinstance(external, str) or not external.strip():
                continue
            brand = words(meta.get('brand_name'))
            if not brand or (item.get('brand') and words(item['brand']) != brand):
                continue
            def variant(name):
                return words(name).removeprefix(brand + ' ')
            title = meta.get('title')
            if not item.get('brand') and not words(item.get('name')).startswith(brand + ' '):
                continue
            amount = pack.get('size')
            unit = words(pack.get('unit_name'))
            if type(amount) not in (int, float) or not 0 < amount < 100000 or not unit:
                continue
            size = f'{amount:g} {unit}'
            def normalized(text):
                return re.sub(r'(?<=\d)\.0+\b', '', str(text).lower()).replace(' ', '')
            source_size = item.get('size')
            if not isinstance(source_size, str):
                continue
            a, b = normalized(source_size), normalized(size)
            # X-Byte labels gallon milk as 128 oz. Require the same barcode too.
            if a != b and not ('milk' in words(title).split() and a == '128oz' and b == '128floz'):
                continue
            def description(name, label):
                value = variant(name)
                for suffix in (words(label), words(normalized(label)), words(re.sub(r'(?<=\d)\.0+\b', '', label))):
                    if value.endswith(' ' + suffix):
                        return value.removesuffix(' ' + suffix)
                return value
            source = description(item.get('name'), source_size)
            target = description(title, size)
            if not source or source != target:
                continue
            found[external] = dict(external_id=external, name=title, brand=meta['brand_name'],
                                   size=size, gtin=code, in_stock=True,
                                   price=price.get('price') if isinstance(price, dict) else None)
        return list(found.values()) if len(found) == 1 else []

    # Some shop catalogs return no hits for UPC filters. Keywords only
    # retrieve candidates. The very same identity rules still govern checkout.
    if store.get('retailer_key') == 'schnucks' and store.get('provider') == 'instacart' and hasattr(client, 'shop_search'):
        token = deadline.begin(min(7, deadline.remaining()))
        tried = set()
        try:
            for line in chosen:
                item = line['item']
                code = barcode(item)
                if not code or matches(item):
                    continue
                name = re.sub(r'\s*\([^()]*\d[^()]*\)\s*$', '', item['name'])
                query = words(name)[:100].strip()
                if not query or query in tried:
                    continue
                if deadline.remaining() < 0.5 or len(tried) >= 6:
                    break
                tried.add(query)
                try:
                    url = item.get('url')
                    if isinstance(url, str) and re.fullmatch(r'https://(?:www\.)?schnucks\.com/products/[0-9]+/[\w-]+', url):
                        hits = client.shop_search(store, query, product_url=url)
                        hits = [r for r in hits if r.get('pdp_url') == url]
                    else:
                        hits = client.shop_search(store, query)
                except CheckoutError as error:
                    emit('checkout_shop_search_incomplete', error_code=error.code)
                    continue
                coded = [r for r in hits if barcode(r)]
                same = [r for r in coded if barcode(r).zfill(14) == code.zfill(14)]
                rows.extend(coded)
                emit('checkout_shop_search', raw_record_count=len(hits), record_count=len(coded),
                     matched_count=len(same), item_count=len(matches(item)))
        finally:
            deadline.reset(token)
    return [{'products': matches(line['item'])} for line in chosen]


class CheckoutSessions:
    """Short-lived server-held mappings from X-Byte selections to Northfork IDs."""
    TTL_SECONDS = 300

    def __init__(self, client_factory=NorthforkClient, clock=time.time):
        self.client_factory, self.clock = client_factory, clock
        self.sessions = {}
        self._lock = threading.RLock()

    @staticmethod
    def _text(value):
        return ' '.join(value.split()) if isinstance(value, str) else ''

    @classmethod
    def _direct_northfork_only(cls, retailer_key, name=''):
        tokens = re.findall(r'[a-z0-9]+', f'{cls._text(retailer_key)} {cls._text(name)}'.casefold())
        return bool(DIRECT_NORTHFORK_ONLY_RETAILERS.intersection(tokens) or any(
            tokens[index:index + 2] == ['wal', 'mart'] for index in range(len(tokens) - 1)))

    def discover_stores(self, zip_code):
        payload = self.client_factory().stores(zip_code)
        data = payload.get('data')
        if not isinstance(data, list):
            raise CheckoutError('invalid_provider_response', 'Northfork did not return a store list.', 502)
        stores, excluded_instacart_direct_only = [], 0
        for raw_store in data:
            store = normalize_store(raw_store)
            if (isinstance(store, dict) and self._text(store.get('provider'))
                    and str(store.get('identifier', '')).strip()
                    and self._text(store.get('name'))
                    and self._text(store.get('retailer_key'))):
                if (self._text(store.get('provider')).casefold() == 'instacart'
                        and self._direct_northfork_only(store.get('retailer_key'), store.get('name'))):
                    excluded_instacart_direct_only += 1
                    continue
                stores.append(safe_store(store, zip_code))
        return {'stores': stores, 'zip': zip_code, 'source_provider': 'northfork',
                'purpose': 'checkout_store_candidates',
                'retailer_scope': 'all_enabled_northfork_retailers_with_big_three_direct_only',
                'checkout_available': bool(stores),
                'excluded_instacart_direct_only_store_count': excluded_instacart_direct_only,
                'store_branch_verified': False}

    def resolve(self, search_results, request):
        client = self.client_factory()
        zip_code = search_results.get('location', {}).get('requested_zip')
        if not isinstance(zip_code, str) or len(zip_code) != 5 or not zip_code.isdigit():
            raise CheckoutError('invalid_location', 'The X-Byte search has no usable ZIP code.', 422)
        lines = request.get('lines')
        store_id = request.get('store_id')
        store_provider = self._text(request.get('store_provider'))
        if not isinstance(lines, list) or not 1 <= len(lines) <= 60:
            raise CheckoutError('invalid_request', 'Send 1–60 selected product lines.', 422)
        if not isinstance(store_id, str) or not store_id.strip() or not store_provider:
            raise CheckoutError('invalid_request', 'Choose a store_id and store_provider returned by checkout store discovery.', 422)
        products = {item.get('id'): item for item in search_results.get('items', []) if isinstance(item, dict)}
        chosen, seen = [], set()
        retailer = None
        for line in lines:
            if not isinstance(line, dict) or set(line) - {'item_id', 'quantity'}:
                raise CheckoutError('invalid_request', 'Each line must contain item_id and optional quantity.', 422)
            item_id = line.get('item_id')
            quantity = line.get('quantity', 1)
            if not isinstance(item_id, str) or item_id not in products or type(quantity) is not int or not 1 <= quantity <= 99 or item_id in seen:
                raise CheckoutError('invalid_selection', 'A selected X-Byte product or quantity is invalid.', 422)
            item = products[item_id]
            if item.get('source_provider') not in ('xbyte', 'northfork'):
                raise CheckoutError('xbyte_source_required', 'Northfork checkout requires products returned by Xbyte or Northfork search.', 409)
            if item.get('source_provider') == 'northfork' and (
                    str(item.get('provider_location_id')) != store_id
                    or item.get('northfork_provider') != store_provider):
                raise CheckoutError('store_mismatch', 'Keep Northfork products in the selected search store.', 409)
            item_retailer = self._text(item.get('retailer'))
            if not item_retailer or (retailer is not None and retailer.casefold() != item_retailer.casefold()):
                raise CheckoutError('mixed_retailers', 'Select X-Byte products from one retailer for checkout.', 409)
            retailer = item_retailer
            if not self._text(item.get('name')):
                raise CheckoutError('invalid_selection', 'A selected X-Byte product has no usable product name.', 422)
            chosen.append({'item_id': item_id, 'quantity': quantity, 'item': item})
            seen.add(item_id)

        if (store_provider.casefold() == 'instacart'
                and self._direct_northfork_only(retailer)):
            raise CheckoutError('direct_provider_required',
                                'Walmart, Kroger and Target must use their direct Northfork checkout integration.', 409)

        store_payload = client.stores(zip_code)
        store_rows = store_payload.get('data')
        if not isinstance(store_rows, list):
            raise CheckoutError('invalid_provider_response', 'Northfork did not return a store list.', 502)
        matching = [s for s in map(normalize_store, store_rows) if isinstance(s, dict)
                    and not (self._text(s.get('provider')).casefold() == 'instacart'
                             and self._direct_northfork_only(s.get('retailer_key'), s.get('name')))
                    and self._text(s.get('provider')).casefold() == store_provider.casefold()
                    and str(s.get('identifier')) == store_id
                    and self._text(s.get('retailer_key')).casefold() == retailer.casefold()]
        if len(matching) != 1:
            raise CheckoutError('store_not_found', 'That Northfork store does not match the selected X-Byte retailer and ZIP.', 404,
                                {'candidate_count': sum(1 for s in store_rows if isinstance(s, dict) and self._text(s.get('provider')).casefold() == store_provider.casefold() and self._text(s.get('retailer_key')).casefold() == retailer.casefold())})
        store = matching[0]
        ingredients = []
        for line in chosen:
            item = line['item']
            name = ' '.join(x for x in (self._text(item.get('brand')), self._text(item.get('name')), self._text(item.get('size'))) if x)
            ingredients.append({'name': name})
        sources = {line['item'].get('source_provider') for line in chosen}
        if len(sources) != 1:
            raise CheckoutError('mixed_sources', 'Resolve one search source at a time.', 409)
        if sources == {'northfork'}:
            # These SKU/price observations already came from this exact Northfork
            # store and remain protected by the original server quote expiry.
            response = {'data': {'store': {'identifier': store_id, 'provider': store_provider},
                'ingredients': [{'products': [{
                    'external_id': line['item']['external_id'], 'name': line['item']['name'],
                    'price': int(Decimal(str(line['item']['price'])) * 100), 'currency_code': line['item']['currency'],
                    'size': line['item'].get('size'), 'quantity': line['quantity'], 'in_stock': True,
                    'image_url': line['item'].get('image_url'), 'pdp_url': line['item'].get('url')
                }]} for line in chosen]}}
        elif store_provider.casefold() == 'instacart':
            response = {'data': {'store': store, 'ingredients': exact_instacart_lines(client, store, chosen)}}
        else:
            response = client.resolve(store, ingredients)
        resolved = response.get('data')
        if not isinstance(resolved, dict) or not isinstance(resolved.get('ingredients'), list):
            raise CheckoutError('invalid_provider_response', 'Northfork did not return resolved checkout products.', 502)
        resolved_store = resolved.get('store')
        if (not isinstance(resolved_store, dict)
                or self._text(resolved_store.get('provider')).casefold() != store_provider.casefold()
                or str(resolved_store.get('identifier')) != store_id):
            raise CheckoutError('store_mismatch', 'Northfork resolved products for a different store.', 502)
        if len(resolved['ingredients']) != len(chosen):
            raise CheckoutError('incomplete_resolution', 'Northfork did not resolve every selected product.', 409)

        resolved_lines = []
        for selected, ingredient in zip(chosen, resolved['ingredients']):
            if not isinstance(ingredient, dict) or not isinstance(ingredient.get('products'), list):
                raise CheckoutError('invalid_provider_response', 'Northfork returned an invalid product candidate list.', 502)
            candidates = []
            for product in ingredient['products'][:20]:
                if not isinstance(product, dict):
                    continue
                product_id = (product.get('item_id') if store_provider == 'walmart' else None) or product.get('external_id')
                if not isinstance(product_id, (str, int)) or isinstance(product_id, bool) or not str(product_id).strip():
                    continue
                candidates.append({**{key: product[key] for key in ('id', 'name', 'brand', 'price', 'currency_code', 'size', 'unit_of_size', 'quantity', 'in_stock', 'pdp_url', 'image_url', 'gtin', 'upc') if key in product}, 'external_id': str(product_id)})
            resolved_lines.append({'item_id': selected['item_id'], 'source_product': {
                'name': selected['item'].get('name'), 'brand': selected['item'].get('brand'), 'size': selected['item'].get('size'),
                'source_provider': selected['item']['source_provider'],
                'source_platform': selected['item'].get('source_platform'),
                'upc': selected['item'].get('upc')}, 'quantity': selected['quantity'], 'candidates': candidates,
                'recommended_product_id': (candidates[0].get('external_id') or candidates[0].get('id')) if candidates else None})

        checkout_id = 'co-' + __import__('uuid').uuid4().hex
        with self._lock:
            self.sessions[checkout_id] = {'created': self.clock(), 'zip': zip_code, 'store': safe_store(store, zip_code),
                'lines': resolved_lines,
                'products': {p['external_id']: p for row in resolved_lines for p in row['candidates']},
                'status': 'resolved'}
        return {'checkout_id': checkout_id, 'status': 'products_resolved', 'store': safe_store(store, zip_code),
                'lines': resolved_lines, 'expires_in': self.TTL_SECONDS, 'cart_updated': False}

    def handoff(self, checkout_id, choices):
        with self._lock:
            session = self.sessions.get(checkout_id) if isinstance(checkout_id, str) else None
            if not session or self.clock() - session['created'] >= self.TTL_SECONDS:
                self.sessions.pop(checkout_id, None)
                raise CheckoutError('checkout_expired', 'Resolve the selected products again; checkout selections expire after five minutes.', 409)
            if session['status'] != 'resolved':
                raise CheckoutError('handoff_already_started', 'This checkout handoff has already been started.', 409)
        if not isinstance(choices, list) or len(choices) != len(session['lines']):
            raise CheckoutError('invalid_selection', 'Choose one Northfork product candidate for each resolved line.', 422)
        expected = {line['item_id']: line for line in session['lines']}
        pairs, seen = [], set()
        for choice in choices:
            if not isinstance(choice, dict) or set(choice) - {'item_id', 'product_id', 'quantity'}:
                raise CheckoutError('invalid_selection', 'Each handoff item must contain item_id, product_id and optional quantity.', 422)
            item_id, product_id = choice.get('item_id'), choice.get('product_id')
            if not isinstance(item_id, str) or item_id not in expected or item_id in seen or not isinstance(product_id, (str, int)) or isinstance(product_id, bool):
                raise CheckoutError('invalid_selection', 'A selected Northfork product is invalid.', 422)
            quantity = choice.get('quantity', expected[item_id]['quantity'])
            if type(quantity) is not int or quantity != expected[item_id]['quantity']:
                raise CheckoutError('invalid_selection', 'Quantity must be an integer from 1 to 99.', 422)
            product_id = str(product_id)
            if product_id not in {p['external_id'] for p in expected[item_id]['candidates']}:
                raise CheckoutError('invalid_selection', 'The Northfork product was not returned for this checkout.', 422)
            pairs.append((product_id, quantity))
            seen.add(item_id)
        if len(seen) != len(expected):
            raise CheckoutError('invalid_selection', 'Choose a Northfork product for every selected product.', 422)
        with self._lock:
            if session['status'] != 'resolved':
                raise CheckoutError('handoff_already_started', 'This checkout handoff has already been started.', 409)
            session['status'] = 'handoff_started'
        result = self.client_factory().push(session['store'], session['zip'], pairs)
        if result.get('handoff_status') not in (301, 302, 303, 307, 308) or not retailer_handoff_url(result.get('location')):
            session['status'] = 'handoff_failed'
            raise CheckoutError('handoff_failed', 'Northfork did not return a valid retailer cart handoff URL.', 502)
        return {'checkout_id': checkout_id, 'status': 'handoff_ready', 'provider': 'northfork',
                'retailer_provider': session['store']['provider'], 'retailer_key': session['store']['retailer_key'],
                'store': session['store'], 'item_count': len(pairs),
                'handoff_url': result['location'], 'redirect_status': result['handoff_status'],
                'handoff_started': True, 'cart_updated': False, 'order_placed': False,
                'instructions': 'Open handoff_url to continue in the selected retailer’s checkout. Verify transferred products and complete checkout there.'}
