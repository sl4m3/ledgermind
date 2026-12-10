"""Native per-target transcript parsers for the lifecycle bridge.

Keep this matrix in sync with README.md ("Native transcript sources",
which carries the evidence URLs). Dispatch is strictly by target: no
format sniffing, no cross-parsing; ``[]`` means live-capture fallback.

Target          | Source                              | Full parser / extractor
----------------+-------------------------------------+--------------------------
codex           | rollout JSONL, Stop transcript_path | round_from_codex_transcript / codex branch (final_answer preferred)
claude-code     | Claude JSONL, transcript_path       | round_from_claude_transcript / claude branch
antigravity     | Stop transcriptPath, {role,content} | round_from_antigravity_transcript + merge_antigravity_round / antigravity branch (+ plannerResponse)
opencode        | no file (JS plugin, no path sent)   | — / quarantine
kilocode        | no file (JS plugin, no path sent)   | — / quarantine
openclaw        | no file (JS plugin, no path sent)   | — / quarantine
cursor          | transcript_path official, agent-   | round_from_cursor_transcript (messages only) + merge_antigravity_round / cursor branch ([REDACTED] excluded)
                | transcripts JSONL, no tool_result  |
                | tool_use blocks carry no id        | dropped; live hooks pair tools (messages-only)
copilot         | agentStop/Stop transcriptPath,     | round_from_copilot_transcript (replacement) / copilot branch
                | envelope JSONL (CLI + VS Code)     |
windsurf        | _with_transcript JSONL via         | round_from_windsurf_transcript (messages only) + merge_antigravity_round / windsurf branch (planner_response)
                | tool_info.transcript_path          |
                | status enum undocumented           | ignored beyond "done"; unknown steps dropped
kiro            | gen2 session JSONL / gen1 SQLite   | round_from_kiro_transcript resolver (gen3 deferred) / kiro branch
                | by session_id, no payload path     |
                | gen2 ToolResults without id        | defensive FIFO oldest-unclosed pairing (deviation
                |                                    | from strict id-only pairing; gen1 stays id-only)
factory-droid   | transcript_path official,          | round_from_factory_transcript (parentId active chain) / factory branch
                | parentId message tree              |
cline           | legacy api_conversation_history /  | round_from_cline_transcript resolver (SDK envelope verified by keys; / cline branch
                | SDK messages.json by session id    |  taskId resolution unproven live)
hermes          | own SQLite adapter (not bridge)     | adapters/hermes/state_db.py (unchanged)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from ..normalization import (
    normalize_arguments,
    normalize_status,
    sanitize_inline_binary,
    text_value,
)

logger = logging.getLogger(__name__)

# A single round can be large; a bounded tail still covers the whole current
# turn and keeps a long-lived transcript cheap to parse inside a hook budget.
TRANSCRIPT_TAIL_BYTES: int = 8 * 1024 * 1024
LAST_ASSISTANT_TAIL_BYTES: int = 262_144


def read_transcript_tail(path_value: object, *, tail_bytes: int) -> str:
    """Tail of *path_value* as text; '' for empty path / non-file / OSError.

    Splitting on '\\n' is the caller's job (see iter_transcript_records).
    """

    if not isinstance(path_value, str) or not path_value.strip():
        return ""
    try:
        path = Path(path_value).expanduser()
        if not path.is_file():
            return ""
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > tail_bytes:
                handle.seek(size - tail_bytes)
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def iter_transcript_records(raw: str) -> Iterator[Mapping[str, Any]]:
    """Yield mapping records from *raw*; empty/broken/non-mapping lines skipped.

    Split on '\\n' only: str.splitlines() also splits on U+2028/U+2029/U+0085,
    which occur inside valid JSON string content and would corrupt the record.
    """

    for line in raw.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            entry = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(entry, Mapping):
            yield entry


def _extract_part_text(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = [
            item.get("text", "")
            for item in value
            if isinstance(item, Mapping) and isinstance(item.get("text"), str)
        ]
        return "\n".join(part for part in parts if part).strip()
    return ""


def _transcript_content(entry: Mapping[str, Any]) -> object:
    message = entry.get("message")
    if isinstance(message, Mapping) and "content" in message:
        return message["content"]
    return entry.get("content")


def _transcript_message_text(content: object) -> str:
    """Text of a user/assistant record, ignoring tool_result-only records."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            block.get("text")
            for block in content
            if isinstance(block, Mapping)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        return "\n".join(part for part in parts if part).strip()
    return ""


def _transcript_tool_result_text(content: object) -> str:
    """Keep tool output as text so extraction sees the same shape as direct capture."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text")
            for block in content
            if isinstance(block, Mapping)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        return "\n".join(part for part in parts if part)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False, sort_keys=True)


def _transcript_tool_result_content(content: object) -> object:
    """Text-shaped results stay text; non-text blocks become json parts."""

    if not isinstance(content, list) or not content:
        return _transcript_tool_result_text(content)
    if all(isinstance(block, Mapping) and block.get("type") == "text" for block in content):
        return _transcript_tool_result_text(content)
    parts: list[dict[str, Any]] = []
    for block in content:
        if isinstance(block, Mapping) and block.get("type") == "text":
            parts.append({"type": "text", "text": text_value(block.get("text"))})
        elif isinstance(block, str):
            parts.append({"type": "text", "text": block})
        elif isinstance(block, Mapping):
            parts.append({"type": "json", "data": dict(block)})
        else:
            parts.append({"type": "json", "data": block})
    return parts


def _oldest_unclosed_tool_call_id(events: list[dict[str, Any]]) -> str:
    closed_ids = {
        str(event.get("tool_call_id")) for event in events if event.get("kind") == "tool_result"
    }
    for event in events:
        if event.get("kind") == "tool_call":
            call_id = text_value(event.get("tool_call_id"))
            if call_id and call_id not in closed_ids:
                return call_id
    return ""


def round_from_claude_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the current turn from a Claude Code JSONL transcript.

    The last user record with text starts the turn; tool_result-only user records
    are not prompts. A probe question delivered via UserPromptSubmit never enters
    the transcript, so it cannot leak into the round built from this source.
    """
    raw = read_transcript_tail(path_value, tail_bytes=TRANSCRIPT_TAIL_BYTES)
    if not raw:
        return []

    records: list[tuple[str, object]] = []
    for entry in iter_transcript_records(raw):
        entry_type = entry.get("type")
        if entry_type not in ("user", "assistant"):
            continue
        record_session = entry.get("sessionId")
        if (
            isinstance(record_session, str)
            and record_session.strip()
            and session_id
            and record_session.strip() != session_id
        ):
            continue
        records.append((entry_type, _transcript_content(entry)))

    start: int | None = None
    for index, (entry_type, content) in enumerate(records):
        if entry_type == "user" and _transcript_message_text(content):
            start = index
    if start is None:
        return []

    events: list[dict[str, Any]] = []
    final_index: int | None = None
    for record_index, (entry_type, content) in enumerate(records[start:]):
        blocks = content if isinstance(content, list) else [content]
        for block_index, block in enumerate(blocks):
            if isinstance(block, str):
                text = block.strip()
            elif isinstance(block, Mapping) and block.get("type") == "text":
                text = text_value(block.get("text"))
            elif isinstance(block, Mapping) and block.get("type") in (
                "thinking",
                "redacted_thinking",
            ):
                # Thinking is not an observable action or answer; never send
                # it as round evidence (the core also refuses it as completion).
                logger.warning("dropping %s block from transcript round", block.get("type"))
                continue
            elif (
                entry_type == "assistant"
                and isinstance(block, Mapping)
                and block.get("type") == "tool_use"
            ):
                call_id = text_value(block.get("id")) or f"transcript:{record_index}:{block_index}"
                events.append(
                    {
                        "kind": "tool_call",
                        "tool_call_id": call_id,
                        "tool_name": text_value(block.get("name")) or "unknown",
                        "arguments": normalize_arguments(
                            sanitize_inline_binary(block.get("input"))
                        ),
                    }
                )
                continue
            elif (
                entry_type == "user"
                and isinstance(block, Mapping)
                and block.get("type") == "tool_result"
            ):
                call_id = text_value(block.get("tool_use_id")) or _oldest_unclosed_tool_call_id(
                    events
                )
                if not call_id:
                    logger.warning(
                        "dropping transcript tool_result without tool_use_id "
                        "and no pending tool_call"
                    )
                    continue
                events.append(
                    {
                        "kind": "tool_result",
                        "tool_call_id": call_id,
                        "status": "error" if block.get("is_error") else "success",
                        "content": _transcript_tool_result_content(block.get("content")),
                    }
                )
                continue
            else:
                continue
            if text:
                events.append(
                    {
                        "kind": "message",
                        "role": "user" if entry_type == "user" else "assistant",
                        "content": text,
                    }
                )
                if entry_type == "assistant":
                    final_index = len(events) - 1

    if final_index is None:
        events.append(
            {
                "kind": "message",
                "role": "assistant",
                "content": text_value(fallback_answer) or "Session completed",
                "final": True,
            }
        )
    else:
        events[final_index]["final"] = True
    return events


