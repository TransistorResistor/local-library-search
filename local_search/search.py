"""Shared lexical and optional ranked search sessions."""
import copy
import json
import math
import time

from .query import normalise_search


class SearchSession:
    def __init__(self,library,reranker=None,question=None,cancel_event=None,on_event=None):
        self.library=library;self.reranker=reranker;self.question=question
        self.cancel_event=cancel_event;self.on_event=on_event;self.pools={};self.trace=[]
        self.fts_seconds=0;self.rerank_seconds=0
        self.generation = None
        self.semantic_enabled = True

    def lexical(self,args):
        started=time.perf_counter()
        try:return self.library.search(**args)
        finally:self.fts_seconds+=time.perf_counter()-started

    @property
    def ranked(self):
        return self.reranker is not None and self.reranker.config.enabled

    def resolve(self, options):
        args = normalise_search(options)
        args.setdefault('offset', 0)
        if self.ranked:
            args.setdefault('search_scope', 'shortlist')
            args.setdefault('relevance_query', self.question)
        shortlist = self.ranked and args['search_scope'] != 'exhaustive' and args['sort'] != 'newest'
        args.setdefault('limit', self.reranker.config.top_k if shortlist else 5)
        return args

    def search(self, *, prime=False, **options):
        args = self.resolve(options)
        db = self.library.db
        generation = db.total_changes, db.execute('PRAGMA data_version').fetchone()[0]
        if self.generation is not None and generation != self.generation:
            self.pools.clear()
            if args['offset']:
                raise ValueError('Library changed. Run the search again to get a fresh first page.')
        self.generation = generation
        before = self.fts_seconds, self.rerank_seconds
        if prime and args['offset'] and self.ranked:
            self._ranked_search(**dict(args, offset=0))
        if self.ranked:
            result = self._ranked_search(**args)
        else:
            args.pop('search_scope', None)
            args.pop('relevance_query', None)
            result = self.lexical(args)
        result.setdefault('match_scope', 'all_matches')
        result.setdefault('timings', {}).update(
            fts_seconds=self.fts_seconds-before[0], rerank_seconds=self.rerank_seconds-before[1])
        info = result.get('rerank', {'applied': False, 'reason': 'disabled'})
        result['search_diagnostics'] = {
            'request': args, 'library_generation': generation,
            'scope': result['match_scope'], 'reranker': info,
            'candidate_count': result.get('candidate_count'),
            'returned': len(result['results']), 'next_offset': result.get('next_offset'),
            'locations': [[location.get(k) for k in ('source_id','doc_id','page','start_char','end_char')]
                          for hit in result['results'] for location in hit.get('locations', [])],
        }
        if self.ranked and self.trace:
            args_for_pool = {k:v for k,v in args.items() if k not in ('limit','offset','search_scope','relevance_query')}
            if result['match_scope'] == 'candidate_pool':
                binding = json.dumps([args_for_pool, args['relevance_query']], sort_keys=True, ensure_ascii=False)
                pool = self.pools.get(binding)
                if pool:
                    result['search_diagnostics']['candidate_ids'] = [hit['passage_id'] for hit in pool['results']]
        return result

    def _ranked_search(self, **args):
        scope=args.pop('search_scope','shortlist');relevance=args.pop('relevance_query',self.question)
        if scope not in ('shortlist','exhaustive'):raise ValueError('search_scope must be shortlist or exhaustive')
        if not isinstance(relevance,str) or not relevance.strip() or len(relevance)>8000:raise ValueError('relevance_query must be nonempty text of at most 8000 characters')
        if scope=='exhaustive' or args.get('sort')=='newest':
            result=self.lexical(args);result['rerank']={'applied':False,'reason':'exhaustive_or_newest_bypass'};return result
        limit=min(self.reranker.config.top_k,max(1,min(20,int(args.pop('limit',self.reranker.config.top_k)))))
        offset=max(0,int(args.pop('offset',0)))
        binding=json.dumps([args,relevance],sort_keys=True,ensure_ascii=False)
        if offset and binding not in self.pools:raise ValueError('Shortlist expired or not yet created. Restart at offset 0, or use search_scope exhaustive.')
        started=time.perf_counter();before_fts=self.fts_seconds
        try:
            if binding not in self.pools:
                candidates=[];next_offset=0;first=None
                while len(candidates)<self.reranker.config.candidates:
                    if self.cancel_event is not None and self.cancel_event.is_set():raise ValueError('Search cancelled')
                    page_args=dict(args,limit=min(20,self.reranker.config.candidates-len(candidates)),offset=next_offset)
                    if first is not None:page_args['exact_count']=False
                    page=self.lexical(page_args)
                    if first is None:first=page
                    candidates.extend(page['results']);next_offset=page['next_offset']
                    if next_offset is None:break
                baseline = [hit['passage_id'] for hit in candidates]
                budget = self.reranker.config.candidates
                reserve = min(12, max(1, budget // 4)) if budget > 1 or not candidates else 0
                expanded = self.library.heading_candidates(
                    limit=reserve, exclude=baseline, **args) if reserve else []
                semantic=[];semantic_error=None
                config=getattr(self.library,'embedding_config',None)
                if config and self.semantic_enabled and reserve:
                    from .embeddings import candidates as semantic_candidates
                    from .query import supports_heading_expansion
                    if supports_heading_expansion(args['query']):
                        try:
                            semantic=semantic_candidates(self.library,relevance,min(reserve,budget-len(expanded)),
                                baseline+[hit['passage_id'] for hit in expanded],config=config,**args)
                        except (OSError, ValueError, KeyError, TypeError) as error:
                            semantic_error=str(error)[:300]
                candidates = [dict(hit,matched_via='keyword') for hit in candidates[:budget-len(expanded)-len(semantic)]] + expanded + semantic
                scored={};reason='no_candidates'
                if candidates:
                    if self.on_event:self.on_event({'type':'phase','text':f'Reranking {len(candidates)} passages on {self.reranker.config.device}'})
                    # Supply heading context to the scorer while returning verbatim passage evidence.
                    pairs = []
                    for hit in candidates:
                        text = hit['text']
                        if hit.get('matched_via') == 'heading':
                            text = hit['matched_heading'] + '\n\n' + text
                        pairs.append((relevance, text))
                    try:scored=self.reranker.score(pairs,self.cancel_event)
                    except Exception as error:scored={'error':'scoring_failure','detail':str(error)[:300]}
                    if not isinstance(scored,dict):scored={'error':'invalid_response'}
                    scores=scored.get('scores',[]);counts=scored.get('pair_tokens',[])
                    reason=scored.get('error')
                    if not reason and (len(scores)!=len(candidates) or any(type(s) not in (int,float) or not math.isfinite(s) for s in scores)):reason='invalid_scores'
                    if not reason and (scored.get('device')!=self.reranker.config.device or scored.get('gpu_initialized') is not (self.reranker.config.device!='cpu')):reason='device_unverified'
                    if not reason and (len(counts)!=len(candidates) or any(type(n) is not int or not 0<n<=self.reranker.config.max_pair_tokens for n in counts)):reason='pair_token_budget'
                    if not reason:
                        candidates=[dict(hit,rerank_score=scores[i]) for i,hit in sorted(enumerate(candidates),key=lambda pair:(-scores[pair[0]],pair[0]))]
                info={'applied':reason is None,'reason':reason,'device':self.reranker.config.device,'candidate_limit':self.reranker.config.candidates,'heading_candidates':len(expanded),'semantic_candidates':len(semantic),'semantic_error':semantic_error,
                      'relevance_query':relevance,'seconds':scored.get('seconds',0),'load_seconds':scored.get('load_seconds',0),'detail':scored.get('detail')}
                if self.on_event and reason and candidates:self.on_event({'type':'phase','text':'Reranker fallback to lexical order: '+reason})
                if len(self.pools)>=8:self.pools.pop(next(iter(self.pools)))
                self.pools[binding]={'base':first,'results':candidates,'info':info,'lexical_has_more':next_offset is not None or len(baseline)+len(expanded)+len(semantic)>budget}
                self.trace.append({'query':args.get('query'),'baseline_ids':baseline,'semantic_ids':[h['passage_id'] for h in semantic],'heading_ids':[h['passage_id'] for h in expanded],'ranked_ids':[h['passage_id'] for h in candidates],
                                   'rerank':info,'scoring':scored})
            pool=self.pools[binding];hits=copy.deepcopy(pool['results'][offset:offset+limit]);end=offset+len(hits)
            return {**{k:v for k,v in pool['base'].items() if k not in ('results','next_offset','timings')},
                    'results':hits,'next_offset':end if hits and end<len(pool['results']) else None,
                    'match_scope':'candidate_pool','candidate_count':len(pool['results']),'lexical_has_more':pool['lexical_has_more'],
                    'rerank':dict(pool['info'])}
        finally:self.rerank_seconds+=max(0,time.perf_counter()-started-(self.fts_seconds-before_fts))
