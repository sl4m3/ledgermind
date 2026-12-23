"""How a conversation is cut into rounds: one rule for every host.

A host's parser (``transcripts.py``) knows the host's file: who speaks in a record and
which events a record stands for. Everything else is decided here.

A round is what happened since the last round that was sent, up to the agent's answer:

- It begins right after the last record that was sent. An interrupted turn has sent
  nothing, so the person's next message continues the same round and nothing is lost.
- The agent's previous message comes first when the person's words answer it.
- Exactly one message is final: the agent's answer. An answer that was given before the
  person's last words is never the answer to them.
- When nobody spoke to the agent (a notification or another agent woke it up), the round
  begins with an empty user message. The protocol requires a user message, and an empty
  one says that none of the words in the round are the person's.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

Event = dict[str, Any]

PERSON = "person"
AGENT = "agent"
OTHER = "other"
NOBODY = ""

SESSION_COMPLETED = "Session completed"

# The agent's last message waits for the person's reply. Core bounds what the model sees;
# this limit only keeps a pasted novel out of the session state.
MAX_KEPT_ANSWER_CHARS = 65_536


class Voice(NamedTuple):
    """Who speaks in a record, and the words.

    Words that ``open`` a turn make the agent answer; other words of a person or of
    another agent arrived while it was already working.
    """

    who: str = NOBODY
    words: str = ""
    opens: bool = False


SILENCE = Voice()


@dataclass(frozen=True)
class Record:
    """One record of a host's file and its place there (a byte offset or an index)."""

    place: int
    data: Mapping[str, Any]
    line: bytes | None = field(default=None, repr=False)

    def digest(self) -> str:
        source = self.line
        if source is None:
            source = json.dumps(self.data, ensure_ascii=False, sort_keys=True).encode()
        return hashlib.sha256(source).hexdigest()


# The place before the first record: the session is known and has sent nothing yet.
BEGINNING = -1


@dataclass(frozen=True)
class Sent:
    """What the last round that was sent leaves for the next one.

    ``place`` is None when the end of that round is not known in the host's file.
    ``answer`` is the agent's last message: the person's next words may answer it.
    """

    path: str = ""
    place: int | None = None
    digest: str = ""
    answer: str = ""


@dataclass(frozen=True)
class Cut:
    """A round and the mark to keep once it is safely queued.

    No events: the turn that the hook reports was already sent with a later one.
    ``follows`` tells that the round begins right where the last one ended, so it cannot
    repeat anything.
    """

    events: list[Event]
    sent: Sent
    follows: bool = True


def last_opening(records: Sequence[Record], voices: Sequence[Voice]) -> int | None:
    """Where the last turn begins when it is not known what was sent before."""

    del records
    return max((index for index, voice in enumerate(voices) if voice.opens), default=None)


def _no_turn(record: Record) -> str:
    del record
    return ""


def _nothing_taken_back(records: Sequence[Record], voices: Sequence[Voice]) -> set[int]:
    del records, voices
    return set()


@dataclass(frozen=True)
class Host:
    """What a host's parser tells about its file.

    ``read`` takes the path from the hook, the session and a place that must be read, and
    returns the file (even if it does not exist yet) with its records. ``begins`` finds the
    last turn when nothing is known about what was sent. ``turn`` is the host's own turn ID
    in a record, if it has one. ``taken_back`` names the records that the person withdrew.
    """

    read: Callable[[object, str, int | None], tuple[str, list[Record]]]
    voices: Callable[[Sequence[Record]], list[Voice]]
    events: Callable[[Sequence[Record], Sequence[Voice]], list[Event]]
    begins: Callable[[Sequence[Record], Sequence[Voice]], int | None] = last_opening
    turn: Callable[[Record], str] = _no_turn
    taken_back: Callable[[Sequence[Record], Sequence[Voice]], set[int]] = _nothing_taken_back
    # The file is found by the session ID, so a file that appears later is this session's.
    found_by_session: bool = False


def message(role: str, content: object) -> Event:
    return {"kind": "message", "role": role, "content": content}


