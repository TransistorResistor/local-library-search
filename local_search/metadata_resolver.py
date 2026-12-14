"""Resolve source-specific metadata for review and source actions."""
import json

from .metadata_store import migrated


EFFECTIVE_STATUSES = ('accepted', 'extracted')
PROTECTED_STATUSES = (*EFFECTIVE_STATUSES, 'needs_review')


def imported_fields(source):
    return {name: value for name, value in json.loads(source['detail']).get('imported_metadata', {}).items()
            if name not in source.keys()}


def resolve_metadata(db, source):
    """Return effective fields with their stored representation and origin."""
    fields = {}
    identity = source['source_uuid'] if 'source_uuid' in source.keys() else None
    enabled = identity is not None and migrated(db)
    if enabled:
        rows = db.execute(
            """SELECT * FROM metadata_values WHERE source_uuid=? AND content_hash=?
                   AND status IN (?,?)""",
            (identity, source['text_hash'], *EFFECTIVE_STATUSES),
        )
        for row in rows:
            fields[row['field']] = {**dict(row), 'value': json.loads(row['value'])}
    for field, value in imported_fields(source).items():
        fields[field] = {'value': value, 'origin': 'imported', 'status': 'imported'}
    if enabled:
        for row in db.execute('SELECT field,value FROM metadata_overrides WHERE source_uuid=?', (identity,)):
            fields[row['field']] = {'value': json.loads(row['value']), 'origin': 'manual', 'status': 'accepted'}
    return fields


def plain_value(field):
    value = field['value']
    if field['origin'] != 'imported' and isinstance(value, dict) and 'value' in value:
        return value['value']
    return value


BACKFILL_SUFFIX = ' [missing fields]'


def protected_fields(db, source_id, exclude_job=None, include_attempts=True):
    row = db.execute(
        'SELECT s.*,d.text_hash FROM sources s JOIN documents d ON d.id=s.doc_id WHERE s.id=?',
        (source_id,),
    ).fetchone()
    if row is None:
        return set()
    if not migrated(db):
        return set(imported_fields(row))
    source = {'source_id': source_id, 'source_uuid': row['source_uuid'], 'text_hash': row['text_hash']}
    coverage, records = backfill_coverage(db, [source], include_jobs=include_attempts)
    blocked = coverage.get(source_id, set())
    for job in records.get(source_id, ()):
        if job['id'] != exclude_job:
            blocked.update(field['name'] for field in json.loads(job['definition'])['fields'])
    return blocked


def backfill_coverage(db, batch, include_jobs=True):
    """Fetch field protection and candidate jobs for a bounded batch."""
    ids = [source['source_id'] for source in batch]
    placeholders = ','.join('?' for _ in ids)
    current = {row['id']: row for row in db.execute(
        f"""SELECT s.*, d.text_hash FROM sources s JOIN documents d ON d.id=s.doc_id
             WHERE s.id IN ({placeholders}) AND s.status='indexed'""", ids)}
    coverage = {}
    for source in batch:
        ident = source['source_id']
        row = current.get(ident)
        if row is None or (row['source_uuid'], row['text_hash']) != (source['source_uuid'], source['text_hash']):
            continue
        coverage[ident] = set(imported_fields(row))
    for row in db.execute(
        f"""SELECT s.id, v.field FROM metadata_values v JOIN sources s ON s.source_uuid=v.source_uuid
             JOIN documents d ON d.id=s.doc_id AND d.text_hash=v.content_hash
             WHERE s.id IN ({placeholders}) AND v.status IN (?,?,?)
             UNION ALL SELECT s.id,o.field FROM metadata_overrides o JOIN sources s ON s.source_uuid=o.source_uuid
             WHERE s.id IN ({placeholders})""", [*ids, *PROTECTED_STATUSES, *ids]):
        if row[0] in coverage:
            coverage[row[0]].add(row[1])
    records = {}
    if not include_jobs:
        return coverage, records
    for row in db.execute(
        f"""SELECT j.*, s.id AS current_id, p.definition FROM sources s JOIN documents d ON s.doc_id=d.id
             JOIN metadata_jobs j ON j.source_uuid=s.source_uuid AND j.content_hash=d.text_hash
             JOIN metadata_profiles p ON p.hash=j.profile_hash WHERE s.id IN ({placeholders})
             AND j.status IN ('pending','running','unknown','failed') ORDER BY j.created_at""",ids):
        records.setdefault(row['current_id'], []).append(row)
    return coverage, records
