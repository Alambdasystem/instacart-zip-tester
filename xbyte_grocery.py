"""Adapter for X-Byte's authenticated DL295 grocery API."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
import hashlib
import json
import os
import re
import threading
import time
from collections import Counter
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import deadline
from connector import ConnectorError
from location_context import current_location
from provider_session import request_context_id
from telemetry import emit

BASE_URL = 'https://dl295.xbyteapi.com'
STORE_DISCOVERY_PATH = '/store_discovery'
PRODUCT_DETAILS_PATH = '/product_details'
MAX_RESPONSE_BYTES = 2_000_000
REQUEST_TIMEOUT_SECONDS = 20
MAX_STORE_PAGES = 10
PAGE_TTL_SECONDS = 300
_PAGES = {}
_LOCK = threading.RLock()


class XbyteError(Exception):
    def __init__(self, code, message, http_status=502):
        self.code, self.message, self.http_status = code, message, http_status
        super().__init__(message)


def api_key():
    return (os.getenv('XBYTE_DL295_API_KEY') or os.getenv('XBYTE_API_KEY')
            or os.getenv('XBYTE_GROCERY_API_KEY') or '').strip()


def chain_name(retailer):
    names = {'schnucks': 'Schnucks', 'dierbergs': 'Dierbergs',
             'walmart': 'Walmart', 'target': 'Target', 'kroger': 'Kroger'}
    return names.get(str(retailer or '').casefold())


def _request_page(path, params):
    key = api_key()
    if not key:
        raise XbyteError('not_configured', 'X-Byte grocery access is not configured.', 503)
    started=time.monotonic()
    query=params.get('keyword')
    page_context={'provider':'xbyte','path':path,'zip':str(params.get('zipcode') or ''),
                  'queries':[str(query)] if query else [],'query_count':1 if query else 0,
                  'page':params.get('page')}
    cache_key = (path, tuple(sorted((str(k), str(v)) for k, v in params.items())))
    now = time.monotonic()
    with _LOCK:
        cached = _PAGES.get(cache_key)
        if cached and now - cached[0] < PAGE_TTL_SECONDS:
            rows=_rows(cached[1])
            images=[row.get('product_image') or row.get('Product Image') for row in rows if isinstance(row,dict)]
            hosts=Counter()
            for image in images:
                if image:
                    try:
                        from urllib.parse import urlsplit
                        host=urlsplit(str(image)).hostname
                        if host:hosts[host]+=1
                    except ValueError:pass
            emit('provider_page',**page_context,status='cache_hit',http_status=200,
                 upstream_cache_hit=True,duration_ms=round((time.monotonic()-started)*1000),
                 item_count=len(rows),image_count=sum(bool(x) for x in images),
                 missing_image_count=max(0,len(rows)-sum(bool(x) for x in images)),image_hosts=dict(hosts))
            return cached[1], True
    request = Request(BASE_URL + path + '?' + urlencode(params), headers={
        'Accept': 'application/json', 'X-API-Key': key,
    })
    timeout = min(REQUEST_TIMEOUT_SECONDS, deadline.remaining())
    if timeout <= 0:
        raise XbyteError('provider_timeout', 'X-Byte search exceeded its time budget.', 504)
    emit('provider_request',**page_context,status='started',upstream_cache_hit=False)
    http_status=None
    try:
        with urlopen(request, timeout=timeout) as response:
            http_status=getattr(response,'status',None)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise XbyteError('invalid_response', 'X-Byte response exceeded the size limit.')
        payload = json.loads(raw)
    except HTTPError as error:
        # Never return or log the raw body or request URL.
        try:
            error_payload = json.loads(error.read(MAX_RESPONSE_BYTES + 1))
            response_body = error_payload.get('response') if isinstance(error_payload, dict) else None
            messages = response_body if isinstance(response_body, list) else [response_body]
            message = ' '.join(str(row.get('error') or '') for row in messages if isinstance(row, dict)).casefold()
            if isinstance(response_body, dict):
                message = ' '.join((message, str(response_body.get('error') or '')).casefold())
        except (ValueError, TypeError):
            message = ''
        if error.code == 400 and 'no records found for zipcode' in message:
            emit('provider_error',**page_context,status='store_not_found',upstream_status=error.code,
                 provider_error=message or None,duration_ms=round((time.monotonic()-started)*1000))
            raise XbyteError('store_not_found', 'X-Byte has no grocery records for this retailer and ZIP.', 404) from None
        if error.code == 400 and 'invalid chain' in message:
            emit('provider_error',**page_context,status='unsupported_retailer',upstream_status=error.code,
                 provider_error=message or None,duration_ms=round((time.monotonic()-started)*1000))
            raise XbyteError('unsupported_retailer', 'X-Byte does not support this retailer chain.', 422) from None
        if error.code == 401:
            emit('provider_error',**page_context,status='provider_authentication_error',upstream_status=error.code,
                 provider_error=message or None,duration_ms=round((time.monotonic()-started)*1000))
            raise XbyteError('provider_authentication_error', 'X-Byte rejected the configured API credential.', 502) from None
        code = 'provider_quota' if error.code in (402, 429) else 'provider_error'
        emit('provider_error',**page_context,status=code,upstream_status=error.code,
             provider_error=message or None,duration_ms=round((time.monotonic()-started)*1000))
        raise XbyteError(code, f'X-Byte returned HTTP {error.code}.', 429 if code == 'provider_quota' else 502) from None
    except TimeoutError:
        emit('provider_error',**page_context,status='provider_timeout',upstream_status=504,
             duration_ms=round((time.monotonic()-started)*1000))
        raise XbyteError('provider_timeout', 'X-Byte page request timed out before pagination completed.', 504) from None
    except URLError as error:
        if isinstance(getattr(error, 'reason', None), TimeoutError):
            emit('provider_error',**page_context,status='provider_timeout',upstream_status=504,
                 duration_ms=round((time.monotonic()-started)*1000))
            raise XbyteError('provider_timeout', 'X-Byte page request timed out before pagination completed.', 504) from None
        emit('provider_error',**page_context,status='provider_unavailable',
             provider_error=type(getattr(error,'reason',None)).__name__,duration_ms=round((time.monotonic()-started)*1000))
        raise XbyteError('provider_unavailable', 'X-Byte grocery feed could not be reached.', 502) from None
    except OSError:
        emit('provider_error',**page_context,status='provider_unavailable',
             duration_ms=round((time.monotonic()-started)*1000))
        raise XbyteError('provider_unavailable', 'X-Byte grocery feed could not be reached.', 502) from None
    except (ValueError, TypeError):
        emit('provider_error',**page_context,status='invalid_response',upstream_status=http_status,
             duration_ms=round((time.monotonic()-started)*1000))
        raise XbyteError('invalid_response', 'X-Byte returned invalid JSON.') from None
    response = payload.get('response') if isinstance(payload, dict) else None
    rows = response.get('results') if isinstance(response, dict) else None
    status_code = payload.get('status_code') if isinstance(payload, dict) else None
    if status_code is None and isinstance(payload, dict) and isinstance(payload.get('request_log'), dict):
        status_code = payload['request_log'].get('status')
    if (not isinstance(response, dict) or not isinstance(rows, list) or str(status_code) != '200'):
        emit('provider_error',**page_context,status='invalid_response',upstream_status=http_status,
             provider_error='Invalid response shape or provider status code.',
             duration_ms=round((time.monotonic()-started)*1000))
        raise XbyteError('invalid_response', 'X-Byte did not return a valid grocery page.')
    images=[row.get('product_image') or row.get('Product Image') for row in rows if isinstance(row,dict)]
    hosts=Counter()
    for image in images:
        if image:
            try:
                from urllib.parse import urlsplit
                host=urlsplit(str(image)).hostname
                if host:hosts[host]+=1
            except ValueError:pass
    emit('provider_page',**page_context,status='ok',http_status=http_status or 200,
         upstream_cache_hit=False,duration_ms=round((time.monotonic()-started)*1000),
         item_count=len(rows),image_count=sum(bool(x) for x in images),
         missing_image_count=max(0,len(rows)-sum(bool(x) for x in images)),image_hosts=dict(hosts))
    with _LOCK:
        _PAGES[cache_key] = (now, payload)
        for old_key, entry in list(_PAGES.items()):
            if now - entry[0] >= PAGE_TTL_SECONDS:
                _PAGES.pop(old_key, None)
    return payload, False


def _page(zip_code, chain, page, keyword=None):
    """Fetch one product page; authentication is header-only per X-Byte docs."""
    params = {'zipcode': zip_code, 'page': page}
    if keyword:
        params['keyword'] = keyword
    return _request_page(PRODUCT_DETAILS_PATH, params)


def _rows(payload):
    return payload['response']['results']


def discover_stores(zip_code, chain=None):
    """Collect ZIP-matched direct and Instacart Schnucks stores."""
    branches = {}
    cache_hits = 0
    page_count = 0
    has_more = False
    for page in range(1, MAX_STORE_PAGES + 1):
        deadline.check()
        payload, cached = _request_page(STORE_DISCOVERY_PATH, {'zipcode': zip_code, 'page': page})
        cache_hits += int(cached)
        page_count = page
        response = payload['response']
        for row in _rows(payload):
            if not isinstance(row, dict):
                continue
            branch_zip = str(row.get('zipcode') or '').strip()
            source_platform = str(row.get('source_platform') or '').strip()
            if source_platform.casefold() not in ('schnucks', 'instacart_schnucks'):
                continue
            identifier = str(row.get('store_id') or '').strip()
            name = str(row.get('store_name') or '').strip()
            unique_id = str(row.get('unique_id') or '').strip()
            if branch_zip != zip_code or not identifier or not name:
                continue
            selection_key = unique_id or f'{source_platform.casefold()}_{identifier}'
            branches[(source_platform.casefold(), identifier)] = {
                'identifier': identifier, 'name': name, 'retailer_key': 'schnucks',
                'address': row.get('address'), 'city': row.get('city'), 'state': row.get('State'),
                'zip': branch_zip, 'selection_id': f'xbyte:schnucks:{selection_key}',
                'provider': 'xbyte', 'source_provider': 'xbyte', 'source_platform': source_platform,
                'source_unique_id': unique_id, 'location_id': row.get('location_id'),
                'retailer_id': row.get('retailer_id'), 'store_type': row.get('store_type'),
                'latitude': row.get('latitude'), 'longitude': row.get('longitude'),
                'last_updated': row.get('last_updated'),
                'source_kind': 'live_feed', 'product_provider': 'xbyte',
                'checkout_provider': 'northfork', 'requested_zip': zip_code,
                'store_branch_verified': True,
            }
        has_more = bool(response.get('has_next_page'))
        if not has_more:
            break
    return list(branches.values()), cache_hits == page_count, page_count, has_more


def _price(row):
    for field in ('price', 'Deal Price', 'Regular Price'):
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


def _normalize_product_row(row):
    """Translate X-Byte's current response fields into the matcher model."""
    if 'product_name' not in row:
        return row
    return {**row,
        'Product Name': row.get('product_name'),
        'Product Id': row.get('product_id'),
        'Upc': row.get('upc'),
        'Brand': row.get('brand'),
        'price': row.get('price'),
        'Deal Price': None,
        'Regular Price': None,
        'Package Size Measure': row.get('size'),
        'package Size Uom': '',
        'Availability': row.get('stock_level'),
        'Product Url': row.get('product_url'),
        'Product Image': row.get('product_image'),
    }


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


