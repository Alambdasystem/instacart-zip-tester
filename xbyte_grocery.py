"""Direct X-Byte grocery feed adapter.

The supplied grocery_Store_list endpoint returns paginated product records;
the documented request does not include a working keyword filter. Search is
therefore performed over a bounded set of cached X-Byte pages. No browser or
other-provider fallback is permitted.
"""
import hashlib
import json
import os
import re
import threading
import time
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import deadline
from connector import ConnectorError
from location_context import current_location
from provider_session import request_context_id

BASE_URL = 'https://dl295.xbyteapi.com/grocery_Store_list'
MAX_RESPONSE_BYTES = 2_000_000
REQUEST_TIMEOUT_SECONDS = 20
# The supplied feed has no confirmed product filter. Keep the live scan bounded
# and use a clearly labeled category fallback for long basket-line labels.
MAX_SEARCH_PAGES = 8
MAX_STORE_PAGES = 10
PAGE_TTL_SECONDS = 300
_PAGES = {}
_LOCK = threading.RLock()


class XbyteError(Exception):
    def __init__(self, code, message, http_status=502):
        self.code, self.message, self.http_status = code, message, http_status
        super().__init__(message)


def api_key():
    return (os.getenv('XBYTE_API_KEY') or os.getenv('XBYTE_GROCERY_API_KEY') or '').strip()


def chain_name(retailer):
    names = {'schnucks': 'Schnucks', 'dierbergs': 'Dierbergs',
             'walmart': 'Walmart', 'target': 'Target', 'kroger': 'Kroger'}
    return names.get(str(retailer or '').casefold())


def _page(zip_code, chain, page):
    key = api_key()
    if not key:
        raise XbyteError('not_configured', 'X-Byte grocery access is not configured.', 503)
    cache_key = (zip_code, chain, page)
    now = time.monotonic()
    with _LOCK:
        cached = _PAGES.get(cache_key)
        if cached and now - cached[0] < PAGE_TTL_SECONDS:
            return cached[1], True
    params = urlencode({'apikey': key, 'Chain': chain, 'zipcode': zip_code, 'Page': page})
    request = Request(BASE_URL + '?' + params, headers={'Accept': 'application/json'})
    timeout = min(REQUEST_TIMEOUT_SECONDS, deadline.remaining())
    if timeout <= 0:
        raise XbyteError('provider_timeout', 'X-Byte search exceeded its time budget.', 504)
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise XbyteError('invalid_response', 'X-Byte response exceeded the size limit.')
        payload = json.loads(raw)
    except HTTPError as error:
        # X-Byte returns useful 400-level feed conditions in a JSON envelope.
        # Classify them without ever returning/logging the raw body, which can
        # include the API key in its request URL.
        try:
            error_payload = json.loads(error.read(MAX_RESPONSE_BYTES + 1))
            response_body = error_payload.get('response') if isinstance(error_payload, dict) else None
            messages = response_body if isinstance(response_body, list) else [response_body]
            message = ' '.join(str(row.get('error') or '') for row in messages if isinstance(row, dict)).casefold()
        except (ValueError, TypeError):
            message = ''
        if error.code == 400 and 'no records found for zipcode' in message:
            raise XbyteError('store_not_found', 'X-Byte has no grocery records for this retailer and ZIP.', 404) from None
        if error.code == 400 and 'invalid chain' in message:
            raise XbyteError('unsupported_retailer', 'X-Byte does not support this retailer chain.', 422) from None
        code = 'provider_quota' if error.code in (402, 429) else 'provider_error'
        raise XbyteError(code, f'X-Byte returned HTTP {error.code}.', 429 if code == 'provider_quota' else 502) from None
    except (TimeoutError, OSError, URLError):
        raise XbyteError('provider_unavailable', 'X-Byte grocery feed could not be reached.', 502) from None
    except (ValueError, TypeError):
        raise XbyteError('invalid_response', 'X-Byte returned invalid JSON.') from None
    response = payload.get('response') if isinstance(payload, dict) else None
    rows = response.get('results') if isinstance(response, dict) else None
    if (not isinstance(response, dict) or not isinstance(rows, list)
            or str(payload.get('status_code')) != '200'):
        raise XbyteError('invalid_response', 'X-Byte did not return a grocery product page.')
    with _LOCK:
        _PAGES[cache_key] = (now, payload)
        for old_key, entry in list(_PAGES.items()):
            if now - entry[0] >= PAGE_TTL_SECONDS:
                _PAGES.pop(old_key, None)
    return payload, False


