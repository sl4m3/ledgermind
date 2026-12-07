from __future__ import annotations

import socket
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from ledgermind_local.installer.paths import InstallerPaths
from ledgermind_local.runtime import supervisor as supervisor_module
from ledgermind_local.runtime.process import ProcessManager
from ledgermind_local.runtime.state import load_state
from ledgermind_local.runtime.supervisor import RuntimeSupervisor

LOOPBACK = "127.0.0.1"
T0 = 1_000_000.0
BUSY_LINE = "already in use by another process"
EXIT_REASON = "embedding exited with code 3"


def _free_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((LOOPBACK, 0))
        return int(probe.getsockname()[1])
    finally:
        probe.close()


def _busy_listener() -> socket.socket:
    foreign = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    foreign.bind((LOOPBACK, 0))
    foreign.listen(1)
    return foreign


def _local_command() -> tuple[str, ...]:
    return (sys.executable, "-c", "import time; time.sleep(120)")


def _embedding_command(port: int) -> tuple[str, ...]:
    # The port is busy in the tests that use this, so the child is never started.
    return (sys.executable, "-c", "import sys; sys.exit(0)", "--port", str(port))


def _sleeping_embedding(port: int) -> tuple[str, ...]:
    return (sys.executable, "-c", "import time; time.sleep(120)", "--port", str(port))


def _crashing_embedding(port: int, flag: Path) -> tuple[str, ...]:
    # Runs until the flag file exists, then exits with code 3 as a failed model
    # start would.  While the flag exists, every start fails at once.
    code = (
        "import os, sys, time\n"
        f"flag = {str(flag)!r}\n"
        "while not os.path.exists(flag):\n"
        "    time.sleep(0.05)\n"
        "sys.exit(3)\n"
    )
    return (sys.executable, "-c", code, "--port", str(port))


def _runtime(paths: InstallerPaths, port: int) -> RuntimeSupervisor:
    # One supervisor per call mirrors one CLI process per acquire.  Both children
    # sleep, so they stay alive for the status checks and are stopped by the test.
    return RuntimeSupervisor(
        paths,
        commands={"local": _local_command(), "embedding": _sleeping_embedding(port)},
        automatic_shutdown=False,
    )


def _acquire(
    paths: InstallerPaths,
    commands: dict[str, Sequence[str]],
    clock: dict[str, float],
    *,
    at: float,
) -> RuntimeSupervisor:
    clock["value"] = at
    supervisor = RuntimeSupervisor(paths, commands=commands, automatic_shutdown=False)
    supervisor.acquire(client="agent", session_id="series")
    return supervisor


def _reap_embedding(supervisor: RuntimeSupervisor) -> None:
    # A CLI process exits and init reaps the wrapper it started.  This test process
    # stays alive, so wait for the child that the acquire just launched.
    child = supervisor.processes.processes.get("embedding")
    if child is not None:
        child.process.wait(timeout=60)


def _status_at(
    paths: InstallerPaths,
    commands: dict[str, Sequence[str]],
    clock: dict[str, float],
    *,
    at: float,
) -> dict[str, Any]:
    clock["value"] = at
    return RuntimeSupervisor(
        paths, commands=commands, automatic_shutdown=False
    ).status()


def _stop_all(paths: InstallerPaths, commands: dict[str, Sequence[str]]) -> None:
    supervisor = RuntimeSupervisor(paths, commands=commands, automatic_shutdown=False)
    supervisor.stop(force=True)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """Drive the embedding retry schedule without sleeping."""

    now = {"value": T0}
    monkeypatch.setattr(supervisor_module, "_wall_clock", lambda: now["value"])
    return now


