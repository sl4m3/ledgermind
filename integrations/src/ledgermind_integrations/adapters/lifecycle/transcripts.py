"""Native per-target transcript parsers for the lifecycle bridge.

A parser says who speaks in a record of the host's file and which events
the record stands for. Where a round begins and ends is decided once for
every host, in ``conversation.py``.

Keep this matrix in sync with README.md ("Native transcript sources",
which carries the evidence URLs). Dispatch is strictly by target: no
format sniffing, no cross-parsing; no turn means live-capture fallback.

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
hermes          | own hooks, not bridge; SQLite only | adapters/hermes/{runtime,voices,state_db}.py
                | for rounds of older versions       |
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..normalization import (
    normalize_arguments,
    normalize_status,
    sanitize_inline_binary,
    text_value,
)
from .conversation import (
    AGENT,
    OTHER,
    PERSON,
    SILENCE,
    Cut,
    Event,
    Host,
    Record,
    Sent,
    Voice,
    cut_round,
    last_opening,
    last_turn,
    message,
    said,
    starting_mark,
)

logger = logging.getLogger(__name__)

# A single round can be large; a bounded tail still covers the whole current
# turn and keeps a long-lived transcript cheap to parse inside a hook budget.
TRANSCRIPT_TAIL_BYTES: int = 8 * 1024 * 1024
LAST_ASSISTANT_TAIL_BYTES: int = 262_144
# A round that began before the tail is read from its beginning, up to this limit.
TRANSCRIPT_ROUND_BYTES: int = 64 * 1024 * 1024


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


def read_transcript_records(path_value: object, place: int | None) -> tuple[str, list[Record]]:
    """The records in the tail of a JSONL file, or from *place* when that is further back.

    The place of a record is its byte offset, so it stays the same while the file grows.
    A path without a readable file has no records: the host may not have written it yet.
    """

    if not isinstance(path_value, str) or not path_value.strip():
        return "", []
    path = Path(path_value).expanduser()
    records: list[Record] = []
    try:
        size = path.stat().st_size if path.is_file() else 0
        begin = max(size - TRANSCRIPT_TAIL_BYTES, 0)
        if place is not None and place < begin:
            begin = max(place, size - TRANSCRIPT_ROUND_BYTES, 0)
        if not size:
            return str(path), []
        with path.open("rb") as handle:
            if begin:
                # The line that began before is not whole.
                handle.seek(begin - 1)
                handle.readline()
            offset = handle.tell()
            for line in handle:
                stripped = line.strip()
                if stripped:
                    try:
                        entry = json.loads(stripped.decode("utf-8", errors="replace"))
                    except ValueError:
                        entry = None
                    if isinstance(entry, Mapping):
                        records.append(Record(offset, entry, stripped))
                offset += len(line)
    except OSError:
        return str(path), []
    return str(path), records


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


def _tool_call(call_id: str, name: object, arguments: object) -> Event:
    return {
        "kind": "tool_call",
        "tool_call_id": call_id,
        "tool_name": text_value(name) or "unknown",
        "arguments": normalize_arguments(sanitize_inline_binary(arguments)),
    }


def _tool_result(call_id: str, status: str, content: object) -> Event:
    return {
        "kind": "tool_result",
        "tool_call_id": call_id,
        "status": status,
        "content": content,
    }


# --- Claude Code --------------------------------------------------------------
#
# A record of type "user" is not always the person's: `origin` tells whose words
# it holds, and `isMeta` marks the texts that the host adds for the model.

_CLAUDE_NOTES = re.compile(
    r"\A(?:\s*<(system-reminder|ide_opened_file|ide_selection)>.*?</\1>)+", re.DOTALL
)
_CLAUDE_HEARD = re.compile(
    r"<(?:task-notification|side-sessions-event|ci-monitor-event|agent-message"
    r"|cross-session-message|teammate-message|channel)[\s>]"
)
_CLAUDE_COMMAND = re.compile(r"<command-(name|args)>(.*?)</command-\1>", re.DOTALL)
_CLAUDE_TYPED = re.compile(r"<bash-(input|stdout|stderr)>(.*?)</bash-\1>", re.DOTALL)
_CLAUDE_REFUSED = "The user doesn't want to proceed with this tool use."
_CLAUDE_REASON = "the user said:\n"
_CLAUDE_REASON_NOTE = "\n\nNote: The user's next message may contain a correction or preference."


def _claude_read(
    path_value: object, session_id: str, place: int | None
) -> tuple[str, list[Record]]:
    path, records = read_transcript_records(path_value, place)
    return path, [record for record in records if _claude_belongs(record.data, session_id)]


def _claude_belongs(data: Mapping[str, Any], session_id: str) -> bool:
    """Whether a record is a part of this conversation.

    Records with an ID form its chain, whatever their type is. A session that continues
    another one begins with a copy of it: the person may answer the agent's last words
    there, and everything else was the other session's to send.
    """

    kind = data.get("type")
    if data.get("isSidechain") or not (kind in ("user", "assistant") or data.get("uuid")):
        return False
    if not session_id or text_value(data.get("sessionId")) in ("", session_id):
        return True
    return kind == "assistant" and bool(_claude_words(_transcript_content(data)))


def _claude_words(content: object) -> str:
    """The text of a message without the notes that the host puts before it."""

    texts: list[str] = []
    for block in content if isinstance(content, list) else [content]:
        if isinstance(block, Mapping):
            block = block.get("text") if block.get("type") == "text" else None
        if isinstance(block, str):
            texts.append(_CLAUDE_NOTES.sub("", block).strip())
    return "\n".join(text for text in texts if text)


def _claude_said(source: Mapping[str, Any], words: str) -> Voice:
    """Whose words these are: the origin decides before any mark or tag."""

    origin = source.get("origin")
    kind = text_value(origin.get("kind") if isinstance(origin, Mapping) else origin)
    if not words or kind == "auto-continuation":
        return SILENCE
    if kind not in ("", "human", "unclassified"):
        return Voice(OTHER, words, opens=True)
    if source.get("isMeta") or source.get("isCompactSummary"):
        return SILENCE
    if kind != "human" and _CLAUDE_HEARD.match(words):
        return Voice(OTHER, words, opens=True)
    if words.startswith(("[Request interrupted", "<local-command-", "<bash-")):
        return SILENCE
    return Voice(PERSON, words, opens=True)


def _claude_is_error(data: Mapping[str, Any]) -> bool:
    """The host's own text in place of an answer that the model did not give."""

    inner = data.get("message")
    model = inner.get("model") if isinstance(inner, Mapping) else None
    return bool(data.get("isApiErrorMessage")) or model == "<synthetic>"


