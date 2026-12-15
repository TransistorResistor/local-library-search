# Library metadata reports and curation

Run from this folder in PowerShell with Python 3.10+ and a local SQLite file. Replace the example paths and use a new output folder per run. For a shared library use a consistent local snapshot or the managed local copy. Copying only a live SQLite main file can omit committed WAL data.

```powershell
python curate.py 'C:\Library\library.sqlite3' keywords-report
python curate.py 'C:\Library\library.sqlite3' draft --collection 'Shared' --rules example.csv
python curate.py 'C:\Library\library.sqlite3' publishers --field publisher
python curate.py 'C:\Library\clipper.db' tags-report --rules example.csv
```

Start without rules. Open frequency.csv and look for variants and overly broad terms. Percentages count each source once per exact spelling, including empty sources in the denominator. Shared content can have several sources. A common term can still distinguish a useful subset in one collection. Check individual collections before dropping it everywhere.

Copy example.csv and edit it as UTF-8. Run again with --rules and review changes.csv. Each rule applies to the selected field only. The default is keywords in Search and tags in Clipper. Use the same vocabulary file in both runs when the terms mean the same thing. Keep these reports private because they include titles and metadata.

* map matches a complete term after Unicode NFKC normalisation, case folding and whitespace collapse. The replacement becomes the final spelling.
* drop removes a complete list item, including the last item if matched. An empty list differs from an unknown value.
* replace changes case-insensitive literal substrings and continues to the next rule. Use map for acronyms to avoid replacing letters inside unrelated words.
* First matching map or drop ends processing for that item. With rules enabled, identical resulting list entries collapse in original order. Manual entries are included in previews. Run each ruleset against the original database.

curated.jsonl is the reusable export with original and curated values. CSV files prefix formula-like text with an apostrophe for spreadsheet viewing. Use JSONL for exact values. summary.json records the input, rules, origin counts and coverage. Treat a missing summary as an incomplete run. Zero coverage can also mean an incorrect field name. The script uses a read transaction and never applies changes to either application. Keep the rules under version control if they contain no sensitive material.

## Database guide for a future script author

These notes describe the inspected Local Library Search and Clipper source trees. Check sqlite_master and PRAGMA table_info before adapting to another version. Do not identify a database by its filename alone.

### Local Library Search

* settings.key='schema' identifies the core version (1 or 2). The optional metadata_info table has its own schema version (1). See local_search/store.py and metadata_store.py. Use library_management.uuid plus sources.source_uuid for durable identity on migrated libraries. The export falls back to local sources.id for older records. Keep summary.json with the export. Never join unrelated libraries on numeric IDs.
* sources holds collection, source_key, title, locator, dates, status, detail JSON and doc_id. Join documents.id=sources.doc_id with a left join to include unextracted sources. documents.text_hash identifies content. locations connects doc_id to passage_id, page and character ranges. Several sources may share a document. Curation belongs to the source.
* For a merged view select s.*, d.text_hash. Prefer local_search.metadata_resolver.resolve_metadata(db, source) and plain_value(item) with sqlite3.Row. The standalone script implements equivalent precedence for one text field. Start with metadata_values matching source_uuid, field and current content_hash, status accepted or extracted. Overlay sources.detail.imported_metadata excluding source column names. Overlay metadata_overrides by source_uuid and field last. Values are JSON. Non-imported results can wrap the actual data under value alongside evidence. Pending findings live separately. The tool handles plain strings and string lists only.
* metadata_profiles.definition contains field types and constraints. metadata_jobs tracks source, content hash, profile hash, status, result and issues. Job IDs differ from source IDs. For extraction-job edits use local_search.metadata_bulk.preview and apply for replace or aliases. Inspect entries and skipped rows first. Review uses optimistic tokens and can partially succeed. Preserve the result log. For ongoing aliases use the field's aliases map in the extraction profile. See metadata_aliases.py for alias chain and cycle checks. Empty replacement is not a list deletion.
* For a future list editor, fetch a fresh review record with metadata_review.fetch, compare current source, hash and original value, validate the edited field with prepare and use save with its current review token. Check the installed signatures and profile rules. Treat changed manual overrides as conflicts. Preserve evidence and record transformations separately. Imported-only fields can lack a review job. Use a separate curated overlay for these until a supported source override operation is available. Never rewrite original text, FTS rows or extraction history for a terminology edit. Back up via SQLite backup and respect LibraryGuard, revision triggers and managed sync.

### Web Clipper

* service/db.py defines clips(id,title,content_hash,content_text,content_html,user_note,meta_json,...). Search imports use the configured collection and clip ID as a string source_key. detail.clip_id and detail.source_database help reconcile records. A clip ID is local to its database. A content hash alone misses changes to tags.
* Join clips.id=clip_tags.clip_id and clip_tags.tag_id=tags.id. tags.name is unique case-insensitively. Use a left join for coverage reports. A tag rename can affect every linked clip. For merges, resolve the destination tag and preserve existing links without duplicating the composite key. Use Clipper's own tag operations and check clips_fts consistency. A removal from one clip should remove only the association. Preserve annotations, revisions, notes and original HTML.
* Clipper tags and extracted keywords have distinct origins. Keep both raw values even when mapping to one vocabulary. For a common search catalogue key curated records by store identity, source identity, field and ruleset version. Record the original field value or its digest for invalidation. Recompute when tags, overrides, content or rules change.
