# Local Library Search experimental build

This branch starts at published revision `c019677`. It contains the search and lifecycle refactor, diagnostics, and the first common metadata catalogue. It uses the existing database format. The optional metadata migration is needed to save shared corrections when a library has never used metadata review.

## Try it on a separate library

Run from this checkout. The GUI is labelled **Experimental**. Use an independent local database and configuration. For an existing library, start from a consistent SQLite backup. Disable managed sync in the experimental copy if the configuration points at the production snapshot. Web Clipper source access is read-only.

```powershell
python -m local_search --config local-search.json gui
python -m local_search --config local-search.json search 'transformer' --input-mode simple
python -m unittest discover -s tests -v
```

**Search details** displays the resolved request, scope, ranking outcome, timing and source locations. CLI JSON exposes the same diagnostic record. Keep the report local if it contains sensitive search terms. To replay, use the same input and options against the same snapshot. A bounded shortlist may have more lexical matches outside it. If the library changes between pages, run the search again. The test fixture covers lexical parity, shortlist paging, duplicate tracking through the assistant and refresh behaviour. Real-model and managed-network acceptance still need a trial.

## Shared metadata

Folder entries and imported clips use the same catalogue in the experimental Search database. Browse **View metadata** in the desktop source menu or use the CLI to read an entry. Identify it by its collection and source key. For clips the key is the native clip ID. The CLI supports source-level corrections through existing manual overrides, including imported entries with no extraction job.

```powershell
python -m local_search --config local-search.json shared-metadata webclips 42
python -m local_search.metadata --config local-search.json migrate
python -m local_search.metadata --config local-search.json migrate --apply
```

For a correction pass `--set FIELD JSON_VALUE --expect JSON_VALUE --source-uuid UUID`. Use the UUID and current value returned by the read command. The update refuses a stale UUID or changed value. Fields include document type, publisher, originator, acquisition, maturity, currency, evidential role, tags and keywords. Text fields take JSON strings. Tags and keywords take arrays of strings. JSON null records unknown and an empty array records an intentionally empty term list. With PowerShell's native argument passing, verify quoting when passing JSON strings or arrays.

Clipper tags and generated keywords retain distinct origins. Use the same vocabulary rules for both where appropriate. The curation toolkit generates frequency reports and previews. Clipper continues owning its native tags, captures and annotations, while the common catalogue owns shared overrides. The experimental CLI is the integration point for Clipper users and scripts. A native Clipper interface for shared edits is still pending.

Updating a source at the same locator replaces its searchable text and keeps source-level manual corrections. The existing evidence checks bind opened documents to their extracted content. Keep independent copies of historical files when they matter to your research.

## Build 2 · Section context

Refresh the selected Clipper or PDF collection on the trial copy to populate sections. Clipper uses stored HTML headings. PDFs use native bookmarks and match them to heading text when possible. A sole bookmark on a page can fall back to the start of that page. Ambiguous same-page bookmarks without matching text are skipped.

Search locations may include a section path and character range. The desktop's passage view shows the heading and limits surrounding text to the section. Use the original passage and location for citations. The CLI can expand a specific occurrence with `context PASSAGE_ID --source-id SOURCE_ID --start-char OFFSET`. Copy the offset from the result's location. Documents with no usable structure keep ordinary passage context.

Section ranges are stored in existing source metadata. No schema migration is required. A normal PDF refresh sees the new extraction-policy version and reprocesses matching PDFs once. Clipper refresh keeps the existing text extraction output. On an unchanged extraction the section information does not change passage identifiers or offsets. Keyword ranking is unchanged in this pilot.