def _claude_voices(records: Sequence[Record]) -> list[Voice]:
    voices: list[Voice] = []
    for_the_host = False
    for record in records:
        data = record.data
        voice = SILENCE
        if data.get("type") == "assistant":
            words = _transcript_message_text(_transcript_content(data))
            if words and not _claude_is_error(data):
                voice = Voice(AGENT, words)
        elif data.get("type") == "user":
            words = _claude_words(_transcript_content(data))
            voice = _claude_said(data, words)
            if voice.who == PERSON and words.startswith("<command-"):
                command = dict(_CLAUDE_COMMAND.findall(words))
                typed = f"{command.get('name', '').strip()} {command.get('args', '').strip()}"
                voice = SILENCE if for_the_host else voice._replace(words=typed.strip() or words)
            # The host runs the next command itself and only shows its output.
            for_the_host = words.startswith("<local-command-caveat>")
        elif data.get("type") == "attachment":
            queued = data.get("attachment")
            if (
                isinstance(queued, Mapping)
                and queued.get("type") == "queued_command"
                and not queued.get("carriedByCompaction")
            ):
                # It arrived while the agent was already working.
                voice = _claude_said(queued, _claude_words(queued.get("prompt")))
                voice = voice._replace(opens=False)
        voices.append(voice)
    return voices


def _claude_events(records: Sequence[Record], voices: Sequence[Voice]) -> list[Event]:
    events: list[Event] = []
    for record, voice in zip(records, voices, strict=True):
        data = record.data
        content = _transcript_content(data)
        blocks = content if isinstance(content, list) else [content]
        if data.get("type") == "assistant":
            if not _claude_is_error(data):
                events.extend(_claude_agent_events(record, blocks))
            continue
        if data.get("type") == "user":
            for block in blocks:
                if isinstance(block, Mapping) and block.get("type") == "tool_result":
                    _add_claude_result(events, block, data.get("toolUseResult"))
            _add_typed_command(events, record, _claude_words(content))
        events.extend(said(record, voice))
    return events


def _claude_agent_events(record: Record, blocks: Sequence[object]) -> Iterator[Event]:
    for index, block in enumerate(blocks):
        block_type = block.get("type") if isinstance(block, Mapping) else "text"
        if block_type in ("thinking", "redacted_thinking"):
            # Thinking is not an observable action or answer; never send
            # it as round evidence (the core also refuses it as completion).
            logger.warning("dropping %s block from transcript round", block_type)
        elif isinstance(block, Mapping) and block_type == "tool_use":
            call_id = text_value(block.get("id")) or f"transcript:{record.place}:{index}"
            yield _tool_call(call_id, block.get("name"), block.get("input"))
        elif block_type == "text":
            text = block.get("text") if isinstance(block, Mapping) else block
            if isinstance(text, str) and text.strip():
                yield message("assistant", text.strip())


def _add_claude_result(events: list[Event], block: Mapping[str, Any], outcome: object) -> None:
    call_id = text_value(block.get("tool_use_id")) or _oldest_unclosed_tool_call_id(events)
    if not call_id:
        logger.warning(
            "dropping transcript tool_result without tool_use_id and no pending tool_call"
        )
        return
    call = next(
        (
            event
            for event in reversed(events)
            if event["kind"] == "tool_call" and event["tool_call_id"] == call_id
        ),
        {},
    )
    if call.get("tool_name") == "AskUserQuestion":
        dialog = _claude_dialog(outcome)
        if dialog:
            events.remove(call)
            events.extend(dialog)
            return
    status = "error" if block.get("is_error") else "success"
    events.append(
        _tool_result(call_id, status, _transcript_tool_result_content(block.get("content")))
    )
    reason = _claude_reason(block)
    if reason:
        arguments = call.get("arguments")
        plan = arguments.get("plan") if isinstance(arguments, Mapping) else None
        if call.get("tool_name") == "ExitPlanMode" and isinstance(plan, str) and plan.strip():
            events.append(message("assistant", plan.strip()))
        events.append(message("user", reason))


