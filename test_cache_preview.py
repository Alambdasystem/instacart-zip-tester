import os,json,io,threading,unittest
from unittest.mock import patch
import test_xbyte_grocery as fixture
import xbyte_grocery as api
from search_jobs import SearchJobs,preview

class Check(unittest.TestCase):
    def test_cache(self):
        maker=fixture.XbyteGroceryTests()
        def fake(*args,**kwargs):
            return io.BytesIO(json.dumps(maker.page([maker.row("Bread",1)])).encode())
        api._PAGES.clear()
        with patch.dict(os.environ,{'XBYTE_API_KEY':'fixture'},clear=True),patch.object(api,'urlopen',side_effect=fake) as fetch:
            def get(z='63131',q='bread',p=1):
                return api._page(z,'Schnucks',p,q)[1]
            self.assertFalse(get())
            self.assertTrue(get())
            self.assertEqual(fetch.call_count,1)
            self.assertFalse(get('63139'))
            self.assertFalse(get(q='milk'))
            self.assertFalse(get(p=2))
            with patch.object(api,'PAGE_TTL_SECONDS',0):
                self.assertFalse(get())
            self.assertEqual(fetch.call_count,5)
    def test_cancel(self):
        jobs=SearchJobs()
        sent=threading.Event()
        finish=threading.Event()
        def work():
            preview({'items':[1]})
            sent.set()
            finish.wait(2)
        job=jobs.submit(work)
        args=job['job_id'],job['job_token']
        try:
            self.assertTrue(sent.wait(1))
            self.assertIn('preview',jobs.get(*args))
            self.assertNotIn('preview',jobs.cancel(*args))
        finally:
            finish.set()
