"""Read-only comparison and conservative basket recommendations from held quotes."""
from decimal import Decimal
import time
from savings import calculate, SavingsError


def compare(store, body, now=None):
    now = time.time() if now is None else now
    if set(body) - {'offers', 'quantity'}:
        raise ValueError('Unknown comparison fields.')
    refs = body.get('offers')
    quantity = body.get('quantity', 1)
    if not isinstance(refs, list) or not 2 <= len(refs) <= 30 or type(quantity) is not int or not 1 <= quantity <= 99:
        raise ValueError('Supply 2–30 offers and quantity 1–99.')
    rows = []
    for ref in refs:
        if not isinstance(ref, dict) or set(ref) != {'search_id', 'item_id'}:
            raise ValueError('Each offer requires search_id and item_id.')
        if any(not isinstance(v, str) or not v for v in ref.values()):
            raise ValueError('Offer references must be nonempty strings.')
        result = store.get(ref['search_id'])
        if not result or now >= result.get('expires', result['created'] + 300):
            raise SavingsError('price_expired', 'Refresh expired or missing offers.')
        item = next((x for x in result['payload']['items'] if x['id'] == ref['item_id']), None)
        if item is None:
            raise ValueError('Unknown offer item.')
        price = Decimal(str(item.get('price')))
        if not price.is_finite() or price < 0:
            raise ValueError('Invalid offer price.')
        rows.append({'reference': ref, 'item': item, 'location': result['payload'].get('location', {}),
                     'subtotal': float((price * quantity).quantize(Decimal('0.01'))),
                     'expires_in': max(0, int(result.get('expires', result['created'] + 300) - now))})
    checks = []
    for ref in refs[1:]:
        try:
            savings = calculate(store, {'offers': [refs[0], ref], 'quantity': quantity}, now)
            checks.append({'reference': ref, 'comparable': True, 'savings': savings})
        except SavingsError as error:
            checks.append({'reference': ref, 'comparable': False, 'reason': error.code, 'message': str(error)})
    return {'status': 'offers_compared', 'quantity': quantity, 'offers': rows, 'comparisons': checks,
            'coverage': {'offers_received': len(rows), 'pairs_checked': len(checks),
                         'eligible_pairs': sum(1 for check in checks if check['comparable']),
                         'ineligible_pairs': sum(1 for check in checks if not check['comparable']),
                         'missing_store_offers_included': False},
            'scope': 'Observed merchandise prices. Displayed subtotals do not establish equivalent products or delivery eligibility. Taxes and fees excluded.'}


def squeeze(store, body, now=None):
    if set(body) != {'lines'} or not isinstance(body['lines'], list) or not 1 <= len(body['lines']) <= 30:
        raise ValueError('Supply 1–30 shopping lines.')
    output = []; total = Decimal('0')
    for line in body['lines']:
        if not isinstance(line, dict) or set(line) != {'line_id', 'offers', 'quantity'} or not isinstance(line['line_id'], str):
            raise ValueError('Each line requires line_id, offers (current first), and quantity.')
        result = compare(store, {'offers': line['offers'], 'quantity': line['quantity']}, now)
        baseline = result['offers'][0]
        options = []
        for row, check in zip(result['offers'][1:], result['comparisons']):
            if check['comparable'] and row['subtotal'] < baseline['subtotal']:
                options.append(row)
        best = min(options, key=lambda x: x['subtotal']) if options else baseline
        saving = Decimal(str(baseline['subtotal'])) - Decimal(str(best['subtotal']))
        total += saving
        current_item = baseline['item']
        recommended_item = best['item']
        differences = [field for field in ('name', 'brand', 'size', 'price_basis', 'price_unit', 'currency')
                       if current_item.get(field) != recommended_item.get(field)]
        output.append({'line_id': line['line_id'], 'quantity': line['quantity'],
                       'current': baseline['reference'], 'recommended': best['reference'],
                       'current_product': current_item, 'recommended_product': recommended_item,
                       'product_differences': differences,
                       'substitution_requires_approval': best['reference'] != baseline['reference'],
                       'savings_eligibility': 'verified_equivalent' if options else 'no_verified_savings',
                       'savings': float(saving), 'status': 'swap_available' if options else 'no_verified_swap',
                       'comparisons': result['comparisons']})
    return {'status': 'recommendations_ready', 'lines': output, 'verified_savings': float(total),
            'mutates_basket': False, 'checkout_provider': 'northfork',
            'scope': 'Shopper-reviewed recommendations only. Unverified alternatives are excluded; taxes and fees excluded.'}
