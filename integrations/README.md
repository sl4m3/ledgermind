# ledgermind-integrations

`ledgermind-integrations` is LedgerMind's open client-side layer for capturing
RawRound payloads. It is not Local and does not contain the closed Core.

## Capture-only runtime

- Integrations observe only data available to the client and assemble one
  immutable completed `RawRound` with `schema_version=2`: messages, tool calls
  and results, round boundaries, and provenance.
- They do not extract semantic fields, create Hypothesis or Atom entities, or
  make knowledge decisions.
- Integrations **never call models** and contain no model provider, inference
  profile, or provider secret. Model processing is performed by Local or by the
  selected cloud service after it accepts the RawRound.

## Delivery endpoint

After validation and canonical digest calculation, an integration can deliver
the RawRound through the public protocol to a user-selected endpoint:

- a local Local endpoint, usually `POST /rounds`;
- a user-selected Cloud endpoint implementing the same public contract.

The installation owner controls the address, authentication, and egress policy.
Delivery may therefore transfer the observed conversation and tool payload
beyond the machine. Integrations makes this boundary explicit and does not send
semantic hypotheses or credentials.

## Durable spool sensitivity

The spool supports bounded retries and restart recovery. Its records may contain
raw conversations, tool arguments and results, source identity, and provenance.
This remains sensitive data even after provider secrets have been removed.

Keep the spool in a directory with private permissions, bound its size and
retention period, do not synchronize it into public directories, and never
commit it to Git. Treat archives and quarantine records as sensitive backup
artifacts and transfer them only through a trusted channel.

## Supported clients

The platform bundle contains first-party adapters for 13 clients:

- Hermes;
- Codex (CLI and Desktop);
- Claude Code;
- OpenCode;
- OpenClaw;
- Antigravity (CLI, Desktop, and IDE);
- Cursor / Grok Build;
- GitHub Copilot CLI / VS Code Agent Hooks;
- Windsurf;
- Kiro;
- Factory Droid;
- Cline;
- Kilo Code.

All 13 adapters use the same public `RawRound` and `ContextView` contracts.
Command-hook clients use one shared local lifecycle bridge; OpenCode,
OpenClaw, and Kilo Code use small native JavaScript plugins that delegate to
that bridge. No adapter contains knowledge-resolution logic.

The bridge retrieves context before a turn, labels it as untrusted reference
data, captures actual tool calls and results, and submits one completed round.
Transport failures are fail-open for the agent while the validated RawRound is
kept in the private retry spool. A later successful recall clears the stale
transient network diagnostic, so current health reflects the current delivery
path rather than an already recovered outage.

Lifecycle recall and completed rounds carry the same explicit resolution scope:
conversation, project, repository and task IDs when available. The bridge uses
host metadata and the existing repository-root resolver, not inferred subjects
from conversation history. An explicit host task description can accompany a
short query; the bridge does not synthesize one.

The private spool also keeps a bounded `retrieval-trace.jsonl` with the query,
scope, selected IDs, selection diagnostics and exact prepared hook context.
Files use mode `0600` and rotate at 5 MB, retaining one previous file. These
records contain sensitive conversation/memory text. `hook_response_prepared`
means the bridge prepared the response, not that the host acknowledged or used
it. Diagnostic write failures do not suppress a valid injection. The subsequent
RawRound carries the retrieval request and delivered IDs for provenance.

The optional `visible_value_ids` field excludes versions already assumed in
the session before Core forms its candidate pool. A private adapter ledger
stores IDs and an approximate new-content token cursor, not knowledge text.
It survives restarts and resets after successful compaction or a session reset;
entries expire around 200,000 new-content tokens by default
(`visibility_max_age_tokens`). Local and Cloud accept the
same best-effort `/context/injection-events` receipt. Its `stage` is one of two
hook-returned stages, `hook_returned_assumed_visible` or
`hook_returned_turn_scoped`; both mean assumed visibility, never host
confirmation. Service-side selection is reported separately as
`selection_diagnostics.stage = service_selected` on the retrieval response and
is not an injection-event stage.

