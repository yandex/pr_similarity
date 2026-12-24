# Changelog

## 0.3.9

- Use **Copy link** to share leaderboard filters, sort order and scoring
  settings. Filters stay selected when a run is temporarily unavailable.
  Reports opened from the leaderboard inherit those settings, even
  in a new tab. Changing or resetting metrics updates the web report URL.
  Reload, Back and Forward restore the selection from the URL.
- Leaderboard links preserve date ranges in UTC with microsecond precision.
  The viewer shows local time offsets during repeated hours and warns when it
  adjusts a skipped time or drops an invalid date or unavailable filter.
- The status checkboxes and **Tasks** counts on the leaderboard, in web reports
  and in offline HTML reports now follow the same order (OK, Timeout, No-op,
  Fail). The first three statuses remain selected by default.
- The benchmark removes temporary Python command copies even after repeated
  Ctrl+C or a log closing error. If SIGINT or SIGTERM first arrives during
  cleanup, the command exits with 130 or 143 respectively and keeps the saved
  run result. SIGKILL can still leave temporary files behind.
- The benchmark sandbox smoke test now expects OpenCode 1.19.6 when
  `BENCHMARK_TEST_OPENCODE` is set.
- Source exports now include module files even when the checkout sits inside
  a directory such as `build/` or `dist/`. The exporter skips build artifacts
  within the checkout and stops if it cannot read a required directory.

## 0.3.8

- Local agent resources now decode percent escapes in absolute `file:` URIs
  exactly once. A URI can name a plugin such as `my%20plugins/plugin%23v1.js`,
  and the installed plugin keeps its original filename. Existing frozen inputs
  keep their original bytes.
- URI glob patterns preserve literal encoded characters and support bracket
  classes and ranges. If correcting a URI selects different resources from an
  earlier run, start a new run.

## 0.3.7

- Benchmark tests that compare results with the viewer now skip when the viewer
  environment is absent. Install it to run both conformance tests.
- Process-cleanup and live-native SIGKILL tests now skip when Linux procfs
  cannot list a known child process. The benchmark Development guide explains
  these prerequisites and how to set `PYTHONHASHSEED` for direct pytest runs.

## 0.3.6

Changes since 0.3.5:

- Local agent resources now support recursive globs. For example, `rules/**/*.md`
  includes Markdown files directly under `rules/` and at every depth below it.
  Repeated matches within a pattern are included once. If the corrected pattern
  selects more files than an older run used, start a new run.
- The benchmark rejects symlinks selected or traversed by a resource glob and
  special files such as named pipes before reading or copying them. Selecting a
  whole directory includes its hidden files and omits empty directories from
  the installed input. The benchmark and viewer now validate directory contents
  in the same order used to compute the configuration identity.
- The leaderboard and run reports show token efficiency (score per billion
  agent tokens). A positive partial token count gives an upper bound when the
  score is known. The leaderboard can sort by this metric. Online and offline
  reports also show each task's weight and contribution to the run score, plus
  the source and coverage of cost estimates.
- The leaderboard fits the widest expanded basket. Side-by-side diffs in the
  viewer and standalone HTML now show truncation warnings only on the affected
  side.
- Viewer Settings groups server and storage measurements, operation activity,
  and basket controls. Storage cards stay visible during refresh and retain the
  last complete measurement if a new inventory cannot finish.

## 0.3.5.6

- Fix false truncation warnings in the viewer and standalone HTML diffs. An
  oversized human or agent file no longer triggers a warning on the other panel.

## 0.3.5.5

- Show token efficiency (η) on the leaderboard and in online and offline run
  reports. With a known Score and a positive partial token subtotal, η shows
  an upper bound (≤). A missing Score or a missing or zero denominator shows
  a dash. Choose Token efficiency in Sort By to rank runs.
- Size the leaderboard to the widest expanded basket and group telemetry cards
  on the run page. Hover over or focus Cost to see pricing details and coverage.

## 0.3.5.4

- Show each task's weight and contribution to the run score in the Task Score
  tooltip in the viewer and standalone HTML reports.

## 0.3.5.3