def heard(place: object, words: str) -> list[Event]:
    """Words of another agent or a notification: something the agent received, not a request."""

    call_id = f"received:{place}"
    return [
        {
            "kind": "tool_call",
            "tool_call_id": call_id,
            "tool_name": "received_message",
            "arguments": {},
        },
        {
            "kind": "tool_result",
            "tool_call_id": call_id,
            "status": "success",
            "content": words,
        },
    ]


def said(record: Record, voice: Voice) -> list[Event]:
    """The words of a record as events."""

    if voice.who == PERSON:
        return [message("user", voice.words)]
    if voice.who == AGENT:
        return [message("assistant", voice.words)]
    if voice.who == OTHER:
        return heard(record.place, voice.words)
    return []


def words_of(content: object) -> str:
    """The text of a message that is a string or a list of parts."""

    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        texts = [
            part if isinstance(part, str) else part.get("text")
            for part in content
            if isinstance(part, (str, Mapping))
        ]
        return "\n".join(text for text in texts if isinstance(text, str) and text).strip()
    return ""


def _words(event: Mapping[str, Any]) -> str:
    return words_of(event.get("content"))


def _is_said_by(event: object, role: str) -> bool:
    return (
        isinstance(event, Mapping)
        and event.get("kind") == "message"
        and event.get("role") == role
        and bool(event.get("content"))
    )


def plain(words: str) -> str:
    """The words alone: hosts differ in how they keep line breaks and spaces."""

    return " ".join(words.split())


def close_round(events: list[Event], answer: object = "") -> None:
    """Leave exactly one final message.

    A message that the host itself calls final wins, then the message that repeats
    ``answer`` (what the hook reports), then a message that ends the round. If the round
    ends otherwise, the host has not written its answer down yet, and ``answer`` is added.
    """

    reported = message("assistant", answer)
    known = plain(_words(reported))

    spoken = max((i for i, event in enumerate(events) if _is_said_by(event, "user")), default=-1)
    said = [i for i, event in enumerate(events) if i > spoken and _is_said_by(event, "assistant")]
    final = [i for i in said if events[i].get("final")]
    if not final and known:
        final = [i for i in said if plain(_words(events[i])) == known]
    for event in events:
        event.pop("final", None)
    if not final and said and said[-1] == len(events) - 1:
        final = said
    if not final and answer:
        events.append(reported)
        final = [len(events) - 1]
    if not final and said:
        final = said
    if not final:
        events.append(message("assistant", SESSION_COMPLETED))
        final = [len(events) - 1]
    events[final[-1]]["final"] = True


def answer_with_question(events: list[Event], before: str) -> None:
    """Put the agent's previous message first when the person's first words answer it."""

    for event in events:
        if _is_said_by(event, "assistant"):
            return
        if _is_said_by(event, "user"):
            if before:
                events.insert(0, message("assistant", before))
            return


def begin_round(events: list[Event], before: str) -> None:
    """Begin a round with the message that the person answers, or say that nobody spoke."""

    if any(_is_said_by(event, "user") for event in events):
        answer_with_question(events, before)
    elif not any(
        event.get("kind") == "message" and event.get("role") == "user" for event in events
    ):
        events.insert(0, message("user", []))


def kept_words(words: str) -> str:
    """The agent's words as they wait for the reply: both ends of a very long message."""

    half = MAX_KEPT_ANSWER_CHARS // 2
    return words if len(words) <= 2 * half else f"{words[:half]}\n…\n{words[-half:]}"


def last_answer(events: Sequence[Event]) -> str:
    """The agent's last own message in a round."""

    for event in reversed(events):
        if _is_said_by(event, "assistant"):
            words = _words(event)
            if words and words != SESSION_COMPLETED:
                return kept_words(words)
    return ""


def _after(records: Sequence[Record], sent: Sent) -> int | None:
    """The first record after the last round that was sent; None when it cannot be found."""

    if sent.place is None:
        return None
    if sent.place == BEGINNING:
        return 0
    for index, record in enumerate(records):
        if record.place == sent.place:
            if record.digest() == sent.digest:
                return index + 1
            break
    # The file was written anew and the record has moved, or is gone.
    for index in range(len(records) - 1, -1, -1):
        if records[index].digest() == sent.digest:
            return index + 1
    return None


