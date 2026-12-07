"""User-configurable actions for PDF and web citations."""
import importlib.util
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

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

    @property
    def share_label(self):
        return self.path.name if self.path else self.title

    @property
    def share_url(self):
        return self.path.as_uri() if self.path else self.url


@dataclass(frozen=True)
class ClipboardLink:
    label: str
    url: str


@dataclass(frozen=True)
class Action:
    label: str
    callback: Callable[[SourceContext], ClipboardLink | str | None]
    kinds: tuple[str, ...] = ("pdf", "webclip")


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


def source_context(source, database=None):
    locator = source["locator"]
    url = urlsplit(locator)
    if url.scheme.lower() in ("http", "https") and url.netloc:
        kind, path, web_url = "webclip", None, locator
    else:
        path = Path(locator)
        if not path.is_absolute() or path.suffix.lower() != ".pdf":
            raise ValueError("Source has no supported PDF or web address")
        kind, web_url = "pdf", None

    metadata = {key: value for key, value in source.items() if key != "page"}
    fields = {}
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
                metadata.update(dict(row))
                fields = resolve_metadata(db, row)
                metadata.update((name, item['value']) for name, item in fields.items())
    return SourceContext(metadata.get("title") or source["title"], kind,
                         source.get("page"), metadata, path, web_url,
                         {name: plain_value(item) for name, item in fields.items()},
                         {name: item['origin'] for name, item in fields.items()})
