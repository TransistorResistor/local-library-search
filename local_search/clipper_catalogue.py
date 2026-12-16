"""Optional Clipper client for a local Search catalogue."""
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .catalogue import describe, set_field, source_record
from .configuration import configuration
from .library_guard import LibraryGuard
from .metadata_store import migrated
from .sqlite_paths import network_path


class CatalogueConflict(ValueError):
    """The user's editor no longer matches the intended catalogue entry."""


@contextmanager
def open_catalogue(config_path, collection, clipper_db, write=False):
    config = configuration(config_path)
    path = Path(config['database'])
    clipper_db = Path(clipper_db).resolve()
    source = next((source for source in config['sources'] if source['name'] == collection), None)
    if source is None or source['type'] != 'clipper' or Path(source['path']).resolve() != clipper_db:
        raise ValueError('Choose a Search collection configured for this Clipper archive.')
    if config.get('library_sync', {}).get('enabled') or network_path(path):
        raise ValueError('Shared editing V1 requires a direct local Search library.')
    if not path.is_file():
        raise ValueError('The configured Search library has not been created.')
    if path.samefile(clipper_db):
        raise ValueError('Choose a separate Search library database.')
    mode = 'rw' if write else 'ro'
    with LibraryGuard(path), closing(sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        if not write:
            db.execute('BEGIN')
        yield db


def clip_metadata(config_path, collection, clipper_db, clip_id, edit=None):
    with open_catalogue(config_path, collection, clipper_db, write=edit is not None) as db:
        row = source_record(db, collection, str(clip_id))
        detail = json.loads(row['detail'])
        if (str(detail.get('clip_id')) != str(clip_id)
                or not detail.get('source_database')
                or Path(detail['source_database']).resolve() != Path(clipper_db).resolve()):
            raise CatalogueConflict('The imported source belongs to another archive. Refresh this collection in Search.')
        if edit is not None:
            if edit.keys() != {'value', 'expected', 'source_uuid'}:
                raise ValueError('Send the publisher value, expected value and source UUID.')
            if not migrated(db):
                raise ValueError('Apply the metadata migration in Search before editing.')
            if edit['value'] is not None and (not isinstance(edit['value'], str) or not edit['value'].strip() or '\x00' in edit['value']):
                raise ValueError('Publisher must be nonempty text or null.')
            try:
                set_field(db, collection, str(clip_id), 'publisher', **edit)
            except ValueError as error:
                raise CatalogueConflict(str(error)) from error
        response = describe(db, collection, str(clip_id))
        response['can_edit'] = migrated(db) and bool(response['source']['source_uuid'])
        return response
