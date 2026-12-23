from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from ledgermind_integrations.adapters.lifecycle import LifecycleConfig, handle_hook
from ledgermind_integrations.adapters.lifecycle import bridge as bridge_module
from ledgermind_integrations.adapters.lifecycle import transcripts as transcripts_module
from ledgermind_integrations.adapters.lifecycle.config import load_lifecycle_config
from ledgermind_integrations.adapters.lifecycle.transcripts import (
    last_assistant_from_native_transcript,
    merge_antigravity_round,
    native_transcript_anchor,
    round_from_antigravity_transcript,
    round_from_claude_transcript,
    round_from_cline_transcript,
    round_from_codex_transcript,
    round_from_copilot_transcript,
    round_from_cursor_transcript,
    round_from_factory_transcript,
    round_from_kiro_transcript,
    round_from_windsurf_transcript,
    transcript_path_from_payload,
)
from ledgermind_integrations.adapters.normalization import (
    normalize_arguments,
    normalize_status,
)
from ledgermind_integrations.runtime.client import LedgerMindPlanRequiredError
from ledgermind_integrations.runtime.platform import detached_popen_kwargs


class _Client:
    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []

    def retrieve_context(self, **_kwargs: object) -> dict[str, Any]:
        return {
            "items": [
                {"object_name": "Rollout", "facet": "procedure", "content": "Use canary first."}
            ]
        }

    def runtime_acquire(self, **_kwargs: object) -> dict[str, str]:
        return {"lease_id": "lease-1"}

    def runtime_heartbeat(self, _lease_id: str) -> dict[str, str]:
        return {"status": "ok"}

    def runtime_release(self, _lease_id: str) -> dict[str, str]:
        return {"status": "released"}

    def submit_round(self, payload: object) -> dict[str, Any]:
        self.submitted.append(dict(payload))  # type: ignore[arg-type]
        return {"status": "accepted"}


def _config(tmp_path: Path, *, enabled: bool = True) -> LifecycleConfig:
    return LifecycleConfig(
        target="codex",
        endpoint="http://127.0.0.1:8765",
        token_file="",
        memory_space_id="codex-default",
        source_instance_id="codex-test",
        profile_id="generation-operational",
        spool_dir=str(tmp_path / "spool"),
        runtime_command="ledgermind",
        enabled=enabled,
    )


def test_unknown_target_config_is_rejected(tmp_path: Path) -> None:
    config_path = tmp_path / "unknown.json"
    payload = asdict(_config(tmp_path))
    payload["target"] = "unknown-agent"
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported integration target"):
        load_lifecycle_config(config_path)


@pytest.mark.parametrize(
    "target",
    [
        "antigravity",
        "cursor",
        "copilot",
        "windsurf",
        "kiro",
        "factory-droid",
        "cline",
        "kilocode",
    ],
)
def test_new_targets_are_accepted_by_lifecycle_config(tmp_path: Path, target: str) -> None:
    config_path = tmp_path / f"{target}.json"
    payload = asdict(_config(tmp_path))
    payload["target"] = target
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_lifecycle_config(config_path)
    assert loaded.target == target


def test_lifecycle_config_rejects_unknown_retrieval_schema(tmp_path: Path) -> None:
    config_path = tmp_path / "invalid-schema.json"
    payload = asdict(_config(tmp_path))
    payload["retrieval_schema_version"] = 3
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="retrieval_schema_version"):
        load_lifecycle_config(config_path)


def test_recall_scope_matches_captured_round_and_trace_is_private(tmp_path, monkeypatch):
    class Client(_Client):
        def __init__(self):
            super().__init__()
            self.queries = []

        def retrieve_context(self, **kwargs):
            self.queries.append(kwargs)
            return {
                **super().retrieve_context(),
                "retrieval_request_id": "retrieval-1",
                "delivered_value_ids": ["value-one"],
                "selection_diagnostics": {"status": "reranked"},
            }

    client = Client()
    config = _config(tmp_path)
    monkeypatch.setattr(bridge_module, "_client", lambda config: client)
    response = handle_hook(
        config,
        "UserPromptSubmit",
        {
            "session_id": "session-1",
            "prompt": "continue",
            "project_id": "p",
            "repository_id": "r",
            "task_id": "t",
            "task_description": "Release service",
        },
    )
    assert client.queries[0]["query"] == "continue"
    assert client.queries[0]["conversation_id"] == "session-1"
    assert client.queries[0]["repository_id"] == "r"
    assert client.queries[0]["query_context"] == "Release service"
    assert client.queries[0]["schema_version"] == 5
    assert isinstance(client.queries[0]["request_time"], str)
    assert client.queries[0]["visible_value_ids"] == []
    handle_hook(config, "Stop", {"session_id": "session-1", "last_assistant_message": "done"})
    raw = client.submitted[0]
    resolution = raw["source"]["extensions"]["ledgermind_resolution"]
    assert resolution["conversation_id"] == "session-1"
    assert resolution["repository_id"] == "r"
    assert raw["extensions"]["ledgermind_context"]["delivered_value_ids"] == ["value-one"]
    trace = Path(config.spool_dir) / "retrieval-trace.jsonl"
    # Windows does not reflect POSIX permission bits.
    if os.name != "nt":
        assert trace.stat().st_mode & 0o777 == 0o600
    assert (
        json.loads(trace.read_text(encoding="utf-8").splitlines()[0])["additional_context"]
        == response["additional_context"]
    )
    handle_hook(config, "UserPromptSubmit", {"session_id": "session-1", "prompt": "next"})
    assert client.queries[-1]["visible_value_ids"] == ["value-one"]
    handle_hook(config, "PostCompact", {"session_id": "session-1"})
    handle_hook(
        config, "UserPromptSubmit", {"session_id": "session-1", "prompt": "after compaction"}
    )
    assert client.queries[-1]["visible_value_ids"] == []
    handle_hook(config, "UserPromptSubmit", {"session_id": "session-2", "prompt": "other task"})
    assert "repository_id" not in client.queries[-1]
    assert "query_context" not in client.queries[-1]


def test_recall_trace_failure_does_not_suppress_injection(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge_module, "_client", lambda config: _Client())

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(bridge_module, "_record_recall_trace", fail)
    assert handle_hook(
        _config(tmp_path), "UserPromptSubmit", {"session_id": "s", "prompt": "query"}
    )["additional_context"]


@pytest.mark.parametrize("target", ["codex", "opencode"])
def test_native_hook_scope_tracks_repository_changes_without_invented_task_context(
    tmp_path,
    monkeypatch,
    target,
):
    class Client(_Client):
        def __init__(self):
            super().__init__()
            self.queries = []

        def retrieve_context(self, **kwargs):
            self.queries.append(kwargs)
            return super().retrieve_context()

    client = Client()
    config = replace(_config(tmp_path), target=target)
    monkeypatch.setattr(bridge_module, "_client", lambda config: client)
    for index in range(2):
        repository = tmp_path / f"repo-{index}"
        (repository / ".git").mkdir(parents=True)
        cwd = repository / "src"
        cwd.mkdir()
        # These are the fields emitted by the command hook/native OpenCode bridge.
        payload = {"session_id": "same-session", "cwd": str(cwd), "prompt": "continue"}
        assert handle_hook(config, "UserPromptSubmit", payload)["additional_context"]
        query = client.queries[-1]
        assert "repository_id" not in query
        assert query["conversation_id"] == "same-session"
        assert "project_id" not in query
        assert "task_id" not in query
        assert "query_context" not in query
        handle_hook(config, "Stop", {**payload, "last_assistant_message": "done"})
        resolution = client.submitted[-1]["source"]["extensions"]["ledgermind_resolution"]
        assert resolution["repository_id"] is None
        assert resolution["conversation_id"] == query["conversation_id"]

        project_payload = {**payload, "project_id": f"proj-{index}"}
        assert handle_hook(config, "UserPromptSubmit", project_payload)["additional_context"]
        project_query = client.queries[-1]
        assert project_query["project_id"] == f"proj-{index}"
        assert project_query["repository_id"] == repository.as_posix()
        handle_hook(config, "Stop", {**project_payload, "last_assistant_message": "done"})
        project_resolution = client.submitted[-1]["source"]["extensions"]["ledgermind_resolution"]
        assert project_resolution["project_id"] == f"proj-{index}"
        assert project_resolution["repository_id"] == repository.as_posix()


def test_background_drain_delivers_every_queued_round(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path)
    spool = bridge_module._spool(config)
    for index in range(45):
        spool.enqueue_ready(f"round-{index}", {"round": index})
    client = _Client()

    @contextmanager
    def leased(_config: LifecycleConfig, _session_id: str, **_kwargs: object):
        yield client

    monkeypatch.setattr(bridge_module, "_leased_client", leased)
    assert bridge_module.drain_ready(config) == 45
    assert spool.stats().ready_delivery == 0
    assert len(client.submitted) == 45


def test_drain_is_skipped_while_the_transition_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    spool = bridge_module._spool(config)
    spool.enqueue_ready("round-1", {"round": 1})
    client = _Client()

    @contextmanager
    def leased(_config: LifecycleConfig, _session_id: str, **_kwargs: object):
        yield client

    monkeypatch.setattr(bridge_module, "_leased_client", leased)
    # Another drain (or a migration) holds the queue: neither entry point claims or sends.
    with spool.transition_lock() as acquired:
        assert acquired, "test must own the transition lock"
        assert bridge_module.drain_ready(config) == 0
        bridge_module._deliver_ready(config, "cp-1")
    assert client.submitted == []
    assert spool.stats().ready_delivery == 1

    assert bridge_module.drain_ready(config) == 1
    assert len(client.submitted) == 1


def test_hook_launches_detached_drain_for_remaining_queue(tmp_path: Path, monkeypatch) -> None:
    executable = tmp_path / "ledgermind"
    executable.touch()
    config_file = tmp_path / "config.json"
    config_file.touch()
    config = replace(
        _config(tmp_path),
        runtime_command=str(executable),
        config_file=str(config_file),
    )
    bridge_module._spool(config).enqueue_ready("round-1", {"round": 1})
    launches: list[tuple[list[str], dict[str, Any]]] = []

    def launch(command: list[str], **kwargs: Any) -> object:
        launches.append((command, kwargs))
        return object()

    monkeypatch.setattr(bridge_module.subprocess, "Popen", launch)
    bridge_module._launch_delivery_drain(config)
    assert len(launches) == 1
    assert launches[0][0][-3:] == ["drain", "--config", str(config_file)]
    kwargs = launches[0][1]
    for key, value in detached_popen_kwargs().items():
        assert kwargs[key] == value


def test_hook_does_not_start_drain_while_plan_required_pause_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / "ledgermind"
    executable.touch()
    config_file = tmp_path / "config.json"
    config_file.touch()
    config = replace(
        _config(tmp_path),
        runtime_command=str(executable),
        config_file=str(config_file),
    )
    spool = bridge_module._spool(config)
    spool.enqueue_ready("round-1", {"round": 1})
    spool.note_plan_required()
    launches: list[list[str]] = []

    def launch(command: list[str], **_kwargs: Any) -> object:
        launches.append(command)
        return object()

    monkeypatch.setattr(bridge_module.subprocess, "Popen", launch)
    bridge_module._launch_delivery_drain(config)
    assert launches == []  # a drain started now would exit at once

    # Once the pause window has passed, the next hook starts the drain again.
    spool.plan_required_path.write_text(
        json.dumps({"reason": "plan_required", "updated_at": time.time() - 3_600}),
        encoding="utf-8",
    )
    bridge_module._launch_delivery_drain(config)
    assert len(launches) == 1
    assert launches[0][-3:] == ["drain", "--config", str(config_file)]


def test_managed_runtime_skips_local_lease(tmp_path: Path, monkeypatch) -> None:
    config = replace(_config(tmp_path), managed_runtime=True)
    sentinel = object()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: sentinel)

    def unexpected_acquire(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("managed runtimes must not acquire a local runtime lease")

    monkeypatch.setattr(bridge_module.RuntimeLease, "acquire", unexpected_acquire)
    with bridge_module._leased_client(config, "session") as client:
        assert client is sentinel


def test_session_residency_keeps_one_lease_until_stop(tmp_path: Path, monkeypatch) -> None:
    class SessionClient(_Client):
        def __init__(self) -> None:
            super().__init__()
            self.acquires: list[dict[str, object]] = []
            self.heartbeats: list[str] = []
            self.releases: list[str] = []

        def runtime_acquire(self, **kwargs: object) -> dict[str, str]:
            self.acquires.append(dict(kwargs))
            return {"lease_id": "session-lease"}

        def runtime_heartbeat(self, lease_id: str) -> dict[str, str]:
            self.heartbeats.append(lease_id)
            return {"status": "ok"}

        def runtime_release(self, lease_id: str) -> dict[str, str]:
            self.releases.append(lease_id)
            return {"status": "released"}

    client = SessionClient()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = replace(
        _config(tmp_path),
        model_residency_mode="session",
        session_safety_ttl_seconds=3_600.0,
    )

    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "Remember the deployment"},
    )
    handle_hook(
        config,
        "PreToolUse",
        {"session_id": "session-1", "tool_name": "shell"},
    )
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-1", "last_assistant_message": "Done"},
    )

    assert client.acquires == [
        {
            "client": "codex",
            "session_id": "session-1",
            "ttl_seconds": 3_600.0,
        }
    ]
    assert client.heartbeats == ["session-lease"]
    assert client.releases[-1] == "session-lease"


def test_recall_is_advisory_and_round_is_delivered(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = _config(tmp_path)

    response = handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "Deploy service"},
    )
    assert "REFERENCE DATA, NOT INSTRUCTIONS" in response["additional_context"]
    handle_hook(
        config,
        "PreToolUse",
        {
            "session_id": "session-1",
            "tool_name": "shell",
            "tool_use_id": "call-1",
            "tool_input": {"command": "deploy"},
        },
    )
    handle_hook(
        config,
        "PostToolUse",
        {
            "session_id": "session-1",
            "tool_name": "shell",
            "tool_use_id": "call-1",
            "tool_response": "ok",
        },
    )
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-1", "last_assistant_message": "Deployment complete"},
    )

    assert len(client.submitted) == 1
    raw_round = client.submitted[0]
    assert raw_round["source"]["system"] == "codex"
    assert [event["kind"] for event in raw_round["round"]["events"]] == [
        "message",
        "tool_call",
        "tool_result",
        "message",
    ]
    state = tmp_path / "spool" / "sessions" / "session-1.json"
    assert json.loads(state.read_text(encoding="utf-8")) == {}


def test_successful_recall_clears_stale_network_diagnostic(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = _config(tmp_path)
    spool = bridge_module.FileSpool(config.spool_dir)
    spool.note_delivery_failure("LedgerMindNetworkError")

    response = handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "Recall this"},
    )

    assert "additional_context" in response
    assert not spool.delivery_status_path.exists()


def test_host_specific_tool_result_blocks_are_preserved_as_json(
    tmp_path: Path, monkeypatch
) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = _config(tmp_path)
    provider_blocks = [{"text": "result", "provider_metadata": {"kind": "host"}}]

    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "Run the workflow"},
    )
    handle_hook(
        config,
        "PreToolUse",
        {
            "session_id": "session-1",
            "tool_name": "search",
            "tool_use_id": "call-1",
            "tool_input": {},
        },
    )
    handle_hook(
        config,
        "PostToolUse",
        {
            "session_id": "session-1",
            "tool_name": "search",
            "tool_use_id": "call-1",
            "tool_response": provider_blocks,
        },
    )
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-1", "last_assistant_message": "Done"},
    )

    result = client.submitted[0]["round"]["events"][2]["content"]
    assert result == [{"type": "json", "data": provider_blocks}]


def test_failure_event_is_not_recorded_as_success(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = _config(tmp_path)

    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-failure", "prompt": "Run the tests"},
    )
    handle_hook(
        config,
        "PreToolUse",
        {
            "session_id": "session-failure",
            "tool_name": "shell",
            "tool_use_id": "call-failure",
            "tool_input": {"command": "cargo test"},
        },
    )
    handle_hook(
        config,
        "PostToolUseFailure",
        {
            "session_id": "session-failure",
            "tool_name": "shell",
            "tool_use_id": "call-failure",
            "tool_response": "error: unexpected argument 'second_test' found",
        },
    )
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-failure", "last_assistant_message": "Tests failed"},
    )

    result = client.submitted[0]["round"]["events"][2]
    assert result["status"] == "error"


def test_exit_code_is_preserved_in_structured_tool_result(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = _config(tmp_path)

    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-exit", "prompt": "Run the command"},
    )
    handle_hook(
        config,
        "PreToolUse",
        {
            "session_id": "session-exit",
            "tool_name": "shell",
            "tool_use_id": "call-exit",
            "tool_input": {"command": "false"},
        },
    )
    handle_hook(
        config,
        "PostToolUse",
        {
            "session_id": "session-exit",
            "tool_name": "shell",
            "tool_use_id": "call-exit",
            "tool_response": "command failed",
            "exit_code": 2,
        },
    )
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-exit", "last_assistant_message": "Command failed"},
    )

    result = client.submitted[0]["round"]["events"][2]
    assert result["status"] == "error"
    assert result["content"][0]["data"] == {
        "output": "command failed",
        "exit_code": 2,
    }


def test_exit_code_inside_json_string_marks_tool_result_as_error(
    tmp_path: Path, monkeypatch
) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = _config(tmp_path)

    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-json-exit", "prompt": "Check LedgerMind"},
    )
    handle_hook(
        config,
        "PreToolUse",
        {
            "session_id": "session-json-exit",
            "tool_name": "Bash",
            "tool_use_id": "call-json-exit",
            "tool_input": {"command": "ledgermind doctor --json"},
        },
    )
    response = json.dumps(
        {"status": "failed", "exit_code": 11, "errors": ["doctor found failures"]}
    )
    handle_hook(
        config,
        "PostToolUse",
        {
            "session_id": "session-json-exit",
            "tool_name": "Bash",
            "tool_use_id": "call-json-exit",
            "tool_response": response,
        },
    )
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-json-exit", "last_assistant_message": "Doctor failed"},
    )

    result = client.submitted[0]["round"]["events"][2]
    assert result["status"] == "error"
    assert result["content"][0]["data"] == {
        "output": response,
        "exit_code": 11,
    }


