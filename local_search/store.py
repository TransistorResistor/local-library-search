"""Persistent FTS5 index with canonical documents, passages and source occurrences."""
import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from .sqlite_paths import network_path
from .query import compile_query
from .document_structure import section_at


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def canonical(text):
    return ' '.join(unicodedata.normalize('NFKC', text).split())


def sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


SCHEMA = '''
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY, text_hash TEXT UNIQUE NOT NULL, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources(
 id INTEGER PRIMARY KEY, collection TEXT NOT NULL, source_key TEXT NOT NULL,
 doc_id INTEGER REFERENCES documents(id), title TEXT NOT NULL, locator TEXT NOT NULL,
 byte_hash TEXT, added_at TEXT, added_basis TEXT, modified_at TEXT, published_at TEXT,
 date_precision TEXT, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
 status TEXT NOT NULL, detail TEXT NOT NULL, UNIQUE(collection,source_key));
CREATE TABLE IF NOT EXISTS section_vectors(
 source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
 model TEXT NOT NULL, doc_hash TEXT NOT NULL, structure TEXT NOT NULL,
 start_char INTEGER NOT NULL, end_char INTEGER NOT NULL, text_hash TEXT NOT NULL,
 vector BLOB NOT NULL, PRIMARY KEY(source_id,model,start_char));
CREATE INDEX IF NOT EXISTS sources_doc ON sources(doc_id);
CREATE INDEX IF NOT EXISTS sources_dates ON sources(added_at,published_at);
CREATE VIRTUAL TABLE IF NOT EXISTS title_fts USING fts5(title,tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS passages(id INTEGER PRIMARY KEY,text_hash TEXT UNIQUE NOT NULL,text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS locations(doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
 passage_id INTEGER NOT NULL REFERENCES passages(id),page INTEGER,start_char INTEGER NOT NULL,end_char INTEGER NOT NULL,
 PRIMARY KEY(doc_id,start_char));
CREATE INDEX IF NOT EXISTS locations_passage ON locations(passage_id,doc_id);
CREATE VIRTUAL TABLE IF NOT EXISTS passage_fts USING fts5(text,tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS extraction_cache(byte_hash TEXT NOT NULL,policy TEXT NOT NULL,result TEXT NOT NULL,
 PRIMARY KEY(byte_hash,policy));
'''


