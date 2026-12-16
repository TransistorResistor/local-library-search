"""Metadata sidecar: inspect, migrate, sample, extract, review and resume."""
import argparse
import hashlib
import html
import json
import os
import random
import sqlite3
import sys
import threading
import time
from pathlib import Path
from .inference_server import InferenceServerError
from .metadata_progress import ExtractionProgress, emit_progress
from .metadata_profile import field_auto_accept
from .metadata_profile import load_profile,validate_profile,profile_hash,instructions,schema_for,parse_and_validate,canonical
from .metadata_store import inspect,migrate,migrated,register,enqueue,commit_result
from .metadata_resolver import BACKFILL_SUFFIX, protected_fields, backfill_coverage
from .sqlite_paths import connect_readonly,network_path


def load_model(config):
    from .model_session import ModelSession
    started=time.perf_counter()
    session = ModelSession(config['model'])
    model = session.model
    try:
        settings=config['model']
        if settings.get('backend','gguf')=='server':
            model.metadata_model_info={'backend':'server','model':model.name,'endpoint':model.base,
                                       'settings':{key:settings[key] for key in ('context','output','thinking') if key in settings},
                                       'runtime':model.protocol}
        else:
            model.metadata_model_info={'artifact_sha256':cached_model_digest(Path(settings['path']), config.get('verify_model_fingerprint',False)),'settings':{key:value for key,value in settings.items() if key!='backend' and not key.startswith('server_')},'runtime':model.diagnostics().get('runtime')}
        model.metadata_load_seconds=time.perf_counter()-started
    except BaseException:
        session.close()
        raise
    model.metadata_session=session
    return model


def cached_model_digest(path, verify=False):
    from tempfile import NamedTemporaryFile
    from .library_management import digest

    path = path.resolve()
    cache = Path(os.environ.get('LOCALAPPDATA', Path.home() / '.cache')) / 'LocalLibrarySearch' / 'model-fingerprints'
    key = hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()
    entry = cache / (key + '.json')

    def identity():
        stat = path.stat()
        return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]

    before = identity()
    if not verify:
        try:
            saved = json.loads(entry.read_text('utf-8'))
            value = saved['sha256']
            if saved['identity'] == before and isinstance(value, str) and len(value) == 64:
                return value
        except (OSError, ValueError, KeyError, TypeError):
            pass
    value = digest(path)
    if identity() != before:
        raise ValueError('Model file changed during fingerprinting')
    temporary = None
    try:
        cache.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=cache, delete=False, mode='w', encoding='utf-8') as stream:
            temporary = Path(stream.name)
            json.dump({'identity': before, 'sha256': value}, stream)
        temporary.replace(entry)
    except OSError:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    return value


def close_model(model):
    model.metadata_session.close()


def model_key(model):
    identity=getattr(model,'metadata_model_info',{'adapter':type(model).__module__+'.'+type(model).__qualname__})
    return model_fingerprint(identity)


def model_fingerprint(identity):
    if 'settings' in identity:
        identity={**identity,'settings':{k:v for k,v in identity['settings'].items() if k not in ('path','torch_lib')}}
    return hashlib.sha256(canonical(identity).encode()).hexdigest()


def database_path(config):
    origin=Path(config['database']).resolve();options=config.get('library_sync',{})
    if not options.get('enabled') and not network_path(origin):return origin
    base=Path(options['local_root']) if options.get('local_root') else Path(os.environ.get('LOCALAPPDATA',Path.home()/'.local/share'))/'LocalLibrarySearch/libraries'
    ident=hashlib.sha256(os.path.normcase(str(origin)).encode()).hexdigest()[:24]
    local=base/ident/'library.db'
    if network_path(local):raise ValueError('Metadata working libraries must be on local storage')
    if not local.is_file():raise ValueError('Import/open the managed library in the app before running metadata tools')
    return local


def eligible(db,collections=(),folders=(),deduplicate=True):
    inspect(db);columns={r[1] for r in db.execute('PRAGMA table_info(sources)')}
    identity='s.source_uuid' if 'source_uuid' in columns else 'NULL'
    query=f'''SELECT s.id AS source_id,s.collection,s.source_key,s.locator,d.text_hash,{identity} AS source_uuid
      FROM sources s JOIN documents d ON d.id=s.doc_id WHERE s.status='indexed' ORDER BY s.collection,s.source_key,s.id'''
    result=[];seen=set()
    for row in db.execute(query):
        source=dict(row)
        if collections and source['collection'] not in collections:continue
        if folders:
            path=Path(source['locator'])
            if not path.is_absolute() or not any(Path(os.path.abspath(path)).is_relative_to(Path(os.path.abspath(folder))) for folder in folders):continue
        if deduplicate and source['text_hash'] in seen:continue
        seen.add(source['text_hash']);result.append(source)
    return result


def select_sample(db,n=None,seed=None,collections=(),folders=(),deduplicate=True):
    population=eligible(db,collections,folders,deduplicate)
    if n is not None and (type(n) is not int or n<1):raise ValueError('random-items must be a positive integer')
    seed=random.SystemRandom().randrange(2**63) if seed is None else seed
    selected=random.Random(seed).sample(population,min(n,len(population))) if n is not None else population
    return {'seed':seed,'eligible_count':len(population),'requested_count':n,'sampling':'document' if deduplicate else 'source','selected':selected}


