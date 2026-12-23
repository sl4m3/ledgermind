# Verified Hermes hook contract

- **Verified:** 2026-08-03 in the source of the installed Hermes Agent; the rows marked with
  ¹ on 2026-12-23 in its published documentation only.
- **Installed source:** the Hermes Agent installation selected by the current runtime environment.

LedgerMind uses the public plugin registration surface from
`hermes_cli.plugins.PluginContext.register_hook(hook_name, callback)`.
Callbacks are invoked with keyword arguments and Hermes isolates callback
exceptions in `PluginManager.invoke_hook`.

## Hooks used

| Hook | Verified call site | Arguments used by LedgerMind |
|---|---|---|
| `pre_llm_call` | `agent/turn_context.py` | `session_id`, `task_id`, `turn_id`, `user_message`, `conversation_history`, `is_first_turn`, `model`, `platform`, `parent_session_id`, `sender_id` |
| `pre_tool_call` | `model_tools.py` / `hermes_cli.plugins.resolve_pre_tool_block` | `tool_name`, `args`, `task_id`, `session_id`, `tool_call_id`, `turn_id`, `api_request_id` |
| `post_tool_call` | `model_tools.py::_emit_post_tool_call_hook` | `tool_name`, `args`, `result`, `task_id`, `session_id`, `tool_call_id`, `turn_id`, `api_request_id`, `duration_ms`, `status`, `error_type`, `error_message` |
| `post_llm_call` | `agent/turn_finalizer.py` | `session_id`, `task_id`, `turn_id`, `user_message`, `assistant_response`, `conversation_history`, `model`, `platform` |
| `on_session_end` | Hermes lifecycle registry | `session_id`, `reason`; Hermes calls it after every turn, whether the turn was answered or not¹ |
| `on_session_finalize` | Hermes lifecycle registry¹ | `session_id`; the session is over |
| `on_interim_message` | documentation¹ | `session_id`, `turn_id`, `text`: what the agent said before it went on working |
| `on_steer_drained` | documentation¹ | `session_id`, `turn_id`, `platform`, `text`: what somebody said while the agent worked |
| `subagent_start` | documentation¹ | `child_session_id`: the words in that session are the parent agent's |

The last three are optional. A Hermes version that does not know one of them only logs a
warning. The adapter also asks the plugin context for `turn_origin()` and
`current_cron_execution()`, if it has them.

## What becomes a round

A round begins where the previous one ended and closes only with the agent's answer.

- **A turn without an answer goes on.** An interrupted turn waits in the spool, and the next
  turn of the session continues the same round, also in another process. When the session is
  finalized, or a day has passed, the round is sent as it is and ends with
  "Session completed".
- **The answer comes with its question.** The agent's last message before the person's words
  is the first event of the round.
- **Every word has its author.** Only the person's own words are user messages, including those
  said while the agent works. The report of a background process, the result of a delegated
  task, a scheduled prompt, a note of Hermes and a parent agent's instructions are kept as
  something the agent has received (`received_message`).
- **An older Hermes has fewer hooks.** What was said while the agent worked is then taken from
  the message list that `post_llm_call` hands over. If the session ends without an answer, no
  hook hands it over, and those words are missing.

## Safety and behavior constraints

- `pre_llm_call` may return `{"context": "..."}` or a string. LedgerMind returns
  only a short, minimal `ContextView` rendering and fails open on transport errors.
- `pre_tool_call` is observational for LedgerMind and returns `None`; it never
  blocks or rewrites tool execution.
- `post_tool_call` and `post_llm_call` are observational. They do not call a
  model and do not perform retry loops.
- Hermes sends plugin-hook diagnostics to its own logging path; LedgerMind does
  not log raw arguments, results, conversation payloads, or provider secrets.
- `conversation_history` is treated as a read-only sequence. The adapter keeps
  its own round state, in memory and in the spool until the round is queued, and produces
  one validated RawRound with `schema_version=2`.
