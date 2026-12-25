import json
import os
import tempfile
import threading
import unittest
import jsonschema
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import api_server as api
from connector import ConnectorError
from ingestion import Catalog
from location_context import context_id, normalize_location, set_location
from northfork_checkout import CheckoutError, CheckoutSessions
from result_store import ResultStore
from search_cache import SearchCache
from search_service import SearchService
from store_selection import StoreSelection


class StoreSelectionTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.stores.return_value = {'data': [
            {'identifier': '2213', 'provider': 'walmart', 'retailer_key': None,
             'name': 'Telegraph Supercenter', 'zip': '63125', 'address': '3270 Telegraph Rd'},
            {'identifier': '1509', 'provider': 'target', 'retailer_key': None,
             'name': 'South County', 'zip': '63128', 'address': '4250 Rusty Rd'},
            {'identifier': '1727', 'provider': 'instacart', 'retailer_key': 'schnucks',
             'name': 'Schnucks', 'zip': '63129', 'address': '118 - Telegraph'}]}
        self.directory = {'supplied_on': '2026-11-26', 'stores': [
            {'identifier': '118', 'name': 'Schnucks Telegraph', 'retailer_key': 'schnucks',
             'zip': '63129', 'address': '5519 Oakville Shopping Ctr', 'city': 'St. Louis', 'state': 'MO'}]}
        self.stores = StoreSelection(lambda: self.client, directory=self.directory)
        self.addCleanup(set_location, None)

    def resolve_response(self, provider='target', identifier='1509'):
        return {'data': {'store': {'provider': provider, 'identifier': identifier},
            'ingredients': [{'name': 'milk', 'products': [{'external_id': 'sku-1',
                'item_id': 'walmart-item', 'name': 'Whole Milk', 'price': 399,
                'currency_code': 'USD', 'in_stock': True, 'unit_of_order': 'pce',
                'size': 128, 'unit_of_size': 'fl oz', 'quantity': 1}]}]}}

    def test_explicit_schnucks_checkout_shop(self):
        set_location(normalize_location({'zip': '63129', 'selected_store_id': 'northfork:instacart:1727'}))
        response = self.resolve_response('instacart', '1727')
        products = response['data']['ingredients'][0]['products']
        products.extend([{**products[0], 'external_id': '20653045'},
                         {**products[0], 'external_id': '123', 'unit_of_order': 'lb'}])
        self.client.resolve.return_value = response
        result = self.stores.search('63129', ['milk'], 'schnucks', False, None)
        self.assertEqual([p['external_id'] for p in result['items']], ['20653045'])
        self.assertFalse(result['location']['store_branch_verified'])
        self.assertEqual(self.client.resolve.call_args.kwargs['substitute_count'], 2)
        with self.assertRaises(ConnectorError):
            self.stores.selected('63129', 'northfork:instacart:23440')
        self.client.stores.return_value['data'][-1]['retailer_key'] = 'other'
        with self.assertRaises(ConnectorError):
            self.stores.selected('63129', 'northfork:instacart:1727')

    def test_product_search_requires_a_discovered_store_selection(self):
        with self.assertRaisesRegex(ValueError, 'selected_store_id'):
            api.validate({'zip': '63129', 'query': 'milk'})

    def test_union_preserves_sources_branches_and_routing(self):
        live_xbyte = [{'identifier': '118', 'name': 'Schnucks Telegraph',
            'retailer_key': 'schnucks', 'zip': '63129', 'address': '5519 Oakville Shopping Ctr',
            'selection_id': 'xbyte:schnucks:118', 'provider': 'xbyte',
            'source_provider': 'xbyte', 'source_kind': 'live_feed',
            'product_provider': 'xbyte', 'checkout_provider': 'northfork',
            'requested_zip': '63129', 'store_branch_verified': True}]
        with patch('store_selection.discover_stores', return_value=(live_xbyte, False, 1, False)):
            result = self.stores.discover('63129')
        self.assertEqual(len(result['stores']), 3)
        self.assertEqual({s['source_provider'] for s in result['stores']}, {'northfork', 'xbyte'})
        for store in result['stores']:
            expected = 'northfork' if store['retailer_key'] in ('walmart', 'target') else 'xbyte'
            self.assertEqual(store['product_provider'], expected)
            self.assertEqual(store['checkout_provider'], 'northfork')
        self.assertEqual(self.stores.discover('63129')['cache']['hit'], True)
        self.client.stores.assert_called_once_with('63129')

    def test_discovery_runs_providers_concurrently_and_reports_timings(self):
        gate = threading.Barrier(2)
        def northfork_discovery(_zip):
            gate.wait(timeout=3)
            return {'data': []}
        self.client.stores.side_effect = northfork_discovery
        live = [{'identifier': '118', 'name': 'Schnucks Telegraph',
            'retailer_key': 'schnucks', 'zip': '63129',
            'selection_id': 'xbyte:schnucks:118', 'provider': 'xbyte',
            'source_provider': 'xbyte', 'source_kind': 'live_feed',
            'product_provider': 'xbyte', 'checkout_provider': 'northfork',
            'requested_zip': '63129', 'store_branch_verified': True}]
        def xbyte_discovery(*_args):
            gate.wait(timeout=3)
            return live, False, 4, True
        with patch('store_selection.discover_stores', side_effect=xbyte_discovery):
            result = self.stores.discover('63129')
        self.assertEqual(result['sources'][0]['pages_scanned'], 4)
        self.assertFalse(result['sources'][0]['coverage_complete'])
        self.assertIn('elapsed_ms', result['sources'][0])
        self.assertIn('elapsed_ms', result['sources'][1])
        self.assertEqual(result['stores'][0]['selection_id'], 'xbyte:schnucks:118')

    def test_xbyte_discovery_uses_unified_store_endpoint_once(self):
        directory = {'stores': [
            {'retailer_key': 'schnucks'}, {'retailer_key': 'dierbergs'}]}
        stores = StoreSelection(lambda: self.client, directory=directory)
        with patch('store_selection.discover_stores', return_value=([], False, 3, False)) as discover:
            result = stores.discover('63129')
        self.assertEqual(result['sources'][0]['pages_scanned'], 3)
        self.assertTrue(result['sources'][0]['coverage_complete'])
        discover.assert_called_once_with('63129')

    def test_directory_zip_partition_and_partial_failure(self):
        self.client.stores.side_effect = CheckoutError('provider_timeout', 'Timeout')
        result = self.stores.discover('63129')
        self.assertEqual((result['status'], len(result['stores'])), ('partial', 0))
        self.assertEqual(result['provider_errors'][0]['code'], 'not_configured')
        self.assertEqual(self.stores.discover('63110')['stores'], [])

    def test_northfork_route_converts_cents_and_preserves_store(self):
        for retailer, store_id in [('target', '1509'), ('walmart', '2213')]:
            with self.subTest(retailer=retailer):
                set_location(normalize_location({'zip': '63129', 'selected_store_id': f'northfork:{retailer}:{store_id}'}))
                self.client.resolve.return_value = self.resolve_response(retailer, store_id)
                xbyte, browser = Mock(), Mock()
                result = self.stores.search('63129', ['milk'], retailer, False, xbyte)
                item = result['items'][0]
                self.assertEqual(item['price'], 3.99)
                self.assertEqual(item['source_provider'], 'northfork')
                self.assertEqual(item['provider_location_id'], store_id)
                self.assertEqual(item['external_id'], 'walmart-item' if retailer == 'walmart' else 'sku-1')
                xbyte.assert_not_called()
                browser.assert_not_called()

    def test_northfork_search_preserves_multiword_queries_and_all_candidates(self):
        set_location(normalize_location({'zip': '63129', 'selected_store_id': 'northfork:walmart:2213'}))
        self.client.resolve.return_value = {'data': {
            'store': {'provider': 'walmart', 'identifier': '2213'},
            'ingredients': [
                {'name': 'string cheese', 'products': [
                    {'item_id': 'cheese-1', 'name': 'Brand A String Cheese', 'brand': 'Brand A',
                     'price': 399, 'currency_code': 'USD', 'in_stock': True, 'unit_of_order': 'pce'},
                    {'item_id': 'cheese-2', 'name': 'Brand B String Cheese', 'brand': 'Brand B',
                     'price': 499, 'currency_code': 'USD', 'in_stock': True, 'unit_of_order': 'pce'},
                ]},
                {'name': 'chicken wings', 'products': [
                    {'item_id': 'wings-1', 'name': 'Brand A Chicken Wings', 'brand': 'Brand A',
                     'price': 899, 'currency_code': 'USD', 'in_stock': True, 'unit_of_order': 'pce'},
                    {'item_id': 'wings-2', 'name': 'Brand B Chicken Wings', 'brand': 'Brand B',
                     'price': 1099, 'currency_code': 'USD', 'in_stock': True, 'unit_of_order': 'pce'},
                ]},
            ],
        }}

        result = self.stores.search('63129', ['string cheese', 'chicken wings'], 'walmart', False, Mock())

        self.client.resolve.assert_called_once_with(
            self.stores.selected('63129', 'northfork:walmart:2213'),
            [{'name': 'string cheese'}, {'name': 'chicken wings'}], substitute_count=20)
        self.assertEqual(len(result['items']), 4)
        self.assertEqual({item['query'] for item in result['items']}, {'string cheese', 'chicken wings'})

    def test_other_store_uses_xbyte_without_street_address(self):
        request = {'zip': '63129', 'selected_store_id': 'xbyte:schnucks:118'}
        set_location(normalize_location(request))
        xbyte, browser = Mock(), Mock()
        self.client.stores.return_value = {'data': []}
        xbyte.return_value = {'items': [], 'location': {'verified': False}}
        with patch('store_selection.xbyte_api_key', return_value='synthetic'), \
             patch('store_selection.discover_stores', return_value=([{
                'identifier': '118', 'name': 'Schnucks Telegraph', 'retailer_key': 'schnucks',
                'zip': '63129', 'address': '5519 Oakville Shopping Ctr',
                'selection_id': 'xbyte:schnucks:118', 'provider': 'xbyte',
                'source_provider': 'xbyte', 'source_kind': 'live_feed',
                'product_provider': 'xbyte', 'checkout_provider': 'northfork',
                'requested_zip': '63129', 'store_branch_verified': True}], False, 1, False)):
            result = self.stores.search('63129', ['milk'], 'schnucks', False, xbyte)
        self.assertEqual(xbyte.call_args.args[:4], ('63129', ['milk'], 'schnucks', False))
        self.assertEqual(xbyte.call_args.kwargs['selected_store']['identifier'], '118')
        self.client.resolve.assert_not_called()
        self.assertEqual(result['selected_store']['identifier'], '118')

    def test_branch_selection_partitions_cache_context(self):
        a = normalize_location({'zip': '63129', 'selected_store_id': 'northfork:target:1509'})
        b = normalize_location({'zip': '63129', 'selected_store_id': 'northfork:target:1278'})
        self.assertNotEqual(context_id(a), context_id(b))

    def test_unknown_branch_is_rejected_before_product_search(self):
        set_location(normalize_location({'zip': '63110', 'selected_store_id': 'xbyte:schnucks:118'}))
        xbyte = Mock()
        with self.assertRaises(ConnectorError) as error:
            self.stores.search('63110', ['milk'], 'schnucks', False, xbyte)
        self.assertEqual(error.exception.status, 'store_not_found')
        xbyte.assert_not_called()
        self.client.resolve.assert_not_called()

    def test_northfork_failure_never_switches_supplier(self):
        set_location(normalize_location({'zip': '63129', 'selected_store_id': 'northfork:target:1509'}))
        self.client.resolve.side_effect = CheckoutError('provider_timeout', 'Timeout')
        xbyte, browser = Mock(), Mock()
        with self.assertRaises(ConnectorError) as error:
            self.stores.search('63129', ['milk'], 'target', False, xbyte)
        self.assertEqual(error.exception.status, 'provider_timeout')
        xbyte.assert_not_called()
        browser.assert_not_called()

    def test_northfork_products_checkout_preserves_exact_sku_and_branch(self):
        set_location(normalize_location({'zip': '63129', 'selected_store_id': 'northfork:target:1509'}))
        self.client.resolve.return_value = self.resolve_response()
        result = self.stores.search('63129', ['milk'], 'target', False, Mock())
        self.client.resolve.reset_mock()
        self.client.push.return_value = {'handoff_status': 302, 'location': 'https://www.target.com/cart'}
        checkout = CheckoutSessions(lambda: self.client)
        selected = checkout.resolve(result, {'store_id': '1509', 'store_provider': 'target',
            'lines': [{'item_id': result['items'][0]['id'], 'quantity': 2}]})
        self.client.resolve.assert_not_called()
        handoff = checkout.handoff(selected['checkout_id'], [{'item_id': result['items'][0]['id'],
            'product_id': 'sku-1', 'quantity': 2}])
        self.assertEqual(handoff['status'], 'handoff_ready')
        self.assertEqual(self.client.push.call_args.args[2], [('sku-1', 2)])
        with self.assertRaises(CheckoutError) as error:
            checkout.resolve(result, {'store_id': '1278', 'store_provider': 'target',
                'lines': [{'item_id': result['items'][0]['id']}]})
        self.assertEqual(error.exception.code, 'store_mismatch')

    def test_http_entry_point_search_cache_cart_and_checkout(self):
        with tempfile.TemporaryDirectory() as folder:
            catalog = Catalog(folder + '/catalog.sqlite')
            cache = SearchCache(independent_expiry=True).attach(catalog, 'instacart')
            fetch = lambda *a: self.stores.search(*a, Mock())
            search = SearchService(catalog, cache, threading.Lock(), fetch)
            self.client.resolve.return_value = self.resolve_response()
            self.client.push.return_value = {'handoff_status': 302, 'location': 'https://www.target.com/cart'}
            server = api.ThreadingHTTPServer(('127.0.0.1', 0), api.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            def call(path, body=None):
                request = Request(f'http://127.0.0.1:{server.server_port}' + path,
                    data=None if body is None else json.dumps(body).encode(),
                    headers={'Content-Type': 'application/json'})
                try:
                    response = urlopen(request)
                except HTTPError as error:
                    response = error
                with response:
                    body = json.load(response)
                    operation = api.SPEC['paths'].get(path.split('?')[0], {}).get('get' if request.data is None else 'post', {})
                    schema = operation.get('responses', {}).get(str(response.status), {}).get('content', {}).get('application/json', {}).get('schema')
                    if schema:
                        jsonschema.Draft202012Validator({**schema, 'components': api.SPEC['components']}).validate(body)
                    return response.status, body
            try:
                with patch.multiple(api, STORES=self.stores, SEARCH=search, RESULTS=ResultStore(),
                                    INGESTOR=None, CHECKOUTS=CheckoutSessions(lambda: self.client)), \
                        patch.dict(os.environ, {}, clear=True):
                    api.RATE.clear()
                    self.assertEqual(len(call('/api/v1/stores?zip=63129')[1]['stores']), 2)
                    request = {'zip': '63129', 'query': 'milk', 'selected_store_id': 'northfork:target:1509'}
                    code, found = call('/api/v1/search', request)
                    self.assertEqual(code, 200)
                    self.assertEqual(found['source_providers'], ['northfork'])
                    self.assertEqual(found['items'][0]['price'], 3.99)
                    self.assertEqual(call('/api/v1/search', request)[1]['cache']['hit'], True)
                    item_id = found['items'][0]['id']
                    self.assertEqual(call('/api/v1/cart', {'lines': [{'search_id': found['search_id'],
                        'item_id': item_id, 'quantity': 2}]})[1]['subtotal'], 7.98)
                    code, resolved = call('/api/v1/checkout/resolve', {'search_id': found['search_id'],
                        'store_id': '1509', 'store_provider': 'target', 'lines': [{'item_id': item_id}]})
                    self.assertEqual(code, 200)
                    code, handoff = call('/api/v1/checkout/handoff', {'checkout_id': resolved['checkout_id'],
                        'items': [{'item_id': item_id, 'product_id': 'sku-1'}]})
                    self.assertEqual((code, handoff['status']), (200, 'handoff_ready'))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_northfork_logs_raw_candidates_and_api_eligible_matches(self):
        import store_selection
        rows=[]
        store={'identifier':'1509','provider':'walmart','retailer_key':'walmart',
               'name':'Walmart Supercenter','selection_id':'northfork:walmart:1509',
               'product_provider':'northfork'}
        set_location(normalize_location({'zip':'63131','selected_store_id':store['selection_id']}))
        self.addCleanup(set_location,None)
        self.client.resolve.return_value={'data':{'store':{'identifier':'1509','provider':'walmart'},
            'ingredients':[{'name':'milk','products':[
                {'item_id':'w-1','external_id':'sku-1','name':'Whole Milk','brand':'Great Value',
                 'price':399,'currency_code':'USD','size':128,'unit_of_size':'fl oz',
                 'in_stock':True,'image_url':'https://cdn.example.test/milk.jpg?token=secret',
                 'pdp_url':'https://walmart.example.test/product/1'},
                {'item_id':'w-2','external_id':'sku-2','name':'Out of Stock Milk',
                 'price':399,'currency_code':'USD','in_stock':False,'image_url':None}]}]}}
        with patch.object(self.stores,'selected',return_value=store), \
             patch.object(store_selection,'emit',side_effect=lambda event,**fields:rows.append((event,fields))):
            result=self.stores.search('63131',['milk'],'walmart',False,Mock())
        summary=next(fields for event,fields in rows if event=='provider_query_result')
        self.assertEqual((summary['raw_record_count'],summary['matched_count'],summary['filtered_count']),(2,1,1))
        self.assertEqual(summary['image_count'],1)
        self.assertEqual(len(result['items']),1)
        self.assertEqual(result['items'][0]['name'],'Whole Milk')
