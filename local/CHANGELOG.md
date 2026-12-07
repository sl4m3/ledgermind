# Changelog

## Unreleased

### Added

- `release-local.py checksums --assets-dir <directory>` writes `checksums/<version>.sha256` in `sha256sum` format for every asset of a release; `checksums/5.3.0.sha256` records the published 5.3.0 assets.

### Fixed

- Commands run without `--home` (`rotate-token`, `init`, `secrets`, `backup`, `maintenance`, `serve`, and the others) now address the directory of the installed service, `<data_dir>/local`, so a rotated token reaches the running service. The pre-installer `~/.ledgermind/local` is used only when no installation exists and that directory is present, with a warning. A running service keeps its previous token until it restarts.
- The output of the Local API and the embedding service is written to `logs/local.log` and `logs/embedding.log` in the state directory instead of being discarded. Logs above 10 MiB are rotated when the process starts, and a failed Local start names the log file.
- When the embedding service (port 8767) cannot run (another process holds the port, or the service exits with an error such as an out-of-memory kill or a missing model file), `status` and `doctor` report that semantic recall is unavailable with the reason, and `embedding.log` records each attempt with its reason. Local keeps running in that state and is no longer stopped and restarted on every acquire. Retries follow a back-off schedule: the first one at once, then after 60 seconds, then every 300 seconds; a service that stays up for 60 seconds resets the schedule.
- `install.ps1` stops before any download with exit code 3, because no Windows installer is published with this release.
- Linux aarch64 is refused by platform detection with a clear message, including in `update`, instead of being treated as a supported platform.
- Fixed installer and runtime lock files that could not be locked on Windows and grew on every acquisition; the lock file is now only a lock target.
- Fixed a race in the service lock where two processes could both take over a stale lock and run as the service owner at the same time. A lock directory whose permissions cannot be changed (for example, one owned by another user) no longer prevents the service from starting.
- Fixed the macOS Keychain secret being visible in the process list; it is now sent to `security` on standard input, and secrets containing double quotes, backslashes, line breaks, or NUL characters are rejected with a clear error.
- Fixed the bootstrap installer (`install.sh`) using a predictable temporary path under `/tmp` and skipping cleanup when it replaced itself; it now downloads into a private `mktemp` directory, removes it on exit or interruption, and returns the installer's exit status. On Linux aarch64 it now stops with a message that Linux on ARM is not available yet, because no aarch64 build is published in this release.
- Core inside Local erases round text by the retention window across all statuses. Local now runs a light Core pass (`retention_only`) in the background at startup, on the first retention-worker iteration after readiness, and then once a day; the full maintenance pass no longer rebuilds object cards or queues embedding jobs on that schedule. A round older than the window cannot be replayed: automatic and manual replay skip it, and a manual replay reports the skipped rounds as `skipped_erased_text` plus `erased_failed_rounds` from the Core.
- Lifecycle hooks finish within the host's hook timeout. A tool hook only renews a runtime lease that is already held and never starts the runtime. A prompt hook that has to wait for a cold runtime start returns without recall while the start continues in the background. Stop delivers only the rounds that fit in its remaining time; the rest stay queued for the next Stop or the background worker. If the session state stays locked past the hook's time, the tool event is skipped rather than delaying the agent.
- The Hermes plugin adds LedgerMind's `site-packages` directory to Hermes only when both use the same Python minor version, so compiled packages built for another Python are no longer loaded into Hermes.

### Changed

