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

Section ranges are stored in existing source metadata. No schema migration is required. A normal PDF refresh sees the new extraction-policy version and reprocesses matching PDFs once. Clipper refresh keeps the existing text extraction output. On an unchanged extraction the section information does not change passage identifiers or offsets. Question-ranked search can add passages from matching headings to its bounded shortlist before reranking. It uses up to a quarter of the candidate budget, capped at 12, with at most two added passages per heading. Original passage text and citation coordinates are returned. Search details report the heading candidate count. The total match count still refers to literal passage FTS matches. Ordinary keyword search, exhaustive search, newest-first search and queries with exclusions or NEAR retain their existing candidate rules.

The pilot builds a disposable SQLite heading index from eligible source metadata when it assembles a shortlist. It needs no schema migration. Measure this overhead on a full library before enabling heading expansion outside the ranked shortlist. The controlled regression fixture finds an exemption paragraph that literal search misses and verifies the original source location.

### Section embedding trial

Add `"section_embeddings": true` to a source in your library JSON. Add
`"embeddings": {"url": "http://127.0.0.1:8081/v1/embeddings", "model": "YOUR_MODEL"}`
at the top level. Use a locally running OpenAI-compatible embedding server and
substitute its actual endpoint and model. Change the optional `revision` value
when replacing model weights under the same name so old vectors are ignored.

Run `python -m local_search --config local-search.json embed-update --source "Projects"`.
Repeat `--source` to update multiple collections. Omit it to update all opted-in
collections. The command reports embedded and reused counts.

Run `python -m local_search --config local-search.json search "search terms" --relevance-question "your question"`
with the existing reranker enabled. Repeat with `--no-semantic` for the comparison.
Inspect `matched_via` and the candidate IDs in the reranking trace.
The trial scans eligible vectors for each ranked query. Measure latency on a
small collection before expanding it. Rerun the update after refreshing changed
documents. Disabling a source excludes its stored vectors from retrieval.

For automatic local launch, select an **Embedding GGUF** under the ranking
settings or set `embeddings.gguf_path` in JSON. Leave the executable field blank
to use the `llama-cpp-python` package installed in the app's Python environment.
If you have a standalone llama-server build, you can select its executable
or set `embeddings.server_executable` in JSON. Use **Toggle section embeddings** in the source list to opt
collections in, then save settings and run the same `embed-update` command.

The managed server starts on loopback when it first needs to compute a vector
and closes with the library. Embedding GPU layers default to zero for CPU.
When using a CUDA server on Windows, the child process gets the PyTorch DLL
folder on PATH. It uses `embeddings.torch_lib` if configured, then the existing
`model.torch_lib` setting, then the installed PyTorch package's lib folder.
The CUDA build of the selected backend and the DLL versions need to match.