class Library:
    def __init__(self, path, cache_mb=32):
        started=time.perf_counter()
        cache_mb=int(cache_mb)
        if not 1<=cache_mb<=1024:raise ValueError('Database cache must be 1..1024 MiB per connection')
        self.path=Path(path).resolve()
        if network_path(self.path):raise ValueError('The active search library must be on local storage; network paths are only supported as clipper sources')
        self.path.parent.mkdir(parents=True,exist_ok=True)
        from .library_guard import LibraryGuard
        self.guard=LibraryGuard(self.path);self.closed=False
        try:self._open(cache_mb,started)
        except BaseException:self.close();raise

    def _open(self,cache_mb,started):
        self.db=sqlite3.connect(self.path,timeout=30)
        self.db.row_factory=sqlite3.Row
        self.db.execute(f'PRAGMA cache_size={-cache_mb*1024}')
        self.db.execute('PRAGMA foreign_keys=ON')
        tables={r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        self.metadata_enabled='metadata_info' in tables
        if self.metadata_enabled:
            metadata_version=self.db.execute("SELECT value FROM metadata_info WHERE key='schema'").fetchone()
            if not metadata_version or metadata_version[0]!='1':
                self.db.close();raise ValueError('Unsupported metadata schema; upgrade the application before writing')
        if tables:
            owned=self.db.execute("SELECT value FROM settings WHERE key='schema'").fetchone() if 'settings' in tables else None
            if not owned or owned[0] not in ('1','2'):
                self.db.close();raise ValueError('Destination is not a local_search library; choose a new database file')
        # Current libraries need no writes or full title-index scan on query opens.
        if tables and 'title_fts' in tables:
            self.setup_seconds=time.perf_counter()-started
            return
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript(SCHEMA)
        version=self.db.execute("SELECT value FROM settings WHERE key='schema'").fetchone()
        if version and version[0] not in ('1','2'):raise ValueError('Unsupported library schema')
        self.db.execute("INSERT OR IGNORE INTO settings VALUES('schema','1')")
        self.db.execute('INSERT INTO title_fts(rowid,title) SELECT id,title FROM sources WHERE id NOT IN (SELECT rowid FROM title_fts)')
        self.db.commit()
        self.setup_seconds=time.perf_counter()-started

    def close_embedding_server(self):
        server=getattr(self,'embedding_server',None)
        self.embedding_server=None
        self.embedding_server_key=None
        if server is not None:
            server.close()

    def close(self):
        self.close_embedding_server()
        if hasattr(self,'db'):self.db.close()
        if hasattr(self,'guard'):self.guard.close()
        self.closed=True
    def __enter__(self):return self
    def __exit__(self,*exc):self.close()

    def previous(self,collection,key):
        row=self.db.execute('SELECT * FROM sources WHERE collection=? AND source_key=?',(collection,key)).fetchone()
        return dict(row) if row else None

    def put(self, collection, key, title, locator, segments, byte_hash=None, added_at=None,
            added_basis=None, modified_at=None, published_at=None, date_precision=None,
            status='indexed',detail=None):
        now=utc_now();previous=self.previous(collection,key)
        first=previous['first_seen'] if previous else now
        if not added_at:added_at=previous['added_at'] if previous else first;added_basis=previous['added_basis'] if previous else 'index_first_seen'
        text='\n\n'.join(s['text'] for s in segments)
        doc_id=None
        if status=='indexed' and text.strip():
            # Keep original page/offset geometry. Different layouts still share indexed passages.
            text_hash=sha(json.dumps(segments,ensure_ascii=False,sort_keys=True))
            row=self.db.execute('SELECT id FROM documents WHERE text_hash=?',(text_hash,)).fetchone()
            if row:doc_id=row[0]
            else:
                doc_id=self.db.execute('INSERT INTO documents(text_hash,text) VALUES(?,?)',(text_hash,text)).lastrowid
                offset=0
                for segment in segments:
                    body=segment['text']
                    # Paragraph boundaries allow repeated paragraphs to collapse across different files.
                    for match in re.finditer(r'\S(?:.*?\S)?(?=\n\s*\n|\Z)',body,re.S):
                        block=match.group(); words=list(re.finditer(r'\S+',block))
                        for start in range(0,len(words),220):
                            first_word=words[start].start();last_word=words[min(start+220,len(words))-1].end()
                            raw=block[first_word:last_word];normalized=canonical(raw);h=sha(normalized)
                            row=self.db.execute('SELECT id FROM passages WHERE text_hash=?',(h,)).fetchone()
                            if row:pid=row[0]
                            else:
                                pid=self.db.execute('INSERT INTO passages(text_hash,text) VALUES(?,?)',(h,normalized)).lastrowid
                                self.db.execute('INSERT INTO passage_fts(rowid,text) VALUES(?,?)',(pid,normalized))
                            self.db.execute('INSERT INTO locations VALUES(?,?,?,?,?)',(doc_id,pid,segment.get('page'),offset+match.start()+first_word,offset+match.start()+last_word))
                    offset+=len(body)+2
        elif status=='indexed':status='skipped';detail={'reason':'empty text'}
        self.db.execute('''INSERT INTO sources(collection,source_key,doc_id,title,locator,byte_hash,added_at,added_basis,
          modified_at,published_at,date_precision,first_seen,last_seen,status,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
          ON CONFLICT(collection,source_key) DO UPDATE SET doc_id=excluded.doc_id,title=excluded.title,locator=excluded.locator,
          byte_hash=excluded.byte_hash,added_at=excluded.added_at,added_basis=excluded.added_basis,modified_at=excluded.modified_at,
          published_at=excluded.published_at,date_precision=excluded.date_precision,last_seen=excluded.last_seen,status=excluded.status,detail=excluded.detail''',
          (collection,key,doc_id,title,locator,byte_hash,added_at,added_basis,modified_at,published_at,date_precision,first,now,status,json.dumps(detail or {},ensure_ascii=False)))
        source_id=self.db.execute('SELECT id FROM sources WHERE collection=? AND source_key=?',(collection,key)).fetchone()[0]
        self.db.execute('DELETE FROM title_fts WHERE rowid=?',(source_id,))
        self.db.execute('INSERT INTO title_fts(rowid,title) VALUES(?,?)',(source_id,title))
        return doc_id

    def prune(self,collection,seen):
        # Only called after a complete, successful source traversal.
        removed=0
        for row in self.db.execute('SELECT id,source_key FROM sources WHERE collection=?',(collection,)).fetchall():
            if row['source_key'] not in seen:
                self.db.execute('DELETE FROM title_fts WHERE rowid=?',(row['id'],))
                self.db.execute('DELETE FROM sources WHERE id=?',(row['id'],));removed+=1
        self.gc();return removed

    def gc(self):
        self.db.execute('DELETE FROM documents WHERE id NOT IN (SELECT doc_id FROM sources WHERE doc_id IS NOT NULL)')
        orphan=[r[0] for r in self.db.execute('SELECT id FROM passages WHERE id NOT IN (SELECT passage_id FROM locations)')]
        for pid in orphan:
            self.db.execute('DELETE FROM passage_fts WHERE rowid=?',(pid,));self.db.execute('DELETE FROM passages WHERE id=?',(pid,))
        self.db.execute('DELETE FROM extraction_cache WHERE byte_hash NOT IN (SELECT byte_hash FROM sources WHERE byte_hash IS NOT NULL)')

    def status(self):
        return dict(documents=self.db.execute('SELECT count(*) FROM documents').fetchone()[0],
                    unique_passages=self.db.execute('SELECT count(*) FROM passages').fetchone()[0],
                    passage_occurrences=self.db.execute('SELECT count(*) FROM locations').fetchone()[0],
                    sources=[dict(r) for r in self.db.execute('SELECT collection,status,count(*) AS count FROM sources GROUP BY collection,status')])

    def catalog(self,offset=0,limit=20,status=None,title_query=None,input_mode='advanced'):
        offset=max(0,int(offset));limit=max(1,min(50,int(limit)))
        clauses=['status=?'] if status else [];params=[status] if status else []
        if title_query is not None:
            title_query=compile_query(title_query,input_mode)
            clauses.append('id IN (SELECT rowid FROM title_fts WHERE title_fts MATCH ?)');params.append(title_query)
        where='WHERE '+' AND '.join(clauses) if clauses else ''
        return [dict(r) for r in self.db.execute(f'SELECT id,doc_id,title,locator,collection,added_at,added_basis,modified_at,published_at,date_precision,status,detail FROM sources {where} ORDER BY id LIMIT ? OFFSET ?',params+[limit,offset])]

    def sources_for(self,doc_id):
        return [dict(r) for r in self.db.execute('SELECT id,title,locator,collection,added_at,added_basis,modified_at,published_at,date_precision FROM sources WHERE doc_id=? ORDER BY added_at DESC,id',(doc_id,))]

    @staticmethod
    def date_filter(date_field,after,before,collection):
        if date_field not in ('added_at','modified_at','published_at'):raise ValueError('Invalid date field')
        clauses=["s.status='indexed'"];params=[]
        for op,value in [('>=',after),('<',before)]:
            if value:
                if not isinstance(value,str):raise ValueError('Date filters must be ISO date strings')
                # A date means UTC midnight; before is exclusive.
                parsed=datetime.fromisoformat(value.replace('Z','+00:00'))
                if parsed.tzinfo is None:parsed=parsed.replace(tzinfo=timezone.utc)
                clauses.append(f's.{date_field}{op}?');params.append(parsed.astimezone(timezone.utc).isoformat(timespec='seconds'))
        if collection:clauses.append('s.collection=?');params.append(collection)
        return ' AND '.join(clauses),params

    def search_filter(self, date_field, after, before, collection, source_kind):
        where,params=self.date_filter(date_field,after,before,collection)
        if source_kind not in (None,'pdf','webclip'):
            raise ValueError('Unknown source type')
        if source_kind == 'webclip':
            where += " AND (s.added_basis='clipper_captured_at' OR json_extract(s.detail,'$.clip_id') IS NOT NULL)"
        elif source_kind == 'pdf':
            where += " AND s.added_basis IS NOT 'clipper_captured_at' AND json_extract(s.detail,'$.clip_id') IS NULL AND lower(s.locator) LIKE '%.pdf'"
        return where, params

    def heading_candidates(self, query, limit, exclude, *, date_field='added_at',
                           after=None, before=None, collection=None, source_kind=None, **options):
        """Match section titles and return a small set of exact passage occurrences."""
        from contextlib import closing
        from .query import supports_heading_expansion
        if not supports_heading_expansion(query):
            return []
        where, params = self.search_filter(date_field, after, before, collection, source_kind)
        sources = self.db.execute(f"""SELECT s.id,s.doc_id,s.title,s.locator,s.collection,
            s.added_at,s.added_basis,s.modified_at,s.published_at,s.date_precision,
            json_extract(s.detail,'$.sections') AS sections,
            json_extract(s.detail,'$.refresh_error') AS refresh_error
            FROM sources s WHERE {where} AND s.doc_id IS NOT NULL
            AND json_type(s.detail,'$.sections')='array'""", params)
        entries = []

        def titles():
            for row in sources:
                source = dict(row)
                sections = json.loads(source.pop('sections'))
                for section in sections:
                    entries.append((source, sections, section))
                    yield (section['title'],)

        # A disposable index avoids migrations and keeps expanded matches out of passage FTS.
        with closing(sqlite3.connect(':memory:')) as headings:
            headings.execute("CREATE VIRTUAL TABLE heading_fts USING fts5(title, tokenize='porter unicode61')")
            headings.executemany("INSERT INTO heading_fts(title) VALUES (?)", titles())
            matches = headings.execute("""SELECT rowid FROM heading_fts WHERE heading_fts MATCH ?
                ORDER BY bm25(heading_fts),rowid LIMIT ?""", (query, max(12, limit*4))).fetchall()
        seen = set(exclude)
        results = []
        for (ident,) in matches:
            source, sections, section = entries[ident-1]
            passages = self.db.execute("""SELECT p.id,p.text,l.page,l.start_char,l.end_char
                FROM locations l JOIN passages p ON p.id=l.passage_id
                WHERE l.doc_id=? AND l.start_char>=? AND l.start_char<? AND l.end_char<=?
                ORDER BY l.start_char LIMIT 6""",
                (source['doc_id'], section['start_char'], section['end_char'], section['end_char']))
            added = 0
            for row in passages:
                if row['id'] in seen or canonical(row['text']).casefold() == canonical(section['title']).casefold():
                    continue
                seen.add(row['id'])
                actual_section = section_at(sections, row['start_char'], row['end_char'])
                location = dict(source, section=actual_section or section, page=row['page'],
                                start_char=row['start_char'], end_char=row['end_char'])
                location['source_id'] = location.pop('id')
                results.append(dict(passage_id=row['id'], text=row['text'], locations=[location],
                                    newest=source[date_field], location_count=1, matched_via='heading',
                                    matched_heading=section['title']))
                added += 1
                if len(results) >= limit:
                    return results
                if added == 2:
                    break
        return results

    def search(self,query=None,limit=5,offset=0,date_field='added_at',after=None,before=None,collection=None,sort='relevance',exact_count=True,input_mode='advanced',*,source_kind=None,**structured):
        started=time.perf_counter()
        query=compile_query(query,input_mode,**structured)
        if collection is not None and not isinstance(collection,str):raise ValueError('collection must be a string')
        if sort not in ('relevance','newest'):raise ValueError('sort must be relevance or newest')
        limit=max(1,min(20,int(limit)));offset=max(0,int(offset))
        where,params=self.search_filter(date_field,after,before,collection,source_kind)
        base=f'''FROM passage_fts JOIN passages p ON p.id=passage_fts.rowid
        WHERE passage_fts MATCH ? AND EXISTS(SELECT 1 FROM locations l JOIN sources s ON s.doc_id=l.doc_id
        WHERE l.passage_id=p.id AND {where})'''
        count=self.db.execute('SELECT count(*) '+base,[query]+params).fetchone()[0] if exact_count else None
        counted=time.perf_counter()
        date_expr=f'(SELECT max(s.{date_field}) FROM locations l JOIN sources s ON s.doc_id=l.doc_id WHERE l.passage_id=p.id AND {where})'
        order='newest DESC,rank,p.id' if sort=='newest' else 'rank,p.id'
        selected_date=f',{date_expr} AS newest' if sort=='newest' else ''
        ranking_params=(params if selected_date else [])+[query]+params+[limit+1,offset]
        rows=self.db.execute(
            f"SELECT p.id,p.text,bm25(passage_fts) AS rank{selected_date} "+base+
            f' ORDER BY {order} LIMIT ? OFFSET ?',ranking_params).fetchall()
        has_more=len(rows)>limit
        rows=rows[:limit]
        ranked=time.perf_counter()
        locations={}
        if rows:
            ids=[row['id'] for row in rows]
            placeholders=','.join('?' for _ in ids)
            for row in self.db.execute(f"""
                WITH matched AS (
                    SELECT l.passage_id,l.doc_id,l.page,l.start_char,l.end_char,
                           s.id AS source_id,s.title,s.locator,s.added_at,s.added_basis,
                           s.modified_at,s.published_at,s.date_precision,s.collection,
                           json_extract(s.detail,'$.refresh_error') AS refresh_error,
                           count(*) OVER (PARTITION BY l.passage_id) AS location_count,
                           row_number() OVER (PARTITION BY l.passage_id
                               ORDER BY s.{date_field} DESC,s.id,l.start_char) AS position
                    FROM locations l JOIN sources s ON s.doc_id=l.doc_id
                    WHERE l.passage_id IN ({placeholders}) AND {where}
                )
                SELECT * FROM matched WHERE position<=20 ORDER BY passage_id,position
                """,ids+params):
                item=dict(row)
                passage=item.pop('passage_id')
                total=item.pop('location_count')
                item.pop('position')
                locations.setdefault(passage,(total,[]))[1].append(item)
        hits=[]
        source_ids = {location['source_id'] for _, items in locations.values() for location in items}
        outlines = {}
        if source_ids:
            placeholders = ','.join('?' for _ in source_ids)
            outlines = {row[0]: json.loads(row[1]) for row in self.db.execute(
                f"""SELECT id,json_extract(detail,'$.sections') FROM sources
                    WHERE id IN ({placeholders}) AND json_type(detail,'$.sections')='array'""",
                list(source_ids))}
        for row in rows:
            total,locs=locations.get(row['id'],(0,[]))
            for loc in locs:
                section = section_at(outlines.get(loc['source_id'], []), loc['start_char'], loc['end_char'])
                if section:
                    loc['section'] = section
            newest=row['newest'] if selected_date else (locs[0][date_field] if locs else None)
            hits.append(dict(passage_id=row['id'],text=row['text'],rank=row['rank'],
                             newest=newest,locations=locs,location_count=total))
        return dict(query=query,total_unique_passages=count,results=hits,next_offset=offset+len(hits) if has_more else None,
                    timings=dict(count_seconds=counted-started,rank_seconds=ranked-counted,metadata_seconds=time.perf_counter()-ranked,total_seconds=time.perf_counter()-started),
                    date_field=date_field,date_note='Date added/captured is not publication date. Missing dates are excluded by date filters.')

    def read(self,doc_id,start_char=0,count_chars=4000):
        row=self.db.execute('SELECT text FROM documents WHERE id=?',(int(doc_id),)).fetchone()
        if not row:raise ValueError('Unknown document')
        start=max(0,int(start_char));count=max(1,min(16000,int(count_chars)));text=row[0];end=min(len(text),start+count)
        return dict(doc_id=doc_id,start_char=start,end_char=end,total_chars=len(text),text=text[start:end],
                    next_start=end if end<len(text) else None,sources=self.sources_for(doc_id)[:20])

    def context(self,passage_id,doc_id=None,radius_chars=1000,*,source_id=None,start_char=None):
        source = None
        if source_id is not None:
            source_id = int(source_id)
            source = self.db.execute('SELECT doc_id,detail FROM sources WHERE id=?',(source_id,)).fetchone()
            if not source or source['doc_id'] is None or (doc_id is not None and int(doc_id) != source['doc_id']):
                raise ValueError('Source does not match the indexed document')
            doc_id = source['doc_id']
        if doc_id is None:
            candidates=[r[0] for r in self.db.execute('SELECT DISTINCT doc_id FROM locations WHERE passage_id=? ORDER BY doc_id LIMIT 21',(int(passage_id),))]
            if len(candidates)>1:raise ValueError('This repeated passage has different document contexts. Choose doc_id from your search result: '+str(candidates[:20]))
        sql='SELECT * FROM locations WHERE passage_id=?';params=[int(passage_id)]
        if doc_id is not None:sql+=' AND doc_id=?';params.append(int(doc_id))
        if start_char is not None:sql+=' AND start_char=?';params.append(int(start_char))
        row=self.db.execute(sql+' ORDER BY doc_id,start_char LIMIT 1',params).fetchone()
        if not row:raise ValueError('Unknown passage/document location')
        radius=max(0,min(6000,int(radius_chars)))
        start = max(0, row['start_char'] - radius)
        end = row['end_char'] + radius
        section = None
        if source:
            section = section_at(json.loads(source['detail']).get('sections', []),
                                 row['start_char'], row['end_char'])
            if section:
                start = max(start, section['start_char'])
                end = min(end, section['end_char'])
        result = self.read(row['doc_id'], start, end-start)
        if source_id is not None:
            result['sources'] = [dict(source, page=row['page']) for source in self.sources_for(row['doc_id'])
                                 if source['id'] == source_id]
        if section:
            result['section'] = section
        result.update(passage_id=passage_id,page=row['page'])
        return result
