from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ledgermind_integrations.adapters.lifecycle import LifecycleConfig, handle_hook
from ledgermind_integrations.adapters.lifecycle import bridge as bridge_module
from ledgermind_integrations.host_hook_timeouts import hook_budget_seconds
from ledgermind_integrations.runtime import lease as lease_module
from ledgermind_integrations.runtime.client import LedgerMindNetworkError
from ledgermind_integrations.runtime.lease import RuntimeBootstrapPendingError, RuntimeLease
from ledgermind_integrations.runtime.platform import file_lock
from ledgermind_integrations.runtime.spool import FileSpool


class _TimedClient:
    """Fake client that records the timeout in force when each request is sent."""

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        self.heartbeats: list[str] = []
        self.heartbeat_timeouts: list[float] = []
        self.releases: list[str] = []
        self.release_timeouts: list[float] = []
        self.retrieve_timeouts: list[float] = []

    def runtime_acquire(self, **_kwargs: object) -> dict[str, str]:
        return {"lease_id": "lease-1"}

    def runtime_heartbeat(self, lease_id: str) -> dict[str, str]:
        self.heartbeats.append(lease_id)
        self.heartbeat_timeouts.append(self.timeout)
        return {"status": "ok"}

    def runtime_release(self, lease_id: str) -> dict[str, str]:
        self.releases.append(lease_id)
        self.release_timeouts.append(self.timeout)
        return {"status": "released"}

    def retrieve_context(self, **_kwargs: object) -> dict[str, Any]:
        self.retrieve_timeouts.append(self.timeout)
        return {"items": []}


class _FailingHeartbeatClient(_TimedClient):
    def runtime_heartbeat(self, lease_id: str) -> dict[str, str]:
        raise LedgerMindNetworkError("runtime stopped")


class _ProbeClient(_TimedClient):
    def __init__(self, timeout: float) -> None:
        super().__init__(timeout)
        self.probe_timeouts: list[float] = []

    def health_live(self) -> dict[str, Any]:
        self.probe_timeouts.append(self.timeout)
        raise LedgerMindNetworkError("not listening yet")


class _SlowSubmitClient:
    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.submitted: list[str] = []

    def submit_round(self, payload: dict[str, Any]) -> dict[str, str]:
        time.sleep(self.delay)
        self.submitted.append(str(payload["idempotency_key"]))
        return {"status": "accepted"}


class _ConfirmingClient:
    """Fake client whose reply is a confirmed durable round acceptance."""

    def __init__(self) -> None:
        self.timeout: float = 0.0
        self.submitted: list[str] = []

    def submit_round(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.submitted.append(str(payload["idempotency_key"]))
        return {"accepted": True, "raw_round_id": "r1", "status": "accepted"}


def _session_config(tmp_path: Path, **overrides: Any) -> LifecycleConfig:
    config = LifecycleConfig(
        target="codex",
        endpoint="http://127.0.0.1:8765",
        token_file="",
        memory_space_id="codex-default",
        source_instance_id="codex-test",
        profile_id="generation-operational",
        spool_dir=str(tmp_path / "spool"),
        runtime_command="ledgermind",
        enabled=True,
        model_residency_mode="session",
    )
    return replace(config, **overrides)


def _write_state(config: LifecycleConfig, session_id: str, state: dict[str, Any]) -> Path:
    path = Path(config.spool_dir) / "sessions" / f"{session_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def _forbidden(name: str) -> Callable[..., None]:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError(f"{name} must not run inside a tool hook")

    return fail


def test_tool_hooks_without_a_lease_never_acquire_or_bootstrap(tmp_path: Path, monkeypatch) -> None:
    config = _session_config(tmp_path)
    client = _TimedClient(timeout=5.0)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    monkeypatch.setattr(RuntimeLease, "acquire", _forbidden("RuntimeLease.acquire"))

    handle_hook(config, "PreToolUse", {"session_id": "session-1", "tool_name": "shell"})
    handle_hook(config, "PostToolUse", {"session_id": "session-1", "tool_name": "shell"})

    assert client.heartbeats == []
    assert client.releases == []


def test_tool_heartbeat_is_sent_with_a_timeout_inside_the_hook_budget(
    tmp_path: Path, monkeypatch
) -> None:
    config = _session_config(tmp_path)
    _write_state(config, "session-1", {"runtime_lease_id": "lease-1"})
    client = _TimedClient(timeout=120.0)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)

    handle_hook(config, "PreToolUse", {"session_id": "session-1", "tool_name": "shell"})

    assert client.heartbeats == ["lease-1"]
    assert max(client.heartbeat_timeouts) <= hook_budget_seconds("codex", "PreToolUse")


