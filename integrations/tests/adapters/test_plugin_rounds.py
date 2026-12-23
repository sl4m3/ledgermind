"""The rounds that the JavaScript plugins of OpenCode, KiloCode and OpenClaw produce.

Every test plays a conversation against a plugin with a stand-in for its host, hands the
calls that the plugin made to the real bridge, and reads the rounds that were queued.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from .test_conversation_rounds import (
    Talk,
    _offline,  # noqa: F401  (rounds stay in the queue here too)
)

ADAPTERS = Path(__file__).parents[2] / "src" / "ledgermind_integrations" / "adapters"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or os.name == "nt",
    reason="the plugins run in node, and their stand-in bridge is a POSIX script",
)

# The current plugin API: hooks, a stream of events and a way to look up a session.
OPENCODE = """
import plugin from './plugin.mjs'
const hooks = {}, queue = [], parents = { child: 's1' }
let wake = () => {}
async function* subscribe({ signal }) {
  while (!signal.aborted) {
    if (!queue.length) { await new Promise((resolve) => { wake = resolve }); continue }
    const { event, handled } = queue.shift()
    yield event
    handled()
  }
}
const hook = async (name, callback) => { hooks[name] = callback }
await plugin.setup({
  location: { directory: '/workspace' },
  session: { hook, get: async ({ sessionID }) => ({ id: sessionID, parentID: parents[sessionID] }) },
  tool: { hook },
  event: { subscribe },
})
const happens = (type, sessionID, data = {}) => new Promise((handled) => {
  queue.push({ event: { type, data: { sessionID, ...data } }, handled })
  wake()
})
let count = 0
const person = async (text, sessionID = 's1') => {
  await hooks.prompt({ sessionID, messageID: `m${++count}`, prompt: { text } })
  await happens('session.execution.started', sessionID)
}
const steer = (text) => hooks.prompt({ sessionID: 's1', messageID: `m${++count}`, prompt: { text } })
const says = (text, sessionID = 's1') =>
  happens('session.text.ended', sessionID, { assistantMessageID: `m${++count}`, ordinal: 0, text })