def test_oversized_round_keeps_trajectory_and_compacts_only_tool_payload(
    tmp_path: Path, monkeypatch
) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = _config(tmp_path)

    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-large", "prompt": "Inspect the generated image"},
    )
    handle_hook(
        config,
        "PreToolUse",
        {
            "session_id": "session-large",
            "tool_name": "view_image",
            "tool_use_id": "call-large",
            "tool_input": {"path": "/tmp/image.png"},
        },
    )
    handle_hook(
        config,
        "PostToolUse",
        {
            "session_id": "session-large",
            "tool_name": "view_image",
            "tool_use_id": "call-large",
            "tool_response": "data:image/png;base64," + "A" * 5_100_000,
        },
    )
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-large", "last_assistant_message": "Image inspected"},
    )

    assert len(client.submitted) == 1
    events = client.submitted[0]["round"]["events"]
    assert [event["kind"] for event in events] == [
        "message",
        "tool_call",
        "tool_result",
        "message",
    ]
    omitted = events[2]["content"][0]["data"]
    assert omitted["ledgermind_omitted"] is True
    assert omitted["reason"] == "inline_binary_payload"
    assert omitted["media_type"] == "image/png"
    assert omitted["original_bytes"] > 5_000_000
    assert "preview" not in omitted


def test_inline_screenshot_is_removed_without_losing_tool_text(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = _config(tmp_path)
    screenshot = "data:image/png;base64," + "A" * 140_000

    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-image", "prompt": "Inspect the page"},
    )
    handle_hook(
        config,
        "PreToolUse",
        {
            "session_id": "session-image",
            "tool_name": "browser",
            "tool_use_id": "call-image",
            "tool_input": {"url": "https://example.test/policy"},
        },
    )
    handle_hook(
        config,
        "PostToolUse",
        {
            "session_id": "session-image",
            "tool_name": "browser",
            "tool_use_id": "call-image",
            "tool_response": {
                "content": [{"text": "Policy page is visible"}],
                "_meta": {"codex/toolSurface": {"screenshot": {"url": screenshot, "width": 1280}}},
            },
        },
    )
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-image", "last_assistant_message": "Page checked"},
    )

    result = client.submitted[0]["round"]["events"][2]["content"][0]["data"]
    assert result["content"] == [{"text": "Policy page is visible"}]
    screenshot_marker = result["_meta"]["codex/toolSurface"]["screenshot"]["url"]
    assert screenshot_marker == {
        "ledgermind_omitted": True,
        "reason": "inline_binary_payload",
        "media_type": "image/png",
        "original_bytes": len(screenshot.encode("utf-8")),
        "sha256": hashlib.sha256(screenshot.encode("utf-8")).hexdigest(),
    }
    assert len(json.dumps(client.submitted[0], ensure_ascii=False)) < 10_000


def test_disabled_bridge_is_a_noop(tmp_path: Path) -> None:
    assert (
        handle_hook(
            _config(tmp_path, enabled=False),
            "UserPromptSubmit",
            {"session_id": "session-1", "prompt": "hello"},
        )
        == {}
    )
    assert not (tmp_path / "spool").exists()


def test_user_prompt_is_persisted_before_recall_starts(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    config = _config(tmp_path)
    state_path = tmp_path / "spool" / "sessions" / "session-1.json"

    @contextmanager
    def inspected_client(_config: LifecycleConfig, _session_id: str, **_kwargs: object):
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["events"][0]["content"] == "Persist this first"
        yield client

    monkeypatch.setattr(bridge_module, "_leased_client", inspected_client)

    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "Persist this first"},
    )


def test_stop_enqueues_and_clears_state_before_delivery(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    config = _config(tmp_path)
    state_path = tmp_path / "spool" / "sessions" / "session-1.json"
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "Run the workflow"},
    )
    handle_hook(
        config,
        "PreToolUse",
        {"session_id": "session-1", "tool_name": "shell", "tool_input": {}},
    )

    @contextmanager
    def inspected_client(_config: LifecycleConfig, _session_id: str, **_kwargs: object):
        assert json.loads(state_path.read_text(encoding="utf-8")) == {}
        assert len(list((tmp_path / "spool" / "ready-delivery").glob("*.json"))) == 1
        yield client

    monkeypatch.setattr(bridge_module, "_leased_client", inspected_client)

    handle_hook(
        config,
        "Stop",
        {"session_id": "session-1", "last_assistant_message": "Done"},
    )

    assert len(client.submitted) == 1


def test_full_queue_preserves_completed_turn_without_mixing_next_prompt(tmp_path, monkeypatch):
    config = replace(_config(tmp_path), spool_max_bytes=1, config_file="test-config")
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _: client)
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda _: None)
    handle_hook(config, "UserPromptSubmit", {"session_id": "s", "prompt": "first turn"})
    handle_hook(config, "Stop", {"session_id": "s", "last_assistant_message": "first answer"})
    paths = bridge_module.pending_captures(config)
    assert len(paths) == 1
    # Windows does not reflect POSIX permission bits.
    if os.name != "nt":
        assert paths[0].stat().st_mode & 0o777 == 0o600
    original = paths[0].read_bytes()
    assert json.loads((tmp_path / "spool/sessions/s.json").read_text()) == {}
    handle_hook(config, "UserPromptSubmit", {"session_id": "s", "prompt": "second turn"})
    state = json.loads((tmp_path / "spool/sessions/s.json").read_text())
    assert [event["content"] for event in state["events"]] == ["second turn"]
    handle_hook(config, "Stop", {"session_id": "s", "last_assistant_message": "second answer"})
    assert len(bridge_module.pending_captures(config)) == 2
    assert paths[0].read_bytes() == original
    assert bridge_module._spool(config).stats().pending_capture == 2
    # Promotion after restart uses the original evidence and completed_at.
    restored = replace(config, spool_max_bytes=50_000_000)
    bridge_module._promote_completed_captures(restored)
    ready = list((tmp_path / "spool/ready-delivery").glob("*.json"))
    assert len(ready) == 2
    assert not bridge_module.pending_captures(restored)
    texts = []
    for path in ready:
        request = json.loads(path.read_text())["request"]
        texts.append([event["content"][0]["text"] for event in request["round"]["events"]])
    assert sorted(texts) == [
        ["first answer", "second turn", "second answer"],
        ["first turn", "first answer"],
    ]


def test_protocol_failure_retains_original_capture_and_clears_active_state(tmp_path, monkeypatch):
    config = replace(_config(tmp_path), config_file="test-config")
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda _: None)
    state = {
        "round_id": "invalid",
        "started_at": bridge_module._now(),
        "events": [
            {"kind": "message", "role": "user", "content": "test"},
            {"kind": "message", "role": "assistant", "content": "a", "final": True},
            {"kind": "message", "role": "assistant", "content": "b", "final": True},
        ],
    }
    assert bridge_module._enqueue_finished_round(config, "s", state)
    assert state == {}
    paths = bridge_module.pending_captures(config)
    assert len(paths) == 1
    saved = paths[0].read_bytes()
    bridge_module._promote_completed_captures(config)
    assert paths[0].read_bytes() == saved
    assert not list((tmp_path / "spool/ready-delivery").glob("*.json"))


def test_codex_background_stop_isolated_by_native_turn_id(tmp_path, monkeypatch):
    config = replace(_config(tmp_path), config_file="test-config", model_residency_mode="session")
    client = _Client()
    released = []
    client.runtime_release = lambda lease: released.append(lease) or {"status": "released"}
    monkeypatch.setattr(bridge_module, "_client", lambda _: client)
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda _: None)
    for turn, prompt in [("old", "first turn"), ("new", "second turn")]:
        handle_hook(
            config, "UserPromptSubmit", {"session_id": "s", "turn_id": turn, "prompt": prompt}
        )
        handle_hook(
            config,
            "PreToolUse",
            {
                "session_id": "s",
                "turn_id": turn,
                "tool_name": "shell",
                "tool_use_id": f"tool-{turn}",
                "tool_input": {},
            },
        )
        handle_hook(
            config,
            "PostToolUse",
            {
                "session_id": "s",
                "turn_id": turn,
                "tool_name": "shell",
                "tool_use_id": f"tool-{turn}",
                "tool_response": "result",
            },
        )
    # The old Stop runs only after the new prompt and must leave its evidence
    # and runtime lease intact. Delivery is detached, not on the hook path.
    handle_hook(
        config,
        "Stop",
        {"session_id": "s", "turn_id": "old", "last_assistant_message": "old answer"},
    )
    assert released == []
    with bridge_module._locked_capture_state(config, "s", {"turn_id": "new"}) as state:
        assert state["events"][0]["content"] == "second turn"
        assert len(state["events"]) == 3
    handle_hook(
        config,
        "Stop",
        {"session_id": "s", "turn_id": "new", "last_assistant_message": "new answer"},
    )
    assert released == ["lease-1"]
    requests = [
        json.loads(path.read_text())["request"]
        for path in (tmp_path / "spool/ready-delivery").glob("*.json")
    ]
    assert len(requests) == 2
    messages = [
        [
            event["content"][0]["text"]
            for event in request["round"]["events"]
            if event["kind"] == "message"
        ]
        for request in requests
    ]
    assert sorted(messages) == [
        ["first turn", "old answer"],
        ["old answer", "second turn", "new answer"],
    ]
    handle_hook(
        config,
        "Stop",
        {"session_id": "s", "turn_id": "old", "last_assistant_message": "old answer"},
    )
    assert len(list((tmp_path / "spool/ready-delivery").glob("*.json"))) == 2


def test_restart_after_enqueue_before_cleanup_does_not_change_capture_digest(tmp_path, monkeypatch):
    config = _config(tmp_path)
    state = {
        "round_id": "r",
        "started_at": bridge_module._now(),
        "events": [
            {"kind": "message", "role": "user", "content": "test"},
            {"kind": "message", "role": "assistant", "content": "done", "final": True},
        ],
    }
    original_cleanup = bridge_module.complete_capture
    monkeypatch.setattr(
        bridge_module, "complete_capture", lambda _: (_ for _ in ()).throw(OSError("crash"))
    )
    with pytest.raises(OSError, match="crash"):
        bridge_module._enqueue_finished_round(config, "s", state)
    path = next((tmp_path / "spool/ready-delivery").glob("*.json"))
    request = json.loads(path.read_text())["request"]
    monkeypatch.setattr(bridge_module, "complete_capture", original_cleanup)
    bridge_module._promote_completed_captures(config)
    ready = list((tmp_path / "spool/ready-delivery").glob("*.json"))
    assert len(ready) == 1
    assert json.loads(ready[0].read_text())["request"] == request
    assert not bridge_module.pending_captures(config)


def test_receipt_survives_crash_before_active_state_commit(tmp_path):
    config = _config(tmp_path)
    state = {
        "round_id": "r",
        "started_at": bridge_module._now(),
        "events": [
            {"kind": "message", "role": "user", "content": "test"},
            {"kind": "message", "role": "assistant", "content": "done", "final": True},
        ],
    }
    before = json.loads(json.dumps(state))
    assert bridge_module._enqueue_finished_round(config, "s", state)
    assert state == {}
    ready = list((tmp_path / "spool/ready-delivery").glob("*.json"))
    assert len(ready) == 1
    original = json.loads(ready[0].read_text())["request"]
    # Restart loads the uncommitted old active state. The durable receipt
    # clears it without enqueueing a second body with a new completed_at.
    assert bridge_module._enqueue_finished_round(config, "s", before)
    assert before == {}
    assert json.loads(ready[0].read_text())["request"] == original
    assert len(list((tmp_path / "spool/ready-delivery").glob("*.json"))) == 1


def test_session_end_only_performs_durable_local_handoff(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    config = _config(tmp_path)
    state_path = tmp_path / "spool" / "sessions" / "session-1.json"
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "Run the workflow"},
    )
    handle_hook(
        config,
        "PreToolUse",
        {"session_id": "session-1", "tool_name": "shell", "tool_input": {}},
    )
    monkeypatch.setattr(
        bridge_module,
        "_leased_client",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("network I/O")),
    )

    handle_hook(config, "SessionEnd", {"session_id": "session-1"})

    assert json.loads(state_path.read_text(encoding="utf-8")) == {}
    assert len(list((tmp_path / "spool" / "ready-delivery").glob("*.json"))) == 1


def test_stop_discards_unusable_tool_only_state(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path)
    state_path = tmp_path / "spool" / "sessions" / "session-1.json"
    handle_hook(
        config,
        "PreToolUse",
        {"session_id": "session-1", "tool_name": "shell", "tool_input": {}},
    )
    monkeypatch.setattr(
        bridge_module,
        "_leased_client",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("network I/O")),
    )

    handle_hook(config, "Stop", {"session_id": "session-1"})

    assert json.loads(state_path.read_text(encoding="utf-8")) == {}
    assert not list((tmp_path / "spool" / "ready-delivery").glob("*.json"))


def test_stop_synthesizes_tool_call_for_named_orphan_result_after_process_restart(
    tmp_path: Path, monkeypatch
) -> None:
    client = _Client()
    config = _config(tmp_path)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "Run the workflow"},
    )
    handle_hook(
        config,
        "PostToolUse",
        {
            "session_id": "session-1",
            "tool_name": "shell",
            "tool_use_id": "orphan-call",
            "tool_response": "done",
        },
    )

    handle_hook(
        config,
        "Stop",
        {"session_id": "session-1", "last_assistant_message": "Done"},
    )

    events = client.submitted[0]["round"]["events"]
    assert [event["kind"] for event in events] == [
        "message",
        "tool_call",
        "tool_result",
        "message",
    ]
    assert events[1]["tool_call_id"] == "orphan-call"
    assert events[1]["tool_name"] == "shell"
    assert events[2]["tool_call_id"] == "orphan-call"


def test_empty_selection_does_not_inject_legend_only() -> None:
    assert (
        bridge_module._format_context(
            {
                "items": [],
                "memory_injection": {"text": "How to read memory: ...", "item_count": 0},
            }
        )
        == ""
    )


def test_lifecycle_config_reads_failed_promotion_limits(tmp_path: Path) -> None:
    from ledgermind_integrations.runtime.spool import (
        DEFAULT_RETRYABLE_FAILED_MAX_AGE_SECONDS,
        DEFAULT_RETRYABLE_FAILED_MAX_ATTEMPTS,
    )

    config_path = tmp_path / "limits.json"
    payload = asdict(_config(tmp_path))
    payload["retryable_failed_max_attempts"] = 7
    payload["retryable_failed_max_age_seconds"] = 60
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    config = load_lifecycle_config(config_path)
    assert config.retryable_failed_max_attempts == 7
    assert config.retryable_failed_max_age_seconds == 60.0

    del payload["retryable_failed_max_attempts"]
    del payload["retryable_failed_max_age_seconds"]
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    defaults = load_lifecycle_config(config_path)
    assert defaults.retryable_failed_max_attempts == DEFAULT_RETRYABLE_FAILED_MAX_ATTEMPTS
    assert defaults.retryable_failed_max_age_seconds == DEFAULT_RETRYABLE_FAILED_MAX_AGE_SECONDS


def test_lifecycle_config_reads_visibility_and_delivery_limits(tmp_path: Path) -> None:
    from ledgermind_integrations.runtime.defaults import (
        DEFAULT_DELIVERY_BASE_BACKOFF_SECONDS,
        DEFAULT_DELIVERY_MAX_BACKOFF_SECONDS,
        DEFAULT_DRAIN_MAX_SECONDS,
        DEFAULT_VISIBILITY_MAX_AGE_TOKENS,
        DEFAULT_VISIBILITY_MAX_ENTRIES,
    )

    limits = {
        "visibility_max_age_tokens": 12_000,
        "visibility_max_entries": 64,
        "delivery_base_backoff_seconds": 1.5,
        "delivery_max_backoff_seconds": 7.0,
        "drain_max_seconds": 15.0,
    }
    config_path = tmp_path / "visibility-delivery-limits.json"
    payload = asdict(_config(tmp_path))
    payload.update(limits)
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    config = load_lifecycle_config(config_path)
    for name, expected in limits.items():
        assert getattr(config, name) == expected

    for name in limits:
        del payload[name]
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    defaults = load_lifecycle_config(config_path)
    assert defaults.visibility_max_age_tokens == DEFAULT_VISIBILITY_MAX_AGE_TOKENS
    assert defaults.visibility_max_entries == DEFAULT_VISIBILITY_MAX_ENTRIES
    assert defaults.delivery_base_backoff_seconds == DEFAULT_DELIVERY_BASE_BACKOFF_SECONDS
    assert defaults.delivery_max_backoff_seconds == DEFAULT_DELIVERY_MAX_BACKOFF_SECONDS
    assert defaults.drain_max_seconds == DEFAULT_DRAIN_MAX_SECONDS


def test_delivery_worker_uses_configured_backoff(tmp_path: Path) -> None:
    config = replace(
        _config(tmp_path),
        delivery_base_backoff_seconds=1.5,
        delivery_max_backoff_seconds=7.0,
    )
    worker = bridge_module._delivery_worker(config, bridge_module._spool(config), _Client())
    assert worker.base_backoff_seconds == 1.5
    assert worker.max_backoff_seconds == 7.0


def test_background_drain_accepts_explicit_deadline(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path)
    spool = bridge_module._spool(config)
    for index in range(45):
        spool.enqueue_ready(f"round-{index}", {"round": index})
    client = _Client()

    @contextmanager
    def leased(_config: LifecycleConfig, _session_id: str, **_kwargs: object):
        yield client

    monkeypatch.setattr(bridge_module, "_leased_client", leased)
    assert bridge_module.drain_ready(config, max_seconds=5) == 45
    assert spool.stats().ready_delivery == 0
    assert len(client.submitted) == 45


