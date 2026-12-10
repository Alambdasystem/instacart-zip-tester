from search_jobs import SearchJobs, JobError
from refresh_planner import RefreshPlanner, policy_enabled
import cancellation
from operator_access import ensure_credential
import hmac
import deadline
from direct_http import search_http, compare_results
from telemetry import REQUEST_ID, emit
from result_store import ResultStore
from location_context import normalize_location, set_location, context_id, current_location
from work_coordinator import PriorityLock
from decimal import Decimal
import hashlib, json, os, re, threading, time, uuid
from collections import Counter
from urllib.parse import urlsplit, parse_qs
from ingestion import Catalog, Ingestor
from provider_comparison import Comparison
from search_cache import SearchCache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from connector import ConnectorError
from xbyte_grocery import search_live
from savings import calculate as calculate_savings, SavingsError
from offer_tools import compare as compare_offers, squeeze as smart_squeeze
from provider_tests import ProviderTests, TestRequestError
from northfork_checkout import CheckoutError, CheckoutSessions
from provider_registry import CATALOG_PROVIDERS, COMPARISON_PROVIDERS, RETIRED_PROVIDERS, source_provider
from store_selection import StoreSelection, selection_retailer
from restaurant_api import RestaurantAPIError, menu as restaurant_menu, search as restaurant_search

ROOT = Path(__file__).parent
MAX_SEARCH_QUERIES = 60
MAX_QUERY_LENGTH = 120
MAX_REQUEST_BODY_BYTES = 65536
LOCK = PriorityLock()
RESULTS = ResultStore()
RATE = {}
FRESHNESS_V07=policy_enabled(ROOT)
CACHE = SearchCache(ttl=300,independent_expiry=FRESHNESS_V07)
INVALIDATIONS = {}
CATALOG = Catalog(os.getenv('CATALOG_PATH',str(Path(os.getenv('RENDER_DISK_MOUNT_PATH','/tmp'))/'alambda-grocery-catalog.sqlite')))
CACHE.attach(CATALOG,'instacart')
PLANNER=RefreshPlanner(CACHE) if FRESHNESS_V07 else None
CACHE.refresh_planner=PLANNER
OPERATOR_KEY=ensure_credential(CATALOG.path)
INGESTOR = None
JOBS=SearchJobs()
RATE_LOCK=threading.Lock()
COMPARISON = Comparison(CATALOG,CACHE,LOCK,lambda *a: None)
PROVIDER_TESTS = ProviderTests(Path(CATALOG.path).parent/'provider-test-budget.sqlite3')
CHECKOUTS = CheckoutSessions()
STORES = StoreSelection()

def _log_safe_url(value):
    if not isinstance(value,str) or not value:return None
    try:
        parsed=urlsplit(value)
        if parsed.scheme not in ('http','https') or not parsed.hostname:return None
        host=parsed.hostname+((':'+str(parsed.port)) if parsed.port else '')
        return f'{parsed.scheme}://{host}{parsed.path[:1000]}'
    except ValueError:return None

def validate(data):
    if not isinstance(data, dict): raise ValueError('Expected a JSON object.')
    if set(data)-{'zip','location','queries','query','retailer','allow_unverified_location','mode','providers','selected_store_id'}:raise ValueError('Unknown search fields.')
    loc=normalize_location(data);set_location(loc)
    z = loc['postal_code']
    if data.get('mode','auto') not in ('auto','cache_only','refresh','catalog','live'):raise ValueError('Invalid search mode.')
    if not isinstance(z, str) or not re.fullmatch(r'\d{5}', z): raise ValueError('zip must contain five digits.')
    if not data.get('selected_store_id'):
        raise ValueError('selected_store_id from /api/v1/stores is required for product search.')
    qs = data.get('queries', [data['query']] if 'query' in data else [])
    if not isinstance(qs, list) or not 1 <= len(qs) <= MAX_SEARCH_QUERIES or any(not isinstance(q, str) or not q.strip() or len(q) > MAX_QUERY_LENGTH for q in qs): raise ValueError(f'Send query or queries with 1–{MAX_SEARCH_QUERIES} nonempty strings, up to {MAX_QUERY_LENGTH} characters each.')
    retailer = data.get('retailer', '')
    if data.get('selected_store_id'):
        selected_retailer = selection_retailer(data['selected_store_id'])
        if selected_retailer:
            if retailer and retailer != selected_retailer:
                raise ValueError('retailer conflicts with selected_store_id.')
            retailer = selected_retailer
    if not isinstance(retailer,str) or (retailer and not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}',retailer)): raise ValueError('retailer must be empty or a valid retailer slug.')
    flag = data.get('allow_unverified_location', False)
    if type(flag) is not bool: raise ValueError('allow_unverified_location must be boolean.')
    return z, list(dict.fromkeys(q.strip() for q in qs)), retailer, flag