- The Round Semantic output budget (`LEDGERMIND_ROUND_SEMANTIC_OUTPUT_BUDGET`) must be between 1 and 50000 tokens, the same ceiling as `max_output_tokens` in model requests. Values outside this range are not passed to Core, and the README describes the variable. Parsing is strict: after surrounding whitespace is trimmed, only ASCII digits are accepted, so signed values, underscores, and non-ASCII digits are rejected like any other malformed value.
- Platform support documentation now matches the release: macOS, Windows and Linux on ARM are not available yet, no build is published for them, and they are not supported secure-release targets; Linux x86_64 is the only installation platform. The documentation no longer promises installation from source.
- The README no longer describes an OpenRouter batch webhook (`LEDGERMIND_BATCH_*`): no code that ships with Local implements it. The Core build instructions no longer point to the private `ledgermind-core` workspace.
- Platform bundles include the license files under `LICENSES/`: Local's `LICENSE`, `NOTICE` and `COPYING`, and Core's license. They are covered by the signed bundle manifest. The bundle builder (`local/scripts/build-platform-bundle.py`) requires the new `--core-license` option and accepts only `--platform linux-x86_64`; no Linux aarch64 bundle is built.

## 5.3.0 - 2026-12-04

### Added

- LedgerMind Local now runs natively on Windows 10/11 (x86_64) and on macOS (Apple Silicon and Intel), using each system's own isolation mechanism for the secure profile. Installers for Windows and macOS are not part of this release.
- On macOS, stored credentials can use the system keychain, and setup checks the required isolation capability before Core starts.

### Changed

- Setup and diagnostics now recognise the current platform and name the missing isolation capability instead of failing later.

### Fixed

- Fixed Windows failures when saving state and queued deliveries: file names are always valid on Windows, state is flushed to disk, and an interrupted write no longer leaves a truncated file.
- Fixed an update failure on Windows where a file that had just been written could not be replaced, and a restore could fail because the knowledge database was still open.
- Configuration files saved with a byte-order mark are now read correctly.

## 5.2.0 - 2026-12-02

### Added

- Added eight more client integrations — Antigravity (CLI, Desktop and IDE), Cursor / Grok Build, GitHub Copilot CLI and VS Code, Windsurf, Kiro, Factory Droid, Cline and Kilo Code — bringing the total to 13, each supporting connecting, enabling and disabling, status checks, and installation detection.
- Added round health metrics in LedgerMind Cloud, one-command reprocessing of failed rounds within the 14-day window, and alerts for failed and stuck rounds.

### Changed

- After a core update, previously failed rounds are automatically resubmitted for processing once; temporary provider errors are consistently treated as retryable, with retries spaced further apart.
- Conversation text used for processing is now deleted at the next cleanup after successful processing; failed and partially processed rounds keep it for a limited time for diagnostics and reprocessing, then it is deleted. Stored knowledge, metadata, and billing are unaffected.

### Fixed

- Fixed an update and rollback failure where an interrupted update could permanently block later updates and rollbacks; the block now clears automatically, and error messages name the file involved.
- Fixed workspace data cleanup so it also removes related diagnostic records, leaving no leftovers.

## 5.1.0 - 2026-11-28

### Added

- Added a local GPU reranker for NVIDIA and AMD graphics cards. The installer sets it up, checks the model and runtime before downloading, and verifies the GPU; local embeddings and the reranker share one installation.
- Added an API reranker by default through OpenRouter, reusing your existing generation credentials. Reranker credentials now travel with configuration exports and imports.
- Added a Reranker step to the installer: off, API, or local GPU. It shows the devices this machine supports and checks the whole configuration before downloading anything.
- `ledgermind update` in a terminal now offers a menu to replace an older CPU reranker with a local GPU reranker, the API reranker, or no reranker. Nothing changes until you pick an option.

### Deprecated

- Older 5.0.x CPU reranker settings are deprecated. LedgerMind starts without a reranker and explains how to switch; upgrade notes cover the change.

### Fixed

- Missing models and runtimes are installed automatically during setup and repair instead of leaving a configuration that points at files that are not there.
- Interrupted downloads now resume and retry, the installer checks the real minimum system requirements, the Local API keeps its port after a restart, and JSON errors include a hint when a fix is known.
- Improved the reliability of search and knowledge processing, including cleanup of outdated information and more consistent handling of results.

## 5.0.5 - 2026-11-27

### Added

- Automatic removal of unused knowledge over time, keeping stored knowledge current without manual cleanup.

