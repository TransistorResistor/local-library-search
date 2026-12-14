# Metadata extraction and review

Metadata is a separate local sidecar. It reads indexed text, writes only the search library's metadata tables and leaves source PDFs/clipper databases unchanged. The workflow supports custom fields/prompts, random trials, JSON recovery, migration, reviewed writes and resumable queued jobs.

Use the same configuration file as the desktop app. The examples below use `local-search.json`. Extraction uses the backend saved under **Settings → Local model**. If you choose a server, the worker sends the extraction instructions and selected excerpts to that endpoint. [Server setup](LOCAL_SEARCH_README.md#connecting-to-an-inference-server)

## 1. Define fields and prompts

Copy `metadata-profile.example.json` to your own `metadata-profile.json`. Edit the global `instructions` and each field's `prompt`, type, evidence requirement and review policy. Preview the exact prompt and output schema:

```text
python -m local_search.metadata profile --profile metadata-profile.json
```

Supported types: string, number, integer, boolean, date, string_list, date_list and interval_list. String fields/lists can have allowed `enum` values. Dates preserve year/month/day precision; cutoff dates and reporting intervals carry scopes. Generated keywords are labelled suggestions. The starter profile requires quoted evidence for its factual fields. `auto_accept` is initially false in the starter; literal quote matching does not establish correct interpretation.

If a web clipper already stores a value in a custom column, map that column in the clipper source config and refresh the library to import it. The mapping applies to new and existing clips and uses no model inference. See [Importing custom web clip fields](LOCAL_SEARCH_README.md#importing-custom-web-clip-fields) for the mapping syntax and how source hooks read imported values.

### Auto-accept and manual review

In **Extraction controls → Edit fields / prompts**, enable auto-accept for fields you want to accept automatically, then save the profile and queue work with that saved version. The default profile requires review for every populated field. Editing the profile does not change jobs already queued with an older version.

Auto-accept still requires valid field types, allowed values and evidence. Currently the decision is made for the whole result: if any non-null field has `auto_accept: false`, the job and all its populated fields remain `needs_review`, including fields whose own auto-accept option is enabled. If every populated field allows auto-accept and validation succeeds, the job is `extracted` and its stored field values are `accepted`; you do not need to approve that job manually. Null fields do not prevent auto-accept, and an entirely empty result is `unknown`.

JSON formatting repairs always require review, even when all fields allow auto-accept. Automatic acceptance requires valid output. The manual review rules are described below. Alias normalisation alone does not force review or change this policy. Existing manual overrides are preserved during extraction. Dry runs only report these outcomes; they never save accepted values into the library. Use the review GUI to inspect/edit individual findings or preview a bulk approval of valid findings.

A non-null field is a value/evidence object. For example, a publication-date field may return:

```json
{"value":"2024-02","precision":"month","evidence":[{"excerpt_id":"E1","quote":"Published February 2024."}]}
```

Unsupported fields are null. A date-list value contains date objects with value, precision and scope. Interval-list items have scoped start/end date objects, either endpoint optionally null. The generated schema in the preview shows the complete structure for your selected fields.

The profile hash includes the resolved prompt, including the host instructions. Jobs retain the registered profile/prompt version; editing a file does not silently change already queued work. Register an updated policy or explicitly queue/run the updated profile to use it. An incompatible prompt-engine update requires deliberate requeueing.

## 2. Try N random documents before migration

```text
python -m local_search.metadata --config local-search.json run --profile metadata-profile.json --dry-run --random-items 20 --seed 42 --output-dir data/metadata-trial-01
```

This performs real local inference but makes no metadata/schema/job/revision changes in the library. It works on an unmigrated library. A managed network library must already have been imported locally by the app; the trial reads that local copy without changing the registry.

Use `--collection NAME` or `--folder PATH` to scope the population; either can repeat. Folder matching follows path boundaries. Sampling is without replacement, deduplicated by existing canonical document identity after scope filtering. `--source-sampling` samples individual source occurrences instead. A smaller eligible population is reported honestly. The seed and exact source identities/content hashes are saved; omit the seed for a fresh random sample. The default is 20 items. Only explicit `--all` selects the entire eligible population.

Open `report.html` in the output directory. It links to each item's proposed fields, exact excerpts, raw outputs, validation issues and recovery attempts/requests. `metrics.json` reports first-attempt validity, repair use, unknowns, failures and median/p95 item times. The manifest records the sample/profile/model identity and model startup separately. Local models are reused within a batch; loaded artifacts are fingerprinted once.

Start with a mixed sample and inspect each field's correctness. Successful JSON parsing alone is insufficient. Missing/rejected PDF text is not reconstructed; long documents use bounded front/back excerpts and can legitimately produce unknowns.

## JSON errors and recovery

Every item gets at most three calls total, configurable downwards, within its input/output and cooperative time budget. The default item budget is 180 seconds, configurable in the profile.

- Malformed JSON is caught, recorded and sent to a fresh formatting-repair request containing the schema, candidate and error, without the document or earlier conversation.
- Formatting repair temporarily disables thinking and uses schema-constrained generation when supported. It is revalidated against the original retained excerpts. Repaired output needs review because value preservation cannot be proven for malformed input.
- Type/date/evidence failures can trigger a targeted retry using the bounded original excerpts and validation feedback. Truncation is handled as incomplete extraction, rather than pretending formatting can recover missing facts.
- Exhaustion marks that item failed or needing review and continues to the next item. Invalid evidence is not committed as a valid field. Original attempts, outputs, prompts and timings remain reviewable.

Configure thinking under **Settings → Local model → Thinking** and click **Save settings** before starting extraction. The worker reads `model.thinking` when it starts, using the same model setting as Ask. The metadata profile controls fields and input limits.

The first attempt uses the schema in the prompt and generates without grammar. Retries can use the installed llama.cpp JSON-schema grammar when thinking is off. Each attempt records whether constraints were active. Native prompt processing may take time to respond to cancellation and time limits.

To compare extraction speed on your machine, run the same seed and profile with thinking on and off. Compare rows per minute, first-attempt validity and evidence quality. If prompt processing is slow, try a lower profile `max_input_tokens` or `max_chars` on the same sample, and check for missed values.

## 3. Inspect and migrate the working library

Close the app and other library users before applying migration. For a managed library, the sidecar needs sole ownership of the local working copy. Read-only inspection/trials can coexist with the app, provided its GGUF is unloaded before another model starts.

```text
python -m local_search.metadata --config local-search.json inspect
python -m local_search.metadata --config local-search.json migrate
python -m local_search.metadata --config local-search.json migrate --apply
```

The first two commands are previews. Apply makes and validates a consistent pre-migration backup, takes an exclusive SQLite maintenance lock, then transactionally adds stable source UUIDs, profiles, jobs, results/history and manual overrides. Core schema becomes 2, with a separate metadata schema version. Repeating the migration is a no-op. Existing source IDs, text, passages, FTS and dates are preserved. Migration does not queue or extract the existing library.

The reported recovery backup is normally `before-metadata.db`; an existing backup is retained and a unique filename used instead. Old application versions reject schema 2. Use the current application after migration.

## 4. Apply the reviewed trial without generating again

```text
python -m local_search.metadata --config local-search.json apply-report --report-dir data/metadata-trial-01
python -m local_search.metadata --config local-search.json apply-report --report-dir data/metadata-trial-01 --apply
```

The first command previews. Apply rechecks source identity/content, the profile and the exact excerpt text against the current index, then saves valid proposed fields with their review status. No model call is made. Changed/deleted sources are stale, and invalid candidates are skipped/refused. Existing manual overrides are preserved.

After manually reviewing the candidates, `--apply --accept-reviewed` explicitly marks valid imported values accepted. Without that flag, the starter's values remain needing review. `--force` is required to replace an already processed job through this route; it still cannot override manual corrections.

Alternatively, rerun extraction over the same sample using `run --manifest data/metadata-trial-01/manifest.json --profile metadata-profile.json --output-dir data/metadata-write-01`. That generates new outputs for the same unchanged items; it does not promote the earlier suggestions. Successful unchanged jobs are skipped unless deliberately reprocessed or the model identity changed.

## 5. Queue existing or newly ingested documents

After saving the updated profile, choose **Metadata review → Extraction controls → Backfill missing fields**. This runs extraction immediately, up to the batch limit. Use it again to continue. Select **Retry failed and unknown fields** to retry those results. Review suggestions under **needs_review**, or choose **all** to see every status.

The equivalent single command processes all eligible sources. Add `--limit 20` for a smaller batch or `--collection papers` for a single collection. Reports are saved in a new folder under `metadata-reports` beside your config. Use `--retry-incomplete` to retry unknown and failed fields.

```text
python -m local_search.metadata --config local-search.json backfill --profile metadata-profile.json
```

Matching pending backfills resume automatically. A stale job becomes eligible again when the same source identity, indexed text and profile return. The summary reports eligible, covered and deferred sources alongside job counts. Queued runs allow one active worker per library. If the inference server fails, correct the connection and rerun the batch to resume the pending job.

If PDF refresh reports an extraction error, the last indexed text remains searchable and the matched source carries a refresh warning. A successful refresh clears the warning. Other queued profiles keep their saved settings and can be processed with **Run queued batch**. The separate queue commands below are for staging work for later.

Preview a collection backfill, then apply it.

```text
python -m local_search.metadata --config local-search.json queue --profile metadata-profile.json --collection papers --all --missing-fields
python -m local_search.metadata --config local-search.json queue --profile metadata-profile.json --collection papers --all --missing-fields --apply
```

Omit `--missing-fields` to queue the full profile. With `--missing-fields`, the preview reflects current eligibility and apply checks it again.

Opt into automatic queueing for an ingestion collection:

```text
python -m local_search.metadata --config local-search.json policy --collection papers --profile metadata-profile.json --mode changed
```

Modes are `off`, `missing` and `changed`. These add lightweight durable jobs in the ingest transaction; they never run a model during ingestion. Rolled-back ingestion leaves no job, unchanged refreshes do not duplicate jobs, and content/identity changes invalidate stale work. Deletion/history and manual corrections are kept separately from current source rows.

The extraction window shows processed and remaining rows for the current batch, average decode tokens per second, rows per minute, and estimated time remaining. Rows per minute and ETA use elapsed processing time after model load. Decode speed is estimated from completed generation attempts. Add `--progress-json` to a CLI dry run or queued batch to receive the same measurements as structured progress events on stderr.

Run the separate worker when convenient:

```text
python -m local_search.metadata --config local-search.json work --limit 20 --output-dir data/metadata-worker-01
python -m local_search.metadata --config local-search.json work --limit 20 --retry-failed --output-dir data/metadata-worker-retry-01
```

It processes up to that many pending/interrupted jobs, reuses one loaded model, commits short transactions after validation, and exits. It is not an automatically started daemon. Repeat it for subsequent batches; a higher explicit limit supports bulk work after the pilot. Ctrl+C stops the process; interrupted running jobs can resume on the next invocation. Retry-failed is explicit.

The desktop, normal CLI and metadata worker share a GGUF ownership lock to avoid loading two large models accidentally. On managed libraries, close the desktop while the write worker owns the library. Full concurrent app/worker scheduling is a later extension. Reopen afterwards to search and synchronise pending metadata changes, or invoke `library-sync` explicitly.

## Review and database tools

Open the separate review window from **Metadata review** in the main window toolbar, run `run-metadata-review.ps1`, or use:

```text
python -m local_search.metadata --config local-search.json gui
```

The window starts with `needs_review` findings. Filter by title, collection or profile, and move through pages of 50 findings. Counts show the matching queue and overall states. Select a report, compare its proposed fields with current values/manual overrides, inspect supporting quotes and edit values. Field-level issues appear beside the editor. Lists and date intervals have structured editors; malformed structures can be corrected as raw field JSON or reset to unknown and entered afresh.

**Save draft** keeps the proposal awaiting review and leaves current values intact. **Accept and next** treats every displayed field as manually approved, including unchanged suggestions and empty fields. For individual GUI approval, conflicting or missing quotes do not block acceptance. Source identity and field validation still apply, and the original evidence stays in extraction history.

Ctrl+S saves a draft and Ctrl+Enter accepts and advances. **Open original** launches the source. The current-value display can include imported clipper metadata. The review window uses short transactions and needs no model.

### Reusable alias maps

Alias maps start empty. In Extraction controls → Edit fields / prompts, select a text or text-list field, then Edit alias map. Add source spellings and a preferred name, choose Use this map and Save profile as. The profile stores the rules under that field's `aliases` object; no organisation names or mappings are built in. Text/date/numeric fields remain distinct: aliases are supported only for text and text-list values.

Matching uses the whole value, ignoring case, repeated whitespace and Unicode compatibility formatting. Known preferred-name spellings are also normalised to the configured spelling. It does not perform substring or fuzzy matching. Chains resolve to a terminal preferred name; cycles and conflicting spellings are rejected. Text lists retain order and remove duplicate names introduced by a mapping. Allowed-value lists must contain the preferred names.

Extraction asks the model for original source wording, then applies the saved map in application code. Original quotes are unchanged, and each change records original → preferred wording in the result/history. Evidence review displays that mapping beside the source quote. Factual values mapped by the application are marked `normalised`; generated suggestions remain marked generated. Manual overrides remain protected. Mapping does not enable Auto accept or bypass the existing review/JSON-repair policy.

Saving a revised profile defines a new version when it is registered/queued. Existing queued jobs and automatic-ingest policies keep their saved profile; register the revised profile for future work or update the policy explicitly. For existing findings, select rows or all matching filters and use Apply alias map. Choose the saved profile and one/all mapped fields, preview original/preferred values, then save the mappings as manual drafts. This needs no model call and preserves original valid quotes. Approve those drafts separately. Source, field-type, enum and concurrency checks still apply. Changing a map does not silently rewrite accepted values.

For bulk work, Ctrl/Shift-select rows or Select page, then choose Selected findings or All matching filters as the bulk scope. All matching filters includes later pages, not just visible rows. Bulk approve prepares a preview of eligible findings and reasons for skipped findings; confirmation approves that fixed preview set. Invalid or stale findings are skipped, and a finding changed after preview requires a new preview. Bulk preview validates proposed field values and source identity before approval.

Find and replace chooses one metadata field, literal find/replacement text, optional Match case and Match whole value. It changes values and scopes inside that field, including text lists and date/period objects, while leaving evidence quotes and date precision labels out of the search. Numbers and booleans match whole values. Preview shows the before/after values and replacement counts; applying saves manual drafts with inherited quotes cleared. Current accepted values remain intact until you approve those drafts. Invalid target-field replacements are skipped; unrelated existing issues remain flagged for review. Empty find text is refused. Long preview values and large result lists are visibly clipped; the fixed plan still contains every eligible target, up to 50,000 findings. Stop ends at a finding boundary and reports committed, skipped and unprocessed counts.

Extraction controls opens a separate panel in the sidecar. Choose or create a field profile; Edit fields / prompts provides field names/types, field-specific prompts, global instructions, evidence/generated/auto-accept options and scoped lists. Save profile as writes a profile file; it does not migrate or extract anything. Preview migration is read-only; Apply migration explicitly uses the existing backup/migration path.

**Random dry run** generates private reports without metadata writes. A queued batch runs up to the chosen limit, with an optional collection filter and **Include failed jobs** toggle. The progress display uses the actual batch size and shows remaining rows, average decode tok/s, rows/min and ETA. The estimated time remaining becomes available after the first row and excludes model loading. **Open report** opens the latest local report. **Stop process** leaves completed commits saved and interrupted jobs resumable. Close the main app before running a managed-library write batch.

The review window can stay open alongside the main app. Saves use short transactions and reject findings changed elsewhere or based on changed/deleted sources. Close review windows before migrations, restores or replacing a working library. The database must already have its metadata migration applied; opening review does not migrate it or start extraction.

```text
python -m local_search.metadata --config local-search.json jobs --status needs_review
python -m local_search.metadata --config local-search.json review --job JOB_ID
python -m local_search.metadata --config local-search.json review --job JOB_ID --accept
python -m local_search.metadata --config local-search.json values --source-id SOURCE_ID
python -m local_search.metadata --config local-search.json validate
python -m local_search.metadata --config local-search.json backup --output data/library-backup.db
python -m local_search.metadata --config local-search.json restore --backup data/library-backup.db
python -m local_search.metadata --config local-search.json restore --backup data/library-backup.db --apply
```

Review acceptance refuses outstanding validation issues or changed source content. `set-field --source-id SOURCE_ID --profile metadata-profile.json --field FIELD --value-json JSON_OBJECT` stores a typed manual override; for example a string uses `{"value":"Corrected publisher","evidence":[]}`. Pass JSON using the quoting rules for your shell. Manual fields are protected against model reprocessing, and values show whether their content version is stale.

Backup chooses a new local output file and does not overwrite an existing file. Restore is a preview unless `--apply` is supplied; it requires library users to close, retains a recovery backup of current contents and refuses a known different-library UUID. Managed restore changes activation/revision so the rollback is pending for publication rather than silently considered synced. Copy a closed network backup locally before restore. A corrupt active database that cannot pass ownership/open checks needs separate manual recovery from a verified backup.

Reports, model/source paths and raw excerpts are private local artifacts. Generic code/profile examples are publishable; actual field configurations, selections, libraries and reports are excluded from the source release.

Extracted dates are now stored as metadata. The derived Information date search option and relevance/recency experiments remain separate roadmap work.


## Extraction report detail

Set the top-level configuration key **metadata_report_retention** to one of these values.

| Value | Report contents |
| --- | --- |
| compact | Field values, excerpts, validation issues, provenance and attempt timings |
| standard | Compact contents plus the final raw response |
| diagnostic | Full per-attempt prompts and responses, the default for compatibility |

All modes retain the excerpts needed to apply a dry-run report. The setting applies to newly generated reports. Database review records and run history keep their existing detail.

Local GGUF extraction caches the model's SHA-256 using its path and file attributes. Set the top-level **verify_model_fingerprint** to true to hash the entire file on each metadata model load.