def _rows(payload):
    return payload['response']['results']


def discover_stores(zip_code, chain):
    """Collect distinct ZIP-matched branches from a bounded X-Byte feed scan."""
    branches = {}
    cache_hits = 0
    page_count = 0
    has_more = False
    for page in range(1, MAX_STORE_PAGES + 1):
        deadline.check()
        payload, cached = _page(zip_code, chain, page)
        cache_hits += int(cached)
        page_count = page
        response = payload['response']
        for row in _rows(payload):
            if not isinstance(row, dict):
                continue
            branch_zip = str(row.get('zipcode') or '').strip()
            identifier = str(row.get('store_id') or '').strip()
            name = str(row.get('store_name') or '').strip()
            if branch_zip != zip_code or not identifier or not name:
                continue
            branches[identifier] = {
                'identifier': identifier, 'name': name, 'retailer_key': chain.casefold(),
                'address': row.get('address'), 'city': None, 'state': None,
                'zip': branch_zip, 'selection_id': f'xbyte:{chain.casefold()}:{identifier}',
                'provider': 'xbyte', 'source_provider': 'xbyte',
                'source_kind': 'live_feed', 'product_provider': 'xbyte',
                'checkout_provider': 'northfork', 'requested_zip': zip_code,
                'store_branch_verified': True,
            }
        has_more = str(response.get('Has Next Page', '')).casefold() == 'true'
        if not has_more:
            break
    return list(branches.values()), cache_hits == page_count, page_count, has_more


def _price(row):
    for field in ('Deal Price', 'Regular Price'):
        raw = row.get(field)
        if raw in (None, ''):
            continue
        match = re.search(r'([0-9]+(?:\.[0-9]{1,2})?)', str(raw).replace(',', ''))
        if match:
            try:
                value = Decimal(match.group(1))
                if value.is_finite() and value > 0:
                    return value, field
            except InvalidOperation:
                pass
    return None, None


_PACKAGING_AND_SIZE_TERMS = {
    'bag', 'bags', 'box', 'boxes', 'bottle', 'bottles', 'can', 'cans', 'case',
    'count', 'ct', 'each', 'fl', 'g', 'gal', 'gallon', 'gallons', 'jar', 'jars',
    'kg', 'l', 'lb', 'lbs', 'liter', 'liters', 'ml', 'oz', 'ounce', 'ounces',
    'pack', 'packs', 'piece', 'pieces', 'pk', 'pt', 'qt', 'size',
}
_PRODUCT_MODIFIERS = {
    'fat', 'fresh', 'large', 'medium', 'organic', 'reduced', 'small', 'whole',
}
_CATEGORY_SYNONYMS = {
    'reduced': {'reduced', 'lowfat'}, 'fat': {'fat', 'lowfat'},
    'lay': {'lay', 'lays'}, 'lays': {'lay', 'lays'},
}
_MILK_VARIANTS = {'almond', 'chocolate', 'coconut', 'oat', 'soy', 'strawberry', 'vanilla'}
_CATEGORY_VARIANT_TERMS = {
    'banana': {'plantain'}, 'bananas': {'plantain'},
    'egg': {'duck', 'quail'}, 'eggs': {'duck', 'quail'},
}
_SIZE_PATTERN = re.compile(
    r'(?<![a-z0-9])([0-9]+(?:\.[0-9]+)?)\s*'
    r'(fluid\s*ounces?|fl\s*oz|gallons?|gal|ounces?|oz|pounds?|lbs?|lb|'
    r'quarts?|qt|pints?|pt|liters?|litres?|l|milliliters?|ml)\b', re.I
)
_SIZE_TO_OZ = {
    'fl oz': Decimal('1'), 'fluid ounce': Decimal('1'), 'fluid ounces': Decimal('1'),
    'oz': Decimal('1'), 'ounce': Decimal('1'), 'ounces': Decimal('1'),
    'gal': Decimal('128'), 'gallon': Decimal('128'), 'gallons': Decimal('128'),
    'qt': Decimal('32'), 'quart': Decimal('32'), 'quarts': Decimal('32'),
    'pt': Decimal('16'), 'pint': Decimal('16'), 'pints': Decimal('16'),
    'lb': Decimal('16'), 'lbs': Decimal('16'), 'pound': Decimal('16'), 'pounds': Decimal('16'),
    'l': Decimal('33.814'), 'liter': Decimal('33.814'), 'liters': Decimal('33.814'),
    'litre': Decimal('33.814'), 'litres': Decimal('33.814'),
    'ml': Decimal('0.033814'), 'milliliter': Decimal('0.033814'), 'milliliters': Decimal('0.033814'),
}