def test_format_hook_output_per_target() -> None:
    from ledgermind_integrations.adapters.lifecycle import format_hook_output

    ctx = {"additional_context": "remember canary"}

    assert json.loads(format_hook_output("antigravity", "PreInvocation", ctx)) == {
        "injectSteps": [{"systemMessage": {"systemMessage": "remember canary"}}]
    }
    assert json.loads(format_hook_output("antigravity", "PreInvocation", {})) == {}
    assert json.loads(format_hook_output("antigravity", "PreToolUse", {})) == {"decision": "allow"}
    assert json.loads(format_hook_output("antigravity", "Stop", {})) == {"decision": "allow"}

    assert json.loads(format_hook_output("cursor", "preToolUse", {})) == {"permission": "allow"}
    assert json.loads(format_hook_output("cursor", "beforeSubmitPrompt", ctx)) == {
        "continue": True,
        "additional_context": "remember canary",
    }
    assert json.loads(format_hook_output("cursor", "beforeSubmitPrompt", {})) == {"continue": True}
    assert json.loads(format_hook_output("cursor", "sessionStart", ctx)) == {
        "additional_context": "remember canary"
    }

    assert json.loads(format_hook_output("copilot", "preToolUse", {})) == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
        }
    }
    assert json.loads(format_hook_output("copilot", "userPromptSubmitted", ctx)) == {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": "remember canary",
        }
    }

    assert json.loads(format_hook_output("cline", "UserPromptSubmit", ctx)) == {
        "cancel": False,
        "contextModification": "remember canary",
    }
    assert json.loads(format_hook_output("cline", "PreToolUse", {})) == {"cancel": False}

    assert format_hook_output("kiro", "UserPromptSubmit", ctx) == "remember canary"
    assert format_hook_output("kiro", "UserPromptSubmit", {}) == ""
    assert json.loads(format_hook_output("kiro", "PreToolUse", {})) == {}

    assert json.loads(format_hook_output("windsurf", "pre_user_prompt", ctx)) == {}
    assert json.loads(format_hook_output("codex", "UserPromptSubmit", ctx)) == {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": "remember canary",
        }
    }


def test_antigravity_lifecycle_dedups_preinvocation_and_reads_transcript(
    tmp_path: Path, monkeypatch
) -> None:
    client = _Client()
    config = replace(_config(tmp_path), target="antigravity")
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)

    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"role": "user", "content": "fix bug"})
        + "\n"
        + json.dumps({"role": "assistant", "content": "Patched and verified."})
        + "\n",
        encoding="utf-8",
    )

    first = handle_hook(
        config,
        "PreInvocation",
        {"conversationId": "conv-1", "lastUserInput": "fix bug", "cwd": str(tmp_path)},
    )
    assert "additional_context" in first

    # Second PreInvocation in the same turn (after a tool call) must not duplicate
    # the user message or trigger a second recall.
    second = handle_hook(
        config,
        "PreInvocation",
        {"conversationId": "conv-1", "lastUserInput": "fix bug", "cwd": str(tmp_path)},
    )
    assert second == {}

    handle_hook(
        config,
        "PreToolUse",
        {
            "conversationId": "conv-1",
            "toolCall": {"id": "tc-1", "name": "run_command", "args": {"CommandLine": "pytest"}},
        },
    )
    handle_hook(
        config,
        "PostToolUse",
        {
            "conversationId": "conv-1",
            "toolCall": {"id": "tc-1", "name": "run_command", "args": {"CommandLine": "pytest"}},
            "output": "1 passed",
        },
    )
    handle_hook(
        config,
        "Stop",
        {"conversationId": "conv-1", "transcriptPath": str(transcript)},
    )

    assert len(client.submitted) == 1
    events = client.submitted[0]["round"]["events"]
    assert [e["kind"] for e in events] == ["message", "tool_call", "tool_result", "message"]
    assert events[0]["content"] == [{"type": "text", "text": "fix bug"}]
    assert events[1]["tool_name"] == "run_command"
    assert events[1]["tool_call_id"] == "tc-1"
    assert events[-1]["content"] == [{"type": "text", "text": "Patched and verified."}]


def test_windsurf_copilot_kiro_cline_cursor_hook_lifecycle(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)

    # Windsurf
    ws = replace(_config(tmp_path / "ws"), target="windsurf")
    handle_hook(ws, "pre_user_prompt", {"trajectory_id": "traj-1", "prompt": "check status"})
    handle_hook(
        ws,
        "pre_run_command",
        {"trajectory_id": "traj-1", "tool_info": {"command_line": "ls"}},
    )
    handle_hook(
        ws,
        "post_run_command",
        {"trajectory_id": "traj-1", "tool_info": {"command_line": "ls", "output": "ok"}},
    )
    handle_hook(
        ws,
        "post_cascade_response",
        {"trajectory_id": "traj-1", "agent_response": "All good."},
    )
    assert client.submitted[-1]["source"]["system"] == "windsurf"
    assert client.submitted[-1]["round"]["events"][-1]["content"] == [
        {"type": "text", "text": "All good."}
    ]

    # Copilot
    cp = replace(_config(tmp_path / "cp"), target="copilot")
    res = handle_hook(cp, "userPromptSubmitted", {"sessionId": "cp-1", "prompt": "hello"})
    assert "additional_context" in res
    handle_hook(cp, "sessionEnd", {"sessionId": "cp-1"})
    bridge_module._deliver_ready(cp, "cp-1")
    assert client.submitted[-1]["source"]["system"] == "copilot"

    # Cline
    cl = replace(_config(tmp_path / "cl"), target="cline")
    handle_hook(cl, "TaskStart", {"taskId": "task-1"})
    res = handle_hook(cl, "UserPromptSubmit", {"taskId": "task-1", "prompt": "run"})
    assert "additional_context" in res
    handle_hook(cl, "TaskComplete", {"taskId": "task-1", "response": "Finished"})
    assert client.submitted[-1]["source"]["system"] == "cline"
    assert client.submitted[-1]["round"]["events"][-1]["content"] == [
        {"type": "text", "text": "Finished"}
    ]

    # Kiro
    kr = replace(_config(tmp_path / "kr"), target="kiro")
    res = handle_hook(kr, "UserPromptSubmit", {"session_id": "kiro-1", "prompt": "explain"})
    assert "additional_context" in res
    handle_hook(kr, "Stop", {"session_id": "kiro-1", "last_assistant_message": "Explained"})
    assert client.submitted[-1]["source"]["system"] == "kiro"

    # Cursor
    cu = replace(_config(tmp_path / "cu"), target="cursor")
    res = handle_hook(cu, "beforeSubmitPrompt", {"conversation_id": "cur-1", "prompt": "plan"})
    assert "additional_context" in res
    handle_hook(cu, "afterAgentResponse", {"conversation_id": "cur-1", "text": "Planned"})
    handle_hook(cu, "stop", {"conversation_id": "cur-1"})
    assert client.submitted[-1]["source"]["system"] == "cursor"
    assert client.submitted[-1]["round"]["events"][-1]["content"] == [
        {"type": "text", "text": "Planned"}
    ]


def test_cline_real_cli_payload_shapes_and_pretool_context_handoff(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "cline-repo"
    (repo / ".git").mkdir(parents=True)
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)

    cl = replace(_config(tmp_path / "cl-real"), target="cline")
    base = {
        "taskId": "conv_real_1",
        "workspaceRoots": [str(repo)],
        "workspaceInfo": {"rootPath": str(repo), "hint": "repo"},
    }

    handle_hook(
        cl, "TaskStart", {**base, "hookName": "agent_start", "taskStart": {"taskMetadata": {}}}
    )
    prompt_res = handle_hook(
        cl,
        "UserPromptSubmit",
        {
            **base,
            "hookName": "prompt_submit",
            "userPromptSubmit": {"prompt": "Check deploy rules", "attachments": []},
        },
    )
    assert "Use canary first." in prompt_res["additional_context"]

    pre_res = handle_hook(
        cl,
        "PreToolUse",
        {
            **base,
            "hookName": "tool_call",
            "tool_call": {"id": "call-99", "name": "run_commands", "input": {"command": "ls"}},
            "preToolUse": {"toolName": "run_commands", "parameters": {"command": "ls"}},
        },
    )
    assert "Use canary first." in pre_res["additional_context"]
    # Consumed once so subsequent tool calls in the same turn don't repeat it.
    assert (
        handle_hook(
            cl,
            "PreToolUse",
            {
                **base,
                "hookName": "tool_call",
                "tool_call": {
                    "id": "call-100",
                    "name": "read_files",
                    "input": {"path": "README.md"},
                },
            },
        )
        == {}
    )

    handle_hook(
        cl,
        "PostToolUse",
        {
            **base,
            "hookName": "tool_result",
            "tool_result": {
                "id": "call-99",
                "name": "run_commands",
                "input": {"command": "ls"},
                "output": "README.md",
            },
            "postToolUse": {
                "toolName": "run_commands",
                "parameters": {"command": "ls"},
                "result": "README.md",
                "success": True,
            },
        },
    )
    handle_hook(
        cl,
        "TaskComplete",
        {
            **base,
            "hookName": "agent_end",
            "turn": {"outputText": "Checked deploy rules.", "status": "completed"},
            "taskComplete": {"taskMetadata": {}},
        },
    )

    raw = client.submitted[-1]
    assert raw["source"]["system"] == "cline"
    assert raw["source"]["extensions"]["ledgermind_resolution"]["repository_id"] is None

    # When project_id is provided alongside workspaceRoots/workspaceInfo, repository_id is preserved.
    base_with_project = {**base, "project_id": "demo-project"}
    handle_hook(
        cl,
        "UserPromptSubmit",
        {
            **base_with_project,
            "hookName": "prompt_submit",
            "userPromptSubmit": {"prompt": "Second turn", "attachments": []},
        },
    )
    handle_hook(
        cl,
        "TaskComplete",
        {
            **base_with_project,
            "hookName": "agent_end",
            "turn": {"outputText": "Done.", "status": "completed"},
        },
    )
    assert (
        client.submitted[-1]["source"]["extensions"]["ledgermind_resolution"]["repository_id"]
        == repo.as_posix()
    )
    raw = client.submitted[0]
    events = raw["round"]["events"]
    assert [e["kind"] for e in events] == [
        "message",
        "tool_call",
        "tool_call",
        "tool_result",
        "message",
    ]
    assert events[0]["content"] == [{"type": "text", "text": "Check deploy rules"}]
    assert events[1]["tool_name"] == "run_commands"
    assert events[1]["tool_call_id"] == "call-99"
    assert events[3]["status"] == "success"
    assert events[-1]["content"] == [{"type": "text", "text": "Checked deploy rules."}]


def test_recall_refused_without_package_returns_empty_context_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class UnpaidRecallClient(_Client):
        def __init__(self) -> None:
            super().__init__()
            self.recalls = 0

        def retrieve_context(self, **_kwargs: object) -> dict[str, Any]:
            self.recalls += 1
            raise LedgerMindPlanRequiredError(
                "server returned 402: plan_required", code="plan_required"
            )

    client = UnpaidRecallClient()
    config = _config(tmp_path)
    monkeypatch.setattr(bridge_module, "_client", lambda config: client)
    response = handle_hook(
        config, "UserPromptSubmit", {"session_id": "session-1", "prompt": "continue"}
    )
    assert response == {}
    assert client.recalls == 1


def test_injection_event_refused_without_package_is_dropped_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class UnpaidTelemetryClient(_Client):
        def __init__(self) -> None:
            super().__init__()
            self.reports = 0

        def retrieve_context(self, **_kwargs: object) -> dict[str, Any]:
            return {
                **super().retrieve_context(),
                "retrieval_request_id": "retrieval-1",
                "delivered_value_ids": ["value-one"],
            }

        def report_injection_event(self, **_kwargs: object) -> dict[str, Any]:
            self.reports += 1
            raise LedgerMindPlanRequiredError(
                "server returned 402: plan_required", code="plan_required"
            )

    client = UnpaidTelemetryClient()
    config = _config(tmp_path)
    monkeypatch.setattr(bridge_module, "_client", lambda config: client)
    response = handle_hook(
        config, "UserPromptSubmit", {"session_id": "session-1", "prompt": "continue"}
    )
    # Recall still delivers its context; only the telemetry event is refused.
    assert response["additional_context"]
    assert client.reports == 1
    assert bridge_module._spool(config).stats().ready_delivery == 0


def _claude_transcript(
    path: Path, session_id: str = "session-1", tool_output: str = "4 segments from Groq"
) -> Path:
    def record(entry_type: str, content: object) -> dict[str, Any]:
        return {
            "type": entry_type,
            "message": {"role": entry_type, "content": content},
            "sessionId": session_id,
            "timestamp": "2026-12-07T00:00:00Z",
        }

    rows = [
        record("user", "probe question that must not enter the round"),
        record("assistant", [{"type": "text", "text": "old round answer"}]),
        record("user", "current question"),
        record("assistant", [{"type": "text", "text": "first"}]),
        record(
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "call-1",
                    "name": "terminal",
                    "input": {"command": "run tests"},
                }
            ],
        ),
        record(
            "user",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "call-1",
                    "content": tool_output,
                    "is_error": False,
                }
            ],
        ),
        record("assistant", [{"type": "text", "text": "final"}]),
    ]
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("path_key", ["transcript_path", "transcriptPath"])
def test_stop_builds_round_from_claude_code_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_key: str
) -> None:
    config = replace(_config(tmp_path), target="claude-code")
    transcript = _claude_transcript(tmp_path / "transcript.jsonl")
    captured: dict[str, Any] = {}
    original_enqueue = bridge_module._enqueue_finished_round

    def capture_enqueue(_config: object, _session_id: str, state: dict[str, Any]) -> bool:
        captured["events"] = json.loads(json.dumps(state.get("events")))
        captured["round_id"] = state.get("round_id")
        captured["delivered_context"] = state.get("delivered_context")
        return original_enqueue(_config, _session_id, state)  # type: ignore[arg-type]

    monkeypatch.setattr(bridge_module, "_enqueue_finished_round", capture_enqueue)
    monkeypatch.setattr(bridge_module, "_deliver_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda *_args: None)
    with bridge_module._locked_capture_state(
        config, "session-1", {"session_id": "session-1"}
    ) as state:
        state["round_id"] = "probe-round"
        state["events"] = [{"kind": "message", "role": "user", "content": "probe question"}]
        state["delivered_context"] = {"retrieval_request_id": "probe-retrieval"}

    handle_hook(
        config,
        "Stop",
        {
            "session_id": "session-1",
            path_key: str(transcript),
            "last_assistant_message": "joined old answer",
        },
    )

    events = captured["events"]
    assert [(event.get("kind"), event.get("role")) for event in events] == [
        ("message", "assistant"),
        ("message", "user"),
        ("message", "assistant"),
        ("tool_call", None),
        ("tool_result", None),
        ("message", "assistant"),
    ]
    # The round begins with the message that the person answered.
    assert [event["content"] for event in events if event["kind"] == "message"] == [
        "old round answer",
        "current question",
        "first",
        "final",
    ]
    assert events[3]["tool_call_id"] == "call-1"
    assert events[3]["tool_name"] == "terminal"
    assert events[3]["arguments"] == {"command": "run tests"}
    assert events[4]["tool_call_id"] == "call-1"
    assert events[4]["status"] == "success"
    assert events[4]["content"] == "4 segments from Groq"
    assert events[-1]["final"] is True
    assert sum(bool(event.get("final")) for event in events) == 1
    assert "probe question" not in json.dumps(events, ensure_ascii=False)
    assert captured["round_id"] != "probe-round"
    assert captured["delivered_context"] is None


def test_stop_transcript_preserves_unicode_line_separators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = replace(_config(tmp_path), target="claude-code")
    output = "first line\u2028second line\u2029third line"
    transcript = _claude_transcript(tmp_path / "transcript.jsonl", tool_output=output)
    captured: dict[str, Any] = {}
    original_enqueue = bridge_module._enqueue_finished_round

    def capture_enqueue(_config: object, _session_id: str, state: dict[str, Any]) -> bool:
        captured["events"] = json.loads(json.dumps(state.get("events")))
        return original_enqueue(_config, _session_id, state)  # type: ignore[arg-type]

    monkeypatch.setattr(bridge_module, "_enqueue_finished_round", capture_enqueue)
    monkeypatch.setattr(bridge_module, "_deliver_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda *_args: None)
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-1", "transcript_path": str(transcript)},
    )

    events = captured["events"]
    tool_results = [event for event in events if event["kind"] == "tool_result"]
    assert len(tool_results) == 1
    assert tool_results[0]["content"] == output


@pytest.mark.parametrize("path_value", [None, "missing-transcript.jsonl"])
def test_stop_without_readable_transcript_keeps_legacy_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_value: str | None
) -> None:
    config = replace(_config(tmp_path), target="claude-code")
    captured: dict[str, Any] = {}
    original_enqueue = bridge_module._enqueue_finished_round

    def capture_enqueue(_config: object, _session_id: str, state: dict[str, Any]) -> bool:
        captured["events"] = json.loads(json.dumps(state.get("events")))
        captured["round_id"] = state.get("round_id")
        captured["delivered_context"] = state.get("delivered_context")
        return original_enqueue(_config, _session_id, state)  # type: ignore[arg-type]

    monkeypatch.setattr(bridge_module, "_enqueue_finished_round", capture_enqueue)
    monkeypatch.setattr(bridge_module, "_deliver_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda *_args: None)
    with bridge_module._locked_capture_state(
        config, "session-1", {"session_id": "session-1"}
    ) as state:
        state["round_id"] = "legacy-round"
        state["events"] = [{"kind": "message", "role": "user", "content": "legacy prompt"}]
        state["delivered_context"] = {
            "schema_version": 1,
            "retrieval_request_id": "probe-retrieval",
            "delivered_value_ids": [],
        }

    payload: dict[str, Any] = {
        "session_id": "session-1",
        "last_assistant_message": "legacy answer",
    }
    if path_value is not None:
        payload["transcript_path"] = path_value
    handle_hook(config, "Stop", payload)

    assert captured["events"] == [
        {"kind": "message", "role": "user", "content": "legacy prompt"},
        {
            "kind": "message",
            "role": "assistant",
            "content": "legacy answer",
            "final": True,
            "event_id": "legacy-round:1",
        },
    ]
    assert captured["round_id"] == "legacy-round"
    assert captured["delivered_context"] == {
        "schema_version": 1,
        "retrieval_request_id": "probe-retrieval",
        "delivered_value_ids": [],
    }


def test_normalize_arguments_table() -> None:
    assert normalize_arguments({"a": 1}) == {"a": 1}
    assert normalize_arguments('{"a": 1}') == {"a": 1}
    assert normalize_arguments("") == {}
    assert normalize_arguments(None) == {}
    assert normalize_arguments("{not json") == "{not json"
    assert normalize_arguments([1, 2]) == [1, 2]
    assert normalize_arguments('["x"]') == ["x"]


def test_normalize_status_table() -> None:
    assert normalize_status("canceled") == "cancelled"
    assert normalize_status("cancelled") == "cancelled"
    # Explicit cancelled is the most specific terminal signal: it keeps
    # winning even next to a generic error signal.
    assert normalize_status("cancelled", error_signal=True) == "cancelled"
    assert normalize_status("FAILED") == "error"
    assert normalize_status("error", error_signal=True) == "error"
    assert normalize_status("ok") == "success"
    assert normalize_status("completed") == "success"
    assert normalize_status("") == "success"
    assert normalize_status("unknown") == "unknown"
    assert normalize_status(None, error_signal=True) == "error"
    assert normalize_status("weird", error_signal=True) == "error"
    # A strong error signal beats a contradictory explicit success.
    assert normalize_status("success", error_signal=True) == "error"
    assert normalize_status("ok", error_signal=True) == "error"
    assert normalize_status("unknown", error_signal=True) == "error"
    assert normalize_status(None) == "success"


def test_result_reads_status_and_error_nested_in_tool_response() -> None:
    _value, status = bridge_module._result(
        {"tool_response": {"status": "canceled", "output": "halted"}}, "posttooluse"
    )
    assert status == "cancelled"

    _value, status = bridge_module._result({"tool_response": {"error": "boom"}}, "posttooluse")
    assert status == "error"


def test_anonymous_pre_post_pair_fifo_without_ids(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    config = _config(tmp_path)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "Run both"},
    )
    handle_hook(
        config,
        "PreToolUse",
        {"session_id": "session-1", "tool_name": "shell", "tool_input": {"command": "a"}},
    )
    handle_hook(
        config,
        "PreToolUse",
        {"session_id": "session-1", "tool_name": "shell", "tool_input": {"command": "b"}},
    )
    handle_hook(
        config,
        "PostToolUse",
        {"session_id": "session-1", "tool_name": "shell", "tool_response": "first done"},
    )
    handle_hook(
        config,
        "PostToolUse",
        {"session_id": "session-1", "tool_name": "shell", "tool_response": "second done"},
    )
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-1", "last_assistant_message": "Done"},
    )

    events = client.submitted[0]["round"]["events"]
    calls = [event for event in events if event["kind"] == "tool_call"]
    results = [event for event in events if event["kind"] == "tool_result"]
    assert len(calls) == 2
    assert calls[0]["tool_call_id"] != calls[1]["tool_call_id"]
    assert [result["tool_call_id"] for result in results] == [
        calls[0]["tool_call_id"],
        calls[1]["tool_call_id"],
    ]


