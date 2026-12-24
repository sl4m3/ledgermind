# Changelog

## 5.10.0 - 2026-12-24

### Added

- When a question is about one item, related facts saved under other items are now also shown if the current change may have made them outdated, so the agent can end or correct the old fact instead of leaving the old and new values side by side.

### Changed

- In a request with several questions, each question now receives its own recalled facts, so the answer to one part is no longer crowded out by facts that match the request as a whole.
- Recalled context for a single question is leaner: fewer facts are delivered, and only those that match the question closely.

### Removed

- Several former recall tuning settings have been removed from the configuration and are no longer accepted; a configuration that still sets one of them is reported as invalid.

## 5.9.1 - 2026-12-24

### Fixed

- Facts are now recalled in the same order regardless of which storage the core is working with, so the same knowledge and the same question give the same answer in the local and the cloud version.

## 5.9.0 - 2026-12-24

### Changed

- What to recall is now decided entirely in the core, by the same rules for the local and the cloud version, so the same knowledge and the same question give the same answer in both. Selection settings left in your configuration file are still accepted and no longer have any effect.
- Every recalled fact now shows where it comes from. A fact that you stated yourself and that was also seen in the work is marked as yours.
- A very long question is now shortened to its beginning and end instead of being refused, and a long recent conversation is shortened to what can be read for matching.
- Which knowledge was recalled is now recorded together with the answer instead of being queued for later. Entries queued by an earlier release are still delivered.
- The context lookup answer no longer carries its selection and usage facts as separate headers; the same facts are now included in the answer itself. Older lookup requests are still accepted and answered in the current format.

### Fixed

- A short answer such as "yes, the second one" is now saved together with what it answers: the agent's message before it is read along with your words.
- Everything you tell the agent now reaches the memory, also what you write while it is working, choose in a dialog or say when you refuse an action. When you interrupt the agent, your next message continues the same work instead of leaving it cut in two or lost.
- Messages that other agents, background tasks or the program itself send to the agent are no longer saved as your words.
- What you asked for no longer disappears from memory because the agent did something else. A requirement, preference or decision of yours is replaced or removed only when you say so; what was actually done is saved next to it.
- When only one detail of a saved fact changes, the rest of the fact is now kept. A new width of a card, for example, no longer erases the border, colours and shadow that were saved together with the old width.
- Different facts that merely sound alike, such as the ports of two services, are all recalled. Only true repeats are shown once, and the newest of them is kept.
- A saved change now always says which part of the file it was made in, for example the style rule or the function, and the same change in two files with one name is remembered for both.
- Commands that change something are no longer mistaken for lookups, so what they did is remembered, and lookups are no longer saved as finished work.
- Names and file masks in the tables of a recent conversation now reach the agent unchanged.
- A request whose text is not valid text now gets an error answer instead of restarting the core.
- After the core had to be restarted in the middle of a request, it could stop again a little later and make another request fail. It now keeps running, and the error message of a stopped core includes the core's own last words.

## 5.8.0 - 2026-12-21

### Changed

- When knowledge is recalled, the best matches found from different angles are now all kept and duplicates are shown once, so the strongest and most recent entries are no longer crowded out by weaker or repeated older ones. How much knowledge is recalled now follows how clearly the best matches stand out, so recalled context is much leaner at the same accuracy and lower cost.

### Fixed

- Before a conversation is saved, repetitive technical chatter from tools and checks — duplicated outputs, routine transport details, and failed attempts that a later successful retry superseded — is now cleaned up first. Saved knowledge keeps the meaningful result instead of repeating that noise.
- When a file was first read in full and only part of it is shown again later in the same conversation, the full contents seen earlier are now kept instead of shrinking to the later partial view, and the parts of a file are kept in a sensible order.
- When existing knowledge about an item is updated, parts that were not contradicted are kept as they were, while contradicted summaries are dropped or trimmed instead of lingering alongside the corrected version. Facts stated in a conversation are also no longer quietly downgraded into personal experience, and a finished outcome is not treated as if it were later undone by an unrelated correction.
- Tentative plans that were never confirmed no longer linger indefinitely: once later conversation does not confirm them, they expire instead of being recalled as if they were still current.
- A file or folder mentioned later by its short name alone is now recognised as the same item as the full path seen earlier, while two different items that merely share a short name are kept apart instead of being merged.
- Knowledge saved from one conversation now stays grouped around its real subjects instead of splitting into orphan fragments, and throwaway working notes from a task are no longer saved as if they were lasting knowledge about you or your project.

## 5.7.1 - 2026-12-18

### Changed

- The default OpenRouter generation model for the wizard and fresh installs is now `meta/muse-ember-1.1` on route `google-vertex/global`. Existing installs keep the model saved in their configuration until it is changed.

## 5.7.0 - 2026-12-15

### Added

- Files read or changed earlier in the same conversation are now remembered while that conversation is processed, so an edit in a later part is compared with the contents seen earlier in the conversation instead of being treated as a first sighting. Failed writes and deletions do not leave stale contents behind.
- Interface component files now keep a compact outline of their rendered structure when a conversation is saved, so saved knowledge describes the structure of the page or component instead of raw markup.

