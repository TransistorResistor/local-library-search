"""Shared metadata view over the existing library and its imported sources."""
import json
import time

from .metadata_profile import canonical
from .metadata_resolver import plain_value, resolve_metadata
from .metadata_store import migrated


FIELDS = {
    'publisher': 'text',
    'originator': 'text',
    'acquisition': 'text',
    'document_type': 'text',
    'maturity': 'text',
    'currency': 'text',
    'evidential_role': 'text',
    'keywords': 'terms',
    'tags': 'terms',
}


def source_record(db, collection, source_key):
    row = db.execute("""SELECT s.*, d.text_hash FROM sources s
        LEFT JOIN documents d ON d.id=s.doc_id
        WHERE s.collection=? AND s.source_key=?""", (collection, str(source_key))).fetchone()
    if row is None:
        raise ValueError('Source not found. Check the collection and source key or refresh the source.')
    return row


def describe(db, collection, source_key):
    row = source_record(db, collection, source_key)
    resolved = resolve_metadata(db, row)
    detail = json.loads(row['detail'])
    identity = row['source_uuid'] if 'source_uuid' in row.keys() else None
    return {
        'source': {**{field: row[field] for field in ('id', 'collection', 'source_key', 'title',
                    'locator', 'text_hash', 'added_at', 'published_at', 'date_precision', 'status')},
                   'source_uuid': identity, 'clip_id': detail.get('clip_id')},
        'metadata': {name: {'value': plain_value(item), 'origin': item['origin'],
                            'status': item['status']} for name, item in resolved.items()},
    }


def set_field(db, collection, source_key, field, value, expected, source_uuid):
    """Guard a shared correction against concurrent changes or source replacement."""
    kind = FIELDS.get(field)
    def is_text(item):
        return isinstance(item, str) and bool(item.strip()) and '\x00' not in item
    if kind is None or (value is not None and not (
        (kind == 'text' and is_text(value)) or
        (kind == 'terms' and isinstance(value, list) and all(map(is_text, value)))
    )):
        raise ValueError('Use a common field with its declared type, or JSON null for unknown.')
    if db.in_transaction:
        raise ValueError('Finish the current transaction before editing shared metadata.')
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not migrated(db):
            raise ValueError('Use the existing metadata migration on this experimental library first.')
        row = source_record(db, collection, source_key)
        if not source_uuid or row['source_uuid'] != source_uuid:
            raise ValueError('Source identity changed. Read the current catalogue entry first.')
        item = resolve_metadata(db, row).get(field)
        current = plain_value(item) if item else None
        if canonical(current) != canonical(expected):
            raise ValueError('Metadata changed since review. Read the current catalogue entry first.')
        db.execute("""INSERT INTO metadata_overrides(source_uuid,field,value,updated_at)
            VALUES(?,?,?,?) ON CONFLICT(source_uuid,field) DO UPDATE SET
            value=excluded.value,updated_at=excluded.updated_at""",
                   (source_uuid, field, canonical({'value': value}), time.time()))
