"""User-configurable actions for PDF and web citations."""
from contextlib import contextmanager
import importlib.util
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from .attachments import PdfAttachment, validate_service_url
from .metadata_resolver import plain_value, resolve_metadata


@dataclass(frozen=True)
class SourceContext:
    title: str
    kind: str
    page: int | None
    metadata: dict
    path: Path | None = None
    url: str | None = None
    metadata_values: dict = field(default_factory=dict)
    metadata_origins: dict = field(default_factory=dict)

    attachments: tuple[PdfAttachment, ...] = ()
    clipper_url: str | None = None

    @property
    def has_pdf(self):
        return self.path is not None or bool(self.attachments)

    @contextmanager
    def pdf_path(self, index=0):
        if self.path is not None and index == 0:
            yield self.path
        elif 0 <= index < len(self.attachments):
            with self.attachments[index].materialize() as path:
                yield path
        else:
            raise ValueError("No PDF is available for this source")

    def pdf_bytes(self, index=0):
        if self.path is not None and index == 0:
            return self.path.read_bytes()
        if 0 <= index < len(self.attachments):
            return self.attachments[index].read()
        raise ValueError("No PDF is available for this source")

    @property
    def share_label(self):
        return self.path.name if self.path else self.title

    @property
    def share_url(self):
        return self.path.as_uri() if self.path else (self.url or self.clipper_url)


@dataclass(frozen=True)
class ClipboardLink:
    label: str
    url: str


@dataclass(frozen=True)
class Action:
    label: str
    callback: Callable[[SourceContext], ClipboardLink | str | None]
    kinds: tuple[str, ...] = ("pdf", "webclip")
    requires_pdf: bool = False


def copy_link(source):
    return ClipboardLink(source.share_label, source.share_url)


COPY_LINK = Action("Copy link for email", copy_link)


def load_actions(path):
    spec = importlib.util.spec_from_file_location("_local_search_user_actions", path)
    if spec is None or spec.loader is None:
        raise ValueError("Choose a Python source actions file")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    actions = tuple(module.ACTIONS)
    if any(not isinstance(action, Action) or not action.label.strip()
           or not callable(action.callback) for action in actions):
        raise ValueError("ACTIONS must contain Action objects with labels and callbacks")
    return actions


def source_context(source, database=None, clipper_sources=()):
    locator = source["locator"]
    url = urlsplit(locator)
    if url.scheme.lower() in ("http", "https") and url.netloc:
        kind, path, web_url = "webclip", None, locator
    elif re.search(r"#clip=\d+$", locator):
        kind, path, web_url = "webclip", None, None
    else:
        path = Path(locator)
        if not path.is_absolute() or path.suffix.lower() != ".pdf":
            raise ValueError("Source has no supported PDF or web address")
        kind, web_url = "pdf", None

    metadata = {key: value for key, value in source.items() if key != "page"}
    fields = {}
    detail = {}
    if database and Path(database).is_file():
        uri = Path(database).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                """SELECT s.*, d.text_hash FROM sources s
                   LEFT JOIN documents d ON d.id=s.doc_id
                   WHERE s.id=? AND s.locator=?""",
                (source["id"], locator),
            ).fetchone()
            if row:
                detail = json.loads(row["detail"])
                metadata.update(dict(row))
                fields = resolve_metadata(db, row)
                metadata.update((name, item['value']) for name, item in fields.items())
    clip_id = detail.get('clip_id')
    service = None
    clipper_url = None
    if clip_id is not None:
        for config in clipper_sources:
            if config.get('type') == 'clipper' and config.get('name') == metadata.get('collection'):
                if config.get('service_url'):
                    service = validate_service_url(config['service_url'])
                    clipper_url = f'{service}/clip/{int(clip_id)}'
                break
    attachments = tuple(PdfAttachment(**ref, clip_id=clip_id,
                                      database=detail.get('source_database'), service_url=service)
                        for ref in detail.get('attachments', ()))
    return SourceContext(metadata.get("title") or source["title"], kind,
                         source.get("page"), metadata, path, web_url,
                         {name: plain_value(item) for name, item in fields.items()},
                         {name: item['origin'] for name, item in fields.items()}, attachments, clipper_url)