def _claude_dialog(outcome: object) -> list[Event]:
    """The questions of a dialog, each followed by the person's answer to it."""

    if not isinstance(outcome, Mapping) or not isinstance(outcome.get("questions"), list):
        return []
    answers = outcome.get("answers")
    annotations = outcome.get("annotations")
    reply = text_value(outcome.get("response"))
    events: list[Event] = []
    for question in outcome["questions"]:
        asked = question.get("question") if isinstance(question, Mapping) else None
        if not isinstance(asked, str) or not asked.strip():
            return []
        answer = answers.get(asked) if isinstance(answers, Mapping) else None
        if isinstance(answer, list):
            answer = ", ".join(text_value(item) for item in answer)
        about = annotations.get(asked) if isinstance(annotations, Mapping) else None
        notes = about.get("notes") if isinstance(about, Mapping) else None
        words = [text_value(answer), text_value(notes)]
        if not any(words) and not reply:
            continue
        options = question.get("options")
        events.append(message("assistant", "\n".join([asked.strip(), *_claude_options(options)])))
        if any(words):
            events.append(message("user", "\n".join(word for word in words if word)))
    if reply and events:
        events.append(message("user", reply))
    return events


def _claude_options(options: object) -> Iterator[str]:
    for option in options if isinstance(options, list) else []:
        if isinstance(option, Mapping):
            label = text_value(option.get("label"))
            description = text_value(option.get("description"))
            yield f"- {label}: {description}" if description else f"- {label}"


def _claude_reason(block: Mapping[str, Any]) -> str:
    """What the person said when they refused a tool call."""

    text = _transcript_tool_result_text(block.get("content")) if block.get("is_error") else ""
    if not text.startswith(_CLAUDE_REFUSED):
        return ""
    return text.partition(_CLAUDE_REASON)[2].partition(_CLAUDE_REASON_NOTE)[0].strip()


def _add_typed_command(events: list[Event], record: Record, words: str) -> None:
    """A shell command that the person ran in the host; its exit status is not recorded."""

    if not words.startswith("<bash-"):
        return
    parts = dict(_CLAUDE_TYPED.findall(words))
    if "input" in parts:
        command = {"command": parts["input"].strip()}
        events.append(_tool_call(f"typed:{record.place}", "Bash", command))
    if "stdout" in parts or "stderr" in parts:
        output = [parts.get(name, "").strip() for name in ("stdout", "stderr")]
        for event in reversed(events):
            if event["kind"] == "tool_call" and event["tool_call_id"].startswith("typed:"):
                shown = "\n".join(text for text in output if text)
                events.append(_tool_result(event["tool_call_id"], "unknown", shown))
                return


def _claude_taken_back(records: Sequence[Record], voices: Sequence[Voice]) -> set[int]:
    """Messages that the person withdrew: they went back and wrote another one instead.

    A message names the record that it follows. When the person has written something else
    since that record, they left it behind together with all the work that it started.
    """

    places: dict[str, int] = {}
    asked: list[int] = []
    gone: set[int] = set()
    for index, (record, voice) in enumerate(zip(records, voices, strict=True)):
        if voice.who == PERSON and voice.opens:
            parent = record.data.get("parentUuid") or record.data.get("logicalParentUuid")
            base = places.get(text_value(parent))
            left = [place for place in asked if base is not None and place > base]
            if left:
                gone.update(range(left[0], index))
            asked.append(index)
        places[text_value(record.data.get("uuid"))] = index
    return gone


def round_from_claude_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the current turn from a Claude Code JSONL transcript.

    A probe question delivered via UserPromptSubmit never enters the transcript, so it
    cannot leak into the round built from this source.
    """
    return last_turn(_HOSTS["claude-code"], path_value, session_id, text_value(fallback_answer))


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


def _codex_read(path_value: object, session_id: str, place: int | None) -> tuple[str, list[Record]]:
    del session_id  # path is session-specific; no stable row field to match
    path, rows = read_transcript_records(path_value, place)
    records: list[Record] = []
    for row in rows:
        payload = _codex_response_item_payload(row.data)
        if payload is not None:
            records.append(replace(row, data=payload))
    return path, records


def _codex_turn(record: Record) -> str:
    return text_value(_codex_passthrough(record.data).get("turn_id"))


def _codex_voice(payload: Mapping[str, Any]) -> Voice:
    if payload.get("type") == "agent_message":
        # Another agent writes to this one. That is all that a helper's own thread hears,
        # so it never begins a round where nothing was sent before.
        words = _extract_part_text(payload.get("content"))
        return Voice(OTHER, words) if words else SILENCE
    if payload.get("type") != "message" or payload.get("role") not in ("user", "assistant"):
        return SILENCE
    person = payload.get("role") == "user"
    words = "\n".join(_codex_message_texts(payload, for_user=person))
    if not words:
        return SILENCE
    return Voice(PERSON, words, opens=True) if person else Voice(AGENT, words)


def _codex_voices(records: Sequence[Record]) -> list[Voice]:
    return [_codex_voice(record.data) for record in records]


def _codex_begins(records: Sequence[Record], voices: Sequence[Voice]) -> int | None:
    """The last person's message, widened to the first record of the same turn."""

    begin = last_opening(records, voices)
    turn = _codex_turn(records[begin]) if begin is not None else ""
    if not turn:
        return begin
    return next(index for index, record in enumerate(records) if _codex_turn(record) == turn)