# Shared by all selected Schnucks jobs, independent of basket size.
_PAGE_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="schnucks")

def _checked_page(*args):
    deadline.check()
    return _page(*args)

def _schedule(zip_code, chain, number, query):
    return _PAGE_POOL.submit(copy_context().run, _checked_page, zip_code, chain, number, query)

# Hints affect scheduling only. Every record still passes ZIP, branch and platform checks.
_BRANCH_HINTS = {}

def _continuations(last, key):
    with _LOCK:
        timestamp, hint = _BRANCH_HINTS.get(key, (0, 0))
    if time.monotonic() - timestamp < 1800 and 2 <= hint <= last:
        yield hint
    else:
        hint = 0
    if last != hint:
        yield last
    for number in range(2, last):
        if number != hint:
            yield number


def _ready_page(pending):
    # Prefer the tail on ties, but never block a ready branch on a slower page.
    while True:
        deadline.check()
        ready, _ = wait(pending.values(), timeout=min(.25, deadline.remaining()),
                        return_when=FIRST_COMPLETED)
        if ready:
            return next(n for n, future in pending.items() if future in ready)


def search_live(zip_code, queries, retailer, allow=False, selected_store=None):
    """Search X-Byte's selected-store view without provider fallback."""
    chain = chain_name(retailer)
    if not chain:
        raise ConnectorError('unsupported_retailer', 'X-Byte grocery search does not support this retailer.')
    if not api_key():
        raise ConnectorError('not_configured', 'X-Byte grocery access is not configured.')
    location = current_location(zip_code)
    selection_id = location.get('selected_store_id')
    selected_branch = None
    selected_platform = None
    if selection_id:
        pieces = selection_id.split(':')
        if len(pieces) != 3 or pieces[0] != 'xbyte' or pieces[1] != retailer:
            raise ConnectorError('store_mismatch', 'The selected store is not an X-Byte store for this retailer.')
        selected_branch = str((selected_store or {}).get('identifier') or pieces[2])
        selected_platform = (selected_store or {}).get('source_platform')

    found = {query: [] for query in queries}
    used_category_fallback = False
    hit_pages = fetched_pages = 0
    incomplete_queries = []
    total_records = 0
    pages_scanned = 0
    def publish(groups):
        from search_jobs import preview
        products,_ = _products(groups,chain,zip_code,selected_branch,selection_id,retailer)
        cards=[{k:i[k] for k in ('id','name','size','price','currency','image_url','selected_store_id','requested_zip')} for i in products
               if i['price']>0 and i['availability']!='out_of_stock' and i['query_match_type']!='category_fallback'][:12]
        if cards:
            preview({'items':cards,'coverage_complete':False,'selectable':False})
        return bool(cards)
    preview_sent=False
    parallel = selected_branch and retailer == 'schnucks'
    batch = {}
    plans = {}
    def hint_key(term):
        return (zip_code, selection_id, selected_platform, term.casefold())
    for index, query in enumerate(queries):
        if parallel and index % 4 == 0:
            # Start independent terms together. Only schedule continuation
            # pages for a full first page advertising additional records.
            batch = {i: {1: _schedule(zip_code, chain, 1, queries[i])}
                     for i in range(index, min(index+4, len(queries)))}
            for i, pages in batch.items():
                try:
                    initial, _ = pages[1].result()
                except (XbyteError, deadline.DeadlineExceeded):
                    continue  # The ordered consumer handles the original error.
                info = initial['response']
                if info.get('has_next_page') and len(_rows(initial)) == 100:
                    last = min(100, (int(info.get('total_records') or 0)+99)//100)
                    if last >= 2:
                        plans[i] = _continuations(last, hint_key(queries[i]))
                        for _ in range(min(4, last-1)):
                            number = next(plans[i])
                            pages[number] = _schedule(zip_code,chain,number,queries[i])
        page = 1
        pending = batch.get(index,{})
        plan = plans.get(index)
        terminal = False
        highest = 1
        by_page = {}
        hinted = False
        seen_products = set()
        query_raw_records=0
        location_match_count=0
        store_match_count=0
        rejected_location_count=0
        rejected_store_count=0
        query_page_count=0
        query_total_records=0
        while True:
            try:
                deadline.check()
                if parallel:
                    if plan is not None and page != 1:
                        if not pending:
                            if terminal or query in incomplete_queries:
                                break
                            # Provider underreported its total. Follow has_next_page serially.
                            plan = None
                            page = highest + 1
                        else:
                            page = _ready_page(pending)
                    future = pending.pop(page,None) or _schedule(zip_code,chain,page,query)
                    payload, hit = future.result()
                else:
                    payload, hit = _page(zip_code, chain, page, query)
            except deadline.DeadlineExceeded:
                incomplete_queries.append(query)
                break
            except XbyteError as error:
                if error.code == 'provider_timeout':
                    if query not in incomplete_queries:
                        incomplete_queries.append(query)
                    if plan is not None and page > 1:
                        number = next(plan, None)
                        if number is not None:
                            pending[number] = _schedule(zip_code,chain,number,query)
                        if pending:
                            continue
                    break
                raise ConnectorError(error.code, error.message) from None
            hit_pages += int(hit)
            fetched_pages += int(not hit)
            pages_scanned += 1
            query_page_count += 1
            response = payload['response']
            has_next = bool(response.get('has_next_page'))
            query_total_records=max(query_total_records,int(response.get('total_records') or 0))
            total_records = max(total_records, query_total_records)
            rows=_rows(payload)
            query_raw_records+=len(rows)
            highest = max(highest, page)
            terminal = terminal or not has_next
            by_page[page] = []
            for raw_row in rows:
                if not isinstance(raw_row, dict):
                    continue
                row = _normalize_product_row(raw_row)
                if str(row.get('zipcode') or '') != zip_code:
                    rejected_location_count+=1
                    continue
                location_match_count+=1
                if selected_branch and str(row.get('store_id') or '') != selected_branch:
                    rejected_store_count+=1
                    continue
                if selected_platform and str(row.get('source_platform') or '').casefold() != str(selected_platform).casefold():
                    rejected_store_count+=1
                    continue
                store_match_count+=1
                match_mode = _match_mode(query, row)
                if match_mode:
                    product_key = (
                        str(row.get('source_platform') or '').casefold(),
                        str(row.get('store_id') or ''),
                        str(row.get('product_id') or row.get('Product Id') or row.get('upc') or row.get('Upc') or ''),
                    )
                    if product_key not in seen_products:
                        seen_products.add(product_key)
                        found[query].append((row, match_mode))
                        by_page[page].append((row, match_mode))
                        used_category_fallback = used_category_fallback or match_mode == 'category_fallback'
            if parallel and page > 1 and by_page[page] and not hinted:
                with _LOCK:
                    if len(_BRANCH_HINTS) >= 512:
                        _BRANCH_HINTS.pop(next(iter(_BRANCH_HINTS)))
                    _BRANCH_HINTS[hint_key(query)] = (time.monotonic(), page)
                hinted = True
            if not preview_sent and selected_branch and found[query] and (has_next or pending or query != queries[-1]):
                preview_sent = publish(found)
            if plan is not None:
                if page > 1:
                    number = next(plan, None)
                    if number is not None:
                        pending[number] = _schedule(zip_code,chain,number,query)
                # Non-one sentinel for the next ready continuation.
                page = 2
                continue
            if not has_next:
                break
            page += 1
        for future in pending.values():
            future.cancel()
        if parallel:
            found[query] = [pair for n in sorted(by_page) for pair in by_page[n]]
        # An upstream timeout or request deadline is not evidence that the feed ended.
        query_items=[pair[0] for pair in found[query]]
        query_images=[row.get('Product Image') for row in query_items if row.get('Product Image')]
        emit('provider_query_result',provider='xbyte',zip=zip_code,
             selected_store_id=selection_id,retailer=retailer,queries=[query],query_count=1,
             page_count=query_page_count,raw_record_count=query_raw_records,
             total_records=query_total_records,location_match_count=location_match_count,
             store_match_count=store_match_count,rejected_location_count=rejected_location_count,
             rejected_store_count=rejected_store_count,matched_count=len(query_items),
             filtered_count=max(0,query_raw_records-len(query_items)),
             image_count=len(query_images),missing_image_count=max(0,len(query_items)-len(query_images)),
             pagination_complete=query not in incomplete_queries,
             status='partial' if query in incomplete_queries else 'ok')

    result_items,verified_branch = _products(found,chain,zip_code,selected_branch,selection_id,retailer)
    complete = not incomplete_queries
    warning = None if complete else (
        'X-Byte pagination did not reach has_next_page=false for some terms; '
        'results are partial and missing products are not confirmed unavailable.'
    )
    if not result_items and not complete:
        raise ConnectorError('search_incomplete', 'X-Byte returned no matches before the product feed ended; absence is not confirmed unavailable.')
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
        'retailers': [{'id': retailer, 'name': (selected_store or {}).get('name', chain), 'products_returned': len(result_items)}],
        'diagnostics': [{'provider': 'xbyte', 'pages_scanned': pages_scanned,
                         'pages_fetched': fetched_pages, 'page_cache_hits': hit_pages,
                         'total_records': total_records, 'coverage_complete': complete,
                         'incomplete_queries': incomplete_queries}],
    }

