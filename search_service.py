"""Shared exact-snapshot resolution for foreground, comparison and ingestion."""
import time
import threading
from contextlib import nullcontext
import deadline
from connector import ConnectorError
from telemetry import emit
from provider_session import request_context_id
from location_context import current_location
from provider_registry import source_provider

def merge_parts(parts,hit_queries,fetched_queries):
    payloads=[p for p,m in parts];metas=[m for p,m in parts]
    products={i['id']:{**i,'source_provider':source_provider(i)} for p in payloads for i in p['items']}
    observed={p['location'].get('observed_zip') for p in payloads}
    location=dict(payloads[0]['location']);location['verified']=all(p['location'].get('verified',False) for p in payloads)
    location['observed_zip']=next(iter(observed)) if len(observed)==1 else None
    retailers={r['id']:dict(r) for p in payloads for r in p.get('retailers',[])}
    for r in retailers.values():r['products_returned']=sum(i.get('retailer')==r['id'] for i in products.values())
    meta={'hit':not fetched_queries,'partial_hit':bool(hit_queries and fetched_queries),'hit_queries':hit_queries,'fetched_queries':fetched_queries,'age_seconds':max(m['age_seconds'] for m in metas),'expires_in':min(m['expires_in'] for m in metas),'ttl_seconds':300,'sources':sorted({m.get('source','memory_cache' if m.get('hit') else 'live') for m in metas})}
    selection = {'selected_store': payloads[0]['selected_store']} if payloads[0].get('selected_store') else {}
    return {**selection,'items':list(products.values()),'source_providers':sorted({i['source_provider'] for i in products.values()}),'location':location,'warnings':list(dict.fromkeys(w for p in payloads for w in p.get('warnings',[]))),'retrieved_at':min(p.get('retrieved_at','') for p in payloads),'retailers':list(retailers.values()),'diagnostics':[d for p in payloads for d in p.get('diagnostics',[])], 'coverage_complete':all(p.get('coverage_complete',True) for p in payloads),'partial_errors':[e for p in payloads for e in p.get('partial_errors',[])]},meta

