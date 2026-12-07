"""Resolve source-specific metadata for review and source actions."""
import json

from .metadata_store import migrated


def resolve_metadata(db, source):
    """Return effective fields with their stored representation and origin."""
    fields = {}
    identity = source['source_uuid'] if 'source_uuid' in source.keys() else None
    enabled = identity is not None and migrated(db)
    if enabled:
        rows = db.execute(
            """SELECT * FROM metadata_values WHERE source_uuid=? AND content_hash=?
                   AND status IN ('accepted','extracted')""",
            (identity, source['text_hash']),
        )
        for row in rows:
            fields[row['field']] = {**dict(row), 'value': json.loads(row['value'])}
    for field, value in json.loads(source['detail']).get('imported_metadata', {}).items():
        if field not in source.keys():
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
    blocked = set(resolve_metadata(db, row))
    if not migrated(db):
        return blocked
    blocked.update(record[0] for record in db.execute(
        "SELECT field FROM metadata_values WHERE source_uuid=? AND content_hash=? AND status='needs_review'",
        (row['source_uuid'], row['text_hash']),
    ))
    if include_attempts:
        for job in db.execute(
            '''SELECT j.id,j.status,p.definition FROM metadata_jobs j
               JOIN metadata_profiles p ON p.hash=j.profile_hash
               WHERE j.source_uuid=? AND j.content_hash=?
               AND j.status IN ('pending','running','unknown','failed')''',
            (row['source_uuid'], row['text_hash']),
        ):
            if job['id'] != exclude_job:
                blocked.update(field['name'] for field in json.loads(job['definition'])['fields'])
    return blocked