### Changed

- Looking up knowledge no longer increases its importance on its own.

## 5.0.4 - 2026-11-26

- Redesigned the local installer web UI with the monochrome light/dark design
  system (`light-dark()`, sharp geometry, and updated typography).
- Aligned the `memory_mode` default to `"shared"` across the CLI wizard, Web
  wizard, Pydantic model, and JSON Schema, clarifying workspace-level logical
  separation via `memory_space_id` inside one database.
- Updated the default OpenRouter generation model to `meta/muse-ember` with
  primary route `google-vertex/global`, and added a CLI wizard note
  distinguishing provider tokens from the LedgerMind Cloud API key.
- Added adaptive light/dark SVG logos (`assets/logo-black.svg`,
  `assets/logo-white.svg`) and unified format reference
  `local/docs/installer-formats.md`.

## 5.0.3 - 2026-11-24

- Added standalone online `ledgermind update` (no `--manifest`/`--bundle`
  required; `--manifest`/`--bundle` remain supported for offline updates)
  defaulting to `https://github.com/sl4m3/ledgermind/releases/latest/download`,
  plus `--check`, `--version`, `--force`, and `--keep-releases` (default `2`).
- Added fast signed layered patch updates (`ledgermind-patch-<platform>.tar.zst`):
  reuses unchanged `embedding-runtimes/` and `python/runtime/` layers via
  hardlinks while cryptographically verifying the complete `bundle-manifest.json`
  and falling back transparently to full bundles if runtime digests differ.
- Added `ledgermind rollback` (with `--version`) to switch cleanly back to a
  verified previous release, verified SHA-256 download cache reuse in
  `download_artifact`, automatic pruning of older releases, and cached update
  notifications in `ledgermind status` (disable via `LEDGERMIND_NO_UPDATE_CHECK=1`).

## 5.0.2 - 2026-11-24

- Fixed Core `operational_round_memory_preparation` compilation failing with
  `round_memory_preparation_ref_limit` when a single verbose user prompt
  contains more than 32 extracted `user.conditions`: condition references are
  now bounded deterministically to the contract maximum (`32`) while
  prioritizing conditions overlapping the compiled statement.
- Added detailed `--help` command summaries, usage workflows, and flag hints
  across all public `ledgermind` commands while keeping internal hooks hidden.
- Improved human-readable output for `ledgermind status`, `ledgermind doctor`,
  `ledgermind runtime`, `export-config`, `import-config`, `install plan`, and
  `install schema` (including UTC timestamp formatting, knowledge/batch counts,
  and distinguishing resolved historical errors from active failures).

## 5.0.1 - 2026-11-24

- Added a one-command localhost Web UI setup wizard (`127.0.0.1` with a
  one-time session token) while preserving the interactive terminal wizard
  (`--cli` / `--terminal` and automatic headless/SSH fallback).
- Added automatic support for mandatory-reasoning generation endpoints (such as
  `meta/muse-ember` on OpenRouter `google-vertex/global`) by retrying strict
  probes with `minimal` reasoning effort and persisting the setting to
  `config.json` and `rounds.db` profiles.
- Fixed OpenRouter endpoint discovery to prefer explicit endpoint `tag` routes
  (e.g. `google-vertex/global`).
- Updated default API embedding model from retired
  `nvidia/nemotron-3-embed-1b:free` to `nvidia/nemotron-3.5-embed-1b:free`
  (2048d) and added stable remote API embedding fingerprinting in `bootstrap.py`
  while keeping strict `/health/ready` verification for managed local servers.
- Wired `generation_concurrency` and `embedding.max_concurrency` into
  `local-config.json` and `data/local/config.json`, added `ensure_runtime_tokens`,
  and extended `doctor`, `configure`, and `repair` to validate and restore all
  Core/Local configs and materialized `rounds.db` profile slots.

## 5.0.0 - 2026-11-23

- Promoted the current semantic extraction and knowledge-resolution pipeline
  with a required native decision profile to stable release `5.0.0`.