def test_failed_tool_heartbeat_drops_the_lease_for_the_next_prompt_to_acquire(
    tmp_path: Path, monkeypatch
) -> None:
    config = _session_config(tmp_path)
    path = _write_state(config, "session-1", {"runtime_lease_id": "lease-1"})
    client = _FailingHeartbeatClient(timeout=5.0)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    monkeypatch.setattr(RuntimeLease, "acquire", _forbidden("RuntimeLease.acquire"))

    handle_hook(config, "PreToolUse", {"session_id": "session-1", "tool_name": "shell"})

    assert "runtime_lease_id" not in json.loads(path.read_text(encoding="utf-8"))


def test_tool_hook_gives_up_on_a_session_lock_held_past_its_budget(
    tmp_path: Path, monkeypatch
) -> None:
    config = _session_config(tmp_path)
    _write_state(config, "session-1", {"runtime_lease_id": "lease-1"})
    client = _TimedClient(timeout=5.0)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    monkeypatch.setattr(bridge_module, "hook_budget_seconds", lambda _target, _event: 0.3)
    lock_path = Path(config.spool_dir) / "sessions" / "session-1.lock"
    finished: list[float] = []

    def run_tool_hook() -> None:
        started = time.monotonic()
        handle_hook(config, "PreToolUse", {"session_id": "session-1", "tool_name": "shell"})
        finished.append(time.monotonic() - started)

    with file_lock(lock_path):
        hook = threading.Thread(target=run_tool_hook, daemon=True)
        hook.start()
        hook.join(timeout=5.0)
        # The lock is still held here: a hook that keeps waiting for it is still running.
        assert not hook.is_alive(), "the tool hook waited on the session lock past its budget"

    assert finished and finished[0] < 2.0
    assert client.heartbeats == []


def test_prompt_bootstrap_past_the_budget_returns_without_recall(
    tmp_path: Path, monkeypatch
) -> None:
    config = _session_config(tmp_path, request_timeout_seconds=120.0)
    client = _TimedClient(timeout=120.0)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    deadlines: list[object] = []

    def still_starting(*_args: object, **kwargs: object) -> None:
        deadlines.append(kwargs.get("deadline"))
        raise RuntimeBootstrapPendingError("LedgerMind runtime is still starting in the background")

    monkeypatch.setattr(RuntimeLease, "acquire", still_starting)

    result = handle_hook(
        config, "UserPromptSubmit", {"session_id": "session-1", "prompt": "Deploy the release"}
    )

    assert result == {}
    assert client.retrieve_timeouts == []
    assert deadlines and isinstance(deadlines[0], float)
    assert deadlines[0] - time.monotonic() <= hook_budget_seconds("codex", "UserPromptSubmit")


def test_prompt_recall_after_a_late_lease_is_cut_to_the_budget_left(
    tmp_path: Path, monkeypatch
) -> None:
    config = _session_config(tmp_path, request_timeout_seconds=120.0)
    client = _TimedClient(timeout=120.0)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    monkeypatch.setattr(
        RuntimeLease, "acquire", lambda *_args, **_kwargs: SimpleNamespace(lease_id="lease-1")
    )

    handle_hook(config, "UserPromptSubmit", {"session_id": "session-1", "prompt": "Deploy"})

    assert client.retrieve_timeouts
    assert max(client.retrieve_timeouts) <= hook_budget_seconds("codex", "UserPromptSubmit")


