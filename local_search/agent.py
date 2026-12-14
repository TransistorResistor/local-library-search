"""Small JSON tool loop; source excerpts persist as bounded notes across checkpoints."""
import json
import time
from .model import parse_action
from .prompts import load_prompt
import hashlib
import copy
from datetime import datetime, timezone
from .policy import MODES,GUIDANCE as COMPLETION_GUIDANCE,coverage_update,source_ids,RetrievalProgress
from .query import normalise_search
from .retrieval_history import RetrievalHistory
from .evidence import compact,leaves



MAX_AGENT_QUERY_CHARS = 2048


def bounded_query(value):
    if isinstance(value, str) and len(value) > MAX_AGENT_QUERY_CHARS:
        raise ValueError(f"Tool queries may contain at most {MAX_AGENT_QUERY_CHARS} characters. Shorten the query.")


def agent_search_args(args):
    bounded_query(args.get('query'))
    bounded_query(args.get('relevance_query'))
    normalised = normalise_search(dict(args, exact_count=args.get('exact_count', False)))
    bounded_query(normalised['query'])
    return normalised


def packed(value):return json.dumps(value,ensure_ascii=False,separators=(',',':'))


def ask(library,model,question,max_rounds=None,note_tokens=6000,on_event=None,prompts_file=None,reranker=None,effort='legacy',steering=None,conversation_history=None,prior_evidence=None,first_turn_json=False,repair_invalid_json=True,tool_output_tokens=None):
    if type(first_turn_json) is not bool or type(repair_invalid_json) is not bool:raise ValueError("JSON options must be boolean")
    history=[]
    for item in (conversation_history or [])[-40:]:
        if not isinstance(item,dict) or item.get('role') not in ('user','assistant') or not isinstance(item.get('content'),str):raise ValueError('Conversation history must contain user/assistant text messages')
        history.append({'role':item['role'],'content':item['content'][:8000]})
    if type(note_tokens) is not int or not 64<=note_tokens<=32768:
        raise ValueError('Notebook budget must be 64..32768 tokens')
    if not isinstance(effort,str) or effort not in MODES:raise ValueError('effort must be legacy, quick, balanced or thorough')
    max_rounds=MODES[effort] if max_rounds is None else max_rounds
    if type(max_rounds) is not int or not 1<=max_rounds<=100:raise ValueError('max_rounds must be 1..100')
    started=time.perf_counter()
    stages={'model_seconds':0.0,'fts_search_seconds':0.0,'catalog_seconds':0.0,'context_seconds':0.0,'document_seconds':0.0,'notes_seconds':0.0,'other_tools_seconds':0.0}
    system_prompt=load_prompt('search.system',prompts_file)
    current_date=datetime.now(timezone.utc).date().isoformat()
    system_prompt+='\nCurrent date (UTC): '+current_date+'. Interpret relative dates against this date unless the user specifies another reference date. For recently published documents use published_at, not added_at or modified_at. Unknown publication dates do not establish recency. If recently is ambiguous, state the date range you use or ask the user when it materially affects the answer.'
    if history:system_prompt+='\nEarlier messages provide conversational context only, not verified source evidence. Resolve follow-up references using that context, but use retrieved or revalidated source evidence for factual citations. Earlier answers can be incomplete or outdated. Older conversation may have been omitted to fit the context.'
    if prior_evidence:system_prompt+='\nprevious_turn tool results are retained source excerpts, revalidated against the current library. You may use and cite them directly while visible; retrieve additional evidence for new needs. Revalidation means those excerpts are unchanged; it does not establish that no newer contradictory documents exist. They are a bounded selection, not the full previous document or an exhaustive update check.'
    if steering is not None:system_prompt+='\nThe user_steering list contains later instructions from the user for this question, in order. Apply them alongside the original question; later corrections take precedence. They persist through checkpoints. Reassess coverage after a correction and keep using retrieved evidence.'
    if effort!='legacy':system_prompt+='\n'+COMPLETION_GUIDANCE+'\nEffort: '+effort+'. '+{'quick':'Be direct and finish promptly once material needs are addressed.','balanced':'Resolve material ambiguity with targeted checks.','thorough':'Broaden coverage and check revisions, conflicts and independent sources where warranted.'}[effort]
    searcher=None
    if reranker is not None and reranker.config.enabled:
        from .rerank import QuestionSearch,GUIDANCE
        previous_question=next((item['content'] for item in reversed(history) if item['role']=='user'),'')
        relevance=(previous_question+'\nCurrent question: '+question)[-8000:] if previous_question else question
        searcher=QuestionSearch(library,reranker,relevance,getattr(model,'cancel_event',None),on_event)
        system_prompt+='\n\n'+GUIDANCE
    owned=not library.db.in_transaction
    if owned:library.db.execute('BEGIN')
    try:
        from .conversation_evidence import restore,snapshot
        carried,dropped=restore(library,prior_evidence)
        result=_ask(library,model,question,max_rounds,note_tokens,on_event,system_prompt,stages,searcher,effort,steering,history,carried,first_turn_json,repair_invalid_json,tool_output_tokens)
        result['conversation_evidence']=snapshot(library,result.pop('_carry_results',[]))
        result['previous_evidence']={'revalidated':len(carried),'dropped':dropped}
        if hasattr(model,'diagnostics'):result['model_diagnostics']=model.diagnostics()
        if searcher is not None:
            result['reranking']=searcher.trace
            from dataclasses import asdict
            result['reranker_settings']=asdict(reranker.config)
            # Split search-tool wall time into lexical SQL and reranking/shortlist work.
            stages['rerank_seconds']=min(stages['fts_search_seconds'],searcher.rerank_seconds)
            stages['fts_search_seconds']-=stages['rerank_seconds']
        result['prompt']={'section':'search.system','sha256':hashlib.sha256(system_prompt.encode('utf-8')).hexdigest(),'current_date':current_date,'date_timezone':'UTC'}
        ids=result.get('citations',[])
        result['sources']=[]
        for ident in dict.fromkeys(ids):
            row=library.db.execute('SELECT id,doc_id,title,locator,collection,added_at,modified_at,published_at FROM sources WHERE id=?',(ident,)).fetchone()
            if row:
                pages=set()
                for entry in [{'result':item} for item in carried]+result['trace']:
                    for evidence in leaves(entry.get('result',{})):
                        for hit in evidence.get('results',[]) if isinstance(evidence,dict) else []:
                            if isinstance(hit,dict):
                                pages.update(loc['page'] for loc in hit.get('locations',[]) if loc.get('source_id')==ident and type(loc.get('page')) is int)
                        if isinstance(evidence,dict) and type(evidence.get('page')) is int and any(s.get('id')==ident for s in evidence.get('sources',[])):
                            pages.add(evidence['page'])
                result['sources'].append(dict(row,page=next(iter(pages)) if len(pages)==1 else None,known_pages=sorted(pages)))
    finally:
        if steering is not None:steering.snapshot(close=True)
        if owned:library.db.rollback()
    total=time.perf_counter()-started
    stages['agent_processing_seconds']=max(0,total-sum(stages.values()))
    result['timings']={'total_seconds':total,'model_rounds':len(result['context_checks']),**stages}
    return result


