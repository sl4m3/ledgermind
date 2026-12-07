from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from ledgermind_local.installer.paths import InstallerPaths
from ledgermind_local.runtime.process import ProcessManager
from ledgermind_local.runtime.supervisor import RuntimeSupervisor


def _wait_for(manager: ProcessManager, name: str) -> None:
    manager.processes[name].process.wait(timeout=60)


def test_child_output_is_written_to_its_log_file(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    manager = ProcessManager(log_dir=logs)

    manager.start(
        {
            "probe": (
                sys.executable,
                "-c",
                (
                    "import sys; print('bootstrap ok'); "
                    "print('bootstrap boom', file=sys.stderr)"
                ),
            )
        }
    )
    _wait_for(manager, "probe")

    text = (logs / "probe.log").read_text(encoding="utf-8")
    assert "bootstrap ok" in text
    assert "bootstrap boom" in text
    assert manager.log_path("probe") == logs / "probe.log"


def test_oversized_log_is_rotated_when_the_next_child_starts(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "probe.log").write_bytes(b"old-" * 100)
    manager = ProcessManager(log_dir=logs, log_rotate_bytes=100)

    manager.start({"probe": (sys.executable, "-c", "print('fresh')")})
    _wait_for(manager, "probe")

    assert (logs / "probe.log.1").read_bytes() == b"old-" * 100
    assert (logs / "probe.log").read_text(encoding="utf-8").strip() == "fresh"


def _write_failing_launcher(bin_dir: Path) -> Path:
    bin_dir.mkdir()
    launcher = bin_dir / "ledgermind-local"
    launcher.write_text(
        "#!/bin/sh\necho 'bootstrap failure detail' >&2\nexit 3\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    return launcher


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX shell launcher")
def test_failed_local_start_reports_the_log_file(tmp_path: Path) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    local_home = paths.data_dir / "local"
    local_home.mkdir(parents=True)
    (local_home / "server.token").write_text("test-token\n", encoding="utf-8")
    launcher = _write_failing_launcher(tmp_path / "bin")
    supervisor = RuntimeSupervisor(
        paths,
        commands={"local": (str(launcher), "--home", str(local_home), "serve")},
        automatic_shutdown=False,
    )

    with pytest.raises(RuntimeError, match="failed to become ready") as failure:
        supervisor.acquire(client="agent", session_id="startup")

    log = paths.logs_dir / "local.log"
    assert str(log) in str(failure.value)
    assert "bootstrap failure detail" in log.read_text(encoding="utf-8")
