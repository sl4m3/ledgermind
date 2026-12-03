"""Tests for cross-platform runtime helpers."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

from ledgermind_integrations.runtime import platform


def test_file_lock_blocks_nonblocking_contender_across_processes(tmp_path: Path) -> None:
    lock_path = tmp_path / "worker.lock"
    hold_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from ledgermind_integrations.runtime.platform import file_lock\n"
        "p = Path(sys.argv[1])\n"
        "with file_lock(p, blocking=False) as acquired:\n"
        "    print(acquired, flush=True)\n"
        "    sys.stdin.read()\n"
    )
    src_dir = str(Path(platform.__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": src_dir}
    holder = subprocess.Popen(
        [sys.executable, "-c", hold_code, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "True"
        with platform.file_lock(lock_path, blocking=False) as acquired_second:
            assert acquired_second is False
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=5)
    assert holder.returncode == 0

    with platform.file_lock(lock_path, blocking=False) as acquired_after:
        assert acquired_after is True


def test_detached_popen_kwargs_posix_and_windows() -> None:
    with mock.patch.object(platform, "IS_WINDOWS", False):
        kwargs = platform.detached_popen_kwargs()
        assert kwargs == {"start_new_session": True, "close_fds": True}

    with mock.patch.object(platform, "IS_WINDOWS", True):
        kwargs = platform.detached_popen_kwargs()
        assert kwargs["close_fds"] is True
        assert "start_new_session" not in kwargs
        assert isinstance(kwargs["creationflags"], int)
        assert kwargs["creationflags"] != 0


def test_private_mode_and_sync_directory_windows_paths(tmp_path: Path) -> None:
    target = tmp_path / "secret.key"
    target.write_text("secret", encoding="utf-8")

    with mock.patch.object(platform, "IS_WINDOWS", True):
        platform.sync_directory(tmp_path)
        platform.set_private_dir_mode(tmp_path)
        with mock.patch.object(platform.subprocess, "run") as run_mock:
            platform.set_private_file_mode(target, restrict_acl=False)
            run_mock.assert_not_called()

        with (
            mock.patch.dict(platform.os.environ, {"USERNAME": "alice", "USERDOMAIN": "WORK"}, clear=False),
            mock.patch.object(platform.subprocess, "run") as run_mock,
        ):
            platform.set_private_file_mode(target, restrict_acl=True)
            run_mock.assert_called_once()
            cmd = run_mock.call_args.args[0]
            assert cmd[0] == "icacls"
            assert str(target) == cmd[1]
            assert "WORK\\alice:(R,W)" in cmd
