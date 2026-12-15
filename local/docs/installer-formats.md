# Installer and knowledge formats

**Status:** reference for the Local installer and the knowledge path.

This is the single reference for **both** format layers: (1) install config,
secrets and agent hooks, and (2) the formats of the knowledge itself. It does
not contain secret values: every token field below is a name or a reference,
never a value.

## Legend

| Mark | Meaning |
| --- | --- |
| **DEFAULT** | Safe value chosen by the wizard without asking; may still be overridden explicitly. |
| **ASK** | Asked of the user during installation; not inferred from the host or from prompt text. |
| **ADVANCED** | Not part of the basic flow; available through `--config` / explicit advanced mode. |

---

## Layer 1 — install config, secrets and hooks

### Install config

| Format | Where it lives | DEFAULT / ASK / ADVANCED |
| --- | --- | --- |
| Installer input payload, JSON Schema draft 2020-12, `schema_version: 2`, `additionalProperties: false` | `installer/schema.py` (`INSTALL_CONFIG_SCHEMA`) and `local/schemas/install-config.schema.json`; validated by `InstallerConfig` (`extra="forbid"`) | **DEFAULT** `schema_version: 2`; legacy version 1 payloads with `target` migrate to version 2 instead of being rejected |
| Final installer config | `XDG_CONFIG_HOME/ledgermind/config.json` | **DEFAULT** written without token values; provider tokens become `secret_ref` entries |
| Provider profiles | `XDG_CONFIG_HOME/ledgermind/profiles.json` | **DEFAULT** profiles carry `secret_ref`, not token values |
| Local service config, `config_version: 2` | `XDG_CONFIG_HOME/ledgermind/local-config.json` and `XDG_DATA_HOME/ledgermind/local/config.json` | **DEFAULT** generated from the installer config |
| Workspace memory model | `memory_mode` in the installer config; JSON Schema enum has **exactly two** values, `shared` and `per_agent` | **DEFAULT** `shared`, identical in CLI and Web; **ASK** only when the user wants `per_agent`. This is a workspace-level choice, not a per-agent toggle. Both modes use one `rounds.db` and one Core `knowledge.db`; separation is logical, via `memory_space_id` (`shared-default` or `<agent>-default`) |
| Semantic language | `semantic_language` in the installer config | **ASK** one BCP-47 tag; never inferred from user text or the host locale |
| Agent integrations | `integrations` in the installer config | **ASK** which installed agents to connect; independent of the memory model |
| Provider endpoints, generation model and route, embedding model and dimensions (2048), `resolution_decision.backend=decisions`, `reranker=disabled`, `runtime.residency_mode=session`, timeouts/retry/concurrency, internally generated tokens | generation / embedding / resolution / runtime blocks | **DEFAULT** safe values; provider tokens themselves are **ASK** |
| `embedding.mode` (`api` or `local`), custom provider endpoint/model, primary route, OpenRouter decision key | provider blocks | **ASK** only when relevant to the chosen provider |
| Reranker API endpoint/model | `reranker.api` | **DEFAULT** for OpenRouter: `https://openrouter.ai/api/v1/rerank` and `nvidia/nemotron-3.5-rerank-8b:free`, with the generation token reused; **ASK** for other providers |
| Local reranker source and device | `reranker.local` | **DEFAULT** `catalog_id=qwen3-reranker-0.6b`, `device=auto` → the GPU of local GPU embeddings, otherwise the first detected CUDA/ROCm GPU. GPU only: a legacy 5.0.x CPU configuration (`cpu`, or `auto` without `catalog_id`) is reported with `LEGACY_CPU_RERANKER`; a local reranker without a GPU fails after fetching the signed manifest, before any model, runtime or bundle download (`NO_GPU`). `install` rejects invalid configs after fetching the signed manifest, before any model, runtime or bundle download. `update` rejects invalid configs before any download, then checks the target release after reading its signed manifest and before the bundle download or the runtime stop (`UNSUPPORTED_RELEASE_RERANKER`, `NO_GPU`, minimum glibc). A legacy config gets the reranker choice in a terminal (`update` and a repeated `install`); without a terminal, or with `--json` or `--non-interactive`, it is refused before any change. `repair` refuses before any change. The fix is to edit the config, run `ledgermind update` in a terminal, or run `ledgermind configure --config <new.json>`, then `ledgermind doctor`. Model weights and the GPU runtime are installed automatically; computed `model_path`/`runtime_path`/`runtime_id` are recorded in the installer config |
| Local embedding device | `embedding.local.device` | **DEFAULT** `auto` → CUDA, then ROCm, then CPU. CPU uses the runtime in the bundle; CUDA/ROCm use the shared GPU runtime installed from the signed `gpu_runtime_catalog`. Local GPU embeddings work with any reranker mode (`disabled`, API or local GPU); a local GPU reranker must use the same device (`MIXED_GPU_DEVICES`) |
| `max_concurrency`, `batch_size`, `timeout_seconds`, custom model / sha256 / runtime compatibility, TTL / lease / heartbeat, explicit `memory_data_path` | `advanced` block, `runtime` block, `--config` | **ADVANCED**; `memory_data_path` defaults to the XDG data root |