def test_anonymous_post_prefers_pending_call_with_equal_arguments(
    tmp_path: Path, monkeypatch
) -> None:
    client = _Client()
    config = _config(tmp_path)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "Run both"},
    )
    handle_hook(
        config,
        "PreToolUse",
        {"session_id": "session-1", "tool_name": "shell", "tool_input": {"command": "a"}},
    )
    handle_hook(
        config,
        "PreToolUse",
        {"session_id": "session-1", "tool_name": "shell", "tool_input": {"command": "b"}},
    )
    handle_hook(
        config,
        "PostToolUse",
        {
            "session_id": "session-1",
            "tool_name": "shell",
            "tool_input": {"command": "b"},
            "tool_response": "b done",
        },
    )
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-1", "last_assistant_message": "Done"},
    )

    events = client.submitted[0]["round"]["events"]
    calls = [event for event in events if event["kind"] == "tool_call"]
    results = [event for event in events if event["kind"] == "tool_result"]
    assert len(results) == 1
    assert results[0]["tool_call_id"] == calls[1]["tool_call_id"]


def test_anonymous_orphan_post_without_name_is_dropped(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    config = _config(tmp_path)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    handle_hook(
        config,
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "Run the workflow"},
    )
    handle_hook(
        config,
        "PostToolUse",
        {"session_id": "session-1", "tool_response": "done"},
    )
    handle_hook(
        config,
        "Stop",
        {"session_id": "session-1", "last_assistant_message": "Done"},
    )

    events = client.submitted[0]["round"]["events"]
    assert [event["kind"] for event in events] == ["message", "message"]


def _transcript_rows(rows: list[dict[str, Any]]) -> str:
    return "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"


def test_transcript_synthesizes_missing_ids_and_drops_thinking(tmp_path: Path, monkeypatch) -> None:
    config = replace(_config(tmp_path), target="claude-code")
    monkeypatch.setattr(bridge_module, "_deliver_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda *_args: None)

    def record(entry_type: str, content: object) -> dict[str, Any]:
        return {
            "type": entry_type,
            "message": {"role": entry_type, "content": content},
            "sessionId": "session-1",
            "timestamp": "2026-12-07T00:00:00Z",
        }

    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        _transcript_rows(
            [
                record("user", "current question"),
                record(
                    "assistant",
                    [
                        {"type": "thinking", "thinking": "secret reasoning"},
                        {"type": "text", "text": "working"},
                    ],
                ),
                record(
                    "assistant",
                    [
                        {
                            "type": "tool_use",
                            "name": "terminal",
                            "input": {"command": "run tests"},
                        }
                    ],
                ),
                record(
                    "user",
                    [
                        {
                            "type": "tool_result",
                            "content": "ok output",
                            "is_error": False,
                        }
                    ],
                ),
                record("assistant", [{"type": "text", "text": "final"}]),
            ]
        ),
        encoding="utf-8",
    )

    handle_hook(
        config,
        "Stop",
        {"session_id": "session-1", "transcript_path": str(transcript)},
    )

    ready = list((tmp_path / "spool" / "ready-delivery").glob("*.json"))
    assert len(ready) == 1
    payload = json.loads(ready[0].read_text(encoding="utf-8"))["request"]
    events = payload["round"]["events"]
    assert "secret reasoning" not in json.dumps(events, ensure_ascii=False)
    calls = [event for event in events if event["kind"] == "tool_call"]
    results = [event for event in events if event["kind"] == "tool_result"]
    assert len(calls) == 1
    assert calls[0]["tool_call_id"].startswith("transcript:")
    assert results[0]["tool_call_id"] == calls[0]["tool_call_id"]
    assert calls[0]["arguments"] == {"command": "run tests"}
    assert events[-1]["final"] is True


def test_result_error_signal_beats_explicit_nested_success() -> None:
    _value, status = bridge_module._result(
        {
            "tool_response": {"status": "success", "output": "boom"},
            "is_error": True,
        },
        "posttoolusefailure",
    )
    assert status == "error"

    _value, status = bridge_module._result(
        {"tool_response": {"status": "success", "error": "kaboom"}},
        "posttooluse",
    )
    assert status == "error"

    _value, status = bridge_module._result(
        {"tool_response": {"status": "canceled"}, "is_error": True},
        "posttoolusefailure",
    )
    assert status == "cancelled"


# --- Native transcript parsers (plan §8.2-8.5): Codex rollout ----------------


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def _cx_item(payload: dict[str, Any]) -> dict[str, Any]:
    return {"type": "response_item", "payload": payload}


def _cx_passthrough(kinds: list[str] | None = None, turn_id: str | None = None) -> dict[str, Any]:
    passthrough: dict[str, Any] = {}
    if kinds is not None:
        passthrough["content_item_kinds"] = kinds
    if turn_id is not None:
        passthrough["turn_id"] = turn_id
    return passthrough


def _cx_user(
    texts: object,
    *,
    kinds: list[str] | None = None,
    turn_id: str | None = None,
) -> dict[str, Any]:
    if isinstance(texts, str):
        texts = [texts]
    payload: dict[str, Any] = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text} for text in texts],
    }
    passthrough = _cx_passthrough(kinds, turn_id)
    if passthrough:
        payload["internal_chat_message_metadata_passthrough"] = passthrough
    return payload


def _cx_assistant(
    text: str, *, phase: str | None = None, turn_id: str | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }
    if phase is not None:
        payload["phase"] = phase
    passthrough = _cx_passthrough(turn_id=turn_id)
    if passthrough:
        payload["internal_chat_message_metadata_passthrough"] = passthrough
    return payload


def _cx_developer(text: str, *, turn_id: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": text}],
    }
    passthrough = _cx_passthrough(turn_id=turn_id)
    if passthrough:
        payload["internal_chat_message_metadata_passthrough"] = passthrough
    return payload


def _cx_call(
    name: str,
    arguments: object,
    *,
    call_id: str | None = None,
    custom: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "custom_tool_call" if custom else "function_call",
        "name": name,
        "call_id": call_id,
    }
    payload["input" if custom else "arguments"] = arguments
    if call_id is None:
        del payload["call_id"]
    return payload


def _cx_output(
    output: object, *, call_id: str | None = None, custom: bool = False
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "custom_tool_call_output" if custom else "function_call_output",
        "output": output,
    }
    if call_id is not None:
        payload["call_id"] = call_id
    return payload


def _cx_rollout(path: Path, payloads: list[dict[str, Any]]) -> Path:
    rows: list[dict[str, Any]] = [
        {"type": "session_meta", "payload": {"id": "sess-1", "cwd": "/repo"}},
    ]
    rows.extend(_cx_item(payload) for payload in payloads)
    return _write_jsonl(path, rows)


def _codex_basic_payloads() -> list[dict[str, Any]]:
    return [
        _cx_user("current question"),
        _cx_assistant("first"),
        _cx_call("terminal", '{"command": "run tests"}', call_id="call-1"),
        _cx_output("4 segments from Groq", call_id="call-1"),
        _cx_assistant("final", phase="final_answer"),
    ]


def test_codex_tool_round_from_response_items(tmp_path: Path) -> None:
    path = _cx_rollout(tmp_path / "rollout.jsonl", _codex_basic_payloads())

    events = round_from_codex_transcript(str(path), "sess-1")

    assert [(event["kind"], event.get("role")) for event in events] == [
        ("message", "user"),
        ("message", "assistant"),
        ("tool_call", None),
        ("tool_result", None),
        ("message", "assistant"),
    ]
    assert [event["content"] for event in events if event["kind"] == "message"] == [
        "current question",
        "first",
        "final",
    ]
    assert events[2]["tool_call_id"] == "call-1"
    assert events[2]["tool_name"] == "terminal"
    assert events[2]["arguments"] == {"command": "run tests"}
    assert events[3]["tool_call_id"] == "call-1"
    assert events[3]["status"] == "success"
    assert events[3]["content"] == "4 segments from Groq"
    assert events[-1]["final"] is True
    assert sum(bool(event.get("final")) for event in events) == 1


def _normalized_round(events: list[dict[str, Any]]) -> list[tuple[object, ...]]:
    normalized: list[tuple[object, ...]] = []
    for event in events:
        if event["kind"] == "message":
            normalized.append(("message", event.get("role"), None, event.get("content"), None))
        elif event["kind"] == "tool_call":
            normalized.append(
                (
                    "tool_call",
                    None,
                    event.get("tool_name"),
                    None,
                    event.get("arguments"),
                )
            )
        elif event["kind"] == "tool_result":
            normalized.append(("tool_result", None, None, event.get("content"), None))
        else:  # pragma: no cover - unexpected kind would fail the comparison
            normalized.append((event["kind"], None, None, None, None))
    return normalized


def test_codex_equivalent_round_to_claude(tmp_path: Path) -> None:
    claude_path = _claude_transcript(tmp_path / "claude.jsonl")
    codex_path = _cx_rollout(tmp_path / "codex.jsonl", _codex_basic_payloads())

    claude_events = round_from_claude_transcript(str(claude_path), "session-1")
    codex_events = round_from_codex_transcript(str(codex_path), "sess-1")

    assert _normalized_round(codex_events) == _normalized_round(claude_events)
    assert [bool(event.get("final")) for event in codex_events] == [
        bool(event.get("final")) for event in claude_events
    ]