def _codex_events(records: Sequence[Record], voices: Sequence[Voice]) -> list[Event]:
    events: list[Event] = []
    for record, voice in zip(records, voices, strict=True):
        payload = record.data
        payload_type = payload.get("type")
        if payload_type in ("message", "agent_message"):
            spoken = said(record, voice)
            if voice.who == AGENT and payload.get("phase") == "final_answer":
                spoken[0]["final"] = True
            if not spoken:
                logger.debug("dropping codex message with role %r", payload.get("role"))
            events.extend(spoken)
        elif payload_type in ("function_call", "custom_tool_call"):
            call_id = text_value(payload.get("call_id")) or f"transcript:{record.place}"
            arguments = payload.get("arguments" if payload_type == "function_call" else "input")
            events.append(_tool_call(call_id, payload.get("name"), arguments))
        elif payload_type in ("function_call_output", "custom_tool_call_output"):
            call_id = text_value(payload.get("call_id")) or _oldest_unclosed_tool_call_id(events)
            if not call_id:
                logger.warning(
                    "dropping codex tool output without call_id and no pending tool_call"
                )
                continue
            status = normalize_status(
                payload.get("status"), error_signal=bool(payload.get("error"))
            )
            events.append(
                _tool_result(call_id, status, _codex_tool_output_content(payload.get("output")))
            )
        elif payload_type == "reasoning":
            logger.warning("dropping codex reasoning from transcript round")
        else:
            logger.debug("dropping unknown codex response_item type %r", payload_type)
    return events


def round_from_codex_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Codex rollout JSONL transcript.

    Only `response_item` rows are parsed; `event_msg` twins are ignored.
    `session_id` is not matched against rows: the path itself is
    session-specific (plan §5.1.1).
    """

    return last_turn(_HOSTS["codex"], path_value, session_id, text_value(fallback_answer))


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


def _session_file(
    path_value: object, session_id: str, place: int | None
) -> tuple[str, list[Record]]:
    del session_id  # path is session-specific; rows carry no session field
    return read_transcript_records(path_value, place)


def _said_events(records: Sequence[Record], voices: Sequence[Voice]) -> list[Event]:
    """The events of a file that holds messages only."""

    return [
        event
        for record, voice in zip(records, voices, strict=True)
        for event in said(record, voice)
    ]


def _message_voice(role: object, words: str) -> Voice:
    if words and role == "user":
        return Voice(PERSON, words, opens=True)
    if words and role == "assistant":
        return Voice(AGENT, words)
    return SILENCE


def _antigravity_voices(records: Sequence[Record]) -> list[Voice]:
    return [
        _message_voice(
            record.data.get("role"),
            _extract_part_text(record.data.get("content"))
            or _extract_part_text(record.data.get("text")),
        )
        for record in records
    ]


def round_from_antigravity_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from an Antigravity `{role, content}` transcript."""

    return last_turn(_HOSTS["antigravity"], path_value, session_id, text_value(fallback_answer))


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


def _windsurf_voices(records: Sequence[Record]) -> list[Voice]:
    voices: list[Voice] = []
    for record in records:
        step_type = record.data.get("type")
        if step_type == "user_input":
            voices.append(_message_voice("user", _windsurf_user_text(record.data)))
        elif step_type == "planner_response":
            voices.append(_message_voice("assistant", text_value(record.data.get("response"))))
        else:
            logger.debug("dropping windsurf transcript step type %r", step_type)
            voices.append(SILENCE)
    return voices


def round_from_windsurf_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Windsurf cascade transcript (messages only)."""

    return last_turn(_HOSTS["windsurf"], path_value, session_id, text_value(fallback_answer))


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


def _copilot_voices(records: Sequence[Record]) -> list[Voice]:
    voices: list[Voice] = []
    for record in records:
        if record.data.get("type") == "user.message":
            voices.append(_message_voice("user", _copilot_user_text(record.data)))
        else:
            voices.append(_message_voice("assistant", _copilot_assistant_text(record.data)))
    return voices


def _copilot_result(data: Mapping[str, Any]) -> object:
    result = data.get("result")
    if isinstance(result, Mapping) and "content" in result:
        return _transcript_tool_result_content(result.get("content"))
    return _transcript_tool_result_text(result if result is not None else data.get("error"))


def _copilot_events(records: Sequence[Record], voices: Sequence[Voice]) -> list[Event]:
    execution_call_ids = {
        text_value(_copilot_data(record.data).get("toolCallId"))
        for record in records
        if record.data.get("type") == "tool.execution_start"
    }
    events: list[Event] = []
    for record, voice in zip(records, voices, strict=True):
        record_type = record.data.get("type")
        data = _copilot_data(record.data)
        events.extend(said(record, voice))
        if record_type == "assistant.message":
            requests = data.get("toolRequests")
            for index, request in enumerate(requests if isinstance(requests, list) else []):
                if not isinstance(request, Mapping):
                    continue
                call_id = text_value(request.get("toolCallId"))
                if call_id and call_id in execution_call_ids:
                    continue  # execution_start is authoritative for this call
                call_id = call_id or f"transcript:{record.place}:{index}"
                events.append(_tool_call(call_id, request.get("name"), request.get("arguments")))
        elif record_type == "tool.execution_start":
            call_id = text_value(data.get("toolCallId")) or f"transcript:{record.place}"
            events.append(_tool_call(call_id, data.get("toolName"), data.get("arguments")))
        elif record_type == "tool.execution_complete":
            call_id = text_value(data.get("toolCallId")) or _oldest_unclosed_tool_call_id(events)
            if not call_id:
                logger.warning(
                    "dropping copilot tool result without toolCallId and no pending tool_call"
                )
                continue
            status = normalize_status(
                data.get("status"),
                error_signal=data.get("success") is False or data.get("error") is not None,
            )
            events.append(_tool_result(call_id, status, _copilot_result(data)))
        elif record_type != "user.message":
            logger.debug("dropping copilot transcript record type %r", record_type)
    return events


def round_from_copilot_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Copilot envelope-JSONL transcript."""

    return last_turn(_HOSTS["copilot"], path_value, session_id, text_value(fallback_answer))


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