- Added Adaptive-k retrieval reranker selection under a 1024-unit safety cap
  with grouped object/facet rendering and fail-open fallback to Core order.
- Added durable, idempotent asynchronous retrieval usage delivery via the Local
  outbox (`record_retrieval_outcome` and `X-LedgerMind-Usage-Status`).
- Added automatic loopback port failover recovery (`runtime.endpoint_conflict` /
  `runtime.endpoint_failover`) so agent hooks stay resilient across port changes.
- Achieved 24/24 probes and 73/73 semantic fields (100%) on the 8-arm Memory
  Lifecycle Benchmark (`2026-11-22`) at `$0.345350` total cost and 269,844 agent
  input tokens.

## 4.1.0 - 2026-09-20

- Made the compact Round Semantic schema version 4 the only production semantic
  extraction contract and removed obsolete versions 1 through 3 execution paths from the
  self-hosted runtime.
- Improved retrieval with complete facet passages, exact related-object links,
  related-object scoring, and non-recursive expansion of applicable
  constraints, decisions, and procedures.
- Added hybrid context selection: the first six complete knowledge items are
  retained and additional whole items may be packed up to a 400-token soft
  target without truncating knowledge.
- Added an optional retrieval reranker with three installer modes: disabled,
  provider API, or a separately downloaded local CPU, NVIDIA CUDA, or AMD ROCm
  runtime. Reranker failure remains fail-open to the deterministic Core order.
- Hardened provider telemetry, strict-schema validation and recovery while
  preserving precise terminal failure reasons and existing memory databases.
- Kept the public self-hosted distribution SQLite-only. LedgerMind Cloud and
  PostgreSQL components are not included.

## 4.0.8 - 2026-09-06

- Replaced parallel user and execution claim sections with one coherent
  completed-round semantic result while preserving user-only, execution-only,
  and mixed provenance for every claim.
- Raised the generation input ceiling to 64,000 tokens and retained complete
  evidence records when bounding large rounds.
- Added automatic, scoped recovery for safe pre-materialization failures after
  the exact provider profile has passed strict-JSON capability verification.
- Preserved verified provider capabilities across time; profile fingerprint
  changes and explicit failed probes still invalidate them.
- Replaced generic Core rejection diagnostics with bounded, content-free reason
  codes for semantic contracts, references, provenance, and result validation.
- Made runtime activity diagnostics non-blocking while Core is busy, retained a
  stale last-known backlog for observability, and kept idle shutdown fail-closed.
- Cleared the reusable bundle extraction directory before every signed update,
  preventing removed Python files from an older release from shadowing the new
  runtime.
- Kept the public self-hosted distribution SQLite-only. LedgerMind Cloud and
  PostgreSQL components are not included.

## 4.0.7 - 2026-09-04

- Updated the bundled Core contract for explicit Round Semantic extraction or
  abstention outcomes, avoiding unnecessary provider retries for deliberate
  empty results.
- Added compatibility with the shared Object Resolution candidate pool while
  preserving existing configurations, hooks, provider profiles, and memory.
- Kept the public self-hosted package SQLite-only; cloud PostgreSQL components
  are not distributed.

## 4.0.6 - 2026-09-04

- Shipped the single-pass Round Semantic pipeline while preserving distinct
  user and execution provenance throughout staging and durable knowledge.
- Updated SQLite Core to the current schema revision with separately persisted
  technical anchors and symmetric Object Resolution candidate embeddings.
  Existing knowledge and integration configuration are preserved during an
  in-place upgrade.
- Removed legacy object aliases from operational identity matching and fixed
  stale candidate-passage handling before Object Resolution.
- Kept the public self-hosted distribution SQLite-only. LedgerMind Cloud and
  its PostgreSQL runtime are not included in this package.

## 4.0.5 - 2026-09-04

