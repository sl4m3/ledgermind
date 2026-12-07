"""Managed child processes for on-demand Local/Core services."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from ..platform import (
    WINDOWS_BASE_ENV_KEYS,
    detached_popen_kwargs,
    is_pid_running,
    process_start_token,
    terminate_pid_tree,
)

# A log that grows past this size is moved aside when the next child starts.
LOG_ROTATE_BYTES = 10 * 1024 * 1024


def process_start_ticks(pid: int) -> int | str | None:
    """Return an OS-level process birth token so a recycled PID is not trusted."""

    return process_start_token(pid)


@dataclass(slots=True)
class ManagedProcess:
    name: str
    command: tuple[str, ...]
    process: subprocess.Popen[bytes]

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "pid": self.process.pid,
            "command": list(self.command),
            "start_ticks": process_start_ticks(self.process.pid),
        }


class ProcessManager:
    def __init__(
        self,
        *,
        environment_overrides: Mapping[str, str] | None = None,
        log_dir: Path | None = None,
        log_rotate_bytes: int = LOG_ROTATE_BYTES,
    ) -> None:
        self.processes: dict[str, ManagedProcess] = {}
        self._environment_overrides = dict(environment_overrides or {})
        self._log_dir = log_dir
        self._log_rotate_bytes = log_rotate_bytes

    def log_path(self, name: str) -> Path | None:
        """Return the file that receives the output of the child called *name*."""

        return None if self._log_dir is None else self._log_dir / f"{name}.log"

    def start(self, commands: dict[str, Sequence[str]]) -> dict[str, ManagedProcess]:
        for name, command in commands.items():
            if not command or name in self.processes:
                continue
            log = self._open_log(name)
            try:
                process = subprocess.Popen(
                    [str(part) for part in command],
                    stdin=subprocess.DEVNULL,
                    stdout=log if log is not None else subprocess.DEVNULL,
                    stderr=subprocess.STDOUT if log is not None else subprocess.DEVNULL,
                    env=_clean_environment(self._environment_overrides),
                    **detached_popen_kwargs(),
                )
            finally:
                if log is not None:
                    log.close()
            self.processes[name] = ManagedProcess(
                name, tuple(str(part) for part in command), process
            )
        return dict(self.processes)

    def _open_log(self, name: str) -> BinaryIO | None:
        """Open the append-only log of *name*, rotating it first when oversized.

        Rotation happens only here, when no earlier child of this name is still
        writing; the previous generation is kept as ``<name>.log.1``.
        """

        path = self.log_path(name)
        if path is None:
            return None
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            if path.stat().st_size > self._log_rotate_bytes:
                os.replace(path, path.with_name(f"{path.name}.1"))
        except FileNotFoundError:
            pass
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        return os.fdopen(descriptor, "ab")

    def running(self) -> dict[str, ManagedProcess]:
        dead = [
            name
            for name, item in self.processes.items()
            if item.process.poll() is not None
        ]
        for name in dead:
            self.processes.pop(name, None)
        return dict(self.processes)

    def stop(self, *, timeout_seconds: float = 5.0) -> dict[str, int | None]:
        result: dict[str, int | None] = {}
        for name, item in list(self.processes.items())[::-1]:
            if item.process.poll() is None:
                item.process.terminate()
                try:
                    item.process.wait(timeout=timeout_seconds)
                except subprocess.TimeoutExpired:
                    item.process.kill()
                    item.process.wait(timeout=timeout_seconds)
            result[name] = item.process.returncode
            self.processes.pop(name, None)
        return result

    @staticmethod
    def stop_external(
        records: dict[str, object], *, timeout_seconds: float = 5.0
    ) -> dict[str, int | None]:
        """Stop processes recorded by a previous supervisor instance."""

        result: dict[str, int | None] = {}
        for name, raw in records.items():
            if not isinstance(raw, dict):
                continue
            try:
                pid = int(raw["pid"])
            except (KeyError, TypeError, ValueError):
                result[name] = None
                continue
            if not is_pid_running(pid):
                result[name] = None
                continue
            terminate_pid_tree(pid, timeout_seconds=timeout_seconds)
            result[name] = None
        return result


def _clean_environment(overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    environment: dict[str, str] = {}
    for name in (
        "PATH",
        "LANG",
        "LC_ALL",
        "HOME",
        "USER",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "PYTHONPATH",
        *WINDOWS_BASE_ENV_KEYS,
    ):
        value = os.environ.get(name)
        if value:
            environment[name] = value
    if overrides:
        environment.update(
            {
                str(name): str(value)
                for name, value in overrides.items()
                if str(name) and str(value)
            }
        )
    return environment


__all__ = ["ManagedProcess", "ProcessManager"]
