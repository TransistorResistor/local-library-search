# Reliability and performance roadmap

## Phase 1 · Reliability

- [x] Reset cancellation between server extraction rows.
- [x] Reactivate stale jobs when the same source, content and profile recur.
- [x] Report eligible, covered and deferred sources, plus job outcomes including reactivation and existing terminal records.
- [x] Classify web clips using clip identity when the capture date is missing.
- [x] Claim queued jobs atomically under an OS lock per library. A later run can recover running jobs after the lock is released.
- [x] Stop the queue on inference server failures and return the current job to pending.
- [x] Keep the last indexed PDF after refresh exceptions. Refresh reports the failure and stores it in the source details until a successful refresh replaces them.
- [x] Include portable regression tests in the release checkout.

## Phase 2 · Performance

- [x] Reduce repeated token counting during prompt preparation.
- [x] Cache GGUF fingerprints using file identity and attributes.
- [x] Add quick refresh for unchanged PDFs and a full verification mode.
- [x] Batch backfill queries and shorten write transactions.
- [x] Batch search result locations and counts.
- [x] Add configurable extraction report retention.

## Phase 3 · Inference

- [x] Add configurable server concurrency with individual job ownership.
- [x] Make cancellation and timeouts responsive throughout a request.
- [x] Apply separate output budgets to tool calls and final answers.
- [x] Track new evidence and detect stalled research.
- [ ] Run the bundled throughput and answer checks with live Qwen weights or a configured endpoint.

## Phase 4 · Structure

- [x] Centralise metadata field state.
- [x] Separate extraction scheduling from inference.
- [x] Split large GUI modules by responsibility.
- [x] Consolidate model lifecycle management.

## Additional review findings

- [ ] Preserve source identity across verified file or URL moves.
- [ ] Run portable regression tests in GitHub Actions.
