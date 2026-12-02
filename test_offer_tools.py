import unittest
import jsonschema
import api_server as api
from offer_tools import compare, squeeze
from savings import SavingsError
class Offers(unittest.TestCase):
 def setUp(self):
  self.refs=[{'search_id':x,'item_id':x} for x in ('a','b')]
  self.store={x:{'created':100,'expires':400,'payload':{'location':{'verified':True,'context_id':'same','requested_zip':'63129','observed_zip':'63129'},'items':[{'id':x,'name':'Milk','size':'1 gallon','price':price,'price_basis':'per_item','price_basis_verified':True,'price_unit':'item','retailer':x,'currency':'USD','url':'https://www.instacart.com/products/123-milk'}]}} for x,price in [('a',4),('b',3)]}
 def test_verified_swap(self):
  r=squeeze(self.store,{'lines':[{'line_id':'milk','offers':self.refs,'quantity':2}]},now=200)
  self.assertEqual(r['verified_savings'],2);self.assertEqual(r['lines'][0]['recommended'],self.refs[1])
  line=r['lines'][0]
  self.assertEqual(line['quantity'],2)
  self.assertEqual(line['current_product']['size'],'1 gallon')
  self.assertEqual(line['recommended_product']['size'],'1 gallon')
  self.assertEqual(line['product_differences'],[])
  self.assertTrue(line['substitution_requires_approval'])
  self.assertEqual(line['savings_eligibility'],'verified_equivalent')
  compared=compare(self.store,{'offers':self.refs,'quantity':2},now=200)
  self.assertEqual(compared['coverage'],{'offers_received':2,'pairs_checked':1,'eligible_pairs':1,'ineligible_pairs':0,'missing_store_offers_included':False})
  jsonschema.Draft202012Validator({**api.SPEC['components']['schemas']['OfferComparison'], 'components':api.SPEC['components']}).validate(compared)
  jsonschema.Draft202012Validator({**api.SPEC['components']['schemas']['SmartSqueezeResult'], 'components':api.SPEC['components']}).validate(r)
 def test_location_unverified_never_saves(self):
  self.store['b']['payload']['location']['verified']=False
  r=squeeze(self.store,{'lines':[{'line_id':'milk','offers':self.refs,'quantity':2}]},now=200)
  self.assertEqual(r['verified_savings'],0);self.assertEqual(r['lines'][0]['status'],'no_verified_swap')
  self.assertEqual(r['lines'][0]['savings_eligibility'],'no_verified_savings')
  self.assertFalse(r['lines'][0]['substitution_requires_approval'])
 def test_expired(self):
  with self.assertRaises(SavingsError):compare(self.store,{'offers':self.refs},now=401)
 def test_mismatch(self):
  self.store['b']['payload']['items'][0]['size']='half gallon'
  self.assertFalse(compare(self.store,{'offers':self.refs},now=200)['comparisons'][0]['comparable'])
if __name__=='__main__':unittest.main()
