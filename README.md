<p align="center">
  <img src="assets/logo-white.svg#gh-dark-mode-only" width="144" alt="LedgerMind logo">
  <img src="assets/logo-black.svg#gh-light-mode-only" width="144" alt="LedgerMind logo">
</p>

<h1 align="center">LedgerMind</h1>

<p align="center">
  <strong>Your agent solved it once. It should not have to solve it from scratch again.</strong>
</p>

<p align="center">
  <img alt="Stable release: 5.7.0" src="https://img.shields.io/badge/stable-5.7.0-2563eb">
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

Evaluated on the public **MemROI** benchmark, snapshot [`v9-season1`](https://huggingface.co/datasets/memroi/memroi-benchmark/tree/v9-season1) (reissued 2026-12-17): benchmark 1.0.1, protocol v9, rubric v3, corpus v5. The snapshot covers **13 memory systems** (plus raw-history and no-memory anchors) on **110 judged fields**, with five repeats per arm.

<p align="center">
  <a href="https://huggingface.co/spaces/memroi/memroi-leaderboard">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="assets/memroi-histogram-dark.png">
      <source media="(prefers-color-scheme: light)" srcset="assets/memroi-histogram-light.png">
      <img src="assets/memroi-histogram-light.png" alt="MemROI Index histogram across 13 memory systems with 5-repeat min-max whiskers, raw-history and no-memory reference lines, capped at -10">
    </picture>
  </a>
</p>

| Rank | System | MemROI Index | Build score | Agent score | Accuracy (110 fields) | Build $ | Agent $ |
|---:|---|---:|---:|---:|---:|---:|---:|
| **1** | **LedgerMind 5.7.0** | **41.267** | **42.638** | 39.940 | 96.7% (106.4) | 0.2281 | 0.0201 |
| 2 | langmem | 40.026 | 36.801 | 43.534 | 95.6% (105.2) | 0.3350 | 0.0185 |
| 3 | claude_mem | 37.837 | 36.689 | 39.021 | 98.0% (107.8) | 0.4143 | 0.0287 |
| 4 | hindsight | 32.212 | 30.351 | 34.188 | 82.0% (90.2) | 0.2261 | 0.0131 |
| 5 | honcho | 24.640 | 26.684 | 22.752 | 83.6% (92.0) | 0.2612 | 0.0271 |
| 6 | reme | 10.818 | 10.818 | 10.818 | 74.0% (81.4) | 0.2695 | 0.0207 |
| 7 | graphiti | 9.754 | 9.427 | 10.092 | 70.9% (78.0) | 0.4946 | 0.0341 |
| 8 | mem0_oss | 9.237 | 11.919 | 7.158 | 62.0% (68.2) | 0.0224 | 0.0166 |
| 9 | letta | 7.583 | 7.189 | 7.998 | 52.2% (57.4) | 0.3984 | 0.0254 |
| 10 | memobase | −2.103 | −1.738 | −2.545 | 21.5% (23.6) | 0.0526 | 0.0155 |
| 11 | sqlite_fts5 | −6.142 | −4.364 | −8.644 | 69.3% (76.2) | 0.0000 | 0.0203 |
| 12 | cognee | −61.746 | −69.935 | −54.516 | 59.6% (65.6) | 0.5218 | 0.0267 |
| 13 | supermemory | −777.624 | −873.253 | −692.468 | 52.4% (57.6) | 1.0032 | 0.0568 |

LedgerMind ranks **first of 13 memory systems** on the MemROI Index and on the build score, and second on the agent score (behind langmem at 43.534). claude_mem has higher field accuracy (98.0%) but ranks third on the MemROI Index (37.837). Against the raw-history baseline (MemROI Index 27.949, 100% accuracy, $0.2441 agent spend), LedgerMind uses about 12× less agent-side spend ($0.0201), while its total build + agent cost ($0.2482) is roughly 1.7% higher (raw-history total is $0.2441). The no-memory calibration anchor scores 0% accuracy.

The MemROI Index combines accuracy with build and agent cost, using the benchmark's default settings, with costs normalised against the median of the 13 memory systems. Costs are simulated empty-cache prices excluding judging; whiskers are the 5-repeat min–max range, not confidence intervals. The 650 judged field rows (443 upgrades, 207 refusals) were scored by an independent LLM review (opencode/deepseek-v4.1-flash) on 2026-12-15; the honcho re-runs were reviewed on 2026-12-17; this is not a human audit.

Sources: [MemROI leaderboard](https://huggingface.co/spaces/memroi/memroi-leaderboard) · [dataset v9-season1](https://huggingface.co/datasets/memroi/memroi-benchmark/tree/v9-season1) · [memroi code](https://github.com/sl4m3/memroi).

---

## Cloud vs Local

LedgerMind ships as two separated products sharing the same protocol and agent integrations:

| | **LedgerMind Cloud** | **LedgerMind Local (`5.7.0`)** |
|---|---|---|
| **Where it runs** | Managed workspaces on [ledgermind.org](https://ledgermind.org) via the lightweight Cloud Connector (Linux, macOS, Windows) | Self-hosted next to your agents (Linux `x86_64` prebuilt `5.7.0` release only; macOS, Windows and Linux on ARM are not available yet) |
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

### LedgerMind Local (`5.7.0`, Linux `x86_64` release)

**Requirements:**
- Prebuilt `5.7.0` installer: Linux `x86_64` with `glibc >= 2.34` (`bubblewrap` / `bwrap`)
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
