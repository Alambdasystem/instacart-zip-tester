import json
import os
import unittest
from unittest.mock import patch

import xbyte_grocery as xbyte
from connector import ConnectorError
from location_context import normalize_location, set_location


class XbyteGroceryTests(unittest.TestCase):
    def setUp(self):
        xbyte._PAGES.clear()
        self.addCleanup(set_location, None)
        set_location(normalize_location({'zip': '63131', 'selected_store_id': 'xbyte:schnucks:209'}))

    def page(self, rows, next_page=False):
        return {'status_code': 200, 'response': {'results': rows,
            'page': 1, 'total_records': len(rows), 'records_per_page': 100,
            'has_next_page': next_page}}

    def row(self, name, item_id, store='209', zip_code='63131'):
        return {'unique_id': f'Schnucks_{store}_{item_id}', 'source_platform': 'Schnucks',
            'store_id': store, 'store_name': 'Schnucks Des Peres', 'zipcode': zip_code,
            'product_name': name, 'product_id': str(item_id), 'upc': '0001234567890',
            'brand': 'Schnucks', 'price': '$3.99', 'size': '1 gal',
            'stock_level': True, 'product_url': 'https://schnucks.com/item',
            'product_image': 'https://schnucks.com/item.jpg', 'last_updated': '2026-12-07 13:00:00',
            'Product Name': name, 'Product Id': item_id, 'Brand': 'Schnucks',
            'Regular Price': '$3.99', 'Deal Price': None, 'Package Size Measure': 1,
            'package Size Uom': 'GAL', 'Availability': True, 'Product Url': 'https://schnucks.com/item'}

    def test_search_uses_direct_feed_and_maps_store_products(self):
        payload = self.page([self.row('Schnucks Whole Milk', 10)], next_page=False)
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_page', return_value=(payload, False)) as page:
            result = xbyte.search_live('63131', ['milk'], 'schnucks')
        self.assertEqual(result['source_provider'], 'xbyte')
        self.assertEqual(result['items'][0]['name'], 'Schnucks Whole Milk')
        self.assertEqual(result['items'][0]['price'], 3.99)
        self.assertTrue(result['location']['store_branch_verified'])
        self.assertFalse(result['location']['delivery_serviceability_verified'])
        self.assertTrue(result['coverage_complete'])
        self.assertFalse(result['warnings'])
        self.assertEqual(page.call_args_list[0].args, ('63131', 'Schnucks', 1, 'milk'))
        self.assertEqual(result['items'][0]['source_platform'], 'Schnucks')
        self.assertEqual(result['items'][0]['upc'], '0001234567890')
        self.assertIsNotNone(result['items'][0]['image_url'])

    def test_search_filters_out_products_from_an_unselected_branch(self):
        payload = self.page([self.row('Whole Milk', 10, store='999')], next_page=False)
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_page', return_value=(payload, False)):
            result = xbyte.search_live('63131', ['milk'], 'schnucks')
        self.assertEqual(result['items'], [])
        self.assertTrue(result['coverage_complete'])

    def test_search_returns_partial_results_when_a_later_page_times_out(self):
        first = self.page([self.row('Schnucks Whole Milk', 10)], next_page=True)
        timeout = xbyte.XbyteError('provider_timeout', 'page timed out', 504)
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_page', side_effect=[(first, False), timeout]):
            result = xbyte.search_live('63131', ['milk'], 'schnucks')
        self.assertEqual([item['name'] for item in result['items']], ['Schnucks Whole Milk'])
        self.assertFalse(result['coverage_complete'])
        self.assertEqual(result['diagnostics'][0]['pages_scanned'], 1)
        self.assertEqual(result['diagnostics'][0]['incomplete_queries'], ['milk'])

    def test_search_has_no_twenty_product_cap_and_preserves_unit_price(self):
        rows = []
        for item_id in range(1, 26):
            row = self.row('Schnucks Whole Milk', item_id)
            row['price_per_unit'] = '$0.25 / cup'
            rows.append(row)
        payload = self.page(rows, next_page=False)
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_page', return_value=(payload, False)):
            result = xbyte.search_live('63131', ['milk'], 'schnucks')
        self.assertEqual(len(result['items']), 25)
        self.assertEqual(result['items'][0]['price_per_unit'], '$0.25 / cup')

    def test_search_normalizes_upc_to_a_string_without_losing_leading_zeroes(self):
        row = self.row('Schnucks Whole Milk', 55)
        row['upc'] = '00001234567890'
        payload = self.page([row])
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_page', return_value=(payload, False)):
            result = xbyte.search_live('63131', ['milk'], 'schnucks')
        self.assertEqual(result['items'][0]['upc'], '00001234567890')
        self.assertIsInstance(result['items'][0]['upc'], str)

    def test_search_scans_past_description_matches_for_title_match(self):
        incidental = self.row('Belgioioso Ricotta Cup', 10)
        incidental['Description'] = 'Made with whole milk'
        first = self.page([incidental], next_page=True)
        second = self.page([self.row('Schnucks Whole Milk', 11)], next_page=False)
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_page', side_effect=[(first, False), (second, False)]) as page:
            result = xbyte.search_live('63131', ['whole milk'], 'schnucks')
        self.assertEqual([item['name'] for item in result['items']], ['Schnucks Whole Milk'])
        self.assertEqual(page.call_count, 2)

    def test_search_follows_has_next_page_past_old_eight_page_cutoff(self):
        empty_pages = [self.page([], next_page=True) for _ in range(8)]
        final_page = self.page([self.row('Schnucks Whole Milk', 12)], next_page=False)
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_page', side_effect=[*((p, False) for p in empty_pages), (final_page, False)]) as page:
            result = xbyte.search_live('63131', ['whole milk'], 'schnucks')
        self.assertEqual([item['name'] for item in result['items']], ['Schnucks Whole Milk'])
        self.assertTrue(result['coverage_complete'])
        self.assertEqual(page.call_count, 9)

    def test_long_basket_label_falls_back_to_core_product_category(self):
        chips = self.row('Lays - Barbecue Flavor Potato Chips (7.75 Oz)', 15)
        eggs = self.row('Large Eggs', 16)
        milk_chocolate = self.row('Nestle Milk Chocolate Baking Chips', 17)
        plantains = self.row('Plantain Bananas', 27)
        self.assertEqual(xbyte._match_mode('bananas', plantains), 'category_fallback')
        self.assertEqual(xbyte._match_mode('plantain bananas', plantains), 'all_title_terms')
        self.assertIsNone(xbyte._match_mode("Lay's Honey Barbecue Potato Chips Bag 7.75 oz", chips))
        self.assertEqual(xbyte._match_mode("Lay's Barbecue Potato Chips Bag 7.75 oz", chips),
                         'category_fallback')
        self.assertIsNone(xbyte._match_mode("Lay's Honey Barbecue Potato Chips Bag 7.75 oz", milk_chocolate))
        self.assertEqual(xbyte._match_mode('eggs large 12 count', eggs), 'all_title_terms')
        self.assertFalse(xbyte._matches('whole milk', self.row('Belgioioso Ricotta Cup', 17)))
        self.assertIsNone(xbyte._match_mode('2% reduced fat milk 1 gallon', milk_chocolate))
        self.assertIsNone(xbyte._match_mode('2% reduced fat milk 1 gallon', self.row('Food Club Ultra Filtered 2% Milk', 22)))
        self.assertIsNone(xbyte._match_mode('2% reduced fat milk 1 gallon', self.row('Reduced Fat 2% Milk (59 Oz)', 24)))
        self.assertEqual(xbyte._match_mode('2% reduced fat milk 1 gallon', self.row('Reduced Fat 2% Milk (1 Gallon)', 25)),
                         'all_title_terms')
        self.assertIsNone(xbyte._match_mode("Lay's Honey Barbecue Potato Chips Bag 7.75 oz", self.row("Lay's Honey Barbecue Potato Chips (12.5 Oz)", 26)))
        self.assertIsNone(xbyte._match_mode('milk', self.row('Horizon Chocolate Milk', 20)))

    def test_match_requires_query_words_in_product_title(self):
        ricotta = self.row('Belgioioso Ricotta Cup', 10)
        ricotta['Description'] = 'Made with whole milk'
        eggplant = self.row('Fresh Eggplant', 11)
        self.assertFalse(xbyte._matches('whole milk', ricotta))
        self.assertFalse(xbyte._matches('egg', eggplant))
        self.assertTrue(xbyte._matches('whole milk', self.row('Schnucks Whole Milk', 12)))

    def test_store_discovery_scans_pages_and_deduplicates_branches(self):
        first = self.page([self.row('Milk', 10, store='209'),
                           self.row('Eggs', 11, store='310')], next_page=True)
        second = self.page([self.row('Bread', 12, store='209')], next_page=False)
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_request_page', side_effect=[(first, False), (second, False)]) as page:
            stores, all_cached, pages, has_more = xbyte.discover_stores('63131', 'Schnucks')
        self.assertEqual({store['identifier'] for store in stores}, {'209', '310'})
        self.assertFalse(all_cached)
        self.assertEqual(pages, 2)
        self.assertFalse(has_more)
        self.assertEqual(page.call_count, 2)

    def test_store_discovery_marks_bounded_page_scan_incomplete(self):
        payload = self.page([self.row('Milk', 10)], next_page=True)
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, 'MAX_STORE_PAGES', 1), \
             patch.object(xbyte, '_request_page', return_value=(payload, False)):
            stores, _, pages, has_more = xbyte.discover_stores('63131', 'Schnucks')
        self.assertEqual(len(stores), 1)
        self.assertEqual(pages, 1)
        self.assertTrue(has_more)

    def test_unified_store_feed_preserves_direct_and_instacart_platforms(self):
        direct = {**self.row('Milk', 10, store='209'),
                  'unique_id': 'Schnucks_209', 'source_platform': 'Schnucks'}
        instacart = {**self.row('Milk', 11, store='45328'),
                     'unique_id': 'instacart_schnucks_45328_schnucks',
                     'source_platform': 'Instacart_Schnucks'}
        payload = self.page([direct, instacart])
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_request_page', return_value=(payload, False)):
            stores, _, _, _ = xbyte.discover_stores('63131')
        self.assertEqual({s['source_platform'] for s in stores}, {'Schnucks', 'Instacart_Schnucks'})
        self.assertEqual({s['identifier'] for s in stores}, {'209', '45328'})
        self.assertEqual(len({s['selection_id'] for s in stores}), 2)
        self.assertTrue(all(s['checkout_provider'] == 'northfork' for s in stores))

    def test_product_search_filters_to_selected_source_and_store(self):
        set_location(normalize_location({
            'zip': '63131', 'selected_store_id': 'xbyte:schnucks:instacart_schnucks_45328_schnucks'}))
        direct = {**self.row('Schnucks Whole Milk', 10, store='209'), 'source_platform': 'Schnucks'}
        instacart = {**self.row('Schnucks Whole Milk', 11, store='45328'),
                     'source_platform': 'Instacart_Schnucks'}
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_page', return_value=(self.page([direct, instacart]), False)) as page:
            result = xbyte.search_live('63131', ['whole milk'], 'schnucks', selected_store={
                'identifier': '45328', 'source_platform': 'Instacart_Schnucks', 'name': 'Schnucks'})
        self.assertEqual([i['external_id'] for i in result['items']], ['11'])
        self.assertEqual(result['items'][0]['source_platform'], 'Instacart_Schnucks')
        self.assertEqual(page.call_args.args, ('63131', 'Schnucks', 1, 'whole milk'))

    def test_no_key_fails_without_provider_fallback(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConnectorError) as error:
                xbyte.search_live('63131', ['milk'], 'schnucks')
        self.assertEqual(error.exception.status, 'not_configured')

    def test_foodspark_secret_name_is_not_used_as_xbyte_credential(self):
        with patch.dict(os.environ, {'FOODSPARK_API_KEY': 'wrong-secret'}, clear=True):
            self.assertEqual(xbyte.api_key(), '')

    def test_search_rejects_non_xbyte_store_selection(self):
        set_location(normalize_location({'zip': '63131', 'selected_store_id': 'northfork:target:1'}))
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True):
            with self.assertRaises(ConnectorError) as error:
                xbyte.search_live('63131', ['milk'], 'schnucks')
        self.assertEqual(error.exception.status, 'store_mismatch')

    def test_page_request_uses_the_supplied_dl295_host_and_query(self):
        import io
        payload = self.page([self.row('Whole Milk', 10)])
        response = io.BytesIO(json.dumps(payload).encode())
        response.status = 200
        seen = {}
        def open_url(request, timeout):
            seen['url'] = request.full_url
            seen['key'] = request.get_header('X-api-key')
            return response
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'secret'}, clear=True), \
             patch.object(xbyte, 'urlopen', side_effect=open_url):
            xbyte._page('63131', 'Schnucks', 1, 'milk')
        self.assertEqual(seen['url'].split('?')[0], 'https://dl295.xbyteapi.com/product_details')
        self.assertIn('keyword=milk', seen['url'])
        self.assertIn('zipcode=63131', seen['url'])
        self.assertIn('page=1', seen['url'])
        self.assertNotIn('foodspark', seen['url'].casefold())
        self.assertNotIn('secret', seen['url'])
        self.assertEqual(seen['key'], 'secret')

    def test_store_discovery_request_uses_header_auth_and_new_path(self):
        import io
        payload = self.page([self.row('Milk', 10)])
        response = io.BytesIO(json.dumps(payload).encode())
        response.status = 200
        seen = {}
        def open_url(request, timeout):
            seen['url'] = request.full_url
            seen['key'] = request.get_header('X-api-key')
            return response
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'secret'}, clear=True), \
             patch.object(xbyte, 'urlopen', side_effect=open_url):
            xbyte._request_page(xbyte.STORE_DISCOVERY_PATH, {'zipcode': '63131', 'page': 1})
        self.assertEqual(seen['url'].split('?')[0], 'https://dl295.xbyteapi.com/store_discovery')
        self.assertNotIn('apikey=', seen['url'])
        self.assertNotIn('secret', seen['url'])
        self.assertEqual(seen['key'], 'secret')

    def test_no_records_zip_error_is_classified_without_exposing_body(self):
        import io
        from urllib.error import HTTPError
        body = json.dumps({'request_log': {'requests_url': 'https://example/?apikey=secret'},
                           'response': [{'error': 'No records found for zipcode'}]}).encode()
        error = HTTPError('https://dl295.xbyteapi.com/product_details', 400,
                          'Bad Request', {}, io.BytesIO(body))
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'secret'}, clear=True), \
             patch.object(xbyte, 'urlopen', side_effect=error):
            with self.assertRaises(xbyte.XbyteError) as raised:
                xbyte._page('63129', 'Schnucks', 1)
        self.assertEqual(raised.exception.code, 'store_not_found')
        self.assertEqual(raised.exception.http_status, 404)
        self.assertNotIn('secret', str(raised.exception))

    def test_provider_http_error_log_keeps_status_and_reason_but_not_credentials_or_url(self):
        import io
        from urllib.error import HTTPError
        from telemetry import REQUEST_ID
        body=json.dumps({'request_log':{'requests_url':'https://example/?apikey=secret'},
                         'response':[{'error':'Invalid product query'}]}).encode()
        error=HTTPError('https://dl295.xbyteapi.com/product_details?keyword=milk',400,
                        'Bad Request',{},io.BytesIO(body))
        rows=[]
        with patch.dict(os.environ,{'XBYTE_API_KEY':'secret'},clear=True), \
             patch.object(xbyte,'urlopen',side_effect=error), \
             patch.object(xbyte,'emit',side_effect=lambda event,**fields:rows.append((event,fields))):
            with self.assertRaises(xbyte.XbyteError):xbyte._page('63131','Schnucks',1,'milk')
        failure=next(fields for event,fields in rows if event=='provider_error')
        self.assertEqual(failure['upstream_status'],400)
        self.assertIn('invalid product query',failure['provider_error'])
        self.assertEqual(failure['queries'],['milk'])
        serialized=json.dumps(rows)
        self.assertNotIn('secret',serialized)
        self.assertNotIn('requests_url',serialized)


if __name__ == '__main__':
    unittest.main()