OpenCode persists a tagged memory block in the admitted message instead of
adding it to every system prompt. Codex and Claude Code use their context
hooks with assumed visibility until compaction. The installed Hermes host
replays the `pre_llm_call` context in its historical user-row `api_content`
sidecar; its adapter therefore suppresses already returned values until a
known reset or the approximate age threshold. This is still assumed visibility,
not proof that the model read the text. OpenClaw's `prependContext` is
turn-scoped, so it does not suppress later recall solely because a hook returned
context.

## What one round holds

One rule for every host (`adapters/lifecycle/conversation.py`):

- **Nothing is lost.** A round begins where the previous one ended and closes with the
  agent's answer. An interrupted turn has sent nothing, so the next message goes on with
  the same round.
- **Every word has its author.** A user message holds only what the person said, also in the
  middle of the work, in a dialog or when refusing a tool call. What other agents,
  notifications and the host write to the agent is kept as a call of the tool
  `received_message` with its result. When nobody spoke, the round begins with an empty
  user message.
- **An answer comes with its question.** The agent's last message before the person's words
  is the first event of the round.
- **Exactly one message is final:** the agent's answer.

A parser knows only the host's file: who speaks in a record and which events it stands for.
The mark of what was sent, and the agent's last message, stay in the private session state
until the next round.

## Native transcript sources

Full-round rebuild and final-answer extraction dispatch strictly by
`LifecycleConfig.target`: each target is read only by its own native parser
(`adapters/lifecycle/transcripts.py`); there is no format sniffing and no
cross-parsing. A parser returning `[]` (no file, no anchor, unknown target)
falls back to the live hook capture unchanged. Targets without a native
extractor use only the quarantined legacy `assistant_response` branch (see
the note under the table).

