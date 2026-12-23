import os,unittest,threading
from unittest.mock import patch
import xbyte_grocery as api
import test_xbyte_grocery as fixture
from location_context import normalize_location,set_location,current_location

class PageTests(unittest.TestCase):
    def test_produce_overlaps_first_pages_without_extra_requests(self):
        self.addCleanup(set_location,current_location('63131'))
        set_location(normalize_location({'zip':'63131','selected_store_id':'xbyte:schnucks:209'}))
        f=fixture.XbyteGroceryTests()
        terms=['apples','bananas','lettuce','carrots']
        calls=[]
        barrier=threading.Barrier(2,timeout=3)
        def fetch(z,c,n,q):
            calls.append((q,n))
            if n==1 or q=='apples':
                barrier.wait()
            count={'apples':3,'carrots':2}.get(q,1)
            rows=[f.row(q,terms.index(q)*1000+n*100+i) for i in range(100 if n<count else 1)]
            data=f.page(rows,n<count)
            data['response']['total_records']=(count-1)*100+1
            return data,False
        with patch.dict(os.environ,{'XBYTE_API_KEY':'fake'}),patch.object(api,'_page',fetch),patch('search_jobs.preview'):
            result=api.search_live('63131',terms,'schnucks')
        self.assertCountEqual(calls,[(q,1) for q in terms]+[('apples',2),('apples',3),('carrots',2)])
        self.assertEqual(len(result['items']),304)
        self.assertTrue(result['coverage_complete'])

    def test_selected_branch_at_end(self):
        old=current_location('63131')
        self.addCleanup(set_location,old)
        set_location(normalize_location({'zip':'63131','selected_store_id':'xbyte:schnucks:209'}))
        f=fixture.XbyteGroceryTests()
        calls=[]
        barrier=threading.Barrier(2,timeout=2)
        def fetch(z,c,n,q):
            calls.append(n)
            if n in (2,13):barrier.wait()
            rows=[f.row('Bread',100*n+i,store='999' if n<10 else '209') for i in range(100 if n<13 else 22)]
            data=f.page(rows,n<13)
            data['response'].update(total_records=1222,page=n)
            return data,False
        with patch.dict(os.environ,{'XBYTE_API_KEY':'fake'}),patch.object(api,'_page',fetch),patch('search_jobs.preview') as show:
            result=api.search_live('63131',['bread'],'schnucks')
        self.assertEqual(sorted(calls),list(range(1,14)))
        self.assertEqual(set(calls[:3]),{1,2,13})
        self.assertEqual(len(result['items']),322)
        self.assertEqual(show.call_count,1)
        self.assertEqual(show.call_args.args[0]['items'][0]['id'],result['items'][300]['id'])
        self.assertTrue(result['coverage_complete'])