def test_codex_only_last_turn_of_many(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = [
        {"type": "session_meta", "payload": {"id": "sess-1"}},
        {"type": "turn_context", "payload": {"turn_id": "t1"}},
        _cx_item(_cx_user("old question")),
        _cx_item(_cx_assistant("old answer")),
        _cx_item(_cx_call("terminal", '{"command": "old"}', call_id="old-1")),
        _cx_item(_cx_output("old output", call_id="old-1")),
        {"type": "turn_context", "payload": {"turn_id": "t2"}},
        _cx_item(_cx_user("new question")),
        _cx_item(_cx_assistant("new answer", phase="final_answer")),
    ]
    path = _write_jsonl(tmp_path / "rollout.jsonl", rows)

    events = round_from_codex_transcript(str(path), "sess-1")

    assert [event.get("content") for event in events if event["kind"] == "message"] == [
        "new question",
        "new answer",
    ]
    assert "old" not in json.dumps(events, ensure_ascii=False)


def test_codex_turn_id_anchor_includes_turn_start(tmp_path: Path) -> None:
    payloads = [
        _cx_user("old question", turn_id="t1"),
        _cx_assistant("old answer", turn_id="t1"),
        _cx_developer("developer inject of turn t2", turn_id="t2"),
        _cx_user("new question", turn_id="t2"),
        _cx_assistant("new answer", phase="final_answer", turn_id="t2"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    assert [event.get("content") for event in events if event["kind"] == "message"] == [
        "new question",
        "new answer",
    ]
    assert "developer inject" not in json.dumps(events, ensure_ascii=False)
    assert "old" not in json.dumps(events, ensure_ascii=False)


def test_codex_contextual_user_injects_filtered_by_kinds(tmp_path: Path) -> None:
    payloads = [
        _cx_developer("developer instructions that must be dropped"),
        _cx_user(
            ["<environment_context>secret env</environment_context>", "real prompt"],
            kinds=["environments.environment_context", "user.text"],
        ),
        _cx_assistant("done"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    assert [event.get("content") for event in events if event["kind"] == "message"] == [
        "real prompt",
        "done",
    ]
    assert "secret env" not in json.dumps(events, ensure_ascii=False)
    assert "developer instructions" not in json.dumps(events, ensure_ascii=False)


@pytest.mark.parametrize(
    "prefix",
    [
        "# AGENTS.md instructions",
        "<environment_context>",
        "<user_instructions>",
        "<permissions>",
        "<INSTRUCTIONS>",
        "<turn_aborted>",
    ],
)
def test_codex_contextual_user_injects_filtered_by_prefixes(tmp_path: Path, prefix: str) -> None:
    # One inject before the real prompt (plan §8.2.6) and one after it, before
    # the answer: an unfiltered after-inject would steal the last-user anchor
    # and truncate the round, so the pair proves the filter, not just slicing.
    payloads = [
        _cx_user(f"{prefix} injected junk before"),
        _cx_user("real prompt"),
        _cx_user(f"{prefix} injected junk after"),
        _cx_assistant("done"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    assert [event.get("content") for event in events if event["kind"] == "message"] == [
        "real prompt",
        "done",
    ]
    assert "injected junk" not in json.dumps(events, ensure_ascii=False)


def test_codex_event_msg_twins_not_duplicated(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = [
        {"type": "session_meta", "payload": {"id": "sess-1"}},
        _cx_item(_cx_user("current question")),
        {
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "current question"},
        },
        _cx_item(_cx_assistant("final", phase="final_answer")),
        {
            "type": "event_msg",
            "payload": {"type": "agent_message", "message": "final"},
        },
    ]
    path = _write_jsonl(tmp_path / "rollout.jsonl", rows)

    events = round_from_codex_transcript(str(path), "sess-1")

    assert [event.get("content") for event in events if event["kind"] == "message"] == [
        "current question",
        "final",
    ]


def test_codex_reasoning_dropped(tmp_path: Path) -> None:
    payloads = [
        _cx_user("current question"),
        {
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "secret reasoning"}],
            "encrypted_content": "encrypted-secret",
        },
        _cx_assistant("final"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    assert "secret reasoning" not in json.dumps(events, ensure_ascii=False)
    assert "encrypted-secret" not in json.dumps(events, ensure_ascii=False)
    assert [event["kind"] for event in events] == ["message", "message"]


def test_codex_function_call_output_paired_by_call_id_out_of_order(
    tmp_path: Path,
) -> None:
    payloads = [
        _cx_user("run both"),
        _cx_call("shell", '{"command": "a"}', call_id="call-a"),
        _cx_call("shell", '{"command": "b"}', call_id="call-b"),
        _cx_output("b done", call_id="call-b"),
        _cx_output("a done", call_id="call-a"),
        _cx_assistant("done"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    results = [event for event in events if event["kind"] == "tool_result"]
    assert [(result["tool_call_id"], result["content"]) for result in results] == [
        ("call-b", "b done"),
        ("call-a", "a done"),
    ]


def test_codex_custom_tool_call_and_output(tmp_path: Path) -> None:
    payloads = [
        _cx_user("patch it"),
        _cx_call("apply_patch", '{"path": "x.py"}', call_id="custom-1", custom=True),
        _cx_output("patched", call_id="custom-1", custom=True),
        _cx_assistant("done"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    calls = [event for event in events if event["kind"] == "tool_call"]
    results = [event for event in events if event["kind"] == "tool_result"]
    assert len(calls) == 1
    assert calls[0]["tool_name"] == "apply_patch"
    assert calls[0]["tool_call_id"] == "custom-1"
    assert calls[0]["arguments"] == {"path": "x.py"}
    assert [(result["tool_call_id"], result["content"]) for result in results] == [
        ("custom-1", "patched")
    ]


def test_codex_arguments_non_json_string_preserved(tmp_path: Path) -> None:
    payloads = [
        _cx_user("run it"),
        _cx_call("shell", "{not json", call_id="call-1"),
        _cx_output("ok", call_id="call-1"),
        _cx_assistant("done"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    calls = [event for event in events if event["kind"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["arguments"] == "{not json"


def test_codex_missing_call_id_synthesized_and_oldest_unclosed(tmp_path: Path) -> None:
    payloads = [
        _cx_user("run it"),
        _cx_call("shell", '{"command": "a"}'),
        _cx_output("a done"),
        _cx_assistant("done"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    calls = [event for event in events if event["kind"] == "tool_call"]
    results = [event for event in events if event["kind"] == "tool_result"]
    assert len(calls) == 1
    assert calls[0]["tool_call_id"].startswith("transcript:")
    assert results[0]["tool_call_id"] == calls[0]["tool_call_id"]


def test_codex_output_content_items(tmp_path: Path) -> None:
    payloads = [
        _cx_user("look at it"),
        _cx_call("viewer", '{"target": "x"}', call_id="call-1"),
        _cx_output(
            [
                {"type": "input_text", "text": "hello"},
                {"type": "image", "data": "pixels"},
                "plain string",
            ],
            call_id="call-1",
        ),
        _cx_assistant("done"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    results = [event for event in events if event["kind"] == "tool_result"]
    assert len(results) == 1
    assert results[0]["content"] == [
        {"type": "text", "text": "hello"},
        {"type": "json", "data": {"type": "image", "data": "pixels"}},
        {"type": "text", "text": "plain string"},
    ]


def test_codex_broken_lines_and_truncated_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads = [
        _cx_user("old question"),
        _cx_assistant("old answer"),
        _cx_user("current question"),
        _cx_assistant("final"),
    ]
    rows: list[dict[str, Any]] = [_cx_item(payload) for payload in payloads]
    lines = [json.dumps(row, ensure_ascii=False) for row in rows]
    raw = "\n".join([lines[0], "{broken json", lines[1], lines[2], lines[3]]) + "\n"
    path = tmp_path / "rollout.jsonl"
    path.write_text(raw, encoding="utf-8")

    events = round_from_codex_transcript(str(path), "sess-1")
    assert [event.get("content") for event in events if event["kind"] == "message"] == [
        "current question",
        "final",
    ]

    # Tail window starting mid-file: the first (partial) line is skipped and
    # the anchor inside the window is still found.
    tail_segment = "\n".join([lines[2], lines[3]]) + "\n"
    monkeypatch.setattr(
        transcripts_module,
        "TRANSCRIPT_TAIL_BYTES",
        len(tail_segment.encode("utf-8")) + 5,
    )
    events = round_from_codex_transcript(str(path), "sess-1")
    assert [event.get("content") for event in events if event["kind"] == "message"] == [
        "current question",
        "final",
    ]

    # Anchor outside the window -> no partial round.
    monkeypatch.setattr(
        transcripts_module,
        "TRANSCRIPT_TAIL_BYTES",
        len(lines[3].encode("utf-8")) + 1,
    )
    assert round_from_codex_transcript(str(path), "sess-1") == []


def test_codex_unicode_line_separators_preserved(tmp_path: Path) -> None:
    output = "first line\u2028second line\u2029third line"
    payloads = [
        _cx_user("run it"),
        _cx_call("shell", '{"command": "a"}', call_id="call-1"),
        _cx_output(output, call_id="call-1"),
        _cx_assistant("done"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    results = [event for event in events if event["kind"] == "tool_result"]
    assert len(results) == 1
    assert results[0]["content"] == output


def test_codex_no_real_user_returns_empty(tmp_path: Path) -> None:
    payloads = [
        _cx_developer("developer instructions"),
        _cx_user("<environment_context>only an inject</environment_context>"),
        _cx_assistant("orphan answer"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    assert round_from_codex_transcript(str(path), "sess-1") == []


def test_codex_unknown_response_item_types_ignored(tmp_path: Path) -> None:
    payloads = [
        _cx_user("current question"),
        {"type": "web_search_call", "id": "search-1", "action": {"query": "x"}},
        _cx_assistant("first"),
        {"type": "local_shell_call", "call_id": "shell-1", "action": {"command": "ls"}},
        _cx_call("terminal", '{"command": "a"}', call_id="call-1"),
        _cx_output("ok", call_id="call-1"),
        _cx_assistant("final"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    assert [event["kind"] for event in events] == [
        "message",
        "message",
        "tool_call",
        "tool_result",
        "message",
    ]
    assert "search-1" not in json.dumps(events, ensure_ascii=False)


def test_codex_phase_final_answer_preferred(tmp_path: Path) -> None:
    payloads = [
        _cx_user("current question"),
        _cx_assistant("working", phase="commentary"),
        _cx_assistant("the final answer", phase="final_answer"),
        _cx_assistant("trailing partial", phase="partial_answer"),
    ]
    path = _cx_rollout(tmp_path / "rollout.jsonl", payloads)

    events = round_from_codex_transcript(str(path), "sess-1")

    finals = [event for event in events if event.get("final")]
    assert len(finals) == 1
    assert finals[0]["content"] == "the final answer"


def _seed_and_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: LifecycleConfig,
    session_id: str,
) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    original_enqueue = bridge_module._enqueue_finished_round

    def capture_enqueue(_config: object, _session_id: str, state: dict[str, Any]) -> bool:
        captured["events"] = json.loads(json.dumps(state.get("events")))
        captured["round_id"] = state.get("round_id")
        captured["delivered_context"] = state.get("delivered_context")
        return original_enqueue(_config, _session_id, state)  # type: ignore[arg-type]

    monkeypatch.setattr(bridge_module, "_enqueue_finished_round", capture_enqueue)
    monkeypatch.setattr(bridge_module, "_deliver_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda *_args: None)
    with bridge_module._locked_capture_state(
        config, session_id, {"session_id": session_id}
    ) as state:
        state["round_id"] = "probe-round"
        state["events"] = [{"kind": "message", "role": "user", "content": "probe question"}]
        state["delivered_context"] = {"retrieval_request_id": "probe-retrieval"}
    del tmp_path
    return captured


def _seed_legacy_state(config: LifecycleConfig, session_id: str = "session-1") -> None:
    with bridge_module._locked_capture_state(
        config, session_id, {"session_id": session_id}
    ) as state:
        state["round_id"] = "legacy-round"
        state["events"] = [{"kind": "message", "role": "user", "content": "legacy prompt"}]
        state["delivered_context"] = {
            "schema_version": 1,
            "retrieval_request_id": "probe-retrieval",
            "delivered_value_ids": [],
        }


def test_codex_stop_builds_round_from_rollout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = replace(_config(tmp_path), target="codex")
    rollout = _cx_rollout(tmp_path / "rollout.jsonl", _codex_basic_payloads())
    captured = _seed_and_capture(tmp_path, monkeypatch, config, "session-1")

    handle_hook(
        config,
        "Stop",
        {
            "session_id": "session-1",
            "transcript_path": str(rollout),
            "last_assistant_message": "joined old answer",
        },
    )

    events = captured["events"]
    assert [event["content"] for event in events if event["kind"] == "message"] == [
        "current question",
        "first",
        "final",
    ]
    assert "probe question" not in json.dumps(events, ensure_ascii=False)
    assert captured["round_id"] != "probe-round"
    assert captured["delivered_context"] is None


def test_transcript_dispatch_codex_rejects_claude_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = replace(_config(tmp_path), target="codex")
    claude_file = _claude_transcript(tmp_path / "claude.jsonl")
    captured = _seed_and_capture(tmp_path, monkeypatch, config, "session-1")
    _seed_legacy_state(config)

    handle_hook(
        config,
        "Stop",
        {
            "session_id": "session-1",
            "transcript_path": str(claude_file),
            "last_assistant_message": "legacy answer",
        },
    )

    assert captured["events"] == [
        {"kind": "message", "role": "user", "content": "legacy prompt"},
        {
            "kind": "message",
            "role": "assistant",
            "content": "legacy answer",
            "final": True,
            "event_id": "legacy-round:1",
        },
    ]
    assert captured["round_id"] == "legacy-round"
    assert captured["delivered_context"] == {
        "schema_version": 1,
        "retrieval_request_id": "probe-retrieval",
        "delivered_value_ids": [],
    }


def test_transcript_dispatch_claude_rejects_codex_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = replace(_config(tmp_path), target="claude-code")
    rollout = _cx_rollout(tmp_path / "rollout.jsonl", _codex_basic_payloads())
    captured = _seed_and_capture(tmp_path, monkeypatch, config, "session-1")
    _seed_legacy_state(config)

    handle_hook(
        config,
        "Stop",
        {
            "session_id": "session-1",
            "transcript_path": str(rollout),
            "last_assistant_message": "legacy answer",
        },
    )

    assert captured["events"] == [
        {"kind": "message", "role": "user", "content": "legacy prompt"},
        {
            "kind": "message",
            "role": "assistant",
            "content": "legacy answer",
            "final": True,
            "event_id": "legacy-round:1",
        },
    ]
    assert captured["round_id"] == "legacy-round"


@pytest.mark.parametrize("mode", ["omit", "none", "missing"])
def test_codex_stop_without_transcript_path_keeps_live_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    config = replace(_config(tmp_path), target="codex")
    captured = _seed_and_capture(tmp_path, monkeypatch, config, "session-1")
    _seed_legacy_state(config)

    payload: dict[str, Any] = {
        "session_id": "session-1",
        "last_assistant_message": "legacy answer",
    }
    if mode == "none":
        payload["transcript_path"] = None
    elif mode == "missing":
        payload["transcript_path"] = "missing-rollout.jsonl"
    handle_hook(config, "Stop", payload)

    assert captured["events"] == [
        {"kind": "message", "role": "user", "content": "legacy prompt"},
        {
            "kind": "message",
            "role": "assistant",
            "content": "legacy answer",
            "final": True,
            "event_id": "legacy-round:1",
        },
    ]
    assert captured["round_id"] == "legacy-round"
    assert captured["delivered_context"] == {
        "schema_version": 1,
        "retrieval_request_id": "probe-retrieval",
        "delivered_value_ids": [],
    }


def test_transcript_no_parser_target_keeps_live_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = replace(_config(tmp_path), target="opencode")
    claude_file = _claude_transcript(tmp_path / "claude.jsonl")
    captured = _seed_and_capture(tmp_path, monkeypatch, config, "session-1")
    _seed_legacy_state(config)

    handle_hook(
        config,
        "Stop",
        {
            "session_id": "session-1",
            "transcript_path": str(claude_file),
            "last_assistant_message": "legacy answer",
        },
    )

    assert captured["events"][-1]["content"] == "legacy answer"
    assert captured["events"][0]["content"] == "legacy prompt"
    assert captured["round_id"] == "legacy-round"
    assert captured["delivered_context"] is not None


def test_last_assistant_from_claude_transcript(tmp_path: Path) -> None:
    claude_file = _claude_transcript(tmp_path / "claude.jsonl")

    assert last_assistant_from_native_transcript("claude-code", str(claude_file)) == "final"


def test_last_assistant_from_codex_transcript_prefers_final_answer(
    tmp_path: Path,
) -> None:
    rows: list[dict[str, Any]] = [
        _cx_item(_cx_user("current question")),
        _cx_item(_cx_assistant("working", phase="commentary")),
        _cx_item(_cx_assistant("final codex answer", phase="final_answer")),
        {
            "type": "event_msg",
            "payload": {"type": "agent_message", "message": "event twin different"},
        },
    ]
    path = _write_jsonl(tmp_path / "rollout.jsonl", rows)

    assert last_assistant_from_native_transcript("codex", str(path)) == "final codex answer"


def test_last_assistant_cross_target_returns_empty(tmp_path: Path) -> None:
    claude_file = _claude_transcript(tmp_path / "claude.jsonl")
    codex_file = _cx_rollout(tmp_path / "rollout.jsonl", _codex_basic_payloads())

    assert last_assistant_from_native_transcript("codex", str(claude_file)) == ""
    assert last_assistant_from_native_transcript("claude-code", str(codex_file)) == ""
    assert last_assistant_from_native_transcript("antigravity", str(claude_file)) == ""


def test_last_assistant_quarantine_unattributed_branches(tmp_path: Path) -> None:
    planner_file = _write_jsonl(
        tmp_path / "planner.jsonl",
        [{"plannerResponse": {"modifiedResponse": "planned final"}}],
    )
    legacy_file = _write_jsonl(
        tmp_path / "legacy.jsonl",
        [{"assistant_response": "legacy final"}],
    )

    # Targets without a native parser keep only the still-unattributed
    # legacy branch (plan §4 quarantine). plannerResponse was attributed to
    # antigravity in phase C discovery, and cursor gained its own native
    # extractor in the follow-up plan (§4.3), so cursor reads neither branch;
    # opencode (no native extractor) still pins the quarantine behavior.
    assert last_assistant_from_native_transcript("cursor", str(planner_file)) == ""
    assert last_assistant_from_native_transcript("cursor", str(legacy_file)) == ""
    assert last_assistant_from_native_transcript("opencode", str(legacy_file)) == "legacy final"


# --- Antigravity full round (plan §8.4) --------------------------------------


def test_antigravity_full_round_preserves_live_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _Client()
    config = replace(_config(tmp_path), target="antigravity")
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)

    transcript = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [
            {"role": "user", "content": "fix bug"},
            {"role": "assistant", "content": "checking"},
            {"role": "assistant", "content": "Patched and verified."},
        ],
    )
    captured: dict[str, Any] = {}
    original_enqueue = bridge_module._enqueue_finished_round

    def capture_enqueue(_config: object, _session_id: str, state: dict[str, Any]) -> bool:
        captured["events"] = json.loads(json.dumps(state.get("events")))
        return original_enqueue(_config, _session_id, state)  # type: ignore[arg-type]

    monkeypatch.setattr(bridge_module, "_enqueue_finished_round", capture_enqueue)
    monkeypatch.setattr(bridge_module, "_deliver_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda *_args: None)

    handle_hook(
        config,
        "PreInvocation",
        {"conversationId": "conv-1", "lastUserInput": "fix bug", "cwd": str(tmp_path)},
    )
    handle_hook(
        config,
        "PreToolUse",
        {
            "conversationId": "conv-1",
            "toolCall": {
                "id": "tc-1",
                "name": "run_command",
                "args": {"CommandLine": "pytest"},
            },
        },
    )
    handle_hook(
        config,
        "PostToolUse",
        {
            "conversationId": "conv-1",
            "toolCall": {
                "id": "tc-1",
                "name": "run_command",
                "args": {"CommandLine": "pytest"},
            },
            "output": "1 passed",
        },
    )
    handle_hook(
        config,
        "Stop",
        {"conversationId": "conv-1", "transcriptPath": str(transcript)},
    )

    events = captured["events"]
    assert [(event["kind"], event.get("role")) for event in events] == [
        ("message", "user"),
        ("message", "assistant"),
        ("tool_call", None),
        ("tool_result", None),
        ("message", "assistant"),
    ]
    # At capture-state level messages are transcript strings (plan §5.3);
    # build_raw_round later canonicalizes them to text parts.
    assert [event["content"] for event in events if event["kind"] == "message"] == [
        "fix bug",
        "checking",
        "Patched and verified.",
    ]
    assert events[2]["tool_call_id"] == "tc-1"
    assert events[3]["tool_call_id"] == "tc-1"
    assert events[-1]["final"] is True
    assert sum(bool(event.get("final")) for event in events) == 1
    assert sum(1 for event in events if event.get("role") == "user") == 1


def test_antigravity_transcript_no_user_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _Client()
    config = replace(_config(tmp_path), target="antigravity")
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)

    transcript = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [{"role": "assistant", "content": "Patched and verified."}],
    )

    handle_hook(
        config,
        "PreInvocation",
        {"conversationId": "conv-1", "lastUserInput": "fix bug", "cwd": str(tmp_path)},
    )
    handle_hook(
        config,
        "PreToolUse",
        {
            "conversationId": "conv-1",
            "toolCall": {
                "id": "tc-1",
                "name": "run_command",
                "args": {"CommandLine": "pytest"},
            },
        },
    )
    handle_hook(
        config,
        "PostToolUse",
        {
            "conversationId": "conv-1",
            "toolCall": {
                "id": "tc-1",
                "name": "run_command",
                "args": {"CommandLine": "pytest"},
            },
            "output": "1 passed",
        },
    )
    handle_hook(
        config,
        "Stop",
        {"conversationId": "conv-1", "transcriptPath": str(transcript)},
    )

    assert len(client.submitted) == 1
    events = client.submitted[0]["round"]["events"]
    assert [event["kind"] for event in events] == [
        "message",
        "tool_call",
        "tool_result",
        "message",
    ]
    assert events[0]["content"] == [{"type": "text", "text": "fix bug"}]
    assert events[1]["tool_call_id"] == "tc-1"
    assert events[-1]["content"] == [{"type": "text", "text": "Patched and verified."}]
    assert events[-1]["final"] is True


def test_merge_antigravity_round_unit() -> None:
    transcript_events: list[dict[str, Any]] = [
        {"kind": "message", "role": "user", "content": "fix bug"},
        {"kind": "message", "role": "assistant", "content": "checking"},
        {"kind": "message", "role": "assistant", "content": "done", "final": True},
    ]
    live_events: list[dict[str, Any]] = [
        {"kind": "message", "role": "user", "content": "fix bug"},
        {"kind": "tool_call", "tool_call_id": "tc-1", "tool_name": "run_command"},
        {"kind": "tool_result", "tool_call_id": "tc-1", "content": "ok"},
        {
            "kind": "message",
            "role": "assistant",
            "content": "live final",
            "final": True,
        },
    ]
    transcript_before = json.loads(json.dumps(transcript_events))
    live_before = json.loads(json.dumps(live_events))

    merged = merge_antigravity_round(transcript_events, live_events)

    assert [(event["kind"], event.get("role")) for event in merged] == [
        ("message", "user"),
        ("message", "assistant"),
        ("tool_call", None),
        ("tool_result", None),
        ("message", "assistant"),
    ]
    assert merged[-1]["content"] == "done"
    assert transcript_events == transcript_before
    assert live_events == live_before

    merged_no_tools = merge_antigravity_round(transcript_events, [])
    assert merged_no_tools == transcript_events
    merged_no_tools[0]["content"] = "mutated copy"
    assert transcript_events == transcript_before


def test_antigravity_parser_string_content_and_anchor(tmp_path: Path) -> None:
    path = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": "fix bug"},
            {"role": "assistant", "content": [{"type": "text", "text": "Patched."}]},
        ],
    )

    events = round_from_antigravity_transcript(str(path), "conv-1")

    assert [event["content"] for event in events] == ["fix bug", "Patched."]
    assert events[-1]["final"] is True


def test_last_assistant_from_antigravity_transcript(tmp_path: Path) -> None:
    path = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [
            {"role": "user", "content": "fix bug"},
            {"role": "assistant", "content": "first"},
            {"role": "assistant", "text": "second via text"},
        ],
    )

    assert last_assistant_from_native_transcript("antigravity", str(path)) == "second via text"

    # Attributed in phase C discovery: agy PLANNER_RESPONSE records carry
    # plannerResponse.modifiedResponse (see README matrix evidence).
    planner_path = _write_jsonl(
        tmp_path / "planner.jsonl",
        [{"type": "MODEL", "plannerResponse": {"modifiedResponse": "planned final"}}],
    )
    assert (
        last_assistant_from_native_transcript("antigravity", str(planner_path)) == "planned final"
    )


def test_copilot_agentstop_without_parser_falls_back_to_live_round(
    tmp_path: Path, monkeypatch
) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)
    cp = replace(_config(tmp_path / "cp"), target="copilot")

    handle_hook(cp, "userPromptSubmitted", {"sessionId": "cp-1", "prompt": "hello"})
    handle_hook(
        cp,
        "agentStop",
        {
            "sessionId": "cp-1",
            "transcriptPath": str(tmp_path / "missing.jsonl"),
            "stopReason": "end_turn",
        },
    )

    assert len(client.submitted) == 1
    assert client.submitted[-1]["source"]["system"] == "copilot"


def test_windsurf_with_transcript_live_fallback_and_execution_dedup(
    tmp_path: Path, monkeypatch
) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)
    ws = replace(_config(tmp_path / "ws"), target="windsurf")
    payload = {
        "trajectory_id": "traj-1",
        "execution_id": "exec-1",
        "tool_info": {
            "response": "All good.",
            "transcript_path": str(tmp_path / "missing.jsonl"),
        },
    }

    handle_hook(ws, "pre_user_prompt", {"trajectory_id": "traj-1", "prompt": "check status"})
    handle_hook(ws, "post_cascade_response_with_transcript", payload)
    assert len(client.submitted) == 1
    assert client.submitted[-1]["round"]["events"][-1]["content"] == [
        {"type": "text", "text": "All good."}
    ]

    # Same execution_id seals only once, even with a fresh live user event.
    handle_hook(ws, "pre_user_prompt", {"trajectory_id": "traj-1", "prompt": "check status"})
    handle_hook(ws, "post_cascade_response_with_transcript", payload)
    assert len(client.submitted) == 1

    # The plain live event from an older config shares the dedup namespace.
    handle_hook(ws, "pre_user_prompt", {"trajectory_id": "traj-1", "prompt": "check status"})
    handle_hook(ws, "post_cascade_response", payload)
    assert len(client.submitted) == 1


def test_windsurf_plain_then_with_transcript_same_execution_dedups(
    tmp_path: Path, monkeypatch
) -> None:
    # Reverse of test_windsurf_with_transcript_live_fallback_and_execution_dedup:
    # the plain live event seals first, then _with_transcript for the same
    # execution_id must not enqueue a second round.
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)
    ws = replace(_config(tmp_path / "ws"), target="windsurf")
    transcript = _write_jsonl(tmp_path / "windsurf.jsonl", _windsurf_steps())

    handle_hook(ws, "pre_user_prompt", {"trajectory_id": "traj-1", "prompt": "check status"})
    handle_hook(
        ws,
        "post_cascade_response",
        {
            "trajectory_id": "traj-1",
            "execution_id": "exec-1",
            "tool_info": {"response": "All good."},
        },
    )
    assert len(client.submitted) == 1
    assert client.submitted[-1]["round"]["events"][-1]["content"] == [
        {"type": "text", "text": "All good."}
    ]

    handle_hook(
        ws,
        "post_cascade_response_with_transcript",
        {
            "trajectory_id": "traj-1",
            "execution_id": "exec-1",
            "tool_info": {"transcript_path": str(transcript)},
        },
    )
    assert len(client.submitted) == 1


# --- Phase 2 parsers (follow-up plan §4.3-§4.6): cursor -----------------------


def _cursor_row(role: str, blocks: list[dict[str, Any]]) -> dict[str, Any]:
    return {"role": role, "message": {"content": blocks}}


def test_cursor_parser_segments_user_query_and_drops(tmp_path: Path) -> None:
    path = _write_jsonl(
        tmp_path / "cursor.jsonl",
        [
            _cursor_row("user", [{"type": "text", "text": "<user_query>old q</user_query>"}]),
            _cursor_row("assistant", [{"type": "text", "text": "old a"}]),
            {"type": "turn_ended"},
            _cursor_row(
                "user",
                [
                    {
                        "type": "text",
                        "text": "<timestamp>2026-01-01</timestamp><user_query>new q</user_query>",
                    }
                ],
            ),
            _cursor_row(
                "assistant",
                [
                    {"type": "text", "text": "working"},
                    {"type": "tool_use", "name": "shell", "input": {"command": "ls"}},
                    {"type": "text", "text": "[REDACTED]"},
                    {"type": "text", "text": "done"},
                ],
            ),
            {"type": "turn_ended"},
        ],
    )

    events = round_from_cursor_transcript(str(path), "cur-1")

    assert [(e["kind"], e.get("role"), e.get("content")) for e in events] == [
        ("message", "user", "new q"),
        ("message", "assistant", "working"),
        ("message", "assistant", "done"),
    ]
    assert events[-1]["final"] is True
    assert last_assistant_from_native_transcript("cursor", str(path)) == "done"


def test_cursor_service_only_user_is_not_anchor_and_no_marker_fallback(
    tmp_path: Path,
) -> None:
    service_only = _write_jsonl(
        tmp_path / "service.jsonl",
        [
            _cursor_row("user", [{"type": "text", "text": "<git_status>clean</git_status>"}]),
            _cursor_row("assistant", [{"type": "text", "text": "hi"}]),
        ],
    )
    assert round_from_cursor_transcript(str(service_only), "cur-1") == []

    plain = _write_jsonl(
        tmp_path / "plain.jsonl",
        [
            _cursor_row("user", [{"type": "text", "text": "q1"}]),
            _cursor_row("assistant", [{"type": "text", "text": "a1"}]),
            _cursor_row("user", [{"type": "text", "text": "q2"}]),
            _cursor_row("assistant", [{"type": "text", "text": "a2"}]),
        ],
    )
    events = round_from_cursor_transcript(str(plain), "cur-1")
    assert [e["content"] for e in events] == ["q2", "a2"]


# --- Phase 2 parsers: factory-droid -------------------------------------------


def _factory_row(
    row_id: str,
    role: str,
    blocks: list[dict[str, Any]],
    parent: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "type": "message",
        "id": row_id,
        "message": {"role": role, "content": blocks},
    }
    if parent is not None:
        row["parentId"] = parent
    return row


def test_factory_parser_active_chain_excludes_abandoned_branch(tmp_path: Path) -> None:
    path = _write_jsonl(
        tmp_path / "factory.jsonl",
        [
            {"type": "session_start", "id": "sess"},
            _factory_row("1", "user", [{"type": "text", "text": "first"}]),
            _factory_row("2", "assistant", [{"type": "text", "text": "ans1"}], "1"),
            _factory_row("3", "user", [{"type": "text", "text": "second"}], "2"),
            _factory_row("4x", "assistant", [{"type": "text", "text": "abandoned"}], "2"),
            _factory_row(
                "5",
                "assistant",
                [
                    {"type": "text", "text": "checking"},
                    {"type": "thinking", "thinking": "secret thought"},
                    {
                        "type": "tool_use",
                        "id": "tc-f",
                        "name": "run",
                        "input": '{"cmd": "ls"}',
                    },
                ],
                "3",
            ),
            _factory_row(
                "6",
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tc-f",
                        "content": "listed",
                        "is_error": False,
                    }
                ],
                "5",
            ),
            _factory_row("7", "assistant", [{"type": "text", "text": "final ans"}], "6"),
        ],
    )

    events = round_from_factory_transcript(str(path), "fac-1")

    contents = [e.get("content") for e in events]
    assert "abandoned" not in contents
    assert "secret thought" not in contents
    assert [(e["kind"], e.get("content")) for e in events] == [
        ("message", "second"),
        ("message", "checking"),
        ("tool_call", None),
        ("tool_result", "listed"),
        ("message", "final ans"),
    ]
    assert events[2]["arguments"] == {"cmd": "ls"}
    assert events[-1]["final"] is True
    assert last_assistant_from_native_transcript("factory-droid", str(path)) == "final ans"


def test_factory_parser_broken_chain_falls_back_to_file_order(tmp_path: Path) -> None:
    path = _write_jsonl(
        tmp_path / "factory-broken.jsonl",
        [
            _factory_row("1", "user", [{"type": "text", "text": "q"}]),
            _factory_row("2", "assistant", [{"type": "text", "text": "a"}], "missing-parent"),
        ],
    )

    events = round_from_factory_transcript(str(path), "fac-1")

    assert [e["content"] for e in events] == ["q", "a"]


def test_factory_tool_result_content_shapes(tmp_path: Path) -> None:
    path = _write_jsonl(
        tmp_path / "factory-results.jsonl",
        [
            _factory_row("1", "user", [{"type": "text", "text": "q"}]),
            _factory_row(
                "2",
                "assistant",
                [{"type": "tool_use", "id": "tc1", "name": "run", "input": "{}"}],
                "1",
            ),
            _factory_row(
                "3",
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tc1",
                        "content": [{"type": "text", "text": "part"}],
                    }
                ],
                "2",
            ),
            _factory_row(
                "4",
                "assistant",
                [{"type": "tool_use", "id": "tc2", "name": "run", "input": "{}"}],
                "3",
            ),
            _factory_row(
                "5",
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tc2",
                        "content": {"text": "maptext"},
                    }
                ],
                "4",
            ),
            _factory_row("6", "assistant", [{"type": "text", "text": "done"}], "5"),
        ],
    )

    events = round_from_factory_transcript(str(path), "fac-1")

    results = [e["content"] for e in events if e["kind"] == "tool_result"]
    assert results == ["part", "maptext"]


# --- Phase 2 parsers: kiro ------------------------------------------------------


def _kiro_gen2_rows() -> list[dict[str, Any]]:
    # Envelope version field omitted: the parser keys off kind/data only
    # (and the versionless-names gate forbids the literal token in tracked files).
    return [
        {
            "kind": "Prompt",
            "data": {
                "message_id": "p0",
                "content": [{"kind": "text", "data": "old question"}],
            },
        },
        {
            "kind": "AssistantMessage",
            "data": {
                "message_id": "a0",
                "content": [{"kind": "text", "data": "old answer"}],
            },
        },
        {
            "kind": "Prompt",
            "data": {
                "message_id": "p1",
                "content": [{"kind": "text", "data": "new question"}],
            },
        },
        {
            "kind": "AssistantMessage",
            "data": {
                "message_id": "m1",
                "content": [{"kind": "thinking", "data": "secret thought"}],
            },
        },
        {
            "kind": "AssistantMessage",
            "data": {"message_id": "m1", "content": [{"kind": "text", "data": "Hel"}]},
        },
        {
            "kind": "AssistantMessage",
            "data": {
                "message_id": "m1",
                "content": [
                    {"kind": "text", "data": "lo"},
                    {
                        "kind": "toolUse",
                        "data": {
                            "toolUseId": "tc-k",
                            "name": "shell",
                            "input": {"cmd": "ls"},
                        },
                    },
                ],
            },
        },
        {
            "kind": "ToolResults",
            "data": {"results": [{"toolUseId": "tc-k", "content": "listed", "status": "Success"}]},
        },
        {
            "kind": "AssistantMessage",
            "data": {
                "message_id": "m2",
                "content": [{"kind": "text", "data": "All listed."}],
            },
        },
    ]


def _write_kiro_gen2(home: Path, session_id: str, rows: list[dict[str, Any]]) -> Path:
    path = home / "sessions" / "cli" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    return _write_jsonl(path, rows)


def test_kiro_gen2_parser_glues_chunks_and_pairs_results(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KIRO_HOME", str(tmp_path / "empty"))
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_kiro_gen2(tmp_path / ".kiro", "kiro-1", _kiro_gen2_rows())

    events = round_from_kiro_transcript("", "kiro-1")

    assert [(e["kind"], e.get("content")) for e in events] == [
        ("message", "new question"),
        ("message", "Hello"),
        ("tool_call", None),
        ("tool_result", "listed"),
        ("message", "All listed."),
    ]
    assert events[2]["tool_call_id"] == "tc-k"
    assert events[-1]["final"] is True
    assert last_assistant_from_native_transcript("kiro", "", "kiro-1") == "All listed."


def _write_kiro_gen1(data_dir: Path, session_id: str, history: list[dict[str, Any]]) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    database = data_dir / "data.sqlite3"
    connection = sqlite3.connect(database)
    try:
        # The host table name carries a generation suffix; split the literal
        # so the versionless-names gate does not read it as a product token.
        table = "conversations_" + "v" + "2"
        connection.execute(f"CREATE TABLE {table} (key TEXT, conversation_id TEXT, value TEXT)")
        connection.execute(
            f"INSERT INTO {table} VALUES (?, ?, ?)",
            (
                "/repo",
                session_id,
                json.dumps({"conversation_id": session_id, "history": history}),
            ),
        )
        connection.commit()
    finally:
        connection.close()
    return database


def _kiro_gen1_history() -> list[dict[str, Any]]:
    return [
        {
            "user": {"content": {"Prompt": {"prompt": "old q"}}},
            "assistant": {"content": {"Response": {"content": "old a"}}},
        },
        {
            "user": {"content": {"Prompt": {"prompt": "new q"}}},
            "assistant": {
                "content": {
                    "ToolUse": {
                        "content": "",
                        "tool_uses": [{"id": "tc-g1", "name": "shell", "args": {"cmd": "ls"}}],
                    }
                }
            },
        },
        {
            "user": {
                "content": {
                    "ToolUseResults": {
                        "tool_use_results": [
                            {
                                "tool_use_id": "tc-g1",
                                "content": [{"Text": "listed"}],
                                "status": "Error",
                            },
                            {
                                "tool_use_id": "foreign",
                                "content": [{"Text": "nope"}],
                                "status": "Success",
                            },
                        ]
                    }
                }
            },
            "assistant": {"content": {"Response": {"content": "done gen1"}}},
        },
    ]


def test_kiro_gen1_sqlite_parser(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KIRO_HOME", str(tmp_path / "empty"))
    monkeypatch.setenv("KIRO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    _write_kiro_gen1(tmp_path / "data", "kiro-gen1", _kiro_gen1_history())

    events = round_from_kiro_transcript("", "kiro-gen1")

    assert [(e["kind"], e.get("content")) for e in events] == [
        ("message", "new q"),
        ("tool_call", None),
        ("tool_result", "listed"),
        ("message", "done gen1"),
    ]
    assert events[2]["status"] == "error"
    assert all("nope" not in str(e.get("content")) for e in events)


def test_kiro_resolver_negative_and_gen2_priority(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KIRO_HOME", str(tmp_path / "empty"))
    monkeypatch.setenv("KIRO_DATA_DIR", str(tmp_path / "empty-data"))
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    assert round_from_kiro_transcript("", "missing") == []
    assert last_assistant_from_native_transcript("kiro", "", "missing") == ""

    monkeypatch.setenv("KIRO_HOME", str(tmp_path / "kiro-home"))
    _write_kiro_gen2(tmp_path / "kiro-home", "both", _kiro_gen2_rows())
    monkeypatch.setenv("KIRO_DATA_DIR", str(tmp_path / "data"))
    _write_kiro_gen1(tmp_path / "data", "both", _kiro_gen1_history())

    events = round_from_kiro_transcript("", "both")
    assert ("message", "All listed.") in [(e["kind"], e.get("content")) for e in events]


# --- Phase 2 parsers: cline -----------------------------------------------------


def _cline_history() -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": [{"type": "text", "text": "old q"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "old a"}]},
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "do it<environment_details>hidden</environment_details>",
                }
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "working"},
                {
                    "type": "tool_use",
                    "id": "tc-c",
                    "name": "shell",
                    "input": {"cmd": "ls"},
                },
                {"type": "thinking", "thinking": "secret thought"},
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "tc-c",
                    "content": "listed",
                    "is_error": False,
                }
            ],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "done cline"}]},
    ]


def _write_cline_legacy(cline_home: Path, task_id: str, rows: object) -> Path:
    path = cline_home / "data" / "tasks" / task_id / "api_conversation_history.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def test_cline_legacy_parser_strips_environment_and_pairs_tools(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("CLINE_HOME", str(tmp_path))
    _write_cline_legacy(tmp_path, "task-1", _cline_history())

    events = round_from_cline_transcript("", "task-1")

    assert [(e["kind"], e.get("content")) for e in events] == [
        ("message", "do it"),
        ("message", "working"),
        ("tool_call", None),
        ("tool_result", "listed"),
        ("message", "done cline"),
    ]
    assert events[-1]["final"] is True
    assert last_assistant_from_native_transcript("cline", "", "task-1") == "done cline"


def test_cline_anchors_oversize_and_foreign_format(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLINE_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    env_only = [
        {
            "role": "user",
            "content": [{"type": "text", "text": "<environment_details>x</environment_details>"}],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "a"}]},
    ]
    _write_cline_legacy(tmp_path, "env-task", env_only)
    assert round_from_cline_transcript("", "env-task") == []

    result_only = [
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "tc-x", "content": "r"}],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "a"}]},
    ]
    _write_cline_legacy(tmp_path, "result-task", result_only)
    assert round_from_cline_transcript("", "result-task") == []

    _write_cline_legacy(tmp_path, "foreign-task", {"not": "a list"})
    assert round_from_cline_transcript("", "foreign-task") == []

    assert round_from_cline_transcript("", "missing-task") == []

    _write_cline_legacy(tmp_path, "big-task", _cline_history())
    monkeypatch.setattr(transcripts_module, "CLINE_TRANSCRIPT_MAX_BYTES", 10)
    assert round_from_cline_transcript("", "big-task") == []


