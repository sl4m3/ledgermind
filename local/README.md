# ledgermind-local

`ledgermind-local` is the local LedgerMind service. It accepts structured
`RawRound` payloads, stores transport state, and communicates with the closed
Rust Core over IPC. Core owns the domain-level object-facet state and its
processing; Local performs only technical generic execution tasks.

New-task composition is `memory_write_v5` with a required native decision
profile; the design notes ship with the private platform repository. Frozen old tasks keep compatible readers; old experiment
flags are not new-task modes. Existing installations are not reconfigured, except
for one case: for a legacy 5.0.x CPU reranker, `ledgermind update` in a terminal
offers a replacement and applies it only after the user explicitly picks one.

## Trust boundaries and data ownership

- Local owns `rounds.db`: raw-round metadata and payloads, durable Core command
  delivery, retention state, inference profile metadata, technical profile-slot
  bindings, and the egress audit.
- Local **never opens the live `knowledge.db`**. Knowledge is accessible only
  through a supervised `CoreGateway` connected to the separate signed Rust
  process `ledgermind-core`; Core SQL and its migrations are not part of Local.
- Local does not import internal Core code and does not own Core storage.

## External APIs and egress

Local calls only external APIs whose endpoint and model were selected and
configured by the user. A payload sent by Local to a provider or a selected
Cloud endpoint may therefore leave the user's machine. Before enabling egress,
review the provider's endpoint, retention, region, and policy. Secrets are
addressed through the Local secret store and `secret_ref`; they are not bundled
with the package and must not appear in RawRound payloads, ordinary logs, or
backups.

## Readiness is deliberately split

### Local port recovery

The on-demand Local API normally listens on `127.0.0.1:8765`. If another
process takes that port while LedgerMind is asleep, the runtime supervisor
selects a free loopback port without stopping the other process. It records
the selected endpoint in its private runtime state; installed lifecycle hooks
resolve that endpoint before recall and delivery. `ledgermind status --json`
reports `runtime.endpoint_conflict` while a stopped runtime's preferred port
is occupied, and `runtime.endpoint_failover` after a fallback is selected.
Captured rounds remain in the private spool and a detached, single-owner
delivery worker drains the queue after connectivity returns.

### Embedding port and runtime logs

The local model service (embeddings and the GPU reranker) listens on
`127.0.0.1:8767`; it does not move to another port. If another process holds
that port, the model service cannot start and semantic recall is unavailable
while the hooks keep working. `ledgermind status` and `ledgermind doctor` then
report `Recall: unavailable` with the reason, the number of failed attempts and
the time of the next one. The reason is either the busy port or how the model
service exited: an exit code, or a signal such as an out-of-memory kill; a
missing model file is one of these exits. Local keeps serving in the meantime
and is not restarted for it. Each attempt is recorded in `embedding.log` with
its reason. The retries are spaced out: the first one follows at once, the next
after 60 seconds, then one every 300 seconds. The schedule is kept in the
runtime state, so every CLI call shares it, and it starts over once the model
service has stayed up for 60 seconds.

The output of the Local API and the model service is written to
`<state_dir>/logs/local.log` and `<state_dir>/logs/embedding.log`
(`~/.local/state/ledgermind/logs/` by default). A log larger than 10 MiB is
moved to `<name>.log.1` when the process next starts. Startup failures print the
path of the log to read.

The fallback is limited to local ports. If no port is free or startup fails for
another reason, the agent hook remains fail-open, but no queued RawRound is
discarded; check the runtime status and integration spool before retrying.

### Capture-ready

Capture-ready means an integration can observe a completed round, create a
valid RawRound, and persist or deliver it without an enabled model provider.
In this mode, `rounds.db`, the durable spool, and repeatable delivery are the
critical components; temporary Core or provider unavailability must not destroy
captured data.

### Full-ready

Full-ready additionally requires:

