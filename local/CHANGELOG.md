# Changelog

## Unreleased

### Added

- Local GPU reranker managed by the installer: Qwen3 Reranker 0.6B runs on an
  NVIDIA (CUDA) or AMD (ROCm) GPU.  The model is downloaded from Hugging Face
  at the pinned revision and verified file by file (size and SHA-256); the GPU
  PyTorch runtime is installed from the official PyTorch/PyPI files listed with
  their SHA-256 in the signed release, offline-installed with
  `pip --no-index --no-deps --require-hashes`, and smoke-tested on the GPU.
  Local GPU embeddings and the local reranker share one runtime.
- API reranker default for OpenRouter: `nvidia/nemotron-3.5-rerank-8b:free` at
  `https://openrouter.ai/api/v1/rerank`, reusing the generation token; the
  reranker credential is carried by `export-config --include-secrets` and stored
  in the secret store by `import-config`, while a plain export keeps only its
  `secret_ref`.
- The browser installer has a Reranker step (disabled / API / local GPU), shows
  which local devices this machine supports, checks the reranker API with one
  request, and validates the whole configuration before anything is downloaded.
- `ledgermind update` in a terminal offers a menu (Local GPU, API, No reranker,
  Cancel) that replaces a 5.0.x CPU reranker; the replacement is applied only
  after the user picks an option.  The details are in the upgrade notes.
- Failed installer operations with `--json` carry a top-level `remediation`
  string when the error has a fix hint, for example `LEGACY_CPU_RERANKER`.

### Fixed


- Local embeddings failed to start on every machine except the one that built
  the release: the CPU runtime is a virtualenv whose `pyvenv.cfg` pointed at the
  build host.  Local models now always run on the interpreter shipped in the
  release with the runtime's packages on the import path.
- `ledgermind configure`/reconfigure and `repair` now install missing local
  models and runtimes instead of writing a configuration that points at files
  that do not exist.
- Large downloads (models, GPU runtime) resume after a dropped connection and
  retry transient errors instead of failing the whole installation.
- The release metadata now declares the real glibc floor (2.34); the build
  audits every bundled binary against it.
- Restarting the runtime right after it stopped no longer moves the Local API
  to a fallback port because of TIME_WAIT connections left by the previous
  instance.

### Changed

- Embeddings and the reranker are independent.  Embeddings are required and run
  through the API, on local CPU or on a local GPU; the reranker is optional:
  disabled, through the API, or on a local GPU.  The local reranker never runs
  on CPU.  The only constraint between the two local models: local GPU
  embeddings and a local GPU reranker use the same device; mixed CUDA/ROCm
  devices are rejected with a code (`MIXED_GPU_DEVICES`), and a local reranker
  without a GPU is rejected with `NO_GPU`.  `install` checks them after fetching
  the signed manifest, before any model, runtime or bundle download.  `update`
  rejects invalid configurations before any download.  After reading the target
  release's signed manifest, and before the bundle download or the runtime stop,
  it checks that the release supports the configured local reranker
  (`UNSUPPORTED_RELEASE_RERANKER`), that a GPU is present for it (`NO_GPU`), that
  the configured local embedding device is available and supported, and that the
  host meets the release's minimum glibc.  A legacy CPU reranker configuration
  (`LEGACY_CPU_RERANKER`) is not supported; see the upgrade notes.
- The reranker API check sends two documents and requires both scores, exactly
  like retrieval, so providers that cap `top_n` are caught at install time.
- Rolling back to a release without the local GPU reranker is blocked with
  `ROLLBACK_GPU_BLOCKED` while `reranker.mode` is `local` (whatever the device,
  including a legacy CPU reranker) or while `embedding.local.device` is `cuda` or
  `rocm`.  Rolling back to a release with a GPU reranker is refused with
  `LEGACY_CPU_RERANKER` while the configuration is a legacy CPU reranker.  Both
  refusals happen before any change, including `--dry-run`.

### Upgrade notes

- A 5.0.x local CPU reranker (`device: "cpu"`, or `auto` without `catalog_id`)
  is not supported, and no config is migrated automatically.  The 5.0.x updater
  still installs this release, because it does not know the new rules.  The new
  runtime then starts without a reranker: embeddings and the Core formula order
  are the same as with `reranker.mode=disabled`, and the CPU reranker never runs.
  The runtime log, `ledgermind doctor` and `ledgermind status` report
  `LEGACY_CPU_RERANKER` with the fix (text and JSON; `ledgermind doctor --json`
  carries the code in `reranker.code`).
- Fix it with the next `ledgermind update`, which runs the new updater.  In a
  terminal it shows a menu: Local GPU, API, No reranker, and Cancel.  Local GPU
  is listed when a supported GPU and the GPU reranker in the release are found.
  If both CUDA and ROCm are found, the device is `auto` and the installer picks
  CUDA first.  With local GPU embeddings the GPU reranker uses their device.  No
  reranker is always listed.  The API option asks for the endpoint and model;
  for OpenRouter they default to `https://openrouter.ai/api/v1/rerank` and
  `nvidia/nemotron-3.5-rerank-8b:free`, and the generation token is reused by
  default.  The replacement is applied only after you pick an option; Cancel
  changes nothing and the command stops with `LEGACY_CPU_RERANKER`.
- When an update installs a release, the choice is written inside the update
  transaction and rolled back if the update fails.  When nothing needs updating,
  `ledgermind configure` applies it: the model and the GPU runtime are installed
  and pass the smoke check before the configuration is written, so a failure
  leaves the configuration unchanged.  The runtime is stopped for this step and
  starts again on the next use.  With `--dry-run` in a terminal the menu is still
  shown, but nothing is written.  `ledgermind install --existing-mode reconfigure`
  still opens the wizard.
- Without a terminal, or with `--json` or `--non-interactive`,
  `ledgermind update` stops before any change with `LEGACY_CPU_RERANKER` and the
  fix; the JSON error carries the fix in the `remediation` key.
- Running the installer again (`install.sh`) on a 5.0.x machine runs the new
  installer.  It performs the same checks and offers the same choice before any
  change.
- Reconfiguring before the update is still the recommended path for 5.0.x, but
  it is no longer required:
  1. `ledgermind export-config --out <file>` (secrets are excluded unless
     `--include-secrets` is given; the file is written with mode `0600`);
  2. in the copy, replace the `reranker` block with `{"mode": "disabled"}`, or
     with an API reranker:
     `{"mode": "api", "api": {"endpoint": "...", "model": "...", "token_env": "<ENV>"}}`.
  3. `ledgermind configure --config <file>`;
  4. `ledgermind doctor`;
  5. `ledgermind update`.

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
