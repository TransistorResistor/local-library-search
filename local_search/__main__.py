import argparse
import json
import sys
import time
from pathlib import Path
from .store import Library
from .ingest import refresh
from .configuration import configuration


def main():
    if sys.stdout is not None:sys.stdout.reconfigure(encoding='utf-8')
    p=argparse.ArgumentParser(description='Incremental clipper/PDF library with FTS5 and direct GGUF search.')
    p.add_argument('--config',default='local-search.json')
    sub=p.add_subparsers(dest='command',required=True)
    ingest=sub.add_parser('ingest');ingest.add_argument('--watch',type=int,metavar='SECONDS')
    ingest.add_argument('--verify',action='store_true',help='Hash all PDFs even when file attributes match')
    ingest.add_argument('--source',action='append',help='Refresh this collection now, regardless of policy. Repeat to select multiple.')
    ingest.add_argument('--all-sources',action='store_true',help='Refresh every source regardless of policy')
    embeddings=sub.add_parser('embed-update',help='Update section vectors for opted-in collections')
    embeddings.add_argument('--source',action='append')
    sub.add_parser('status')
    cat=sub.add_parser('catalog');cat.add_argument('--offset',type=int,default=0);cat.add_argument('--limit',type=int,default=20);cat.add_argument('--status');cat.add_argument('--title-query')
    cat.add_argument('--input-mode',choices=('simple','advanced'),default='advanced')
    search=sub.add_parser('search');search.add_argument('query');search.add_argument('--limit',type=int,default=5);search.add_argument('--offset',type=int,default=0)
    search.add_argument('--after');search.add_argument('--before');search.add_argument('--date-field',choices=('added_at','modified_at','published_at'),default='added_at');search.add_argument('--sort',choices=('relevance','newest'),default='relevance');search.add_argument('--collection');search.add_argument('--no-count',action='store_true',help='Skip the exact total; retain pagination')
    search.add_argument('--input-mode',choices=('simple','advanced'),default='advanced',help='Simple quotes literal words/phrases; advanced preserves raw FTS5 (CLI default)')
    search.add_argument('--no-semantic',action='store_true',help='Compare ranked search using keywords and headings only')
    search.add_argument('--relevance-question',help='Rerank FTS candidates against this question (requires enabled reranker)')
    doc=sub.add_parser('document');doc.add_argument('doc_id',type=int);doc.add_argument('--start-char',type=int,default=0);doc.add_argument('--count-chars',type=int,default=4000)
    context=sub.add_parser('context');context.add_argument('passage_id',type=int);context.add_argument('--doc-id',type=int);context.add_argument('--radius-chars',type=int,default=1000)
    context.add_argument('--source-id',type=int)
    context.add_argument('--start-char',type=int,help='Exact occurrence offset from a search location')
    ask=sub.add_parser('ask');ask.add_argument('question');ask.add_argument('--trace',type=Path);ask.add_argument('--max-rounds',type=int,help='Override response budget, including finalisation')
    ask.add_argument('--effort',choices=('legacy','quick','balanced','thorough'),help='Override configured effort (6/12/24 responses; legacy retains previous policy)')
    ask.add_argument('--note-tokens',type=int,help='Notebook token limit (64..32768); overrides agent_options.note_tokens, default 6000')
    sub.add_parser('model-check')
    sub.add_parser('library-status');sub.add_parser('library-sync')
    adopt=sub.add_parser('library-adopt');adopt.add_argument('--preserve-local',action='store_true',help='Preserve pending local work in a recovery backup, then adopt the published version')
    sub.add_parser('gui')
    metadata=sub.add_parser('metadata',add_help=False);metadata.add_argument('metadata_args',nargs=argparse.REMAINDER)
    shared = sub.add_parser('shared-metadata', help='Read or correct a source in the shared catalogue')
    shared.add_argument('collection')
    shared.add_argument('source_key', help='Clip ID for a Web Clipper source')
    shared.add_argument('--set', nargs=2, metavar=('FIELD', 'JSON_VALUE'))
    shared.add_argument('--expect', metavar='JSON_VALUE')
    shared.add_argument('--source-uuid')
    args=p.parse_args()
    if args.command=='metadata':
        from .metadata import main as metadata_main
        metadata_main(['--config',args.config]+args.metadata_args);return
    if args.command=='gui':
        from .gui import launch
        launch(args.config);return
    config=configuration(args.config)
    if args.command=='ingest' and args.watch is not None and args.watch<10:p.error('--watch must be at least 10 seconds')
    if args.command=='ingest':
        from .progress import terminal
        terminal('Opening ingestion library: '+config['database'])
        if args.verify:
            for source in config['sources']:
                if source['type']=='folder':source['refresh_mode']='full'
    from .library_management import configured_library
    with configured_library(config) as library:
        if args.command=='ingest':
            from .progress import TerminalProgress
            while True:
                result=refresh(library,config,on_progress=TerminalProgress(),selected=args.source,force=args.all_sources or args.verify);print(json.dumps(result,ensure_ascii=False,indent=2),flush=True)
                if library.management and config.get('library_sync',{}).get('auto_sync',False):
                    try:library.management.sync()
                    except Exception as error:terminal('Library sync pending: '+str(error))
                if not args.watch:
                    if any('error' in r or r.get('errors') or r.get('scan_errors') for r in result):raise SystemExit(1)
                    return
                time.sleep(args.watch)
        elif args.command in ('library-status','library-sync','library-adopt'):
            if not library.management:raise ValueError('Enable library_sync or configure a network library path first')
            if args.command=='library-adopt':
                library.close();result=library.management.adopt_published(preserve_pending=args.preserve_local)
            else:result=library.management.sync() if args.command=='library-sync' else library.management.status()
        elif args.command=='embed-update':
            from .embeddings import update
            result=update(library,config,args.source)
        elif args.command=='status':result=library.status()
        elif args.command=='catalog':result=library.catalog(args.offset,args.limit,args.status,args.title_query,args.input_mode)
        elif args.command=='shared-metadata':
            from .catalogue import describe, set_field
            if args.set:
                if args.expect is None or not args.source_uuid:
                    p.error('--set requires --expect and --source-uuid from a catalogue read')
                field, value = args.set
                set_field(library.db, args.collection, args.source_key, field, json.loads(value),
                          json.loads(args.expect), args.source_uuid)
            result = describe(library.db, args.collection, args.source_key)
        elif args.command=='search':
            from .search import SearchSession
            ranker = None
            if args.relevance_question:
                from .rerank import RerankConfig, Reranker
                options = RerankConfig(**config.get('reranker', {}))
                if not options.enabled:
                    raise ValueError('Enable the reranker before using --relevance-question')
                ranker = Reranker(options)
            try:
                session = SearchSession(library, ranker, args.relevance_question)
                session.semantic_enabled = not args.no_semantic
                result = session.search(query=args.query, limit=args.limit, offset=args.offset,
                    date_field=args.date_field, after=args.after, before=args.before,
                    collection=args.collection, sort=args.sort, exact_count=not args.no_count,
                    input_mode=args.input_mode, prime=True)
                if session.ranked:
                    result['reranking_trace'] = session.trace
            finally:
                if ranker is not None:
                    ranker.close()
        elif args.command=='document':result=library.read(args.doc_id,args.start_char,args.count_chars)
        elif args.command=='context':result=library.context(args.passage_id,args.doc_id,args.radius_chars,
                                                           source_id=args.source_id,start_char=args.start_char)
        else:
            from .model_session import model_session
            with model_session(config['model']) as model:
                if args.command=='model-check':
                    result=model.complete([{'role':'user','content':'Reply with the single word READY.'}])
                    if hasattr(model,'dlls'):result['dll_directories']=model.dlls.paths
                    result['diagnostics']=model.diagnostics()
                else:
                    from .agent import ask as ask_library
                    from .rerank import RerankConfig,Reranker
                    if args.max_rounds is not None and not 1<=args.max_rounds<=100:raise ValueError('max-rounds must be 1..100')
                    rerank_config=RerankConfig(**config.get('reranker',{}))
                    reranker=Reranker(rerank_config) if rerank_config.enabled else None
                    try:result=ask_library(library,model,args.question,max_rounds=args.max_rounds,prompts_file=config.get('prompts_file'),reranker=reranker,note_tokens=args.note_tokens if args.note_tokens is not None else config.get('agent_options',{}).get('note_tokens',6000),effort=args.effort or config.get('agent_options',{}).get('effort','legacy'),first_turn_json=config.get('agent_options',{}).get('first_turn_json',False),repair_invalid_json=config.get('agent_options',{}).get('repair_invalid_json',True),tool_output_tokens=config.get('agent_options',{}).get('tool_output_tokens'))
                    finally:
                        if reranker:reranker.close()
                    if args.trace:
                        args.trace.parent.mkdir(parents=True,exist_ok=True);args.trace.write_text(json.dumps(result,ensure_ascii=False,indent=2),'utf-8')
                    result={k:v for k,v in result.items() if k not in ('trace','context_checks')}
        print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':
    try:main()
    except KeyboardInterrupt:raise SystemExit(130)
    except Exception as error:
        print(f'{type(error).__name__}: {error}',file=sys.stderr);raise SystemExit(1)