- an available and verified signed `ledgermind-core` binary with its signature
  and public key;
- working Core IPC and a local `knowledge.db` in the Core directory;
- a user-configured inference endpoint and profile with the corresponding
  `secret_ref`;
- a ready generic execution worker and technical profile slots.

Capture-ready must not be reported as full-ready: capture and delivery may be
healthy while inference or Core is temporarily unavailable.

## Signed Core bundle

Local does not import a Python implementation of Core. Core runs as a separate
signed binary behind the process boundary, and its source is not published, so
there is no public source build of it. The published installer places the signed
bundle in `<core_data_dir>/bin/` (`~/.local/share/ledgermind/core/bin/` on
Linux/macOS by default, or `%LOCALAPPDATA%\ledgermind\core\bin\` on Windows). For
a manual layout, the bundle has this form:

```text
ledgermind-core       # ledgermind-core.exe on Windows
ledgermind-core.sig   # raw Ed25519 signature over the exact binary
ledgermind-core.pub   # raw 32-byte Ed25519 public key
```

For release signing, use `scripts/sign_core_binary.py` with a private key that
is not stored in the repository:

```bash
python scripts/sign_core_binary.py \
  --binary /path/to/ledgermind-core \
  --private-key "$LEDGERMIND_CORE_SIGNING_KEY" \
  --signature release/ledgermind-core.sig \
  --public-key release/ledgermind-core.pub
```

### Round Semantic output budget

`LEDGERMIND_ROUND_SEMANTIC_OUTPUT_BUDGET` optionally overrides the physical
output-token budget that the Core uses for Round Semantic generation. Local
forwards it to the Core process and to the sandbox only when it is a decimal
integer written with ASCII digits `0`-`9` (no sign, separators, or other digit
scripts) in the range `1..50000`; surrounding whitespace is ignored and the
forwarded value is normalized. An unset, malformed, or out-of-range value is
not forwarded, so the Core uses its default: the `round_semantic_max_output_tokens`
value of the Core configuration.

The same `50000` ceiling applies to `max_output_tokens` in model requests.

The generation profiles must accept the budget the Core requests. Every
generation slot (`operational`, `object_resolution`, `background`) is
materialized with `max_output_tokens = 16384`. When this variable is set
while `ledgermind install`, `configure`, `repair` or `update` writes the
profiles, the generation slots are raised to the budget. An
`advanced.generation_max_output` below the required ceiling is likewise not
applied as configured: the materialized value is raised to the required
ceiling (16384, or the round-semantic budget when it is higher). If you set or raise
the variable later, run `ledgermind configure` again (or set
`advanced.generation_max_output` to at least the budget); otherwise every Round
Semantic request fails as `output_budget_exceeded`. `ledgermind doctor` reports
this mismatch as `round_semantic_budget: failed`.

## Backup archive sensitivity

A backup archive must be treated as sensitive secret material. It may contain
raw conversation and tool payloads, inference metadata, the egress audit, and
opaque Core snapshot artifacts. Transfer an archive only through a trusted
channel, restrict its file permissions, encrypt it in transit and at rest, and
verify its source and integrity before restoring it. Never commit an archive to
the repository or include it in a public release artifact.

## Local development

```bash
pip install -e .[dev]
pytest -q

# Or run unit tests directly from a monorepo checkout without prebuilt inference wheels:
PYTHONPATH=../inference/src:../protocol/python/src:../integrations/src:src pytest -q tests/unit/
```

Platform isolation backends in `core_gateway`: `bubblewrap` (`bwrap`) / `unshare` on Linux, Seatbelt `sandbox-exec` on macOS, and Win32 `AppContainer` on Windows. Installer and runtime directories use XDG paths on Linux/macOS (`~/.config/ledgermind`, `~/.local/share/ledgermind`) and `%APPDATA%\ledgermind` / `%LOCALAPPDATA%\ledgermind` on Windows (with NTFS directory junctions on Windows when symlink creation is unprivileged).

## Optional retrieval reranker

The setup wizard offers disabled, API, or an installer-managed local reranker.
The global default stays `disabled`; existing installations are never silently
enabled. Legacy configs with an explicit `model_path` + `runtime_path` are
accepted only with a GPU device (`cuda` or `rocm`). A 5.0.x CPU reranker
(`device: "cpu"`, or `auto` without `catalog_id`) is not supported, and no
config is migrated automatically: the runtime starts without a reranker and logs
`LEGACY_CPU_RERANKER` with the fix. The next `ledgermind update` run in a
terminal shows a menu (Local GPU, API, No reranker, Cancel) and applies the
choice only after the user picks an option. Local GPU is listed only when a
supported GPU is found; No reranker is always listed. The rules are described
in the installation section below.
When enabled, Core first supplies up to 32 eligible
candidates and the selected reranker reorders only those candidates. By default,
Adaptive-k selects the prefix before the largest adjacent reranker-score drop
(ties choose the earlier boundary; flat scores retain the pool). Whole items
and Core-approved one-hop dependencies are packed under a 1024-unit safety cap.
This is a relative selection boundary, not a calibrated relevance threshold.
`reranker.selection_policy="hybrid"` retains the legacy minimum-six/400-unit
soft-target policy. Local Qwen uses its own
tokenizer; API rerankers and Core-order fallback use the existing word/punctuation
estimate, explicitly labelled in diagnostics. Neither measure is an exact count
for the host agent's tokenizer. The final renderer prints each object/facet
heading once while retaining every selected claim, condition, and original
rank; packing measures this exact grouped text. Items never get truncated.
A failed or timed-out reranker falls back to Core order and legacy hybrid
packing; `selection_diagnostics` reports the fallback. API credentials are
stored only in LedgerMind's private secret store. The endpoint must be the full
Cohere-compatible `/rerank` operation URL or NVIDIA NIM `/ranking` or
`/reranking` URL.

Selection diagnostics include reranker scores, original Core positions,
selected value IDs and the size-counting unit. If packing or token counting
fails, the response retains only the minimum set of complete items rather than
injecting the entire candidate pool. Diagnostics also record the Adaptive-k
cutoff, score gap, and omitted base/dependency IDs.
An optional explicit host task description may accompany the query; Local
uses the same combined text for embeddings, Core retrieval and reranking.

### Retrieval usage delivery

With the Core command worker enabled, retrieval persists an identifier-only
`record_retrieval_outcome` event in the existing Local outbox before returning
the ContextView. Statistics are delivered asynchronously through the normal
lease, retry and recovery path. A lost Core acknowledgement replays the same
event; Core increments counters only for newly inserted usage events. The
original event timestamp survives retries. Terminal delivery failures retain
their payload and error in the outbox rather than silently dropping statistics.

`X-LedgerMind-Usage-Status: queued` and
`selection_diagnostics.usage_status` distinguish pending statistics from
`recorded`. Both describe **service selection**, not confirmed visibility in
the host's model context. Failure to persist the event fails the request; an
in-memory background task is not sufficient for durability. With the command
worker explicitly disabled, usage is recorded synchronously instead.

SQLite Core updates only the affected usage counters in one transaction; it
does not rebuild all evidence and lineage statistics for each retrieval item.
Missing projections can still be repaired through the canonical rebuild.
Ranking, knowledge text, reranker selection and Adaptive-k are unchanged by
this delivery mechanism. A Cloud proxy backed by Local uses the same path;
native PostgreSQL already records usage with an incremental idempotent SQL
statement and is not converted to a Local outbox by this change.

The local reranker is installed completely by the installer and runs **only on
a GPU** (NVIDIA CUDA or AMD ROCm); without a GPU choose the API reranker. The
signed `install-manifest.json` carries `components.reranker_catalog` (the 14
files of `Qwen/Qwen3-Reranker-0.6B` at revision
`e61197ed45024b0ed8a2d74b80b4d909f1255473`, each with size and SHA-256) and
`components.gpu_runtime_catalog` (exact CUDA/ROCm wheel sets with SHA-256). The
installer downloads the model from Hugging Face, installs the shared GPU runtime
into `data_dir/gpu-runtimes/<runtime_id>/<device>` with
`pip --no-index --no-deps --require-hashes`, smoke-tests both on the GPU, and
records the computed paths. Local GPU embeddings use the same runtime.
Embeddings and the reranker are independent. Embeddings are required and run
through the API, on the local CPU, or on a local GPU; the reranker is optional
(disabled, API, or local GPU) with any embeddings. The only constraint is that
local GPU embeddings and a local GPU reranker use the same device: mixed
CUDA/ROCm devices are rejected with a code (`MIXED_GPU_DEVICES`), and a local
reranker without a GPU is rejected with `NO_GPU`.
`install` rejects them after fetching the signed manifest, before any model,
runtime or bundle download. `update` rejects an invalid configuration before any
download. After reading the target release's signed manifest, and before the
bundle download or the runtime stop, it checks that the release supports the
configured local reranker (`UNSUPPORTED_RELEASE_RERANKER`), that a GPU is present
for it (`NO_GPU`), that the configured local embedding device is available and
supported by the release, and that the host meets the release's minimum glibc.
`repair` refuses before changing files.

A legacy CPU configuration (`LEGACY_CPU_RERANKER`) gets the reranker menu in a
terminal, for `update` and for a repeated installer run. The menu offers Local
GPU, API, No reranker, and Cancel; the choice is applied only after the user picks
an option. Cancel changes nothing and the command stops with
`LEGACY_CPU_RERANKER`. `--dry-run` shows the menu too but writes nothing. Without
a terminal, or with `--json` or `--non-interactive`, the command is refused before
any change. When an update installs a release, the choice is written inside the
update transaction and rolled back if the update fails. When nothing needs
updating, `ledgermind configure` applies it: the model and the GPU runtime are
installed and pass the smoke check before the configuration is written, so a
failure leaves the configuration unchanged. The runtime is stopped for this step
and starts again on the next use. Fix the config, run `ledgermind update` in a
terminal, or run `ledgermind configure --config <new.json>` and then
`ledgermind doctor`.

Rollback to a release without the local GPU reranker is blocked with
`ROLLBACK_GPU_BLOCKED` while `reranker.mode` is `local` (any device, including a
legacy CPU reranker) or while `embedding.local.device` is `cuda` or `rocm`.
Rollback to a release with a GPU reranker is refused with `LEGACY_CPU_RERANKER`
while the configuration is a legacy CPU reranker. Both checks run before any
change, including `--dry-run`.

The API default for OpenRouter is `nvidia/nemotron-3.5-rerank-8b:free` at
`https://openrouter.ai/api/v1/rerank`, reusing the generation token; the API
check sends two documents (like retrieval) before any bundle download.
The local model service never imports the Qwen model or PyTorch for the
reranker in its own process: the reranker runs in an isolated worker with
explicit startup/score timeouts.

## Docker

`local/Dockerfile` is the experimental, unsupported container artifact. It
compiles the closed Rust Core, so it is built from the private platform
workspace with the public Local tree mounted beside it — it is not buildable
from this repository alone. The supported Linux installation path is the signed
installer described in [`install.md`](install.md).

The image intentionally does not generate a signature. Before starting it,
mount the signature and public key for the binary produced by the same Docker
build. The entrypoint fails closed if either signature file is missing;
`verify_core_signature` remains enabled.

## Compatibility

Legacy contract payloads are migrated once before Local workers start. Legacy
runtime routes, operation names and aliases are not supported; new capture
arrives through Integrations. Local executes Core-owned generic tasks and does
not own `HypothesisCandidate`, `MemoryObject`, `Target`, `Facet`, Merge, or
Replace semantics. The application Core coordinator owns those decisions;
Local only transports provider work and reports opaque results.

## Install on Linux

The current release supports rootless Linux installation. The installer uses
one configuration engine for the interactive wizard and agent-driven JSON
installs. It accepts only an
OpenAI-compatible generation API and either an OpenAI-compatible embeddings
API or a signed local CPU/GPU model catalog entry:

```bash
curl -fsSL https://github.com/sl4m3/ledgermind/releases/latest/download/install.sh | sh
ledgermind install schema --json
ledgermind integrations discover --json
ledgermind integrations status --json
ledgermind doctor --json
ledgermind runtime status --json
```

Without arguments, `install.sh` starts a navigable terminal wizard (with a
line-mode fallback for restricted terminals and SSH). It checks the Linux
host, lets the user choose English, Spanish, German, French, Russian, or any
custom BCP-47 memory language, detects agents, selects shared or per-agent
memory, and then configures generation, embeddings, and the optional reranker.
Local model options appear only when the signed release catalog approves them;
the local reranker needs no runtime directory input.
One generation model is
used throughout the complete knowledge pipeline; there is no separate Object
Resolution model prompt. The token is entered privately and displayed only as
a masked fingerprint during review. Nothing is installed before confirmation.
Provider credentials and persisted configuration are private (`0600`).

Use a generation model with at least 120B parameters. Its provider endpoint
must implement strict JSON Schema structured outputs; plain JSON mode is not a
substitute. The installer defaults to `meta/muse-ember` with the primary
OpenRouter route `google-vertex/global`. Alternative models are supported only
when they satisfy the same capability requirements. Historical provider-backed
benchmark and integration runs used `deepseek/deepseek-v4-flash-0731` (see the
root README). The installer verifies strict structured-output support with a
real provider probe. For OpenRouter it queries
the selected model's current endpoints, lists only providers advertising
strict structured outputs, and lets the user choose one primary route and at
most one fallback. The same restricted route chain and
`require_parameters=true` are used during the probe and every production
request; automatic provider routing is disabled. A capability verified on one
model/route cannot be reused after either changes.

Provider recovery is deliberately bounded. If a successful HTTP response
contains JSON that does not satisfy the requested strict schema, Local rejects
it before Core and makes at most one retry. With two configured OpenRouter
routes, that retry selects the fallback route while preserving the exact model,
prompt, and schema. A second invalid response fails the task; Local never edits
or guesses semantic output.

API embedding dimensions are detected from an actual vector response rather
than entered by hand. Releases that include the signed local catalog also
offer `nvidia/Nemotron-3-Embed-1B-BF16` (2048 dimensions) on CPU, NVIDIA CUDA,
or AMD ROCm. Model files are pinned to an upstream revision and verified by
size and SHA-256; the matching device runtime is part of the signed release.

An agent can run the same installation non-interactively. It should first
collect the deployment choices from the user, write the current-schema JSON,
then execute one command and consume its machine-readable result:

```bash
curl -fsSL https://github.com/sl4m3/ledgermind/releases/latest/download/install.sh \
  | sh -s -- install --non-interactive --config /secure/install.json --json
```

Provider credentials should be supplied through `token_env`, `token_stdin`, or
an existing `secret_ref`; the persisted installer config never contains the
token value. One platform installation may connect several agent integrations.
Set `memory_mode` to `shared` to give those agents one knowledge space, or to
`per_agent` to keep their knowledge separate. The interactive wizard asks for
the same choice and defaults to `per_agent` for compatibility.
Their lifecycle is independent from the platform transaction:

```bash
ledgermind integrations discover
ledgermind integrations connect hermes
ledgermind integrations connect codex
ledgermind integrations connect claude-code
ledgermind integrations connect opencode
ledgermind integrations connect openclaw
ledgermind integrations connect antigravity
ledgermind integrations connect cursor
ledgermind integrations connect copilot
ledgermind integrations connect windsurf
ledgermind integrations connect kiro
ledgermind integrations connect factory-droid
ledgermind integrations connect cline
ledgermind integrations connect kilocode
ledgermind integrations status
ledgermind integrations disable hermes --json
ledgermind integrations enable hermes --json
ledgermind integrations disconnect hermes --json
```

All 13 supported integration IDs (`hermes`, `codex`, `claude-code`, `opencode`,
`openclaw`, `antigravity`, `cursor`, `copilot`, `windsurf`, `kiro`,
`factory-droid`, `cline`, `kilocode`) have dedicated lifecycle adapters. Human-readable `discover`,
`status`, and `connect` output identifies the detected installation, hook
verification, memory space, and any activation step. Add `--json` for
automation.

The states are intentionally distinct: `installed` means the LedgerMind
platform exists, `connected` means an adapter is registered, `enabled` means it
will attach to future agent sessions, and `active` means the installed adapter
is enabled and has no remaining activation step. Codex CLI requires the user to
review and trust newly installed hooks with `/hooks`; status reports this step
instead of claiming that the integration is active. A failed agent connection
returns a partial result and never rolls back a successfully verified platform
installation.

Install data uses XDG directories on Linux/macOS and `%APPDATA%` /
`%LOCALAPPDATA%` on Windows. Signed manifests, bundle artifacts,
Core, model files, embedding runtimes, and the signed reranker model/runtime are
verified before `current` is switched. The installer asks how local embedding and reranker models should
remain resident. `Session` (the default) holds one crash-safe lease from prompt
recall through the agent's final response, so a long-running turn does not
unload and reload the models. `Idle timeout` keeps them warm for 5, 10, 15, or
30 minutes after work, while `Always on` disables automatic shutdown. The
session safety TTL releases abandoned leases after a crashed agent. Ordinary
uninstall preserves user memory, configuration, and secrets.

### Existing installations

Running the installer again never silently replaces provider settings. The
interactive installer requires one explicit action:

1. **Add an agent** connects one or more detected agents and leaves generation,
   embeddings, memory mode, storage, and existing integrations unchanged.
2. **Update LedgerMind** installs the current signed release while preserving
   provider configuration, agents, and memory.
3. **Repair** restores binaries, links, permissions, and already-selected
   integrations, then runs diagnostics. It does not select new models.
4. **Reconfigure providers** probes and replaces generation, embedding, and
   reranker profiles. Memory, agents, language, runtime settings, and storage
   remain unchanged.
5. **Exit** makes no changes.

The same actions are available without prompts:

```bash
ledgermind install --existing-mode add-agent --agent opencode --non-interactive
ledgermind install --existing-mode update --non-interactive
ledgermind install --existing-mode repair --non-interactive
ledgermind install --existing-mode reconfigure \
  --non-interactive --config /secure/providers.json
```

For OpenRouter, generation roles use one ordered route chain: one required
primary provider and, optionally, one fallback. Embeddings are configured by
endpoint and model only; they do not inherit the generation provider chain.

### Updates and removal

An update consumes a signed manifest and bundle but always reuses the installed
provider identities, secrets, memory configuration, and selected agents. The
reranker section of the configuration changes only when you explicitly choose a
replacement for a legacy 5.0.x CPU reranker. Use explicit provider
reconfiguration when those values must change:

```bash
ledgermind update --manifest install-manifest.json --bundle release.tar.zst
ledgermind doctor
```

Default removal disconnects hooks and removes installed release binaries while
preserving configuration, secrets, models, and knowledge data. Before removal
it writes a private backup of the memory directory and prints its location.
Destructive removal must be requested explicitly:

```bash
ledgermind uninstall
ledgermind uninstall --purge-data --purge-config --yes
```
