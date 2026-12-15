"""Report and normalise one metadata field in a read-only SQLite snapshot."""
import argparse
import csv
import json
import re
import sqlite3
import unicodedata
from collections import Counter
from contextlib import closing
from pathlib import Path


def key(value):
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def library_rows(db, field, collection, tables):
    ready = "metadata_info" in tables
    if ready:
        version = db.execute("SELECT value FROM metadata_info WHERE key='schema'").fetchone()
        if not version or version[0] != "1":
            raise ValueError("Unsupported metadata version")
    for row in db.execute("""SELECT s.*, d.text_hash FROM sources s
            LEFT JOIN documents d ON d.id=s.doc_id ORDER BY s.id"""):
        if collection and row["collection"] != collection:
            continue
        identity = row["source_uuid"] if ready else None
        origin, value = "missing", None
        imported = json.loads(row["detail"]).get("imported_metadata", {})
        if identity:
            match = db.execute("""SELECT origin,value FROM metadata_values
                WHERE source_uuid=? AND field=? AND content_hash=?
                AND status IN ('accepted','extracted')""", (identity, field, row["text_hash"])).fetchone()
            if match:
                origin, value = match[0], json.loads(match[1])
        if field in imported and field not in row.keys():
            origin, value = "imported", imported[field]
        if identity:
            override = db.execute("SELECT value FROM metadata_overrides WHERE source_uuid=? AND field=?",
                                  (identity, field)).fetchone()
            if override:
                origin, value = "manual", json.loads(override[0])
        if origin != "imported" and isinstance(value, dict):
            value = value.get("value", value)
        yield row["collection"], identity or row["id"], row["title"], origin, value


def clip_rows(db):
    for clip_id, title in db.execute("SELECT id,title FROM clips ORDER BY id"):
        tags = [r[0] for r in db.execute("""SELECT t.name FROM tags t
            JOIN clip_tags c ON t.id=c.tag_id WHERE c.clip_id=? ORDER BY t.name""", (clip_id,))]
        yield "clips", clip_id, title, "clip_tags", tags


def transform(value, rules):
    if value is None:
        return None
    items = value if isinstance(value, list) else [value]
    if not all(isinstance(item, str) for item in items):
        raise ValueError("Only text and lists of text are supported")
    if not rules:
        return value
    result = []
    for item in items:
        for action, find, replacement in rules:
            if action == "replace":
                item = re.sub(re.escape(find), lambda _: replacement, item, flags=re.I)
            elif key(item) == key(find):
                if action == "drop":
                    if isinstance(value, str):
                        raise ValueError("Drop requires a list field")
                    item = None
                else:
                    item = replacement
                break
        if item is not None and item not in result:
            result.append(item)
    return result if isinstance(value, list) else result[0]


def terms(value):
    items = value if isinstance(value, list) else [value]
    return {item for item in items if item and item.strip()}


def safe(value):
    text = str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("output", type=Path, help="New directory")
    parser.add_argument("--field")
    parser.add_argument("--collection")
    parser.add_argument("--rules", type=Path)
    args = parser.parse_args()
    rules = []
    if args.rules:
        with args.rules.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                action, find, replacement = row["action"], row["find"], row["replacement"]
                if action not in ("map", "drop", "replace") or not find.strip():
                    parser.error(f"Invalid rule {row}")
                if replacement is None or (action == "drop") != (not replacement.strip()):
                    parser.error("Only drop takes a blank replacement")
                rules.append((action, find, replacement))
    uri = args.database.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {"sources", "documents", "settings"} <= tables:
            field = args.field or "keywords"
            rows = library_rows(db, field, args.collection, tables)
        elif {"clips", "tags", "clip_tags"} <= tables:
            if args.collection or args.field not in (None, "tags"):
                parser.error("Clipper supports tags only and no collection filter")
            field, rows = "tags", clip_rows(db)
        else:
            parser.error("Unrecognised database")
        args.output.mkdir(parents=True, exist_ok=False)
        before, after, origins = Counter(), Counter(), Counter()
        total = missing = changed = 0
        with (args.output / "curated.jsonl").open("x", encoding="utf-8") as export, (args.output / "changes.csv").open("x", encoding="utf-8-sig", newline="") as changes:
            writer = csv.writer(changes)
            writer.writerow(["collection", "id", "title", "origin", "field", "before", "after"])
            for collection, identity, title, origin, value in rows:
                new = transform(value, rules)
                before.update(terms(value))
                after.update(terms(new))
                total += 1
                missing += not terms(value)
                origins[origin] += 1
                record = dict(collection=collection, id=identity, title=title, origin=origin,
                              field=field, original=value, curated=new)
                print(json.dumps(record, ensure_ascii=False), file=export)
                if new != value:
                    changed += 1
                    writer.writerow(map(safe, [collection, identity, title, origin, field,
                                               json.dumps(value, ensure_ascii=False), json.dumps(new, ensure_ascii=False)]))
        with (args.output / "frequency.csv").open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["term", "sources_before", "percent_before", "sources_after", "percent_after"])
            for term in sorted(before.keys() | after.keys(), key=lambda t: (-before[t], key(t), t)):
                writer.writerow([safe(term), before[term], round(100*before[term]/total, 2),
                                 after[term], round(100*after[term]/total, 2)])
        summary = dict(database=str(args.database.absolute()), field=field, collection=args.collection,
                       sources=total, missing_or_empty=missing, changed=changed, origins=origins, rules=rules)
        (args.output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"{field}: {total} sources, {missing} empty, {changed} changed in export")


if __name__ == "__main__":
    main()