def _cursor_assistant_texts(content: object) -> list[str]:
    texts: list[str] = []
    for block in content if isinstance(content, list) else [content]:
        block_type = block.get("type") if isinstance(block, Mapping) else "text"
        text = block.get("text") if isinstance(block, Mapping) else block
        if block_type != "text":
            logger.debug("dropping cursor transcript block type %r (messages only)", block_type)
        elif isinstance(text, str) and text.strip() == "[REDACTED]":
            logger.warning("dropping [REDACTED] cursor assistant block from transcript round")
        elif isinstance(text, str) and text.strip():
            texts.append(text.strip())
    return texts


def _cursor_content(record: Record) -> object:
    row = record.data.get("message")
    return row.get("content") if isinstance(row, Mapping) else None


def _cursor_voices(records: Sequence[Record]) -> list[Voice]:
    voices: list[Voice] = []
    for record in records:
        role = record.data.get("role")
        content = _cursor_content(record)
        words = _cursor_user_text(content)
        if role == "assistant":
            words = "\n".join(_cursor_assistant_texts(content))
        voices.append(_message_voice(role, words))
    return voices


def _cursor_begins(records: Sequence[Record], voices: Sequence[Voice]) -> int | None:
    """The person's last message in the last turn; a `turn_ended` row closes a turn."""

    begin: int | None = None
    ended = False
    for index, (record, voice) in enumerate(zip(records, voices, strict=True)):
        if record.data.get("type") == "turn_ended" and "role" not in record.data:
            ended = True
        elif isinstance(record.data.get("message"), Mapping):
            if ended:
                begin, ended = None, False
            if voice.opens:
                begin = index
    return begin


def _cursor_events(records: Sequence[Record], voices: Sequence[Voice]) -> list[Event]:
    events: list[Event] = []
    for record, voice in zip(records, voices, strict=True):
        if voice.who == AGENT:
            texts = _cursor_assistant_texts(_cursor_content(record))
            events.extend(message("assistant", text) for text in texts)
        else:
            events.extend(said(record, voice))
    return events


def round_from_cursor_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Cursor agent-transcript file (messages only)."""

    return last_turn(_HOSTS["cursor"], path_value, session_id, text_value(fallback_answer))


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


def _factory_read(
    path_value: object, session_id: str, place: int | None
) -> tuple[str, list[Record]]:
    """The active chain of the conversation; every message when the chain is broken."""

    del session_id  # path is session-specific; abandoned branches are excluded by the chain
    path, rows = read_transcript_records(path_value, place)
    records = [row for row in rows if row.data.get("type") == "message"]
    chain = _factory_chain([record.data for record in records])
    if chain is None:
        return path, records
    active = {id(entry) for entry in chain}
    return path, [record for record in records if id(record.data) in active]


def _factory_voices(records: Sequence[Record]) -> list[Voice]:
    return [
        _message_voice(row.get("role"), _transcript_message_text(row.get("content")))
        for row in (_factory_message(record.data) for record in records)
    ]


def _factory_tool_result_content(content: object) -> object:
    if isinstance(content, Mapping) and isinstance(content.get("text"), str):
        return content["text"]
    return _transcript_tool_result_content(content)


def _factory_events(records: Sequence[Record], voices: Sequence[Voice]) -> list[Event]:
    del voices  # a message may hold texts and tool calls in turn
    events: list[Event] = []
    for record in records:
        row = _factory_message(record.data)
        role = row.get("role")
        content = row.get("content")
        for index, block in enumerate(content if isinstance(content, list) else [content]):
            block_type = block.get("type") if isinstance(block, Mapping) else "text"
            if block_type == "text":
                text = block.get("text") if isinstance(block, Mapping) else block
                if isinstance(text, str) and text.strip() and role in ("user", "assistant"):
                    events.append(message(role, text.strip()))
            elif not isinstance(block, Mapping):
                continue
            elif block_type in ("thinking", "reasoning", "thought"):
                logger.warning("dropping %s block from factory transcript round", block_type)
            elif block_type == "tool_use":
                call_id = text_value(block.get("id")) or f"transcript:{record.place}:{index}"
                events.append(_tool_call(call_id, block.get("name"), block.get("input")))
            elif block_type == "tool_result":
                call_id = text_value(block.get("tool_use_id")) or _oldest_unclosed_tool_call_id(
                    events
                )
                if not call_id:
                    logger.warning(
                        "dropping factory tool_result without tool_use_id and no pending tool_call"
                    )
                    continue
                status = normalize_status(
                    block.get("status"), error_signal=bool(block.get("is_error"))
                )
                result = _factory_tool_result_content(block.get("content"))
                events.append(_tool_result(call_id, status, result))
            else:
                logger.debug("dropping factory transcript block type %r", block_type)
    return events


def round_from_factory_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Factory Droid transcript's active chain."""

    return last_turn(_HOSTS["factory-droid"], path_value, session_id, text_value(fallback_answer))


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