const ends = (sessionID = 's1') => happens('session.execution.succeeded', sessionID)
const interrupted = () => happens('session.execution.interrupted', 's1', { reason: 'user' })
const host = async (text) => {
  await happens('session.synthetic', 's1', { text })
  await happens('session.execution.started', 's1')
}
"""

# The former plugin API, which KiloCode still has: every message comes in parts.
LEGACY = """
import { LedgerMindPlugin } from './plugin.mjs'
const parents = { child: 's1' }
const client = { session: { get: async ({ path }) => ({ data: { parentID: parents[path.id] } }) } }
const plugin = await LedgerMindPlugin({ directory: '/workspace', client })
const happens = (type, properties) => plugin.event({ event: { type, properties } })
let count = 0
const sends = async (texts, sessionID = 's1') => {
  const messageID = `m${++count}`
  const parts = texts.map((part) => ({ type: 'text', messageID, sessionID, ...part }))
  await plugin['chat.message']({ sessionID }, { message: { id: messageID, role: 'user' }, parts })
  // The host announces the person's own message like any other.
  await happens('message.updated', { info: { id: messageID, role: 'user', sessionID } })
  for (const part of parts) await happens('message.part.updated', { part })
}
const person = (text, sessionID) => sends([{ text }], sessionID)
const steer = person
const says = (text, sessionID = 's1') => happens('message.part.updated', {
  part: { type: 'text', messageID: `m${++count}`, sessionID, text },
})
const ends = (sessionID = 's1') => happens('session.idle', { sessionID })
const interrupted = ends
const host = (text) => sends([{ text, synthetic: true }])
"""

OPENCLAW = """
import plugin from './plugin.mjs'
const hooks = {}
plugin.register({ on: (name, callback) => { hooks[name] = callback } })
const starts = (event, ctx = {}) => hooks.before_prompt_build(event, { sessionKey: 's1', ...ctx })
const person = (prompt) => starts({ prompt }, { trigger: 'user' })
const says = (text) => hooks.llm_output({
  assistantTexts: [text],
  lastAssistant: { role: 'assistant', content: [{ type: 'text', text }], usage: { input: 7 } },
}, { sessionKey: 's1' })
const ends = () => hooks.agent_end({ success: true }, { sessionKey: 's1' })
"""

HOSTS = {
    "opencode": ("opencode/ledgermind.js", OPENCODE),
    "kilocode": ("opencode/ledgermind.js", LEGACY),
    "openclaw": ("openclaw/index.js", OPENCLAW),
}


def play(tmp_path: Path, target: str, talk: str) -> list[list[str]]:
    """Play *talk* against the plugin of *target*; the rounds that came out of it."""

    asset, stand_in = HOSTS[target]
    calls = tmp_path / "calls.tsv"
    command = tmp_path / "bridge"
    command.write_text(
        f'#!/bin/sh\nprintf \'%s\\t%s\\n\' "$5" "$(cat)" >> {json.dumps(str(calls))}\n'
        "printf '{}'\n",
        encoding="utf-8",
    )
    command.chmod(0o700)
    plugin = (ADAPTERS / asset).read_text(encoding="utf-8")
    (tmp_path / "plugin.mjs").write_text(
        plugin.replace('"__LEDGERMIND_COMMAND__"', json.dumps(str(command)))
        .replace('"__LEDGERMIND_CONFIG__"', '"config.json"')
        .replace(
            'import { definePluginEntry } from "openclaw/plugin-sdk/plugin-entry"',
            "const definePluginEntry = (entry) => entry",
        ),
        encoding="utf-8",
    )
    script = tmp_path / "talk.mjs"
    script.write_text(f"{stand_in}\n{talk}\nprocess.exit(0)\n", encoding="utf-8")
    subprocess.run(
        [str(shutil.which("node")), str(script)],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    bridge = Talk(tmp_path, target)
    for line in calls.read_text(encoding="utf-8").splitlines():
        event, payload = line.split("\t", 1)
        bridge.hook(event, **{"transcript_path": "", **json.loads(payload)})
    return bridge.new_rounds()


@pytest.mark.parametrize("target", ["opencode", "kilocode", "openclaw"])
def test_the_agents_question_comes_with_the_answer(tmp_path: Path, target: str) -> None:
    assert play(
        tmp_path,
        target,
        """
        await person('Where do we store the queue?')
        await says('Disk or memory?')
        await ends()
        await person('Disk.')
        await says('It is stored on disk.')
        await ends()
        """,
    ) == [
        ["user: Where do we store the queue?", "agent*: Disk or memory?"],
        ["agent: Disk or memory?", "user: Disk.", "agent*: It is stored on disk."],
    ]


@pytest.mark.parametrize("target", ["opencode", "kilocode"])
def test_the_persons_words_are_never_the_answer(tmp_path: Path, target: str) -> None:
    assert play(
        tmp_path,
        target,
        """
        await person('Only touch the parser.')
        await interrupted()
        await person('Go on.')
        await says('The parser is done.')
        await ends()
        """,
    ) == [
        ["user: Only touch the parser.", "agent*: Session completed"],
        ["user: Go on.", "agent*: The parser is done."],
    ]


@pytest.mark.parametrize("target", ["opencode", "kilocode"])
def test_an_answer_in_the_middle_of_the_work_keeps_its_question(
    tmp_path: Path, target: str
) -> None:
    assert play(
        tmp_path,
        target,
        """
        await person('Rename the module.')
        await says('Shall I rename the tests too?')
        await steer('Yes.')
        await says('Both are renamed.')
        await ends()
        """,
    ) == [
        [
            "user: Rename the module.",
            "agent: Shall I rename the tests too?",
            "user: Yes.",
            "agent*: Both are renamed.",
        ]
    ]


@pytest.mark.parametrize("target", ["opencode", "kilocode"])
def test_a_subagent_is_not_asked_by_the_person(tmp_path: Path, target: str) -> None:
    assert play(
        tmp_path,
        target,
        """
        await person('Find every caller.', 'child')
        await says('Three callers.', 'child')
        await ends('child')
        """,
    ) == [
        ["user: -", "call received_message", "result: Find every caller.", "agent*: Three callers."]
    ]


@pytest.mark.parametrize("target", ["opencode", "kilocode"])
def test_words_of_the_host_are_not_the_persons(tmp_path: Path, target: str) -> None:
    assert play(
        tmp_path,
        target,
        """
        await person('Look for dead code.')
        await says('A subagent is looking.')
        await ends()
        await host('The subagent has found two files.')
        await says('Two files are unused. Shall I delete them?')
        await ends()
        await person('Only the older one.')
        await says('Deleted.')
        await ends()
        """,
    ) == [
        ["user: Look for dead code.", "agent*: A subagent is looking."],
        [
            "user: -",
            "call received_message",
            "result: The subagent has found two files.",
            "agent*: Two files are unused. Shall I delete them?",
        ],
        [
            "agent: Two files are unused. Shall I delete them?",
            "user: Only the older one.",
            "agent*: Deleted.",
        ],
    ]


def test_what_the_host_adds_to_a_message_is_left_out(tmp_path: Path) -> None:
    assert play(
        tmp_path,
        "kilocode",
        """
        await sends([
          { text: 'Follow @style.md here.' },
          { text: 'Called the Read tool: use tabs', synthetic: true },
          { text: 'shown to the person only', ignored: true },
        ])
        await says('It follows the guide.')
        await ends()
        """,
    ) == [["user: Follow @style.md here.", "agent*: It follows the guide."]]


@pytest.mark.parametrize(
    "ctx",
    [
        {"trigger": "heartbeat"},
        {"trigger": "cron"},
        {"trigger": "user", "inputProvenance": {"kind": "inter_session"}},
        {"trigger": "user", "inputProvenance": {"kind": "internal_system"}},
    ],
)
def test_openclaw_tells_who_began_the_turn(tmp_path: Path, ctx: dict[str, object]) -> None:
    assert play(
        tmp_path,
        "openclaw",
        f"""
        await starts({{ prompt: 'Check the inbox.' }}, {json.dumps(ctx)})
        await says('Nothing new.')
        await ends()
        """,
    ) == [["user: -", "call received_message", "result: Check the inbox.", "agent*: Nothing new."]]


def test_openclaw_takes_the_persons_own_words(tmp_path: Path) -> None:
    assert play(
        tmp_path,
        "openclaw",
        """
        await starts(
          { prompt: '[earlier messages] Use tabs.', currentUserMessage: 'Use tabs.' },
          { trigger: 'user', inputProvenance: { kind: 'external_user' } },
        )
        await says('Tabs it is.')
        await ends()
        """,
    ) == [["user: Use tabs.", "agent*: Tabs it is."]]


def test_work_that_no_prompt_began_is_a_round_of_its_own(tmp_path: Path) -> None:
    talk = Talk(tmp_path, "openclaw")
    talk.hook("UserPromptSubmit", prompt="Fix the build.")
    talk.hook("agent_end", last_assistant_message="Fixed.")
    assert talk.new_rounds() == [["user: Fix the build.", "agent*: Fixed."]]

    # The host went on by itself after it had reported the end of the turn.
    call = {"tool_name": "shell", "tool_use_id": "c1"}
    talk.hook("PreToolUse", **call, tool_input={"command": "make lint"})
    talk.hook("PostToolUse", **call, tool_response="clean")
    talk.hook("agent_end", last_assistant_message="The linter passes too.")
    assert talk.new_rounds() == [
        ["user: -", "call shell", "result: clean", "agent*: The linter passes too."]
    ]

    # An answer that comes once more is not new work.
    talk.hook("agent_end", last_assistant_message="The linter passes too.")
    talk.hook("assistant", response="The linter passes too.")
    talk.hook("agent_end")
    assert talk.new_rounds() == []
