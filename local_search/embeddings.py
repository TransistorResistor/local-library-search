"""Opt-in section retrieval using a local OpenAI-compatible embedding server."""
import hashlib
import json
import math
import re
import struct
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from .inference_server import NoRedirect


def settings(config):
    options = config.get('embeddings', {})
    return options, sorted(s['name'] for s in config['sources'] if s.get('section_embeddings', False))


def embed(options, inputs):
    request = Request(options['url'], json.dumps(dict(model=options['model'], input=inputs)).encode(),
                      {'Content-Type': 'application/json'})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=options.get('timeout', 30)) as response:
        data = sorted(json.load(response)['data'], key=lambda item: item['index'])
    if [item['index'] for item in data] != list(range(len(inputs))):
        raise ValueError('Embedding server returned an unexpected set of indices')
    vectors = []
    for item in data:
        vector = item['embedding']
        norm = math.sqrt(sum(value * value for value in vector))
        if not norm or not math.isfinite(norm):
            raise ValueError('Embedding server returned an invalid vector')
        vectors.append(struct.pack(f'<{len(vector)}f', *(value / norm for value in vector)))
    return vectors


def runtime_options(library, config, options, key):
    if not options.get('gguf_path'):
        return options
    from .embedding_server import EmbeddingServer, launcher_options
    runtime_key = (key, launcher_options(config))
    if getattr(library, 'embedding_server_key', None) != runtime_key:
        library.close_embedding_server()
        library.embedding_server = EmbeddingServer(options['gguf_path'], *runtime_key[1])
        library.embedding_server_key = runtime_key
    return {**options, 'url': library.embedding_server.base + '/v1/embeddings',
            'model': 'local-embedding'}


def model_key(options):
    if options.get('gguf_path'):
        model = Path(options['gguf_path'])
        stat = model.stat()
        return json.dumps([str(model), stat.st_size, stat.st_mtime_ns, options.get('revision', ''),
                           options.get('server_executable') or 'llama-cpp-python'])
    return json.dumps([options['url'], options['model'], options.get('revision', '')])


def windows(text, structure):
    sections = json.loads(structure)
    spans = [(0, '', len(text))]
    if sections:
        headings = {item['start_char']: item['title'] for item in sections
                    if 0 <= item['start_char'] < len(text)}
        boundaries = sorted(set(headings) | {0, len(text)})
        spans = [(start, headings.get(start, ''), end) for start, end in zip(boundaries, boundaries[1:])]
    for start, heading, end in spans:
        for position in range(start, end, 2000):
            stop = min(end, position + 2000)
            body = text[position:stop].strip()
            if body:
                yield position, stop, (heading + '\n\n' + body if heading else body)


def update(library, config, selected=None):
    options, enabled = settings(config)
    if selected and set(selected) - set(enabled):
        raise ValueError('Select configured sources with section_embeddings enabled')
    if not enabled:
        return []
    key = model_key(options)
    reports = []
    db = library.db
    for collection in (selected or enabled):
        report = dict(collection=collection, embedded=0, reused=0, sections=0)
        rows = db.execute("""SELECT s.id,s.doc_id,d.text_hash,d.text,
                coalesce(json_extract(s.detail,'$.sections'),'[]') AS structure
                FROM sources s JOIN documents d ON d.id=s.doc_id
                WHERE s.collection=? AND s.status='indexed' ORDER BY s.id""", (collection,))
        for row in rows:
            existing = {r['text_hash']:r['vector'] for r in db.execute(
                'SELECT text_hash,vector FROM section_vectors WHERE source_id=? AND model=?',
                (row['id'], key))}
            pending = []
            for start, end, text in windows(row['text'], row['structure']):
                digest = hashlib.sha256(text.encode()).hexdigest()
                pending.append((start, end, digest, text))
            missing = {digest:text for _,_,digest,text in pending if digest not in existing}
            items = list(missing.items())
            for index in range(0, len(items), 16):
                batch = items[index:index+16]
                vectors = embed(runtime_options(library,config,options,key), [text for _, text in batch])
                existing.update((digest, vector) for (digest,_),vector in zip(batch,vectors))
            with db:
                db.execute('DELETE FROM section_vectors WHERE source_id=?', (row['id'],))
                db.executemany('INSERT INTO section_vectors VALUES (?,?,?,?,?,?,?,?)',
                    ((row['id'],key,row['text_hash'],row['structure'],start,end,digest,existing[digest])
                     for start,end,digest,_ in pending))
            report['sections'] += len(pending)
            report['embedded'] += len(items)
            report['reused'] += len(pending)-len(items)
        reports.append(report)
    return reports


def candidates(library, relevance, limit, exclude, *, config, date_field='added_at',
               after=None, before=None, collection=None, source_kind=None, **unused):
    from heapq import nlargest
    options, enabled = settings(config)
    if not enabled or not limit:
        return []
    db = library.db
    where, params = library.search_filter(date_field, after, before, collection, source_kind)
    marks = ','.join('?' for _ in enabled)
    key = model_key(options)
    rows = db.execute(f"""SELECT s.id source_id,s.doc_id,s.title,s.locator,s.collection,
            s.added_at,s.added_basis,s.modified_at,s.published_at,s.date_precision,
            v.start_char,v.end_char,v.vector
        FROM section_vectors v JOIN sources s ON s.id=v.source_id
        JOIN documents d ON s.doc_id=d.id AND d.text_hash=v.doc_hash
        WHERE {where} AND s.status='indexed' AND v.model=? AND s.collection IN ({marks})
        AND v.structure=coalesce(json_extract(s.detail,'$.sections'),'[]')""",
        (*params, key, *enabled))
    first = rows.fetchone()
    if first is None:
        return []
    from itertools import chain
    query, = embed(runtime_options(library,config,options,key), [relevance[:2000]])
    layout = struct.Struct(f'<{len(query)//4}f')
    query_values = layout.unpack(query)
    scored = ((sum(a*b for a,b in zip(query_values, layout.unpack(row['vector']))), row)
              for row in chain([first], rows) if len(row['vector']) == len(query))
    terms = set(re.findall(r'\w+', relevance.casefold()))
    seen = set(exclude)
    results = []
    for score, row in nlargest(limit*8, scored, key=lambda item:item[0]):
        passages = db.execute("""SELECT p.id,p.text,l.page,l.start_char,l.end_char
            FROM locations l JOIN passages p ON p.id=l.passage_id
            WHERE l.doc_id=? AND l.start_char<? AND l.end_char>?
            ORDER BY l.start_char""", (row['doc_id'],row['end_char'],row['start_char']))
        best = max((p for p in passages if p['id'] not in seen), default=None,
                   key=lambda p:len(terms.intersection(re.findall(r'\w+',p['text'].casefold()))))
        if best is None:
            continue
        seen.add(best['id'])
        location = {k:row[k] for k in row.keys() if k not in ('vector','start_char','end_char')}
        location.update(page=best['page'],start_char=best['start_char'],end_char=best['end_char'])
        results.append(dict(passage_id=best['id'],text=best['text'],locations=[location],
                            newest=row[date_field],location_count=1,matched_via='semantic',
                            semantic_score=score))
        if len(results) >= limit:
            break
    return results
