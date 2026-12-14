"""Resolve and verify PDF attachments from a configured clipper."""
from contextlib import contextmanager, closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PureWindowsPath
import re
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from .sqlite_paths import connect_readonly, network_path


def validate_service_url(url):
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None or parts.query or parts.fragment:
        raise ValueError('Clipper service_url must be an HTTP(S) base URL without credentials, query or fragment')
    return url.rstrip('/')


def pdf_references(db):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'assets', 'clip_assets'} <= tables:
        return {}
    references = {}
    for row in db.execute("""
        SELECT ca.clip_id,ca.filename,ca.role,ca.asset_sha,a.byte_size
        FROM clip_assets ca JOIN assets a ON a.sha256=ca.asset_sha
        WHERE ca.role IN ('pdf-primary','attachment') AND
              (lower(a.mime)='application/pdf' OR lower(ca.filename) LIKE '%.pdf')
        ORDER BY ca.clip_id,ca.role='pdf-primary' DESC,ca.filename,ca.asset_sha
        """):
        references.setdefault(row[0], []).append(dict(zip(('filename','role','sha256','size'),row[1:])))
    return references


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@dataclass(frozen=True)
class PdfAttachment:
    filename: str | None
    role: str
    sha256: str
    size: int
    clip_id: int
    database: str | None = None
    service_url: str | None = None

    @property
    def name(self):
        name = PureWindowsPath(self.filename or '').name
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip(' .')[:160]
        if not name.lower().endswith('.pdf'):
            name = (name or 'document') + '.pdf'
        if PureWindowsPath(name).is_reserved():
            name = '_' + name
        return name

    def read(self):
        if not re.fullmatch(r'[0-9a-f]{64}', self.sha256) or type(self.size) is not int or self.size < 0:
            raise ValueError('Invalid clipper PDF reference')
        data = None
        if self.service_url:
            address = validate_service_url(self.service_url)
            try:
                with build_opener(NoRedirect()).open(f'{address}/asset/{self.sha256}', timeout=15) as response:
                    data = response.read(self.size + 1)
            except (URLError, OSError):
                if not self.database or network_path(self.database):
                    raise
        if data is None:
            if not self.database or network_path(self.database):
                raise ValueError('Configure service_url to retrieve PDFs from a network clipper')
            with closing(connect_readonly(self.database)) as db:
                row = db.execute("""
                    SELECT a.bytes FROM assets a JOIN clip_assets ca ON ca.asset_sha=a.sha256
                    WHERE ca.clip_id=? AND a.sha256=? AND a.byte_size=?
                    """, (self.clip_id, self.sha256, self.size)).fetchone()
            if row is None:
                raise ValueError('PDF is no longer available in the clipper')
            data = row[0]
        if len(data) != self.size or sha256(data).hexdigest() != self.sha256 or b'%PDF-' not in data[:1024]:
            raise ValueError('Retrieved file does not match the indexed PDF')
        return data

    @contextmanager
    def materialize(self):
        with TemporaryDirectory(prefix='library-pdf-') as directory:
            path = Path(directory) / self.name
            path.write_bytes(self.read())
            yield path