def _products(found,chain,zip_code,selected_branch,selection_id,retailer):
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
            source_platform = str(row.get('source_platform') or '')
            item_id = hashlib.sha256(json.dumps([chain, zip_code, source_platform, store_id, identifier]).encode()).hexdigest()[:24]
            availability = row.get('Availability')
            availability_text = str(availability or '').casefold()
            available = availability is True or availability_text in ('true', 'instock', 'highlyinstock', 'in stock', 'available')
            unavailable = availability is False or availability_text in ('false', 'outofstock', 'out of stock', 'unavailable')
            upc = row.get('Upc')
            if isinstance(upc, (str, int)) and not isinstance(upc, bool):
                upc = str(upc).strip() or None
            else:
                upc = None
            result_items.append({
                'id': item_id, 'name': name, 'brand': row.get('Brand'), 'size': size,
                'price': float(price), 'currency': 'USD', 'query': query, 'retailer': retailer,
                'source': 'xbyte', 'source_provider': 'xbyte', 'source_platform': source_platform,
                'observed_zip': zip_code, 'requested_zip': zip_code,
                'image_url': row.get('Product Image'), 'url': row.get('Product Url'),
                'availability': 'in_stock' if available else 'out_of_stock' if unavailable else None,
                'external_id': identifier, 'provider_location_id': store_id or None,
                'upc': upc, 'source_unique_id': row.get('unique_id'),
                'price_per_unit': row.get('price_per_unit'),
                'last_updated': row.get('last_updated'),
                'selected_store_id': selection_id or '', 'price_basis': 'unspecified',
                'price_basis_verified': False, 'price_unit': None,
                'query_match_type': match_mode,
                'promotion_text': row.get('Deal Price'), 'price_field': price_field,
            })
    return result_items,verified_branch