def _size_in_ounces(value):
    match = _SIZE_PATTERN.search(str(value or '').casefold())
    if not match:
        return None
    amount = Decimal(match.group(1))
    unit = re.sub(r'\s+', ' ', match.group(2).casefold()).strip()
    return amount * _SIZE_TO_OZ.get(unit, Decimal('1'))


def _match_mode(query, row):
    raw_terms = re.findall(r'[a-z0-9]+', query.casefold())
    raw_terms.extend('pct' + value.replace('.', '_')
                     for value in re.findall(r'([0-9]+(?:\.[0-9]+)?)\s*%', query))
    terms = [term for term in raw_terms if len(term) > 1 and not term.isdigit()
             and term not in _PACKAGING_AND_SIZE_TERMS]
    if not terms:
        return None
    product_name = str(row.get('Product Name') or '').casefold()
    requested_size = _size_in_ounces(query)
    if requested_size is not None:
        product_size_text = ' '.join((product_name,
            str(row.get('Package Size Measure') or ''),
            str(row.get('package Size Uom') or '')))
        product_size = _size_in_ounces(product_size_text)
        if product_size is None or requested_size != product_size:
            return None
    title_words = [term for term in re.findall(r'[a-z0-9]+', product_name)
                   if len(term) > 1 and not term.isdigit() and term not in _PACKAGING_AND_SIZE_TERMS]
    title_words.extend('pct' + value.replace('.', '_')
                       for value in re.findall(r'([0-9]+(?:\.[0-9]+)?)\s*%', product_name))
    title_terms = set(title_words)

    def category_at_end(category):
        category_words = [term for term in title_words if not term.startswith('pct')]
        return bool(category_words) and (
            category_words[-1] == category
            or (len(category_words) > 1 and category_words[-2] == category
                and category_words[-1] in _PRODUCT_MODIFIERS)
        )

    if all(term in title_terms for term in terms):
        variants = _CATEGORY_VARIANT_TERMS.get(terms[-1], set())
        if variants.intersection(title_terms) and not variants.intersection(terms):
            return 'category_fallback'
        if len(terms) == 1 and terms[0] in ('milk', 'egg', 'eggs', 'chip', 'chips'):
            if terms[0] == 'milk' and title_terms.intersection(_MILK_VARIANTS):
                return None
            return 'all_title_terms' if category_at_end(terms[0]) else None
        return 'all_title_terms'
    category = next((term for term in reversed(terms) if term not in _PRODUCT_MODIFIERS), None)
    if category and category_at_end(category):
        # Require every requested qualifier so a flavor/size mismatch cannot
        # pass as a category-level substitute (for example, BBQ for Honey BBQ).
        qualifiers = [term for term in terms if term != category and term not in _PRODUCT_MODIFIERS]
        if qualifiers and not all(
            title_terms.intersection(_CATEGORY_SYNONYMS.get(term, {term}))
            for term in qualifiers
        ):
            return None
        if category == 'milk' and not any(term in terms for term in _MILK_VARIANTS):
            if title_terms.intersection(_MILK_VARIANTS):
                return None
        return 'category_fallback'
    return None


def _matches(query, row):
    return _match_mode(query, row) is not None


