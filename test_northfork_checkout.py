import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from northfork_checkout import CheckoutError, CheckoutSessions, NorthforkClient, retailer_handoff_url


class FakeNorthfork:
    def __init__(self, store_id='1727', retailer='schnucks', provider='instacart', name='Schnucks', redirect='https://www.instacart.com/store/checkout?transfer=demo'):
        self.store_id, self.retailer, self.provider, self.name, self.redirect = store_id, retailer, provider, name, redirect
        self.pushed = None

    def stores(self, zip_code):
        return {'data': [{'identifier': self.store_id, 'provider': self.provider, 'name': self.name,
                          'retailer_key': self.retailer, 'zip': zip_code}]}

    def resolve(self, store, ingredients):
        return {'data': {'store': {'identifier': store['identifier'], 'provider': self.provider}, 'ingredients': [
            {'name': entry['name'], 'products': [{'id': 20653045, 'external_id': '20653045',
                'name': 'Whole Milk', 'brand': 'Schnucks', 'price': 399, 'currency_code': 'USD',
                'size': '1 gal', 'in_stock': True}]} for entry in ingredients]}}

    def exact_products(self, store, codes):
        self.lookup = (store['identifier'], codes)
        return [{'external_id': '20653045', 'upc': '00001234567890', 'in_stock': True,
                 'meta': {'title': 'Whole Milk', 'brand_name': 'Schnucks'},
                 'size': {'size': 1, 'unit_name': 'gal'}}]

    def push(self, store, zip_code, product_quantities):
        self.pushed = (store, zip_code, product_quantities)
        return {'handoff_status': 302, 'location': self.redirect}


