"""Own the desktop worker's open library and optional managed copy."""
from .library_management import ManagedLibrary
from .sqlite_paths import network_path
from .store import Library


class LibrarySession:
    def __init__(self):
        self.library = self.manager = None
        self.library_key = self.management_key = None

    def open(self, config):
        sync = config.get('library_sync', {})
        database = config['database']
        managed = sync.get('enabled', False) or network_path(database)
        sources = tuple(source['path'] for source in config['sources'])
        management_key = (database, sync.get('local_root'), sources) if managed else None
        if self.management_key != management_key:
            self.close()
        if managed and self.manager is None:
            self.manager = ManagedLibrary(database, root=sync.get('local_root'), source_paths=sources)
            self.management_key = management_key
        key = (str(self.manager.path) if self.manager else database,
               int(config.get('database_options', {}).get('cache_mb', 32)))
        if self.library_key != key:
            self.close_library()
            self.library = Library(key[0], cache_mb=key[1])
            self.library_key = key
        return self.library

    def close_library(self):
        if self.library is not None:
            self.library.close()
        self.library = self.library_key = None

    def close(self):
        try:
            self.close_library()
        finally:
            if self.manager is not None:
                self.manager.close()
            self.manager = self.management_key = None