- Arrange Settings as Server & storage, Activity, then Baskets.
- Place Reload settings below storage usage and Save basket layout below baskets.

## 0.3.5.2

- Show storage usage categories as cards that stay visible while measurements update.

## 0.3.5.1

- Make Settings easier to scan with operation progress below basket controls and
  server/storage usage cards refreshed by Reload settings.
- Hide unavailable storage metrics when using mock storage.

## 0.3.5

- Save published runs locally before confirming success, then back them up to S3.
- Keep cached results available during S3 outages and restore archived runs when opened.
- Recover interrupted publications without uploading an already saved archive again.

## 0.3.4.2

- Color added and removed line counts in Human and Agent file headings,
  in both Diff and Full file views of the viewer and local HTML reports.

## 0.3.4.1

- Make setup quieter, with progress messages and reusable environment paths.
- Fix package-data warnings and consistently use the selected setup package index.

## 0.3.4

- Refresh the viewer and offline HTML with clearer task metrics, setup details,
  and a **Diff / Full file** selector for human and agent changes.
- Improve catalogue and administration screens, including drag-and-drop basket ordering.
- Preserve interrupted attempt history through resume and publication; show unknown
  historical usage as incomplete instead of zero.
- Improve publication recovery and background catalogue refresh. Administrative
  refresh now queues work; check `/admin/stats` for completion.
- Add a read-only run-integrity audit skill for VCS, network and filesystem evidence.