def _past_late_answer(
    host: Host, records: Sequence[Record], voices: Sequence[Voice], begin: int, answer: str
) -> int:
    """A host may write its answer down after the hook has sent it: those words are sent."""

    known = plain(answer)
    for index in range(begin, len(records)):
        voice = voices[index]
        if known and voice.who == AGENT and plain(voice.words) in known:
            begin = index + 1
        elif host.events(records[index : index + 1], voices[index : index + 1]):
            break
    return begin


def _end_of_turn(turns: Sequence[str], turn_id: str) -> int | None:
    """The end of the host's own turn; None when the file does not have this turn yet.

    A record without a turn ID belongs to the turn it stands in.
    """

    own = [index for index, turn in enumerate(turns) if turn == turn_id]
    if not own:
        return None
    following = range(own[-1] + 1, len(turns))
    return next((index for index in following if turns[index] not in ("", turn_id)), len(turns))


def _end_of_answer(voices: Sequence[Voice], begin: int, end: int, answer: str) -> int:
    """The end of the turn that ``answer`` closes, when somebody has already spoken after it."""

    for index in range(end - 1, begin - 1, -1):
        if voices[index].who == AGENT and plain(voices[index].words) == plain(answer):
            following = range(index + 1, end)
            return next((i for i in following if voices[i].who != NOBODY), end)
    return end


def cut_round(
    host: Host,
    path_value: object,
    session_id: str,
    sent: Sent,
    *,
    answer: str = "",
    turn_id: str = "",
    session_ends: bool = False,
) -> Cut | None:
    """The round that ends now, or None when the host's file has nothing new to go by.

    A hook that runs in the background may find the next turn in the file already, so the
    round ends with the turn or the answer that the hook reports. When the session ends,
    only a turn that somebody has opened since the last round is worth another one.
    """

    path, records = host.read(path_value, session_id, sent.place)
    voices = host.voices(records)
    turns = [host.turn(record) for record in records] if turn_id else []
    end = _end_of_turn(turns, turn_id) if any(turns) else len(records)
    if end is None:
        return None
    begin = _after(records, sent) if sent.path in (path, "") else None
    follows = begin is not None
    if begin is not None:
        begin = _past_late_answer(host, records, voices, begin, sent.answer)
    elif not session_ends:
        begin = host.begins(records[:end], voices[:end])
    if begin is None:
        return None
    if begin >= end:
        return Cut([], sent) if any(turns) else None
    end = _end_of_answer(voices, begin, end, answer)
    gone = host.taken_back(records, voices)
    kept = [index for index in range(begin, end) if index not in gone]
    events = host.events([records[i] for i in kept], [voices[i] for i in kept])
    if not events or (session_ends and not any(voices[i].opens for i in kept)):
        return None
    close_round(events, answer)
    earlier = [voices[i].words for i in range(begin) if voices[i].who == AGENT and i not in gone]
    begin_round(events, earlier[-1] if earlier else sent.answer)
    last = records[end - 1]
    left = Sent(path, last.place, last.digest(), last_answer(events) or sent.answer)
    return Cut(events, left, follows)


def last_turn(host: Host, path_value: object, session_id: str, answer: str = "") -> list[Event]:
    """The last turn in a host's file, without anything that came before it."""

    _path, records = host.read(path_value, session_id, None)
    voices = host.voices(records)
    begin = host.begins(records, voices)
    if begin is None:
        return []
    events = host.events(records[begin:], voices[begin:])
    if events:
        close_round(events, answer)
    return events


def starting_mark(host: Host, path_value: object, session_id: str) -> Sent | None:
    """The mark of a session that has sent nothing yet: after the agent's last message.

    Whatever stands behind it belongs to the turn that begins now, whether the host has
    already written the person's message down or not. None when the file is not known.
    """

    path = ""
    # The end of a long file first; all of it only when the agent is silent there.
    for place in (None, BEGINNING):
        path, records = host.read(path_value, session_id, place)
        if not path and not host.found_by_session:
            return None
        for record, voice in zip(reversed(records), reversed(host.voices(records)), strict=True):
            if voice.who == AGENT:
                return Sent(path, record.place, record.digest(), kept_words(voice.words))
    return Sent(path, BEGINNING)
