# Local Library Search

Index PDF folders and web clipper SQLite databases in a local SQLite FTS5 library. **Search** works without a model. **Ask** answers questions with citations using a local GGUF or a configured inference server.

1. [Install and launch](#1-install)
2. [Configure sources](#2-configure-your-sources)
3. [Refresh the index](#3-index-inspect-and-update)
4. [Search](#4-search-without-a-model) or [Ask](#5-load-a-gguf-and-ask-questions)

[Desktop controls](LOCAL_SEARCH_NEW_CONTROLS.md) · [Metadata workflow](METADATA_WORKFLOW.md) · [Agent tool reference](LOCAL_SEARCH_TOOL_GUIDE.md)

## 1. Install

Open PowerShell in this project's directory. Use 64-bit Python 3.11 or newer (Python 3.12 was tested).

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-local-search.txt
Copy-Item local-search.example.json local-search.json
```

If `.venv` already exists, reuse it and skip its creation. Plain indexing/search requires `pypdf` and Python's SQLite with FTS5. To add model answers:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-gguf.txt
```

The native runtime may need a compiler or an appropriate prebuilt wheel. Use the [official llama-cpp-python installation instructions](https://llama-cpp-python.readthedocs.io/en/latest/) for your operating system and GPU. Your installed runtime must support the architecture inside the GGUF; a newer model may require a newer runtime. The program does not download model weights.

### Start the desktop interface

```powershell
.\run-local-search.ps1
# Or, to keep startup errors visible in the console:
.\.venv\Scripts\python.exe -m local_search gui
```

In **Settings → Library & sources**, choose the library database and add PDF folders or web clipper databases. To use Ask, select a GGUF or [configure a server](#connecting-to-an-inference-server) under **Local model**. Click **Save settings**, then **Refresh index**. Use **Search** for keyword queries or **Ask** for questions and follow-ups. With a saved configuration, the app opens on **Ask**, the leftmost tab. On first launch it opens **Settings** for setup. The toolbar shows the active server model or whether local weights are loaded. Use **Unload model** in Local model settings to release local weights.

Search, indexing and inference share a background worker. Use **Stop operation** during inference or refresh. Cancellation is cooperative, so native loading, prompt processing or filesystem work can take time to stop. Set **Auto-refresh seconds** to 0 for manual refreshes, or to 300 for five-minute refreshes while the app is open.

For a console-free Windows launch, use `.venv\Scripts\pythonw.exe -m local_search gui` (put that command and the project working directory in a shortcut). Python distributions without Tkinter need their platform's Tk package; the normal Windows Python installer includes it.

## 2. Configure your sources

Edit `local-search.json`. Paths can be absolute or relative to the configuration file. Keep source names unique and stable: they identify collections during updates and deletion reconciliation.

```json
{
  "database": "data/library.sqlite3",
  "sources": [
    {
      "name": "webclips",
      "type": "clipper",
      "path": "C:/Library/clipper.sqlite3",
      "closed_snapshot": false
    },
    {
      "name": "papers",
      "type": "folder",
      "path": "C:/Library/PDFs",
      "ascii_ratio": 0.8,
      "min_words": 20,
      "max_file_mb": 200,
      "max_pages": 2000
    }
  ],
  "model": {
    "path": "C:/Models/model.gguf",
    "context": 12000,
    "output": 2000,
    "gpu_layers": 0,
    "thinking": false,
    "cache_k": "f16",
    "cache_v": "f16",
    "flash_attention": false,
    "kv_offload": true
  }
}
```

You may configure multiple clipper databases and multiple folder roots. Start with a small folder to inspect extraction quality before scanning a large library. Changing a source path while retaining its name replaces that collection's contents on the next complete refresh. Removing an entry from the configuration does not delete its old collection; to start over, choose a new library database path.

The supported clipper schema is `clips(id, title, captured_at, content_text/content_html, ...)`. Configure the path to your own compatible database. The adapter reads current clips, not revision history, asset blobs or annotation bodies. The stored HTML body is converted to searchable text, including clips with no attachments. Distinct stored plain text is included too; identical text and matching paragraphs are not repeated. Scripts and styles are excluded. Clips with neither readable HTML nor plain text are reported as skipped; PDF attachments are not extracted by this adapter, so index those PDF files through a folder source. Refresh the clipper collection after upgrading to update existing entries.

The source database is opened read-only in a SQLite read transaction, including committed WAL contents. On read-only media where SQLite cannot open its WAL infrastructure, close the clipper and set `closed_snapshot` to `true`. That mode makes a temporary private copy, verifies unchanged source bytes, and refuses any WAL/journal sidecar. Never use it as a workaround for an actively changing database. It does not discard a live WAL or alter the source database.

## 3. Index, inspect, and update

```powershell
.\.venv\Scripts\python.exe -m local_search ingest
.\.venv\Scripts\python.exe -m local_search status
.\.venv\Scripts\python.exe -m local_search catalog --status skipped
.\.venv\Scripts\python.exe -m local_search catalog --status error
```

Run `ingest` again whenever files or clips change. To poll every five minutes while the process remains open:

```powershell
.\.venv\Scripts\python.exe -m local_search ingest --watch 300
```

Ctrl+C stops polling. For unattended updates, Windows Task Scheduler can run the absolute path to `.venv\Scripts\python.exe` with arguments `-m local_search --config C:\full\path\local-search.json ingest`; set **Start in** to the project directory. Run one updater at a time. No scheduled task is installed automatically.

Every PDF is SHA256-hashed on refresh, so content changes are detected even if size and timestamps were preserved. Cached extraction is reused for identical bytes and the same extraction policy/parser version, including across copied files. A changed file is re-extracted. Renames become a new location plus removal of the old location; cached extraction is reused. Missing files are removed only after a complete folder traversal. An unavailable root or incomplete directory walk does not prune the collection. Known failed file updates stop serving the previous text under that path. Errors are recorded and retried on subsequent refreshes; a rejected quality result is cached until bytes or quality settings change. Extraction-cache entries for files no longer referenced by any source are removed during successful reconciliation.

PDF extraction runs in a separate process with a 90-second timeout per file. No OCR is performed. Each page must contain enough plausible ASCII-dominant words and printable text; character-mapping damage, fragmented strings, too little text and strongly non-ASCII text are rejected. A mixed PDF can contribute its accepted pages; page acceptance and rejection reasons are retained in the catalogue's `detail`. This heuristic can reject equations, tables or legitimate unusual prose and cannot prove that text is meaningful. Inspect results before relaxing `ascii_ratio` or `min_words`. Relaxing the ASCII threshold alone does not make this an effective Chinese extractor.

### Refresh progress and logs

Refresh discovers a fixed set of candidates and then reports attempts across that set, including cached, skipped and failed entries. New arrivals wait for the next refresh. A failed folder scan keeps its existing index entries, and a cancelled clipper collection rolls back its uncommitted updates. The GUI shows the current phase and counts on Search. Error details are written to `ingestion.log` beside the database. Treat the log as private because it can contain source paths.

## 4. Search without a model

Enter words or phrases and press Enter. Open **Search options** for collection, source type, date, ordering and counting controls. **Simple** input treats terms such as `ABC-123` and `COVID–19` as literal search terms. **Advanced** input adds Boolean, prefix and NEAR operators. **Count all matches** requests an exact total, which can take longer on broad queries. **Search details** shows the compiled query and timings.

Select a result to preview its excerpt or double-click to inspect surrounding text. Use **Read source** and **Read more** to read indexed text. **Load more results** appends matches. **Browse sources** includes skipped entries and their reasons. Right-click a result for source actions. The CLI counts by default and accepts `--no-count`.


```powershell
.\.venv\Scripts\python.exe -m local_search search 'renewable AND capacity'
.\.venv\Scripts\python.exe -m local_search search '(solar OR wind) NOT offshore'
.\.venv\Scripts\python.exe -m local_search search 'NEAR(Adam optimizer, 5)'
.\.venv\Scripts\python.exe -m local_search search 'transformer*' --collection papers
.\.venv\Scripts\python.exe -m local_search search 'revenue' --after 2024-01-01 --date-field published_at --sort newest
.\.venv\Scripts\python.exe -m local_search catalog --title-query 'attention AND need'
```

FTS5 supports quoted phrases, AND/OR, binary NOT, parentheses, prefixes and unordered NEAR groups. Plain words are implicitly ANDed. Queries are passed as SQL parameters; the model never executes SQL. Body search operates on passages of at most 220 whitespace-separated words, so Boolean/proximity matches must occur in one passage. It is not a whole-document Boolean join. Titles have a separate catalogue search. Chinese word segmentation and semantic search are not included.

Results include passage IDs, source IDs, document IDs, page/character locations and dates. Expand a result or read its full document through successive pages:

```powershell
.\.venv\Scripts\python.exe -m local_search context 12 --radius-chars 1500
.\.venv\Scripts\python.exe -m local_search document 3 --start-char 0 --count-chars 8000
```

Replace IDs with those returned by your search. If a repeated passage appears in different documents, expansion requires `--doc-id` from the selected result so it does not silently choose another version's surrounding text. Follow `next_start` to read the remainder. Offsets refer to extracted indexed text. Rejected PDF pages are absent; a full indexed document is not a promise that every original PDF page was readable. Search supports `--offset`/`--limit`; catalogue supports the same pagination. Each returned passage lists up to 20 matching source locations and a total count; document reads show up to 20 sources. Use the catalogue to inspect additional copies.

## Dates and duplicates

| Field | Meaning |
|---|---|
| `added_at` | Webclipper capture time; Windows file creation time; index-first-seen fallback when creation time is unavailable. |
| `added_basis` | Which of those clocks was used. |
| `modified_at` | Filesystem last modification time, for PDFs. |
| `published_at` | Explicit normalized publication date from the clipper, if present. |
| `date_precision` | Publication date precision, when the clipper supplies it. |

Times are normalized to UTC. `after` includes its boundary; `before` excludes its boundary. Date filters apply to individual source occurrences before grouping duplicates. Unknown dates do not pass a date filter. Copying a file can make its creation date recent even when its contents are old. PDF creation metadata is retained for inspection but is never promoted to publication date. Index-first-seen is the date this library first observed the path, not a recovered historical arrival date.

Identical file bytes share an extraction-cache entry. Identical extracted text with the same page/offset layout shares a document. Different layouts retain their page provenance. Paragraphs are split into bounded passages, normalized for Unicode/whitespace, hashed and indexed once; repeated passages show multiple locations instead of filling every result slot. Case and punctuation remain significant. This also handles repeated text between webclips and PDFs when passage boundaries line up. It does not perform semantic or fuzzy deduplication, and a sentence repeated inside otherwise different paragraphs may still appear in separate results. Copies are not independent corroboration. Shared boilerplate remains searchable but is grouped rather than removed.

## 5. Load a GGUF and ask questions

Set `model.path` to your local instruction GGUF, then run:

```powershell
.\.venv\Scripts\python.exe -m local_search model-check
.\.venv\Scripts\python.exe -m local_search ask 'What changed in the recent revenue reports?' --trace data/last-search.json
```

Choose **Quick**, **Balanced**, or **Thorough** in Ask for up to 6, 12, or 24 model responses, including the reserved final response. Existing configurations default to Legacy (up to 24 rounds) if no effort is set. The CLI supports `--effort` and `--max-rounds`. Ask supplies the current UTC date for relative dates such as “recently published” and uses the publication date when known.

Use Ctrl+Enter to submit. During inference use **Guide** to queue a follow-up instruction for the running answer. Expand **Sources** below an answer to see citations. **Details** opens Activity, Thinking and Timing. Ask shows elapsed time, the current round and the latest estimated decode rate as generations complete.

The embedded chat template and tokenizer count the formatted prompt. The **Use 64k total / 8k output reserve** preset allows up to 57,344 formatted prompt tokens within its 65,536-token context. Choose a context size your model and KV-cache memory can support. **Total context tokens** includes the output reserve, which is shared by thinking, tool JSON and the answer. Instructions, history and evidence all consume that space. The 6,000-token evidence notebook default is part of the prompt budget and can be adjusted in **Advanced preferences**. Increase context if useful evidence is being evicted and there is memory headroom.

Ask ordinarily generates without JSON grammar and gets one schema-constrained repair on invalid response format by default. In **Advanced preferences**, you can enable grammar for the first response or disable repair. Tool arguments and citations are validated independently. Duplicate retrieval calls can reuse earlier evidence. Three consecutive rounds of duplicate calls without a successful new call request a final answer. [Agent tool reference](LOCAL_SEARCH_TOOL_GUIDE.md)

Set **Notebook token limit (64–32768)** under **Settings → Preferences**, or `agent_options.note_tokens` in the settings file. The CLI accepts `ask ... --note-tokens 8000` as a per-question override. Existing settings without this field use 6,000 tokens. This is a maximum saved-evidence allowance within the existing total context/output cap, not extra model context. Saves that cannot fit the total context are rejected before changing the notebook. Each saved item includes the whole tool result and its metadata. The model receives used/remaining tokens and item count; the live pane, final summary and local trace also show usage. Oversized saves report current usage, proposed usage and excess tokens, and leave saved evidence unchanged. Remove a note or retrieve a smaller passage to make space; checkpoint retains notes. Empty notebooks report zero tokens.


**Settings → Local model → Thinking** applies to the next Ask question or metadata extraction run after you save. In JSON, set `model.thinking`. GGUF templates must support the thinking toggle. Formatting repair temporarily disables thinking. [Metadata workflow](METADATA_WORKFLOW.md#json-errors-and-recovery)

### Windows, PyTorch DLLs and GPU layers

Before importing llama.cpp, the loader discovers the active environment's `torch/lib`, registers it with `os.add_dll_directory`, and loads available `cudart64`, `cublasLt64` and `cublas64` DLLs from that exact directory. Handles remain alive for the model lifetime. PyTorch itself is not the GGUF inference engine.

To use another installed PyTorch library directory, add this to `model`:

```json
"torch_lib": "C:/PythonEnv/Lib/site-packages/torch/lib"
```

For NVIDIA acceleration, install a compatible CUDA-enabled llama-cpp-python build and matching PyTorch/CUDA dependencies. Use the [official PyTorch installer selector](https://pytorch.org/get-started/locally/) and the runtime's [backend instructions](https://llama-cpp-python.readthedocs.io/en/latest/#supported-backends). CPU-only PyTorch does not contain the CUDA DLLs. Adding DLLs cannot turn a CPU-only llama.cpp build into a CUDA build; the program reports that mismatch if GPU layers were requested. Set `gpu_layers` to `-1` for all supported layers on the GPU, or a positive number for partial offload. Start with `0` to verify the rest of setup. Model weights and KV cache must fit available memory; reducing context or GPU layers can help.

### K/V cache controls and display headroom

The GUI and config expose K and V precision independently: `f16`, `q8_0`, or `q4_0`. They map directly to llama.cpp's `type_k` and `type_v`. F16 is the conservative default; quantized caches reduce cache memory but can affect quality. No local 27B cache-quality comparison has been run here. Quantized V requires `flash_attention: true`; unsupported types or that incompatible combination are rejected before loading. Model/backend support still depends on the installed runtime. `kv_offload` maps to its `offload_kqv` option and can be disabled to keep those operations off the GPU.

When one GPU drives both the desktop and inference, leave headroom by reducing GPU layers, context length and/or cache precision. These controls do not impose a hard VRAM reservation for Windows. The Tk GUI itself does not load a second model or use a GPU-rendered browser engine. The desktop and metadata worker share a model-ownership lock to prevent a competing large model load.

## Troubleshooting and validation

- **Missing PDF library:** install `requirements-local-search.txt` with the same Python that runs the program.
- **Unable to open clipper database:** verify the main path; for a closed database on read-only media use the explicit closed-snapshot mode above. Do not delete WAL files.
- **Clipper discovery diagnostics:** the refresh report and `ingestion.log` include the failing stage, resolved source path, local/network classification, access mode, WAL/SHM/journal presence, rows discovered and available SQLite error details. Schema failures also list discovered clip columns. Hints distinguish local live access from closed snapshots and network exports; clip titles and bodies are not included in these diagnostics.
- **No PDF results:** inspect `catalog --status skipped` and `catalog --status error`; the file may be a scan, encrypted, malformed, or rejected by text-quality checks.
- **No search matches:** broaden the query, quote punctuation, try fewer AND terms, and use title search. Zero hits do not prove absence.
- **DLL/model architecture errors:** verify 64-bit Python, runtime/model compatibility and CUDA versions; test CPU mode first.
- **Wrong answer despite a correct citation:** inspect the saved trace and original source. A real citation does not guarantee a correct interpretation.

## Connecting to an inference server

In **Settings → Local model**, choose `server` as the backend, enter the base
URL and served model ID, and save. Use **Test model / server** to verify a
generation. If the server requires authentication, enter the *name* of the
environment variable that holds its bearer token and start the app from an
environment where it is set. Use HTTPS for connections that leave a trusted
local network.

The equivalent `model` settings in the app JSON are:

```json
{
  "backend": "server",
  "server_url": "http://localhost:8080/v1",
  "server_model": "your-served-model",
  "server_protocol": "llama.cpp",
  "context": 32768,
  "output": 4096,
  "thinking": false
}
```

Select **OpenAI-compatible** for a generic chat endpoint. It needs to support
streaming chat completions. Configure thinking on that server. The llama.cpp
protocol passes the thinking setting and tries the server's prompt token-count
endpoint. With a generic server or an older llama.cpp build, the app uses a
conservative UTF-8 byte estimate. Set the context cap to the context available
per request on the server. Grammar repair uses schema constraints with
llama.cpp. For other servers that support schema-constrained responses, set
`server_json_schema` to true.

Ask and metadata extraction use the selected backend in both the GUI and CLI.
The app sends text prompts and retrieved excerpts to the configured server.
Indexing, retrieval, reranking and stored results stay with the desktop app.
The server reports token usage when supported. The app uses server timings when provided and otherwise estimates decode
throughput from streamed text arrivals. Stop closes the client stream after
the next read returns. `server_timeout` controls the connection/read timeout
and defaults to 180 seconds.

## Editing prompts

The editable UTF-8 `prompts.txt` beside this README contains named sections:

```text
[search.system]
The system instructions for library questions...

[metadata.system]
Instructions for the standalone metadata trial...
```

`search.system` supplies the system prompt for **Ask** and the CLI `ask` command. Preserve the documented JSON action names and fields when editing it. Host-side tool validation, citation checks and context limits remain enforced.

`metadata.system` supplies the standalone demo prompt. The metadata review workflow takes its extraction instructions from the selected field profile. [Standalone demo](METADATA_DEMO_README.md) · [Metadata workflow](METADATA_WORKFLOW.md)

The app uses the bundled file by default. Select another file under **Settings → Preferences → Advanced preferences → Prompt library**, or add `"prompts_file": "my-prompts.txt"` at the top level of your JSON configuration. Custom relative paths resolve against the configuration directory; blank/unset uses the bundled file, independently of the working directory. CLI and GUI use the same selection. **Load & test model** retains its fixed READY probe.

Edits apply to the next question without restarting or reloading the model. Each question reads its prompt once; its local result/trace records the selected section and a SHA256 of its text. Prompt text, chat formatting and evidence all count toward the total token cap. Missing files, duplicate/empty sections, or a missing `search.system` fail explicitly rather than silently falling back.

Use a section header on its own line. Text is literal: there is no variable substitution, include processing or code execution. Preamble lines beginning with `#` are ignored before the first section; within a section every line, including `#` lines, is prompt content. Prompt files are limited to 1 MiB. Keep custom private prompts outside the source-release directory; the supplied generic `prompts.txt` is intended to be published with the app.

## Optional CPU or GPU reranking

Reranking is **off by default**. It applies to Ask and CLI `ask`, and optionally to manual Search when a separate relevance question is supplied. Catalogue browsing, document reading and ingestion do not rerank. The result view distinguishes question-ranked results from keyword fallback and newest-first bypass.

FTS5 first retrieves a bounded pool of passages satisfying the original Boolean/proximity query and source/date filters. A separate CrossEncoder then scores each **(original natural-language question, passage text)** pair. The search model may provide `relevance_query` to focus that comparison. The scores estimate relevance; they are not confidence probabilities, factual verification or freshness scores. The reranker cannot discover documents outside the FTS candidate pool.

### Install the optional runtime

Use the same Python environment as the application. Install the CPU or CUDA PyTorch build appropriate to your machine using the [official PyTorch installation selector](https://pytorch.org/get-started/locally/), then:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-reranker.txt
```

CPU-only PyTorch can run CPU reranking but cannot run it on CUDA simply by changing the dropdown. PyTorch's CUDA support is separate from the llama.cpp CUDA build used by the GGUF. Reranking runs in an isolated process so its framework/DLL state is separate from GGUF inference. No reranker dependency is imported or model loaded when the feature is disabled.

### Use local weights

Obtain a compatible **trained scalar CrossEncoder reranker** and keep its entire exported model folder locally, for example `C:/Models/Reranker`. This is **not a GGUF**, and a lone weights file is insufficient. The folder needs its architecture/configuration, tokenizer files, weights (`.safetensors` or the model's supported format) and any module/submodule files supplied by the model author. For a modular Sentence Transformers export, preserve `modules.json` and folders such as pooling/dense/normalisation modules; copying only the root encoder can omit the trained scoring head.

The local CPU integration was checked with `cross-encoder/ettin-reranker-17m-v1` (revision `9e4aa35321a6dd1a43ca313f500c4b4f7cfb5cc6`). The app does not bundle, download or automatically update those weights. Use the complete corresponding local export and retain its licence/provenance separately. A generative chat model or embedding-only model is not interchangeable with a trained reranker.

In **Settings → Reranker**:

1. Browse to the local model folder.
2. Select **cpu** or explicitly **cuda:0** (the first visible CUDA GPU); **cuda:1** is also available for a second GPU. CPU is the default. Advanced configurations can use another `cuda:N` device.
3. Set **Candidates to rerank**, from 1 to 1,000 (default 40). This controls how many eligible lexical passages are scored, not the size of the whole library.
4. Set the maximum results returned per model search, from 1 to 20 (default 5). The model can request fewer. Further pages cover the same frozen candidate pool.
5. Enable reranking, save settings and ask a question.

A corresponding top-level configuration section is:

```json
"reranker": {
  "enabled": false,
  "model_dir": "C:/Models/Reranker",
  "device": "cpu",
  "candidates": 40,
  "top_k": 5,
  "batch_size": 8,
  "threads": 2,
  "max_pair_tokens": 512,
  "timeout_seconds": 5,
  "startup_seconds": 60
}
```

Relative model-folder paths resolve against the configuration directory. GUI setting changes apply on the next question. The process/model is reused across questions with unchanged settings. **Unload / reset reranker** releases it and permits retrying a previously failed load. **Unload model** releases both models. CLI `ask` uses the same settings and releases its reranker on exit.

### Limits, GPU use and diagnostics

Larger candidate pools cost more work; increasing batch size can improve throughput at the cost of more memory. Increase the scoring timeout if larger pools exceed it. The pair-token limit counts the complete query/passage pair using the reranker's tokenizer. If a pair exceeds that budget, the entire pool retains lexical order rather than silently truncating evidence. Raise the pair budget only within the selected model's supported capacity.

CUDA use is opt-in. Its model, framework context and batches consume VRAM alongside the GGUF, K/V cache and display. There is no automatic memory reservation or GPU quantisation. Reduce batch size, choose CPU, or unload the reranker if necessary. GPU execution requires a compatible GPU/PyTorch installation; it has not been performance-tested on this development machine's CPU-only PyTorch build.

Model loading is local-files-only with remote code disabled. Missing models/dependencies, unavailable CUDA, out-of-memory errors, invalid scores and deadline failures produce an explicit lexical-order fallback **within the candidate pool**. A timed-out worker is terminated, and fatal failures are not repeatedly retried until reset/settings change. Stop inference also cancels reranking at a short polling boundary.

For complete lexical enumeration, the model can set `search_scope:"exhaustive"`; `sort:"newest"` also bypasses reranking. Shortlist responses identify `match_scope:"candidate_pool"`, its size and whether more lexical results exist outside it. Paging is frozen within a question's database snapshot. Expired pools require restarting at offset zero; they are not silently rescored halfway through pagination.

The timing breakdown separates **FTS searches** from **Reranking / shortlist work**. The local question trace records candidate IDs, ranked IDs, relevance question, device, scores, pair-token counts, fallback reasons and cold/warm load/scoring time. Compare identical questions and sources with the toggle off/on before treating it as an improvement. Neither an answered question nor a higher score proves better answer quality.

## Metadata extraction and review

The production [metadata workflow](METADATA_WORKFLOW.md) supports custom field profiles, seeded dry runs, durable jobs, reviewed acceptance and migration/backup tools. Open **Metadata review** in the main window toolbar for filtered review, editing and acceptance. Its **Extraction controls** panel manages profiles, random trials and bounded queued batches.

Ask supports local saved conversations, multiline input, retry/copy/export and an in-app citation passage viewer. Settings are applied explicitly with **Save settings**. See [the controls guide](LOCAL_SEARCH_NEW_CONTROLS.md) for active-library/sync state, JSON options and evidence-retention details.

## Standalone metadata extraction demo

Use [demo_metadata_extraction.py](demo_metadata_extraction.py) to extract reviewable metadata from any number of source row IDs in your own local text file. It reads the library without modifying it and creates an HTML/JSON report with evidence, exact evaluated excerpts, filenames, paths and original-source links. See the [demo setup and prompt guide](METADATA_DEMO_README.md) before running. Source-ID lists, documents and generated reports are not included in this repository.


## Source actions

Right-click a Search result or an Ask source and choose **Copy link for email**. PDFs
copy a filename and file URI. Web clips copy the title and original web URL.
On Windows the app tries to include an HTML hyperlink and provides plain text as a fallback. PDF links need a path the recipient can access.

To add menu items, set `"source_actions_file": "source-actions.example.py"`
in the app config. Relative paths are resolved beside the config file. The
module's `ACTIONS` list controls menu order and which source kinds can use each
action. Use a Python file you trust, since it runs with your app's permissions.

Each callback receives a `SourceContext` with title, kind, cited PDF page,
PDF path or web URL, and a metadata dictionary. Use `source.metadata_values` for plain custom values and
`source.metadata_origins` for their provenance. The original `source.metadata`
property also contains built-in source properties.
Return a `ClipboardLink` to copy a link, a string to show a status message,
or `None` after performing an action.

## Importing custom web clip fields

Add a `metadata_map` object to the clipper entry in your app config. Its keys
are library field names and its values select columns from the clipper's
`clips` table.

```json
"metadata_map": {
  "author": "byline",
  "site_name": "site",
  "topics": {"column": "tags_json", "format": "json"}
}
```

A column name on its own imports text or numbers as stored. Use
`"format": "json"` for a column containing JSON, such as an array of tags.
Null and blank values are skipped. Use custom field names distinct from
built-in fields such as `title` and `published_at`.

Refresh the library to import these fields for existing and new clips. The
library stores them with each clip's source details. Source hooks can read
them via `source.metadata`. Use `source.metadata_values` for plain custom
field values and `source.metadata_origins` for their origins. Manual overrides take precedence, followed by mapped values and current accepted extraction. The metadata extraction worker
continues to use the selected extraction profile and the indexed excerpts.
Missing columns or invalid mapped JSON are reported as refresh errors for the
affected clipper source.

## License

MIT. See [LICENSE](LICENSE). Optional dependencies retain their respective licenses; model weights must be obtained and used under their own licenses.


### PDF refresh modes

Quick refresh is the default for PDF folders. The first refresh records file attributes and the extraction policy. Later refreshes skip hashing PDFs whose saved attributes and policy match. Sources with a refresh warning are retried.

Run **python -m local_search ingest --verify** to hash every PDF, or set **refresh_mode** to **full** on a folder source to do this every time, including from the GUI. Verified files can still reuse extraction results keyed by their content hash and policy.


### Inference controls

Set **metadata_concurrency** to 1–8 in the main configuration. It defaults to 1 and applies to queued server extraction. Start with 2 if the server can process parallel requests. Each job receives its own session and cancellation scope. The scheduler serialises writes to the library.

Set **agent_options.tool_output_tokens** to a value such as 512 to cap exploratory Ask responses. The configured model output limit applies to final synthesis. If an exploratory response hits the cap and another round is available, Ask uses the next round for synthesis. The cap is opt-in because Qwen thinking and early answers also use space in exploratory rounds.

For a small reproducible comparison, run **python -m local_search.benchmark --config local-search.json --tool-tokens 512** with a Qwen model configured. It uses synthetic documents and reports answer text, expected-term checks, wall-clock time and token usage where available.


### Uploaded clipper PDFs

Refresh the library to index PDF attachment names and references from the clipper. Right-click a result or an Ask citation to save the PDF or open a classic Outlook draft with it attached. Outlook drafts require Windows, classic Outlook and the optional pywin32 package. The action opens an editable draft for you to send.

Set the optional service_url on the clipper source in the JSON configuration to the clipper's HTTP(S) base URL. This enables Open in clipper and Open PDF and allows retrieval across machines. Without it, saved PDFs can be retrieved from a locally readable clipper database. Network database sources require the HTTP service for attachment retrieval.

Custom actions can use Action(..., requires_pdf=True) with the default source kinds, and access source.attachments, source.has_pdf, source.pdf_bytes(index) or the source.pdf_path(index) context manager. The index defaults to the first PDF, with the primary PDF listed first. A temporary file from pdf_path is available for the duration of the context manager.


### Per-source refresh policies

In **Settings → Library & sources**, select a source, choose **Set refresh policy**, and save Settings. **Every refresh** is the default. **Scheduled** checks the source on the first regular refresh after the interval elapses. **On demand** skips routine scans entirely. Existing results stay searchable for skipped sources. Changes and deletions become visible after the next scan.

Use **Refresh selected source** to check one source immediately. The source table shows the last successful check in local time. Failed or cancelled checks leave that timestamp unchanged. A scheduled source with no successful check is due immediately. An on-demand source needs one explicit refresh to populate its index.

In JSON, set refresh_policy to every, scheduled or manual on the source entry. For scheduled sources, also set refresh_interval_hours, such as 168 for weekly checks. These policies apply to PDF folders and clipper databases. The CLI accepts **ingest --source COLLECTION** (repeatable) and **ingest --all-sources**. The existing **ingest --verify** checks all PDFs regardless of policy unless narrowed with **--source**.

See the [right-click and metadata transfer reference](LOCAL_SEARCH_TOOL_GUIDE.md#right-click-source-actions-and-metadata-transfer) for the full menu and Python callback contract.
