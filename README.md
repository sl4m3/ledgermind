<p align="center">
  <img src="assets/logo-white.svg#gh-dark-mode-only" width="144" alt="LedgerMind logo">
  <img src="assets/logo-black.svg#gh-light-mode-only" width="144" alt="LedgerMind logo">
</p>

<h1 align="center">LedgerMind</h1>

<p align="center">
  <strong>Your agent solved it once. It should not have to solve it from scratch again.</strong>
</p>

<p align="center">
  <img alt="Stable release: 5.3.0" src="https://img.shields.io/badge/stable-5.3.0-2563eb">
  <img alt="Cloud & Local" src="https://img.shields.io/badge/edition-Cloud_%26_Local-16a34a">
  <img alt="13 agent integrations" src="https://img.shields.io/badge/adapters-13_supported-2563eb">
  <img alt="Core network access: none" src="https://img.shields.io/badge/Core_network_access-none-111827">
</p>

<p align="center">
  <a href="#memory-lifecycle-benchmark">Benchmark</a> ·
  <a href="#cloud-vs-local">Cloud vs Local</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#supported-agents">Supported agents</a> ·
  <a href="#security-and-data-boundaries">Security</a> ·
  <a href="#repository-layout-and-licenses">Repository</a>
</p>

---

## What LedgerMind does

Your agent investigates a problem, tries an approach, fixes a mistake, and eventually gets the job done. The next time a similar task appears, replaying that entire transcript is expensive and noisy.

LedgerMind turns completed rounds into compact, reusable knowledge—procedures, constraints, and current decisions—while leaving exploratory noise behind, revising rules when authoritative decisions change, and returning a focused working context for the next task.

| 1. The agent works | 2. LedgerMind learns | 3. The next task starts ahead |
|---|---|---|
| Rounds include useful steps, investigation, corrections, and dead ends. | Durable procedures, constraints, and active decisions are extracted and updated. | The agent receives concise working context instead of replaying old transcripts. |

<details>
<summary><strong>Example: what the agent receives on the next task</strong></summary>

A rollout history may include debugging, a failed legacy backup attempt, a switch to an immutable snapshot step, CAB approval, execution, and validation. On the next rollout, the agent receives:

```text
Production rollout

- Create an immutable snapshot before making the change.
- CAB approval remains mandatory.
- Apply the configuration, validate health, and use the snapshot for rollback.
- Do not use the superseded legacy backup step.
```

</details>

**What LedgerMind is not:** it is not raw transcript archiving, a vector database presented as a complete memory system, or an autonomous source of truth. Its value is measured downstream: whether the next task finishes accurately with fewer tokens and less repeated investigation.

---

## Memory Lifecycle Benchmark

Evaluated on real project history across **12 scenarios** in four families—**E** (execution), **I** (identity), **K** (knowledge evolution), and **R** (delivery)—with **24 probes** and **73 checked fields** across **8 configurations** on the same frozen corpus, scored by a completed manual semantic review.

| Configuration | Version | Semantic (24 probes / 73 fields) | Agent input tokens | Agent cost (24 probes) | Total cost |
|---|---:|---:|---:|---:|---:|
| **LedgerMind** | 5.0.0 | **24/24, 73/73** | **269,844** | **$0.023185** | **$0.345350** |
| Raw history | — | 24/24, 73/73 | 14,531,917 | $0.407496 | $0.407496 |
| ReMe | 0.4.2.3 | 24/24, 73/73 | 366,693 | $0.023676 | $1.085034 |
| Claude-Mem | 16.0.4 | 22/24, 68/73 | 514,426 | $0.032235 | $0.607301 |
| Cognee | 1.6.10 | 21/24, 68/73 | 79,039 | $0.012222 | $0.765784 |
| Hindsight | 1.2.3 | 19/24, 66/73 | 500,616 | $0.033248 | $1.585927 |
| Mem0 OSS | 2.2.1 | 18/24, 60/73 | 172,064 | $0.019947 | $0.288878 |
| Supermemory Local | 0.0.9 | 15/24, 57/73 | 162,023 | $0.024472 | $0.893317 |

![Semantic accuracy versus total cost](benchmarks/memory-lifecycle-2026-11-22/accuracy-vs-cost.svg)

- **Versus Raw history:** both reach 24/24, but Raw history feeds the agent **14,531,917 input tokens (53.9× LedgerMind)** at **$0.407496 query cost (17.6× LedgerMind)**. LedgerMind maintains a compact store of 1,343 active knowledge values across 195 memory objects.
- **Versus ReMe:** ReMe reaches 24/24 at **$1.085034 total cost (3.14× LedgerMind)** and depends on two accepted borderlines (`blocked` in `E2-P1.test_status` and listing five scales instead of `5` in `R2-P2`; a stricter reading puts ReMe at **22/24, 71/73**).

