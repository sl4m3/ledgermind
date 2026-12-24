<p align="center">
  <img src="assets/logo-white.svg#gh-dark-mode-only" width="144" alt="LedgerMind logo">
  <img src="assets/logo-black.svg#gh-light-mode-only" width="144" alt="LedgerMind logo">
</p>

<h1 align="center">LedgerMind</h1>

<p align="center">
  <strong>Your agent solved it once. It should not have to solve it from scratch again.</strong>
</p>

<p align="center">
  <img alt="Stable release: 5.10.0" src="https://img.shields.io/badge/stable-5.10.0-2563eb">
  <img alt="Cloud & Local" src="https://img.shields.io/badge/edition-Cloud_%26_Local-16a34a">
  <img alt="13 agent integrations" src="https://img.shields.io/badge/adapters-13_supported-2563eb">
  <img alt="Core network access: none" src="https://img.shields.io/badge/Core_network_access-none-111827">
</p>

<p align="center">
  <a href="#memroi-benchmark">Benchmark</a> ·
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

## MemROI Benchmark

Evaluated on the public MemROI benchmark, snapshot [v9-season1](https://huggingface.co/datasets/memroi/memroi-benchmark/tree/v9-season1) (2026-12-17 season; kyb_journal added 2026-12-23, mnemocore updated to v8.0.0 and ledgermind updated to 5.9.1 on 2026-12-24, all as updates to the same revision; manual layer unified under judge-standard.md on 2026-12-24): benchmark 1.2.0 (new MemROI Index; snapshot data as reissued in 1.0.1), protocol v9, rubric v3, corpus v5. The snapshot covers 15 memory systems plus raw-history and no-memory anchors on 110 judged fields, with five repeats per arm.

<p align="center">
  <a href="https://huggingface.co/spaces/memroi/memroi-leaderboard">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="assets/memroi-histogram-dark.png">
      <source media="(prefers-color-scheme: light)" srcset="assets/memroi-histogram-light.png">
      <img src="assets/memroi-histogram-light.png" alt="MemROI Index histogram across 15 memory systems with 5-repeat min-max whiskers, raw-history and no-memory reference lines, capped at -10 (default λ = 10, k = 10)">
    </picture>
  </a>
</p>

| Rank | System | MemROI Index | Q | Agent × | Build × | Accuracy (110 fields) | Build $ | Agent $ |
|---:|---|---:|---:|---:|---:|---:|---:|---:|
| **1** | **LedgerMind 5.9.1** | **54.396** | 72.5% | 1.66× | 0.12× | 95.5% (105.0) | 0.1705 | 0.0170 |
| 2 | claude_mem | 47.785 | 84.0% | 2.79× | 0.30× | 97.1% (106.8) | 0.4143 | 0.0287 |
| 3 | langmem | 44.988 | 64.4% | 1.80× | 0.24× | 93.8% (103.2) | 0.3350 | 0.0185 |
| 4 | hindsight | 42.004 | 50.4% | 1.27× | 0.16× | 81.5% (89.6) | 0.2261 | 0.0131 |
| 5 | mnemocore | 40.270 | 78.2% | 3.77× | 0.00× | 97.8% (107.6) | 0.0000 | 0.0387 |
| 6 | kyb_journal | 37.401 | 80.0% | 4.58× | 0.00× | 98.0% (107.8) | 0.0000 | 0.0470 |
| 7 | honcho | 28.013 | 47.1% | 2.64× | 0.19× | 83.1% (91.4) | 0.2612 | 0.0271 |
| 8 | reme | 9.665 | 14.4% | 2.01× | 0.19× | 73.3% (80.6) | 0.2695 | 0.0207 |
| 9 | letta | 8.536 | 14.2% | 2.47× | 0.29× | 51.8% (57.0) | 0.3984 | 0.0254 |
| 10 | graphiti | 8.249 | 15.8% | 3.32× | 0.36× | 69.8% (76.8) | 0.4946 | 0.0341 |
| 11 | mem0_oss | 2.987 | 3.8% | 1.62× | 0.02× | 61.1% (67.2) | 0.0224 | 0.0166 |
| 12 | memobase | −4.072 | −3.3% | 1.51× | 0.04× | 21.3% (23.4) | 0.0526 | 0.0155 |
| 13 | sqlite_fts5 | −6.133 | −4.4% | 1.98× | 0.00× | 69.3% (76.2) | 0.0000 | 0.0203 |
| 14 | cognee | −47.337 | −27.5% | 2.60× | 0.38× | 59.3% (65.2) | 0.5218 | 0.0267 |
| 15 | supermemory | −512.403 | −204.9% | 5.53× | 0.73× | 50.4% (55.4) | 1.0032 | 0.0568 |

LedgerMind ranks **first of 15 memory systems** on the MemROI Index at the headline defaults (λ = 10, k = 10): 54.396, 5-repeat range 50.80–61.61. claude_mem ranks second (47.785) at this price ratio, langmem third (44.988). kyb_journal has the highest field accuracy (98.0%, 107.8 fields), but its agent turn costs 4.58× the no-memory agent, against LedgerMind's 1.66× (build 0.12×). The mnemocore arm (v8.0.0 since 2026-12-24) is accurate (97.8%, Q 78.2%) with a $0 build; its compact responses cut the agent turn to 3.77× the no-memory agent (from 10.01× on v7.5.0), so it lands fifth (40.270) — above the raw-history reference line (20.513). Against the raw-history baseline (MemROI Index 20.513, 100% accuracy, $0.2441 agent spend, 23.77× the no-memory agent), LedgerMind's agent-side spend is about 14× cheaper ($0.0170). At k = 10 LedgerMind's biggest lever is agent cost: at no-memory-level agent cost it would score 68.4.

The MemROI Index measures the distance to an ideal memory that scores 100: the accuracy of raw history, a free build and the agent cost of no memory. Q is the accuracy score net of penalties (a wrong field costs ten times an unknown one); Agent × is the agent cost as a multiple of the no-memory agent; Build × spreads the memory build cost over the corpus's 323 agent turns and expresses it in the same multiple. For positive Q the index is 100·Q / √(Agent × + Build ×). The table uses the headline defaults λ = 10 and price ratio k = 10 (agent model priced at 10× the memory model); at the measured ratio k = 1 (agent and memory on the same model) the order flips at the top — LedgerMind would rank first and langmem second. Costs are simulated empty-cache prices excluding judging; whiskers are the 5-repeat min–max range, not confidence intervals. The 760 judged field rows (547 upgrades, 213 refusals) were scored by an independent LLM review (opencode/deepseek-v4.1-flash, 2026-12-15/17; kyb_journal repeats reviewed 2026-12-23; mnemocore v8.0.0 and ledgermind 5.9.1 repeats reviewed 2026-12-24; unified strict re-audit of 13 arms on 2026-12-24); this is not a human audit.

Sources: [MemROI leaderboard](https://huggingface.co/spaces/memroi/memroi-leaderboard) · [dataset v9-season1](https://huggingface.co/datasets/memroi/memroi-benchmark/tree/v9-season1) · [memroi code](https://github.com/sl4m3/memroi).

---

## Cloud vs Local

LedgerMind ships as two separated products sharing the same protocol and agent integrations:

| | **LedgerMind Cloud** | **LedgerMind Local (`5.10.0`)** |
|---|---|---|
| **Where it runs** | Managed workspaces on [ledgermind.org](https://ledgermind.org) via the lightweight Cloud Connector (Linux, macOS, Windows) | Self-hosted next to your agents (Linux `x86_64` prebuilt `5.10.0` release only; macOS, Windows and Linux on ARM are not available yet) |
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

### LedgerMind Local (`5.10.0`, Linux `x86_64` release)

**Requirements:**
- Prebuilt `5.10.0` installer: Linux `x86_64` with `glibc >= 2.34` (`bubblewrap` / `bwrap`)
- Builds are published for Linux `x86_64` only (glibc 2.34+). macOS, Windows and Linux on ARM are not available yet; Core startup fails closed if platform sandboxing is unavailable
- At least one supported agent installed
- An OpenAI-compatible generation model supporting **strict JSON Schema structured outputs** (120B+ parameters recommended; integration checks used `deepseek/deepseek-v4-flash-0731`)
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
| [`skills/`](skills) | Agent discovery skill | Apache-2.0 |
| [GitHub Releases](https://github.com/sl4m3/ledgermind/releases) | Signed `install.sh`, `5.x` bundles, and `cloud-v*` archives | Per-package terms |

Local's Business Source License 1.1 permits internal-tool and non-commercial use under its Additional Use Grant and converts to GPLv3-or-later on the Change Date stated in [`local/LICENSE`](local/LICENSE). For commercial licensing or enterprise evaluation, contact [s.zotov@ledgermind.org](mailto:s.zotov@ledgermind.org).