- Raised the operational round-semantic output budget from 3072 to 6144 tokens
  so rich rounds are no longer cut off mid-answer; token-limit truncation is
  reported under its own `length_truncation` code instead of a generic provider
  error, and the failing class is covered by contract and provider tests.
- Covered silent provider-response loss in the OpenAI-compatible path: missing
  choices, non-JSON bodies, and truncated bodies are distinguished in
  telemetry and mapped into the retryable/permanent failure classes.
- Shipped the Cursor lifecycle wiring alongside the existing agent adapters
  (hooks, memory space, profile bindings are verified on connect).

## 4.0.4 - 2026-09-02

- Made one accepted Object Resolution call final and normalized overlapping
  model components deterministically, eliminating redundant identity review
  calls without moving semantic identity decisions into Core.
- Improved semantic card identity by preserving independent subject boundaries
  and stable distinguishing descriptions across User and Execution Semantic.
- Preserved the 120-character generation guidance for technical anchors while
  accepting longer non-empty paths and identifiers returned by a provider.
- Simplified Object Resolution to the current name, stable description, and
  Core-owned Target, preventing claims and historical facets from influencing
  object identity while preserving durable-card reconciliation.
- Made Knowledge Resolution copy a selected incoming claim verbatim for
  `replace`; only `merge` may generate combined content, and Core continues to
  own exact same-object, same-Target, same-facet conflict groups.
- Rebuilt stale object signatures and identity embeddings before candidate
  retrieval so recently changed cards remain discoverable without creating
  semantic duplicates.
- Added bounded, cursor-based knowledge export pages and explicit diagnostics
  for malformed cursors, changed snapshots, oversized items, and IPC frames.
- Made the authenticated HTTP plane available after the secure Core handshake
  while slow maintenance finishes, avoiding cold-start recall timeouts without
  weakening readiness or isolation checks.
- Cleared stale integration network diagnostics after a successful recall.

## 4.0.3 - 2026-09-01

- Made Knowledge Resolution operate only on Core-owned conflict groups and
  return one final `merge` or `replace` decision for every group.
- Added deterministic handling for non-conflicting facets and replacement
  precedence when a group contains both merge and replace evidence.
- Added one bounded empty-result recheck on the configured fallback provider;
  invalid structured output still fails closed after the bounded recovery path.
- Hardened large-round normalization, patch/tool evidence projection, object
  candidate resolution, retrieval text, and embedding persistence sequencing.
- Kept the public Local distribution on the SQLite storage adapter. The private
  LedgerMind Cloud PostgreSQL runtime is not included in this package.

## 4.0.2 - 2026-09-01

- Rejected provider responses that are valid JSON but do not satisfy the
  requested strict JSON Schema before they can reach Core.
- Added one bounded retry for that failure class. When an ordered OpenRouter
  provider chain is configured, the retry keeps the same model, prompt, and
  schema while selecting the next configured route.
- Kept recovery fail-closed: Local does not repair JSON, infer missing fields,
  alter semantic content, or retry more than once.
- Added regression coverage for local schema validation, route fallback, and
  terminal failure when both configured routes return invalid structures.

## 4.0.1 - 2026-08-31

- Preserved large agent sessions as one semantic trajectory while compacting
  oversized tool payloads before delivery to Core.
- Prevented runtime shutdown while accepted Local or Core work remains active,
  and aligned hook and transport timeouts with long-running agent turns.
- Made warning and informational integrity findings visible without blocking
  secure startup; error-severity findings continue to fail closed.
- Improved object consolidation, knowledge conflict routing, structured-output
  recovery, and embedding persistence without weakening provenance checks.

## 4.0.0 - 2026-08-31

- Promoted the verified Linux memory pipeline to the first stable 4.0 release.
- Includes transactional configuration, bounded recovery, provider retry
  classification, quiescence-aware lifecycle management, and authenticated
  memory-health diagnostics validated throughout the 4.0 beta cycle.

## 4.0.0b5 - 2026-08-31

- Classified embedding timeouts, transport failures, HTTP 429 responses, and
  transient HTTP 5xx responses as retryable provider failures so one temporary
  outage no longer terminates the affected memory pipeline.