def _kiro_gen1_history(session_id: str) -> tuple[str, list[Mapping[str, Any]]]:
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
        history = value.get("history") if isinstance(value, Mapping) else None
        items = history if isinstance(history, list) else []
        return str(database), [item for item in items if isinstance(item, Mapping)]
    return "", []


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


def _kiro_data(record: Record) -> Mapping[str, Any]:
    data = record.data.get("data")
    return data if isinstance(data, Mapping) else {}


def _kiro_blocks(record: Record) -> list[Mapping[str, Any]]:
    content = _kiro_data(record).get("content")
    blocks = content if isinstance(content, list) else []
    return [block for block in blocks if isinstance(block, Mapping)]


def _kiro_prompt_text(record: Record) -> str:
    content = _kiro_data(record).get("content")
    if isinstance(content, str):
        return content.strip()
    texts = [_kiro_block_text(b) for b in _kiro_blocks(record) if _kiro_block_kind(b) == "text"]
    return "\n".join(text for text in texts if text).strip()


def _kiro_gen2_voices(records: Sequence[Record]) -> list[Voice]:
    voices: list[Voice] = []
    open_message = ""
    for record in records:
        if record.data.get("kind") != "AssistantMessage":
            prompt = _kiro_prompt_text(record) if record.data.get("kind") == "Prompt" else ""
            voices.append(_message_voice("user", prompt))
            open_message = ""
            continue
        # One message may come in several records in a row: the last one speaks for all.
        texts = [_kiro_block_text(b) for b in _kiro_blocks(record) if _kiro_block_kind(b) == "text"]
        message_id = text_value(_kiro_data(record).get("message_id"))
        words = "".join(texts)
        if message_id and message_id == open_message:
            words = voices[-1].words + words
        voices.append(_message_voice("assistant", words))
        open_message = message_id
    return voices


def _kiro_gen2_events(records: Sequence[Record], voices: Sequence[Voice]) -> list[Event]:
    events: list[Event] = []
    # The message that the previous record left open, if that record was the agent's.
    open_message = ""
    spoken: Event | None = None
    for record, voice in zip(records, voices, strict=True):
        kind = record.data.get("kind")
        message_id = ""
        if kind == "AssistantMessage":
            message_id = text_value(_kiro_data(record).get("message_id"))
            if not message_id or message_id != open_message:
                spoken = None
            calls: list[Event] = []
            has_text = False
            for index, block in enumerate(_kiro_blocks(record)):
                block_kind = _kiro_block_kind(block)
                if block_kind == "text":
                    has_text = has_text or bool(_kiro_block_text(block))
                elif block_kind == "toolUse":
                    call_id, name, arguments = _kiro_tool_use_fields(block)
                    call_id = call_id or f"transcript:{record.place}:{index}"
                    calls.append(_tool_call(call_id, name, arguments))
                elif block_kind in ("thinking", "reasoning", "thought"):
                    logger.warning("dropping %s block from kiro transcript round", block_kind)
                else:
                    logger.debug("dropping kiro transcript block kind %r", block_kind)
            if has_text and spoken is not None:
                spoken["content"] = voice.words
            elif has_text:
                spoken = message("assistant", voice.words)
                events.append(spoken)
            events.extend(calls)
        elif kind == "Prompt":
            events.extend(said(record, voice))
        elif kind == "ToolResults":
            data = _kiro_data(record)
            lists = (data.get(key) for key in ("results", "tool_results", "content"))
            for element in next((found for found in lists if isinstance(found, list)), ()):
                if isinstance(element, Mapping):
                    _add_kiro_result(events, element)
        else:
            logger.debug("dropping kiro transcript envelope kind %r", kind)
        open_message = message_id
    return events


def _add_kiro_result(events: list[Event], element: Mapping[str, Any]) -> None:
    call_id = (
        text_value(element.get("toolUseId"))
        or text_value(element.get("tool_use_id"))
        or text_value(element.get("id"))
        or _oldest_unclosed_tool_call_id(events)
    )
    if not call_id:
        logger.warning("dropping kiro tool result without id and no pending tool_call")
        return
    content = element.get("content")
    status = normalize_status(
        element.get("status"),
        error_signal=bool(element.get("is_error"))
        or element.get("success") is False
        or element.get("error") is not None,
    )
    result = _transcript_tool_result_content(
        content if content is not None else element.get("result")
    )
    events.append(_tool_result(call_id, status, result))