### Changed

- The model that decides how new knowledge is merged with what is already saved now defaults to Liquid's d1.3-ultra instead of the previous TypeSafe model. Fresh installs use the new default automatically, and existing installs are migrated during the update while keeping the same OpenRouter decision key.
- Saved knowledge no longer contains internal processing labels for files whose earlier contents were not observed; it describes the resulting state directly.

### Fixed

- Current knowledge about the same item is now updated consistently across its behaviour, properties and state: a new statement in one form replaces or merges the matching current value instead of leaving a parallel, outdated note. Where each fact came from is preserved more accurately, so withdrawing something you stated earlier still removes only your own statements.
- Saving knowledge now preserves created files and named results with their exact names and values, and keeps earlier errors that are themselves facts when a current value is updated. Example or documentation snippets are no longer treated as your actual configuration.
- Freshness during recall now follows the actual order of a conversation: the newest evidence counts as newest whoever contributed it, and knowledge whose source cannot be found in its conversation no longer appears fresh.
- An item mentioned by exactly the same name, with a single matching saved item and no distinguishing details on either side, is now recognised as the same item right away instead of being left as a possible duplicate.
- Automatic summaries inserted when a long conversation is compacted are no longer saved as knowledge, so they cannot duplicate or override what was actually said and done. When a repeated check produces a long output, a diagnostic in the middle of the output is no longer lost.
- Multi-part questions now match each part separately against saved knowledge, keeping the question's lead-in for context, so every part of the question can recall its relevant knowledge.

## 5.6.0 - 2026-12-13

### Added

- Recalled knowledge now keeps the most recent current values for the best-matching topics alongside the strongest matches, so a recent change or rollback is no longer crowded out by older entries.
- The same file or folder mentioned in different forms — as a full home-directory path, in a shortened home form, with a localized home-folder name, or as a project-relative suffix — is now recognised as the same item, so knowledge about it is updated instead of duplicated.

### Changed

- Compatible saved facts about the same item are now consolidated into fewer concise notes instead of being split into many entries.
- When a reranker is configured, the amount of recalled knowledge now adapts more sharply when the top matches are all very strong: the strongest matches are kept without weaker top matches expanding the recalled set as before.

### Fixed

- When the same check is run again, the earlier error it hit is now preserved in the saved record alongside the new result, instead of disappearing when a later attempt succeeds.
- Explicitly withdrawing knowledge you stated earlier now also removes related current knowledge about the same item even when it was saved under a different heading, instead of being saved as a new note. Past events are not withdrawn in this way.

## 5.5.4 - 2026-12-12

### Fixed

- The local semantic service no longer fails to start from the shipped build: it now finds and loads its configuration reliably, so semantic recall is available after installation and updates instead of the service failing during startup.

## 5.5.3 - 2026-12-12

### Changed

- Saving knowledge from conversations is faster: work that is already done is reused instead of being repeated, and independent processing steps now run together instead of waiting for each other.
- When a reranker is configured, the amount of recalled knowledge now adapts to how strongly the best matches stand out, and the strongest matches are always kept.

### Fixed

- The installer no longer gives the object resolution and background generation slots a 2048-token output limit. All three generation slots now get 16384, and a larger `LEDGERMIND_ROUND_SEMANTIC_OUTPUT_BUDGET` raises them to match. `ledgermind doctor` reports a budget that the configured generation profiles cannot fit.
- OpenRouter generation profiles always pin one provider without fallback routes, which memory writes require. The wizard no longer offers fallback routes.
- A prompt or answer longer than 200,000 characters is split into several parts instead of being rejected, and a round that is still too large for the delivery queue keeps the beginning and end of its longest messages. One such round no longer holds back every later round.
- `ledgermind-local backup create` and `backup restore` use the Core data directory of the installed configuration.
- `ledgermind rollback` refuses a release that cannot open the current memory database instead of leaving Local unable to start, and `--restore-database-snapshot` restores the memory database kept from before the update. It also refuses to roll back when the memory database is in a format it does not recognize, rather than risking unreadable data.
- Database copies kept for rollback are no longer deleted automatically, so the copy saved before an update remains available for recovery.
- If saving a conversation fails because the result is too long, newer conversations are no longer held back behind it, and retrying it unchanged no longer repeats a generation request that cannot succeed.
- Temporary provider failures while saving knowledge, such as rate limits and timeouts, are now recovered automatically within the usual retry limit instead of failing the conversation right away.
- Knowledge from an older conversation that is processed late is now listed by the time the conversation happened, so it no longer appears above newer knowledge.
- One oversized or malformed background processing task no longer stops the background service or blocks the other queued conversations.
- Invalid configuration values are now reported clearly at startup instead of being silently ignored, so misconfiguration is visible instead of causing unexplained behavior.

## 5.5.2 - 2026-12-11

### Fixed

