from __future__ import annotations

import pytest

from ledgermind_integrations.host_hook_timeouts import (
    HOST_HOOK_MARGIN_SECONDS,
    HOST_HOOK_TIMEOUTS,
    hook_budget_seconds,
    host_hook_events,
    host_hook_timeout,
)


def test_budget_keeps_a_margin_below_the_host_timeout() -> None:
    assert hook_budget_seconds("claude-code", "PreToolUse") == 4.0
    assert hook_budget_seconds("claude-code", "UserPromptSubmit") == 59.0
    assert hook_budget_seconds("claude-code", "SessionEnd") == 2.0
    assert hook_budget_seconds("codex", "Stop") == 599.0


def test_unknown_event_or_target_has_no_budget() -> None:
    assert hook_budget_seconds("claude-code", "NoSuchEvent") is None
    assert host_hook_timeout("opencode", "PreToolUse") is None


def test_each_target_lists_every_event_once_with_a_timeout_above_the_margin() -> None:
    for target, rows in HOST_HOOK_TIMEOUTS.items():
        events = [event for event, _ in rows]
        assert len(events) == len(set(events)), target
        assert all(timeout > HOST_HOOK_MARGIN_SECONDS for _, timeout in rows), target


def test_registration_rows_use_the_same_name_for_host_and_bridge_events() -> None:
    rows = host_hook_events("cursor")
    assert rows[0] == ("sessionStart", "sessionStart", 5)
    assert all(host == bridge for host, bridge, _ in rows)


def test_registration_refuses_a_target_without_a_table_row() -> None:
    with pytest.raises(ValueError, match="no host hook timeouts"):
        host_hook_events("opencode")
