from __future__ import annotations

import hashlib
import json
import os
import time
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from ledgermind_integrations.adapters.lifecycle import LifecycleConfig, handle_hook
from ledgermind_integrations.adapters.lifecycle import bridge as bridge_module
from ledgermind_integrations.adapters.lifecycle.config import load_lifecycle_config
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
    assert sorted(texts) == [["first turn", "first answer"], ["second turn", "second answer"]]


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
    assert sorted(request["round"]["events"][0]["content"][0]["text"] for request in requests) == [
        "first turn",
        "second turn",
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
    assert events[0]["content"] == "current question"
    assert events[2]["tool_call_id"] == "call-1"
    assert events[2]["tool_name"] == "terminal"
    assert events[2]["arguments"] == {"command": "run tests"}
    assert events[3]["tool_call_id"] == "call-1"
    assert events[3]["status"] == "success"
    assert events[3]["content"] == "4 segments from Groq"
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
