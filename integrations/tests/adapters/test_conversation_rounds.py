"""How a conversation is cut into rounds.

Every test plays a conversation the way the host does: it writes the host's own file and
calls the hooks, then reads what was queued for delivery. `script` prints a round as one
line per event, so an expectation reads like the conversation itself:

    user: / agent: / agent*:    a message; the star marks the final one
    user: -                     nobody spoke to the agent in this round
    call NAME / result:         a tool call and its result
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ledgermind_integrations.adapters.lifecycle import LifecycleConfig, handle_hook
from ledgermind_integrations.adapters.lifecycle import bridge as bridge_module
from ledgermind_integrations.adapters.lifecycle import transcripts as transcripts_module

SESSION = "session-1"


class _Client:
    def retrieve_context(self, **_kwargs: object) -> dict[str, Any]:
        return {"items": []}

    def runtime_acquire(self, **_kwargs: object) -> dict[str, str]:
        return {"lease_id": "lease-1"}

    def runtime_heartbeat(self, _lease_id: str) -> dict[str, str]:
        return {"status": "ok"}

    def runtime_release(self, _lease_id: str) -> dict[str, str]:
        return {"status": "released"}


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rounds stay in the queue, where the tests read them."""
    monkeypatch.setattr(bridge_module, "_client", lambda _config: _Client())
    monkeypatch.setattr(bridge_module, "_deliver_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda *_args: None)


class Talk:
    """One session of one agent: its hooks and the rounds they queued."""

    def __init__(self, tmp_path: Path, target: str = "claude-code") -> None:
        self.config = LifecycleConfig(
            target=target,
            endpoint="http://127.0.0.1:8765",
            token_file="",
            memory_space_id="space",
            source_instance_id="instance",
            profile_id="generation-operational",
            spool_dir=str(tmp_path / "spool"),
            runtime_command="ledgermind",
            enabled=True,
        )
        self.path = tmp_path / "transcript.jsonl"
        self._seen: set[str] = set()

    def hook(self, event: str, **payload: Any) -> dict[str, Any]:
        payload.setdefault("session_id", SESSION)
        payload.setdefault("transcript_path", str(self.path))
        return handle_hook(self.config, event, payload)

    def new_rounds(self) -> list[list[str]]:
        """The rounds queued since the last call, each as a script."""
        rounds = []
        for path in Path(self.config.spool_dir, "ready-delivery").glob("*.json"):
            if path.name not in self._seen:
                self._seen.add(path.name)
                rounds.append(json.loads(path.read_text(encoding="utf-8"))["request"])
        rounds.sort(key=lambda item: item["round"]["completed_at"])
        return [script(item) for item in rounds]

    def kept_text(self) -> str:
        """Everything the bridge still holds about its sessions."""
        root = Path(self.config.spool_dir, "sessions")
        return "\n".join(path.read_text(encoding="utf-8") for path in root.glob("*.json"))


def script(request: dict[str, Any]) -> list[str]:
    lines = []
    for event in request["round"]["events"]:
        text = "\n".join(
            part.get("text") or json.dumps(part.get("data"), ensure_ascii=False)
            for part in event["content"]
        )
        if event["kind"] == "tool_call":
            lines.append(f"call {event['tool_name']}")
        elif event["kind"] == "tool_result":
            status = "" if event["status"] == "success" else f" ({event['status']})"
            lines.append(f"result{status}: {text}")
        else:
            who = "agent" if event["role"] == "assistant" else event["role"]
            lines.append(f"{who}{'*' if event['final'] else ''}: {text or '-'}")
    return lines


class Claude(Talk):
    """Claude Code: writes its records and calls its hooks in the order the host does."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.session = SESSION
        self.last: str | None = None
        self.count = 0

    def write(self, kind: str, *, parent: str | None = None, **fields: Any) -> str:
        self.count += 1
        uuid = f"u{self.count}"
        row = {
            "type": kind,
            "uuid": uuid,
            "parentUuid": parent or self.last,
            "sessionId": self.session,
            "timestamp": "2026-12-07T00:00:00Z",
            **fields,
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.last = uuid
        return uuid

    def user(self, content: object, **fields: Any) -> str:
        return self.write("user", message={"role": "user", "content": content}, **fields)

    def person(self, text: object, **fields: Any) -> str:
        """The person sends a message: the hook runs, the host writes it down."""
        self.hook("UserPromptSubmit", prompt=text if isinstance(text, str) else "typed text")
        return self.user(text, origin={"kind": "human"}, **fields)

    def says(self, text: str, **fields: Any) -> str:
        content = [{"type": "text", "text": text}]
        return self.write("assistant", message={"role": "assistant", "content": content}, **fields)

    def call(self, name: str, call_id: str, **arguments: Any) -> str:
        block = {"type": "tool_use", "id": call_id, "name": name, "input": arguments}
        return self.write("assistant", message={"role": "assistant", "content": [block]})

    def result(self, call_id: str, text: str, *, error: bool = False, **fields: Any) -> str:
        block: dict[str, Any] = {"type": "tool_result", "tool_use_id": call_id, "content": text}
        if error:
            block["is_error"] = True
        return self.user([block], **fields)

    def works(self, call_id: str, result: str = "ok") -> None:
        self.call("Bash", call_id, command="make")
        self.result(call_id, result)

    def queued(self, text: str, kind: str = "human", **fields: Any) -> str:
        """A message that arrived while the agent was working."""
        attachment = {"type": "queued_command", "prompt": text, "origin": {"kind": kind}, **fields}
        return self.write("attachment", attachment=attachment)

    def stop(self, answer: str = "", **payload: Any) -> list[list[str]]:
        self.hook("Stop", last_assistant_message=answer, **payload)
        self.write("system", subtype="stop_hook_summary")
        return self.new_rounds()

    def answers(self, text: str) -> list[list[str]]:
        self.says(text)
        return self.stop(text)


@pytest.fixture
def claude(tmp_path: Path) -> Claude:
    return Claude(tmp_path)


# --- where a round begins and ends -------------------------------------------


def test_an_interrupted_turn_stays_in_the_next_round(claude: Claude) -> None:
    claude.person("Rename the parser module.")
    assert claude.answers("Which name do you want?") == [
        ["user: Rename the parser module.", "agent*: Which name do you want?"]
    ]
    claude.person("Call it reader.")
    claude.works("c1", "3 files changed")
    claude.user([{"type": "text", "text": "[Request interrupted by user]"}])
    claude.person("And keep the old import working.")
    claude.works("c2", "alias added")

    assert claude.answers("Renamed, the old import still works.") == [
        [
            "agent: Which name do you want?",
            "user: Call it reader.",
            "call Bash",
            "result: 3 files changed",
            "user: And keep the old import working.",
            "call Bash",
            "result: alias added",
            "agent*: Renamed, the old import still works.",
        ]
    ]


@pytest.mark.parametrize("written_first", [False, True])
def test_the_first_turn_of_a_session_is_kept_when_it_is_interrupted(
    claude: Claude, written_first: bool
) -> None:
    if written_first:
        # Some versions write the message before they call the hook.
        claude.user("Use tabs in this project.", origin={"kind": "human"})
        claude.hook("UserPromptSubmit", prompt="Use tabs in this project.")
    else:
        claude.person("Use tabs in this project.")
    claude.works("c1")
    claude.user("[Request interrupted by user]")
    claude.person("Start with the config file.")

    assert claude.answers("The config file uses tabs now.") == [
        [
            "user: Use tabs in this project.",
            "call Bash",
            "result: ok",
            "user: Start with the config file.",
            "agent*: The config file uses tabs now.",
        ]
    ]


def test_a_resumed_session_does_not_send_its_history_again(claude: Claude) -> None:
    claude.user("Old question.", origin={"kind": "human"})
    claude.works("c1", "old output")
    claude.says("Old answer.")

    claude.person("New question.")
    claude.user("[Request interrupted by user]")
    claude.person("Answer in one line.")

    assert claude.answers("New answer.") == [
        [
            "agent: Old answer.",
            "user: New question.",
            "user: Answer in one line.",
            "agent*: New answer.",
        ]
    ]


def test_a_repeated_stop_sends_nothing_and_later_work_sends_only_itself(claude: Claude) -> None:
    claude.person("Fix the build.")
    assert len(claude.answers("Fixed.")) == 1
    assert claude.stop("Fixed.") == []

    # Another hook sent the agent back to work: nobody spoke, but there is new work.
    claude.user("Stop hook feedback: the linter fails", isMeta=True)
    claude.works("c1", "lint ok")
    assert claude.answers("The linter passes too.") == [
        ["user: -", "call Bash", "result: lint ok", "agent*: The linter passes too."]
    ]


def test_an_answer_that_is_written_late_is_neither_lost_nor_repeated(claude: Claude) -> None:
    claude.person("How long is the retention?")
    claude.says("Let me look it up.")
    claude.works("c1", "retention_days = 30")
    assert claude.stop("Thirty days. Shall I make it a setting?") == [
        [
            "user: How long is the retention?",
            "agent: Let me look it up.",
            "call Bash",
            "result: retention_days = 30",
            "agent*: Thirty days. Shall I make it a setting?",
        ]
    ]
    claude.says("Thirty days. Shall I make it a setting?")
    assert claude.stop("Thirty days. Shall I make it a setting?") == []

    claude.person("Yes.")
    assert claude.answers("It is a setting now.") == [
        [
            "agent: Thirty days. Shall I make it a setting?",
            "user: Yes.",
            "agent*: It is a setting now.",
        ]
    ]


def test_a_stop_takes_only_what_was_said_before_its_answer(claude: Claude) -> None:
    claude.person("First question.")
    claude.says("First answer.")
    claude.person("Second question.")
    assert claude.stop("First answer.") == [["user: First question.", "agent*: First answer."]]
    assert claude.answers("Second answer.") == [
        ["agent: First answer.", "user: Second question.", "agent*: Second answer."]
    ]


def test_session_end_adds_nothing_after_a_stop(claude: Claude) -> None:
    claude.person("Close the ticket.")
    assert len(claude.answers("Closed.")) == 1
    claude.hook("SessionEnd")
    assert claude.new_rounds() == []


def test_session_end_keeps_an_interrupted_turn_without_an_old_answer(claude: Claude) -> None:
    claude.person("Close the ticket.")
    claude.answers("Closed.")
    claude.person("Never close tickets without a comment.")
    claude.works("c1", "comment added")
    claude.user("[Request interrupted by user]")
    claude.hook("SessionEnd")
    assert claude.new_rounds() == [
        [
            "agent: Closed.",
            "user: Never close tickets without a comment.",
            "call Bash",
            "result: comment added",
            "agent*: Session completed",
        ]
    ]
    # The session is resumed later: what the end has sent is not sent again.
    claude.person("Thanks.")
    assert claude.answers("You are welcome.") == [
        ["agent: Closed.", "user: Thanks.", "agent*: You are welcome."]
    ]


def test_a_turn_longer_than_the_tail_keeps_its_beginning(
    claude: Claude, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude.person("Hello.")
    claude.answers("Hi.")
    monkeypatch.setattr(transcripts_module, "TRANSCRIPT_TAIL_BYTES", 2_000)
    claude.person("Only touch the parser.")
    for index in range(40):
        claude.works(f"c{index}", "line of output " * 5)
    (sent,) = claude.answers("Only the parser changed.")
    assert sent[:2] == ["agent: Hi.", "user: Only touch the parser."]
    assert sent.count("call Bash") == 40


def test_a_file_written_anew_is_cut_by_the_last_message(claude: Claude) -> None:
    claude.person("First question.")
    claude.answers("First answer.")
    claude.path.write_text("", encoding="utf-8")
    claude.user("Kept question.", origin={"kind": "human"})
    claude.says("Kept answer.")
    claude.person("Second question.")
    assert claude.answers("Second answer.") == [
        ["agent: Kept answer.", "user: Second question.", "agent*: Second answer."]
    ]


@pytest.mark.parametrize("hooked", [True, False])
def test_a_session_that_continues_another_one_answers_its_last_message(
    claude: Claude, hooked: bool
) -> None:
    """The host copies the earlier session into the new file, with the ID it had."""
    claude.session = "session-0"
    claude.user("Look at the indexes.", origin={"kind": "human"})
    claude.works("c0", "five indexes")
    claude.says("Two of them are unused. Shall I drop them?")
    claude.works("c1", "a call that the person interrupted")
    claude.session = SESSION
    if hooked:
        claude.person("Only the older one.")
    else:
        # The connector was not there yet when the turn began.
        claude.user("Only the older one.", origin={"kind": "human"})
    claude.works("c2", "dropped")
    assert claude.answers("The older index is gone.") == [
        [
            "agent: Two of them are unused. Shall I drop them?",
            "user: Only the older one.",
            "call Bash",
            "result: dropped",
            "agent*: The older index is gone.",
        ]
    ]
    claude.person("Thanks.")
    assert claude.answers("You are welcome.") == [
        ["agent: The older index is gone.", "user: Thanks.", "agent*: You are welcome."]
    ]


def test_a_round_that_could_not_be_kept_is_sent_by_the_next_stop(
    claude: Claude, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full_disk(*_args: object, **_kwargs: object) -> None:
        raise OSError("no space left")

    claude.person("Pin the version.")
    claude.says("Pinned.")
    with monkeypatch.context() as patch:
        patch.setattr(bridge_module, "persist_capture", full_disk)
        with pytest.raises(OSError, match="no space left"):
            claude.hook("Stop", last_assistant_message="Pinned.")
    assert claude.stop("Pinned.") == [["user: Pin the version.", "agent*: Pinned."]]


# --- who speaks ----------------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        {"origin": {"kind": "task-notification"}},
        {"origin": {"kind": "peer", "from": "another session"}, "isMeta": True},
    ],
)
def test_words_of_others_are_not_the_persons_words(claude: Claude, fields: dict[str, Any]) -> None:
    claude.person("Start the build in the background.")
    claude.answers("Started.")
    claude.user("The build failed: missing header", **fields)
    claude.works("c1", "header added")
    assert claude.answers("The build passes now.") == [
        [
            "user: -",
            "call received_message",
            "result: The build failed: missing header",
            "call Bash",
            "result: header added",
            "agent*: The build passes now.",
        ]
    ]


@pytest.mark.parametrize(
    "text",
    [
        "<task-notification><status>failed</status></task-notification>",
        "<system-reminder>one more note</system-reminder>\n<side-sessions-event>finished</side-sessions-event>",
    ],
)
def test_an_event_without_an_origin_is_told_by_its_tag(claude: Claude, text: str) -> None:
    claude.person("Wait for the others.")
    claude.answers("Waiting.")
    claude.user(text)
    (sent,) = claude.answers("Read it.")
    assert sent[:2] == ["user: -", "call received_message"]
    assert "one more note" not in "\n".join(sent)


def test_words_of_the_host_are_not_sent(claude: Claude) -> None:
    claude.person("Tidy up the docs.")
    claude.user("Base directory for this skill: /skills/docs", isMeta=True)
    claude.user("Summary of the conversation so far", isCompactSummary=True)
    claude.says("API Error: overloaded", isApiErrorMessage=True)
    claude.says("A helper's own thoughts", isSidechain=True)
    claude.user("A helper's own task", isSidechain=True)
    assert claude.answers("The docs are tidy.") == [
        ["user: Tidy up the docs.", "agent*: The docs are tidy."]
    ]


@pytest.mark.parametrize(
    "content",
    [
        "<system-reminder>\nToday is Monday.\n</system-reminder>\nUse the short form.",
        [
            {"type": "text", "text": "<system-reminder>Today is Monday.</system-reminder>"},
            {"type": "text", "text": "Use the short form."},
        ],
        [
            {"type": "text", "text": "<ide_opened_file>a.py is open</ide_opened_file>"},
            {"type": "image", "source": {"type": "base64", "data": "aGk="}},
            {"type": "text", "text": "Use the short form."},
        ],
    ],
)
def test_notes_of_the_host_are_cut_out_of_a_message(claude: Claude, content: object) -> None:
    claude.person(content)
    assert claude.answers("Done.") == [["user: Use the short form.", "agent*: Done."]]


def test_messages_that_arrive_during_the_work_stand_where_they_were_said(claude: Claude) -> None:
    claude.person("Move the cache to disk.")
    claude.works("c1", "moved")
    claude.queued("Not to /tmp, please.")
    claude.queued("A helper has finished", "task-notification")
    claude.queued("A helper has finished", "peer", carriedByCompaction=True)
    claude.works("c2", "moved to /var")
    assert claude.answers("The cache is in /var.") == [
        [
            "user: Move the cache to disk.",
            "call Bash",
            "result: moved",
            "user: Not to /tmp, please.",
            "call received_message",
            "result: A helper has finished",
            "call Bash",
            "result: moved to /var",
            "agent*: The cache is in /var.",
        ]
    ]


def test_a_slash_command_is_the_persons_request_unless_the_host_runs_it_itself(
    claude: Claude,
) -> None:
    claude.person("Hello.")
    claude.answers("Hi.")
    claude.user("<local-command-caveat>Not for you.</local-command-caveat>", isMeta=True)
    claude.user(
        "<command-name>/compact</command-name>\n<command-message>compact</command-message>\n"
        "<command-args>keep the plan</command-args>"
    )
    claude.user("<local-command-stdout>Compacted</local-command-stdout>")
    claude.person(
        "<command-message>review</command-message>\n<command-name>/review</command-name>\n"
        "<command-args>only the parser</command-args>"
    )
    claude.user("Review the code as follows", isMeta=True)
    assert claude.answers("The parser is fine.") == [
        ["agent: Hi.", "user: /review only the parser", "agent*: The parser is fine."]
    ]


@pytest.mark.parametrize("together", [True, False])
def test_a_command_that_the_person_ran_is_an_action(claude: Claude, together: bool) -> None:
    shown = "<bash-stdout>on main</bash-stdout><bash-stderr></bash-stderr>"
    if together:
        claude.user(f"<bash-input>git status</bash-input>\n{shown}", origin={"kind": "human"})
    else:
        claude.user("<bash-input>git status</bash-input>", origin={"kind": "human"})
        claude.user(shown, origin={"kind": "human"})
    claude.person("Is that the right branch?")
    (sent,) = claude.answers("Yes.")
    assert sent[-2:] == ["user: Is that the right branch?", "agent*: Yes."]
    claude.user(f"<bash-input>git push</bash-input>\n{shown}", origin={"kind": "human"})
    claude.person("Pushed.")
    # The host does not say whether the command succeeded.
    assert claude.answers("Good.") == [
        ["agent: Yes.", "call Bash", "result (unknown): on main", "user: Pushed.", "agent*: Good."]
    ]


def _asked(*questions: tuple[str, list[tuple[str, str]]]) -> list[dict[str, Any]]:
    return [
        {
            "question": question,
            "header": "Choice",
            "multiSelect": False,
            "options": [{"label": label, "description": note} for label, note in options],
        }
        for question, options in questions
    ]


def test_an_answer_in_a_dialog_is_the_persons_and_stands_after_its_question(
    claude: Claude,
) -> None:
    questions = _asked(
        ("Where do we keep the cache?", [("Disk", "survives a restart"), ("Memory", "faster")]),
        ("Which format?", [("JSON", "readable"), ("Binary", "small")]),
        ("Anything else?", [("No", ""), ("Yes", "")]),
    )
    claude.person("Add a cache.")
    claude.call("AskUserQuestion", "q1", questions=questions)
    claude.result(
        "q1",
        "Your questions have been answered.",
        toolUseResult={
            "questions": questions,
            "answers": {
                "Where do we keep the cache?": "Disk",
                "Which format?": "Whatever the logs use",
            },
            "annotations": {"Where do we keep the cache?": {"notes": "but not under /home"}},
        },
    )
    assert claude.answers("The cache is on disk.") == [
        [
            "user: Add a cache.",
            "agent: Where do we keep the cache?\n- Disk: survives a restart\n- Memory: faster",
            "user: Disk\nbut not under /home",
            "agent: Which format?\n- JSON: readable\n- Binary: small",
            "user: Whatever the logs use",
            "agent*: The cache is on disk.",
        ]
    ]


def test_a_free_reply_to_a_dialog_answers_all_of_it(claude: Claude) -> None:
    questions = _asked(("Disk or memory?", [("Disk", ""), ("Memory", "")]))
    claude.person("Add a cache.")
    claude.call("AskUserQuestion", "q1", questions=questions)
    claude.result(
        "q1",
        "The user responded: neither, drop the cache",
        toolUseResult={
            "questions": questions,
            "answers": {},
            "response": "neither, drop the cache",
        },
    )
    assert claude.answers("No cache then.") == [
        [
            "user: Add a cache.",
            "agent: Disk or memory?\n- Disk\n- Memory",
            "user: neither, drop the cache",
            "agent*: No cache then.",
        ]
    ]


@pytest.mark.parametrize("outcome", [None, "Error: the dialog was closed", {"answers": {}}])
def test_a_dialog_that_was_not_answered_stays_a_call(claude: Claude, outcome: object) -> None:
    claude.person("Add a cache.")
    claude.call("AskUserQuestion", "q1", questions=_asked(("Disk?", [("Yes", ""), ("No", "")])))
    claude.result("q1", "The user did not answer.", error=True, toolUseResult=outcome)
    assert claude.answers("I will wait.") == [
        [
            "user: Add a cache.",
            "call AskUserQuestion",
            "result (error): The user did not answer.",
            "agent*: I will wait.",
        ]
    ]


REFUSED = (
    "The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it "
    "was a file edit, the new_string was NOT written to the file). To tell you how to proceed, "
    "the user said:\n"
)


def test_the_reason_of_a_refusal_is_the_persons(claude: Claude) -> None:
    claude.person("Install the tools.")
    claude.call("Bash", "c1", command="npm install")
    claude.result("c1", REFUSED + "Use pnpm here.", error=True)
    assert claude.answers("Installed with pnpm.") == [
        [
            "user: Install the tools.",
            "call Bash",
            f"result (error): {REFUSED}Use pnpm here.",
            "user: Use pnpm here.",
            "agent*: Installed with pnpm.",
        ]
    ]


def test_the_refused_plan_stands_before_what_the_person_said_about_it(claude: Claude) -> None:
    claude.person("Plan the move.")
    claude.call("ExitPlanMode", "p1", plan="1. Copy the data\n2. Switch over")
    claude.result("p1", REFUSED + "Do step two at night.", error=True)
    (sent,) = claude.answers("I will switch over at night.")
    assert sent[2:] == [
        f"result (error): {REFUSED}Do step two at night.",
        "agent: 1. Copy the data\n2. Switch over",
        "user: Do step two at night.",
        "agent*: I will switch over at night.",
    ]


def test_output_that_quotes_a_refusal_is_not_the_persons_word(claude: Claude) -> None:
    claude.person("Find the phrase.")
    claude.works("c1", f"found: {REFUSED}Use pnpm here.")
    (sent,) = claude.answers("Found.")
    assert [line for line in sent if line.startswith("user: ")] == ["user: Find the phrase."]


def test_a_message_that_the_person_took_back_is_not_sent(claude: Claude) -> None:
    claude.person("Hello.")
    claude.answers("Hi. What shall I build?")
    before = claude.last
    claude.person("Build it with Postgres.")
    claude.works("c1", "postgres installed")
    claude.user("[Request interrupted by user]")
    # The person goes back to the answer and writes the message anew.
    claude.hook("UserPromptSubmit", prompt="Build it with SQLite.")
    claude.user("Build it with SQLite.", origin={"kind": "human"}, parent=before)
    assert claude.answers("Built with SQLite.") == [
        [
            "agent: Hi. What shall I build?",
            "user: Build it with SQLite.",
            "agent*: Built with SQLite.",
        ]
    ]


def test_after_going_back_the_person_answers_the_message_they_went_back_to(
    claude: Claude,
) -> None:
    claude.person("What are the options?")
    claude.answers("Either disk or memory.")
    before = claude.last
    claude.person("Tell me about memory.")
    claude.answers("Memory is lost on restart.")
    claude.hook("UserPromptSubmit", prompt="The first one.")
    claude.user("The first one.", origin={"kind": "human"}, parent=before)
    assert claude.answers("Disk it is.") == [
        ["agent: Either disk or memory.", "user: The first one.", "agent*: Disk it is."]
    ]


def test_an_unknown_parent_takes_nothing_back(claude: Claude) -> None:
    claude.person("Hello.")
    claude.answers("Hi.")
    claude.person("Use Postgres.")
    claude.user("[Request interrupted by user]")
    claude.hook("UserPromptSubmit", prompt="And add an index.")
    claude.user("And add an index.", origin={"kind": "human"}, parent="a record nobody wrote")
    assert claude.answers("Done.") == [
        ["agent: Hi.", "user: Use Postgres.", "user: And add an index.", "agent*: Done."]
    ]


# --- the answer comes together with the question ---------------------------------


def test_the_message_before_is_not_added_when_the_agent_spoke_first(claude: Claude) -> None:
    claude.person("Look around.")
    claude.answers("I looked around.")
    claude.user("The nightly run is red", origin={"kind": "task-notification"})
    claude.says("The nightly run is red because of the clock. Shall I fix it?")
    claude.queued("Yes, but only the clock.")
    assert claude.answers("The clock is fixed.") == [
        [
            "call received_message",
            "result: The nightly run is red",
            "agent: The nightly run is red because of the clock. Shall I fix it?",
            "user: Yes, but only the clock.",
            "agent*: The clock is fixed.",
        ]
    ]


def test_the_message_before_is_kept_only_until_the_session_ends(claude: Claude) -> None:
    claude.person("Hello.")
    claude.answers("A secret answer.")
    assert "A secret answer." in claude.kept_text()
    claude.hook("SessionEnd")
    assert "A secret answer." not in claude.kept_text()


@pytest.mark.parametrize("event", ["SessionReset", "SessionStart"])
def test_a_cleared_conversation_forgets_the_message_before(tmp_path: Path, event: str) -> None:
    talk = Talk(tmp_path, "opencode")
    talk.hook("UserPromptSubmit", prompt="Disk or memory?")
    talk.hook("assistant", response="Disk.")
    talk.hook("Stop")
    talk.hook(event, **({"source": "clear"} if event == "SessionStart" else {}))
    talk.new_rounds()
    talk.hook("UserPromptSubmit", prompt="Yes.")
    talk.hook("assistant", response="Yes what?")
    talk.hook("Stop")
    assert talk.new_rounds() == [["user: Yes.", "agent*: Yes what?"]]


def test_a_host_without_a_file_sends_the_message_before_too(tmp_path: Path) -> None:
    talk = Talk(tmp_path, "opencode")
    talk.hook("UserPromptSubmit", prompt="Where do we keep the cache?")
    talk.hook("assistant", response="On disk or in memory. Disk survives a restart.")
    talk.hook("Stop")
    assert talk.new_rounds() == [
        [
            "user: Where do we keep the cache?",
            "agent*: On disk or in memory. Disk survives a restart.",
        ]
    ]
    talk.hook("UserPromptSubmit", prompt="The first.")
    talk.hook("assistant", response="Disk.")
    talk.hook("Stop")
    assert talk.new_rounds() == [
        [
            "agent: On disk or in memory. Disk survives a restart.",
            "user: The first.",
            "agent*: Disk.",
        ]
    ]


def test_an_interrupted_turn_without_a_file_has_one_final_message(tmp_path: Path) -> None:
    talk = Talk(tmp_path, "openclaw")
    talk.hook("UserPromptSubmit", prompt="Start the server.")
    talk.hook("assistant", response="Starting it.")
    talk.hook("UserPromptSubmit", prompt="On port 9000.")
    talk.hook("assistant", response="It runs on port 9000.")
    talk.hook("agent_end")
    assert talk.new_rounds() == [
        [
            "user: Start the server.",
            "agent: Starting it.",
            "user: On port 9000.",
            "agent*: It runs on port 9000.",
        ]
    ]


def test_an_answer_given_before_the_last_words_is_not_final(tmp_path: Path) -> None:
    talk = Talk(tmp_path, "openclaw")
    talk.hook("UserPromptSubmit", prompt="Start the server.")
    talk.hook("assistant", response="Starting it.")
    talk.hook("UserPromptSubmit", prompt="On port 9000.")
    talk.hook("agent_end")
    assert talk.new_rounds() == [
        [
            "user: Start the server.",
            "agent: Starting it.",
            "user: On port 9000.",
            "agent*: Session completed",
        ]
    ]


# --- Codex -----------------------------------------------------------------------


class Codex(Talk):
    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path, "codex")
        self.turn = ""

    def write(self, **item: Any) -> None:
        if self.turn:
            passed = item.setdefault("internal_chat_message_metadata_passthrough", {})
            passed["turn_id"] = self.turn
        row = {"timestamp": "2026-12-07T00:00:00Z", "type": "response_item", "payload": item}
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def person(self, text: str, turn: str) -> None:
        self.turn = turn
        self.hook("UserPromptSubmit", prompt=text, turn_id=turn)
        self.write(
            type="message",
            role="user",
            content=[{"type": "input_text", "text": text}],
            internal_chat_message_metadata_passthrough={"content_item_kinds": ["user.text"]},
        )

    def says(self, text: str, phase: str = "final_answer") -> None:
        content = [{"type": "output_text", "text": text}]
        self.write(type="message", role="assistant", phase=phase, content=content)

    def works(self, call_id: str, result: str = "ok") -> None:
        self.write(type="function_call", call_id=call_id, name="shell", arguments="{}")
        self.write(type="function_call_output", call_id=call_id, output=result)

    def stop(self, answer: str, turn: str) -> list[list[str]]:
        self.hook("Stop", last_assistant_message=answer, turn_id=turn)
        return self.new_rounds()


def test_a_codex_stop_in_the_background_takes_only_its_own_turn(tmp_path: Path) -> None:
    codex = Codex(tmp_path)
    codex.person("First question.", "t1")
    codex.works("c1", "first output")
    codex.says("First answer.")
    codex.person("Second question.", "t2")
    codex.works("c2", "second output")

    assert codex.stop("First answer.", "t1") == [
        [
            "user: First question.",
            "call shell",
            "result: first output",
            "agent*: First answer.",
        ]
    ]
    assert codex.stop("First answer.", "t1") == []
    codex.says("Second answer.")
    assert codex.stop("Second answer.", "t2") == [
        [
            "agent: First answer.",
            "user: Second question.",
            "call shell",
            "result: second output",
            "agent*: Second answer.",
        ]
    ]


def test_a_codex_turn_that_was_aborted_stays_in_the_next_round(tmp_path: Path) -> None:
    codex = Codex(tmp_path)
    codex.person("Write the tests first.", "t1")
    codex.says("I start with the parser tests.", phase="commentary")
    codex.works("c1", "2 tests")
    codex.person("For the parser only.", "t2")
    codex.says("The parser tests are ready.")
    assert codex.stop("The parser tests are ready.", "t2") == [
        [
            "user: Write the tests first.",
            "agent: I start with the parser tests.",
            "call shell",
            "result: 2 tests",
            "user: For the parser only.",
            "agent*: The parser tests are ready.",
        ]
    ]


def test_a_codex_stop_does_not_take_a_turn_that_is_not_its_own(tmp_path: Path) -> None:
    """The file may lag behind the hook: then the turn is taken from the hooks."""
    codex = Codex(tmp_path)
    codex.person("First question.", "t1")
    codex.says("First answer.")
    codex.stop("First answer.", "t1")
    codex.hook("UserPromptSubmit", prompt="Second question.", turn_id="t2")
    codex.person("Third question.", "t3")
    assert codex.stop("Second answer.", "t2") == [
        ["agent: First answer.", "user: Second question.", "agent*: Second answer."]
    ]


def test_messages_of_other_codex_agents_are_not_the_persons(tmp_path: Path) -> None:
    codex = Codex(tmp_path)
    codex.person("Ask a helper to count the files.", "t1")
    codex.write(
        type="agent_message",
        author="/root/helper",
        recipient="/root",
        content=[{"type": "input_text", "text": "There are 12 files."}],
    )
    codex.says("Twelve files.")
    assert codex.stop("Twelve files.", "t1") == [
        [
            "user: Ask a helper to count the files.",
            "call received_message",
            "result: There are 12 files.",
            "agent*: Twelve files.",
        ]
    ]


def test_rounds_that_come_in_separate_files_answer_each_other(tmp_path: Path) -> None:
    """A host may write every turn into a file of its own."""
    codex = Codex(tmp_path)
    codex.path = tmp_path / "one.jsonl"
    codex.person("Disk or memory?", "t1")
    codex.says("Disk is safer, memory is faster. Which one?")
    codex.stop("Disk is safer, memory is faster. Which one?", "t1")
    codex.path = tmp_path / "two.jsonl"
    codex.person("The safer one.", "t2")
    codex.says("Disk.")
    assert codex.stop("Disk.", "t2") == [
        [
            "agent: Disk is safer, memory is faster. Which one?",
            "user: The safer one.",
            "agent*: Disk.",
        ]
    ]


# --- the other hosts share the same cut --------------------------------------------


def _rows(target: str, turn: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """The same conversation as each host writes it down."""
    rows: list[dict[str, Any]] = []
    for who, text in turn:
        person = who == "user"
        block = {"type": "text", "text": text}
        if target == "antigravity":
            rows.append({"role": who, "content": text})
        elif target == "cursor":
            rows.append({"role": who, "message": {"content": [block]}})
        elif target == "windsurf":
            rows.append(
                {"type": "user_input", "user_response": text}
                if person
                else {"type": "planner_response", "response": text}
            )
        elif target == "copilot":
            kind = "user.message" if person else "assistant.message"
            rows.append({"type": kind, "data": {"content": text}})
        elif target == "kiro":
            data = {"content": [{"kind": "text", "data": text}]}
            rows.append({"kind": "Prompt" if person else "AssistantMessage", "data": data})
        elif target == "cline":
            rows.append({"role": who, "content": [block]})
        elif target == "factory-droid":
            rows.append({"type": "message", "message": {"role": who, "content": [block]}})
    return rows


_ENDS = {"copilot": "agentStop", "windsurf": "post_cascade_response_with_transcript"}


@pytest.mark.parametrize(
    "target",
    ["antigravity", "cursor", "windsurf", "copilot", "factory-droid", "kiro", "cline"],
)
def test_every_host_cuts_its_file_the_same_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    talk = Talk(tmp_path, target)
    written: list[dict[str, Any]] = []

    def write(*turn: tuple[str, str]) -> None:
        for row in _rows(target, list(turn)):
            if target == "factory-droid":
                row["id"] = str(len(written) + 1)
                if written:
                    row["parentId"] = written[-1]["id"]
            written.append(row)
        text = (
            json.dumps(written)
            if target == "cline"
            else "".join(json.dumps(row) + "\n" for row in written)
        )
        talk.path.write_text(text, encoding="utf-8")

    end = _ENDS.get(target, "TaskComplete" if target == "cline" else "Stop")
    talk.hook("UserPromptSubmit", prompt="Where do we keep the cache?")
    write(("user", "Where do we keep the cache?"), ("assistant", "Disk or memory?"))
    talk.hook(end)
    assert talk.new_rounds() == [["user: Where do we keep the cache?", "agent*: Disk or memory?"]]
    talk.hook(end)
    assert talk.new_rounds() == []

    talk.hook("UserPromptSubmit", prompt="The first.")
    write(("user", "The first."), ("assistant", "I start with the disk."))
    talk.hook("UserPromptSubmit", prompt="Not under /home.")
    write(("user", "Not under /home."), ("assistant", "The cache is in /var."))
    talk.hook(end)
    assert talk.new_rounds() == [
        [
            "agent: Disk or memory?",
            "user: The first.",
            "agent: I start with the disk.",
            "user: Not under /home.",
            "agent*: The cache is in /var.",
        ]
    ]


def test_the_old_kiro_store_is_cut_the_same_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("KIRO_HOME", str(tmp_path / "none"))
    monkeypatch.setenv("KIRO_DATA_DIR", str(tmp_path))
    talk = Talk(tmp_path, "kiro")
    table = "conversations_" + "v" + "2"
    history: list[dict[str, Any]] = []

    def write(question: str, answer: str) -> None:
        history.append(
            {
                "user": {"content": {"Prompt": {"prompt": question}}},
                "assistant": {"content": {"Response": {"content": answer}}} if answer else {},
            }
        )
        with sqlite3.connect(tmp_path / "data.sqlite3") as store:
            store.execute(f"CREATE TABLE IF NOT EXISTS {table} (conversation_id, value)")
            store.execute(f"DELETE FROM {table}")
            store.execute(
                f"INSERT INTO {table} VALUES (?, ?)",
                (SESSION, json.dumps({"history": history})),
            )

    talk.hook("UserPromptSubmit", prompt="Disk or memory?", transcript_path="")
    write("Disk or memory?", "Which one do you want?")
    talk.hook("Stop", transcript_path="")
    talk.new_rounds()
    talk.hook("UserPromptSubmit", prompt="Disk.", transcript_path="")
    write("Disk.", "")
    talk.hook("UserPromptSubmit", prompt="Under /var.", transcript_path="")
    write("Under /var.", "It is under /var.")
    talk.hook("Stop", transcript_path="")
    assert talk.new_rounds() == [
        [
            "agent: Which one do you want?",
            "user: Disk.",
            "user: Under /var.",
            "agent*: It is under /var.",
        ]
    ]


def test_the_place_of_the_last_round_belongs_to_one_session(tmp_path: Path) -> None:
    claude = Claude(tmp_path)
    claude.person("Disk or memory?")
    claude.answers("Which one?")
    other = Talk(tmp_path)
    other.config = replace(claude.config)
    other._seen = claude._seen
    other.path = tmp_path / "another.jsonl"
    other.hook("UserPromptSubmit", session_id="session-2", prompt="Hello.")
    other.hook("Stop", session_id="session-2", last_assistant_message="Hi.")
    assert other.new_rounds() == [["user: Hello.", "agent*: Hi."]]