> Cloud API key is **not** an `InstallerConfig` field. It is entered into the
> hidden prompt of `ledgermind-cloud connect` and stored only in the cloud
> connector credential file (mode `0600`). It is not a provider token and not
> a BCP-47 value.

### Local reranker bundle and provisioning

The signed `install-manifest.json` carries two catalogs under `components`:
`reranker_catalog` (the 14 Hugging Face files of `Qwen/Qwen3-Reranker-0.6B`, each
with URL, size and SHA-256) and `gpu_runtime_catalog` (the exact CUDA and ROCm
wheel sets, each with URL, size and SHA-256). The bundle root carries the same two
catalogs as `reranker-catalog.json` and `gpu-runtime-catalog.json`. The bundle has
no `reranker-runtimes/` and no `gpu-runtimes/` directory; `embedding-runtimes/`
stays. At install time the model files are written to
`<data_dir>/models/qwen3-reranker-0.6b/snapshots/<revision>/` and the shared GPU
runtime to `<data_dir>/gpu-runtimes/<runtime_id>/<device>/site-packages`, where
`<data_dir>` is `$XDG_DATA_HOME/ledgermind` (`~/.local/share/ledgermind` by
default). Every downloaded model file and wheel is checked against its size and
SHA-256. The computed `model_path`, `runtime_path` and `runtime_id` are stored in
the installer `config.json`; there is no separate sidecar file for them.

### Secrets

| Format | Where it lives | DEFAULT / ASK / ADVANCED |
| --- | --- | --- |
| JSON object `{"secrets": {"<ref>": "<value>"}}`, mode `0600`, atomic replace | `XDG_CONFIG_HOME/ledgermind/secrets.json` (`FileSecretStore`) | **ASK** provider tokens are written here under `secret_ref` keys; the wizard uses this file store |
| Secret references instead of inline values | `config.json` / `profiles.json` | **DEFAULT** `secret_ref`; alternative input forms for non-interactive installs: `token_env`, `token_stdin`, `secret_ref` |
| `SecretServiceStore` | available in the code | **ADVANCED** present but not used by the wizard |

### Agent hooks and bridge config

| Format | Where it lives | DEFAULT / ASK / ADVANCED |
| --- | --- | --- |
| Codex lifecycle hooks | `hooks.json` in the Codex config home | **DEFAULT** events installed for the selected agent |
| Claude Code lifecycle hooks | `settings.json` in the Claude config directory | **DEFAULT** events installed for the selected agent |
| OpenCode / OpenClaw plugins | `opencode.json` / `openclaw.json` plus a signed plugin payload | **DEFAULT** signed plugin plus private bridge config |
| Hermes plugin | `ledgermind-hermes` plugin root with `plugin.yaml`, `config.json` and hooks | **DEFAULT** signed plugin |
| Shared bridge config | `data/integrations/<id>/config.json` (or the Hermes plugin config) | **DEFAULT** `endpoint`, `token_file`, `memory_space_id`, `spool_dir`, `retrieval_schema_version: 5`, heartbeat / residency / session TTL fields |

