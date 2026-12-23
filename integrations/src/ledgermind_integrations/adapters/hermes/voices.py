"""Who speaks in a Hermes message: the person, the agent, or Hermes itself.

Hermes keeps every message under one of two roles. A user message may be the report of a
finished process or of another agent, or begin with a note that Hermes puts before the
person's words. An assistant message may stand in for an answer that was interrupted.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from ..lifecycle.conversation import kept_words, words_of

# Nothing in such a message is the person's.
_REPORTS = (
    "[IMPORTANT: Background process",
    "[ASYNC DELEGATION",
    "[CONTEXT COMPACTION",
    "[Your active task list was preserved",
)
# The person's words may follow such a note after an empty line.
_NOTES = ("[System:", "[System note:")
_NOTE_ENDS = "]\n\n"
# Hermes writes these for the agent.
_PLACEHOLDERS = ("Operation interrupted", "[CONTEXT COMPACTION")
_SPOKEN_MEANWHILE = re.compile(
    r"\[OUT-OF-BAND USER MESSAGE[^\]]*\]\n(?P<words>.*)\n\[/OUT-OF-BAND USER MESSAGE\]",
    re.DOTALL,
)


def messages(history: object) -> list[Mapping[str, Any]]:
    """The message list that a hook hands over."""

    if not isinstance(history, Sequence) or isinstance(history, (str, bytes)):
        return []
    return [item for item in history if isinstance(item, Mapping)]


def split_notes(text: str) -> tuple[str, str]:
    """What Hermes wrote at the beginning of a user message, and the person's words."""

    start = 0
    while text.startswith(_NOTES, start):
        end = text.find(_NOTE_ENDS, start)
        if end < 0 and text.rstrip().endswith("]"):
            return text, ""
        if end < 0:
            break
        start = end + len(_NOTE_ENDS)
    if text.startswith(_REPORTS, start):
        return text, ""
    return text[:start].strip(), text[start:]


def last_words(history: Sequence[Mapping[str, Any]]) -> str:
    """The agent's last own message: what the person read before answering."""

    for item in reversed(history):
        if item.get("role") != "assistant" or item.get("display_kind") == "hidden":
            continue
        words = words_of(item.get("content"))
        if words and not words.startswith(_PLACEHOLDERS):
            return kept_words(words)
    return ""


def spoken_meanwhile(history: Sequence[Mapping[str, Any]]) -> list[tuple[int, str, str]]:
    """Words that were said while the agent worked: their place, the tool call before, the words.

    Hermes marks them, and only a message of its own counts: the same mark inside a tool
    output is something that the agent has read.
    """

    found: list[tuple[int, str, str]] = []
    call = ""
    for index, item in enumerate(history):
        if item.get("role") == "tool":
            call = str(item.get("tool_call_id") or "")
        elif item.get("role") == "user":
            spoken = _SPOKEN_MEANWHILE.fullmatch(words_of(item.get("content")))
            if spoken is None:
                call = ""
            elif call:
                found.append((index, call, spoken["words"]))
    return found


__all__ = ["last_words", "messages", "split_notes", "spoken_meanwhile"]