def missing_field_selection(db, args, profile):
    selection = select_sample(db, None, args.seed, args.collection, args.folder, False)
    eligible_items = []
    for item in selection['selected']:
        blocked = protected_fields(db, item['source_id'])
        fields = [field['name'] for field in profile['fields'] if field['name'] not in blocked]
        if fields:
            eligible_items.append({**item, 'fields': fields})
    limit = None if args.all else args.random_items
    if limit is not None and limit < 1:
        raise ValueError('random-items must be a positive integer')
    selected = eligible_items if limit is None else random.Random(selection['seed']).sample(
        eligible_items, min(limit, len(eligible_items)))
    return {**selection, 'requested_count': limit, 'eligible_count': len(eligible_items),
            'skipped_sources': len(selection['selected']) - len(eligible_items),
            'field_count': sum(len(item['fields']) for item in selected), 'selected': selected}


def read_source(path,ident):
    db=connect_readonly(path);db.row_factory=sqlite3.Row
    try:
        db.execute('BEGIN');columns={r[1] for r in db.execute('PRAGMA table_info(sources)')}
        identity='s.source_uuid' if 'source_uuid' in columns else 'NULL'
        row=db.execute(f'''SELECT s.id AS source_id,s.collection,s.source_key,s.title,s.locator,s.status,d.text_hash,
          {identity} AS source_uuid,length(d.text) AS total_chars,substr(d.text,1,200000) AS front,
          substr(d.text,max(1,length(d.text)-199999),200000) AS back,s.doc_id
          FROM sources s JOIN documents d ON d.id=s.doc_id WHERE s.id=? AND s.status='indexed' ''',(ident,)).fetchone()
        if row is None:raise ValueError('Source no longer has indexed text')
        source=dict(row);source['page_ranges']=[dict(r) for r in db.execute('SELECT page,min(start_char) AS start_char,max(end_char) AS end_char FROM locations WHERE doc_id=? GROUP BY page ORDER BY start_char',(source['doc_id'],))]
        return source
    finally:db.close()


