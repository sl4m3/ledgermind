"""Managed child processes for on-demand Local/Core services."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..platform import (
    WINDOWS_BASE_ENV_KEYS,
    detached_popen_kwargs,
    is_pid_running,
    process_start_token,
    terminate_pid_tree,
)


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
        self, *, environment_overrides: Mapping[str, str] | None = None
    ) -> None:
        self.processes: dict[str, ManagedProcess] = {}
        self._environment_overrides = dict(environment_overrides or {})

    def start(self, commands: dict[str, Sequence[str]]) -> dict[str, ManagedProcess]:
        for name, command in commands.items():
            if not command or name in self.processes:
                continue
            process = subprocess.Popen(
                [str(part) for part in command],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=_clean_environment(self._environment_overrides),
                **detached_popen_kwargs(),
            )
            self.processes[name] = ManagedProcess(
                name, tuple(str(part) for part in command), process
            )
        return dict(self.processes)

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