- Local OpenAI-compatible generation services now receive the prompt cache key, so repeated conversation processing can reuse cached prompt prefixes on local setups as intended. The previous release shipped an outdated build that predated this fix; this release rebuilds that component from the current sources, so the fix is now actually included.

## 5.5.1 - 2026-12-11

### Fixed

- Large texts are now processed in smaller parts sized to the texts themselves, so one very large text no longer causes the whole request to fail. Only a text that still cannot be processed reports an error.
- When the embedding service is busy, queued requests now wait for their turn and complete instead of being dropped. Interactive work still runs ahead of background work, and background work is not starved indefinitely.
- Memory freed by finished parts of a long embedding job is now reused for the next parts, and cleanup runs only when enough memory has accumulated. Long jobs are therefore less likely to run out of memory partway through, and the service recovers more cleanly when memory is tight.

## 5.5.0 - 2026-12-10

### Added

- Conversations from agent hosts that save a transcript file are now rebuilt from each host's own transcript when a turn ends, covering Codex, Cursor, GitHub Copilot, Windsurf, Kiro, Factory Droid, Cline and Antigravity in addition to Claude Code. Live tool activity is included where a host's transcript does not record it, and when no readable transcript is available, capture falls back to the live recording exactly as before.
- Prompt caching can now be used with any generation service that uses the OpenAI-compatible format, not only the services supported previously. Repeated conversation processing can therefore reuse cached prompt prefixes on more setups.

### Changed

- Windsurf setup now registers the transcript-based completion recording and removes the older entry left by previous installs, so a conversation is not captured twice. Entries added manually under the older recording are kept.

### Fixed

- Knowledge saved from a conversation no longer presents tentative guesses or plans that have not been carried out as confirmed decisions or requirements; they are recorded as tentative or planned instead.
- Saved knowledge is now grouped into fewer, clearer notes instead of many fragmented ones, and filler or transitional messages no longer create empty notes. Important values and error details carried in structured data are preserved instead of being dropped during processing.

## 5.4.1 - 2026-12-09

### Changed

- The hook queue drain now reports how many captures are pending, ready to deliver, in flight, or failed, alongside the delivered count.

### Fixed

- Tool activity from agent hosts is recorded consistently: arguments sent as JSON text, empty arguments, and differently worded statuses no longer lose the call, a cancelled call is shown as cancelled rather than failed, and observed evidence of failure is no longer overridden by a reported success.
- Tool results from hosts that do not label a call with a matching identifier are now paired with their call, and a result that arrives on its own is still recorded; duplicate or unmatched events are skipped and logged instead of silently dropped.
- Conversations processed by LedgerMind Cloud no longer fail as a whole when a round contains malformed tool-call data; the malformed parts are cleaned up and the round continues to be processed.
- Model reasoning is no longer carried into the conversation captured for processing.

## 5.4.0 - 2026-12-07

### Added

- Each release now comes with a checksum file that lists the SHA-256 digest of every asset, so a download can be verified before installation.

### Changed

- LedgerMind Local is now published for Linux x86_64 only. macOS, Windows and Linux on ARM are not available yet: installation and updates stop with a clear message instead of continuing, and the documentation now says so.
- Conversation text is now erased once it reaches its retention age, whatever the state of the conversation. A conversation whose text was erased cannot be replayed, and a manual replay reports how many conversations were skipped for that reason.
- Output from the local API and the embedding service is now written to log files in the data directory instead of being discarded; logs rotate at a set size, and a failed start names the log file.
- When the embedding service cannot start because its port is taken, it runs out of memory, or a model file is missing, `status` and `doctor` now report that semantic recall is unavailable and why, while LedgerMind Local keeps running. Retries now back off instead of restarting the service on every attempt.
- Agent hooks now finish within the host's timeout. A hook that has to wait for a cold start returns without recall while the start continues in the background, and deliveries that do not fit stay queued for later.
- Release bundles now include the license files for LedgerMind Local and Core, and the signed manifest covers them.

### Fixed

- Commands run without an explicit data directory now use the installed service's data directory, so a rotated token reaches the running service after it restarts.
- Fixed installer and runtime lock files that grew on every run.
- Fixed a race that could let two processes take over the same stale service lock; a lock owned by another user no longer prevents the service from starting.
- A malformed or out-of-range output budget for conversation summaries is now ignored instead of being sent on.
- The Hermes integration loads LedgerMind's packages only when both use the same Python version, so packages built for another Python no longer break it.
- Secure-profile checks now confirm that the knowledge database will be hidden even on a first install, before the database file exists.
- Recovery from an interrupted restore is now guided: LedgerMind records which database copy is current, completes recovery when it can, and otherwise names the file to keep instead of refusing to start without an explanation.

### Security

- On macOS, secrets stored in the system keychain are no longer visible in the process list, and secrets the keychain cannot store are rejected with a clear message.
- The bootstrap installer now downloads into a private temporary directory, removes it on exit or interruption, and returns the installer's exit status.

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
  input tokens (historical run; superseded by the MemROI leaderboard).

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