> **Reproducibility pins:** Corpus `sha256:1fd4d52163294f166fd481569bb6ab3f5654852ad0e3bdace72f74ce6158934f`, run config `sha256:645e9b85c1c175c3a16fe45439d2333b55433bf62b0ff22416e8375b51a8cf42`, model `meta/muse-ember` (agent reasoning `low`, memory reasoning `minimal`, route `google-vertex/global`), local 2048d `nemotron-3-embed-1b-bf16` embeddings (Claude-Mem used its built-in 384d ONNX model; Supermemory used a 2000d Matryoshka slice).

See [`BENCHMARK.md`](BENCHMARK.md) and [`benchmarks/memory-lifecycle-2026-11-22/README.md`](benchmarks/memory-lifecycle-2026-11-22/README.md).

---

## Cloud vs Local

LedgerMind ships as two separated products sharing the same protocol and agent integrations:

| | **LedgerMind Cloud** | **LedgerMind Local (`5.3.0`)** |
|---|---|---|
| **Where it runs** | Managed workspaces on [ledgermind.org](https://ledgermind.org) via the lightweight Cloud Connector (Linux, macOS, Windows) | Self-hosted next to your agents (Linux `x86_64` prebuilt `5.3.0` release; cross-platform source for Linux, macOS, Windows) |
| **Models & endpoints** | Managed by LedgerMind Cloud | Configured by you (OpenAI-compatible API or local embeddings / GPU reranker) |
| **Root / Docker** | Not required | Not required (user XDG directories on Linux/macOS, `%APPDATA%`/`%LOCALAPPDATA%` on Windows; Docker is unsupported) |
| **Best for** | Zero-setup hosted memory across workspaces | Full local control over models, keys, storage, and retention |

---

## Quick start

### LedgerMind Cloud

Create a workspace at [ledgermind.org](https://ledgermind.org) and install the Cloud Connector:

```bash
# Linux / macOS
curl -fsSL https://ledgermind.org/install-cloud.sh | sh
```

```powershell
# Windows (PowerShell)
irm https://ledgermind.org/install-cloud.ps1 | iex
```

### LedgerMind Local (`5.3.0`, Linux `x86_64` release / cross-platform source)

**Requirements:**
- Prebuilt `5.3.0` installer: Linux `x86_64` with `glibc >= 2.34` (`bubblewrap` / `bwrap`)
- Source builds (`local/` + `ledgermind-core`): Linux (`bubblewrap`/`unshare`), macOS (Seatbelt `sandbox-exec`), Windows (Win32 `AppContainer`) — Core startup fails closed if platform sandboxing is unavailable
- At least one supported agent installed
- An OpenAI-compatible generation model supporting **strict JSON Schema structured outputs** (120B+ parameters recommended; benchmark used `meta/muse-ember`, integration checks used `deepseek/deepseek-v4-flash-0731`)
- An OpenAI-compatible embedding API or the signed local embedding runtime (CPU, NVIDIA CUDA, or AMD ROCm)

**Install interactively** (opens a local setup wizard at `127.0.0.1` in your browser on desktop Linux, or falls back to the terminal wizard over SSH / `--cli`):

```bash
curl -fsSL https://github.com/sl4m3/ledgermind/releases/latest/download/install.sh | sh
# Force terminal wizard:
curl -fsSL https://github.com/sl4m3/ledgermind/releases/latest/download/install.sh | sh -s -- --cli
```

**Everyday CLI commands:**

```bash
ledgermind status                              # Installation, runtime, and update status
ledgermind doctor                              # End-to-end health and isolation checks
ledgermind integrations discover --json        # Detect installed agents
ledgermind integrations connect <agent> --json # Connect another agent
ledgermind update --check && ledgermind update # Apply signed release (layered patch when compatible)
ledgermind rollback                            # Restore previous retained release
ledgermind uninstall --dry-run --json          # Safe uninstall (preserves memory & config by default)
```

> Pass `--purge-data --purge-config --yes` to `ledgermind uninstall` to permanently remove databases, models, and config. See [`local/README.md`](local/README.md) and [`local/CHANGELOG.md`](local/CHANGELOG.md) for the full CLI reference and upgrade notes.

<details>
<summary><strong>Non-interactive install, JSON config reference, and reranker compatibility</strong></summary>

Write a `0600` config file with credentials supplied via `token_env`, `token_stdin`, or `secret_ref` (never plaintext tokens), then run:

```bash
chmod 600 /secure/ledgermind-install.json
curl -fsSL https://github.com/sl4m3/ledgermind/releases/latest/download/install.sh \
  | sh -s -- install --non-interactive --config /secure/ledgermind-install.json --json
```

Example API-based configuration (`schema_version: 2`):

```json
{
  "schema_version": 2,
  "semantic_language": "en",
  "memory_mode": "shared",
  "integrations": [
    {"id": "codex", "enabled": true},
    {"id": "claude-code", "enabled": true}
  ],
  "generation": {
    "endpoint": "https://openrouter.ai/api/v1",
    "provider_profile": "openrouter",
    "route": "provider-a/fp8",
    "fallback_routes": ["provider-b/fp8"],
    "model": "deepseek/deepseek-v4-flash-0731",
    "object_resolution_model": "deepseek/deepseek-v4-flash-0731",
    "token_env": "LEDGERMIND_GENERATION_TOKEN"
  },
  "resolution_decision": {
    "backend": "jev"
  },
  "embedding": {
    "mode": "api",
    "api": {
      "endpoint": "https://openrouter.ai/api/v1",
      "model": "nvidia/nemotron-3.5-embed-1b:free",
      "dimensions": 2048,
      "token_env": "LEDGERMIND_EMBEDDING_TOKEN"
    }
  },
  "reranker": {
    "mode": "disabled"
  }
}
```

Embeddings are required; the reranker is optional (`disabled`, `api`, or `local`). Local reranking (`Qwen/Qwen3-Reranker-0.6B`) is **GPU-only** (NVIDIA CUDA or AMD ROCm—CPU is not supported) and must share the same GPU device if local GPU embeddings are also enabled:

| Embeddings | Reranker: `disabled` | Reranker: `api` | Reranker: `local` (GPU) |
|---|---|---|---|
| API (any provider) | Yes | Yes | Yes |
| Local CPU | Yes | Yes | Yes |
| Local GPU (CUDA or ROCm) | Yes | Yes | Same GPU device only |

</details>

---

## Supported agents

All 13 agent integrations live in [`integrations/`](integrations) and share the same `RawRound` and `ContextView` contracts:

| Agent | CLI ID | Type | After connecting |
|---|---|---|---|
| Hermes | `hermes` | Plugin | Active immediately |
| Codex (CLI / Desktop) | `codex` | Hooks | Trust hooks via `/hooks` |
| Claude Code CLI | `claude-code` | Hooks | Restart running session |
| OpenCode | `opencode` | Plugin | Restart running session |
| OpenClaw | `openclaw` | Plugin | Restart running session |
| Antigravity (CLI / Desktop / IDE) | `antigravity` | Hooks | Restart running session |
| Cursor / Grok Build | `cursor` | Hooks | Restart running session |
| GitHub Copilot CLI / VS Code | `copilot` | Hooks | Restart running session |
| Windsurf | `windsurf` | Hooks | Restart running session |
| Kiro | `kiro` | Hooks | Restart running session |
| Factory Droid | `factory-droid` | Hooks | Restart running session |
| Cline | `cline` | Hooks | Restart running session |
| Kilo Code | `kilocode` | Plugin | Restart running session |

---

## Security and data boundaries

In **LedgerMind Local**, the proprietary Core runs as a network-isolated process (via `bubblewrap` on Linux, Seatbelt `sandbox-exec` on macOS, or `AppContainer` on Windows) and owns the private SQLite database:

- Core contains no HTTP, TLS, DNS, or cloud client.
- Core never receives API keys, provider credentials, or endpoint URLs.
- All external network communication happens in publicly inspectable code ([`integrations/`](integrations) and [`local/`](local)) strictly toward the model endpoints you configure.

| Data | Handled by | Can it leave the machine? |
|---|---|---|
| Messages and tool activity | Integrations → configured runtime | Only via the operator-selected delivery endpoint |
| Raw round payloads | Local / Cloud for processing & bounded retention | Only to the configured model provider during processing |
| Provider credentials | Local secret boundary (`token_env` / `secret_ref`) | Used only for provider auth; never passed to Core |
| Durable knowledge | Core private database | Core has no network stack and cannot transmit it |
| Recalled working context | Returned locally to the requesting agent | Only if the calling agent itself is remote |

---

## Repository layout and licenses

This repository is the public half of LedgerMind (the proprietary Core, Cloud backend, inference boundary, and lab live in `ledgermind-platform`).

| Path / Channel | Contents | License |
|---|---|---|
| [`protocol/`](protocol) | `RawRound` / `ContextView` schemas, contracts, conformance fixtures | Apache-2.0 |
| [`integrations/`](integrations) | 13 agent adapters and capture runtime | Apache-2.0 |
| [`local/`](local) | LedgerMind Local `5.x` CLI, supervisor, installer, tests | [BUSL-1.1](local/LICENSE) |
| [`cloud/`](cloud) | Cloud Connector channel (`cloud-v*`) | Apache-2.0 |
| [`skills/`](skills), [`benchmarks/`](benchmarks) | Agent discovery skill and `2026-11-22` benchmark evidence | Apache-2.0 |
| [GitHub Releases](https://github.com/sl4m3/ledgermind/releases) | Signed `install.sh`, `5.x` bundles, and `cloud-v*` archives | Per-package terms |

Local's Business Source License 1.1 permits internal-tool and non-commercial use under its Additional Use Grant and converts to GPLv3-or-later on the Change Date stated in [`local/LICENSE`](local/LICENSE). For commercial licensing or enterprise evaluation, contact [s.zotov@ledgermind.org](mailto:s.zotov@ledgermind.org).