def _ask(library,model,question,max_rounds,note_tokens,on_event,system_prompt,stages,searcher,effort,steering=None,history=None,carried=None,first_turn_json=False,repair_invalid_json=True,tool_output_tokens=None):
    conversation=list(history or []);history_trimmed=0;base_relevance=searcher.question if searcher else question
    recent=[];notes={};seen={};exposed=set();serial=0;trace=[];checks=[];evictions=0
    force_synthesis=False
    coverage=[];retrieval=RetrievalProgress();policy_events=[];finalising=False;instructions=[];steering_retry=False
    visible=set();prior_pool={};repairs=0
    note_cache={};compact_cache={}
    call_history = RetrievalHistory()
    from .action_format import action_schema,constrained,parse_format,repair_messages
    for result in carried or []:
        serial+=1;seen[serial]=result;prior_pool[serial]=result;entry={'evidence_id':serial,'tool':'previous_turn','result':result};trace.append(dict(entry,round=0,status='revalidated'))
    def notebook(saved=None):
        saved=notes if saved is None else saved
        key=tuple(sorted(saved))
        if key not in note_cache:
            if len(note_cache)>100:note_cache.clear()
            text = packed({i:compact(v) for i,v in saved.items()})
            if not saved:
                note_cache[key] = 0
            elif hasattr(model, 'count_text'):
                note_cache[key] = model.count_text(text)
            else:
                note_cache[key] = len(model.llm.tokenize(text.encode('utf-8'), add_bos=False))
        used=note_cache[key]
        return {'used_tokens':used,'limit_tokens':note_tokens,'remaining_tokens':max(0,note_tokens-used),'items':len(saved)}
    def finish(**result):
        if steering is not None:
            items=steering.snapshot(close=True);result['steering']=items
            result['steering_extra_rounds']=max(0,len(checks)-max_rounds)
            if any(i['applied_round'] is None for i in items) and result['status']!='cancelled':
                result.update(status='steering_pending',stop_reason='steering_budget_exhausted',answer=None)
        result.setdefault('stop_reason',result['status'])
        retained=[];identities=set()
        if result['status'] in ('answered','answered_with_gaps'):
            from .conversation_evidence import fragments
            for fragment in fragments([seen[i] for i in sorted(visible,reverse=True)],result.get('citations',[])):
                identity=packed(fragment)
                if identity in identities:continue
                if model.count([{'role':'user','content':packed(retained+[fragment])}])>min(4000,model.context//4):continue
                retained.append(fragment);identities.add(identity)
                if len(retained)>=8:break
        result['json_options']={'first_turn_json':first_turn_json,'repair_invalid_json':repair_invalid_json,'repair_calls':repairs}
        result['_carry_results']=retained
        return dict(result,notebook=notebook(),effort=effort,response_budget=max_rounds,coverage=coverage,policy_events=policy_events,conversation_messages_omitted=history_trimmed)
    def messages(saved=None,history=None,checklist=None):
        saved=notes if saved is None else saved
        history=recent if history is None else history
        checklist=coverage if checklist is None else checklist
        # Evidence is ordered by immutable ID, before mutable control state.
        # Pinning existing evidence never copies or moves its prompt text.
        entries={entry['evidence_id']:entry for entry in history}
        for ident,value in {**prior_pool,**saved}.items():
            entries.setdefault(ident,{'evidence_id':ident,'tool':'retained','result':value})
        pinned={i:seen[i] for item in checklist for i in item['evidence_ids']} if effort!='legacy' else {}
        for ident,value in pinned.items():entries.setdefault(ident,{'evidence_id':ident,'tool':'retained','result':value})
        views=[]
        for ident,entry in sorted(entries.items()):
            if ident not in compact_cache:compact_cache[ident]={'evidence_id':ident,'result':compact(entry['result'])}
            views.append(compact_cache[ident])
        allowed=set()
        for entry in entries.values():allowed.update(source_ids(entry['result']))
        payload={'recent_results':views,'saved_evidence':sorted(saved),'notebook':notebook(saved),'evicted_results':evictions,
                 'allowed_citation_ids':sorted(allowed)}
        if prior_pool:payload['previous_turn_evidence']=sorted(prior_pool)
        if call_history.streak >= 2:
            payload['duplicate_warning'] = 'Repeated identical calls are making no progress. Change retrieval strategy or answer.'
        if finalising:
            payload['instruction'] = 'FINALISE NOW: only answer is allowed. Use visible evidence and disclose remaining gaps.'
        if instructions:payload['user_steering']=[i['text'] for i in instructions]
        if effort!='legacy':
            payload.update(coverage=checklist,coverage_evidence=sorted(pinned),unproductive_retrievals=retrieval.stalled)
            payload['instruction']='FINALISE NOW: only answer is allowed. Use visible evidence, disclose unknowns and unresolved needs.' if finalising else 'Address the next material evidence gap, or answer if ready.'
            if retrieval.stalled>=3:payload['stall_warning']='Recent retrieval added no new excerpts. Repeated or empty results do not establish absence.'
        return [{'role':'system','content':system_prompt}]+conversation+[{'role':'user','content':question},{'role':'user','content':packed(payload)}]
    def retrieve(tool, callback, args):
        return call_history.execute(tool, callback, args, serial + 1, searcher)

    for step in range(max_rounds+(2 if steering is not None else 0)):
        if step>=max_rounds and not steering_retry:break
        steering_retry=False
        finalising=effort!='legacy' and step>=max_rounds-1
        call_history.begin_round()
        if steering is not None:
            applied=steering.apply(step+1);instructions.extend(applied)
            if applied:
                coverage=[];retrieval.stalled=0;call_history.streak=0
                if searcher is not None:searcher.question=(base_relevance+'\nUser instructions:\n'+'\n'.join(i['text'] for i in instructions))[-8000:]
                for item in applied:
                    trace.append({'round':step+1,'tool':'steering','status':'applied','instruction':item})
                    if on_event:on_event({'type':'steering','status':'applied',**item})
        if getattr(model,'cancel_event',None) is not None and model.cancel_event.is_set():
            return finish(status='cancelled',answer=None,trace=trace,context_checks=checks)
        forced_final = call_history.streak >= 3
        evidence_stall = effort != "legacy" and retrieval.stalled >= 3
        finalising = finalising or forced_final or evidence_stall or force_synthesis
        def cancelled():
            event=getattr(model,'cancel_event',None)
            return event is not None and event.is_set()

        prompt=messages();prompt_count=model.count(prompt)
        while prompt_count+model.output>model.context and conversation and not cancelled():
            removed=min(2,len(conversation));del conversation[:removed];history_trimmed+=removed;prompt=messages();prompt_count=model.count(prompt)
        while prompt_count+model.output>model.context and recent and not cancelled():
            recent.pop(0);evictions+=1;prompt=messages();prompt_count=model.count(prompt)
        protected=set(notes)|{i for item in coverage for i in item['evidence_ids']}
        while prompt_count+model.output>model.context and set(prior_pool)-protected and not cancelled():
            prior_pool.pop(next(i for i in prior_pool if i not in protected));evictions+=1;prompt=messages();prompt_count=model.count(prompt)
        if cancelled():
            return finish(status="cancelled",answer=None,trace=trace,context_checks=checks)
        if prompt_count+model.output>model.context:
            if instructions:return finish(status='incomplete_output',stop_reason='steering_context_limit',answer=None,trace=trace,context_checks=checks)
            raise ValueError('Question and saved notes exceed context; shorten question or notebook budget')
        visible=set(notes)|{entry['evidence_id'] for entry in recent}|set(prior_pool)
        if effort!='legacy':visible.update(i for item in coverage for i in item['evidence_ids'])
        exposed.update(entry['evidence_id'] for entry in recent)
        exposed.update(notes)
        exposed.update(prior_pool)
        if on_event:on_event({'type':'round','round':step+1,'thinking':False if first_turn_json and step==0 else getattr(model,'thinking',False)})
        if on_event:on_event({'type':'activity','phase':'thinking'})
        if finalising:
            policy_events.append({'round':step+1,'reason':'duplicate_stall' if forced_final else 'retrieval_stall' if evidence_stall else 'reserved_final_response'})
            if on_event:on_event({'type':'phase','text':'Finalising answer from retrieved evidence'})
        model_started=time.perf_counter()
        use_grammar=first_turn_json and step==0
        schema=action_schema() if use_grammar else None
        if finalising and use_grammar:schema={'anyOf':[item for item in schema['anyOf'] if item['properties']['action']['const']=='answer']}
        budget = {}
        if tool_output_tokens is not None and not finalising and getattr(model,'supports_output_budget',False):
            if tool_output_tokens < model.output:
                budget['max_tokens'] = tool_output_tokens
        if use_grammar:
            response=constrained(model,prompt,schema,on_event,**budget)
        else:
            response=model.complete(prompt,**budget,**({'on_event':on_event} if on_event else {}))
        stages['model_seconds']+=time.perf_counter()-model_started
        checks.append({'reserved_total':response['reserved_total'],'usage':response.get('usage',{}),'timings':response.get('timings',{}),'finish_reason':response['choices'][0].get('finish_reason'),'model_response':response['choices'][0]['text'],'thinking':False if first_turn_json and step==0 else getattr(model,'thinking',False),'kind':'first_json' if first_turn_json and step==0 else 'normal','json_schema_constrained':response.get('json_schema_constrained')})
        if getattr(model,'cancel_event',None) is not None and model.cancel_event.is_set():
            return finish(status='cancelled',answer=None,trace=trace,context_checks=checks)
        if response['choices'][0].get('finish_reason')=='length':
            trace.append({'round':step+1,'tool':'invalid','status':'rejected','submitted_action':None,'model_response':response['choices'][0]['text'],
                          'rejection':{'stage':'generation','error_type':'OutputLimit','reason':'Model response reached its output limit'},'result':{'error':'Output limit reached'}})
            if budget and step+1 < max_rounds:
                force_synthesis=True
                continue
            return finish(status='output_budget_exhausted' if effort=='legacy' else 'incomplete_output',stop_reason='output_budget_exhausted',answer=None,trace=trace,context_checks=checks)
        name='invalid';action={};submitted=None;tool_started=None;rejection=None;stage='parse';save=False
        try:
            while True:
                try:
                    action=parse_format(response['choices'][0]['text']) if repair_invalid_json and hasattr(model,'complete_json') else parse_action(response['choices'][0]['text']);break
                except ValueError as error:
                    if not repair_invalid_json or repairs>=1 or not hasattr(model,'complete_json'):raise
                    if getattr(model,'cancel_event',None) is not None and model.cancel_event.is_set():
                        return finish(status='cancelled',answer=None,trace=trace,context_checks=checks)
                    candidate=response['choices'][0]['text'];repairs+=1
                    repair={'round':step+1,'tool':'json_repair','attempt':repairs,'status':'started','model_response':candidate,'rejection':{'stage':'parse','error_type':type(error).__name__,'reason':str(error)}}
                    trace.append(repair)
                    if on_event:
                        on_event({'type':'phase','text':'Repairing JSON format'})
                        on_event({'type':'round','round':step+1,'thinking':False})
                    repair_started=time.perf_counter()
                    try:
                        response=constrained(model,repair_messages(candidate,error),action_schema(),on_event)
                    except (ValueError,TypeError,KeyError) as failure:
                        repair.update(status='rejected',error=str(failure));raise
                    finally:stages['model_seconds']+=time.perf_counter()-repair_started
                    checks.append({'reserved_total':response['reserved_total'],'usage':response.get('usage',{}),'timings':response.get('timings',{}),'finish_reason':response['choices'][0].get('finish_reason'),'model_response':response['choices'][0]['text'],'thinking':False,'kind':'json_repair','json_schema_constrained':response.get('json_schema_constrained')})
                    repair.update(status='returned',repaired_response=response['choices'][0]['text'])
                    if getattr(model,'cancel_event',None) is not None and model.cancel_event.is_set():
                        return finish(status='cancelled',answer=None,trace=trace,context_checks=checks)
                    if response['choices'][0].get('finish_reason')=='length':
                        repair['status']='rejected';raise ValueError('JSON repair reached output limit; answer remains invalid')
            submitted=dict(action)
            candidate=action.pop('action')
            if not isinstance(candidate,str):raise ValueError('action must be text')
            name=candidate
            stage='validation'
            save=action.pop('save',False)
            if type(save) is not bool or save and name not in ('search','context','document','search_many','context_many'):
                raise ValueError('save must be boolean and used only with retrieval')
            if effort!='legacy' and 'coverage' in action:
                proposed_coverage=coverage_update(action.pop('coverage'),exposed)
                for item in proposed_coverage:
                    if item['status'] in ('supported','conflicting') and any(not source_ids(seen[i]) for i in item['evidence_ids']):
                        raise ValueError('Supported/conflicting coverage references must contain retrieved source evidence, not tool errors or acknowledgements')
                if model.count([{'role':'user','content':packed(proposed_coverage)}])>min(1000,model.context//8):raise ValueError('Coverage checklist too large; shorten the needs')
                if model.count(messages(history=[],checklist=proposed_coverage))+model.output+256>model.context:raise ValueError('Checklist evidence exceeds context; reference fewer/smaller evidence items')
                coverage=proposed_coverage
                if on_event:on_event({'type':'coverage','items':coverage})
            if finalising and name!='answer':raise ValueError('Final response must be answer; no further tools are allowed')
            if name=='answer':
                citations=action.get('citations',[])
                allowed=set()
                for ident in exposed if effort=='legacy' else visible:allowed.update(source_ids(seen[ident]))
                if not isinstance(citations,list) or any(type(i) is not int or i not in allowed for i in citations):
                    raise ValueError('Invalid citations '+packed(citations)+'. Use source IDs from retrieved evidence: '+packed(sorted(allowed)[:40])+'. Do not cite evidence_id, passage_id, or reference numbers inside source text.')
                if not isinstance(action.get('answer'),str):raise ValueError('answer must be text')
                gaps=action.get('gaps',[])
                if not isinstance(gaps,list) or len(gaps)>12 or any(not isinstance(g,str) or len(g)>512 for g in gaps):raise ValueError('gaps must contain at most 12 short text entries')
                if effort!='legacy' and not finalising and (not coverage or any(item['status']=='needed' for item in coverage)):
                    raise ValueError('Provide coverage for requested parts; mark remaining needs unresolved with honest gaps before answering')
                if effort!='legacy' and any(item['status']=='supported' for item in coverage) and not citations:
                    raise ValueError('Cite the retrieved source IDs supporting the answered needs')
                incomplete=forced_final or effort!='legacy' and (not coverage or bool(gaps) or any(item['status']!='supported' for item in coverage))
                if incomplete:
                    gaps=list(dict.fromkeys(gaps+[item['need'] for item in coverage if item['status']!='supported']))
                    if not coverage:gaps.append('Requested-part coverage was not recorded; this answer may be incomplete.')
                reason='duplicate_stall' if forced_final else 'retrieval_stall' if evidence_stall else 'budget_exhausted' if finalising else 'answered_with_gaps' if incomplete else 'evidence_complete' if effort!='legacy' else 'model_answer'
                if steering is not None and not steering.finalise():
                    trace.append({'round':step+1,'tool':'answer','status':'superseded','reason':'queued_steering','submitted_action':submitted})
                    steering_retry=True
                    if on_event:on_event({'type':'phase','text':'New instruction queued; revising before completing'})
                    continue
                return finish(status='answered_with_gaps' if incomplete else 'answered',stop_reason=reason,answer=action['answer'],gaps=gaps,citations=citations,trace=trace,context_checks=checks,evicted_results=evictions,saved_notes=list(notes))
            if on_event:on_event({'type':'phase','text':'Tool: '+str(name)})
            if on_event and name in ('search','catalog'):on_event({'type':'activity','phase':'selecting'})
            tool_started=time.perf_counter()
            stage='tool'
            if name=='search':
                action=agent_search_args(action)
                result=retrieve('search', searcher.search if searcher is not None else library.search, action)
            elif name in ('search_many','context_many'):
                field='queries' if name=='search_many' else 'requests'
                requests=action.get(field)
                if set(action)!={field} or not isinstance(requests,list) or not 1<=len(requests)<=4 or any(not isinstance(item,dict) for item in requests):
                    raise ValueError(field+' must contain 1..4 argument objects')
                result={'batch':[]}
                for index,args in enumerate(requests):
                    if getattr(model,'cancel_event',None) is not None and model.cancel_event.is_set():
                        return finish(status='cancelled',answer=None,trace=trace,context_checks=checks)
                    try:
                        if name=='search_many':
                            args=agent_search_args(args)
                            child=retrieve('search', searcher.search if searcher is not None else library.search, args)
                        else:child=retrieve('context', library.context, args)
                    except (ValueError,TypeError,KeyError,OverflowError,__import__('sqlite3').Error) as error:
                        child={'error':str(error)}
                    result['batch'].append({'request_index':index,'result':child})
            elif name=='catalog':
                bounded_query(action.get('title_query'))
                entries=retrieve('catalog', library.catalog, action);offset=int(action.get('offset',0))
                result={'results':[dict(row,source_id=row['id']) for row in entries],'offset':offset,'next_offset':offset+len(entries) if entries else None}
            elif name=='context':result=retrieve('context', library.context, action)
            elif name=='document':result=retrieve('document', library.read, action)
            elif name=='save_note':
                ident=int(action['evidence_id'])
                if ident not in exposed:raise ValueError('Evidence_id has not been delivered')
                proposed={**notes,ident:seen[ident]}
                proposed_usage=notebook(proposed);current_usage=notebook()
                if proposed_usage['used_tokens']>note_tokens:
                    raise ValueError(f"Evidence {ident} will not fit: notebook uses {current_usage['used_tokens']}/{note_tokens} tokens; "
                                     f"this save would use {proposed_usage['used_tokens']} ({proposed_usage['used_tokens']-note_tokens} over budget). "
                                     'Nothing was saved. Remove a note or read a smaller passage and save its evidence ID.')
                if model.count(messages(saved=proposed,history=[]))+model.output>model.context:
                    raise ValueError('Evidence will not fit the total model context with the question and output reserve. Nothing was saved; remove a note or read a smaller passage.')
                notes=proposed;result={'saved':ident,'notebook':notebook()}
            elif name=='remove_note':notes.pop(int(action['evidence_id']),None);result={'removed':True,'notebook':notebook()}
            elif name=='checkpoint':recent=[];result={'checkpoint':True,'notebook':notebook()}
            else:raise ValueError('Unknown action')
        except (ValueError,TypeError,KeyError,OverflowError) as error:
            result={'error':str(error)}
            rejection={'stage':stage,'error_type':type(error).__name__,'reason':str(error)}
        except __import__('sqlite3').Error as error:
            result={'error':str(error)}
            rejection={'stage':stage,'error_type':type(error).__name__,'reason':str(error)}
        finally:
            if tool_started is not None:
                elapsed=time.perf_counter()-tool_started
                key={'search':'fts_search_seconds','search_many':'fts_search_seconds','context_many':'context_seconds','catalog':'catalog_seconds','context':'context_seconds','document':'document_seconds',
                     'save_note':'notes_seconds','remove_note':'notes_seconds','checkpoint':'notes_seconds'}.get(name,'other_tools_seconds')
                stages[key]+=elapsed
        serial+=1
        if on_event and isinstance(result,dict) and name in ('search','search_many','context_many','catalog','document','context'):
            titles=[]
            for leaf in leaves(result):
                for hit in leaf.get('results',[]):
                    if isinstance(hit,dict):titles.extend(loc.get('title','') for loc in hit.get('locations',[]))
                titles.extend(source.get('title','') for source in leaf.get('sources',[]))
            if titles:on_event({'type':'activity','phase':'reading','titles':list(dict.fromkeys(t for t in titles if t))[:20]})
        # A single large tool result is trimmed as data; the model can request smaller pages.
        entry={'evidence_id':serial,'tool':name,'submitted_action':submitted,'result':result}
        original_result=copy.deepcopy(result)
        while not cancelled() and model.count([{'role':'user','content':packed(compact(entry))}])>min(6000 if name in ('search_many','context_many') else 2500,model.context//3):
            if isinstance(result,dict) and result.get('results'):
                result['results'].pop();result['truncated_for_context']=True
                result['next_offset']=int(action.get('offset',0))+len(result['results'])
            elif isinstance(result,dict) and isinstance(result.get('text'),str) and len(result['text'])>200:
                result['text']=result['text'][:len(result['text'])//2];result['end_char']=result.get('start_char',0)+len(result['text']);result['next_start']=result['end_char'];result['truncated_for_context']=True
            elif isinstance(result,list) and result:
                result.pop()
            elif isinstance(result,dict) and result.get('batch'):
                largest=max(result['batch'],key=lambda item:len(packed(compact(item))))
                child=largest['result'];index=largest['request_index']
                if child.get('results'):
                    child['results'].pop();child['truncated_for_context']=True
                    child['next_offset']=int(requests[index].get('offset',0))+len(child['results'])
                elif isinstance(child.get('text'),str) and len(child['text'])>200:
                    child['text']=child['text'][:len(child['text'])//2]
                    child['end_char']=child.get('start_char',0)+len(child['text']);child['next_start']=child['end_char'];child['truncated_for_context']=True
                else:
                    result['batch'].remove(largest)
                    result.setdefault('omitted_request_indices',[]).append(index)
                result['truncated_for_context']=True
            else:result={'error':'Result metadata too large; request fewer items'};entry['result']=result;break
        seen[serial]=result;recent.append(entry);trace.append(entry)
        if save and not rejection:
            proposed={**notes,serial:result}
            if notebook(proposed)['used_tokens']<=note_tokens and model.count(messages(saved=proposed,history=[]))+model.output<=model.context:
                notes=proposed
            else:
                result['save_error']='Retrieved evidence could not be pinned within the notebook/context budget; it remains in recent results.'
                compact_cache.pop(serial,None)
                note_cache.clear()
        if effort!='legacy' and name in ('search','search_many','context_many','catalog','context','document'):
            novel=retrieval.observe(name,result)
            trace[-1]=dict(trace[-1],new_evidence=novel,retrieval_key=packed([name,action]))
            if retrieval.stalled==3:
                policy_events.append({'round':step+1,'reason':'retrieval_stall','consecutive_unproductive':retrieval.stalled})
                if on_event:on_event({'type':'phase','text':'Repeated retrieval added no new evidence; reviewing remaining gaps'})
        if not forced_final:
            call_history.finish_round()
        if call_history.duplicates:
            restored = []
            retained = {item['evidence_id'] for item in recent} | set(notes) | set(prior_pool)
            for ident in dict.fromkeys(call_history.duplicates):
                if ident not in retained:
                    recent.append({'evidence_id':ident, 'tool':'restored', 'result':seen[ident]})
                    restored.append(ident)
            trace[-1] = dict(trace[-1], duplicate_evidence=call_history.duplicates,
                             restored_evidence=restored, duplicate_streak=call_history.streak)
        # Trace-only diagnostics preserve the existing model feedback/context budget.
        trace[-1]=dict(trace[-1],round=step+1,status='rejected' if rejection else 'completed',
                       notebook=notebook(),tool_seconds=elapsed if tool_started is not None else 0.0)
        if original_result!=result:trace[-1]['untrimmed_result']=original_result
        if rejection:
            trace[-1]['rejection']=rejection
            if submitted is None:trace[-1]['model_response']=response['choices'][0]['text']
        if effort!='legacy':trace[-1].update(coverage=coverage,unproductive_retrievals=retrieval.stalled,finalising=finalising)
        if on_event and name in ('save_note','remove_note','checkpoint'):
            on_event({'type':'notebook',**notebook(),'error':rejection['reason'] if rejection else None})
    return finish(status='round_limit' if effort=='legacy' else 'incomplete_output',stop_reason='round_limit' if effort=='legacy' else 'budget_exhausted',answer=None,trace=trace,context_checks=checks)