- Preserved permanent handling for authentication, invalid request, response
  shape, model identity, and embedding dimension failures.

## 4.0.0b4 - 2026-08-31

- Made the runtime file secret store the single provider-credential source of
  truth and prevented signed updates from rewriting installed credentials.
- Made provider reconfiguration transactional across config, secrets, Local
  profiles, and their SQLite state.
- Added read-only memory-pipeline health diagnostics and an authenticated,
  bounded replay endpoint for normalization rejects and pre-materialization
  User Semantic failures.

## 4.0.0b3 - 2026-08-31

- Prevented idle shutdown while Local-to-Core delivery, semantic processing,
  object/knowledge resolution, or embedding work remains queued or leased.
- Started the idle grace period only after the durable Local and Core queues
  become fully quiescent, regardless of how long the agent or provider takes.
- Made unknown activity fail closed so a temporary Core/status failure cannot
  discard accepted work, and rechecked work and leases immediately before stop.
- Added an authenticated, content-free runtime activity endpoint and exposed
  its state through runtime status for lifecycle diagnostics.

## 4.0.0b2 - 2026-08-31

- Added a detached idle watcher so Core and Local stop after the configured
  grace period when the final agent lease is released or expires.
- Cancelled and re-armed idle shutdown when another agent acquires a lease.
- Preserved explicit `--home` roots in the watcher for isolated and rootless
  installations.

## 4.0.0b1 - 2026-08-30

- Made repeated installation explicit and non-destructive: users choose to add
  agents, repair the current installation, or reconfigure provider profiles.
  Adding an agent cannot rewrite inference or memory configuration.
- Made signed updates reuse the installed provider identities, credentials,
  memory topology, storage, and agent selection instead of reopening setup.
- Made ordinary uninstall stop the runtime and create a private memory backup
  while preserving knowledge and configuration; destructive purge still
  requires explicit purge flags and confirmation.
- Added actionable terminal summaries for install, provider reconfiguration,
  repair, removal, and integration lifecycle operations.
- Added explicit OpenRouter provider-route selection after model selection:
  one required primary provider and at most one optional fallback, with no
  implicit provider default. Routes remain part of every generation profile
  fingerprint and provider probe.
- Kept agent integration lifecycle operations isolated from inference
  configuration so connecting or toggling an agent cannot rewrite provider
  routes or invalidate verified capabilities.
- Persisted successful installer strict-JSON probes into Local's capability
  cache so the first semantic task uses the exact provider/model/route that
  passed preflight instead of failing before the provider call.
- Made validated reconfiguration rematerialize Local profiles and
  refresh their capability rows instead of updating only the installer JSON.
- Replaced the plain prompt chain with a guided terminal setup, OpenRouter
  reference defaults, consolidated agent selection, endpoint normalization,
  fail-fast provider checks, and actionable embedding probe diagnostics.
- Prevented false generation-probe failures when a reasoning model consumed
  the previous 32-token capability-check budget before emitting strict JSON.
- Accepted OpenRouter's canonical embedding model response when a request uses
  the `:free` routing suffix or its response uses the known
  `private/openrouter/` namespace, while retaining strict mismatch detection.
- Created and preserved the Local API bearer token during installation, added
  authenticated runtime ownership checks, and rejected stale process state.
- Bundled the pinned CPython 3.12 runtime with Local instead of relying on an
  ABI-compatible system `python3`.
- Made secure Bubblewrap isolation enter an unprivileged user namespace before
  creating its network namespace, including on hosts that forbid direct
  unprivileged network namespace creation.
- Prevented API embedding profiles from spawning a local embedding service and
  preserved all managed process records across nested runtime supervisors.
- Documented Local/Core and Local/provider trust boundaries, split capture/full
  readiness, and the sensitivity of backup archives.
- Added release-content assertions for the Local wheel's runtime data and
  generated-artifact/secrets exclusions.