### Installer JSON result

The JSON output of an installer command (`--json`) follows
`INSTALL_RESULT_SCHEMA` (`installer/schema.py`, JSON Schema draft 2020-12). Its
required keys are `status`, `operation`, `exit_code`, `steps`, `warnings`,
`errors`, `paths`, `profiles`, `runtime` and `smoke_test`.

| Key | Type | Meaning |
| --- | --- | --- |
| `remediation` | `string` or `null`; optional, not in `required` | Present only on an error result whose error carries a fix hint, for example `LEGACY_CPU_RERANKER`. It holds the same fix text that text mode prints as `Remediation:` on stderr. The CLI omits the key when there is no hint. |

---

## Layer 2 — knowledge formats

### Capture receipt (RawRound, schema version 2)

`POST /rounds` answers with schema version **2** and the fields `accepted`,
`status`, `raw_round_id`, `core_command_id`, `duplicate`, `core_raw_round_id`.

| HTTP result | Meaning |
| --- | --- |
| `202` | New round accepted for capture. |
| `200` | Duplicate: the round was already captured; it is not a second knowledge item. |
| `4xx` permanent / `429` quota / `5xx` or network | Not admitted; the delivery copy stays in the local spool. |

`round_acceptance_confirmed()` in the integrations runtime client is the
authoritative check: `accepted: true` or `status: "accepted"`, otherwise — for
schema version 2 — a non-empty `raw_round_id` together with `status` in
`queued_for_core`, `retry_wait` or `rejected`. An HTTP 2xx alone never proves
durable capture, and capture never proves that Core finished processing.

### Language and retrieval

| Format | Where it lives | DEFAULT / ASK / ADVANCED |
| --- | --- | --- |
| Semantic language, BCP-47 tag | `semantic_language` in the installer config; validated and canonicalized | **ASK** |
| Retrieval schema version **5** | `retrieval_schema_version: 5` in the bridge config; context requests accept schema version 2, 4 or 5 | **DEFAULT** version 5 (`scoped_dependencies` and semantic delivery are available there) |

### Core knowledge

The Local side owns `rounds.db` and writes raw rounds plus a `core_commands`
outbox; it never opens the Core `knowledge.db`. The next hop is the stdio IPC
`ingest_raw_round`, which requires `accepted: true`. After success the local
delivery copy is removed and the raw body is erased from `rounds.db`; Core then
owns the SR1 → SR2 → OR → KR → KG pipeline. If Core rejects the round, only
`rounds.db` holds a `rejected` record.

### Unified status vocabulary

```
local_pending → admitted → core_ingested → knowledge_ready
                    └────────→ rejected(local | core | quota)
```

| Status | Evidence |
| --- | --- |
| `local_pending` | Payload on disk in `pending-capture`, `ready-delivery`, `inflight` (TTL 300 s) or `failed` with `retryable=True`; transient retries have no ceiling |
| `admitted` | `202 + round_id` plus a confirming body (`round_acceptance_confirmed`) |
| `core_ingested` | IPC `ingest_raw_round` returned `accepted: true` |
| `knowledge_ready` | Core finished SR1 → SR2 → OR → KR → KG and knowledge is available |
| `rejected(local)` | Permanent 4xx → `failed/`, payload kept on the device; after 5 attempts / 24 h `retryable=False` but the payload is still kept for manual recovery |
| `rejected(core)` | Core did not accept the RawRound; `rounds.db` status `rejected`, body erased after the IPC step |
| `rejected(quota)` | `429 quota_exhausted` / `queue_full` returned **before** admission; the round stays on the device |

Two limits of this vocabulary matter: a `200` duplicate or a `202` admission is
**not** "knowledge ready", and `quota_exhausted` is **not** "accepted despite
the limit". In Cloud, a permanent 4xx from the backend produces `rejected` with
`payload=NULL`; "the data is preserved locally" always refers to the device
spool, never to Cloud. A `SpoolFullError` in Hermes can lose the turn — this is
a known risk, not a guarantee of perfect preservation.