def test_session_end_release_is_cut_to_the_session_end_budget(tmp_path: Path, monkeypatch) -> None:
    config = _session_config(tmp_path)
    _write_state(config, "session-1", {"runtime_lease_id": "lease-1"})
    client = _TimedClient(timeout=5.0)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)

    handle_hook(config, "SessionEnd", {"session_id": "session-1"})

    assert client.releases == ["lease-1"]
    assert max(client.release_timeouts) <= hook_budget_seconds("codex", "SessionEnd")


def test_stop_delivery_starts_no_round_the_budget_cannot_finish(
    tmp_path: Path, monkeypatch
) -> None:
    config = _session_config(tmp_path, request_timeout_seconds=1.0)
    spool = FileSpool(config.spool_dir)
    for key in ("a", "b", "c"):
        spool.enqueue_ready(key, {"idempotency_key": key, "schema_version": 2})
    client = _SlowSubmitClient(delay=0.8)
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)

    bridge_module._deliver_ready(config, "session-1", deadline=time.monotonic() + 1.5)

    # The first round fits the budget. After 0.8 s less than one request timeout is left,
    # so the other two rounds stay in the spool for the background worker or the next Stop.
    assert client.submitted == ["a"]
    assert spool.stats().ready_delivery == 2


def test_stop_delivery_with_a_realistic_timeout_finishes_the_round(
    tmp_path: Path, monkeypatch
) -> None:
    config = _session_config(tmp_path, target="claude-code", request_timeout_seconds=30.0)
    spool = FileSpool(config.spool_dir)
    spool.enqueue_ready("r1", {"idempotency_key": "r1", "schema_version": 2})
    client = _ConfirmingClient()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    budget = hook_budget_seconds("claude-code", "Stop")
    assert budget is not None and budget > config.request_timeout_seconds

    bridge_module._deliver_ready(config, "session-1", deadline=time.monotonic() + budget)

    assert client.submitted == ["r1"]
    assert spool.stats().ready_delivery == 0


def test_stop_delivery_with_a_timeout_longer_than_the_budget_starts_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    config = _session_config(tmp_path, target="claude-code", request_timeout_seconds=60.0)
    spool = FileSpool(config.spool_dir)
    spool.enqueue_ready("r1", {"idempotency_key": "r1", "schema_version": 2})
    client = _ConfirmingClient()
    monkeypatch.setattr(bridge_module, "_client", lambda _config: client)
    budget = hook_budget_seconds("claude-code", "Stop")
    assert budget is not None and budget < config.request_timeout_seconds

    bridge_module._deliver_ready(config, "session-1", deadline=time.monotonic() + budget)

    # A whole 60 s timeout never fits the 59 s Stop budget: the round waits for
    # the background worker. This is the configuration behind the earlier race.
    assert client.submitted == []
    assert spool.stats().ready_delivery == 1


def test_bootstrap_health_probes_never_wait_past_the_deadline(monkeypatch) -> None:
    client = _ProbeClient(timeout=30.0)
    payload = json.dumps({"lease_id": "lease-1", "endpoint": "http://127.0.0.1:9"})
    monkeypatch.setattr(
        lease_module,
        "_run_bootstrap",
        lambda _client, _arguments, *, deadline: subprocess.CompletedProcess(
            [], 0, stdout=payload, stderr=""
        ),
    )
    monkeypatch.setattr(lease_module, "_launch_detached", lambda _arguments: None)

    with pytest.raises(RuntimeBootstrapPendingError):
        RuntimeLease.acquire(
            client,
            client_id="codex",
            session_id="session-1",
            heartbeat_seconds=10.0,
            bootstrap_command="ledgermind",
            prefer_bootstrap=True,
            deadline=time.monotonic() + 0.5,
        )

    assert client.probe_timeouts
    assert max(client.probe_timeouts) <= 0.5