# --- Codex rollout (response_item) parser (plan §5.1) -----------------------
#
# Canonical source is the durable `response_item` row; `event_msg` rows are
# display twins (user_message / agent_message) and are ignored entirely,
# otherwise every message would be duplicated.

# Textual contextual-inject filter for pre-`content_item_kinds` rollouts.
# Source (verified at implementation time): vendored claude-mem 16.0.4
# plugin/skills/owner-goals/scripts/export_owner_prompts.py:26
# CODEX_INJECTED_PREFIXES. Heuristic: startswith after strip only.
_CODEX_CONTEXTUAL_PREFIXES: tuple[str, ...] = (
    "# AGENTS.md",
    "<environment_context",
    "<user_instructions",
    "<permissions",
    "<INSTRUCTIONS",
    "<turn_aborted",
)

_CODEX_HANDLED_TYPES: frozenset[str] = frozenset(
    {
        "message",
        "function_call",
        "function_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "reasoning",
    }
)


def _codex_passthrough(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    passthrough = payload.get("internal_chat_message_metadata_passthrough")
    return passthrough if isinstance(passthrough, Mapping) else {}


def _codex_response_item_payload(entry: Mapping[str, Any]) -> Mapping[str, Any] | None:
    entry_type = entry.get("type")
    if entry_type == "response_item":
        payload = entry.get("payload")
        return payload if isinstance(payload, Mapping) else None
    if isinstance(entry_type, str) and entry_type in _CODEX_HANDLED_TYPES:
        # Defensive: a bare item without the response_item wrapper.
        return entry
    return None


def _codex_message_texts(payload: Mapping[str, Any], *, for_user: bool) -> list[str]:
    content = payload.get("content")
    if isinstance(content, list):
        blocks: list[object] = list(content)
    elif isinstance(content, str):
        blocks = [content]
    else:
        return []
    kinds_value = _codex_passthrough(payload).get("content_item_kinds")
    kinds: list[Any] | None = kinds_value if isinstance(kinds_value, list) else None
    texts: list[str] = []
    for index, block in enumerate(blocks):
        if isinstance(block, Mapping):
            block_type = block.get("type")
            raw_text = block.get("text")
        elif isinstance(block, str):
            block_type = "input_text" if for_user else "output_text"
            raw_text = block
        else:
            continue
        if not isinstance(raw_text, str):
            continue
        stripped = raw_text.strip()
        if not stripped:
            continue
        if for_user:
            if block_type not in ("input_text", "text"):
                continue
            if kinds is not None:
                kind = kinds[index] if index < len(kinds) else None
                if not (isinstance(kind, str) and kind.startswith("user.")):
                    continue
            elif stripped.startswith(_CODEX_CONTEXTUAL_PREFIXES):
                continue
        elif block_type not in ("output_text", "text"):
            continue
        texts.append(stripped)
    return texts


def _codex_tool_output_content(output: object) -> object:
    if isinstance(output, list):
        normalized: list[object] = []
        for item in output:
            if isinstance(item, Mapping) and isinstance(item.get("text"), str):
                normalized.append({"type": "text", "text": item["text"]})
            else:
                normalized.append(item)
        return _transcript_tool_result_content(normalized)
    return _transcript_tool_result_text(output)


def round_from_codex_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Codex rollout JSONL transcript.

    Only `response_item` rows are parsed; `event_msg` twins are ignored.
    The anchor is the last real user message after contextual-inject
    filtering, widened to the first record of the same `turn_id` group
    when the passthrough carries one. `session_id` is not matched against
    rows: the path itself is session-specific (plan §5.1.1).
    """

    del session_id  # path is session-specific; no stable row field to match
    raw = read_transcript_tail(path_value, tail_bytes=TRANSCRIPT_TAIL_BYTES)
    if not raw:
        return []
    records: list[Mapping[str, Any]] = []
    for entry in iter_transcript_records(raw):
        payload = _codex_response_item_payload(entry)
        if payload is not None:
            records.append(payload)

    real_user_indices = [
        index
        for index, payload in enumerate(records)
        if payload.get("type") == "message"
        and payload.get("role") == "user"
        and _codex_message_texts(payload, for_user=True)
    ]
    if not real_user_indices:
        return []
    last = max(real_user_indices)
    turn_id = text_value(_codex_passthrough(records[last]).get("turn_id"))
    if turn_id:
        start = min(
            index
            for index, payload in enumerate(records)
            if text_value(_codex_passthrough(payload).get("turn_id")) == turn_id
        )
    else:
        start = last

    events: list[dict[str, Any]] = []
    assistant_final_candidates: list[int] = []
    assistant_events: list[int] = []
    for offset, payload in enumerate(records[start:]):
        index = start + offset
        payload_type = payload.get("type")
        if payload_type == "message":
            role = payload.get("role")
            if role == "developer":
                logger.debug("dropping codex developer message from transcript round")
                continue
            if role == "user":
                texts = _codex_message_texts(payload, for_user=True)
                if texts:
                    events.append({"kind": "message", "role": "user", "content": "\n".join(texts)})
                continue
            if role == "assistant":
                texts = _codex_message_texts(payload, for_user=False)
                if not texts:
                    logger.debug("dropping codex assistant message without output_text")
                    continue
                events.append(
                    {
                        "kind": "message",
                        "role": "assistant",
                        "content": "\n".join(texts),
                    }
                )
                assistant_events.append(len(events) - 1)
                if payload.get("phase") == "final_answer":
                    assistant_final_candidates.append(len(events) - 1)
                continue
            logger.debug("dropping codex message with role %r from transcript round", role)
            continue
        if payload_type in ("function_call", "custom_tool_call"):
            call_id = text_value(payload.get("call_id")) or f"transcript:{index - start}"
            raw_arguments = (
                payload.get("arguments")
                if payload_type == "function_call"
                else payload.get("input")
            )
            events.append(
                {
                    "kind": "tool_call",
                    "tool_call_id": call_id,
                    "tool_name": text_value(payload.get("name")) or "unknown",
                    "arguments": normalize_arguments(sanitize_inline_binary(raw_arguments)),
                }
            )
            continue
        if payload_type in ("function_call_output", "custom_tool_call_output"):
            call_id = text_value(payload.get("call_id")) or _oldest_unclosed_tool_call_id(events)
            if not call_id:
                logger.warning(
                    "dropping codex tool output without call_id and no pending tool_call"
                )
                continue
            status = normalize_status(
                payload.get("status") if "status" in payload else None,
                error_signal=bool(payload.get("error")),
            )
            events.append(
                {
                    "kind": "tool_result",
                    "tool_call_id": call_id,
                    "status": status,
                    "content": _codex_tool_output_content(payload.get("output")),
                }
            )
            continue
        if payload_type == "reasoning":
            logger.warning("dropping codex reasoning from transcript round")
            continue
        logger.debug("dropping unknown codex response_item type %r", payload_type)

    if assistant_final_candidates:
        events[assistant_final_candidates[-1]]["final"] = True
    elif assistant_events:
        events[assistant_events[-1]]["final"] = True
    else:
        events.append(
            {
                "kind": "message",
                "role": "assistant",
                "content": text_value(fallback_answer) or "Session completed",
                "final": True,
            }
        )
    return events


def _last_assistant_codex(path_value: object) -> str:
    raw = read_transcript_tail(path_value, tail_bytes=LAST_ASSISTANT_TAIL_BYTES)
    if not raw:
        return ""
    candidates: list[tuple[bool, str]] = []
    for entry in iter_transcript_records(raw):
        payload = _codex_response_item_payload(entry)
        if payload is None:
            continue
        if payload.get("type") != "message" or payload.get("role") != "assistant":
            continue
        texts = _codex_message_texts(payload, for_user=False)
        if texts:
            candidates.append((payload.get("phase") == "final_answer", "\n".join(texts)))
    for is_final, text in reversed(candidates):
        if is_final:
            return text
    return candidates[-1][1] if candidates else ""


# --- Antigravity full round (plan §5.3) -------------------------------------
#
# Confirmed fixture shape only: {"role": ..., "content": ...} rows
# (defensively `text` as fallback, as the existing final extractor does).
# No tool rows are invented for this format.


def round_from_antigravity_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from an Antigravity `{role, content}` transcript."""

    del session_id  # path is session-specific; rows carry no session field
    raw = read_transcript_tail(path_value, tail_bytes=TRANSCRIPT_TAIL_BYTES)
    if not raw:
        return []
    messages: list[tuple[str, str]] = []
    for entry in iter_transcript_records(raw):
        role = entry.get("role")
        if role not in ("user", "assistant"):
            continue
        text = _extract_part_text(entry.get("content")) or _extract_part_text(entry.get("text"))
        messages.append((role, text))

    start: int | None = None
    for index, (role, text) in enumerate(messages):
        if role == "user" and text:
            start = index
    if start is None:
        return []

    events: list[dict[str, Any]] = []
    final_index: int | None = None
    for role, text in messages[start:]:
        if not text:
            continue
        events.append({"kind": "message", "role": role, "content": text})
        if role == "assistant":
            final_index = len(events) - 1
    if final_index is None:
        events.append(
            {
                "kind": "message",
                "role": "assistant",
                "content": text_value(fallback_answer) or "Session completed",
                "final": True,
            }
        )
    else:
        events[final_index]["final"] = True
    return events


def merge_antigravity_round(
    transcript_events: list[dict[str, Any]], live_events: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Transcript is truth for messages; live tool events survive before final.

    Live messages are dropped (they would duplicate the transcript user).
    Inputs are not mutated; returned events are copies.
    """

    tools = [
        dict(event)
        for event in live_events
        if isinstance(event, Mapping) and event.get("kind") in ("tool_call", "tool_result")
    ]
    copied = [dict(event) for event in transcript_events]
    if not tools:
        return copied
    if not copied:
        return tools
    return [*copied[:-1], *tools, *copied[-1:]]


def _finish_events(
    events: list[dict[str, Any]], final_index: int | None, fallback_answer: object
) -> list[dict[str, Any]]:
    if final_index is None:
        events.append(
            {
                "kind": "message",
                "role": "assistant",
                "content": text_value(fallback_answer) or "Session completed",
                "final": True,
            }
        )
    else:
        events[final_index]["final"] = True
    return events


# --- Windsurf (plan §4.1) -----------------------------------------------------
#
# Officially documented step rows ({status, type, ...}) in the JSONL written
# by post_cascade_response_with_transcript. Messages only: live
# pre/post_run_command and pre/post_write_code hooks already capture the tool
# pairs with real ids, and command_action/code_action steps carry no usable
# tool identity. Unknown step types are dropped, never invented.


def _windsurf_steps(path_value: object) -> list[Mapping[str, Any]]:
    raw = read_transcript_tail(path_value, tail_bytes=TRANSCRIPT_TAIL_BYTES)
    if not raw:
        return []
    return list(iter_transcript_records(raw))


def _windsurf_user_text(step: Mapping[str, Any]) -> str:
    return text_value(step.get("user_response"))


def round_from_windsurf_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Windsurf cascade transcript (messages only)."""

    del session_id  # path is session-specific (trajectory file)
    steps = _windsurf_steps(path_value)
    start: int | None = None
    for index, step in enumerate(steps):
        if step.get("type") == "user_input" and _windsurf_user_text(step):
            start = index
    if start is None:
        return []

    events: list[dict[str, Any]] = []
    final_index: int | None = None
    for step in steps[start:]:
        step_type = step.get("type")
        if step_type == "user_input":
            text = _windsurf_user_text(step)
            if text:
                events.append({"kind": "message", "role": "user", "content": text})
            continue
        if step_type == "planner_response":
            text = text_value(step.get("response"))
            if text:
                events.append({"kind": "message", "role": "assistant", "content": text})
                final_index = len(events) - 1
            continue
        logger.debug("dropping windsurf transcript step type %r", step_type)
    return _finish_events(events, final_index, fallback_answer)


def _windsurf_file_anchor_impl(path_value: object, session_id: str) -> str | None:
    steps = _windsurf_steps(path_value)
    for index in range(len(steps) - 1, -1, -1):
        step = steps[index]
        if step.get("type") == "user_input":
            text = _windsurf_user_text(step)
            if text:
                digest = hashlib.sha256(text.encode()).hexdigest()[:16]
                stamp = text_value(step.get("timestamp"))
                return f"windsurf:{session_id}::step{index}:{stamp}:{digest}"
    return None


def _last_assistant_windsurf(path_value: object) -> str:
    raw = read_transcript_tail(path_value, tail_bytes=LAST_ASSISTANT_TAIL_BYTES)
    if not raw:
        return ""
    for entry in reversed(list(iter_transcript_records(raw))):
        if entry.get("type") == "planner_response":
            text = text_value(entry.get("response"))
            if text:
                return text
    return ""


# --- Copilot (plan §4.2) ------------------------------------------------------
#
# One envelope format for CLI and VS Code hosts: {type, data, id, timestamp,
# parentId}. Replacement semantics: the parser emits full call/result pairs.


def _copilot_records(path_value: object, *, tail_bytes: int) -> list[Mapping[str, Any]]:
    raw = read_transcript_tail(path_value, tail_bytes=tail_bytes)
    if not raw:
        return []
    return list(iter_transcript_records(raw))


def _copilot_data(record: Mapping[str, Any]) -> Mapping[str, Any]:
    data = record.get("data")
    return data if isinstance(data, Mapping) else {}


def _copilot_user_text(record: Mapping[str, Any]) -> str:
    return _extract_part_text(_copilot_data(record).get("content"))


def _copilot_assistant_text(record: Mapping[str, Any]) -> str:
    data = _copilot_data(record)
    if record.get("type") != "assistant.message":
        return ""
    return _extract_part_text(data.get("content"))


def round_from_copilot_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Copilot envelope-JSONL transcript."""

    del session_id  # path is session-specific; anchor handled separately
    records = _copilot_records(path_value, tail_bytes=TRANSCRIPT_TAIL_BYTES)
    start: int | None = None
    for index, record in enumerate(records):
        if record.get("type") == "user.message" and _copilot_user_text(record):
            start = index
    if start is None:
        return []

    slice_records = records[start:]
    execution_call_ids = {
        text_value(_copilot_data(record).get("toolCallId"))
        for record in slice_records
        if record.get("type") == "tool.execution_start"
    }

    events: list[dict[str, Any]] = []
    final_index: int | None = None
    for record_index, record in enumerate(slice_records):
        record_type = record.get("type")
        data = _copilot_data(record)
        if record_type == "user.message":
            text = _copilot_user_text(record)
            if text:
                events.append({"kind": "message", "role": "user", "content": text})
            continue
        if record_type == "assistant.message":
            text = _copilot_assistant_text(record)
            if text:
                events.append({"kind": "message", "role": "assistant", "content": text})
                final_index = len(events) - 1
            requests = data.get("toolRequests")
            if isinstance(requests, list):
                for request_index, request in enumerate(requests):
                    if not isinstance(request, Mapping):
                        continue
                    call_id = text_value(request.get("toolCallId"))
                    if call_id and call_id in execution_call_ids:
                        continue  # execution_start is authoritative for this call
                    events.append(
                        {
                            "kind": "tool_call",
                            "tool_call_id": call_id or f"transcript:{record_index}:{request_index}",
                            "tool_name": text_value(request.get("name")) or "unknown",
                            "arguments": normalize_arguments(
                                sanitize_inline_binary(request.get("arguments"))
                            ),
                        }
                    )
            continue
        if record_type == "tool.execution_start":
            events.append(
                {
                    "kind": "tool_call",
                    "tool_call_id": text_value(data.get("toolCallId"))
                    or f"transcript:{record_index}",
                    "tool_name": text_value(data.get("toolName")) or "unknown",
                    "arguments": normalize_arguments(sanitize_inline_binary(data.get("arguments"))),
                }
            )
            continue
        if record_type == "tool.execution_complete":
            call_id = text_value(data.get("toolCallId")) or _oldest_unclosed_tool_call_id(events)
            if not call_id:
                logger.warning(
                    "dropping copilot tool result without toolCallId and no pending tool_call"
                )
                continue
            result = data.get("result")
            if isinstance(result, Mapping) and "content" in result:
                content: object = _transcript_tool_result_content(result.get("content"))
            elif result is not None:
                content = _transcript_tool_result_text(result)
            elif data.get("error") is not None:
                content = _transcript_tool_result_text(data.get("error"))
            else:
                content = ""
            status = normalize_status(
                data.get("status") if "status" in data else None,
                error_signal=data.get("success") is False or data.get("error") is not None,
            )
            events.append(
                {
                    "kind": "tool_result",
                    "tool_call_id": call_id,
                    "status": status,
                    "content": content,
                }
            )
            continue
        logger.debug("dropping copilot transcript record type %r", record_type)
    return _finish_events(events, final_index, fallback_answer)


def _copilot_file_anchor_impl(path_value: object, session_id: str) -> str | None:
    records = _copilot_records(path_value, tail_bytes=TRANSCRIPT_TAIL_BYTES)
    # The round slice starts at the last real user.message (same predicate
    # as round_from_copilot_transcript); only a turn_start at or after that
    # index belongs to the current turn. A turn_start from a previous turn
    # must not dedup a new round that has no turn_start of its own.
    start: int | None = None
    interaction_id = ""
    for index, record in enumerate(records):
        if record.get("type") == "user.message" and _copilot_user_text(record):
            start = index
            interaction_id = text_value(_copilot_data(record).get("interactionId"))
    if start is None:
        return None
    turn_id = ""
    for record in records[start:]:
        if record.get("type") == "assistant.turn_start":
            candidate = text_value(_copilot_data(record).get("turnId"))
            if candidate:
                turn_id = candidate
    if turn_id:
        return f"copilot:{session_id}:{turn_id}"
    if interaction_id:
        return f"copilot:{session_id}:{interaction_id}"
    return None


def _last_assistant_copilot(path_value: object) -> str:
    records = _copilot_records(path_value, tail_bytes=LAST_ASSISTANT_TAIL_BYTES)
    for record in reversed(records):
        text = _copilot_assistant_text(record)
        if text:
            return text
    return ""


# --- Cursor (plan §4.3) -------------------------------------------------------
#
# Messages only + live merge: the file carries no tool_result records (several
# independent sources agree), so tool_use blocks are dropped here; live
# Pre/PostToolUse hooks already captured the pairs with real ids.

_CURSOR_SERVICE_BLOCK = re.compile(
    r"<(timestamp|git_status|image_files|attached_files)>.*?</\1>", re.DOTALL
)
_CURSOR_USER_QUERY = re.compile(r"<user_query>(.*?)</user_query>", re.DOTALL)


def _cursor_user_text(content: object) -> str:
    text = _transcript_message_text(content)
    if not text:
        return ""
    queries = [q.strip() for q in _CURSOR_USER_QUERY.findall(text) if q.strip()]
    if queries:
        return "\n".join(queries)
    if "<user_query>" in text:
        return ""
    return _CURSOR_SERVICE_BLOCK.sub("", text).strip()


def _cursor_rows(raw: str) -> tuple[list[list[tuple[str, object]]], bool]:
    """Split records into turn segments; returns (segments, has_markers)."""

    segments: list[list[tuple[str, object]]] = [[]]
    has_markers = False
    for entry in iter_transcript_records(raw):
        if entry.get("type") == "turn_ended" and "role" not in entry:
            has_markers = True
            segments.append([])
            continue
        role = entry.get("role")
        if role not in ("user", "assistant"):
            continue
        message = entry.get("message")
        if not isinstance(message, Mapping):
            continue
        segments[-1].append((role, message.get("content")))
    segments = [segment for segment in segments if segment]
    return segments, has_markers


def _cursor_segment_events(
    segment: list[tuple[str, object]], fallback_answer: object
) -> list[dict[str, Any]]:
    start: int | None = None
    for index, (role, content) in enumerate(segment):
        if role == "user" and _cursor_user_text(content):
            start = index
    if start is None:
        return []

    events: list[dict[str, Any]] = []
    final_index: int | None = None
    for role, content in segment[start:]:
        if role == "user":
            text = _cursor_user_text(content)
            if text:
                events.append({"kind": "message", "role": "user", "content": text})
            continue
        blocks = content if isinstance(content, list) else [content]
        for block in blocks:
            if isinstance(block, str):
                text = block.strip()
                if text and text != "[REDACTED]":
                    events.append({"kind": "message", "role": "assistant", "content": text})
                    final_index = len(events) - 1
                continue
            if not isinstance(block, Mapping):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text = text_value(block.get("text"))
                if not text:
                    continue
                if text == "[REDACTED]":
                    logger.warning(
                        "dropping [REDACTED] cursor assistant block from transcript round"
                    )
                    continue
                events.append({"kind": "message", "role": "assistant", "content": text})
                final_index = len(events) - 1
            elif block_type == "tool_use":
                logger.debug("dropping cursor tool_use block (messages-only transcript)")
            else:
                logger.debug("dropping cursor transcript block type %r", block_type)
    return _finish_events(events, final_index, fallback_answer)


def round_from_cursor_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Cursor agent-transcript file (messages only)."""

    del session_id  # path is session-specific
    raw = read_transcript_tail(path_value, tail_bytes=TRANSCRIPT_TAIL_BYTES)
    if not raw:
        return []
    segments, has_markers = _cursor_rows(raw)
    if not segments:
        return []
    anchor_segment = segments[-1]
    events = _cursor_segment_events(anchor_segment, fallback_answer)
    if events:
        return events
    if has_markers:
        return []
    # No markers at all: _cursor_segment_events already searched the only
    # segment; an empty result means there is no real user message.
    return []


def _last_assistant_cursor(path_value: object) -> str:
    raw = read_transcript_tail(path_value, tail_bytes=LAST_ASSISTANT_TAIL_BYTES)
    if not raw:
        return ""
    for entry in reversed(list(iter_transcript_records(raw))):
        if entry.get("role") != "assistant":
            continue
        message = entry.get("message")
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        blocks = content if isinstance(content, list) else [content]
        for block in reversed(blocks):
            if isinstance(block, Mapping) and block.get("type") == "text":
                text = text_value(block.get("text"))
                if text and text != "[REDACTED]":
                    return text
            elif isinstance(block, str):
                text = block.strip()
                if text and text != "[REDACTED]":
                    return text
    return ""


# --- Factory Droid (plan §4.4) ------------------------------------------------
#
# Message records form a tree by parentId; abandoned branches stay in the
# file. The active chain is walked back from the last record in file order.


def _factory_messages(path_value: object, *, tail_bytes: int) -> list[Mapping[str, Any]]:
    raw = read_transcript_tail(path_value, tail_bytes=tail_bytes)
    if not raw:
        return []
    return [entry for entry in iter_transcript_records(raw) if entry.get("type") == "message"]


def _factory_message(entry: Mapping[str, Any]) -> Mapping[str, Any]:
    message = entry.get("message")
    return message if isinstance(message, Mapping) else {}


def _factory_chain(records: list[Mapping[str, Any]]) -> list[Mapping[str, Any]] | None:
    """Active parentId chain in chronological order; None when the chain is broken."""

    if not records:
        return None
    by_id = {text_value(entry.get("id")): entry for entry in records if text_value(entry.get("id"))}
    chain: list[Mapping[str, Any]] = []
    seen: set[str] = set()
    current: Mapping[str, Any] | None = records[-1]
    while current is not None:
        chain.append(current)
        parent_id = text_value(current.get("parentId"))
        if not parent_id:
            break
        if parent_id in seen or parent_id not in by_id:
            return None
        seen.add(parent_id)
        current = by_id[parent_id]
    chain.reverse()
    return chain


def _factory_is_real_user(entry: Mapping[str, Any]) -> bool:
    message = _factory_message(entry)
    if message.get("role") != "user":
        return False
    return bool(_transcript_message_text(message.get("content")))


def _factory_tool_result_content(content: object) -> object:
    if isinstance(content, Mapping) and isinstance(content.get("text"), str):
        return content["text"]
    return _transcript_tool_result_content(content)


def _factory_events(
    records: list[Mapping[str, Any]], fallback_answer: object
) -> list[dict[str, Any]]:
    start: int | None = None
    for index, entry in enumerate(records):
        if _factory_is_real_user(entry):
            start = index
    if start is None:
        return []

    events: list[dict[str, Any]] = []
    final_index: int | None = None
    for entry in records[start:]:
        message = _factory_message(entry)
        role = message.get("role")
        content = message.get("content")
        blocks = content if isinstance(content, list) else [content]
        for block in blocks:
            if isinstance(block, str):
                text = block.strip()
                if text and role in ("user", "assistant"):
                    events.append({"kind": "message", "role": role, "content": text})
                    if role == "assistant":
                        final_index = len(events) - 1
                continue
            if not isinstance(block, Mapping):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text = text_value(block.get("text"))
                if text and role in ("user", "assistant"):
                    events.append({"kind": "message", "role": role, "content": text})
                    if role == "assistant":
                        final_index = len(events) - 1
            elif block_type in ("thinking", "reasoning", "thought"):
                logger.warning("dropping %s block from factory transcript round", block_type)
            elif block_type == "tool_use":
                events.append(
                    {
                        "kind": "tool_call",
                        "tool_call_id": text_value(block.get("id")) or f"transcript:{len(events)}",
                        "tool_name": text_value(block.get("name")) or "unknown",
                        "arguments": normalize_arguments(
                            sanitize_inline_binary(block.get("input"))
                        ),
                    }
                )
            elif block_type == "tool_result":
                call_id = text_value(block.get("tool_use_id")) or _oldest_unclosed_tool_call_id(
                    events
                )
                if not call_id:
                    logger.warning(
                        "dropping factory tool_result without tool_use_id and no pending tool_call"
                    )
                    continue
                events.append(
                    {
                        "kind": "tool_result",
                        "tool_call_id": call_id,
                        "status": normalize_status(
                            block.get("status") if "status" in block else None,
                            error_signal=bool(block.get("is_error")),
                        ),
                        "content": _factory_tool_result_content(block.get("content")),
                    }
                )
            else:
                logger.debug("dropping factory transcript block type %r", block_type)
    return _finish_events(events, final_index, fallback_answer)


def round_from_factory_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Factory Droid transcript's active chain."""

    del session_id  # path is session-specific; abandoned branches are excluded by the chain
    records = _factory_messages(path_value, tail_bytes=TRANSCRIPT_TAIL_BYTES)
    if not records:
        return []
    chain = _factory_chain(records)
    return _factory_events(chain if chain is not None else records, fallback_answer)


def _last_assistant_factory(path_value: object) -> str:
    records = _factory_messages(path_value, tail_bytes=LAST_ASSISTANT_TAIL_BYTES)
    if not records:
        return ""
    chain = _factory_chain(records)
    ordered = list(reversed(chain)) if chain is not None else list(reversed(records))
    for entry in ordered:
        message = _factory_message(entry)
        if message.get("role") == "assistant":
            text = _transcript_message_text(message.get("content"))
            if text:
                return text
    return ""


# --- Kiro (plan §4.5) ---------------------------------------------------------
#
# No transcript path in the hook payload: resolve by session_id. Gen2 is a
# per-session JSONL envelope file; gen1 is one SQLite row. Gen3 (IDE) is
# deferred. Block extraction is defensive against the public-reader shapes.


def _kiro_gen2_path(session_id: str, path_value: object) -> Path | None:
    candidates: list[Path] = []
    if isinstance(path_value, str) and path_value.strip():
        candidates.append(Path(path_value).expanduser())
    kiro_home = os.environ.get("KIRO_HOME", "").strip()
    if kiro_home:
        candidates.append(Path(kiro_home).expanduser() / "sessions" / "cli" / f"{session_id}.jsonl")
    candidates.append(Path.home() / ".kiro" / "sessions" / "cli" / f"{session_id}.jsonl")
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _kiro_gen1_history(session_id: str) -> list[Mapping[str, Any]] | None:
    databases: list[Path] = []
    data_dir = os.environ.get("KIRO_DATA_DIR", "").strip()
    if data_dir:
        databases.append(Path(data_dir).expanduser() / "data.sqlite3")
    databases.append(Path.home() / ".local" / "share" / "kiro-cli" / "data.sqlite3")
    databases.append(Path.home() / "Library" / "Application Support" / "kiro-cli" / "data.sqlite3")
    databases.append(Path.home() / ".kiro" / "data.sqlite3")
    for database in databases:
        try:
            if not database.is_file():
                continue
            connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
            try:
                row = connection.execute(
                    "SELECT value FROM conversations_v2 WHERE conversation_id = ?",
                    (session_id,),
                ).fetchone()
            finally:
                connection.close()
        except (OSError, sqlite3.Error):
            continue
        if row is None:
            continue
        try:
            value = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        except ValueError:
            continue
        if isinstance(value, Mapping) and isinstance(value.get("history"), list):
            return [item for item in value["history"] if isinstance(item, Mapping)]
        return None
    return None


def _kiro_block_text(block: Mapping[str, Any]) -> str:
    direct = block.get("data")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    return _extract_part_text(direct) or _extract_part_text(block.get("text"))


def _kiro_block_kind(block: Mapping[str, Any]) -> str:
    return text_value(block.get("kind")) or text_value(block.get("type"))


def _kiro_tool_use_fields(
    block: Mapping[str, Any],
) -> tuple[str, str, object]:
    nested = block.get("data") if isinstance(block.get("data"), Mapping) else {}
    assert isinstance(nested, Mapping)
    call_id = (
        text_value(block.get("toolUseId"))
        or text_value(block.get("id"))
        or text_value(nested.get("toolUseId"))
        or text_value(nested.get("id"))
    )
    name = text_value(block.get("name")) or text_value(nested.get("name")) or "unknown"
    arguments: object = None
    for source in (block, nested):
        for key in ("input", "arguments"):
            if source.get(key) is not None:
                arguments = source.get(key)
                break
        if arguments is not None:
            break
    return call_id, name, arguments


def _kiro_gen2_events(
    records: list[Mapping[str, Any]], fallback_answer: object
) -> list[dict[str, Any]]:
    def prompt_text(record: Mapping[str, Any]) -> str:
        data = record.get("data") if isinstance(record.get("data"), Mapping) else {}
        assert isinstance(data, Mapping)
        content = data.get("content")
        if isinstance(content, str):
            return content.strip()
        if not isinstance(content, list):
            return ""
        parts = [
            _kiro_block_text(block)
            for block in content
            if isinstance(block, Mapping) and _kiro_block_kind(block) == "text"
        ]
        return "\n".join(part for part in parts if part).strip()

    start: int | None = None
    for index, record in enumerate(records):
        if record.get("kind") == "Prompt" and prompt_text(record):
            start = index
    if start is None:
        return []

    events: list[dict[str, Any]] = []
    final_index: int | None = None
    # (message_id, event_index) of the open AssistantMessage group; only
    # consecutive envelopes with the same id are glued into one message.
    open_group: tuple[str, int] | None = None
    previous_was_assistant = False
    for offset, record in enumerate(records[start:]):
        index = start + offset
        kind = record.get("kind")
        data = record.get("data") if isinstance(record.get("data"), Mapping) else {}
        assert isinstance(data, Mapping)
        content = data.get("content")
        blocks = content if isinstance(content, list) else []
        if kind == "Prompt":
            text = prompt_text(record)
            if text:
                events.append({"kind": "message", "role": "user", "content": text})
            open_group = None
            previous_was_assistant = False
            continue
        if kind == "AssistantMessage":
            message_id = text_value(data.get("message_id"))
            group_index: int | None = None
            if (
                previous_was_assistant
                and open_group is not None
                and message_id
                and message_id == open_group[0]
            ):
                group_index = open_group[1]
            texts: list[str] = []
            calls: list[dict[str, Any]] = []
            for block_index, block in enumerate(blocks):
                if not isinstance(block, Mapping):
                    continue
                block_kind = _kiro_block_kind(block)
                if block_kind == "text":
                    text = _kiro_block_text(block)
                    if text:
                        texts.append(text)
                elif block_kind == "toolUse":
                    call_id, name, arguments = _kiro_tool_use_fields(block)
                    calls.append(
                        {
                            "kind": "tool_call",
                            "tool_call_id": call_id or f"transcript:{index}:{block_index}",
                            "tool_name": name,
                            "arguments": normalize_arguments(sanitize_inline_binary(arguments)),
                        }
                    )
                elif block_kind in ("thinking", "reasoning", "thought"):
                    logger.warning("dropping %s block from kiro transcript round", block_kind)
                else:
                    logger.debug("dropping kiro transcript block kind %r", block_kind)
            if texts:
                joined = "".join(texts)
                if group_index is None:
                    events.append({"kind": "message", "role": "assistant", "content": joined})
                    group_index = len(events) - 1
                else:
                    existing = events[group_index].get("content")
                    events[group_index]["content"] = (
                        existing if isinstance(existing, str) else ""
                    ) + joined
                final_index = group_index
                open_group = (message_id, group_index)
            elif group_index is not None:
                open_group = (message_id, group_index)
            else:
                open_group = None
            events.extend(calls)
            previous_was_assistant = True
            continue
        if kind == "ToolResults":
            open_group = None
            previous_was_assistant = False
            elements: list[object] = []
            for key in ("results", "tool_results", "content"):
                candidate = data.get(key)
                if isinstance(candidate, list):
                    elements = candidate
                    break
            for element in elements:
                if not isinstance(element, Mapping):
                    continue
                call_id = (
                    text_value(element.get("toolUseId"))
                    or text_value(element.get("tool_use_id"))
                    or text_value(element.get("id"))
                    or _oldest_unclosed_tool_call_id(events)
                )
                if not call_id:
                    logger.warning("dropping kiro tool result without id and no pending tool_call")
                    continue
                result_content: object = element.get("content")
                if result_content is None:
                    result_content = element.get("result")
                events.append(
                    {
                        "kind": "tool_result",
                        "tool_call_id": call_id,
                        "status": normalize_status(
                            element.get("status") if "status" in element else None,
                            error_signal=bool(element.get("is_error"))
                            or element.get("success") is False
                            or element.get("error") is not None,
                        ),
                        "content": _transcript_tool_result_content(result_content),
                    }
                )
            continue
        open_group = None
        previous_was_assistant = False
        logger.debug("dropping kiro transcript envelope kind %r", kind)

    for event in events:
        if event.get("kind") == "message" and isinstance(event.get("content"), str):
            event["content"] = event["content"].strip()
    events = [event for event in events if event.get("kind") != "message" or event.get("content")]
    if final_index is not None:
        # Recompute final after dropping empties / stripping.
        final_index = max(
            (
                i
                for i, event in enumerate(events)
                if event.get("kind") == "message" and event.get("role") == "assistant"
            ),
            default=None,
        )
    return _finish_events(events, final_index, fallback_answer)


def _kiro_element_user(element: Mapping[str, Any]) -> Mapping[str, Any]:
    user = element.get("user")
    return user if isinstance(user, Mapping) else {}


def _kiro_element_content(element: Mapping[str, Any], side: str) -> Mapping[str, Any]:
    part = element.get(side)
    if isinstance(part, Mapping):
        content = part.get("content")
        if isinstance(content, Mapping):
            return content
    return {}


def _kiro_gen1_prompt_text(element: Mapping[str, Any]) -> str:
    content = _kiro_element_content(element, "user")
    prompt = content.get("Prompt")
    if isinstance(prompt, Mapping):
        return text_value(prompt.get("prompt"))
    if isinstance(prompt, str):
        return prompt.strip()
    return ""


def _kiro_gen1_events(
    history: list[Mapping[str, Any]], fallback_answer: object
) -> list[dict[str, Any]]:
    anchor_index: int | None = None
    for index, element in enumerate(history):
        if _kiro_gen1_prompt_text(element):
            anchor_index = index
    if anchor_index is None:
        return []

    events: list[dict[str, Any]] = []
    final_index: int | None = None
    for offset, element in enumerate(history[anchor_index:]):
        index = anchor_index + offset
        user_content = _kiro_element_content(element, "user")
        if offset == 0:
            text = _kiro_gen1_prompt_text(element)
            if text:
                events.append({"kind": "message", "role": "user", "content": text})
        else:
            results = user_content.get("ToolUseResults")
            if isinstance(results, Mapping):
                entries = results.get("tool_use_results")
                if isinstance(entries, list):
                    emitted_ids = {
                        str(event.get("tool_call_id"))
                        for event in events
                        if event.get("kind") == "tool_call"
                    }
                    for entry in entries:
                        if not isinstance(entry, Mapping):
                            continue
                        call_id = text_value(entry.get("tool_use_id"))
                        if not call_id or call_id not in emitted_ids:
                            logger.debug(
                                "dropping kiro gen1 tool result without a matching call in the slice"
                            )
                            continue
                        parts: list[object] = []
                        raw_content = entry.get("content")
                        raw_blocks = raw_content if isinstance(raw_content, list) else [raw_content]
                        for raw_block in raw_blocks:
                            if isinstance(raw_block, Mapping) and "Text" in raw_block:
                                parts.append(
                                    {"type": "text", "text": text_value(raw_block.get("Text"))}
                                )
                            elif isinstance(raw_block, Mapping) and "Json" in raw_block:
                                parts.append({"type": "json", "data": raw_block.get("Json")})
                            elif isinstance(raw_block, str):
                                parts.append({"type": "text", "text": raw_block})
                        events.append(
                            {
                                "kind": "tool_result",
                                "tool_call_id": call_id,
                                "status": normalize_status(entry.get("status")),
                                "content": _transcript_tool_result_content(parts),
                            }
                        )
        assistant_content = _kiro_element_content(element, "assistant")
        response = assistant_content.get("Response")
        if isinstance(response, Mapping):
            text = _extract_part_text(response.get("content")) or text_value(
                response.get("content")
            )
            if text:
                events.append({"kind": "message", "role": "assistant", "content": text})
                final_index = len(events) - 1
        tool_use = assistant_content.get("ToolUse")
        if isinstance(tool_use, Mapping):
            text = _extract_part_text(tool_use.get("content"))
            if text:
                events.append({"kind": "message", "role": "assistant", "content": text})
                final_index = len(events) - 1
            uses = tool_use.get("tool_uses")
            if isinstance(uses, list):
                for use_index, use in enumerate(uses):
                    if not isinstance(use, Mapping):
                        continue
                    events.append(
                        {
                            "kind": "tool_call",
                            "tool_call_id": text_value(use.get("id"))
                            or f"transcript:{index}:{use_index}",
                            "tool_name": text_value(use.get("name")) or "unknown",
                            "arguments": normalize_arguments(
                                sanitize_inline_binary(use.get("args"))
                            ),
                        }
                    )
    return _finish_events(events, final_index, fallback_answer)


def round_from_kiro_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from Kiro gen2 JSONL or gen1 SQLite by session_id."""

    if not session_id:
        return []
    gen2_path = _kiro_gen2_path(session_id, path_value)
    if gen2_path is not None:
        raw = read_transcript_tail(str(gen2_path), tail_bytes=TRANSCRIPT_TAIL_BYTES)
        records = list(iter_transcript_records(raw))
        events = _kiro_gen2_events(records, fallback_answer)
        if events:
            return events
    history = _kiro_gen1_history(session_id)
    if history is not None:
        return _kiro_gen1_events(history, fallback_answer)
    return []


def _last_assistant_kiro(path_value: object, session_id: str) -> str:
    if not session_id:
        return ""
    gen2_path = _kiro_gen2_path(session_id, path_value)
    if gen2_path is not None:
        raw = read_transcript_tail(str(gen2_path), tail_bytes=LAST_ASSISTANT_TAIL_BYTES)
        records = list(iter_transcript_records(raw))
        events = _kiro_gen2_events(records, "")
        for event in reversed(events):
            if (
                event.get("kind") == "message"
                and event.get("role") == "assistant"
                and not event.get("final") is False
            ):
                text = text_value(event.get("content"))
                # Skip the synthetic fallback final added when no assistant
                # text exists in the tail.
                if text and text != "Session completed":
                    return text
        # Fall through to gen1 only when gen2 had no assistant text at all.
        if any(
            event.get("kind") == "message" and event.get("role") == "assistant" for event in events
        ):
            return ""
    history = _kiro_gen1_history(session_id)
    if history is not None:
        for element in reversed(history):
            response = _kiro_element_content(element, "assistant").get("Response")
            if isinstance(response, Mapping):
                text = _extract_part_text(response.get("content")) or text_value(
                    response.get("content")
                )
                if text:
                    return text
    return ""


# --- Cline (plan §4.6) --------------------------------------------------------
#
# Legacy api_conversation_history.json is an Anthropic MessageParam array.
# The current SDK generation stores an envelope {messages: [...]} with the
# same block shapes (verified locally by key structure only); both map
# through the same conversion. Legacy XML tool calls in text are not parsed.

CLINE_TRANSCRIPT_MAX_BYTES: int = 32 * 1024 * 1024
_CLINE_ENVIRONMENT_DETAILS = re.compile(
    r"<environment_details>.*?</environment_details>", re.DOTALL
)


def _cline_candidate_paths(session_id: str, path_value: object) -> list[Path]:
    candidates: list[Path] = []
    if isinstance(path_value, str) and path_value.strip():
        candidates.append(Path(path_value).expanduser())
    cline_home = os.environ.get("CLINE_HOME", "").strip()
    bases: list[Path] = []
    if cline_home:
        bases.append(Path(cline_home).expanduser())
    bases.append(Path.home() / ".cline")
    for base in bases:
        candidates.append(base / "data" / "tasks" / session_id / "api_conversation_history.json")
    if sys.platform.startswith("linux"):
        candidates.append(
            Path.home()
            / ".config"
            / "Code"
            / "User"
            / "globalStorage"
            / "saoudrizwan.claude-dev"
            / "tasks"
            / session_id
            / "api_conversation_history.json"
        )
    elif sys.platform == "darwin":
        candidates.append(
            Path.home()
            / "Library"
            / "Application Support"
            / "Code"
            / "User"
            / "globalStorage"
            / "saoudrizwan.claude-dev"
            / "tasks"
            / session_id
            / "api_conversation_history.json"
        )
    elif sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            candidates.append(
                Path(appdata)
                / "Code"
                / "User"
                / "globalStorage"
                / "saoudrizwan.claude-dev"
                / "tasks"
                / session_id
                / "api_conversation_history.json"
            )
    for base in bases:
        candidates.append(base / "data" / "sessions" / session_id / f"{session_id}.messages.json")
    return candidates


def _cline_records(session_id: str, path_value: object) -> list[Mapping[str, Any]] | None:
    if not session_id and not (isinstance(path_value, str) and path_value.strip()):
        return None
    for candidate in _cline_candidate_paths(session_id, path_value):
        try:
            if not candidate.is_file():
                continue
            size = candidate.stat().st_size
        except OSError:
            continue
        if size > CLINE_TRANSCRIPT_MAX_BYTES:
            logger.warning("dropping oversize cline transcript (%d bytes) from round", size)
            return None
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(data, list):
            return [item for item in data if isinstance(item, Mapping)]
        if isinstance(data, Mapping) and isinstance(data.get("messages"), list):
            # SDK envelope: owned by its sessionId. A missing/empty sessionId,
            # a foreign sessionId, or malformed message rows mean "not this
            # session's transcript", never a partial/foreign round.
            envelope_session_id = data.get("sessionId")
            if not isinstance(envelope_session_id, str) or not envelope_session_id.strip():
                return None
            if session_id and envelope_session_id != session_id:
                return None
            messages = data["messages"]
            if not all(
                isinstance(item, Mapping) and "role" in item and "content" in item
                for item in messages
            ):
                return None
            return [item for item in messages if isinstance(item, Mapping)]
        return None
    return None


def _cline_user_text(content: object) -> str:
    if isinstance(content, str):
        return _CLINE_ENVIRONMENT_DETAILS.sub("", content).strip()
    if isinstance(content, list):
        parts = [
            _CLINE_ENVIRONMENT_DETAILS.sub("", block["text"]).strip()
            for block in content
            if isinstance(block, Mapping)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        return "\n".join(part for part in parts if part).strip()
    return ""


def _cline_record_text(record: Mapping[str, Any]) -> str:
    role = record.get("role")
    if role == "user":
        return _cline_user_text(record.get("content"))
    if role == "assistant":
        return _transcript_message_text(record.get("content"))
    return ""


def _cline_events(
    records: list[Mapping[str, Any]], fallback_answer: object
) -> list[dict[str, Any]]:
    start: int | None = None
    for index, record in enumerate(records):
        if record.get("role") == "user" and _cline_record_text(record):
            start = index
    if start is None:
        return []

    events: list[dict[str, Any]] = []
    final_index: int | None = None
    for record_index, record in enumerate(records[start:], start=start):
        role = record.get("role")
        content = record.get("content")
        blocks = content if isinstance(content, list) else [content]
        for block_index, block in enumerate(blocks):
            if isinstance(block, str):
                text = (
                    _CLINE_ENVIRONMENT_DETAILS.sub("", block).strip()
                    if role == "user"
                    else block.strip()
                )
                if text and role in ("user", "assistant"):
                    events.append({"kind": "message", "role": role, "content": text})
                    if role == "assistant":
                        final_index = len(events) - 1
                continue
            if not isinstance(block, Mapping):
                continue
            block_type = block.get("type")
            if block_type == "text":
                raw_text = block.get("text")
                if not isinstance(raw_text, str):
                    continue
                text = (
                    _CLINE_ENVIRONMENT_DETAILS.sub("", raw_text).strip()
                    if role == "user"
                    else raw_text.strip()
                )
                if text and role in ("user", "assistant"):
                    events.append({"kind": "message", "role": role, "content": text})
                    if role == "assistant":
                        final_index = len(events) - 1
            elif block_type == "tool_use":
                events.append(
                    {
                        "kind": "tool_call",
                        "tool_call_id": text_value(block.get("id"))
                        or f"transcript:{record_index}:{block_index}",
                        "tool_name": text_value(block.get("name")) or "unknown",
                        "arguments": normalize_arguments(
                            sanitize_inline_binary(block.get("input"))
                        ),
                    }
                )
            elif block_type == "tool_result":
                call_id = text_value(block.get("tool_use_id")) or _oldest_unclosed_tool_call_id(
                    events
                )
                if not call_id:
                    logger.warning(
                        "dropping cline tool_result without tool_use_id and no pending tool_call"
                    )
                    continue
                events.append(
                    {
                        "kind": "tool_result",
                        "tool_call_id": call_id,
                        "status": normalize_status(
                            block.get("status") if "status" in block else None,
                            error_signal=bool(block.get("is_error")),
                        ),
                        "content": _transcript_tool_result_content(block.get("content")),
                    }
                )
            elif block_type in ("thinking", "image"):
                logger.debug("dropping cline %s block from transcript round", block_type)
            else:
                logger.debug("dropping cline transcript block type %r", block_type)
    return _finish_events(events, final_index, fallback_answer)


def round_from_cline_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Cline conversation-history file by taskId."""

    records = _cline_records(session_id, path_value)
    if not records:
        return []
    return _cline_events(records, fallback_answer)


def _last_assistant_cline(path_value: object, session_id: str) -> str:
    records = _cline_records(session_id, path_value)
    if not records:
        return ""
    for record in reversed(records):
        if record.get("role") == "assistant":
            text = _transcript_message_text(record.get("content"))
            if text:
                return text
    return ""


def _last_assistant_unattributed(path_value: object) -> str:
    # Quarantine: unattributed legacy branch, no fixture; do not extend.
    # The plannerResponse branch was attributed to antigravity in phase C
    # discovery (see README matrix) and moved to its extractor; the
    # assistant_response branch has no documented host attribution and
    # stays here until a fixture attributes it or removal is decided.
    raw = read_transcript_tail(path_value, tail_bytes=LAST_ASSISTANT_TAIL_BYTES)
    if not raw:
        return ""
    for entry in reversed(list(iter_transcript_records(raw))):
        assistant_response = _extract_part_text(entry.get("assistant_response"))
        if assistant_response:
            return assistant_response
    return ""


def _last_assistant_claude(path_value: object) -> str:
    raw = read_transcript_tail(path_value, tail_bytes=LAST_ASSISTANT_TAIL_BYTES)
    if not raw:
        return ""
    for entry in reversed(list(iter_transcript_records(raw))):
        message = entry.get("message")
        if isinstance(message, Mapping) and message.get("role") == "assistant":
            text = _extract_part_text(message.get("content")) or _extract_part_text(
                message.get("text")
            )
            if text:
                return text
    return ""


def _last_assistant_antigravity(path_value: object) -> str:
    raw = read_transcript_tail(path_value, tail_bytes=LAST_ASSISTANT_TAIL_BYTES)
    if not raw:
        return ""
    for entry in reversed(list(iter_transcript_records(raw))):
        if entry.get("role") == "assistant":
            text = _extract_part_text(entry.get("content")) or _extract_part_text(entry.get("text"))
            if text:
                return text
        # Attributed in phase C discovery: agy transcript PLANNER_RESPONSE
        # records carry plannerResponse.modifiedResponse/.response
        # (evidence in README "Native transcript sources").
        planner = entry.get("plannerResponse")
        if isinstance(planner, Mapping):
            for key in ("modifiedResponse", "response"):
                text = _extract_part_text(planner.get(key))
                if text:
                    return text
    return ""


def transcript_path_from_payload(target: str, payload: Mapping[str, Any]) -> str:
    """Resolve the transcript path from a hook payload (plan §3.C)."""

    top = payload.get("transcript_path") or payload.get("transcriptPath")
    if isinstance(top, str) and top.strip():
        return top
    if target == "windsurf":
        tool_info = payload.get("tool_info")
        if isinstance(tool_info, Mapping):
            nested = tool_info.get("transcript_path") or tool_info.get("transcriptPath")
            if isinstance(nested, str) and nested.strip():
                return nested
    return ""


def _event_text(event: Mapping[str, Any]) -> str:
    content = event.get("content")
    if isinstance(content, str):
        return content.strip()
    return _extract_part_text(content)


def native_transcript_anchor(
    target: str,
    path_value: object,
    session_id: str,
    payload: Mapping[str, Any],
    events: list[dict[str, Any]] | None = None,
) -> str | None:
    """Stable identity of the turn a native transcript seals (plan §3.B).

    Returns None when no per-target anchor is available; the bridge then
    falls back to a hash of the canonical event sequence. Never raises.
    """

    try:
        if target == "windsurf":
            tool_info = payload.get("tool_info")
            tool_info_map = tool_info if isinstance(tool_info, Mapping) else {}
            execution_id = text_value(payload.get("execution_id")) or text_value(
                tool_info_map.get("execution_id")
            )
            if execution_id:
                trajectory_id = text_value(payload.get("trajectory_id")) or text_value(
                    tool_info_map.get("trajectory_id")
                )
                return f"windsurf:{session_id}:{trajectory_id}:{execution_id}"
            return _windsurf_file_anchor(path_value, session_id)
        if target == "copilot":
            return _copilot_file_anchor(path_value, session_id)
        if target == "cline" and events:
            last_user = ""
            final_text = ""
            for event in events:
                if not isinstance(event, Mapping) or event.get("kind") != "message":
                    continue
                if event.get("role") == "user":
                    text = _event_text(event)
                    if text:
                        last_user = text
                elif event.get("role") == "assistant":
                    text = _event_text(event)
                    if text:
                        final_text = text
            if last_user or final_text:
                digest = hashlib.sha256((last_user + final_text).encode()).hexdigest()[:32]
                return f"cline:{session_id}:{digest}"
            return None
    except Exception:  # anchor must never break sealing
        logger.debug("native transcript anchor computation failed", exc_info=True)
        return None
    return None


def _windsurf_file_anchor(path_value: object, session_id: str) -> str | None:
    return _windsurf_file_anchor_impl(path_value, session_id)


def _copilot_file_anchor(path_value: object, session_id: str) -> str | None:
    return _copilot_file_anchor_impl(path_value, session_id)


def last_assistant_from_native_transcript(
    target: str, path_value: object, session_id: str = ""
) -> str:
    """Final-only extractor dispatched strictly by *target* (plan §4)."""

    if target == "claude-code":
        return _last_assistant_claude(path_value)
    if target == "codex":
        return _last_assistant_codex(path_value)
    if target == "antigravity":
        return _last_assistant_antigravity(path_value)
    if target == "cursor":
        return _last_assistant_cursor(path_value)
    if target == "factory-droid":
        return _last_assistant_factory(path_value)
    if target == "kiro":
        return _last_assistant_kiro(path_value, session_id)
    if target == "cline":
        return _last_assistant_cline(path_value, session_id)
    if target == "windsurf":
        return _last_assistant_windsurf(path_value)
    if target == "copilot":
        return _last_assistant_copilot(path_value)
    return _last_assistant_unattributed(path_value)


def round_from_native_transcript(
    target: str, path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Full-round dispatcher strictly by *target*; no parser -> []."""

    if target == "claude-code":
        return round_from_claude_transcript(path_value, session_id, fallback_answer)
    if target == "codex":
        return round_from_codex_transcript(path_value, session_id, fallback_answer)
    if target == "antigravity":
        return round_from_antigravity_transcript(path_value, session_id, fallback_answer)
    if target == "cursor":
        return round_from_cursor_transcript(path_value, session_id, fallback_answer)
    if target == "factory-droid":
        return round_from_factory_transcript(path_value, session_id, fallback_answer)
    if target == "kiro":
        return round_from_kiro_transcript(path_value, session_id, fallback_answer)
    if target == "cline":
        return round_from_cline_transcript(path_value, session_id, fallback_answer)
    if target == "windsurf":
        return round_from_windsurf_transcript(path_value, session_id, fallback_answer)
    if target == "copilot":
        return round_from_copilot_transcript(path_value, session_id, fallback_answer)
    return []


__all__ = [
    "CLINE_TRANSCRIPT_MAX_BYTES",
    "LAST_ASSISTANT_TAIL_BYTES",
    "TRANSCRIPT_TAIL_BYTES",
    "iter_transcript_records",
    "last_assistant_from_native_transcript",
    "merge_antigravity_round",
    "native_transcript_anchor",
    "read_transcript_tail",
    "round_from_antigravity_transcript",
    "round_from_claude_transcript",
    "round_from_cline_transcript",
    "round_from_codex_transcript",
    "round_from_copilot_transcript",
    "round_from_cursor_transcript",
    "round_from_factory_transcript",
    "round_from_kiro_transcript",
    "round_from_native_transcript",
    "round_from_windsurf_transcript",
    "transcript_path_from_payload",
]
