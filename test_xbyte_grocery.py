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
            'Page Number': '1', 'Total Records': 300, 'Has Next Page': next_page}}

    def row(self, name, item_id, store='209', zip_code='63131'):
        return {'Product Name': name, 'Product Id': item_id, 'Brand': 'Schnucks',
            'Regular Price': '$3.99', 'Deal Price': None, 'Package Size Measure': 1,
            'package Size Uom': 'GAL', 'Availability': True, 'Product Url': 'https://schnucks.com/item',
            'store_id': store, 'store_name': 'Schnucks Des Peres', 'zipcode': zip_code}

    def test_search_uses_direct_feed_and_maps_store_products(self):
        payload = self.page([self.row('Schnucks Whole Milk', 10)], next_page=True)
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_page', return_value=(payload, False)) as page:
            result = xbyte.search_live('63131', ['milk'], 'schnucks')
        self.assertEqual(result['source_provider'], 'xbyte')
        self.assertEqual(result['items'][0]['name'], 'Schnucks Whole Milk')
        self.assertEqual(result['items'][0]['price'], 3.99)
        self.assertTrue(result['location']['store_branch_verified'])
        self.assertFalse(result['location']['delivery_serviceability_verified'])
        self.assertFalse(result['coverage_complete'])
        self.assertTrue(result['warnings'])
        self.assertEqual(page.call_args.args, ('63131', 'Schnucks', 1))

    def test_search_filters_selected_branch_and_reports_partial_coverage(self):
        payload = self.page([self.row('Whole Milk', 10, store='999')], next_page=True)
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, 'MAX_SEARCH_PAGES', 1), \
             patch.object(xbyte, '_page', return_value=(payload, False)):
            with self.assertRaisesRegex(ConnectorError, 'first 1 pages'):
                xbyte.search_live('63131', ['milk'], 'schnucks')

    def test_store_discovery_scans_pages_and_deduplicates_branches(self):
        first = self.page([self.row('Milk', 10, store='209'),
                           self.row('Eggs', 11, store='310')], next_page=True)
        second = self.page([self.row('Bread', 12, store='209')], next_page=False)
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'synthetic-key'}, clear=True), \
             patch.object(xbyte, '_page', side_effect=[(first, False), (second, False)]) as page:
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
             patch.object(xbyte, '_page', return_value=(payload, False)):
            stores, _, pages, has_more = xbyte.discover_stores('63131', 'Schnucks')
        self.assertEqual(len(stores), 1)
        self.assertEqual(pages, 1)
        self.assertTrue(has_more)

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
            return response
        with patch.dict(os.environ, {'XBYTE_API_KEY': 'secret'}, clear=True), \
             patch.object(xbyte, 'urlopen', side_effect=open_url):
            xbyte._page('63131', 'Schnucks', 1)
        self.assertEqual(seen['url'].split('?')[0], 'https://dl295.xbyteapi.com/grocery_Store_list')
        self.assertIn('Chain=Schnucks', seen['url'])
        self.assertIn('zipcode=63131', seen['url'])
        self.assertIn('Page=1', seen['url'])
        self.assertNotIn('foodspark', seen['url'].casefold())
        self.assertIn('apikey=secret', seen['url'])


if __name__ == '__main__':
    unittest.main()