class SearchService:
    _lanes = tuple(threading.Lock() for _ in range(64))
    def __init__(self,catalog,cache,lock,fetch,provider='instacart'):
        self.catalog,self.cache,self.lock,self.fetch,self.provider=catalog,cache,lock,fetch,provider
    def resolve(self,z,queries,store,allow,mode='auto',before_live=None,locked=False):
        entries={};hits=[];missing=[];fetched=[];failure=None
        coalesce=self.cache.independent
        initial={q:self.cache.get(self.cache.key(z,[q],store,allow)) for q in queries} if mode=='refresh' and coalesce else {}
        def compatible(payload):
            ctx=payload.get('location',{}).get('context_id')
            if self.provider == 'selected_store':
                if ctx and ctx != request_context_id(current_location(z)):
                    return False
                selected_store_id = current_location(z).get('selected_store_id')
                items = payload.get('items', [])
                if not items:
                    # A valid selected-store search may return no matching rows.
                    # Validate the provider and server-resolved store context
                    # rather than treating an empty result as context drift.
                    selected_store = payload.get('selected_store')
                    return bool(
                        payload.get('source_provider') in ('xbyte', 'northfork')
                        and isinstance(selected_store, dict)
                        and selected_store.get('selection_id') == selected_store_id
                    )
                # Old browser/FoodSpark snapshots cannot be presented as current
                # selected-store offers, even if they share the old cache namespace.
                return all(
                    item.get('source_provider') in ('xbyte', 'northfork')
                    and item.get('source') != 'foodspark'
                    and item.get('selected_store_id') == selected_store_id
                    for item in items
                )
            return self.provider!='instacart' or not ctx or ctx==request_context_id(current_location(z))
        def finish():
            parts=[];covered=set()
            for q in queries:
                if q not in entries:continue
                entry=entries[q] if entries[q][0].get('error') else self.cache.get(self.cache.key(z,[q],store,allow))
                if not entry or not compatible(entry[0]):continue
                payload,meta=entry
                if self.provider=='instacart':
                    loc=payload.get('location',{})
                    local=bool(loc.get('verified') and loc.get('observed_zip')==z and loc.get('context_id')==request_context_id(current_location(z)))
                    payload={**payload,'items':[{**i,'price_fresh':meta['expires_in']>0,'price_expires_in':meta['expires_in'],
                        'age_seconds':meta['age_seconds'],'requested_zip':z,'observed_zip':loc.get('observed_zip'),
                        'location_verified':local,'context_id':loc.get('context_id'),
                        'local_offer_eligible':bool(local and meta['expires_in']>0 and i.get('price_basis_verified')),
                        'discovery_only':not bool(local and meta['expires_in']>0 and i.get('price_basis_verified'))} for i in payload['items']]}
                meta={**meta,'source':entries[q][1].get('source',meta.get('source','live'))}
                if failure:payload={**payload,'partial_errors':[failure],'warnings':payload.get('warnings',[])+[failure['message']]}
                parts.append((payload,meta))
                planner=getattr(self.cache,'refresh_planner',None)
                if planner and not locked and mode not in ('cache_only','catalog') and not payload.get('error'):
                    planner.observe(z,q,store,allow,meta)
                if payload['items']:covered.add(q)
            return parts,[q for q in hits if q in covered],[q for q in fetched if q in covered],[q for q in queries if q not in covered]
        for q in queries:
            deadline.check();entry=None if mode=='refresh' else self.cache.get(self.cache.key(z,[q],store,allow))
            if entry and compatible(entry[0]):entries[q]=entry;hits.append(q)
            else:missing.append(q)
        if not missing or mode=='cache_only':return finish()
        if before_live and not coalesce:before_live()
        selection = current_location(z).get('selected_store_id') or ''
        independent = (not locked and self.provider == 'selected_store'
                       and selection.startswith('xbyte:schnucks:')
                       and hasattr(self.lock, 'foreground_api'))
        lane = self.lock
        if independent:
            # Coalesce equivalent searches without blocking an unrelated cart.
            key = (z, selection, tuple(sorted(q.casefold() for q in queries)))
            lane = self._lanes[hash(key) % len(self._lanes)]
        acquired=False
        if not locked:
            started=time.monotonic()
            queue_budget=65 if coalesce and mode=='refresh' else 15
            if not lane.acquire(timeout=deadline.bounded_seconds(queue_budget)):raise ConnectorError('busy','Provider is occupied. Retry shortly.')
            # This lock is shared by browser and FoodSpark fetches. Its provider
            # namespace is a cache key, not evidence of the selected transport.
            acquired=True;emit('search_queue',duration_ms=round((time.monotonic()-started)*1000))
        try:
            for q in list(missing):
                if mode=='refresh' and not coalesce:continue
                entry=self.cache.get(self.cache.key(z,[q],store,allow))
                old=initial.get(q)
                changed=entry and entry[1].get('snapshot_id') and (not old or entry[1]['snapshot_id']!=old[1].get('snapshot_id'))
                if entry and compatible(entry[0]) and (mode!='refresh' or changed):entries[q]=entry;hits.append(q);missing.remove(q)
            if missing:
                if before_live and coalesce:before_live()
                fence=self.cache.fence(z)
                try:
                    with self.lock.foreground_api() if independent else nullcontext():
                        payload=self.fetch(z,list(missing),store,allow)
                except (ConnectorError,deadline.DeadlineExceeded) as error:
                    if not entries:raise
                    failure={'code':getattr(error,'status','provider_timeout'),'message':getattr(error,'message',str(error))}
                    return finish()
                payload.setdefault('retrieved_at',time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()))
                if not compatible(payload):raise ConnectorError('provider_context_changed','Provider session/context changed during search. Retry with the current context.')
                for q in missing:
                    normalized=' '.join(q.casefold().split())
                    subset={**payload,'items':[i for i in payload['items'] if len(missing)==1 or ' '.join(i.get('query','').casefold().split())==normalized]}
                    if not subset['items'] and not payload.get('error'):continue
                    meta={'hit':False,'source':'live','age_seconds':0,'expires_in':0,'ttl_seconds':300} if payload.get('error') else self.cache.put(self.cache.key(z,[q],store,allow),subset,expected_fence=fence)
                    if not payload.get('error'):
                        kwargs={'cache_fence':(self.cache.namespace,z,fence)} if fence is not None else {}
                        self.catalog.ingest(z,q,subset,meta['expires_in'],**kwargs)
                    entries[q]=(subset,meta);fetched.append(q)
            return finish()
        finally:
            if acquired:lane.release()