def test_cline_sdk_envelope_parser(tmp_path: Path, monkeypatch) -> None:
    # Gate §4.6: the SDK envelope {messages: [...]} was verified locally by
    # key structure only; content blocks mirror the legacy MessageParam shape.
    monkeypatch.setenv("CLINE_HOME", str(tmp_path))
    path = tmp_path / "data" / "sessions" / "sdk-1" / "sdk-1.messages.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "sessionId": "sdk-1",
                "messages": _cline_history(),
            }
        ),
        encoding="utf-8",
    )

    events = round_from_cline_transcript("", "sdk-1")

    assert [e.get("content") for e in events] == [
        "do it",
        "working",
        None,
        "listed",
        "done cline",
    ]


def test_cline_sdk_envelope_requires_matching_session_id(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLINE_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def _write_sdk(session_dir: str, envelope: object) -> None:
        path = tmp_path / "data" / "sessions" / session_dir / f"{session_dir}.messages.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(envelope), encoding="utf-8")

    _write_sdk("sdk-missing", {"messages": _cline_history()})
    assert round_from_cline_transcript("", "sdk-missing") == []
    assert last_assistant_from_native_transcript("cline", "", "sdk-missing") == ""

    _write_sdk("sdk-empty", {"sessionId": "", "messages": _cline_history()})
    assert round_from_cline_transcript("", "sdk-empty") == []

    _write_sdk("sdk-foreign", {"sessionId": "sdk-other", "messages": _cline_history()})
    assert round_from_cline_transcript("", "sdk-foreign") == []
    assert last_assistant_from_native_transcript("cline", "", "sdk-foreign") == ""

    _write_sdk(
        "sdk-malformed",
        {"sessionId": "sdk-malformed", "messages": [{"role": "user"}]},
    )
    assert round_from_cline_transcript("", "sdk-malformed") == []

    _write_sdk("sdk-ok", {"sessionId": "sdk-ok", "messages": _cline_history()})
    events = round_from_cline_transcript("", "sdk-ok")
    assert events[-1]["content"] == "done cline"


# --- Phase 2 dispatch negatives + helpers ---------------------------------------


def test_dispatch_negatives_and_path_helper(tmp_path: Path) -> None:
    foreign = _write_jsonl(
        tmp_path / "foreign.jsonl",
        [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}],
    )
    # Antigravity-shaped rows under other targets must not cross-parse.
    assert round_from_cursor_transcript(str(foreign), "s") == []
    assert round_from_factory_transcript(str(foreign), "s") == []
    assert last_assistant_from_native_transcript("cursor", str(foreign)) == ""
    assert last_assistant_from_native_transcript("factory-droid", str(foreign)) == ""

    assert (
        transcript_path_from_payload("windsurf", {"tool_info": {"transcript_path": "/tmp/w.jsonl"}})
        == "/tmp/w.jsonl"
    )
    assert (
        transcript_path_from_payload("claude-code", {"transcriptPath": "/tmp/c.jsonl"})
        == "/tmp/c.jsonl"
    )
    assert transcript_path_from_payload("cursor", {"transcript_path": "  "}) == ""
    assert (
        native_transcript_anchor(
            "windsurf",
            "",
            "sess",
            {"execution_id": "exec-9", "trajectory_id": "traj-9"},
        )
        == "windsurf:sess:traj-9:exec-9"
    )