def _kiro_gen1_content(record: Record, side: str) -> Mapping[str, Any]:
    part = record.data.get(side)
    content = part.get("content") if isinstance(part, Mapping) else None
    return content if isinstance(content, Mapping) else {}


def _kiro_gen1_answer(record: Record) -> str:
    content = _kiro_gen1_content(record, "assistant")
    texts: list[str] = []
    for key in ("Response", "ToolUse"):
        part = content.get(key)
        if isinstance(part, Mapping):
            texts.append(_extract_part_text(part.get("content")))
    return "\n".join(text for text in texts if text)


def _kiro_gen1_voices(records: Sequence[Record]) -> list[Voice]:
    voices: list[Voice] = []
    for record in records:
        if "assistant" in record.data:
            voices.append(_message_voice("assistant", _kiro_gen1_answer(record)))
            continue
        prompt = _kiro_gen1_content(record, "user").get("Prompt")
        words = prompt.get("prompt") if isinstance(prompt, Mapping) else prompt
        voices.append(_message_voice("user", text_value(words)))
    return voices


def _kiro_gen1_events(records: Sequence[Record], voices: Sequence[Voice]) -> list[Event]:
    events: list[Event] = []
    for record, voice in zip(records, voices, strict=True):
        results = _kiro_gen1_content(record, "user").get("ToolUseResults")
        entries = results.get("tool_use_results") if isinstance(results, Mapping) else None
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, Mapping):
                _add_kiro_gen1_result(events, entry)
        events.extend(said(record, voice))
        tool_use = _kiro_gen1_content(record, "assistant").get("ToolUse")
        uses = tool_use.get("tool_uses") if isinstance(tool_use, Mapping) else None
        for index, use in enumerate(uses if isinstance(uses, list) else []):
            if isinstance(use, Mapping):
                call_id = text_value(use.get("id")) or f"transcript:{record.place}:{index}"
                events.append(_tool_call(call_id, use.get("name"), use.get("args")))
    return events


def _add_kiro_gen1_result(events: list[Event], entry: Mapping[str, Any]) -> None:
    call_id = text_value(entry.get("tool_use_id"))
    if not any(e["kind"] == "tool_call" and e["tool_call_id"] == call_id for e in events):
        logger.debug("dropping kiro gen1 tool result without a matching call in the slice")
        return
    content = entry.get("content")
    parts: list[object] = []
    for block in content if isinstance(content, list) else [content]:
        if isinstance(block, Mapping) and "Text" in block:
            parts.append({"type": "text", "text": text_value(block.get("Text"))})
        elif isinstance(block, Mapping) and "Json" in block:
            parts.append({"type": "json", "data": block.get("Json")})
        elif isinstance(block, str):
            parts.append({"type": "text", "text": block})
    status = normalize_status(entry.get("status"))
    events.append(_tool_result(call_id, status, _transcript_tool_result_content(parts)))


def _kiro_read(path_value: object, session_id: str, place: int | None) -> tuple[str, list[Record]]:
    """The session's own JSONL file, or its row in the older SQLite store."""

    if not session_id:
        return "", []
    gen2_path = _kiro_gen2_path(session_id, path_value)
    if gen2_path is not None:
        path, records = read_transcript_records(str(gen2_path), place)
        if any(voice.opens for voice in _kiro_gen2_voices(records)):
            return path, records
    path, history = _kiro_gen1_history(session_id)
    # One element holds both sides; the agent's side is filled in later than the person's.
    return path, [
        Record(2 * index + side, {name: element[name]})
        for index, element in enumerate(history)
        for side, name in enumerate(("user", "assistant"))
        if name in element
    ]


def _kiro_voices(records: Sequence[Record]) -> list[Voice]:
    old_store = any("kind" not in record.data for record in records)
    return _kiro_gen1_voices(records) if old_store else _kiro_gen2_voices(records)


def _kiro_events(records: Sequence[Record], voices: Sequence[Voice]) -> list[Event]:
    old_store = any("kind" not in record.data for record in records)
    parse = _kiro_gen1_events if old_store else _kiro_gen2_events
    return parse(records, voices)


