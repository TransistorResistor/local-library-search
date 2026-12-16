"""Regression coverage for refresh and backfill state."""
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from local_search.catalogue import describe, set_field
from local_search.ingest import ingest_clipper, ingest_folder
from local_search.metadata import BACKFILL_SUFFIX, backfill, load_profile
from local_search.metadata_store import _migrate, enqueue, register
from local_search.store import Library, SCHEMA
from local_search.search import SearchSession


class PhaseOneTests(unittest.TestCase):
    def test_sections_preserve_duplicate_passage_occurrences(self):
        from local_search.ingest import clip_document
        from local_search.evidence import compact
        html = ('<h1>Field guide</h1><h2>Preparation</h2><p>Check the label.</p>'
                '<h2>Operation</h2><p>Check the label.</p><p>Record the reading.</p>')
        text, sections = clip_document({'content_html': html})
        with self.db:
            self.library.put('clips', '1', 'Field guide', 'https://example.org/guide',
                             [{'text': text}], detail={'sections': sections})
        result = self.library.search('label')
        hit, = result['results']
        first, second = hit['locations']
        self.assertEqual(first['section']['path'], ['Field guide', 'Preparation'])
        self.assertEqual(second['section']['path'], ['Field guide', 'Operation'])
        for location in (first, second):
            self.assertEqual(text[location['start_char']:location['end_char']], 'Check the label.')
        context = self.library.context(hit['passage_id'], source_id=second['source_id'],
                                       start_char=second['start_char'])
        self.assertIn('Record the reading.', context['text'])
        self.assertNotIn('Preparation', context['text'])
        self.assertEqual(compact(result)['results'][0]['locations'][1]['section'],
                         ['Field guide', 'Operation'])
        with self.db:
            self.library.put('archive', '1', 'Legacy', 'legacy.pdf', [{'text': 'Legacy keyword', 'page': 7}])
        legacy = self.library.search('keyword')['results'][0]
        self.assertNotIn('section', legacy['locations'][0])
        self.assertEqual(self.library.context(legacy['passage_id'])['page'], 7)


    def test_heading_shortlist_finds_body_and_preserves_exact_search(self):
        from local_search.ingest import clip_document
        query = '"transitional exemptions"'
        expected = 'This requirement does not apply to equipment installed before 2018.'
        for collection, body in [('clips', expected), ('other', 'Other equipment qualifies.')]:
            text, sections = clip_document({
                'content_html': f'<h1>Transitional exemptions</h1><p>{body}</p><h1>Scope</h1><p>Unrelated.</p>'
            })
            with self.db:
                self.library.put(collection, '1', 'Guide', f'https://example.org/{collection}',
                                 [{'text':text}], detail={'sections':sections})
        config = SimpleNamespace(enabled=True, candidates=4, top_k=2, device='cpu', max_pair_tokens=512)

        def score(pairs, cancel):
            return dict(scores=[float(expected in text) for _, text in pairs],
                        pair_tokens=[10]*len(pairs), device='cpu', gpu_initialized=False)

        session = SearchSession(self.library, SimpleNamespace(config=config, score=score),
                                'What equipment is exempt?')
        args = dict(query=query, collection='clips', limit=1)
        baseline = session.search(**args, search_scope='exhaustive')
        self.assertEqual(baseline['results'][0]['text'], 'Transitional exemptions')
        self.assertIsNone(baseline['next_offset'])
        trial = session.search(**args)
        hit = trial['results'][0]
        self.assertEqual(hit['text'], expected)
        self.assertEqual(hit['matched_via'], 'heading')
        self.assertEqual(trial['total_unique_passages'], 1)
        self.assertEqual(trial['rerank']['heading_candidates'], 1)
        location = hit['locations'][0]
        self.assertEqual(location['collection'], 'clips')
        context = self.library.context(hit['passage_id'], source_id=location['source_id'],
                                       start_char=location['start_char'])
        self.assertIn(expected, context['text'])
        self.assertNotIn('Unrelated', context['text'])
        self.assertEqual(session.search(**args, offset=trial['next_offset'])['results'][0]['text'],
                         baseline['results'][0]['text'])
        excluded = session.search(query=query+' NOT "equipment"', collection='clips')
        self.assertEqual(excluded['rerank']['heading_candidates'], 0)
        self.assertEqual([h['text'] for h in excluded['results']], ['Transitional exemptions'])

    def test_pdf_outline_anchors_preserve_page_and_offsets(self):
        from local_search.document_structure import pdf_sections
        first = SimpleNamespace(title='Preparation', page=0)
        child = SimpleNamespace(title='Checklist', page=0)
        last = SimpleNamespace(title='Operation', page=1)
        reader = SimpleNamespace(outline=[first, [child], last],
                                 get_destination_page_number=lambda item: item.page)
        pages = [{'page':1, 'text':'Preparation\nChecklist\nCheck tools.'},
                 {'page':2, 'text':'Operation\nStart the pump.'}]
        sections = pdf_sections(reader, pages)
        self.assertEqual(sections[1]['path'], ['Preparation', 'Checklist'])
        with self.db:
            self.library.put('pdfs', '1', 'Manual', 'manual.pdf', pages, detail={'sections':sections})
        hit = self.library.search('pump')['results'][0]
        location = hit['locations'][0]
        self.assertEqual((location['page'],location['section']['path']), (2,['Operation']))
        context = self.library.context(hit['passage_id'], source_id=location['source_id'],
                                       start_char=location['start_char'])
        self.assertEqual(context['text'], pages[1]['text'])

    def test_partial_acceptance_and_quote_recovery(self):
        import json
        from local_search.metadata import extract
        from local_search.metadata_profile import validate_profile
        from local_search.metadata_store import commit_result
        with TemporaryDirectory() as folder:
            self.library.path = Path(folder) / 'trial.db'
            _migrate(self.library, apply=True)
        fields = ['publisher', 'marking', 'amount']
        profile = validate_profile(dict(name='mixed', max_attempts=2, fields=[
            dict(name=name, type='string') for name in fields]))
        text = 'ABC\nEngineering\nInternal\nTotal 150'
        with self.db:
            self.library.put('docs','1','Report','report.pdf',[{'text': text}])
            ident = enqueue(self.db, 1, register(self.db, profile))
        job = dict(self.db.execute('SELECT * FROM metadata_jobs WHERE id=?', (ident,)).fetchone())
        def item(value):
            return dict(value=value, evidence=[dict(excerpt_id='wrong', quote=value)])
        data = dict(zip(fields, map(item, ['ABC Engineering', 'Internal', 'Total 151'])))
        model = SimpleNamespace(context=8192, output=512, count=lambda _: 20)
        model.complete = lambda _: {'choices':[{'text': json.dumps(data)}]}
        excerpts = [dict(excerpt_id='E1', text=text, start_char=0)]
        with patch('local_search.metadata.prepare', return_value=([], excerpts)):
            result = extract(dict(source_id=1,total_chars=len(text)), model, profile)
        self.assertEqual(commit_result(self.library,job,result,profile), 'extracted')
        self.assertEqual(dict(self.db.execute('SELECT field,status FROM metadata_values')),
                         {'publisher':'accepted', 'marking':'accepted', 'amount':'accepted'})
        self.assertEqual(result['metadata']['publisher']['evidence'][0],
                         dict(excerpt_id='E1',quote='ABC\nEngineering'))
        self.assertEqual(result['issues'], [])
        self.assertEqual(result['metadata']['amount']['evidence'], [])
        self.assertEqual({n['severity'] for n in result['validation_notes']}, {'minor','major'})

    def test_warning_policy_dates(self):
        import json
        from datetime import date, timedelta
        from local_search.metadata_profile import parse_and_validate
        fields = [dict(name='publication_date',type='date'),dict(name='deadline',type='date')]
        tomorrow = (date.today()+timedelta(days=1)).isoformat()
        for raw in ['2024-02-30','31 Smarch',tomorrow,'2023-02-29','2024-13']:
            notes = []
            data = dict(publication_date={'value':raw},deadline={'value':tomorrow,'evidence':[]})
            parsed, issues = parse_and_validate(json.dumps(data),dict(fields=fields),[],notes)
            self.assertEqual(len(issues),1)
            self.assertTrue(issues[0].startswith('publication_date:'))
            self.assertTrue(any(n['severity']=='major' for n in notes))
        for raw in ['2024-02-29','29 February 2024',date.today().isoformat(),str(date.today().year),date.today().strftime('%Y-%m')]:
            data = dict(publication_date={'value':raw}, deadline=None)
            self.assertFalse(parse_and_validate(json.dumps(data),dict(fields=fields),[])[1])


    def setUp(self):
        self.library = Library.__new__(Library)
        self.library.path = Path("in-memory-test.db")
        self.db = self.library.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.execute("INSERT INTO settings VALUES('schema','1')")
        self.db.commit()
        self.addCleanup(self.db.close)

    def test_shared_session_lexical_and_ranked_parity(self):
        with self.db:
            for n in range(3):
                self.library.put('papers', str(n), str(n), f'https://example.org/{n}',
                                 [{'text': f'transformer load item {n}', 'page': n + 1}])
        args = dict(query='transformer', collection='papers', limit=1)
        self.assertEqual(SearchSession(self.library).search(**args)['results'],
                         self.library.search(**args)['results'])
        config = SimpleNamespace(enabled=True, top_k=2, candidates=3, device='cpu', max_pair_tokens=512)
        ranker = SimpleNamespace(config=config, score=lambda *_: dict(
            scores=[1.0, 3.0, 2.0], pair_tokens=[10, 10, 10], device='cpu', gpu_initialized=False))
        session = SearchSession(self.library, ranker, 'transformer')
        first = session.search(**args)
        self.assertTrue(first['rerank']['applied'])
        self.assertEqual(first['match_scope'], 'candidate_pool')
        self.assertEqual(first['next_offset'], 1)
        second = session.search(**args, offset=1)
        primed = SearchSession(self.library, ranker, 'transformer').search(**args, offset=1, prime=True)
        self.assertEqual(second['results'], primed['results'])
        with self.db:
            self.library.put('papers', '0', '0', 'https://example.org/0', [{'text': 'updated text'}])
        with self.assertRaisesRegex(ValueError, 'Library changed'):
            session.search(**args, offset=1)

    def test_common_catalogue_keeps_clipper_tag_origin_and_override(self):
        with TemporaryDirectory() as scratch:
            path = Path(scratch) / 'clips.db'
            self.library.path = Path(scratch) / 'library.db'
            with sqlite3.connect(path) as clips:
                clips.executescript("""
                    CREATE TABLE clips(id INTEGER PRIMARY KEY,title,captured_at,content_text);
                    INSERT INTO clips VALUES(1,'Tags test',1600000000,'Technical specifications.');
                    CREATE TABLE tags(id INTEGER PRIMARY KEY,name);
                    INSERT INTO tags VALUES(1,'AI');
                    CREATE TABLE clip_tags(clip_id,tag_id);
                    INSERT INTO clip_tags VALUES(1,1);
                """)
            clips.close()
            _migrate(self.library, apply=True)
            config = {'path': str(path), 'name': 'clips'}
            ingest_clipper(self.library, config)
            record = describe(self.db, 'clips', 1)
            self.assertEqual(record['metadata']['tags']['origin'], 'imported')
            identity = record['source']['source_uuid']
            set_field(self.db, 'clips', 1, 'tags', ['Artificial intelligence'], ['AI'], identity)
            with self.assertRaisesRegex(ValueError, 'changed since review'):
                set_field(self.db, 'clips', 1, 'tags', [], ['AI'], identity)
            ingest_clipper(self.library, config)
            self.assertEqual(describe(self.db, 'clips', 1)['metadata']['tags'],
                             {'value': ['Artificial intelligence'], 'status': 'accepted', 'origin': 'manual'})

    def test_undated_clip_matches_only_clip_filter(self):
        self.library.put('clips', '1', 'Title', 'https://example.org/doc.pdf',
                         [{'text': 'sample text'}], detail={'clip_id': '1'})
        self.assertEqual(self.library.search('sample', source_kind='webclip')['total_unique_passages'], 1)
        self.assertEqual(self.library.search('sample', source_kind='pdf')['total_unique_passages'], 0)

    def test_refresh_error_preserves_index(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            self.library.path = root / 'library.db'
            pdf = root / 'report.pdf'
            pdf.write_bytes(b'changed')
            self.library.put('docs', pdf.name, 'Report', str(pdf), [{'text': 'sample text'}])
            self.db.commit()

            def broken_extractor(*args):
                raise OSError('temporary failure')

            report = ingest_folder(self.library, {'name': 'docs', 'path': str(root)},
                                   extractor=broken_extractor)
            self.assertEqual(report['errors'], 1)
            self.assertEqual(self.library.search('sample')['total_unique_passages'], 1)
            self.assertIn('refresh_error', self.library.previous('docs', pdf.name)['detail'])

    def test_backfill_reactivates_matching_stale_job(self):
        example = Path(__file__).resolve().parents[1] / 'metadata-profile.example.json'
        if not example.exists():
            example = Path(__file__).resolve().parents[1] / 'publish/local-library-search/metadata-profile.example.json'
        self.library.path = Path('unused-library.db')
        connect = sqlite3.connect
        with patch('sqlite3.connect', side_effect=lambda _: connect(':memory:')):
            _migrate(self.library, apply=True)
        self.library.put('docs', '1', 'Report', 'report.pdf', [{'text': 'sample text'}])
        profile = load_profile(example)
        profile['name'] += BACKFILL_SUFFIX
        with self.db:
            job = enqueue(self.db, 1, register(self.db, profile))
            self.db.execute("UPDATE metadata_jobs SET status='stale' WHERE id=?", (job,))
        args = SimpleNamespace(limit=None, collection=[], profile=example, retry_incomplete=False)
        with patch('local_search.metadata.run_jobs', return_value={}) as run:
            result = backfill(self.library, {}, args)
        self.assertEqual(result['backfill']['reactivated'], 1)
        self.assertEqual(run.call_args.args[-1][0]['id'], job)
        self.assertEqual(run.call_args.args[-1][0]['status'], 'pending')

    def test_quick_refresh_skips_hash_and_verification_reads_file(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            self.library.path = root / 'library.db'
            (root / 'report.pdf').write_bytes(b'contents')
            config = {'name': 'docs', 'path': str(root)}
            def extractor(*args):
                return {'segments': [{'text': 'sample text'}]}
            first = ingest_folder(self.library, config, extractor=extractor)
            self.assertEqual(first['extracted'], 1)
            with patch('local_search.ingest.file_hash', side_effect=AssertionError('unexpected hash')):
                quick = ingest_folder(self.library, config, extractor=extractor)
            self.assertEqual(quick['unchanged'], 1)
            full = ingest_folder(self.library, dict(config, refresh_mode='full'), extractor=extractor)
            self.assertEqual(full['hashed'], 1)
            self.assertEqual(full['cached'], 1)

    def test_full_excerpt_that_fits_is_counted_once(self):
        from local_search.metadata import prepare
        from local_search.metadata_profile import validate_profile
        profile = validate_profile({'name': 'test', 'fields': [
            {'name': 'author', 'type': 'string', 'evidence': False},
        ]})
        text = 'Written by Sam'
        source = dict(source_id=1, title='Test', total_chars=len(text),
                      front=text, back=text, page_ranges=[])
        model = SimpleNamespace(context=4096, output=256)
        with patch.object(model, 'count', create=True, return_value=300) as count:
            _, excerpts = prepare(source, model, profile)
        self.assertEqual(excerpts[0]['text'], text)
        count.assert_called_once()

    def test_server_queue_uses_distinct_sessions_for_concurrent_jobs(self):
        from threading import Barrier
        from local_search.metadata_scheduler import run_claimed_jobs

        self.library.path = Path('unused-library.db')
        connect = sqlite3.connect
        with patch('sqlite3.connect', side_effect=lambda _: connect(':memory:')):
            _migrate(self.library, apply=True)
        example = Path(__file__).resolve().parents[1] / 'metadata-profile.example.json'
        if not example.exists():
            example = Path(__file__).resolve().parents[1] / 'publish/local-library-search/metadata-profile.example.json'
        with self.db:
            profile_hash = register(self.db, load_profile(example))
            for index in range(2):
                self.library.put('docs', str(index), 'Report', str(index), [{'text': f'text {index}'}])
                enqueue(self.db, index+1, profile_hash)
        jobs = [dict(row) for row in self.db.execute('SELECT * FROM metadata_jobs')]
        sources = {job['source_id']: dict(job, text_hash=job['content_hash']) for job in jobs}
        both_running = Barrier(2)
        adapters = []

        def load_model(config):
            adapter = SimpleNamespace()
            adapters.append(adapter)
            return adapter

        def extract(source, model, profile):
            both_running.wait(timeout=3)
            return {'status': 'unknown', 'attempts': []}

        with TemporaryDirectory() as temp:
            result = run_claimed_jobs(
                self.library, {'model': {'backend': 'server'}, 'metadata_concurrency': 2},
                SimpleNamespace(output_dir=temp), jobs, load_model=load_model, close_model=lambda model: None,
                model_key=lambda model: 'server', read_source=lambda path, ident: sources[ident], extract=extract,
                write_item=lambda directory, index, *args: index, write_summary=lambda *args: None,
            )
        self.assertEqual(result['results'], [1, 2])
        self.assertEqual(len(adapters), 2)
        self.assertIsNot(adapters[0], adapters[1])
        self.assertEqual([row[0] for row in self.db.execute('SELECT status FROM metadata_jobs')], ['unknown', 'unknown'])

    def test_ask_bounded_exploration_and_stalled_retrieval(self):
        import json
        from local_search.agent import ask

        class Model:
            context = 24000
            output = 500
            supports_output_budget = True

            def __init__(self, responses):
                self.responses = iter(responses)
                self.budgets = []

            def count(self, messages):
                return len(json.dumps(messages))//4

            def complete(self, messages, max_tokens=None):
                self.budgets.append(max_tokens)
                action, reason = next(self.responses)
                return {'reserved_total': self.count(messages)+self.output,
                        'choices': [{'text': json.dumps(action), 'finish_reason': reason}]}

        final = {'action': 'answer', 'answer': 'The library has no supporting evidence.', 'citations': []}
        bounded = Model([({}, 'length'), (final, 'stop')])
        result = ask(self.library, bounded, 'What is the result?', tool_output_tokens=128)
        self.assertEqual(bounded.budgets, [128, None])
        self.assertIn('no supporting evidence', result['answer'])

        searches = [({'action': 'search', 'query': term}, 'stop') for term in ('alpha', 'beta', 'gamma')]
        stalled = Model([*searches, (final, 'stop')])
        result = ask(self.library, stalled, 'What is the result?', effort='balanced')
        self.assertEqual(result['stop_reason'], 'retrieval_stall')
        self.assertEqual(len(stalled.budgets), 4)

    def test_uploaded_clipper_pdf_without_original_url(self):
        from hashlib import sha256
        from local_search.ingest import ingest_clipper
        from local_search.source_actions import source_context

        data = b'%PDF-1.7 synthetic attachment'
        digest = sha256(data).hexdigest()
        with TemporaryDirectory() as temp:
            root = Path(temp)
            clipper = root / 'clipper.db'
            db = sqlite3.connect(clipper)
            try:
                db.executescript("""
                    CREATE TABLE clips(id INTEGER, title TEXT, captured_at INTEGER, content_text TEXT);
                    CREATE TABLE assets(sha256 TEXT, mime TEXT, bytes BLOB, byte_size INTEGER);
                    CREATE TABLE clip_assets(clip_id INTEGER, filename TEXT, role TEXT, asset_sha TEXT);
                    INSERT INTO clips VALUES (1, 'Orchid', 1700000000, '');
                """)
                with db:
                    db.execute('INSERT INTO assets VALUES (?,?,?,?)', (digest,'application/pdf',data,len(data)))
                    db.execute('INSERT INTO clip_assets VALUES (?,?,?,?)', (1,'Report.pdf','pdf-primary',digest))
            finally:
                db.close()
            with Library(root/'library.db') as library:
                ingest_clipper(library, {'name':'clips','path':str(clipper)})
                location = library.search('Orchid')['results'][0]['locations'][0]
                context = source_context(dict(location,id=location['source_id']), library.path)
                self.assertEqual(context.kind, 'webclip')
                self.assertTrue(context.has_pdf)
                self.assertIsNone(context.url)
                self.assertEqual(context.pdf_bytes(), data)
                with context.pdf_path() as path:
                    self.assertEqual(path.name, 'Report.pdf')
                    self.assertEqual(path.read_bytes(), data)
                self.assertFalse(path.exists())

    def test_refresh_policies_skip_preserve_and_allow_explicit_refresh(self):
        from local_search.ingest import refresh

        with TemporaryDirectory() as temp:
            root = Path(temp)
            self.library.path = root / 'library.db'
            sources = [
                {'name':'archive','path':str(root/'offline'),'type':'folder','refresh_policy':'manual'},
                {'name':'active','path':str(root),'type':'folder','refresh_policy':'scheduled',
                 'refresh_interval_hours':168},
            ]
            self.library.put('archive','saved','Saved','saved.pdf',[{'text':'Archived text'}])
            self.db.commit()
            config = {'sources':sources}
            first = refresh(self.library,config)
            self.assertEqual(first[0]['refresh_status'],'skipped_by_policy')
            self.assertIsNotNone(first[1]['last_checked'])
            second = refresh(self.library,config)
            self.assertTrue(all(item['refresh_status']=='skipped_by_policy' for item in second))
            self.assertEqual(len(self.library.search('Archived')['results']),1)
            selected = refresh(self.library,config,selected=['archive'])
            self.assertEqual(len(selected),1)
            self.assertIn('error',selected[0])
            self.assertIsNone(selected[0]['last_checked'])
            self.assertEqual(len(self.library.search('Archived')['results']),1)