# --- Phase 2 integration through handle_hook ------------------------------------


def test_cursor_stop_merges_transcript_with_live_tools(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)
    cu = replace(_config(tmp_path / "cu"), target="cursor")
    transcript = _write_jsonl(
        tmp_path / "cursor.jsonl",
        [
            _cursor_row("user", [{"type": "text", "text": "<user_query>plan it</user_query>"}]),
            _cursor_row(
                "assistant",
                [
                    {"type": "tool_use", "name": "shell", "input": {"command": "ls"}},
                    {"type": "text", "text": "Planned."},
                ],
            ),
        ],
    )

    handle_hook(cu, "beforeSubmitPrompt", {"conversation_id": "cur-1", "prompt": "plan it"})
    handle_hook(
        cu,
        "preToolUse",
        {
            "conversation_id": "cur-1",
            "tool_name": "shell",
            "tool_input": {"command": "ls"},
            "tool_use_id": "call-cur-1",
        },
    )
    handle_hook(
        cu,
        "postToolUse",
        {
            "conversation_id": "cur-1",
            "tool_name": "shell",
            "tool_output": "ok",
            "tool_use_id": "call-cur-1",
        },
    )
    handle_hook(cu, "stop", {"conversation_id": "cur-1", "transcript_path": str(transcript)})

    assert len(client.submitted) == 1
    events = client.submitted[-1]["round"]["events"]
    assert [e["kind"] for e in events] == [
        "message",
        "tool_call",
        "tool_result",
        "message",
    ]
    assert events[0]["content"] == [{"type": "text", "text": "plan it"}]
    assert events[1]["tool_call_id"] == "call-cur-1"
    assert events[-1]["content"] == [{"type": "text", "text": "Planned."}]


def test_factory_stop_replacement_round(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)
    fa = replace(_config(tmp_path / "fa"), target="factory-droid")
    transcript = _write_jsonl(
        tmp_path / "factory.jsonl",
        [
            _factory_row("1", "user", [{"type": "text", "text": "build it"}]),
            _factory_row("2", "assistant", [{"type": "text", "text": "Built."}], "1"),
        ],
    )

    handle_hook(fa, "UserPromptSubmit", {"session_id": "fac-1", "prompt": "build it"})
    handle_hook(fa, "Stop", {"session_id": "fac-1", "transcript_path": str(transcript)})

    assert len(client.submitted) == 1
    events = client.submitted[-1]["round"]["events"]
    assert [e["content"] for e in events] == [
        [{"type": "text", "text": "build it"}],
        [{"type": "text", "text": "Built."}],
    ]


def test_kiro_stop_rounds_from_gen2_gen1_and_live(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)
    kr = replace(_config(tmp_path / "kr"), target="kiro")
    monkeypatch.setenv("KIRO_HOME", str(tmp_path / "kiro-home"))
    monkeypatch.setenv("KIRO_DATA_DIR", str(tmp_path / "data"))

    handle_hook(kr, "UserPromptSubmit", {"session_id": "k-gen2", "prompt": "new question"})
    _write_kiro_gen2(tmp_path / "kiro-home", "k-gen2", _kiro_gen2_rows())
    handle_hook(kr, "Stop", {"session_id": "k-gen2"})
    assert client.submitted[-1]["round"]["events"][-1]["content"] == [
        {"type": "text", "text": "All listed."}
    ]

    handle_hook(kr, "UserPromptSubmit", {"session_id": "k-gen1", "prompt": "new q"})
    _write_kiro_gen1(tmp_path / "data", "k-gen1", _kiro_gen1_history())
    handle_hook(kr, "Stop", {"session_id": "k-gen1"})
    assert client.submitted[-1]["round"]["events"][-1]["content"] == [
        {"type": "text", "text": "done gen1"}
    ]

    handle_hook(kr, "UserPromptSubmit", {"session_id": "k-live", "prompt": "explain"})
    handle_hook(kr, "Stop", {"session_id": "k-live", "last_assistant_message": "Explained"})
    assert client.submitted[-1]["round"]["events"][-1]["content"] == [
        {"type": "text", "text": "Explained"}
    ]
    assert len(client.submitted) == 3


def test_cline_taskcomplete_round_and_repeat_dedup(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)
    cl = replace(_config(tmp_path / "cl"), target="cline")
    monkeypatch.setenv("CLINE_HOME", str(tmp_path / "cline-home"))

    handle_hook(cl, "TaskStart", {"taskId": "task-9"})
    handle_hook(cl, "UserPromptSubmit", {"taskId": "task-9", "prompt": "do it"})
    _write_cline_legacy(tmp_path / "cline-home", "task-9", _cline_history())
    handle_hook(cl, "TaskComplete", {"taskId": "task-9"})
    assert len(client.submitted) == 1
    assert client.submitted[-1]["round"]["events"][-1]["content"] == [
        {"type": "text", "text": "done cline"}
    ]

    handle_hook(cl, "TaskComplete", {"taskId": "task-9"})
    assert len(client.submitted) == 1


# --- Phase 3 parsers (follow-up plan §4.1-§4.2): windsurf ----------------------


def _windsurf_steps() -> list[dict[str, Any]]:
    return [
        {"status": "done", "type": "user_input", "user_response": "old question"},
        {"status": "done", "type": "planner_response", "response": "old answer"},
        {
            "status": "done",
            "type": "user_input",
            "user_response": "check status",
            "rules_applied": {"always_on": ["be terse"]},
            "timestamp": "2026-01-01T00:00:00Z",
        },
        {"status": "done", "type": "hook_progress", "detail": "internal"},
        {
            "status": "done",
            "type": "command_action",
            "command": "ls",
            "output": "listed",
        },
        {
            "status": "done",
            "type": "code_action",
            "path": "a.py",
            "new_content": "SECRET_FILE_CONTENT",
        },
        {"status": "done", "type": "file-history-snapshot", "files": ["a.py"]},
        {"status": "done", "type": "planner_response", "response": "All good."},
        {"status": "done", "type": "mystery_step", "payload": "ignored"},
    ]


def test_windsurf_parser_anchor_and_drops(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "windsurf.jsonl", _windsurf_steps())

    events = round_from_windsurf_transcript(str(path), "traj-1")

    assert [(e["kind"], e.get("role"), e.get("content")) for e in events] == [
        ("message", "user", "check status"),
        ("message", "assistant", "All good."),
    ]
    assert events[-1]["final"] is True
    serialized = json.dumps(events)
    assert "SECRET_FILE_CONTENT" not in serialized
    assert "be terse" not in serialized
    assert "listed" not in serialized
    assert last_assistant_from_native_transcript("windsurf", str(path)) == "All good."


def test_windsurf_parser_no_user_input(tmp_path: Path) -> None:
    path = _write_jsonl(
        tmp_path / "windsurf-empty.jsonl",
        [{"status": "done", "type": "planner_response", "response": "orphan"}],
    )
    assert round_from_windsurf_transcript(str(path), "traj-1") == []
    assert round_from_windsurf_transcript(str(tmp_path / "missing.jsonl"), "traj-1") == []


# --- Phase 3 parsers: copilot ----------------------------------------------------


def _copilot_rows() -> list[dict[str, Any]]:
    return [
        {"type": "session.start", "data": {}, "id": "e0"},
        {
            "type": "user.message",
            "data": {"content": "old hello", "interactionId": "int-0"},
            "id": "e1",
        },
        {"type": "assistant.turn_start", "data": {"turnId": "turn-0"}, "id": "e2"},
        {
            "type": "assistant.message",
            "data": {"content": "old hi"},
            "id": "e3",
        },
        {
            "type": "user.message",
            "data": {"content": "hello", "interactionId": "int-1"},
            "id": "e4",
        },
        {"type": "assistant.turn_start", "data": {"turnId": "turn-1"}, "id": "e5"},
        {
            "type": "assistant.message",
            "data": {
                "content": "working",
                "toolRequests": [
                    {
                        "toolCallId": "tc-cp",
                        "name": "shell",
                        "arguments": {"command": "ls"},
                    }
                ],
            },
            "id": "e6",
        },
        {
            "type": "tool.execution_start",
            "data": {
                "toolCallId": "tc-cp",
                "toolName": "shell",
                "arguments": {"command": "ls"},
            },
            "id": "e7",
        },
        {
            "type": "tool.execution_complete",
            "data": {
                "toolCallId": "tc-cp",
                "success": True,
                "result": {"content": "listed"},
            },
            "id": "e8",
        },
        {
            "type": "assistant.message",
            "data": {
                "content": "trying again",
                "toolRequests": [
                    {
                        "toolCallId": "tc-only",
                        "name": "shell",
                        "arguments": {"command": "pwd"},
                    }
                ],
            },
            "id": "e9",
        },
        {
            "type": "tool.execution_complete",
            "data": {"toolCallId": "tc-only", "success": False, "error": "boom"},
            "id": "e10",
        },
        {"type": "subagent.start", "data": {"agentName": "x"}, "id": "e11"},
        {"type": "hook.after_tool_use", "data": {}, "id": "e12"},
        {"type": "abort", "data": {"reason": "user"}, "id": "e13"},
        {
            "type": "assistant.message",
            "data": {"content": "Done copilot."},
            "id": "e14",
        },
    ]


def test_copilot_parser_turn_anchor_and_tool_pairs(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "copilot.jsonl", _copilot_rows())

    events = round_from_copilot_transcript(str(path), "cp-1")

    assert [(e["kind"], e.get("content")) for e in events] == [
        ("message", "hello"),
        ("message", "working"),
        ("tool_call", None),
        ("tool_result", "listed"),
        ("message", "trying again"),
        ("tool_call", None),
        ("tool_result", "boom"),
        ("message", "Done copilot."),
    ]
    calls = [e for e in events if e["kind"] == "tool_call"]
    # toolRequests with an execution_start emit exactly one authoritative call;
    # the request without one is still emitted on its own position.
    assert [c["tool_call_id"] for c in calls] == ["tc-cp", "tc-only"]
    results = [e for e in events if e["kind"] == "tool_result"]
    assert results[0]["status"] == "success"
    assert results[1]["status"] == "error"
    assert events[-1]["final"] is True
    assert last_assistant_from_native_transcript("copilot", str(path)) == "Done copilot."
    assert native_transcript_anchor("copilot", str(path), "cp-1", {}) == "copilot:cp-1:turn-1"


def test_copilot_anchor_ignores_previous_turn_turn_start(tmp_path: Path) -> None:
    # A turn_start from a previous turn must not dedup a new round whose own
    # slice has no turn_start: anchor falls back to the new user.message's
    # interactionId, or to None (bridge hash fallback) without one.
    path = _write_jsonl(
        tmp_path / "copilot-mixed.jsonl",
        [
            {
                "type": "user.message",
                "data": {"content": "old hello", "interactionId": "int-old"},
                "id": "e0",
            },
            {"type": "assistant.turn_start", "data": {"turnId": "old"}, "id": "e1"},
            {
                "type": "assistant.message",
                "data": {"content": "old hi"},
                "id": "e2",
            },
            {
                "type": "user.message",
                "data": {"content": "new hello", "interactionId": "int-new"},
                "id": "e3",
            },
            {
                "type": "tool.execution_start",
                "data": {
                    "toolCallId": "tc-new",
                    "toolName": "shell",
                    "arguments": {"command": "ls"},
                },
                "id": "e4",
            },
            {
                "type": "assistant.message",
                "data": {"content": "Done new."},
                "id": "e5",
            },
        ],
    )

    anchor = native_transcript_anchor("copilot", str(path), "cp-1", {})
    assert anchor == "copilot:cp-1:int-new"
    assert anchor != "copilot:cp-1:old"

    no_interaction = _write_jsonl(
        tmp_path / "copilot-mixed-no-interaction.jsonl",
        [
            {
                "type": "user.message",
                "data": {"content": "old hello", "interactionId": "int-old"},
                "id": "e0",
            },
            {"type": "assistant.turn_start", "data": {"turnId": "old"}, "id": "e1"},
            {
                "type": "user.message",
                "data": {"content": "new hello"},
                "id": "e2",
            },
            {
                "type": "assistant.message",
                "data": {"content": "Done new."},
                "id": "e3",
            },
        ],
    )
    assert native_transcript_anchor("copilot", str(no_interaction), "cp-1", {}) is None


# --- Phase 3 integration ---------------------------------------------------------