| Target | Transcript source | Full-round parser | Final-only extractor | Sealing (full) | Fallback | Evidence/Status |
|---|---|---|---|---|---|---|
| codex | Rollout JSONL `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`; Stop input `transcript_path` (may be null/absent) | `round_from_codex_transcript` (`response_item` only; `event_msg` twins ignored; last turn; contextual injects filtered by `content_item_kinds` `user.*`, else by prefix) | codex branch: `response_item` assistant `output_text`, `phase=final_answer` preferred | stop | live capture | Official Codex hooks docs (`learn.chatgpt.com/docs/hooks.md`) and upstream `openai/codex` rollout policy: `response_item` is authoritative, `event_msg` are display twins. Prefix list is heuristic for pre-kinds files, taken verbatim from vendored claude-mem 16.0.4 `export_owner_prompts.py:26` `CODEX_INJECTED_PREFIXES`: `# AGENTS.md`, `<environment_context`, `<user_instructions`, `<permissions`, `<INSTRUCTIONS`, `<turn_aborted` |
| claude-code | Claude JSONL; payload `transcript_path` / `transcriptPath` | `round_from_claude_transcript` | claude branch: `message.role == "assistant"` | stop | live capture | Pre-existing parser, moved verbatim to `transcripts.py` in phase 0 with the full pre-existing suite green and no test edits |
| antigravity | File at Stop `transcriptPath`; parser scope is the repo-confirmed fixture shape `{role, content}` (`text` fallback) only | `round_from_antigravity_transcript` (messages only) + `merge_antigravity_round` (live tool events preserved before the final message) | antigravity branch: `role == "assistant"` `content`/`text`, then `plannerResponse.modifiedResponse`/`.response` | stop | live + final extractor | Fixture format in `tests/adapters/test_lifecycle_bridge.py`; official hooks docs confirm `transcriptPath` as a common field pointing at `<app_data_dir>/brain/<conversationId>/.system_generated/logs/transcript.jsonl` (https://antigravity.google/docs/hooks/). `plannerResponse` attribution: measured agy `PLANNER_RESPONSE` transcript records (multica-ai/multica#4595, reproduced on agy 1.0.14; antigravity-executor `CONTRACT.md` step table). Parsing the real agy step-record format as a full round is a follow-up, not in scope |
| opencode | No file: the JS plugin sends no transcript path in any payload | — | quarantine branch only (path never supplied) | n/a | live capture only: the plugin hands over what the agent said before each message of the person; a prompt that the person did not write (text of the host, the task of a subagent) carries `prompt_origin: "agent"`, and a notice of the host is sent as `received` | In-repo: `adapters/opencode/` plugin contains no transcript sending |
| kilocode | No file: JS plugin sends no transcript path | — | quarantine branch only (path never supplied) | n/a | live capture only, as in opencode | In-repo: no transcript path in plugin/bridge payloads for this target |
| openclaw | No file: the JS plugin sends no transcript path | — | quarantine branch only (path never supplied) | n/a | live capture only: a run that the person did not start (`inputProvenance`, else `trigger`) sends its prompt with `prompt_origin: "agent"` | In-repo: `adapters/openclaw/` plugin contains no transcript sending |
| cursor | Official common hook input `transcript_path: string \| null` ("main conversation transcript file", null if transcripts disabled); `stop` carries the common fields; file under `~/.cursor/projects/<project>/agent-transcripts/<uuid>/<uuid>.jsonl` | `round_from_cursor_transcript` (messages only; segments split by `turn_ended`, anchor = last segment; `<user_query>` unwrapped, service blocks `<timestamp>/<git_status>/<image_files>/<attached_files>` stripped, `[REDACTED]` dropped, tool_use dropped) + `merge_antigravity_round` with live tool events | cursor branch: last assistant text != `[REDACTED]` | stop | live capture | https://cursor.com/docs/hooks (common-field table; no official record schema). Shape from convergent public parsers: rows `{role, message:{content:[...]}}`, no timestamps, no tool_result records; tool_use blocks carry no id in the file and are dropped here — the messages-only merge does not depend on tool blocks. Chronology risk of the merge (interim assistant text before live tools) matches antigravity |
| copilot | `agentStop` (Copilot CLI camelCase) / `Stop` (VS Code snake_case) input carries `transcriptPath`/`transcript_path`; one envelope JSONL format `{type, data, id, timestamp, parentId}` for both hosts (CLI `~/.copilot/session-state/<session-id>/events.jsonl`; VS Code `workspaceStorage/<hash>/GitHub.copilot-chat/transcripts/<sessionId>.jsonl`) | `round_from_copilot_transcript` (replacement: `tool.execution_start` authoritative over `toolRequests`, unpaired requests still emitted; complete→result pairing by `toolCallId`; dedup anchor by last `turnId`, else `interactionId`, else event hash) | copilot branch: last `assistant.message` with text | `agentStop`/`Stop` (full); `sessionEnd` sealing-only | live capture | https://docs.github.com/en/copilot/reference/hooks-reference (`agentStop`/`Stop` dual dialect). VS Code hook docs list `agentStop` as the registration event name; the `Stop` alias selects the snake_case input format, so the shared table registers `agentStop` with a 60s timeout. The VS Code chatSessions UI store is out of scope |
| windsurf | `post_cascade_response_with_transcript` (official, async) writes the whole conversation JSONL to `~/.windsurf/transcripts/{trajectory_id}.jsonl` and supplies `tool_info.transcript_path`; the plain `post_cascade_response` is no longer registered (replaced in the shared tables) but stays a working live path for older installed configs | `round_from_windsurf_transcript` (messages only: `user_input`/`planner_response` steps; `command_action`/`code_action` and service steps dropped) + `merge_antigravity_round` with live tool events; dedup first-wins by `execution_id` between the plain live event and `_with_transcript` on legacy configs | windsurf branch: last `planner_response.response` | `post_cascade_response_with_transcript` | live capture (plain event on legacy configs, `[]` otherwise) | Official https://docs.windsurf.com/windsurf/cascade/hooks (step examples; docs warn the exact step structure may change). Step status vocabulary is undocumented beyond `done` — unknown steps are dropped and the parser fails safe to live capture. Installer merge note: the platform installer removes owned hook entries wholesale before installing (stale plain handler removed), and the local installer's `_merge_hooks` drops stale owned plain entries for windsurf before writing the `_with_transcript` event (user entries under the plain event are retained); bridge dedup covers any remaining double-fire on legacy configs |
| kiro | No path in the hook payload (only `session_id`); gen2 per-session JSONL `~/.kiro/sessions/cli/<session_id>.jsonl`; gen1 SQLite `data.sqlite3` conversations table (one JSON value per conversation; the host schema suffix is a generation marker, not a product version) | `round_from_kiro_transcript` resolver by `session_id`: gen2 envelopes (`Prompt` anchor, `AssistantMessage` chunks glued by `message_id`, `ToolResults` paired by `toolUseId`, without an id by defensive FIFO pairing against the oldest unclosed call — a conscious deviation from strict id-only pairing) then gen1 history slice (last `Prompt` element; `ToolUseResults` only when the id matches an emitted call) | kiro branch: last gen2 group text / last gen1 `Response` | stop | live capture | https://kiro.dev/docs/hooks/ (no `transcript_path` field) and CLI session-storage docs. Gen2 `ToolResults` inner shape is defensive against public readers. Gen3 IDE sessions are deferred: no deterministic cheap lookup by session index exists |
| factory-droid | Stop/common input `transcript_path` (official, non-nullable); per-session JSONL of message records with `parentId` links | `round_from_factory_transcript` (replacement; active chain walked back from the last record in file order so abandoned branches are excluded; broken chain falls back to file order; raw-JSON tool input normalized) | factory branch: last assistant text on the active chain (file order when broken) | stop | live capture | https://docs.factory.com/harness/hooks (common fields, `Stop` event). No vendor schema: the record shape is the convergence of three independent public parsers |
| cline | No path in the payload (`taskId` only); legacy `api_conversation_history.json` (Anthropic MessageParam array) under `~/.cline/data/tasks/<taskId>/` or VS Code globalStorage; current SDK envelope `~/.cline/data/sessions/<sessionId>/<sessionId>.messages.json` (`{messages: [...]}`) | `round_from_cline_transcript` resolver (legacy candidates first, then the SDK envelope; whole-file JSON with a 32 MiB cap; `<environment_details>` stripped; dedup anchor from last real user + final text) | cline branch: last assistant text via the same resolver | `TaskComplete` | live capture | Upstream https://github.com/cline/cline/blob/main/sdk/examples/hooks/README.md. SDK structure verified locally by keys/types only: a message list with role/content blocks (`text`/`tool_use`/`tool_result` with ids) — no message content was copied into code or tests. Whether a live `TaskComplete` `taskId` equals the SDK `sessionId` is unproven; a miss falls back to live capture. Legacy XML tool calls in text blocks are not parsed |
| hermes | Own adapter: the hooks of the plugin; SQLite `~/.hermes/state.db`, table `messages`, only for rounds that an older version of the plugin has left | `adapters/hermes/runtime.py`, `voices.py` (who speaks) and `state_db.py` | n/a (not a bridge target) | `post_llm_call` | a round without an answer waits in the spool for the next turn | [`docs/hermes-hook-contract.md`](docs/hermes-hook-contract.md); `tests/adapters/test_hermes_rounds.py` |

Quarantine note (plan §4/§6.5): the legacy `plannerResponse` final branch
was attributed to antigravity in phase-3 discovery (evidence in its row
above) and moved into the antigravity extractor. The legacy
`assistant_response` branch remains unattributed — no host transcript
format with that row shape was found in-repo or in official/upstream
sources — and stays in `_last_assistant_unattributed` for targets without
a native extractor, with a test pinning the behaviour. Do not extend it;
removal or attribution needs its own decision.

Host-table cross-check (plan §6.4, read-only): the platform
cloud-connector shared host-hook table is asserted equal to this repo's
`host_hook_timeouts` table (`cloud-connector/tests/test_host_hook_table.py`)
and contains no transcript-path fields beyond the hook events listed
above; the windsurf sealing event there is
`post_cascade_response_with_transcript` (the plain variant remains only
in already-installed legacy configs, covered by the bridge dedup).

## Hermes plugin package

Installation registers the plugin entrypoint and provides `plugin.yaml`:

```bash
ledgermind-integrations install hermes --destination ~/.hermes/plugins
```

Registration uses the public Hermes hook surface. Hooks only capture observable
events, fail open on transport errors, and never perform model calls or
unbounded retry loops inside callbacks.

## Package boundary

The Integrations wheel must contain only the namespaced
`ledgermind_integrations` runtime, first-party adapter payloads, and the public
hook bridge. Build copies, test databases, `.pyc` files, private keys, and secret
environment files are excluded from release contents. The shared
`ledgermind-protocol` package provides `py.typed`, the RawRound schema,
canonical JSON, and conformance fixtures.