def prepare(source,model,profile):
    from demo_metadata_extraction import excerpts_for
    system=instructions(profile);ceiling=min(profile['max_input_tokens'],model.context-model.output)
    def build(count):
        excerpts=excerpts_for(source,count)
        return [{'role':'system','content':system},{'role':'user','content':canonical({'source_id':source['source_id'],'title_for_orientation_only':source['title'],'excerpts':excerpts})}],excerpts
    high=min(profile['max_chars'],source['total_chars'],200000)
    messages,excerpts=build(high)
    full_count=model.count(messages)
    if full_count>ceiling:
        empty_count=model.count(build(0)[0])
        if empty_count>ceiling:raise ValueError('Field prompts/schema exceed input budget')
        estimate=max(0,min(high-1,high*(ceiling-empty_count)//(full_count-empty_count)))
        messages,excerpts=build(estimate)
        if not excerpts or model.count(messages)>ceiling:
            low=0
            high=estimate-1 if excerpts else high-1
            while low<high:
                mid=(low+high+1)//2
                if model.count(build(mid)[0])<=ceiling:low=mid
                else:high=mid-1
            messages,excerpts=build(low)
    if not excerpts:raise ValueError('No source text fits the input budget')
    return messages,excerpts


def extract(source,model,profile):
    started=time.perf_counter();deadline=started+profile['time_limit_seconds']
    result={'source':{k:v for k,v in source.items() if k not in ('front','back','page_ranges')},'status':'failed','attempts':[],'issues':[]}
    result['model']=getattr(model,'metadata_model_info',{'adapter':type(model).__module__+'.'+type(model).__qualname__})
    result['profile_hash']=profile_hash(profile)
    had_cancel_event=hasattr(model,'cancel_event')
    external_cancel=getattr(model,'cancel_event',None)
    timed_out=threading.Event()

    class ItemCancellation:
        def is_set(self):
            return timed_out.is_set() or (external_cancel is not None and external_cancel.is_set())

    model.cancel_event=ItemCancellation()
    def timeout():timed_out.set()
    timer=threading.Timer(max(.01,deadline-time.perf_counter()),timeout);timer.daemon=True;timer.start()
    try:
        try:
            base,excerpts=prepare(source,model,profile)
        except InferenceServerError:
            if not model.cancel_event.is_set():raise
        except (ValueError,TypeError) as error:
            result['issues']=[str(error)]
            if not model.cancel_event.is_set():return result
        if model.cancel_event.is_set():
            if timed_out.is_set():result['issues']=['Per-item time budget exhausted']
            else:result['status']='cancelled'
            return result
        result['excerpts']=excerpts;result['evaluated_chars']=sum(len(e['text']) for e in excerpts)
        result['full_indexed_text']=result['evaluated_chars']==source['total_chars']
        prompt=base;kind='extract';repaired=False;previous=None;candidate=None;issues=[]
        for attempt in range(profile['max_attempts']):
            if timed_out.is_set() or time.perf_counter()>=deadline:result['issues']=['Per-item time budget exhausted'];break
            if model.cancel_event.is_set():result['status']='cancelled';break
            if model.count(prompt)>min(profile['max_input_tokens'],model.context-model.output):result['issues']=['Recovery prompt exceeds input budget; no truncated repair attempted'];break
            if model.cancel_event.is_set():
                if timed_out.is_set():result['issues']=['Per-item time budget exhausted']
                else:result['status']='cancelled'
                break
            record={'number':attempt+1,'kind':kind,'messages':prompt};call_started=time.perf_counter();parsed=None
            try:
                thinking=getattr(model,'thinking',None)
                if kind=='format_repair' and type(thinking) is bool:model.thinking=False
                try:
                    record['thinking']=getattr(model,'thinking',None)
                    if attempt > 0 and hasattr(model,'complete_json'):
                        response=model.complete_json(prompt,schema_for(profile))
                    else:
                        response=model.complete(prompt)
                finally:
                    if type(thinking) is bool:model.thinking=thinking
                raw=response['choices'][0]['text'];candidate=raw.rsplit('</think>',1)[-1].strip()
                record.update(raw_output=raw,timings=response.get('timings',{}),usage=response.get('usage',{}),json_schema_constrained=response.get('json_schema_constrained'))
                if timed_out.is_set():raise TimeoutError('Per-item time budget exhausted')
                if model.cancel_event.is_set():result['status']='cancelled';break
                if response['choices'][0].get('finish_reason')=='length':raise ValueError('Truncated output; retry extraction with a smaller bounded answer')
                notes = []
                parsed,issues=parse_and_validate(raw,profile,excerpts,notes)
                if repaired:
                    notes.append(dict(field=None, reason='Revalidated after JSON repair'))
                result['validation_notes'] = notes
                record['validation_notes'] = notes
                record['issues']=issues
                if not issues:
                    from .metadata_aliases import normalise
                    parsed,alias_changes=normalise(parsed,profile)
                    any_values=any(item is not None and item.get('value') not in ([],None,'') for item in parsed.values())
                    requires_review=any(parsed[f['name']] is not None and not field_auto_accept(f) for f in profile['fields'])
                    result.update(metadata=parsed,alias_changes=alias_changes,issues=[],status='unknown' if not any_values else 'needs_review' if requires_review else 'extracted')
                    record['outcome']='valid';result['attempts'].append(dict(record,seconds=time.perf_counter()-call_started));break
                previous=parsed
                prompt=base+[{'role':'user','content':'Correct these validation errors using only the original excerpts: '+canonical(issues)}];kind='targeted_retry'
                result.update(metadata=parsed,issues=issues,status='needs_review')
            except InferenceServerError:
                if not timed_out.is_set():raise
                result.update(status='failed',issues=['Per-item time budget exhausted'])
                break
            except Exception as error:
                record.update(error_type=type(error).__name__,error=str(error),outcome='rejected');result['issues']=[str(error)]
                if timed_out.is_set():result['status']='failed'
                elif candidate is not None and 'Truncated output' not in str(error):
                    repaired=True;kind='format_repair'
                    prompt=[{'role':'system','content':'Repair JSON formatting only. Preserve extracted values, evidence quotes and IDs. Add no facts. Unsupported fields may be null. Return one JSON object without thinking or Markdown.'},
                            {'role':'user','content':canonical({'schema':schema_for(profile),'candidate':candidate,'validation_error':str(error)})}]
                else:
                    kind='targeted_retry';prompt=base+[{'role':'user','content':'The last attempt was incomplete. Return a concise complete object; use null for unsupported fields.'}]
            result['attempts'].append(dict(record,seconds=time.perf_counter()-call_started))
            if timed_out.is_set():break
        if result['status']=='needs_review' and result.get('issues'):result['review_reason']='Review flagged fields. Valid auto-accept fields are saved independently.'
    finally:
        timer.cancel()
        if had_cancel_event:model.cancel_event=external_cancel
        else:del model.cancel_event
        result['total_seconds']=time.perf_counter()-started
        result['raw_output']=result['attempts'][-1].get('raw_output','') if result['attempts'] else ''
    return result


def write_item(directory,index,result,profile,dry_run=True,retention="diagnostic"):
    from demo_metadata_extraction import write_report
    location=directory/('item-'+str(index));run={'dry_run':dry_run,'source_ids':[result['source']['source_id']],'system_prompt':instructions(profile),'results':[dict(result,validation_issues=result.get('issues',[]))]}
    if retention != 'diagnostic':
        item=run['results'][0]
        item['attempts']=[{k:v for k,v in attempt.items() if k not in ('messages','raw_output')}
                          for attempt in result['attempts']]
        run['system_prompt']=''
        if retention == 'compact':
            item.pop('raw_output',None)
    write_report(location,run)
    return {'source_id':result['source']['source_id'],'status':result['status'],'attempts':len(result['attempts']),'first_attempt_valid':bool(result['attempts'] and result['attempts'][0].get('outcome')=='valid'),'format_repair_used':any(a['kind']=='format_repair' for a in result['attempts']),'seconds':result.get('total_seconds',0),'report':location.name+'/report.html'}


def write_summary(directory,manifest,summaries):
    directory.mkdir(parents=True,exist_ok=True)
    (directory/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),'utf-8')
    (directory/'results.json').write_text(json.dumps(summaries,ensure_ascii=False,indent=2),'utf-8')
    import statistics
    times=sorted(item['seconds'] for item in summaries)
    metrics={'items':len(summaries),'median_seconds':statistics.median(times) if times else None,'p95_seconds':times[min(len(times)-1,max(0,__import__('math').ceil(len(times)*.95)-1))] if times else None,
             'first_attempt_valid':sum(item['first_attempt_valid'] for item in summaries),'format_repair_items':sum(item['format_repair_used'] for item in summaries),
             'failed_items':sum(item['status']=='failed' for item in summaries),'unknown_items':sum(item['status']=='unknown' for item in summaries)}
    (directory/'metrics.json').write_text(json.dumps(metrics,indent=2),'utf-8')
    parts=['<!doctype html><meta charset="utf-8"><title>Metadata run</title><h1>Metadata extraction review</h1>',
           '<p>'+html.escape('Dry run: '+str(manifest['dry_run'])+'; eligible '+str(manifest.get('eligible_count','queued'))+'; selected '+str(len(manifest['selected'])))+'</p>','<pre>'+html.escape(json.dumps(metrics,indent=2))+'</pre>','<ul>']
    for item in summaries:parts.append('<li><a href="'+html.escape(item['report'],quote=True)+'">Source '+str(item['source_id'])+'</a>: '+html.escape(item['status'])+', '+str(item['attempts'])+' attempts, '+str(round(item['seconds'],2))+'s</li>')
    (directory/'report.html').write_text('\n'.join(parts+['</ul>']),'utf-8')


def run_sample(path,model,profile,directory,selection,dry_run=True,library=None,force=False,progress=None,retention="diagnostic"):
    directory=Path(directory)
    if directory.exists() and any(directory.iterdir()):raise ValueError('Choose a new empty output directory to preserve prior reports')
    directory.mkdir(parents=True,exist_ok=True)
    manifest={**selection,'dry_run':dry_run,'profile_hash':profile_hash(profile),'profile':profile,'database':str(Path(path).resolve()),'model':getattr(model,'metadata_model_info',None),'model_load_seconds':getattr(model,'metadata_load_seconds',None)}
    summaries=[];write_summary(directory,manifest,summaries)
    key=None
    if not dry_run:
        if library is None or not migrated(library.db):raise ValueError('Migrate the library before a write run')
        with library.db:key=register(library.db,profile)
    if progress is None:
        progress=ExtractionProgress(len(selection['selected']), None)
        progress.start()
    for index,selected in enumerate(selection['selected'],1):
        try:
            source=read_source(path,selected['source_id'])
            if any(source[k]!=selected[k] for k in ('collection','source_key','locator','text_hash')):raise ValueError('Sample source changed; rerun selection before applying')
            if selected.get('source_uuid') is not None and source['source_uuid']!=selected['source_uuid']:raise ValueError('Sample source identity changed; rerun selection')
        except ValueError as error:
            result={'source':dict(selected,title='Source '+str(selected['source_id']),total_chars=0),'status':'stale','attempts':[],'issues':[str(error)]}
            summaries.append(write_item(directory,index,result,profile,dry_run,retention));write_summary(directory,manifest,summaries);progress.row(result);continue
        job=None
        if library is not None and not dry_run:
            with library.db:
                job_id=enqueue(library.db,source['source_id'],key,force)
                job=dict(library.db.execute('SELECT * FROM metadata_jobs WHERE id=?',(job_id,)).fetchone())
                if job['status'] not in ('pending','failed','running') and job.get('model_hash')==model_key(model):
                    progress.row()
                    continue
                job['model_hash']=model_key(model)
                library.db.execute("UPDATE metadata_jobs SET status='running',model_hash=?,updated_at=? WHERE id=?",(job['model_hash'],time.time(),job_id))
        result=extract(source,model,profile)
        if job:result['status']=commit_result(library,job,result,profile)
        summaries.append(write_item(directory,index,result,profile,dry_run,retention));write_summary(directory,manifest,summaries)
        print('Source '+str(source['source_id'])+': '+result['status']+' ('+str(len(result['attempts']))+' attempts)',file=sys.stderr,flush=True)
        progress.row(result)
    return {'dry_run':dry_run,'items':len(summaries),'report':str(directory/'report.html'),'results':summaries}


def apply_report(library,directory,apply=False,accept_reviewed=False,force=False):
    directory=Path(directory);manifest=json.loads((directory/'manifest.json').read_text('utf-8'))
    if not manifest.get('dry_run'):raise ValueError('Choose a dry-run report')
    if Path(manifest['database']).resolve()!=library.path.resolve():raise ValueError('Report belongs to a different working library')
    profile=validate_profile(manifest['profile'])
    if profile_hash(profile)!=manifest['profile_hash']:raise ValueError('Profile/prompt engine changed; create a fresh preview')
    if apply and not migrated(library.db):raise ValueError('Migrate the library before applying a report')
    outcomes=[]
    for index,selected in enumerate(manifest['selected'],1):
        report=json.loads((directory/('item-'+str(index))/'results.json').read_text('utf-8'))['results'][0]
        if report['status'] not in ('extracted','needs_review','unknown'):
            outcomes.append({'source_id':selected['source_id'],'status':'skipped_invalid'});continue
        try:current=read_source(library.path,selected['source_id'])
        except ValueError:
            outcomes.append({'source_id':selected['source_id'],'status':'stale'});continue
        if any(current[k]!=selected[k] for k in ('collection','source_key','locator','text_hash')) or selected.get('source_uuid') is not None and selected['source_uuid']!=current['source_uuid']:
            outcomes.append({'source_id':selected['source_id'],'status':'stale'});continue
        for excerpt in report.get('excerpts',[]):
            actual=library.db.execute('SELECT substr(text,?,?) FROM documents WHERE id=?',(excerpt['start_char']+1,len(excerpt['text']),current['doc_id'])).fetchone()[0]
            if actual!=excerpt['text']:raise ValueError('Review excerpt no longer matches the indexed source')
        parsed,issues=parse_and_validate(canonical(report['metadata']),profile,report.get('excerpts',[]))
        if issues and (report['status'] != 'needs_review' or issues != report.get('issues')):
            raise ValueError('Review metadata fails revalidation: '+canonical(issues))
        report['metadata'] = parsed
        outcome={'source_id':selected['source_id'],'status':'ready'}
        if apply:
            with library.db:
                key=register(library.db,profile);job_id=enqueue(library.db,current['source_id'],key)
                job=dict(library.db.execute('SELECT * FROM metadata_jobs WHERE id=?',(job_id,)).fetchone())
                if job['status'] not in ('pending','failed','running') and not force:
                    outcomes.append(dict(outcome,status='already_processed',job_id=job_id));continue
                job['model_hash']=model_fingerprint(report.get('model',{}))
                library.db.execute('UPDATE metadata_jobs SET model_hash=? WHERE id=?',(job['model_hash'],job_id))
            if accept_reviewed and not issues and report['status']!='unknown':report['status']='accepted'
            report['applied_from_dry_run']=True
            outcome.update(status=commit_result(library,job,report,profile),job_id=job_id)
        outcomes.append(outcome)
    return {'applied':apply,'results':outcomes}


def main(argv=None):
    from .configuration import configuration
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--config',default='local-search.json')
    sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('inspect')
    sub.add_parser('gui')
    migration=sub.add_parser('migrate');migration.add_argument('--apply',action='store_true')
    profile_parser=sub.add_parser('profile');profile_parser.add_argument('--profile')
    run=sub.add_parser('run');run.add_argument('--profile');run.add_argument('--dry-run',action='store_true');run.add_argument('--random-items',type=int,default=20);run.add_argument('--all',action='store_true');run.add_argument('--seed',type=int);run.add_argument('--collection',action='append',default=[]);run.add_argument('--folder',action='append',default=[]);run.add_argument('--source-sampling',action='store_true');run.add_argument('--manifest');run.add_argument('--output-dir',required=True);run.add_argument('--force',action='store_true')
    queue=sub.add_parser('queue');queue.add_argument('--profile');queue.add_argument('--random-items',type=int,default=20);queue.add_argument('--all',action='store_true');queue.add_argument('--seed',type=int);queue.add_argument('--collection',action='append',default=[]);queue.add_argument('--folder',action='append',default=[]);queue.add_argument('--apply',action='store_true')
    queue.add_argument('--missing-fields',action='store_true')
    policy=sub.add_parser('policy');policy.add_argument('--collection',required=True);policy.add_argument('--profile');policy.add_argument('--mode',choices=('off','missing','changed'),required=True)
    jobs=sub.add_parser('jobs');jobs.add_argument('--status');jobs.add_argument('--limit',type=int,default=50)
    review=sub.add_parser('review');review.add_argument('--job',required=True);review.add_argument('--accept',action='store_true')
    work=sub.add_parser('work');work.add_argument('--collection',action='append',default=[]);work.add_argument('--limit',type=int,default=20);work.add_argument('--retry-failed',action='store_true');work.add_argument('--output-dir',required=True)
    run.add_argument('--progress-json',action='store_true')
    work.add_argument('--progress-json',action='store_true')
    values=sub.add_parser('values');values.add_argument('--source-id',type=int,required=True)
    override=sub.add_parser('set-field');override.add_argument('--source-id',type=int,required=True);override.add_argument('--profile');override.add_argument('--field',required=True);override.add_argument('--value-json',required=True)
    sub.add_parser('validate')
    backup_parser=sub.add_parser('backup');backup_parser.add_argument('--output',required=True)
    restore_parser=sub.add_parser('restore');restore_parser.add_argument('--backup',required=True);restore_parser.add_argument('--apply',action='store_true')
    apply_parser=sub.add_parser('apply-report');apply_parser.add_argument('--report-dir',required=True);apply_parser.add_argument('--apply',action='store_true');apply_parser.add_argument('--accept-reviewed',action='store_true');apply_parser.add_argument('--force',action='store_true')
    fill = sub.add_parser('backfill', help='Extract missing fields and resume matching backfills')
    fill.add_argument('--profile', required=True)
    fill.add_argument('--collection', action='append', default=[])
    fill.add_argument('--limit', type=int)
    fill.add_argument('--retry-incomplete', action='store_true', help='Retry failed and unknown fields')
    fill.add_argument('--output-dir')
    fill.add_argument('--progress-json', action='store_true')
    args=parser.parse_args(argv)
    if args.command=='gui':
        from .metadata_gui import launch
        launch(args.config);return
    if args.command=='profile':
        profile=load_profile(args.profile);print(json.dumps({'profile':profile,'hash':profile_hash(profile),'prompt':instructions(profile),'schema':schema_for(profile)},ensure_ascii=False,indent=2));return
    config=configuration(args.config);path=database_path(config)
    if args.command in ('apply-report','restore') and not args.apply:
        from types import SimpleNamespace
        from .metadata_store import restore
        db=connect_readonly(path);db.row_factory=sqlite3.Row
        try:
            inspect(db);library=SimpleNamespace(path=path,db=db)
            result=apply_report(library,args.report_dir,False,args.accept_reviewed,args.force) if args.command=='apply-report' else restore(library,args.backup,False)
        finally:db.close()
        print(json.dumps(result,indent=2));return
    if args.command in ('validate','backup'):
        db=connect_readonly(path)
        try:
            inspect(db)
            if args.command=='validate':result={'integrity':db.execute('PRAGMA integrity_check').fetchone()[0],'foreign_key_errors':db.execute('PRAGMA foreign_key_check').fetchall()}
            else:
                destination=Path(args.output).resolve()
                if network_path(destination):raise ValueError('Create backups locally; use library-sync to publish a closed snapshot to the share')
                if destination.exists():raise ValueError('Choose a new backup filename; existing files are not overwritten')
                destination.parent.mkdir(parents=True,exist_ok=True);target=sqlite3.connect(destination)
                try:db.backup(target)
                finally:target.close()
                result={'backup':str(destination)}
        finally:db.close()
        print(json.dumps(result,indent=2));return
    if args.command=='inspect' or args.command=='migrate' and not args.apply:
        db=connect_readonly(path)
        try:result=inspect(db);result['migration_required']=result['metadata_schema'] is None
        finally:db.close()
        print(json.dumps(result,indent=2));return
    if args.command=='queue' and not args.apply:
        db=connect_readonly(path);db.row_factory=sqlite3.Row
        try:
            result=missing_field_selection(db,args,load_profile(args.profile)) if args.missing_fields else select_sample(db,None if args.all else args.random_items,args.seed,args.collection,args.folder)
        finally:db.close()
        result['applied']=False;print(json.dumps(result,indent=2));return
    if args.command=='run' and args.dry_run:
        profile=load_profile(args.profile);db=connect_readonly(path);db.row_factory=sqlite3.Row
        try:
            if args.manifest:
                manifest=json.loads(Path(args.manifest).read_text('utf-8'));selection={k:v for k,v in manifest.items() if k not in ('dry_run','profile','profile_hash','database')}
                if Path(manifest['database']).resolve()!=path.resolve():raise ValueError('Manifest belongs to a different working library')
                if manifest['profile_hash']!=profile_hash(profile):raise ValueError('Sample profile changed; rerun preview')
            else:selection=select_sample(db,None if args.all else args.random_items,args.seed,args.collection,args.folder,not args.source_sampling)
        finally:db.close()
        progress=ExtractionProgress(len(selection['selected']), emit_progress if args.progress_json else None)
        model=load_model(config) if selection['selected'] else None
        try:
            progress.start()
            result=run_sample(path,model,profile,args.output_dir,selection,progress=progress,retention=config.get("metadata_report_retention","diagnostic"))
        finally:
            if model is not None:close_model(model)
        print(json.dumps(result,ensure_ascii=False,indent=2));return
    from .library_management import configured_library
    with configured_library(config) as library:
        if args.command=='migrate':result=migrate(library,True)
        elif args.command=='restore':
            from .metadata_store import restore
            result=restore(library,args.backup,args.apply)
        elif args.command=='apply-report':result=apply_report(library,args.report_dir,args.apply,args.accept_reviewed,args.force)
        else:
            if not migrated(library.db):raise ValueError('Run metadata migrate --apply first')
            if args.command=='policy':
                with library.db:
                    if args.mode=='off':library.db.execute('DELETE FROM metadata_policies WHERE collection=?',(args.collection,))
                    else:
                        key=register(library.db,load_profile(args.profile))
                        library.db.execute('INSERT INTO metadata_policies VALUES(?,?,?) ON CONFLICT(collection) DO UPDATE SET profile_hash=excluded.profile_hash,mode=excluded.mode',(args.collection,key,args.mode))
                result={'collection':args.collection,'mode':args.mode}
            elif args.command=='backfill':
                if not args.output_dir:
                    args.output_dir=Path(args.config).resolve().parent/'metadata-reports'/f'backfill-{time.time_ns()}'
                result=backfill(library,config,args)
            elif args.command=='queue':
                profile=load_profile(args.profile)
                with library.db:
                    if args.missing_fields:
                        library.db.execute('BEGIN IMMEDIATE')
                        selection=missing_field_selection(library.db,args,profile)
                        jobs=[]
                        for item in selection['selected']:
                            fields=[field for field in profile['fields'] if field['name'] in item['fields']]
                            subset={**profile,'name':profile['name']+BACKFILL_SUFFIX,'fields':fields}
                            jobs.append(enqueue(library.db,item['source_id'],register(library.db,subset)))
                        result={**selection,'queued_or_existing':len(jobs),'job_ids':jobs}
                    else:
                        selection=select_sample(library.db,None if args.all else args.random_items,args.seed,args.collection,args.folder)
                        key=register(library.db,profile)
                        jobs=[enqueue(library.db,item['source_id'],key) for item in selection['selected']]
                        result={'queued_or_existing':len(jobs),'job_ids':jobs,'profile_hash':key,'seed':selection['seed']}
            elif args.command in ('values','set-field'):
                from .metadata_store import current_source
                source=current_source(library.db,args.source_id)
                if not source:raise ValueError('Unknown source')
                if args.command=='set-field':
                    from .metadata_profile import unique_object
                    profile=load_profile(args.profile);field=next((f for f in profile['fields'] if f['name']==args.field),None)
                    if field is None:raise ValueError('Field is not defined by this profile')
                    value=json.loads(args.value_json,object_pairs_hook=unique_object)
                    checked=dict(field,evidence=False);single=validate_profile({'name':'manual-validation','fields':[checked]})
                    _,issues=parse_and_validate(canonical({args.field:value}),single,[])
                    if issues:raise ValueError('; '.join(issues))
                    with library.db:
                        key=register(library.db,profile)
                        library.db.execute('INSERT INTO metadata_overrides VALUES(?,?,?,?) ON CONFLICT(source_uuid,field) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',(source['source_uuid'],args.field,canonical(value),time.time()))
                        library.db.execute('INSERT INTO metadata_values VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(source_uuid,field) DO UPDATE SET content_hash=excluded.content_hash,profile_hash=excluded.profile_hash,value=excluded.value,status=excluded.status,origin=excluded.origin,job_id=excluded.job_id,updated_at=excluded.updated_at',(source['source_uuid'],args.field,source['text_hash'],key,canonical(value),'accepted','manual','manual',time.time()))
                result=[dict(row,stale=row['content_hash']!=source['text_hash']) for row in library.db.execute('SELECT * FROM metadata_values WHERE source_uuid=?',(source['source_uuid'],))]
            elif args.command=='jobs':
                where='WHERE status=?' if args.status else '';params=[args.status] if args.status else []
                result=[dict(r) for r in library.db.execute('SELECT id,source_id,source_uuid,content_hash,profile_hash,status,issues,updated_at FROM metadata_jobs '+where+' ORDER BY created_at LIMIT ?',params+[max(1,min(1000,args.limit))])]
            elif args.command=='review':
                row=library.db.execute('SELECT * FROM metadata_jobs WHERE id=?',(args.job,)).fetchone()
                if row is None:raise ValueError('Unknown job')
                result=dict(row)
                definition=library.db.execute('SELECT definition,prompt FROM metadata_profiles WHERE hash=?',(result['profile_hash'],)).fetchone()
                result['profile']=json.loads(definition[0]);result['resolved_prompt']=definition[1]
                if args.accept:
                    if result['status']!='needs_review' or json.loads(result['issues']):raise ValueError('Only valid needs-review results can be accepted')
                    from .metadata_review import fetch,save
                    record=fetch(library.path,args.job)
                    save(library.path,args.job,record['metadata'],record['review_token'],record['manual_fields'],True)
                    result['status']='accepted'
            elif args.command in ('run','work'):
                from .model import GGUF
                if args.command=='run':
                    profile=load_profile(args.profile)
                    if args.manifest:
                        manifest=json.loads(Path(args.manifest).read_text('utf-8'))
                        if Path(manifest['database']).resolve()!=library.path.resolve():raise ValueError('Manifest belongs to a different working library')
                        if manifest['profile_hash']!=profile_hash(profile):raise ValueError('Sample profile changed')
                        selection={k:v for k,v in manifest.items() if k not in ('dry_run','profile','profile_hash','database')}
                    else:selection=select_sample(library.db,None if args.all else args.random_items,args.seed,args.collection,args.folder,not args.source_sampling)
                    model=load_model(config) if selection['selected'] else None
                    try:result=run_sample(library.path,model,profile,args.output_dir,selection,False,library,args.force,retention=config.get("metadata_report_retention","diagnostic"))
                    finally:
                        if model is not None:close_model(model)
                else:
                    result=run_queued(library,config,args)
        print(json.dumps(result,ensure_ascii=False,indent=2))



def backfill(library, config, args):
    """Run matching outstanding jobs and queue uncovered fields in one operation."""
    if args.limit is not None and args.limit < 1:
        raise ValueError('limit must be positive')
    profile = load_profile(args.profile)
    db = library.db
    jobs = []
    counts = {'new': 0, 'resumed': 0, 'retried': 0, 'unknown': 0, 'failed': 0, 'other_pending': 0,
              'eligible': 0, 'covered': 0, 'deferred': 0, 'reactivated': 0,
              'existing_terminal': 0}
    sources = eligible(db, args.collection, deduplicate=False)
    counts['eligible'] = len(sources)
    for start in range(0,len(sources),100):
        batch = sources[start:start+100]
        if args.limit and len(jobs) >= args.limit:
            counts['deferred'] += len(sources)-start
            break
        with db:
            db.execute('BEGIN IMMEDIATE')
            coverage, records_by_source = backfill_coverage(db, batch)
            for source in batch:
                ident = source['source_id']
                if ident not in coverage:
                    counts['deferred'] += 1
                    continue
                blocked = coverage[ident]
                wanted = {field['name'] for field in profile['fields']} - blocked
                if not wanted:
                    counts['covered'] += 1
                    continue
                if args.limit and len(jobs) >= args.limit:
                    counts['deferred'] += 1
                    continue
                records = records_by_source.get(ident, ())
                for row in records:
                    saved = json.loads(row['definition'])
                    names = {field['name'] for field in saved['fields']}
                    overlap = names & wanted
                    if not overlap:
                        continue
                    expected = {**profile,'name':profile['name']+BACKFILL_SUFFIX,
                                'fields':[f for f in profile['fields'] if f['name'] in names]}
                    retry = row['status'] in ('failed','unknown')
                    if retry and not args.retry_incomplete:
                        counts[row['status']] += 1
                        wanted -= overlap
                        continue
                    if saved != expected or names != overlap:
                        if not retry:
                            counts['other_pending'] += 1
                            wanted -= overlap
                        continue
                    wanted -= overlap
                    if args.limit and len(jobs) >= args.limit:
                        break
                    jobs.append(dict(row))
                    counts['retried' if retry else 'resumed'] += 1
                if not wanted or (args.limit and len(jobs) >= args.limit):
                    continue
                fields = [field for field in profile['fields'] if field['name'] in wanted]
                subset = {**profile,'name':profile['name']+BACKFILL_SUFFIX,'fields':fields}
                key = register(db, subset)
                job_id = enqueue(db, ident, key)
                job = dict(db.execute('SELECT * FROM metadata_jobs WHERE id=?',(job_id,)).fetchone())
                if job['status'] == 'stale':
                    db.execute("UPDATE metadata_jobs SET status='pending',updated_at=? WHERE id=?",
                               (time.time(), job_id))
                    job = dict(db.execute('SELECT * FROM metadata_jobs WHERE id=?',(job_id,)).fetchone())
                    jobs.append(job)
                    counts['reactivated'] += 1
                elif job['status'] == 'pending':
                    jobs.append(job)
                    counts['new'] += 1
                else:
                    counts['existing_terminal'] += 1
    print('Backfill: ' + ', '.join(f'{name}={count}' for name,count in counts.items()), file=sys.stderr, flush=True)
    result = run_jobs(library,config,args,jobs)
    result['backfill'] = counts
    return result


def run_queued(library,config,args):
    if not 1<=args.limit<=10000:raise ValueError('limit must be 1..10000')
    statuses=['pending','running']+(['failed'] if args.retry_failed else [])
    where='status IN ('+','.join('?' for _ in statuses)+')';params=list(statuses)
    collections=getattr(args,'collection',[])
    if collections:
        where+=' AND source_uuid IN (SELECT source_uuid FROM sources WHERE collection IN ('+','.join('?' for _ in collections)+'))';params.extend(collections)
    jobs=[dict(r) for r in library.db.execute('SELECT * FROM metadata_jobs WHERE '+where+' ORDER BY created_at LIMIT ?',params+[args.limit])]
    return run_jobs(library,config,args,jobs)


def run_jobs(library,config,args,jobs):
    if not jobs:return {'items':0}
    from .library_guard import LibraryGuard
    # The OS releases the queue lock if the worker exits unexpectedly.
    with LibraryGuard(str(library.path)+'.metadata-worker', exclusive=True):
        from .metadata_scheduler import run_claimed_jobs
        return run_claimed_jobs(library,config,args,jobs,load_model=load_model,
                                close_model=close_model,model_key=model_key,
                                read_source=read_source,extract=extract,
                                write_item=write_item,write_summary=write_summary)


if __name__=='__main__':
    try:main()
    except KeyboardInterrupt:raise SystemExit(130)
    except Exception as error:print(type(error).__name__+': '+str(error),file=sys.stderr);raise SystemExit(1)
