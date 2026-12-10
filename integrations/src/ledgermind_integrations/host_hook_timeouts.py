"""Host hook timeouts: the one table that hook registration and the bridge budgets read.

Each value is the timeout, in seconds, that the host enforces for one hook event. The event
name is the string the host passes to ``integration-hook --event``; for every shipped target
the host event name and the bridge event name are the same string.
"""

from __future__ import annotations

from collections.abc import Mapping

# A hook must return this long before the host kills it, so bridge budgets keep a margin.
HOST_HOOK_MARGIN_SECONDS = 1.0

HOST_HOOK_TIMEOUTS: Mapping[str, tuple[tuple[str, int], ...]] = {
    "codex": (
        ("SessionStart", 5),
        ("UserPromptSubmit", 60),
        ("PreToolUse", 5),
        ("PostToolUse", 5),
        ("PostCompact", 5),
        ("Stop", 600),
        ("SessionEnd", 3),
    ),
    "claude-code": (
        ("SessionStart", 5),
        ("UserPromptSubmit", 60),
        ("PreToolUse", 5),
        ("PostToolUse", 5),
        ("PostToolUseFailure", 5),
        ("PostCompact", 5),
        ("Stop", 60),
        ("SessionEnd", 3),
    ),
    "factory-droid": (
        ("SessionStart", 5),
        ("UserPromptSubmit", 60),
        ("PreToolUse", 5),
        ("PostToolUse", 5),
        ("PostCompact", 5),
        ("Stop", 60),
        ("SessionEnd", 3),
    ),
    "antigravity": (
        ("SessionStart", 5),
        ("PreInvocation", 60),
        ("PreToolUse", 5),
        ("PostToolUse", 5),
        ("Stop", 60),
    ),
    "cursor": (
        ("sessionStart", 5),
        ("beforeSubmitPrompt", 60),
        ("preToolUse", 5),
        ("postToolUse", 5),
        ("afterAgentResponse", 5),
        ("stop", 60),
    ),
    "copilot": (
        ("sessionStart", 5),
        ("userPromptSubmitted", 60),
        ("preToolUse", 5),
        ("postToolUse", 5),
        ("preCompact", 5),
        ("agentStop", 60),
        ("sessionEnd", 3),
    ),
    "windsurf": (
        ("pre_user_prompt", 60),
        ("pre_run_command", 5),
        ("post_run_command", 5),
        ("pre_write_code", 5),
        ("post_write_code", 5),
        ("pre_mcp_tool_use", 5),
        ("post_mcp_tool_use", 5),
        ("post_cascade_response_with_transcript", 60),
    ),
    "kiro": (
        ("SessionStart", 5),
        ("UserPromptSubmit", 60),
        ("PreToolUse", 5),
        ("PostToolUse", 5),
        ("Stop", 60),
    ),
    "cline": (
        ("TaskStart", 5),
        ("UserPromptSubmit", 60),
        ("PreToolUse", 5),
        ("PostToolUse", 5),
        ("PreCompact", 5),
        ("TaskComplete", 60),
    ),
}


def host_hook_events(target: str) -> tuple[tuple[str, str, int], ...]:
    """Return the (host event, bridge event, timeout) rows that registration writes."""
    rows = HOST_HOOK_TIMEOUTS.get(target)
    if rows is None:
        raise ValueError(f"no host hook timeouts for integration target: {target}")
    return tuple((event, event, timeout) for event, timeout in rows)


def host_hook_timeout(target: str, event: str) -> int | None:
    """Return the host timeout for one event, or None when the table has no such row."""
    for name, timeout in HOST_HOOK_TIMEOUTS.get(target, ()):
        if name == event:
            return timeout
    return None


def hook_budget_seconds(target: str, event: str) -> float | None:
    """Return how long a hook may run: host timeout minus the margin, None when unknown."""
    timeout = host_hook_timeout(target, event)
    return None if timeout is None else float(timeout) - HOST_HOOK_MARGIN_SECONDS


__all__ = [
    "HOST_HOOK_MARGIN_SECONDS",
    "HOST_HOOK_TIMEOUTS",
    "hook_budget_seconds",
    "host_hook_events",
    "host_hook_timeout",
]