def search_live(zip_code, queries, retailer, allow=False):
    """Search X-Byte's paginated feed, never falling back to browser/provider."""
    chain = chain_name(retailer)
    if not chain:
        raise ConnectorError('unsupported_retailer', 'X-Byte grocery search does not support this retailer.')
    if not api_key():
        raise ConnectorError('not_configured', 'X-Byte grocery access is not configured.')
    location = current_location(zip_code)
    selection_id = location.get('selected_store_id')
    selected_branch = None
    if selection_id:
        pieces = selection_id.split(':')
        if len(pieces) != 3 or pieces[0] != 'xbyte' or pieces[1] != retailer:
            raise ConnectorError('store_mismatch', 'The selected store is not an X-Byte store for this retailer.')
        selected_branch = pieces[2]

    found = {query: [] for query in queries}
    used_category_fallback = False
    hit_pages = fetched_pages = 0
    has_next = True
    total_records = None
    for page in range(1, MAX_SEARCH_PAGES + 1):
        deadline.check()
        try:
            payload, hit = _page(zip_code, chain, page)
        except XbyteError as error:
            if error.code == 'provider_timeout':
                raise ConnectorError('provider_timeout', error.message) from None
            if error.code == 'not_configured':
                raise ConnectorError(error.code, error.message) from None
            raise ConnectorError(error.code, error.message) from None
        hit_pages += int(hit)
        fetched_pages += int(not hit)
        response = payload['response']
        has_next = str(response.get('Has Next Page', '')).casefold() == 'true'
        total_records = response.get('Total Records', total_records)
        for row in _rows(payload):
            if not isinstance(row, dict) or str(row.get('zipcode') or '') != zip_code:
                continue
            if selected_branch and str(row.get('store_id') or '') != selected_branch:
                continue
            for query in queries:
                match_mode = _match_mode(query, row)
                if match_mode and len(found[query]) < 20:
                    found[query].append((row, match_mode))
                    used_category_fallback = used_category_fallback or match_mode == 'category_fallback'
        # The feed has no keyword filter. Keep scanning the bounded page range
        # so early incidental matches do not hide stronger products later.
        if not has_next:
            break

    result_items = []
    verified_branch = False
    for query, rows in found.items():
        for row, match_mode in rows:
            price, price_field = _price(row)
            if price is None:
                continue
            identifier = str(row.get('Product Id') or row.get('Upc') or '')
            name = str(row.get('Product Name') or '').strip()
            if not identifier or not name:
                continue
            store_id = str(row.get('store_id') or '')
            branch_match = bool(store_id and (not selected_branch or store_id == selected_branch))
            verified_branch = verified_branch or branch_match
            size_parts = [str(row.get('Package Size Measure')) if row.get('Package Size Measure') is not None else '',
                          str(row.get('package Size Uom') or '')]
            size = ' '.join(part for part in size_parts if part).strip() or None
            item_id = hashlib.sha256(json.dumps([chain, zip_code, store_id, identifier]).encode()).hexdigest()[:24]
            availability = row.get('Availability')
            result_items.append({
                'id': item_id, 'name': name, 'brand': row.get('Brand'), 'size': size,
                'price': float(price), 'currency': 'USD', 'query': query, 'retailer': retailer,
                'source': 'xbyte', 'source_provider': 'xbyte', 'observed_zip': zip_code,
                'requested_zip': zip_code, 'image_url': None, 'url': row.get('Product Url'),
                'availability': 'in_stock' if availability is True else 'out_of_stock' if availability is False else None,
                'external_id': identifier, 'provider_location_id': store_id or None,
                'selected_store_id': selection_id or '', 'price_basis': 'unspecified',
                'price_basis_verified': False, 'price_unit': None,
                'query_match_type': match_mode,
                'promotion_text': row.get('Deal Price'), 'price_field': price_field,
            })
    complete = not has_next
    # The feed does not filter by query. Even when all requested terms appear,
    # an early match does not mean this bounded scan covered the full feed.
    warning = None if complete else (
        f'X-Byte search scanned {page} pages and stopped before the feed ended; '
        'results are partial and missing terms are not confirmed unavailable.'
    )
    if not result_items and not complete:
        raise ConnectorError('search_incomplete', f'X-Byte returned no matches in the first {page} pages; the feed has more pages and absence is not confirmed.')
    return {
        'items': result_items, 'source_provider': 'xbyte', 'coverage_complete': complete,
        'location': {
            'requested_zip': zip_code, 'observed_zip': zip_code,
            'verified': True, 'context_id': request_context_id(location),
            'verification_method': 'xbyte_feed_zip_match', 'verification_scope': 'zip_only',
            'store_branch_verified': verified_branch if selected_branch else False,
            'delivery_serviceability_verified': False,
        },
        'warnings': ([warning] if warning else []) + (['Some results matched the core product/category term only; review the product title, brand, flavor, and size before selecting.'] if used_category_fallback else []),
        'retailers': [{'id': retailer, 'name': chain, 'products_returned': len(result_items)}],
        'diagnostics': [{'provider': 'xbyte', 'pages_scanned': page,
                         'pages_fetched': fetched_pages, 'page_cache_hits': hit_pages,
                         'total_records': total_records, 'coverage_complete': complete}],
    }
