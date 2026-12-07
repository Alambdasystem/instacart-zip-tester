"""Active providers and explicit retirement of unsupported upstreams."""
import os

RETIRED_PROVIDERS = frozenset({
    'mealme', 'satsuma', 'mealme_satsuma', 'vercel_kroger',
    'vercel_square', 'vercel_proxy',
})
COMPARISON_PROVIDERS = ('xbyte', 'northfork')
CATALOG_PROVIDERS = ('instacart',)
CAPABILITIES = {
    'xbyte': {'kind': 'grocery_store_and_product_feed', 'location_inputs': ['zip'],
              'retailer_required': True, 'zip_store_discovery': True,
              'store_routes': ['/store_discovery'], 'product_routes': ['/product_details'],
              'source_platforms': ['Schnucks', 'Instacart_Schnucks'],
              'delivery_verified': False, 'cart': 'northfork_handoff'},
    'northfork': {'kind': 'selected_store_search_and_checkout', 'product_search_retailers': ['walmart', 'target'], 'retailer_scope': 'all_enabled_northfork_retailers_with_big_three_direct_only',
                  'routes': ['/api/v1/checkout/stores', '/api/v1/checkout/resolve', '/api/v1/checkout/handoff'],
                  'order_placement': False},
}


def source_provider(item):
    """Disclose the actual supported shopping supplier."""
    if item.get('source_provider') in ('xbyte', 'northfork'):
        return item['source_provider']
    return 'unknown'


def routing_status():
    return {
        'primary_provider': 'xbyte', 'selection': 'selected_store',
        'configured': bool((os.getenv('XBYTE_DL295_API_KEY') or os.getenv('XBYTE_API_KEY')
                            or os.getenv('XBYTE_GROCERY_API_KEY', '')).strip()),
        'requires': ['selected_store_id', 'retailer', 'ZIP'],
        'otherwise': 'store_required', 'on_primary_error': 'error_no_fallback',
        'comparison': 'catalog_only', 'background_ingestion': 'xbyte_direct_feed_only',
        'checkout_provider': 'northfork',
        'store_discovery_route': '/api/v1/stores',
        'selected_store_search': {'walmart': 'northfork', 'target': 'northfork', 'other': 'xbyte'},
        'xbyte_store_listing_source': 'https://dl295.xbyteapi.com/store_discovery',
        'xbyte_product_search_source': 'https://dl295.xbyteapi.com/product_details',
        'checkout_routes': ['/api/v1/checkout/stores', '/api/v1/checkout/resolve', '/api/v1/checkout/handoff'],
        'provider_test_route': '/api/v1/provider-tests/search',
    }