class NorthforkCheckoutTests(unittest.TestCase):
    def test_direct_stores_with_null_retailer_keys_remain_selectable(self):
        for provider in ('walmart', 'target'):
            with self.subTest(provider=provider):
                client = FakeNorthfork(retailer=None, provider=provider, name='Local branch')
                checkout = CheckoutSessions(client_factory=lambda: client)
                stores = checkout.discover_stores('63129')['stores']
                self.assertEqual(len(stores), 1)
                self.assertEqual(stores[0]['retailer_key'], provider)
                search = {'location': {'requested_zip': '63129'}, 'items': [
                    {'id': 'milk', 'name': 'Milk', 'retailer': provider,
                     'source_provider': 'xbyte'}]}
                result = checkout.resolve(search, {'store_id': client.store_id,
                    'store_provider': provider, 'lines': [{'item_id': 'milk'}]})
                self.assertEqual(result['status'], 'products_resolved')

    def setUp(self):
        self.client = FakeNorthfork()
        self.checkout = CheckoutSessions(client_factory=lambda: self.client)
        self.search = {'location': {'requested_zip': '63129'}, 'items': [
            {'id': 'xbyte-milk', 'name': 'Whole Milk', 'brand': 'Schnucks', 'size': '1 gal',
             'retailer': 'schnucks', 'source_provider': 'xbyte', 'upc': '00001234567890', 'price': 3.99}]}

    def test_lookup_rechecks_shop_id_and_gtin(self):
        client = NorthforkClient('fixture')
        shop = dict(identifier='23440', retailer_key='schnucks', provider='instacart')
        gtin = '00072730211100'
        match = dict(product=dict(provider='instacart', sku='1234'))
        exact = dict(external_id='1234', upc='072730211100')
        with patch.object(client, '_request', side_effect=[
                {'data': []}, {'data': [match, dict(product=dict(provider='walmart', sku='99'))]},
                {'data': [exact, dict(exact, upc='00041318550269'), dict(exact, external_id='99')]}]) as fetch:
            self.assertEqual(client.exact_products(shop, [gtin]), [exact])
            self.assertEqual(fetch.call_args_list[0].kwargs['params']['upc'], gtin + ',072730211100')
            self.assertEqual(fetch.call_args_list[1].args, ('/api/product/lookup',))
            self.assertEqual(fetch.call_args_list[1].kwargs['params']['barcode'], gtin)
            self.assertEqual(fetch.call_args.kwargs['params'], dict(
                provider='instacart', store_identifier='23440', external_product_ids='1234', in_stock='true'))

    def test_chain_sku_requires_shop_recheck(self):
        client = NorthforkClient('fixture')
        shop = dict(identifier='23440', retailer_key='schnucks', provider='instacart')
        with patch.object(client, '_request', side_effect=[
                {'data': []}, {'data': [dict(retailer='Schnucks', sku='1234')]}, {'data': []}]) as fetch:
            self.assertEqual(client.exact_products(shop, ['00072730211100']), [])
            self.assertEqual(fetch.call_args.kwargs['params']['external_product_ids'], '1234')

    def test_no_lookup_for_matched_gtin_or_other_chain(self):
        client = NorthforkClient('fixture')
        shop = dict(identifier='23440', retailer_key='schnucks', provider='instacart')
        with patch.object(client, '_request', return_value={'data':[dict(upc='072730211100')]}) as fetch:
            client.exact_products(shop, ['00072730211100'])
            client.exact_products(dict(shop, retailer_key='other'), ['00041318550269'])
            self.assertEqual(fetch.call_count, 2)

    def test_empty_lookup_cannot_start_push(self):
        client = NorthforkClient('fixture')
        shop = dict(identifier='23440', retailer_key='schnucks', provider='instacart')
        with patch.object(client, '_request', return_value={'data':[]}) as fetch:
            self.assertEqual(client.exact_products(shop, ['00072730211100']), [])
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(fetch.call_args.kwargs['params']['barcode'], '072730211100')

    def test_prairie_farms_exact_store_and_quantity(self):
        self.client.store_id = '23440'
        self.search['location']['requested_zip'] = '63131'
        source = self.search['items'][0]
        source.update(name='Prairie Farms - Whole Milk (128 Oz)', brand='PRAIRIE FARMS',
                      size='128.0 OZ', upc='00072730211100')
        exact = dict(external_id='fixture-pf', upc='072730211100', in_stock=True,
                     meta=dict(title='Whole Milk', brand_name='Prairie Farms'),
                     size=dict(size=128, unit_name='fl oz'))
        request = dict(store_id='23440', store_provider='instacart',
                       lines=[dict(item_id='xbyte-milk', quantity=2)])
        with patch.object(self.client, 'exact_products') as lookup:
            for change in [dict(upc='00001234567890'), dict(in_stock=False), dict(store_identifier='123'),
                           dict(meta=dict(title='Whole Milk', brand_name='Schnucks')),
                           dict(meta=dict(title='Skim Milk', brand_name='Prairie Farms')),
                           dict(size=dict(size=64, unit_name='fl oz'))]:
                lookup.return_value = [{**exact, **change}]
                result = self.checkout.resolve(self.search, request)
                self.assertEqual(result['lines'][0]['candidates'], [])
            lookup.return_value = [exact, {**exact, 'external_id':'ambiguous'}]
            self.assertFalse(self.checkout.resolve(self.search, request)['lines'][0]['candidates'])
            lookup.return_value = [exact]
            result = self.checkout.resolve(self.search, request)
            self.assertEqual(lookup.call_args.args[1], ['00072730211100'])
            self.assertEqual(result['lines'][0]['candidates'][0]['gtin'], source['upc'])
            choice = dict(item_id='xbyte-milk', product_id='fixture-pf', quantity=2)
            with self.assertRaises(CheckoutError):
                self.checkout.handoff(result['checkout_id'], [{**choice, 'quantity':1}])
            self.assertIsNone(self.client.pushed)
            self.checkout.handoff(result['checkout_id'], [choice])
            self.assertEqual(self.client.pushed[2], [('fixture-pf', 2)])

    def test_missing_barcode_cannot_silently_use_ingredient_result(self):
        self.search['items'][0].pop('upc')
        result = self.checkout.resolve(self.search, {'store_id':'1727','store_provider':'instacart',
                                       'lines':[{'item_id':'xbyte-milk'}]})
        self.assertFalse(result['lines'][0]['candidates'])
        self.assertFalse(hasattr(self.client, 'lookup'))


    def test_store_discovery_requests_all_configured_retailers(self):
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, limit): return b'{"data": []}'
        class Opener:
            def open(self, request, timeout):
                self.request = request
                return Response()
        opener = Opener()
        with patch('northfork_checkout.build_opener', return_value=opener):
            NorthforkClient(api_key='test-token').stores('63129')
        self.assertEqual(parse_qs(urlsplit(opener.request.full_url).query),
                         {'providers': ['all'], 'offset': ['0'], 'limit': ['10'], 'zip': ['63129']})

    def test_resolve_requests_northforks_documented_maximum_candidate_count(self):
        client = NorthforkClient(api_key='test-token')
        store = {'provider': 'walmart', 'identifier': '1177', 'name': 'Walmart Express'}
        ingredients = [{'name': 'string cheese'}, {'name': 'chicken wings'}]
        with patch.object(client, '_request', return_value={'data': {}}) as request:
            client.resolve(store, ingredients, substitute_count=20)
        request.assert_called_once_with('/api/smart-cart/ingredients/resolve', body={
            'store': store,
            'ingredients': ingredients,
            'options': {'in_stock': True, 'substitute_count': 20},
        })

    def test_checkout_resolve_keeps_conservative_candidate_count_by_default(self):
        client = NorthforkClient(api_key='test-token')
        store = {'provider': 'instacart', 'identifier': '1727', 'name': 'Schnucks'}
        with patch.object(client, '_request', return_value={'data': {}}) as request:
            client.resolve(store, [{'name': 'Prairie Farms Whole Milk 128 oz'}])
        self.assertEqual(request.call_args.kwargs['body']['options']['substitute_count'], 2)

    def test_complete_resolve_to_selected_retailer_handoff(self):
        stores = self.checkout.discover_stores('63129')
        self.assertEqual(stores['source_provider'], 'northfork')
        self.assertEqual(stores['stores'][0]['identifier'], '1727')
        self.assertEqual(stores['retailer_scope'], 'all_enabled_northfork_retailers_with_big_three_direct_only')
        self.assertTrue(stores['checkout_available'])
        self.assertEqual(stores['excluded_instacart_direct_only_store_count'], 0)
        resolved = self.checkout.resolve(self.search, {'store_id': '1727', 'store_provider': 'instacart', 'lines': [{'item_id': 'xbyte-milk', 'quantity': 2}]})
        self.assertEqual(resolved['status'], 'products_resolved')
        self.assertFalse(resolved['cart_updated'])
        self.assertEqual(resolved['lines'][0]['recommended_product_id'], '20653045')
        handoff = self.checkout.handoff(resolved['checkout_id'], [{'item_id': 'xbyte-milk', 'product_id': '20653045', 'quantity': 2}])
        self.assertEqual(handoff['status'], 'handoff_ready')
        self.assertEqual(handoff['retailer_provider'], 'instacart')
        self.assertIn('instacart.com', handoff['handoff_url'])
        self.assertNotIn('marketplace', handoff)
        self.assertTrue(handoff['handoff_started'])
        self.assertFalse(handoff['cart_updated'])
        self.assertFalse(handoff['order_placed'])
        self.assertEqual(self.client.pushed[1:], ('63129', [('20653045', 2)]))

    def test_resolve_preserves_source_upc_and_platform_for_review(self):
        self.search['items'][0].update(upc='00001234567890', source_platform='Schnucks')
        resolved = self.checkout.resolve(self.search, {
            'store_id': '1727', 'store_provider': 'instacart',
            'lines': [{'item_id': 'xbyte-milk', 'quantity': 1}],
        })
        source = resolved['lines'][0]['source_product']
        self.assertEqual(source['upc'], '00001234567890')
        self.assertEqual(source['source_platform'], 'Schnucks')


    def test_instacart_schnucks_is_supported_but_big_three_must_be_direct(self):
        self.assertEqual(self.checkout.discover_stores('63129')['stores'][0]['provider'], 'instacart')
        for retailer, name in [('walmart', 'Walmart Supercenter'), ('kroger', 'Kroger'), ('target', 'Target')]:
            self.client.retailer, self.client.name, self.client.provider = retailer, name, 'instacart'
            stores = self.checkout.discover_stores('63129')
            self.assertEqual(stores['stores'], [])
            self.assertEqual(stores['excluded_instacart_direct_only_store_count'], 1)
            self.search['items'][0]['retailer'] = retailer
            with self.assertRaises(CheckoutError) as error:
                self.checkout.resolve(self.search, {'store_id': '1727', 'store_provider': 'instacart',
                                                    'lines': [{'item_id': 'xbyte-milk'}]})
            self.assertEqual(error.exception.code, 'direct_provider_required')
            self.client.provider = retailer + '-direct'
            stores = self.checkout.discover_stores('63129')
            self.assertEqual(stores['stores'][0]['provider'], retailer + '-direct')
            resolved = self.checkout.resolve(self.search, {'store_id': '1727', 'store_provider': retailer + '-direct',
                                                           'lines': [{'item_id': 'xbyte-milk'}]})
            self.assertEqual(resolved['status'], 'products_resolved')
            self.search['items'][0]['retailer'] = 'schnucks'
        self.client.retailer, self.client.name, self.client.provider = 'schnucks', 'Schnucks', 'instacart'

    def test_rejects_wrong_retailer_store(self):
        self.client.retailer = 'walmart'; self.client.provider = 'walmart-direct'
        with self.assertRaises(CheckoutError) as error:
            self.checkout.resolve(self.search, {'store_id': '1727', 'store_provider': 'instacart', 'lines': [{'item_id': 'xbyte-milk'}]})
        self.assertEqual(error.exception.code, 'store_not_found')
        self.assertIsNone(self.client.pushed)

    def test_rejects_non_xbyte_source(self):
        self.search['items'][0]['source_provider'] = 'instacart_browser'
        with self.assertRaises(CheckoutError) as error:
            self.checkout.resolve(self.search, {'store_id': '1727', 'store_provider': 'instacart', 'lines': [{'item_id': 'xbyte-milk'}]})
        self.assertEqual(error.exception.code, 'xbyte_source_required')

    def test_handoff_only_accepts_products_returned_by_northfork(self):
        resolved = self.checkout.resolve(self.search, {'store_id': '1727', 'store_provider': 'instacart', 'lines': [{'item_id': 'xbyte-milk'}]})
        with self.assertRaises(CheckoutError) as error:
            self.checkout.handoff(resolved['checkout_id'], [{'item_id': 'xbyte-milk', 'product_id': 'made-up'}])
        self.assertEqual(error.exception.code, 'invalid_selection')
        self.assertIsNone(self.client.pushed)

    def test_rejects_unsafe_handoff_url(self):
        self.client.redirect = 'javascript:alert(1)'
        resolved = self.checkout.resolve(self.search, {'store_id': '1727', 'store_provider': 'instacart', 'lines': [{'item_id': 'xbyte-milk'}]})
        with self.assertRaises(CheckoutError) as error:
            self.checkout.handoff(resolved['checkout_id'], [{'item_id': 'xbyte-milk', 'product_id': '20653045'}])
        self.assertEqual(error.exception.code, 'handoff_failed')
        self.assertFalse(retailer_handoff_url('javascript:alert(1)'))
        self.assertFalse(retailer_handoff_url('https://user:pass@shop.example/cart'))
        self.assertTrue(retailer_handoff_url('https://shop.example/cart'))
        self.assertTrue(retailer_handoff_url('https://www.instacart.com/store/cart'))

    def test_handoff_is_one_shot(self):
        resolved = self.checkout.resolve(self.search, {'store_id': '1727', 'store_provider': 'instacart', 'lines': [{'item_id': 'xbyte-milk'}]})
        line = [{'item_id': 'xbyte-milk', 'product_id': '20653045'}]
        self.checkout.handoff(resolved['checkout_id'], line)
        with self.assertRaises(CheckoutError) as error:
            self.checkout.handoff(resolved['checkout_id'], line)
        self.assertEqual(error.exception.code, 'handoff_already_started')
        self.assertEqual(self.client.pushed[2], [('20653045', 1)])