> [!IMPORTANT]
> Update benchmark and viewer together before publishing recovered runs.
> See [saved-data compatibility](README.md#reading-data-from-earlier-releases).

## 0.3.3

- Show known request-level token and cost subtotals inside incomplete final
  attempts in the viewer and standalone benchmark HTML, with visible partial
  labels and independent task/request coverage for each measurement.
- Preserve selected repricing precedence, exact monetary aggregation, measured
  zero and historical totals without inventing request coverage or new prices.
- Validate display evidence before creating a durable publication operation and
  when refreshing existing publications. Rejected uploads preserve existing runs
  and restartability; compact display caches avoid rereading usage on each GET.
- Keep benchmark artifact schemas, saved values, publication archives and
  retry/resume behavior unchanged. Regenerate existing HTML to show the new
  details; supported publications need no re-upload.

## 0.3.2

- Stop ChatGPT OAuth runs on an explicit `usage_limit_reached` response, preserve
  active attempt evidence and leave unfinished tasks available for manual resume.
  API-key runs and ordinary rate-limit errors retain their existing policy.
- Deliver complete native event lines promptly while masking credentials across
  stream chunks. Quota cancellation no longer waits for process exit or timeout.
- Preserve the original quota cause through stream and evidence-write failures,
  and keep native retries pending after host-only scoring recovery.
- Keep v0.3.1 artifact schemas and frozen run identities compatible; existing
  attempts saved as ordinary agent errors are not automatically reclassified.
- Normalize Python import ordering and clarify static typing across all three
  modules while preserving existing serialized schema contracts.

## 0.3.1

- Wait for a shared Git cache until it becomes available or the run is cancelled.
  Queue contention no longer fails attempts with `cache_locked` or consumes their
  retry budget. Individual Git commands retain their configured timeouts.
- Preserve v0.3.0 artifact schemas and run compatibility, including resume,
  rescoring and repricing with the existing identity checks.
- Refresh all three package versions and the generated source release manifest.

## 0.3.0

- Agent attempts use isolated Python 3.12 environments derived from the benchmark
  setup interpreter. Runtime provenance is frozen per run and verified on resume;
  standard Python paths and shebangs select the attempt venv. System command
  directories are copied once per invocation and shared read-only; installed
  packages remain private to each attempt. Python preparation fails before model
  calls and retains logs. Historical artifacts remain read-only where supported,
  with deprecation warnings.
- Introduce independently owned object models and a layered module layout for
  collector, benchmark and viewer; preserve CLI and HTTP operation interfaces.
- Move collector stages/baskets to v3 and run/report/state/archive/native evidence
  to v2. Keep published basket v1/v2 inputs and viewer reading of old reports.
  Cross-version resume/reprice/rescore and collector checkpoint resume are unsupported.
- Ship ten frozen v3 baskets for pandas and OpenSearch, with disjoint sets of
  1, 5, 10, 25 and 100 tasks per repository. Read existing v1/v2 baskets unchanged
  with a deprecation warning; preserve saved run inputs and compatibility fixtures.
- Remove implementation/lock-file fingerprints and calculator source snapshots
  from persisted identity. Keep semantic metric/calculator versions and exact
  hashes for artifact content, policies and frozen inputs.
- Align local HTML with the viewer run page; remove the compare command.
- Confirm setup with `[Y/n]` for existing environments; upgrade pip before dependencies.
- Provide complete configuration references under each module's `examples/`,
  with a GPT-6.1 Sol medium baseline using ChatGPT OAuth and the `baseline` tag.
  Move detailed operating guides out of the module quick starts.
- Include configuration examples and module guides in the verified source export
  and its generated v0.3.0 file manifest.

## 0.2.0

- Upgrade the basket collector to schema v2 with explicit population coverage,
  omissions, selection fingerprints and stage lineage. Resume failed records
  with separate retry, partial-export and reselection decisions; preserve the
  last published basket until a replacement is ready.
- Accept frozen basket v1 and v2 in benchmark and viewer, validating content,
  lineage and report bindings. Keep original basket bytes on resume and
  publication; legacy v1 inputs receive an upgrade notice.
- Include ten disjoint 2026H1 v2 baskets: pandas and OpenSearch, each with
  1, 5, 10, 25 and 100 tasks. Retain the original v1 examples under `legacy/`.
- Align the READMEs and repository operator skills with v2 collection,
  benchmark execution, artifact inspection and verified HTTPS publication.
- Record the product release version in the source export manifest and verify
  it against all three module versions, alongside file sizes and SHA-256 hashes.

Collector v1 checkpoints cannot be resumed by the v2 collector; start a new
output directory. Existing frozen v1 baskets remain supported. Product release,
basket schema and agent config versions are independent. Update benchmark and
viewer together before publishing v2 runs to an older deployment. Follow
[current format guidance](README.md#reading-data-from-earlier-releases), including package reinstallation,
SQLite backup and rollback. Persistent hosting is covered by the
[Linux service recipe](viewer/docs/deployment.md#persistent-linux-service).

Python 3.12 and Linux x64 agent execution remain the supported benchmark setup.
OpenCode examples retain 1.18.33; live smoke checks also cover 1.19.3.
macOS benchmark/viewer execution has not been validated for this release.

## 0.1.1

- Check whether a discovered bubblewrap supports the sandbox options before starting
  agents. With `sandbox.auto_install: true` (the default), an incompatible system
  build, such as Ubuntu 22.04's bubblewrap 0.6.1, is skipped with a warning and the
  benchmark uses its verified, pinned copy from the user cache.
- When automatic installation is disabled, stop with an error that identifies the
  incompatible executable and version and explains both remedies: install a
  compatible bubblewrap (upstream 0.8.0 or newer) or enable `sandbox.auto_install`.
  Do not announce a fallback when it is disabled.
- Detect supported options rather than relying on the version number, so compatible
  distribution backports remain usable. Explicitly configured custom executables
  remain the operator's choice; user namespace support is still required on the host.

## 0.1.0

- Build frozen coding baskets from merged GitHub pull requests and GitLab merge requests.
- Run pinned OpenCode in before-only bubblewrap sandboxes and compare edits with human changes.
- Inspect source triplets, native events, readable logs, scores and usage; resume and rescore saved evidence.
- Save native configuration and declared resources once per run, with verified attempt references.
- Publish portable archives to a standalone viewer with accounts, run comparison and file diffs.
- Show native OpenCode configuration separately from benchmark metadata.

Collector and benchmark require Python 3.12. Agent execution requires Linux x64
with glibc and working bubblewrap user namespaces. Viewer requires Python 3.12
or newer; its deployment is separate. OpenCode examples pin 1.18.33.

Similarity measures agreement with human edits; it is not a test pass rate.
Executable-bit-only changes are outside the v1 metric scope. Run layouts without
the required registry and shared agent input are unsupported; automatic migration
is not provided.