@pytest.fixture
def churn(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[object]]:
    """Record every full start of Local and every process-group stop."""

    counted: dict[str, list[object]] = {"starts": [], "stops": []}
    real_start = RuntimeSupervisor._start
    real_stop_external = ProcessManager.stop_external

    def counted_start(self: RuntimeSupervisor) -> None:
        counted["starts"].append(self)
        real_start(self)

    def counted_stop_external(
        records: dict[str, object], *, timeout_seconds: float = 5.0
    ) -> dict[str, int | None]:
        counted["stops"].append(records)
        return real_stop_external(records, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(RuntimeSupervisor, "_start", counted_start)
    monkeypatch.setattr(
        ProcessManager, "stop_external", staticmethod(counted_stop_external)
    )
    return counted


def test_busy_embedding_port_is_reported_by_status_and_launch_log(
    tmp_path: Path,
    clock: dict[str, float],
) -> None:
    foreign = _busy_listener()
    try:
        port = foreign.getsockname()[1]
        paths = InstallerPaths(home_override=tmp_path)
        supervisor = RuntimeSupervisor(
            paths,
            commands={"embedding": _embedding_command(port)},
            automatic_shutdown=False,
        )
        clock["value"] = T0
        supervisor.acquire(client="agent", session_id="embedding")
        status = cast(dict[str, Any], supervisor.status())
    finally:
        foreign.close()

    reason = f"port busy: port {port} is already in use by another process"
    assert status["embedding_port_conflict"] == {
        "port": port,
        "recall": "unavailable",
        "message": (
            f"port {port} is used by another process; semantic recall is unavailable"
        ),
    }
    assert status["embedding_failure"] == {
        "recall": "unavailable",
        "reason": reason,
        "attempts": 1,
        "next_attempt_in_seconds": 0,
    }
    log = (paths.logs_dir / "embedding.log").read_text(encoding="utf-8")
    assert log.count(reason) == 1
    assert "semantic recall is unavailable" in log


def test_free_embedding_port_starts_without_a_recall_failure(tmp_path: Path) -> None:
    port = _free_port()
    paths = InstallerPaths(home_override=tmp_path)
    supervisor = RuntimeSupervisor(
        paths,
        commands={"embedding": _sleeping_embedding(port)},
        automatic_shutdown=False,
    )
    try:
        supervisor.acquire(client="agent", session_id="embedding")
        status = cast(dict[str, Any], supervisor.status())
    finally:
        supervisor.stop(force=True)

    assert status["embedding_port_conflict"] is None
    assert status["embedding_failure"] is None
    assert "embedding" in status["processes"]


def test_status_output_names_the_recall_outage_and_the_log_directory(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ledgermind_local.installer.cli import _emit_recall_and_logs

    _emit_recall_and_logs(
        {
            "embedding_port_conflict": {"port": 8767, "recall": "unavailable"},
            "logs_dir": "/state/ledgermind/logs",
        },
        label_width=14,
    )

    output = capsys.readouterr().out
    assert "Recall:       unavailable, port 8767 is used by another process" in output
    assert "Logs:         /state/ledgermind/logs" in output


def test_doctor_line_names_the_failure_reason_and_next_attempt(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ledgermind_local.installer.cli import _emit_recall_and_logs

    _emit_recall_and_logs(
        {
            "embedding_failure": {
                "recall": "unavailable",
                "reason": "embedding killed by signal 9",
                "attempts": 3,
                "next_attempt_in_seconds": 300,
            },
            "logs_dir": "/state/ledgermind/logs",
        },
        label_width=14,
    )
    _emit_recall_and_logs(
        {
            "embedding_failure": {
                "recall": "unavailable",
                "reason": EXIT_REASON,
                "attempts": 1,
                "next_attempt_in_seconds": 0,
            },
        },
        label_width=14,
    )

    output = capsys.readouterr().out
    assert (
        "Recall:       unavailable, embedding killed by signal 9 "
        "(failed attempts: 3; next attempt in 300 s)"
    ) in output
    assert (
        "Recall:       unavailable, embedding exited with code 3 "
        "(failed attempts: 1; next attempt is due)"
    ) in output


def test_busy_port_does_not_restart_local_on_each_acquire(
    tmp_path: Path,
    clock: dict[str, float],
    churn: dict[str, list[object]],
) -> None:
    foreign = _busy_listener()
    port = foreign.getsockname()[1]
    paths = InstallerPaths(home_override=tmp_path)
    try:
        clock["value"] = T0
        _runtime(paths, port).acquire(client="agent", session_id="first")
        local_pid = load_state(paths.runtime_state)["processes"]["local"]["pid"]
        churn["starts"].clear()
        churn["stops"].clear()
        for offset in (10, 20, 30):
            clock["value"] = T0 + offset
            _runtime(paths, port).acquire(client="agent", session_id="series")
        status = cast(dict[str, Any], _runtime(paths, port).status())
        pid_after = load_state(paths.runtime_state)["processes"]["local"]["pid"]
        log = (paths.logs_dir / "embedding.log").read_text(encoding="utf-8")
        series_starts = list(churn["starts"])
        series_stops = list(churn["stops"])
    finally:
        foreign.close()
        _runtime(paths, port).stop(force=True)

    # Read before the cleanup above, which legitimately stops Local again.
    assert series_starts == []
    assert series_stops == []
    assert pid_after == local_pid
    assert status["running"] is True
    assert status["embedding_port_conflict"]["recall"] == "unavailable"
    # One attempt, an immediate retry at +10 s, then the next one is due at +70 s.
    assert log.count(BUSY_LINE) == 2
    assert status["embedding_failure"]["attempts"] == 2
    assert status["embedding_failure"]["next_attempt_in_seconds"] == 40


def test_freed_port_gets_the_embedding_on_the_next_scheduled_attempt(
    tmp_path: Path,
    clock: dict[str, float],
) -> None:
    foreign = _busy_listener()
    port = foreign.getsockname()[1]
    paths = InstallerPaths(home_override=tmp_path)
    log_path = paths.logs_dir / "embedding.log"
    try:
        clock["value"] = T0
        _runtime(paths, port).acquire(client="agent", session_id="first")
        clock["value"] = T0 + 10
        _runtime(paths, port).acquire(client="agent", session_id="retry")
        foreign.close()
        clock["value"] = T0 + 30
        _runtime(paths, port).acquire(client="agent", session_id="early")
        early = cast(dict[str, Any], _runtime(paths, port).status())
        early_log = log_path.read_text(encoding="utf-8")
        clock["value"] = T0 + 70
        _runtime(paths, port).acquire(client="agent", session_id="due")
        status = cast(dict[str, Any], _runtime(paths, port).status())
        log = log_path.read_text(encoding="utf-8")
    finally:
        foreign.close()
        _runtime(paths, port).stop(force=True)

    assert "embedding" not in early["processes"]
    assert early["embedding_port_conflict"] is not None
    assert early["embedding_failure"]["next_attempt_in_seconds"] == 40
    assert early_log.count(BUSY_LINE) == 2
    assert "embedding" in status["processes"]
    assert status["embedding_port_conflict"] is None
    assert status["embedding_failure"] is None
    assert log.count(BUSY_LINE) == 2
    assert "embedding started after 2 failed attempt(s)" in log


def test_crashing_embedding_never_restarts_local(
    tmp_path: Path,
    clock: dict[str, float],
    churn: dict[str, list[object]],
) -> None:
    flag = tmp_path / "crash"
    flag.write_text("", encoding="utf-8")
    commands: dict[str, Sequence[str]] = {
        "local": _local_command(),
        "embedding": _crashing_embedding(_free_port(), flag),
    }
    paths = InstallerPaths(home_override=tmp_path)
    try:
        _reap_embedding(_acquire(paths, commands, clock, at=T0))
        local_pid = load_state(paths.runtime_state)["processes"]["local"]["pid"]
        churn["starts"].clear()
        churn["stops"].clear()
        for offset in (1, 11, 21):
            _reap_embedding(_acquire(paths, commands, clock, at=T0 + offset))
        status = _status_at(paths, commands, clock, at=T0 + 21)
        pid_after = load_state(paths.runtime_state)["processes"]["local"]["pid"]
        log = (paths.logs_dir / "embedding.log").read_text(encoding="utf-8")
        series_starts = list(churn["starts"])
        series_stops = list(churn["stops"])
    finally:
        _stop_all(paths, commands)

    # Read before the cleanup above, which legitimately stops Local again.
    assert series_starts == []
    assert series_stops == []
    assert pid_after == local_pid
    assert status["running"] is True
    assert status["embedding_failure"]["reason"] == EXIT_REASON
    assert status["embedding_failure"]["attempts"] == 2
    assert log.count(EXIT_REASON) == 2


def test_failing_embedding_is_retried_on_the_back_off_schedule(
    tmp_path: Path,
    clock: dict[str, float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launches: list[float] = []
    real_launch = RuntimeSupervisor._launch_embedding

    def counted_launch(
        self: RuntimeSupervisor,
        command: Sequence[str],
        record: Mapping[str, object],
        now: float,
    ) -> None:
        launches.append(now)
        real_launch(self, command, record, now)

    monkeypatch.setattr(RuntimeSupervisor, "_launch_embedding", counted_launch)
    flag = tmp_path / "crash"
    flag.write_text("", encoding="utf-8")
    commands: dict[str, Sequence[str]] = {
        "local": _local_command(),
        "embedding": _crashing_embedding(_free_port(), flag),
    }
    paths = InstallerPaths(home_override=tmp_path)
    seen: list[tuple[int, int, int]] = []
    try:
        for offset in (0, 1, 30, 61, 361, 660):
            _reap_embedding(_acquire(paths, commands, clock, at=T0 + offset))
            failure = _status_at(paths, commands, clock, at=T0 + offset)[
                "embedding_failure"
            ]
            assert isinstance(failure, dict)
            seen.append(
                (
                    len(launches),
                    int(failure["attempts"]),
                    int(failure["next_attempt_in_seconds"]),
                )
            )
        log = (paths.logs_dir / "embedding.log").read_text(encoding="utf-8")
    finally:
        _stop_all(paths, commands)

    # Immediately after the first failure, then +60 s, then +300 s, then every
    # +300 s.  Each line is the observation time plus the pause, so a status
    # call at a due time launches a new attempt.
    assert launches == [T0, T0 + 1, T0 + 61, T0 + 361]
    assert seen == [
        (1, 1, 0),
        (2, 2, 60),
        (2, 2, 31),
        (3, 3, 300),
        (4, 4, 300),
        (4, 4, 1),
    ]
    assert log.count(EXIT_REASON) == 4


def test_successful_start_resets_the_schedule(
    tmp_path: Path,
    clock: dict[str, float],
) -> None:
    flag = tmp_path / "crash"
    flag.write_text("", encoding="utf-8")
    commands: dict[str, Sequence[str]] = {
        "local": _local_command(),
        "embedding": _crashing_embedding(_free_port(), flag),
    }
    paths = InstallerPaths(home_override=tmp_path)
    try:
        _reap_embedding(_acquire(paths, commands, clock, at=T0))
        first = _status_at(paths, commands, clock, at=T0)["embedding_failure"]
        _reap_embedding(_acquire(paths, commands, clock, at=T0 + 1))
        second = _status_at(paths, commands, clock, at=T0 + 1)["embedding_failure"]
        assert isinstance(first, dict) and first["attempts"] == 1
        assert isinstance(second, dict) and second["attempts"] == 2

        # The child is due at +61 s and now stays up, so it starts successfully.
        flag.unlink()
        stable = _acquire(paths, commands, clock, at=T0 + 61)
        midway = _status_at(paths, commands, clock, at=T0 + 61)
        assert midway["embedding_failure"] is None
        assert load_state(paths.runtime_state)["embedding"]["failures"] == 2

        # Stayed up for 60 s since its launch: the schedule starts over.
        _acquire(paths, commands, clock, at=T0 + 121)
        assert load_state(paths.runtime_state)["embedding"]["failures"] == 0

        # The next failure is again a first failure, retried immediately.
        flag.write_text("", encoding="utf-8")
        child = stable.processes.processes["embedding"]
        child.process.wait(timeout=60)
        failure = _status_at(paths, commands, clock, at=T0 + 121)["embedding_failure"]
    finally:
        _stop_all(paths, commands)

    assert failure == {
        "recall": "unavailable",
        "reason": EXIT_REASON,
        "attempts": 1,
        "next_attempt_in_seconds": 0,
    }