if __name__ == '__main__':
    unittest.main()

class ShopSearchTests(unittest.TestCase):
    def test_shop_discovery_cannot_substitute_similar_products(self):
        from northfork_checkout import exact_instacart_lines
        client = NorthforkClient('fixture')
        shop = dict(identifier='23440', retailer_key='schnucks', provider='instacart')
        source = dict(name='Sugardale - Thick Sliced Bacon (16 Oz)', brand='Sugardale',
                      size='16.0 OZ', upc='00001234567890')
        exact = dict(external_id='shop-item', upc='001234567890', in_stock=True,
                     meta=dict(title='Thick Sliced Bacon', brand_name='Sugardale'),
                     size=dict(size=16, unit_name='oz'))
        def resolve(hits):
            with patch.object(client, 'exact_products', return_value=[]), patch.object(
                    client, '_request', return_value={'data': hits}) as fetch:
                result = exact_instacart_lines(client, shop, [{'item': source}])
                fetch.assert_called_once()
                params = fetch.call_args.kwargs['params']
                self.assertEqual(params['store_identifier'], '23440')
                self.assertEqual(params['search_query'], 'sugardale thick sliced bacon')
                return result[0]['products']
        wrong = [dict(exact, upc=None), dict(exact, upc='00001234567891'),
                 dict(exact, store_identifier='123'), dict(exact, provider='walmart'),
                 dict(exact, size=dict(size=12, unit_name='oz')), dict(exact, in_stock=False),
                 dict(exact, meta=dict(title='Maple Bacon',brand_name='Sugardale'))]
        self.assertEqual(resolve(wrong), [])
        self.assertEqual(resolve([exact, dict(exact, external_id='ambiguous')]), [])
        self.assertEqual(resolve(wrong+[exact])[0]['external_id'], 'shop-item')

    def test_fourth_missing_barcode_is_checked(self):
        client = NorthforkClient('fixture')
        shop = dict(identifier='23440', retailer_key='schnucks', provider='instacart')
        with patch.object(client, '_request', return_value={'data': []}) as fetch:
            codes = ['12345678900'+str(i) for i in range(4)]
            self.assertEqual(client.exact_products(shop, codes), [])
            self.assertEqual(fetch.call_args.kwargs['params']['barcode'], codes[-1])

    def test_manual_choices_require_shop_pack_and_requested_product(self):
        from store_selection import shop_review_options
        shop = dict(identifier='23440', retailer_key='schnucks', provider='instacart')
        client = NorthforkClient('fixture')
        row = dict(external_id='123', in_stock=True, meta=dict(title='Whole Milk', brand_name='Prairie Farms'),
                   price=dict(price=605,order_type='pce'),size=dict(size=128,unit_name='fl oz'))
        with patch.object(client, 'shop_search', return_value=[row, dict(row,store_identifier='123'),
                dict(row, in_stock=False),dict(row,meta=dict(title='Whole Milk',brand_name='Other')),
                dict(row, price=dict(price=100,order_type='lb'))]):
            result=shop_review_options(client,shop,'Prairie Farms - Whole Milk (128 Oz)')
            self.assertEqual([p['external_id'] for p in result], ['123'])
            self.assertNotIn('gtin',result[0])

    def test_shop_review_orders_gallon_first_without_inventing_brand_or_barcode(self):
        from store_selection import shop_review_options
        shop = dict(identifier='23440', retailer_key='schnucks', provider='instacart')
        client = NorthforkClient('fixture')
        rows = [dict(external_id=str(i+1), in_stock=True, meta=dict(title='Prairie Farms Whole Milk',brand_name='na'),
                     price=dict(price=699,order_type='pce'),size=dict(size=n,unit_name='gal'))
                for i,n in enumerate([0.5,1.0])]
        with patch.object(client,'shop_search',return_value=rows):
            result=shop_review_options(client,shop,'Prairie Farms - Whole Milk (128 Oz)')
            self.assertEqual([p['size'] for p in result],['1','0.5'])
            self.assertEqual(result[0]['name'],'Prairie Farms Whole Milk')
            self.assertIsNone(result[0]['brand'])