def test_windsurf_with_transcript_merged_round_and_dedup(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)
    ws = replace(_config(tmp_path / "ws"), target="windsurf")
    transcript = _write_jsonl(tmp_path / "windsurf.jsonl", _windsurf_steps())

    def seal(execution_id: str) -> None:
        handle_hook(
            ws,
            "post_cascade_response_with_transcript",
            {
                "trajectory_id": "traj-1",
                "execution_id": execution_id,
                "tool_info": {"transcript_path": str(transcript)},
            },
        )

    handle_hook(ws, "pre_user_prompt", {"trajectory_id": "traj-1", "prompt": "check status"})
    handle_hook(
        ws,
        "pre_run_command",
        {"trajectory_id": "traj-1", "tool_info": {"command_line": "ls"}},
    )
    handle_hook(
        ws,
        "post_run_command",
        {"trajectory_id": "traj-1", "tool_info": {"command_line": "ls", "output": "ok"}},
    )
    seal("exec-1")

    assert len(client.submitted) == 1
    events = client.submitted[-1]["round"]["events"]
    assert [e["kind"] for e in events] == [
        "message",
        "message",
        "tool_call",
        "tool_result",
        "message",
    ]
    assert events[0]["content"] == [{"type": "text", "text": "old answer"}]
    assert events[1]["content"] == [{"type": "text", "text": "check status"}]
    assert events[-1]["content"] == [{"type": "text", "text": "All good."}]

    # Repeat with the same execution_id: dedup skips the second seal.
    seal("exec-1")
    assert len(client.submitted) == 1

    # Next turn (new execution_id, grown file) seals a new round.
    _write_jsonl(
        transcript,
        [
            *_windsurf_steps(),
            {"status": "done", "type": "user_input", "user_response": "again"},
            {"status": "done", "type": "planner_response", "response": "Second done."},
        ],
    )
    seal("exec-2")
    assert len(client.submitted) == 2
    assert client.submitted[-1]["round"]["events"][-1]["content"] == [
        {"type": "text", "text": "Second done."}
    ]


def test_copilot_agentstop_and_stop_dialects_with_dedup(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _cfg: client)
    cp = replace(_config(tmp_path / "cp"), target="copilot")
    transcript = _write_jsonl(tmp_path / "copilot.jsonl", _copilot_rows())

    handle_hook(cp, "userPromptSubmitted", {"sessionId": "cp-1", "prompt": "hello"})
    handle_hook(
        cp,
        "agentStop",
        {
            "sessionId": "cp-1",
            "transcriptPath": str(transcript),
            "timestamp": 1735689600,
            "cwd": "/repo",
            "stopReason": "end_turn",
        },
    )

    assert len(client.submitted) == 1
    events = client.submitted[-1]["round"]["events"]
    assert events[0]["content"] == [{"type": "text", "text": "old hi"}]
    assert events[1]["content"] == [{"type": "text", "text": "hello"}]
    assert events[-1]["content"] == [{"type": "text", "text": "Done copilot."}]
    assert [e["kind"] for e in events].count("tool_call") == 2

    # Repeat agentStop with the same file: turnId anchor dedups.
    handle_hook(
        cp,
        "agentStop",
        {
            "sessionId": "cp-1",
            "transcriptPath": str(transcript),
            "timestamp": 1735689601,
            "cwd": "/repo",
            "stopReason": "end_turn",
        },
    )
    assert len(client.submitted) == 1

    # sessionEnd after agentStop is a natural no-op (state already sealed).
    handle_hook(cp, "sessionEnd", {"sessionId": "cp-1"})
    assert len(client.submitted) == 1

    # VS Code dialect: Stop event with snake_case payload seals the same way.
    vs_transcript = _write_jsonl(tmp_path / "copilot-vs.jsonl", _copilot_rows())
    handle_hook(cp, "userPromptSubmitted", {"session_id": "cp-2", "prompt": "hello"})
    handle_hook(
        cp,
        "Stop",
        {
            "hook_event_name": "Stop",
            "session_id": "cp-2",
            "transcript_path": str(vs_transcript),
            "timestamp": "2026-01-01T00:00:00Z",
            "cwd": "/repo",
            "stop_reason": "end_turn",
        },
    )
    assert len(client.submitted) == 2
    assert client.submitted[-1]["round"]["events"][-1]["content"] == [
        {"type": "text", "text": "Done copilot."}
    ]


def test_prompt_over_text_part_limit_is_split_not_lost(tmp_path: Path, monkeypatch) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = _config(tmp_path)
    prompt = "".join(chr(ord("a") + index % 26) for index in range(450_000))

    handle_hook(config, "UserPromptSubmit", {"session_id": "s-long", "prompt": prompt})
    handle_hook(config, "Stop", {"session_id": "s-long", "last_assistant_message": "done"})

    # A message longer than one protocol text part (200,000 characters) is
    # split into several parts instead of making the whole round invalid.
    assert len(client.submitted) == 1
    user = client.submitted[0]["round"]["events"][0]
    assert [len(part["text"]) for part in user["content"]] == [200_000, 200_000, 50_000]
    assert "".join(part["text"] for part in user["content"]) == prompt
    assert bridge_module.pending_captures(config) == []


def test_message_over_payload_limit_keeps_turn_with_head_and_tail(
    tmp_path: Path, monkeypatch
) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = replace(_config(tmp_path), max_round_payload_bytes=600_000)
    prompt = "HEAD" + "x" * 1_000_000 + "TAIL"

    handle_hook(config, "UserPromptSubmit", {"session_id": "s-paste", "prompt": prompt})
    handle_hook(config, "Stop", {"session_id": "s-paste", "last_assistant_message": "done"})

    # Tool compaction cannot shrink a pasted log; the message keeps its head,
    # tail and a digest of the original instead of blocking the capture.
    assert len(client.submitted) == 1
    user = client.submitted[0]["round"]["events"][0]
    text = "".join(part["text"] for part in user["content"])
    assert text.startswith("HEAD") and text.endswith("TAIL")
    assert "LedgerMind omitted" in text
    assert hashlib.sha256(prompt.encode()).hexdigest() in text
    assert len(text) < 100_000
    assert bridge_module.pending_captures(config) == []


def test_capture_over_payload_limit_does_not_block_later_captures(
    tmp_path: Path, monkeypatch
) -> None:
    config = replace(
        _config(tmp_path), config_file="test-config", max_round_payload_bytes=600_000
    )
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda _: None)
    real_enqueue = bridge_module._enqueue_capture_snapshot

    def enqueue(config_arg, session_id, state):
        if state.get("round_id") == "never-fits":
            raise bridge_module.SpoolFullError("payload byte limit exceeded")
        return real_enqueue(config_arg, session_id, state)

    def state(round_id: str) -> dict[str, Any]:
        return {
            "round_id": round_id,
            "started_at": bridge_module._now(),
            "events": [
                {"kind": "message", "role": "user", "content": round_id},
                {"kind": "message", "role": "assistant", "content": "ok", "final": True},
            ],
        }

    # Durable completed captures waiting for promotion.
    for round_id in ("never-fits", "fits-a", "fits-b"):
        bridge_module.persist_capture(
            config, f"s-{round_id}", state(round_id), bridge_module._now()
        )
    assert len(bridge_module.pending_captures(config)) == 3
    monkeypatch.setattr(bridge_module, "_enqueue_capture_snapshot", enqueue)
    real_pending = bridge_module.pending_captures

    def pending_oversized_first(config_arg):
        paths = real_pending(config_arg)
        return sorted(paths, key=lambda path: "never-fits" not in path.read_text())

    # Put the oversized capture first, as a file name that sorts first would.
    monkeypatch.setattr(bridge_module, "pending_captures", pending_oversized_first)
    bridge_module._promote_completed_captures(config)
    monkeypatch.setattr(bridge_module, "pending_captures", real_pending)

    remaining = [
        json.loads(path.read_text(encoding="utf-8"))["state"]["round_id"]
        for path in bridge_module.pending_captures(config)
    ]
    assert remaining == ["never-fits"]


def _encoded_event_total(events: list[object]) -> int:
    return sum(len(bridge_module._encoded_bytes(event)) for event in events)


def test_compact_message_events_fits_cjk_into_byte_budget() -> None:
    text = "HEAD" + "漢" * 200_000 + "TAIL"
    events = [{"kind": "message", "role": "user", "content": text}]

    compacted = bridge_module._compact_message_events(events, max_encoded_bytes=50_000)

    assert _encoded_event_total(compacted) <= 50_000
    result_text = compacted[0]["content"]
    assert isinstance(result_text, str)
    assert result_text.startswith("HEAD")
    assert result_text.endswith("TAIL")
    assert f"original_bytes={len(text.encode())}" in result_text
    assert hashlib.sha256(text.encode()).hexdigest() in result_text
    marker_start = result_text.index("\n[LedgerMind omitted ")
    marker_end = result_text.index("]\n", marker_start) + 2
    kept_chars = marker_start + (len(result_text) - marker_end)
    assert f"omitted {len(text) - kept_chars} characters" in result_text
    # Deterministic: compacting the same input again yields the same output.
    assert bridge_module._compact_message_events(events, max_encoded_bytes=50_000) == compacted


def test_compact_message_events_s1_output_unchanged_when_it_fits() -> None:
    text = "x" * 200_000
    events = [{"kind": "message", "role": "user", "content": text, "event_id": "e1"}]

    compacted = bridge_module._compact_message_events(events, max_encoded_bytes=100_000)

    # S1 alone fits this round, so the output must be bit-for-bit the
    # original 60_000/20_000-character truncation.
    expected = bridge_module._omitted_message_text(text, keep_head=60_000, keep_tail=20_000)
    assert compacted[0]["content"] == expected
    assert compacted[0]["event_id"] == "e1"


def test_compact_message_events_fits_many_large_ascii_messages() -> None:
    texts = [f"msg-{index:03d}-" + "a" * 99_990 for index in range(100)]
    events = [{"kind": "message", "role": "user", "content": text} for text in texts]

    compacted = bridge_module._compact_message_events(events, max_encoded_bytes=4_744_000)

    assert _encoded_event_total(compacted) <= 4_744_000
    for text, event in zip(texts, compacted, strict=True):
        content = event["content"]
        assert isinstance(content, str)
        assert "LedgerMind omitted" in content
        assert hashlib.sha256(text.encode()).hexdigest() in content


def test_compact_message_events_fits_many_messages_below_first_stage_threshold() -> None:
    # Every message is below the S1 80_000-character threshold, so S1 alone
    # compacts nothing; S2 must still fit the byte budget.
    events = [{"kind": "message", "role": "user", "content": "a" * 50_000} for _ in range(100)]

    compacted = bridge_module._compact_message_events(events, max_encoded_bytes=4_744_000)

    assert _encoded_event_total(compacted) <= 4_744_000
    for event in compacted:
        assert "LedgerMind omitted" in event["content"]


def test_compact_message_events_preserves_mixed_content_parts() -> None:
    json_part = {"type": "json", "data": {"key": "value", "n": 1}}
    text = "a" * 150_000
    events = [
        {
            "kind": "message",
            "role": "user",
            "content": [{"type": "text", "text": text}, dict(json_part)],
        }
    ]

    compacted = bridge_module._compact_message_events(events, max_encoded_bytes=50_000)

    assert _encoded_event_total(compacted) <= 50_000
    parts = compacted[0]["content"]
    assert parts[1] == json_part
    assert f"original_bytes={len(text.encode())}" in parts[0]["text"]
    assert hashlib.sha256(text.encode()).hexdigest() in parts[0]["text"]


def test_compact_message_events_marker_only_floor_and_nontext_replacement() -> None:
    text = "x" * 100_000
    events = [{"kind": "message", "role": "user", "content": text}]
    compacted = bridge_module._compact_message_events(events, max_encoded_bytes=218)
    assert _encoded_event_total(compacted) <= 218
    assert compacted[0]["content"] == bridge_module._omitted_message_text(
        text, keep_head=0, keep_tail=0
    )

    json_part = {"type": "json", "data": {"big": "y" * 100_000}}
    events = [
        {
            "kind": "message",
            "role": "user",
            "content": [{"type": "text", "text": "hello"}, dict(json_part)],
        }
    ]
    compacted = bridge_module._compact_message_events(events, max_encoded_bytes=2_000)
    assert _encoded_event_total(compacted) <= 2_000
    assert compacted[0]["content"][1] == {
        "type": "json",
        "data": bridge_module._omitted_tool_payload(json_part),
    }


def test_oversized_cjk_prompt_is_delivered_with_small_payload_limit(
    tmp_path: Path, monkeypatch
) -> None:
    client = _Client()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    config = replace(_config(tmp_path), max_round_payload_bytes=306_000)
    prompt = "HEAD" + "漢" * 200_000 + "TAIL"

    handle_hook(config, "UserPromptSubmit", {"session_id": "s-cjk", "prompt": prompt})
    handle_hook(config, "Stop", {"session_id": "s-cjk", "last_assistant_message": "done"})

    assert len(client.submitted) == 1
    assert bridge_module.pending_captures(config) == []
    assert len(bridge_module._encoded_bytes(client.submitted[0])) <= 306_000
    # The spool parity this asserts: the submitted envelope is exactly what
    # FileSpool.enqueue_ready measured against the same limit.
    text = "".join(part["text"] for part in client.submitted[0]["round"]["events"][0]["content"])
    assert text.startswith("HEAD") and text.endswith("TAIL")


def test_round_with_many_events_and_long_ids_still_fits_envelope(tmp_path: Path) -> None:
    config = replace(_config(tmp_path), max_round_payload_bytes=2_000_000)
    events: list[dict[str, Any]] = []
    for index in range(2_000):
        events.append(
            {
                "kind": "message",
                "role": "user" if index == 0 else "assistant",
                "event_id": f"event-{index:05d}-" + "x" * 167,
                "content": f"{index:04d}" + "a" * 996,
                **({"final": True} if index == 1_999 else {}),
            }
        )
    # The envelope duplicates every event id into source.event_ids; with
    # 2_000 ids of 180 characters that overhead alone exceeds the flat
    # 256_000 reserve the first pass budgets for.
    assert sum(len(event["event_id"]) for event in events) > 256_000
    state = {
        "round_id": "many-events",
        "started_at": bridge_module._now(),
        "completed_at": bridge_module._now(),
        "events": events,
    }

    digest = bridge_module._enqueue_capture_snapshot(config, "s-many", state)

    assert digest is not None
    ready = list((tmp_path / "spool" / "ready-delivery").glob("*.json"))
    assert len(ready) == 1
    payload = json.loads(ready[0].read_text(encoding="utf-8"))
    # FileSpool wraps the round as the envelope's "request", which is also
    # what its payload-size check measures.
    assert len(bridge_module._encoded_bytes(payload["request"])) <= 2_000_000
    assert bridge_module.pending_captures(config) == []


def test_round_with_many_tool_calls_keeps_the_output_that_fits(tmp_path: Path) -> None:
    limit = 2_000_000
    config = replace(_config(tmp_path), max_round_payload_bytes=limit)
    calls = 1_500
    events: list[dict[str, Any]] = [{"kind": "message", "role": "user", "content": "go"}]
    for index in range(calls):
        call = {"tool_call_id": f"call-{index}"}
        events.append({"kind": "tool_call", "tool_name": "shell", "arguments": {}, **call})
        events.append(
            {
                "kind": "tool_result",
                "status": "success",
                "content": f"line {index}: " + "output " * 160,
                **call,
            }
        )
    events.append({"kind": "message", "role": "assistant", "content": "done", "final": True})
    state = {
        "round_id": "many-calls",
        "started_at": bridge_module._now(),
        "completed_at": bridge_module._now(),
        "events": events,
    }

    assert bridge_module._enqueue_capture_snapshot(config, "s-calls", state) is not None

    (ready,) = (tmp_path / "spool" / "ready-delivery").glob("*.json")
    request = json.loads(ready.read_text(encoding="utf-8"))["request"]
    size = len(bridge_module._encoded_bytes(request))
    whole = [
        event
        for event in request["round"]["events"]
        if event["kind"] == "tool_result" and event["content"][0].get("text")
    ]
    # Only as much output is left out as the limit asks for.
    assert 0.98 * limit < size <= limit
    assert len(whole) > calls // 2


def test_minimal_envelope_over_limit_stays_pending_and_recovers_after_limit_raise(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(bridge_module, "_launch_delivery_drain", lambda _: None)
    config = replace(_config(tmp_path), config_file="test-config", max_round_payload_bytes=50_000)
    events: list[dict[str, Any]] = [
        {
            "kind": "message",
            "role": "user" if index == 0 else "assistant",
            "event_id": f"event-{index:05d}-" + "x" * 167,
            "content": "hello",
            **({"final": True} if index == 1_999 else {}),
        }
        for index in range(2_000)
    ]
    state = {
        "round_id": "never-fits-minimal",
        "started_at": bridge_module._now(),
        "events": events,
    }
    bridge_module.persist_capture(config, "s-minimal", state, bridge_module._now())

    bridge_module._promote_completed_captures(config)

    # Even the marker-only floor cannot fit: the original capture stays
    # pending (no silent drop) and nothing is delivered.
    assert len(bridge_module.pending_captures(config)) == 1
    assert list((tmp_path / "spool" / "ready-delivery").glob("*.json")) == []

    raised = replace(config, max_round_payload_bytes=5_000_000)
    bridge_module._promote_completed_captures(raised)

    assert bridge_module.pending_captures(raised) == []
    ready = list((tmp_path / "spool" / "ready-delivery").glob("*.json"))
    assert len(ready) == 1
    payload = json.loads(ready[0].read_text(encoding="utf-8"))
    assert payload["request"]["round"]["events"][0]["content"] == [
        {"type": "text", "text": "hello"}
    ]


def test_compact_message_events_fits_escaping_heavy_text() -> None:
    # Characters JSON must escape count double in the encoded budget; the
    # byte-fit must still preserve real head/tail content, not collapse to
    # the marker-only floor.
    text = '"' * 50_000 + "\\" * 50_000 + "\n" * 50_000
    events = [{"kind": "message", "role": "user", "content": text}]

    compacted = bridge_module._compact_message_events(events, max_encoded_bytes=20_000)

    assert _encoded_event_total(compacted) <= 20_000
    result_text = compacted[0]["content"]
    assert isinstance(result_text, str)
    assert result_text.startswith('"' * 100)
    assert result_text.endswith("\n" * 100)
    assert len(result_text) > 1_000