def round_from_kiro_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from Kiro gen2 JSONL or gen1 SQLite by session_id."""

    return last_turn(_HOSTS["kiro"], path_value, session_id, text_value(fallback_answer))


def _last_assistant_kiro(path_value: object, session_id: str) -> str:
    _path, records = _kiro_read(path_value, session_id, None)
    for voice in reversed(_kiro_voices(records)):
        if voice.who:
            return voice.words if voice.who == AGENT else ""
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


def _cline_file(session_id: str, path_value: object) -> tuple[str, list[Mapping[str, Any]]]:
    if not session_id and not (isinstance(path_value, str) and path_value.strip()):
        return "", []
    for candidate in _cline_candidate_paths(session_id, path_value):
        try:
            if not candidate.is_file():
                continue
            size = candidate.stat().st_size
        except OSError:
            continue
        if size > CLINE_TRANSCRIPT_MAX_BYTES:
            logger.warning("dropping oversize cline transcript (%d bytes) from round", size)
            return "", []
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "", []
        if isinstance(data, list):
            return str(candidate), [item for item in data if isinstance(item, Mapping)]
        if isinstance(data, Mapping) and isinstance(data.get("messages"), list):
            # SDK envelope: owned by its sessionId. A missing/empty sessionId,
            # a foreign sessionId, or malformed message rows mean "not this
            # session's transcript", never a partial/foreign round.
            envelope_session_id = data.get("sessionId")
            if not isinstance(envelope_session_id, str) or not envelope_session_id.strip():
                return "", []
            if session_id and envelope_session_id != session_id:
                return "", []
            messages = data["messages"]
            if not all(
                isinstance(item, Mapping) and "role" in item and "content" in item
                for item in messages
            ):
                return "", []
            return str(candidate), [item for item in messages if isinstance(item, Mapping)]
        return "", []
    return "", []


def _cline_read(path_value: object, session_id: str, place: int | None) -> tuple[str, list[Record]]:
    del place  # the file is always read whole
    path, items = _cline_file(session_id, path_value)
    return path, [Record(index, item) for index, item in enumerate(items)]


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


def _cline_voices(records: Sequence[Record]) -> list[Voice]:
    return [
        _message_voice(record.data.get("role"), _cline_record_text(record.data))
        for record in records
    ]


def _cline_events(records: Sequence[Record], voices: Sequence[Voice]) -> list[Event]:
    del voices  # a message may hold texts and tool calls in turn
    events: list[Event] = []
    for record in records:
        role = record.data.get("role")
        content = record.data.get("content")
        for index, block in enumerate(content if isinstance(content, list) else [content]):
            block_type = block.get("type") if isinstance(block, Mapping) else "text"
            if block_type == "text":
                text = block.get("text") if isinstance(block, Mapping) else block
                if not isinstance(text, str) or role not in ("user", "assistant"):
                    continue
                if role == "user":
                    text = _CLINE_ENVIRONMENT_DETAILS.sub("", text)
                if text.strip():
                    events.append(message(role, text.strip()))
            elif not isinstance(block, Mapping):
                continue
            elif block_type == "tool_use":
                call_id = text_value(block.get("id")) or f"transcript:{record.place}:{index}"
                events.append(_tool_call(call_id, block.get("name"), block.get("input")))
            elif block_type == "tool_result":
                call_id = text_value(block.get("tool_use_id")) or _oldest_unclosed_tool_call_id(
                    events
                )
                if not call_id:
                    logger.warning(
                        "dropping cline tool_result without tool_use_id and no pending tool_call"
                    )
                    continue
                status = normalize_status(
                    block.get("status"), error_signal=bool(block.get("is_error"))
                )
                result = _transcript_tool_result_content(block.get("content"))
                events.append(_tool_result(call_id, status, result))
            else:
                logger.debug("dropping cline transcript block type %r", block_type)
    return events


def round_from_cline_transcript(
    path_value: object, session_id: str, fallback_answer: object = ""
) -> list[dict[str, Any]]:
    """Rebuild the last turn from a Cline conversation-history file by taskId."""

    return last_turn(_HOSTS["cline"], path_value, session_id, text_value(fallback_answer))


def _last_assistant_cline(path_value: object, session_id: str) -> str:
    _path, records = _cline_file(session_id, path_value)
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


_HOSTS: Mapping[str, Host] = {
    "claude-code": Host(
        _claude_read, _claude_voices, _claude_events, taken_back=_claude_taken_back
    ),
    "codex": Host(
        _codex_read, _codex_voices, _codex_events, begins=_codex_begins, turn=_codex_turn
    ),
    "antigravity": Host(_session_file, _antigravity_voices, _said_events),
    "cursor": Host(_session_file, _cursor_voices, _cursor_events, begins=_cursor_begins),
    "factory-droid": Host(_factory_read, _factory_voices, _factory_events),
    "kiro": Host(_kiro_read, _kiro_voices, _kiro_events, found_by_session=True),
    "cline": Host(_cline_read, _cline_voices, _cline_events, found_by_session=True),
    "windsurf": Host(_session_file, _windsurf_voices, _said_events),
    "copilot": Host(_session_file, _copilot_voices, _copilot_events),
}


def round_from_native_transcript(
    target: str,
    path_value: object,
    session_id: str,
    sent: Sent,
    *,
    answer: str = "",
    turn_id: str = "",
    session_ends: bool = False,
) -> Cut | None:
    """The round that ends now, strictly by *target*; None means live capture."""

    host = _HOSTS.get(target)
    if host is None:
        return None
    return cut_round(
        host,
        path_value,
        session_id,
        sent,
        answer=answer,
        turn_id=turn_id,
        session_ends=session_ends,
    )


def start_of_native_transcript(target: str, path_value: object, session_id: str) -> Sent | None:
    """The mark of a session that has sent nothing yet; None without a file to mark."""

    host = _HOSTS.get(target)
    return starting_mark(host, path_value, session_id) if host is not None else None


__all__ = [
    "CLINE_TRANSCRIPT_MAX_BYTES",
    "LAST_ASSISTANT_TAIL_BYTES",
    "TRANSCRIPT_ROUND_BYTES",
    "TRANSCRIPT_TAIL_BYTES",
    "iter_transcript_records",
    "last_assistant_from_native_transcript",
    "merge_antigravity_round",
    "native_transcript_anchor",
    "read_transcript_records",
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
    "start_of_native_transcript",
    "transcript_path_from_payload",
]