def checkout_rate_limited(handler):
    client='checkout:'+hashlib.sha256(handler.client_address[0].encode()).hexdigest()
    now=time.time()
    with RATE_LOCK:
        RATE[client]=[t for t in RATE.get(client,[]) if now-t<60]
        if len(RATE[client])>=10:return True
        RATE[client].append(now)
    return False

SPEC = json.loads((ROOT/'openapi.json').read_text())

from search_service import SearchService, merge_parts
SEARCH=SearchService(CATALOG,CACHE,LOCK,lambda *args:STORES.search(*args, search_live),provider='selected_store')

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def handle_one_request(self):
        token=REQUEST_ID.set(uuid.uuid4().hex)
        budget=deadline.begin(120)
        self.request_started=time.monotonic()
        self.request_logged=False
        self.log_context={}
        try:return super().handle_one_request()
        finally:
            deadline.reset(budget);REQUEST_ID.reset(token)
    def _record_api_request(self, values=None):
        values=values if isinstance(values,dict) else {}
        route=urlsplit(getattr(self,'path','/'))
        context={'method':getattr(self,'command',''),'path':route.path}
        for key in ('zip','postal_code','selected_store_id','store_id','retailer','mode','app_mode',
                    'search_mode','browse_mode','flow','department','category','provider','page',
                    'offset','limit','search_id','checkout_id'):
            value=values.get(key)
            if value is not None and not isinstance(value,(dict,list)):
                context['zip' if key=='postal_code' else key]=value
        location=values.get('location')
        if isinstance(location,dict) and not context.get('zip'):
            context['zip']=location.get('postal_code')
        query_values=values.get('queries')
        if not isinstance(query_values,(list,tuple)):
            query=values.get('query') or values.get('keyword')
            query_values=[query] if query else []
        context['queries']=list(query_values)
        context['query_count']=len(query_values)
        providers=values.get('providers')
        if isinstance(providers,(list,tuple)):
            context['providers']=list(providers)
        lines=values.get('lines')
        if isinstance(lines,list):context['line_count']=len(lines)
        item_ids=values.get('item_ids')
        if isinstance(item_ids,list):context['item_ids']=item_ids
        context['input_fields']=sorted(str(k) for k in values.keys())[:80]
        self.log_context=context
        if not self.request_logged:
            emit('api_request',**context,request_bytes=getattr(self,'request_body_bytes',None))
            self.request_logged=True
        return context
    def _response_log_fields(self,data):
        if not isinstance(data,dict):return {}
        fields={}
        nested=data.get('result') if isinstance(data.get('result'),dict) else {}
        items=data.get('items') if isinstance(data.get('items'),list) else nested.get('items')
        if isinstance(items,list):
            fields['item_count']=len(items)
            images=[]
            hosts=Counter()
            providers=set()
            for item in items:
                if not isinstance(item,dict):continue
                image=item.get('image_url') or item.get('product_image') or item.get('image')
                if image:
                    images.append(image)
                    try:
                        host=urlsplit(str(image)).hostname
                        if host:hosts[host]+=1
                    except ValueError:pass
                source=item.get('source_provider') or item.get('provider')
                if source:providers.add(str(source))
            fields.update(image_count=len(images),missing_image_count=max(0,len(items)-len(images)),image_hosts=dict(hosts))
            if providers:fields['source_providers']=sorted(providers)
        stores=data.get('stores')
        if isinstance(stores,list):fields['store_count']=len(stores)
        if isinstance(data.get('missing_queries'),list):fields['missing_queries']=data['missing_queries']
        cache=data.get('cache')
        if isinstance(cache,dict):
            fields['cache_hit']=cache.get('hit')
            sources=cache.get('sources')
            if isinstance(sources,list):fields['cache_sources']=sources
        if 'coverage_complete' in data:fields['coverage_complete']=bool(data['coverage_complete'])
        return fields
    def _log_api_products(self,data):
        if not isinstance(data,dict):return
        nested=data.get('result') if isinstance(data.get('result'),dict) else {}
        items=data.get('items') if isinstance(data.get('items'),list) else nested.get('items')
        if not isinstance(items,list):return
        for index,item in enumerate(items):
            if not isinstance(item,dict):continue
            image=item.get('image_url') or item.get('product_image') or item.get('image')
            product_url=item.get('url') or item.get('product_url')
            image_host=None
            if image:
                try:image_host=urlsplit(str(image)).hostname
                except ValueError:pass
            fields={**self.log_context,'result_index':index,
                    'product_id':item.get('id') or item.get('product_id'),
                    'product_name':item.get('name') or item.get('title'),
                    'search_query':item.get('query'),
                    'retailer':item.get('retailer') or self.log_context.get('retailer'),
                    'source_provider':item.get('source_provider') or item.get('provider'),
                    'image_present':bool(image),'image_host':image_host,'image_url':_log_safe_url(image),
                    'product_url':_log_safe_url(product_url),'price':item.get('price'),'size':item.get('size'),
                    'brand':item.get('brand'),'currency':item.get('currency')}
            emit('api_product',**fields)
    def send(self,code,data):
        if not getattr(self,'request_logged',False):self._record_api_request()
        fields={**self.log_context,**self._response_log_fields(data),
                'http_status':code,'status':data.get('status',data.get('error','ok')),
                'duration_ms':round((time.monotonic()-getattr(self,'request_started',time.monotonic()))*1000)}
        raw=json.dumps(data).encode();fields['response_bytes']=len(raw)
        emit('api_response',**fields)
        self._log_api_products(data)
        self.send_response(code); self.send_header('Content-Type','application/json'); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('X-Request-ID',REQUEST_ID.get() or uuid.uuid4().hex); self.end_headers();
        try:self.wfile.write(raw)
        except (BrokenPipeError,ConnectionResetError):emit('client_disconnected',status='response_abandoned')
    def do_GET(self):
        route=urlsplit(self.path)
        params=parse_qs(route.query)
        self._record_api_request({k:(v if len(v)>1 else v[0]) for k,v in params.items()})
        if route.path == '/api/v1/restaurants/search':
            try:
                result=restaurant_search(params.get('provider',[''])[0],params.get('keyword',[''])[0],params.get('zip',[''])[0],params.get('page',['1'])[0])
                return self.send(200,result)
            except RestaurantAPIError as e:return self.send(e.http_status,{'error':e.code,'message':e.message,**({'upstream_status':e.upstream_status} if e.upstream_status else {}),**({'upstream_message':e.upstream_message} if e.upstream_message else {}),**({'upstream_request_id':e.upstream_request_id} if e.upstream_request_id else {})})
        if route.path == '/api/v1/restaurants/menu':
            try:
                result=restaurant_menu(params.get('provider',[''])[0],params.get('restaurant_url',[''])[0])
                return self.send(200,result)
            except RestaurantAPIError as e:return self.send(e.http_status,{'error':e.code,'message':e.message,**({'upstream_status':e.upstream_status} if e.upstream_status else {}),**({'upstream_message':e.upstream_message} if e.upstream_message else {}),**({'upstream_request_id':e.upstream_request_id} if e.upstream_request_id else {})})
        if route.path == '/api/v1/stores':
            z = parse_qs(route.query).get('zip', [''])[0]
            if not re.fullmatch(r'[0-9]{5}', z):
                return self.send(422, {'error': 'invalid_request', 'message': 'Supply a five-digit ZIP code.'})
            if checkout_rate_limited(self):
                return self.send(429, {'error': 'rate_limited', 'message': 'Store discovery is limited to ten requests per minute.'})
            return self.send(200, STORES.discover(z))
        if route.path=='/api/v1/provider-tests/status':return self.send(200,PROVIDER_TESTS.status())
        if route.path=='/api/v1/checkout/stores':
            params=parse_qs(route.query);z=params.get('zip',[''])[0]
            if not re.fullmatch(r'[0-9]{5}',z):return self.send(422,{'error':'invalid_request','message':'Supply a five-digit ZIP code.'})
            if checkout_rate_limited(self):return self.send(429,{'error':'rate_limited','message':'Checkout store discovery is limited to ten requests per minute.'})
            try:return self.send(200,CHECKOUTS.discover_stores(z))
            except CheckoutError as e:return self.send(e.http_status,{'error':e.code,'message':e.message,**({'details':e.details} if e.details else {})})
        if route.path=='/provider-lab':
            self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.end_headers();self.wfile.write((ROOT/'provider-lab.html').read_bytes());return
        if route.path.startswith('/api/v1/search/jobs/'):
            key=route.path.rsplit('/',1)[-1]
            try:return self.send(200,JOBS.get(key,self.headers.get('Authorization','').removeprefix('Bearer ')))
            except JobError as e:return self.send(e.http,{'error':e.code,'message':e.message})
        if route.path=='/api/v1/providers/status':return self.send(200,COMPARISON.status())
        if route.path=='/api/v1/ingestion/status':
            params=parse_qs(route.query)
            try:offset=max(0,int(params.get('offset',['0'])[0]));limit=min(100,max(1,int(params.get('limit',['50'])[0])))
            except ValueError:return self.send(422,{'error':'invalid_request','message':'Invalid pagination'})
            return self.send(200,INGESTOR.status(offset,limit) if INGESTOR else {'enabled':False,'catalog':CATALOG.counts()})
        if route.path in ('/api/v1/catalog','/api/v1/catalog/export'):
            params=parse_qs(route.query);q=[x[:120] for x in params.get('queries',params.get('query',['']))[:3]];z=params.get('zip',[None])[0];retailer=params.get('retailer',[None])[0];allow=params.get('allow_unverified_location',['false'])[0]=='true'
            discovery=None
            if z is not None and not re.fullmatch(r'\d{5}',z):return self.send(422,{'error':'invalid_request','message':'Invalid ZIP'})
            set_location({'postal_code':z,'country_code':'US'})
            provider=params.get('provider',['instacart'])[0]
            if provider in RETIRED_PROVIDERS:return self.send(410,{'error':'provider_removed','message':'This provider has been removed. Use an active provider from /api/v1/providers/status.'})
            if provider not in (*CATALOG_PROVIDERS,'all'):return self.send(422,{'error':'invalid_provider'})
            # Retired snapshots remain stored for audit, but are never exposed by all/export.
            items=CATALOG.search(q,z,retailer,provider='instacart' if provider=='all' else provider,limit=5000 if route.path.endswith('/export') else 100)
            withheld=sum(not i.get('location_verified') or i.get('observed_zip')!=z for i in items) if z and not allow else 0
            if z and not allow:items=[i for i in items if i.get('location_verified') and i.get('observed_zip')==z]
            for i in items:
                i['source_provider']=source_provider(i)
                i['selectable']=i.get('provider','instacart')=='instacart' and isinstance(i.get('price'),(int,float)) and i['price_fresh'] and i.get('context_compatible',False) and i.get('location_verified',False)
            fresh=[i for i in items if i['selectable']]
            observed={i.get('observed_zip') for i in items}
            location={'requested_zip':z,'observed_zip':next(iter(observed)) if len(observed)==1 else None,'verified':bool(fresh) and all(i.get('location_verified') for i in fresh),'verification_scope':'zip_only','delivery_serviceability_verified':False,'store_branch_verified':False}
            sid=str(uuid.uuid4())
            payload={'search_id':sid,'status':'catalog','discovery':discovery,'items':items,'location':location,'catalog':CATALOG.counts(),'cache':{'hit':bool(fresh),'source':'catalog_discovery','age_seconds':max([i['age_seconds'] for i in items],default=0),'expires_in':min([i['price_expires_in'] for i in fresh],default=0)},'warnings':['Stored catalog; inspect price_fresh. Requested ZIP is not a verified store location.']}
            payload['excluded_unverified_observations']=withheld
            if withheld:
                payload['warnings'].append(str(withheld)+' observations withheld because the provider did not acknowledge the requested ZIP. Run a fresh search with location.address; ZIP alone may leave the provider default unchanged.')
            if fresh:
                RESULTS[sid]={'created':time.time(),'expires':time.time()+min(i['price_expires_in'] for i in fresh),'payload':{**payload,'items':fresh}}
            return self.send(200,payload)
        if self.path=='/ready':
            try:
                with CATALOG.db() as db:db.execute('SELECT 1').fetchone()
                return self.send(200,{'status':'ready','storage_available':Path(CATALOG.path).exists(),'persistent_mount_configured':bool(os.getenv('RENDER_DISK_MOUNT_PATH'))})
            except Exception:return self.send(503,{'status':'not_ready','message':'Catalog storage unavailable'})
        if self.path=='/health': return self.send(200,{'status':'ok','version':SPEC['info']['version'],'freshness_v07':FRESHNESS_V07})
        if self.path=='/openapi.json': return self.send(200,SPEC)
        if route.path in ('/docs','/swagger','/android-contract.md','/instasearch-contract.md'):
            filename='android-contract.md' if route.path in ('/android-contract.md','/instasearch-contract.md') else 'swagger.html'
            self.send_response(200); self.send_header('Content-Type','text/markdown; charset=utf-8' if filename.endswith('.md') else 'text/html; charset=utf-8'); self.end_headers(); self.wfile.write((ROOT/filename).read_bytes()); return
        if self.path not in ('/',): return self.send(404,{'error':'not_found'})
        self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write((ROOT/'middleware.html').read_bytes())
    def do_POST(self):
        try:
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=MAX_REQUEST_BODY_BYTES: raise ValueError(f'Request body must be 1–{MAX_REQUEST_BODY_BYTES} bytes.')
            self.request_body_bytes=size
            data=json.loads(self.rfile.read(size))
            if not isinstance(data,dict): raise ValueError('Expected a JSON object.')
            self._record_api_request(data)
            if self.path in ('/api/v1/provider-tests/search','/api/v1/provider-tests/compare'):
                selected = data.get('provider') if self.path.endswith('/search') else None
                suppliers = data.get('providers', []) if self.path.endswith('/compare') else []
                if selected == 'xbyte':
                    data = {**data, 'provider': 'xbyte_foodspark'}
                    selected = 'xbyte_foodspark'
                if suppliers and 'xbyte' in suppliers:
                    data = {**data, 'providers': ['xbyte_foodspark' if p == 'xbyte' else p for p in suppliers]}
                    suppliers = data['providers']
                if data.get('mode', 'fixture') == 'live' and (
                        selected == 'xbyte_foodspark' or 'xbyte_foodspark' in suppliers):
                    return self.send(410, {'error':'provider_removed',
                        'message':'Live X-Byte provider-lab reads are disabled. Use selected-store /api/v1/search, which calls the authenticated DL295 store_discovery and product_details endpoints.'})
                try:
                    code,outcome=PROVIDER_TESTS.run(data,self.headers.get('Authorization',''),comparison=self.path.endswith('/compare'))
                    return self.send(code,outcome)
                except TestRequestError as e:return self.send(e.http_status,{'error':e.code,'message':e.message})
            if self.path=='/api/v1/checkout/resolve':
                if set(data)-{'search_id','store_id','store_provider','lines'} or not isinstance(data.get('search_id'),str):
                    return self.send(422,{'error':'invalid_request','message':'Send search_id, store_id, store_provider and selected lines.'})
                if checkout_rate_limited(self):return self.send(429,{'error':'rate_limited','message':'Northfork checkout is limited to ten requests per minute.'})
                result=RESULTS.get(data['search_id'])
                if not result or time.time()>=result.get('expires',result['created']+300):
                    return self.send(409,{'error':'search_expired','message':'Search again; results expire after five minutes.'})
                try:return self.send(200,CHECKOUTS.resolve(result['payload'],data))
                except CheckoutError as e:return self.send(e.http_status,{'error':e.code,'message':e.message,**({'details':e.details} if e.details else {})})
            if self.path=='/api/v1/checkout/handoff':
                if set(data)-{'checkout_id','items'} or not isinstance(data.get('checkout_id'),str):
                    return self.send(422,{'error':'invalid_request','message':'Send checkout_id and selected Northfork items.'})
                if checkout_rate_limited(self):return self.send(429,{'error':'rate_limited','message':'Northfork checkout is limited to ten requests per minute.'})
                try:return self.send(200,CHECKOUTS.handoff(data['checkout_id'],data.get('items')))
                except CheckoutError as e:return self.send(e.http_status,{'error':e.code,'message':e.message,**({'details':e.details} if e.details else {})})
            if self.path.startswith('/api/v1/search/jobs/') and self.path.endswith('/cancel'):
                key=self.path.split('/')[-2]
                if data!={}:raise ValueError('Cancellation body must be empty.')
                try:return self.send(200,JOBS.cancel(key,self.headers.get('Authorization','').removeprefix('Bearer ')))
                except JobError as e:return self.send(e.http,{'error':e.code,'message':e.message})
            if self.path=='/api/v1/search/jobs':
                if 'providers' in data:return self.send(422,{'error':'invalid_provider','message':'Search one selected store at a time; provider routing follows that store.'})
                z,qs,store,flag=validate(data)
                if data.get('mode','auto') not in ('auto','refresh','cache_only'):raise ValueError('Invalid cancellable search mode.')
                client=hashlib.sha256(self.client_address[0].encode()).hexdigest();now=time.time()
                with RATE_LOCK:
                    RATE[client]=[t for t in RATE.get(client,[]) if now-t<60]
                    if len(RATE[client])>=3:return self.send(429,{'error':'rate_limited','message':'Three live search requests per minute.'})
                    RATE[client].append(now)
                def work():
                    parts,hits,fetched,missing=SEARCH.resolve(z,qs,store,flag,data.get('mode','auto'))
                    if not parts:
                        if data.get('mode','auto')!='cache_only':raise ConnectorError('no_results','No priced products were returned.')
                        return {'status':'cache_miss','items':[],'missing_queries':missing,'location':{'requested_zip':z,'verified':False},'cache':{'hit':False,'age_seconds':0,'expires_in':0,'sources':[]}}
                    value,meta=merge_parts(parts,hits,fetched);deadline.check();sid=str(uuid.uuid4())
                    if missing:meta.update(hit=False,partial_hit=True)
                    value.update(search_id=sid,status='partial' if missing else 'ok',missing_queries=missing,cache=meta,expires_in=meta['expires_in'],cart_updated=False)
                    RESULTS[sid]={'created':time.time(),'expires':time.time()+meta['expires_in'],'payload':value,'request_location':current_location(z)}
                    return value
                try:return self.send(202,JOBS.submit(work))
                except JobError as e:return self.send(e.http,{'error':e.code,'message':e.message})
            if self.path=='/api/v1/ingestion/recover':
                supplied=self.headers.get('Authorization','')
                if not hmac.compare_digest(supplied,'Bearer '+OPERATOR_KEY):return self.send(403,{'error':'operator_required','message':'Authenticated operator access required.'})
                if set(data)!={'acknowledge'} or data['acknowledge'] is not True:raise ValueError('Explicit boolean acknowledgment required.')
                if not INGESTOR:return self.send(409,{'error':'worker_disabled'})
                try:return self.send(200,INGESTOR.recover())
                except ConnectorError as e:return self.send(409,{'status':e.status,'message':e.message})
            if self.path=='/api/v1/diagnostics/http-compare':
                return self.send(410, {'error':'provider_removed',
                    'message':'Browser and anonymous retailer scraping are disabled. Use X-Byte or Northfork through the documented grocery routes.'})

            now=time.time()
            RESULTS.prune()
            if self.path in ('/api/v1/offers/compare','/api/v1/smart-squeeze'):
                try:return self.send(200,(compare_offers if self.path.endswith('/compare') else smart_squeeze)(RESULTS,data))
                except SavingsError as e:return self.send(409,{'error':e.code,'message':str(e)})
            if self.path=='/api/v1/savings':
                try:return self.send(200,calculate_savings(RESULTS,data))
                except SavingsError as e:return self.send(409,{'error':e.code,'message':str(e)})
            if self.path=='/api/v1/compare':
                z,qs,store,flag=validate(data)
                mode=data.get('mode','catalog');providers=data.get('providers',list(COMPARISON_PROVIDERS))
                if mode not in ('catalog','live','auto','cache_only','refresh') or not isinstance(providers,list) or not providers or len(providers)>4 or any(not isinstance(p,str) for p in providers):raise ValueError('Invalid comparison options.')
                if any(p in RETIRED_PROVIDERS for p in providers):return self.send(410,{'error':'provider_removed','message':'MealMe and its Satsuma/Kroger/Square adapters have been removed. No provider request was sent. Use /api/v1/provider-tests/compare for Xbyte, Northfork, and Actowiz testing.'})
                if any(p not in COMPARISON_PROVIDERS for p in providers):raise ValueError('Invalid comparison options.')
                if mode not in ('catalog','cache_only'):
                    return self.send(410, {'error':'provider_removed',
                        'message':'Live legacy comparison is disabled. Use POST /api/v1/search for X-Byte or Northfork product search.'})
                return self.send(200,COMPARISON.compare(z,qs,store,flag,mode,list(dict.fromkeys(providers))))
            if self.path=='/api/v1/cache/invalidate':
                retailer=data.get('retailer');z=data.get('zip')
                if not isinstance(retailer,str) or not (retailer=='*' or re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}',retailer)) or (z is not None and (not isinstance(z,str) or not re.fullmatch(r'\d{5}',z))): raise ValueError('Supply a retailer slug or *, and optional five-digit zip.')
                group=(retailer,z)
                if now-INVALIDATIONS.get(group,0)<60:return self.send(429,{'error':'rate_limited','message':'Store invalidation is limited to once per minute.'})
                INVALIDATIONS[group]=now
                removed=CACHE.invalidate(retailer,z)
                CATALOG.invalidate(retailer,z)
                expired=0
                for sid,result in list(RESULTS.items()):
                    payload=result['payload']
                    if (z is None or payload['location']['requested_zip']==z) and (retailer=='*' or any(p.get('retailer')==retailer for p in payload['items'])):
                        RESULTS.pop(sid,None);expired+=1
                return self.send(200,{'invalidated_searches':removed,'expired_price_sets':expired,'retailer':retailer,'zip':z,'message':'Next matching search will fetch fresh provider results.'})
            if self.path=='/api/v1/cart':
                lines=data.get('lines',[])
                if not isinstance(lines,list) or len(lines)>60: raise ValueError('Cart supports up to 60 lines.')
                selected=[]; seen=set()
                for line in lines:
                    if not isinstance(line,dict): raise ValueError('Invalid cart line.')
                    sid=line.get('search_id'); item_id=line.get('item_id'); qty=line.get('quantity')
                    if not isinstance(sid,str) or not isinstance(item_id,str) or type(qty) is not int or not 1<=qty<=99: raise ValueError('Invalid product or quantity.')
                    key=(sid,item_id)
                    if key in seen: raise ValueError('Duplicate cart line.')
                    seen.add(key)
                    result=RESULTS.get(sid)
                    if not result or time.time()>=result.get('expires',result['created']+300): return self.send(409,{'error':'price_expired','message':'One or more product searches expired. Refresh the affected search before validating the cart.'})
                    item=next((i for i in result['payload']['items'] if i['id']==item_id),None)
                    if not item: raise ValueError('Unknown item.')
                    selected.append({**item,'search_id':sid,'quantity':qty,'line_total':float((Decimal(str(item['price']))*qty).quantize(Decimal('0.01'))),'location_verified':result['payload']['location']['verified']})
                contexts={RESULTS.get(i['search_id'])['payload'].get('location',{}).get('context_id') or 'zip:'+str(RESULTS.get(i['search_id'])['payload'].get('location',{}).get('requested_zip')) for i in selected}
                if len(contexts)>1:return self.send(409,{'error':'mixed_location_context','message':'Keep cart offers in one location context. Refresh the affected searches.'})
                if INGESTOR:
                    for item in selected:
                        location=RESULTS.get(item['search_id'])['payload'].get('location',{})
                        request=RESULTS.get(item['search_id']).get('request_location',{})
                        if PLANNER:PLANNER.promote(location,[item])
                        if location.get('requested_zip') and item.get('query') and not request.get('address') and not request.get('coordinates') and not request.get('selected_store_id'):INGESTOR.observe(location['requested_zip'],[item['query']],item.get('retailer',''))
                return self.send(200,{'items':selected,'item_count':sum(i['quantity'] for i in selected),'subtotal':float(sum((Decimal(str(i['line_total'])) for i in selected),Decimal('0')).quantize(Decimal('0.01'))),'currency':'USD','cart_updated':False,'provider_cart_updated':False,'location_verified':all(i['location_verified'] for i in selected) if selected else False,'message':'Local app cart validated. Taxes, fees, and provider cart are not included.'})
            if self.path=='/api/v1/select':
                result=RESULTS.get(data.get('search_id',''))
                if not result or time.time()>=result.get('expires',result['created']+300): return self.send(404,{'error':'search_expired','message':'Search again; results expire after five minutes.'})
                ids=data.get('item_ids',[])
                if not isinstance(ids,list) or not ids or len(ids)>60 or any(not isinstance(i,str) for i in ids): raise ValueError('item_ids must be a nonempty array of IDs.')
                products={p['id']:p for p in result['payload']['items']}
                if any(i not in products for i in ids): raise ValueError('Unknown product ID for this search.')
                selected=[products[i] for i in dict.fromkeys(ids)]
                if PLANNER:PLANNER.promote(result['payload']['location'],selected)
                return self.send(200,{'selection_id':str(uuid.uuid4()),'items':selected,'subtotal':float(sum((Decimal(str(p['price'])) for p in selected),Decimal('0')).quantize(Decimal('0.01'))),'currency':'USD','cart_updated':False,'location':result['payload']['location'],'message':'Selection only. Provider cart is unchanged.'})
            if self.path!='/api/v1/search': return self.send(404,{'error':'not_found'})
            if 'providers' in data:return self.send(422,{'error':'invalid_request','message':'Use /api/v1/compare to select providers.'})
            z,qs,store,flag=validate(data)
            selected_store_id=data.get('selected_store_id')
            self.log_context.update(zip=z,queries=qs,query_count=len(qs),
                                    selected_store_id=selected_store_id,retailer=store,
                                    provider=selected_store_id.split(':',1)[0],mode=data.get('mode','auto'))
            if len(RATE)>1000: RATE.clear()
            client=hashlib.sha256(self.client_address[0].encode()).hexdigest()
            RATE[client]=[t for t in RATE.get(client,[]) if now-t<60]
            mode=data.get('mode','auto')
            def before_live():
                if len(RATE[client])>=3:raise ConnectorError('rate_limited','Limit: three live searches per minute.')
                RATE[client].append(now)
            try:
                parts,hits,fetched,missing=SEARCH.resolve(z,qs,store,flag,mode,before_live)
                if not parts:
                    if mode!='cache_only':raise ConnectorError('no_results','No priced products were returned.')
                    return self.send(200,{'status':'cache_miss','items':[],'missing_queries':missing,'location':{'requested_zip':z,'verified':False},'cache':{'hit':False,'age_seconds':0,'expires_in':0,'sources':[]}})
                payload,meta=merge_parts(parts,hits,fetched)
                if missing:meta.update(hit=False,partial_hit=True)
                sid=str(uuid.uuid4());payload.update(search_id=sid,status='partial' if missing or not payload.get('coverage_complete', True) else 'ok',missing_queries=missing,cache=meta,expires_in=meta['expires_in'],cart_updated=False)
                RESULTS[sid]={'created':time.time(),'expires':time.time()+meta['expires_in'],'payload':payload,'request_location':current_location(z)}
                return self.send(200,payload)
            except ConnectorError as e:
                # A selected-store X-Byte or Northfork failure is surfaced as-is.
                emit('search_failed',**self.log_context,status=e.status,error_code=e.status)
                code=429 if e.status in ('busy','rate_limited') else 422 if e.status in ('location_required','location_unsupported') else 409 if e.status=='cancelled' else 502
                return self.send(code,{'status':e.status,'error':e.status,'message':e.message,'items':[],'location':{'requested_zip':z,'verified':False}})
            except deadline.DeadlineExceeded:
                emit('search_failed',**self.log_context,status='provider_timeout',error_code='provider_timeout')
                return self.send(502,{'status':'provider_timeout','error':'provider_timeout','message':'Search reached the request time limit.','items':[],'location':{'requested_zip':z,'verified':False}})
            except Exception as e:
                emit('search_failed',**self.log_context,status='connector_error',error_type=type(e).__name__)
                return self.send(502,{'status':'connector_error','message':'The selected grocery provider failed. No product results were substituted.','items':[]})
        except cancellation.CancelledError:return self.send(409,{'status':'cancelled','message':'Search cancelled.'})
        except deadline.DeadlineExceeded:return self.send(502,{'status':'provider_timeout','error':'provider_timeout','message':'Request reached its time limit.'})
        except (ValueError,TypeError): return self.send(422,{'error':'invalid_request','message':f'Use a five-digit zip and 1–{MAX_SEARCH_QUERIES} food queries. See /openapi.json.'})

if __name__=='__main__':
    if os.getenv('INGEST_ENABLED','false').lower()=='true':
        INGESTOR=Ingestor(CATALOG,CACHE,LOCK,search_live,zip_code=os.getenv('INGEST_ZIP','63129'),retailer=os.getenv('INGEST_RETAILER','schnucks'))
        INGESTOR.start()
    server=ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','3000'))),Handler)
    import signal
    def stop_service(*args):
        if INGESTOR:INGESTOR.stop.set()
        JOBS.stop()
        threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,stop_service)
    try:server.serve_forever()
    finally:server.server_close()
