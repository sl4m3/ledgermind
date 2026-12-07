"""On-demand Local/Core/embedding supervisor backed by durable leases."""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from ledgermind_inference.provider_telemetry import TELEMETRY_ENV

from ledgermind_local.installer.lock import InstallerLock, is_update_lock_held
from ledgermind_local.installer.paths import InstallerPaths

from ..platform import (
    IS_WINDOWS,
    WINDOWS_BASE_ENV_KEYS,
    detached_popen_kwargs,
    executable_name,
    is_pid_running,
)
from .endpoint import DEFAULT_ENDPOINT, validate_endpoint
from .leases import LeaseStore
from .process import ProcessManager, process_start_ticks
from .shutdown import should_shutdown
from .state import load_state, write_state


def _is_managed_local_launcher(command_token: object) -> bool:
    return Path(str(command_token)).name.lower() in {
        "ledgermind-local",
        "ledgermind-local.cmd",
        "ledgermind-local.exe",
    }


@dataclass(frozen=True, slots=True)
class RuntimeActivity:
    """Content-free work counts that gate idle shutdown."""

    known: bool
    leased_tasks: int = 0
    pending_writes: int = 0
    error_code: str | None = None
    stale: bool = False
    observed_at: str | None = None

    @property
    def quiescent(self) -> bool:
        return (
            self.known
            and not self.stale
            and self.leased_tasks == 0
            and self.pending_writes == 0
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "known": self.known,
            "quiescent": self.quiescent,
            "leased_tasks": self.leased_tasks,
            "pending_writes": self.pending_writes,
            "error_code": self.error_code,
            "stale": self.stale,
            "observed_at": self.observed_at,
        }


# Pauses before the first, second and later retries after a failed start of the
# embedding child: the first retry is immediate, the next after 60 seconds, then
# every 300 seconds.
EMBEDDING_RETRY_DELAYS = (0.0, 60.0, 300.0)
# A child that has stayed up this long resets the retry schedule.
EMBEDDING_STABLE_SECONDS = 60.0
# The embedding child runs under this wrapper.  It records how the child exited
# so that a later CLI process can report it, and it forwards SIGTERM and SIGINT
# so that stopping the wrapper also stops the child.
_EMBEDDING_WRAPPER = """\
import json
import os
import signal
import subprocess
import sys

status_path, command = sys.argv[1], sys.argv[2:]
child = None


def forward(signum, _frame):
    if child is None:
        sys.exit(128 + signum)
    child.send_signal(signum)


for name in ("SIGTERM", "SIGINT"):
    signal.signal(getattr(signal, name), forward)
child = subprocess.Popen(command)
code = child.wait()
with open(status_path + ".tmp", "w", encoding="utf-8") as handle:
    json.dump({"returncode": code}, handle)
os.replace(status_path + ".tmp", status_path)
sys.exit(code if code >= 0 else 128 - code)
"""


def _wall_clock() -> float:
    """Epoch seconds: the retry schedule is shared by separate CLI processes."""

    return time.time()


def _failure_count(record: Mapping[str, object]) -> int:
    failures = record.get("failures")
    return failures if isinstance(failures, int) else 0


def _embedding_retry_delay(failures: int) -> float:
    """Pause before the next attempt, after this many consecutive failures."""

    index = min(max(failures, 1), len(EMBEDDING_RETRY_DELAYS)) - 1
    return EMBEDDING_RETRY_DELAYS[index]


def _exit_reason(returncode: int | None) -> str:
    if returncode is None:
        return "embedding exited without a recorded status"
    if returncode < 0:
        return f"embedding killed by signal {-returncode}"
    return f"embedding exited with code {returncode}"


class RuntimeSupervisor:
    def __init__(
        self,
        paths: InstallerPaths,
        *,
        endpoint: str = DEFAULT_ENDPOINT,
        idle_shutdown_seconds: float = 60.0,
        lease_ttl_seconds: float = 30.0,
        automatic_shutdown: bool = True,
        process_owner: bool = True,
        max_session_ttl_seconds: float = 3_600.0,
        residency_mode: str = "idle",
        commands: dict[str, Sequence[str]] | None = None,
        embedding_command: Sequence[str] | None = None,
        activity_probe: Callable[[], Mapping[str, object]] | None = None,
    ) -> None:
        self.paths = paths
        configured_endpoint = validate_endpoint(endpoint)
        self.configured_endpoint = configured_endpoint
        previous = load_state(paths.runtime_state)
        preferred = previous.get("preferred_endpoint")
        try:
            candidate = (
                validate_endpoint(preferred)
                if isinstance(preferred, str)
                else configured_endpoint
            )
            configured_url = urlparse(configured_endpoint)
            candidate_url = urlparse(candidate)
            if (
                candidate_url.scheme != configured_url.scheme
                or candidate_url.hostname != configured_url.hostname
                or candidate_url.port is None
                or (
                    configured_endpoint != DEFAULT_ENDPOINT
                    and previous.get("configured_endpoint") != configured_endpoint
                )
            ):
                candidate = configured_endpoint
            self.endpoint = candidate
        except ValueError:
            self.endpoint = configured_endpoint
        self.idle_shutdown_seconds = max(float(idle_shutdown_seconds), 0.0)
        self.automatic_shutdown = bool(automatic_shutdown)
        self.process_owner = bool(process_owner)
        self.max_session_ttl_seconds = max(
            float(max_session_ttl_seconds), float(lease_ttl_seconds)
        )
        if residency_mode not in {"session", "idle", "always_on"}:
            raise ValueError("invalid runtime residency mode")
        self.residency_mode = residency_mode
        self.leases = LeaseStore(paths.leases_dir, ttl_seconds=lease_ttl_seconds)
        self.embedding_command = (
            tuple(str(part) for part in embedding_command)
            if embedding_command
            else None
        )
        self.activity_probe = activity_probe
        self.commands = (
            dict(commands) if commands is not None else self._default_commands()
        )
        if self.embedding_command is not None:
            self.commands.setdefault("embedding", self.embedding_command)
        self._local_base_command = self.commands.get("local")
        # Provider telemetry is part of the installed runtime's local audit
        # trail.  The child environment is deliberately sanitized, so pass
        # the content-free journal path explicitly instead of relying on an
        # inherited shell variable.
        self.processes = ProcessManager(
            environment_overrides={
                TELEMETRY_ENV: str(paths.logs_dir / "provider-telemetry.jsonl")
            },
            log_dir=paths.logs_dir,
        )

    @staticmethod
    def _live_pid(value: object) -> int | None:
        if isinstance(value, bool):
            return None
        try:
            if isinstance(value, int):
                pid = value
            elif isinstance(value, str):
                pid = int(value)
            else:
                return None
        except (TypeError, ValueError):
            return None
        if pid <= 0 or not is_pid_running(pid):
            return None
        return pid

    def _idle_reaper_command(self) -> tuple[str, ...] | None:
        """Return the installed CLI command used by the detached idle watcher."""

        candidates = (
            (executable_name("ledgermind"), "ledgermind")
            if IS_WINDOWS
            else ("ledgermind",)
        )
        installer: Path | None = None
        for name in candidates:
            candidate = self.paths.current_link / "bin" / name
            if candidate.is_file() and (IS_WINDOWS or os.access(candidate, os.X_OK)):
                installer = candidate
                break
        if installer is None:
            return None
        command = [str(installer), "runtime", "_idle-reap"]
        if self.paths.home_override is not None:
            command.extend(("--home", str(self.paths.home_override)))
        return tuple(command)

    def _assert_update_not_in_progress(self) -> None:
        if is_update_lock_held(self.paths.update_lock):
            raise RuntimeError(
                f"runtime update is in progress ({self.paths.update_lock})"
            )

    @staticmethod
    def _reaper_environment() -> dict[str, str]:
        environment: dict[str, str] = {}
        keys: list[str] = [
            "PATH",
            "LANG",
            "LC_ALL",
            "HOME",
            "USER",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
            "XDG_CACHE_HOME",
        ]
        if IS_WINDOWS:
            for key in WINDOWS_BASE_ENV_KEYS:
                if key not in keys:
                    keys.append(key)
        for name in keys:
            value = os.environ.get(name)
            if value:
                environment[name] = value
        return environment

    def _ensure_idle_reaper(self) -> int | None:
        """Keep exactly one detached watcher for an installed runtime."""

        if not self.automatic_shutdown:
            return None

        state = load_state(self.paths.runtime_state)
        existing = self._live_pid(state.get("idle_reaper_pid"))
        if existing is not None:
            return existing
        command = self._idle_reaper_command()
        if command is None:
            return None
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=self._reaper_environment(),
            **detached_popen_kwargs(),
        )
        state = load_state(self.paths.runtime_state)
        state["idle_reaper_pid"] = process.pid
        state["last_transition"] = time.time()
        write_state(self.paths.runtime_state, state)
        return process.pid

    def _set_idle_since(self, value: float | None) -> None:
        state = load_state(self.paths.runtime_state)
        if value is None:
            state.pop("idle_since", None)
        else:
            state["idle_since"] = value
        state["last_transition"] = time.time()
        write_state(self.paths.runtime_state, state)

    @staticmethod
    def _parse_activity(payload: Mapping[str, object]) -> RuntimeActivity:
        known = payload.get("known") is True
        stale_value = payload.get("stale", False)
        if not isinstance(stale_value, bool):
            raise TypeError("runtime activity stale must be a boolean")
        observed_at_value = payload.get("observed_at")
        if observed_at_value is not None and not isinstance(observed_at_value, str):
            raise TypeError("runtime activity observed_at must be a string")

        def count(name: str) -> int:
            value = payload.get(name, 0)
            if isinstance(value, bool):
                raise TypeError(f"runtime activity {name} must be an integer")
            if isinstance(value, int):
                parsed = value
            elif isinstance(value, str):
                parsed = int(value)
            else:
                raise TypeError(f"runtime activity {name} must be an integer")
            if parsed < 0:
                raise ValueError(f"runtime activity {name} must not be negative")
            return parsed

        return RuntimeActivity(
            known=known,
            leased_tasks=count("leased_tasks"),
            pending_writes=count("pending_writes"),
            error_code=(
                str(payload["error_code"])
                if payload.get("error_code") is not None
                else None
            ),
            stale=stale_value,
            observed_at=observed_at_value,
        )

    def _activity_snapshot(self) -> RuntimeActivity:
        """Read fresh activity; an unavailable probe blocks automatic shutdown."""

        try:
            if self.activity_probe is not None:
                return self._parse_activity(self.activity_probe())
            local_command = self.commands.get("local")
            if not local_command or not _is_managed_local_launcher(local_command[0]):
                return RuntimeActivity(known=True)
            token_file = self.paths.data_dir / "local" / "server.token"
            token = token_file.read_text(encoding="utf-8").strip()
            if not token:
                raise RuntimeError("Local API token is empty")
            request = Request(
                self.endpoint + "/runtime/activity",
                headers={
                    "authorization": f"Bearer {token}",
                    "accept": "application/json",
                },
                method="GET",
            )
            with urlopen(request, timeout=2.0) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise TypeError("runtime activity response must be an object")
            return self._parse_activity(payload)
        except (TimeoutError, HTTPError) as exc:
            error_code = (
                "core_activity_timeout"
                if isinstance(exc, TimeoutError)
                else "core_activity_unreachable"
            )
            return RuntimeActivity(known=False, stale=True, error_code=error_code)
        except (URLError, ConnectionError, OSError):
            return RuntimeActivity(
                known=False,
                stale=True,
                error_code="core_activity_unreachable",
            )
        except (json.JSONDecodeError, TypeError, ValueError, KeyError):
            return RuntimeActivity(
                known=False,
                stale=True,
                error_code="activity_response_invalid",
            )
        except Exception:  # noqa: BLE001 - unknown activity must fail closed
            return RuntimeActivity(
                known=False,
                stale=True,
                error_code="activity_probe_failed",
            )

    def _record_activity(self, activity: RuntimeActivity) -> None:
        state = load_state(self.paths.runtime_state)
        state["activity"] = activity.as_dict()
        state["last_transition"] = time.time()
        write_state(self.paths.runtime_state, state)

    def _update_idle_boundary(
        self,
        *,
        active_leases: int,
        now: float,
    ) -> tuple[RuntimeActivity, float | None]:
        state = load_state(self.paths.runtime_state)
        if active_leases:
            if state.get("idle_since") is not None:
                self._set_idle_since(None)
            return RuntimeActivity(known=True), None
        activity = self._activity_snapshot()
        self._record_activity(activity)
        state = load_state(self.paths.runtime_state)
        if not activity.quiescent:
            if state.get("idle_since") is not None:
                self._set_idle_since(None)
            return activity, None
        idle_since = state.get("idle_since")
        if not isinstance(idle_since, int | float):
            idle_since = now
            self._set_idle_since(idle_since)
        return activity, float(idle_since)

    def _default_commands(self) -> dict[str, Sequence[str]]:
        raw = os.environ.get("LEDGERMIND_LOCAL_COMMAND", "").strip()
        if raw:
            commands: dict[str, Sequence[str]] = {"local": tuple(shlex.split(raw))}
        else:
            commands = {}
        if "local" not in commands:
            names = (
                (
                    "ledgermind-local.cmd",
                    executable_name("ledgermind-local"),
                    "ledgermind-local",
                )
                if IS_WINDOWS
                else ("ledgermind-local",)
            )
            for name in names:
                local = self.paths.current_link / "bin" / name
                if local.is_file() and (
                    IS_WINDOWS or name.endswith(".cmd") or os.access(local, os.X_OK)
                ):
                    commands["local"] = (
                        str(local),
                        "--home",
                        str(self.paths.data_dir / "local"),
                        "serve",
                    )
                    break
        if self.embedding_command is not None:
            commands["embedding"] = self.embedding_command
        return commands

    @staticmethod
    def _live_records(records: object) -> dict[str, object]:
        from ..platform import is_pid_running

        if not isinstance(records, dict):
            return {}
        live: dict[str, object] = {}
        for name, raw in records.items():
            if not isinstance(raw, dict):
                continue
            try:
                pid = int(raw["pid"])
                if not is_pid_running(pid):
                    continue
                expected_ticks = raw.get("start_ticks")
                if expected_ticks is not None and process_start_ticks(pid) != (
                    int(expected_ticks)
                    if isinstance(expected_ticks, int)
                    else expected_ticks
                ):
                    continue
            except (KeyError, TypeError, ValueError, OSError):
                continue
            live[str(name)] = dict(raw)
        return live

    @property
    def _process_registry_path(self) -> Path:
        return self.paths.runtime_dir / "processes.json"

    def _registered_processes(self) -> dict[str, object]:
        if not self._process_registry_path.is_file():
            return {}
        try:
            return self._live_records(
                load_state(self._process_registry_path).get("processes")
            )
        except (OSError, ValueError, json.JSONDecodeError):
            return {}

    def _register_processes(self, records: dict[str, object]) -> None:
        if records:
            write_state(self._process_registry_path, {"processes": records})
        else:
            self._process_registry_path.unlink(missing_ok=True)

    def _reconcile_process_state(self) -> dict[str, object]:
        """Recover owner state from independently recorded, verified PIDs."""

        state = load_state(self.paths.runtime_state)
        if not self.commands:
            return state
        registered = self._registered_processes()
        recorded = self._live_records(state.get("processes", {}))
        processes = {**recorded, **registered}
        if processes != registered or (
            not processes and self._process_registry_path.exists()
        ):
            self._register_processes(processes)
        if processes and self._all_commands_running(processes):
            if not state.get("running") or state.get("processes") != processes:
                state.update(
                    running=True,
                    endpoint=self.endpoint,
                    processes=processes,
                    last_transition=time.time(),
                )
                write_state(self.paths.runtime_state, state)
        elif state.get("running") or state.get("processes"):
            state.update(running=False, endpoint=None, processes=processes)
            write_state(self.paths.runtime_state, state)
        return state

    def _write(self, *, running: bool, last_release_at: float | None = None) -> None:
        current = load_state(self.paths.runtime_state)
        own_processes = {
            name: item.as_dict() for name, item in self.processes.running().items()
        }
        processes = {
            **self._live_records(current.get("processes", {})),
            **self._registered_processes(),
            **own_processes,
        }
        current.update(
            {
                "schema_version": 1,
                "running": running,
                "endpoint": self.endpoint if running else None,
                "preferred_endpoint": self.endpoint,
                "configured_endpoint": self.configured_endpoint,
                "active_leases": len(self.leases.active()),
                "processes": processes,
                "last_transition": time.time(),
            }
        )
        if last_release_at is not None:
            current["last_release_at"] = last_release_at
        write_state(self.paths.runtime_state, current)

    def _all_commands_running(self, records: object) -> bool:
        # Embedding is optional for Local: its failures are retried by
        # _update_embedding and never restart Local.
        live = self._live_records(records)
        required = {name for name in self.commands if name != "embedding"}
        return required.issubset(live)

    def _start(self) -> None:
        # A previous owner may have died after recording only some children.
        # Never spawn replacements alongside those verified survivors.
        survivors = self._registered_processes()
        if survivors:
            ProcessManager.stop_external(survivors)
            self._register_processes({})
            self._forget_embedding_attempt()
        self._select_start_endpoint()
        # The embedding child is started by _update_embedding, which probes its port
        # first.  Survivors of a previous owner were stopped above, so a busy port
        # belongs to a foreign process.
        self.processes.start(
            {
                name: command
                for name, command in self.commands.items()
                if name != "embedding"
            }
        )
        self._register_processes(
            {name: item.as_dict() for name, item in self.processes.running().items()}
        )
        try:
            self._update_embedding()
            self._wait_for_owned_local()
        except RuntimeError as exc:
            self._abort_start()
            raise RuntimeError(
                f"{exc}; see the Local log: {self.processes.log_path('local')}"
            ) from exc
        except BaseException:
            self._abort_start()
            raise
        self._write(running=True)

    def _abort_start(self) -> None:
        self.processes.stop()
        self._forget_embedding_attempt()
        self._register_processes({})
        self._write(running=False)

    def _select_start_endpoint(self) -> None:
        """Keep the configured address when free; never displace another listener."""

        command = self._local_base_command
        if not command or not _is_managed_local_launcher(command[0]):
            return
        parsed = urlparse(self.endpoint)
        host = parsed.hostname
        port = parsed.port
        if host is None or port is None:
            raise RuntimeError("invalid Local runtime endpoint")
        candidates = [port]
        if port == 8765:
            # 8766..8768 are reserved for model inference / reranker services.
            candidates.extend(range(8769, 8800))
        else:
            candidates.extend(range(port + 1, min(port + 33, 65536)))
            candidates.extend(
                candidate for candidate in range(8769, 8800) if candidate != port
            )
        for candidate in candidates:
            if not self._port_available(host, candidate):
                continue
            address = f"[{host}]" if ":" in host else host
            self.endpoint = f"{parsed.scheme}://{address}:{candidate}"
            self.commands["local"] = (*command, "--port", str(candidate))
            return
        raise RuntimeError(
            f"runtime endpoint conflict at {self.endpoint}: no free local fallback port"
        )

    @staticmethod
    def _port_available(host: str, port: int) -> bool:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            # Like uvicorn (not on Windows): TIME_WAIT is not busy, a live listener is.
            if os.name != "nt":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((host, port))
            except OSError:
                return False
        return True

    def _endpoint_conflict(self, *, running: bool) -> bool:
        if running:
            return False
        parsed = urlparse(self.endpoint)
        if parsed.hostname is None or parsed.port is None:
            return False
        return not self._port_available(parsed.hostname, parsed.port)

    def _embedding_port(self) -> int | None:
        """Return the port that the configured embedding command binds."""

        command = self.commands.get("embedding")
        if not command:
            return None
        parts = [str(part) for part in command]
        if "--port" not in parts:
            return None
        try:
            return int(parts[parts.index("--port") + 1])
        except (IndexError, ValueError):
            return None

    @staticmethod
    def _embedding_record(state: Mapping[str, object]) -> dict[str, object]:
        record = state.get("embedding")
        return dict(record) if isinstance(record, dict) else {}

    @property
    def _embedding_exit_path(self) -> Path:
        return self.paths.runtime_dir / "embedding-exit.json"

    def _write_embedding_record(self, record: dict[str, object]) -> None:
        state = load_state(self.paths.runtime_state)
        state["embedding"] = record
        write_state(self.paths.runtime_state, state)

    def _embedding_live(self) -> bool:
        state = load_state(self.paths.runtime_state)
        live = {
            **self._live_records(state.get("processes", {})),
            **self._registered_processes(),
        }
        return "embedding" in live

    def _forget_embedding_attempt(self) -> None:
        """Drop the pid of an attempt that was stopped on purpose, not by a failure."""

        record = self._embedding_record(load_state(self.paths.runtime_state))
        if record.get("pid") is not None:
            record.update(pid=None, launched_at=None)
            self._write_embedding_record(record)

    def _record_failure(
        self, record: Mapping[str, object], *, kind: str, reason: str, now: float
    ) -> dict[str, object]:
        failures = _failure_count(record) + 1
        delay = _embedding_retry_delay(failures)
        updated: dict[str, object] = {
            "port": record.get("port"),
            "failures": failures,
            "kind": kind,
            "reason": reason,
            "next_attempt_at": now + delay,
            "pid": None,
            "launched_at": None,
        }
        self._write_embedding_record(updated)
        when = "immediately" if delay <= 0 else f"in {delay:g} seconds"
        self._append_log(
            "embedding",
            f"{reason}; semantic recall is unavailable; next attempt {when}",
        )
        return updated

    def _read_exit_status(self) -> int | None:
        try:
            payload = json.loads(self._embedding_exit_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        code = payload.get("returncode") if isinstance(payload, dict) else None
        return code if isinstance(code, int) and not isinstance(code, bool) else None

    def _settle_embedding(self, now: float) -> dict[str, object]:
        """Record the outcome of a launched attempt whose child has gone, once."""

        # An exited child of this process stays a zombie until it is polled, and
        # is_pid_running counts zombies as alive, so reap it before checking.
        self.processes.running()
        record = self._embedding_record(load_state(self.paths.runtime_state))
        if record.get("pid") is None or self._embedding_live():
            return record
        return self._record_failure(
            record,
            kind="exited",
            reason=_exit_reason(self._read_exit_status()),
            now=now,
        )

    def _launch_embedding(
        self, command: Sequence[str], record: Mapping[str, object], now: float
    ) -> None:
        """Start the child through the wrapper, which records how it exits."""

        # Drop a child that has exited, or start() would skip its name.
        self.processes.running()
        status_path = self._embedding_exit_path
        status_path.parent.mkdir(parents=True, exist_ok=True)
        status_path.unlink(missing_ok=True)
        started = self.processes.start(
            {
                "embedding": (
                    sys.executable,
                    "-c",
                    _EMBEDDING_WRAPPER,
                    str(status_path),
                    *command,
                )
            }
        )
        own = {name: item.as_dict() for name, item in self.processes.processes.items()}
        self._register_processes({**self._registered_processes(), **own})
        child = started.get("embedding")
        self._write_embedding_record(
            {
                **record,
                "pid": child.process.pid if child is not None else None,
                "launched_at": now,
            }
        )
        failures = _failure_count(record)
        if failures:
            self._append_log(
                "embedding", f"embedding started after {failures} failed attempt(s)"
            )

    def _update_embedding(self) -> None:
        """Keep the embedding child running, retrying failures on a back-off schedule.

        Local is never restarted for this.  Each failed attempt is recorded once,
        with its reason; the next attempt waits for EMBEDDING_RETRY_DELAYS.
        """

        command = self.commands.get("embedding")
        if not command:
            return
        now = _wall_clock()
        record = self._settle_embedding(now)
        failures = _failure_count(record)
        if self._embedding_live():
            launched_at = record.get("launched_at")
            if (
                failures
                and isinstance(launched_at, (int, float))
                and now - launched_at >= EMBEDDING_STABLE_SECONDS
            ):
                record.update(failures=0, kind=None, reason=None, next_attempt_at=None)
                self._write_embedding_record(record)
            return
        next_at = record.get("next_attempt_at")
        if failures and isinstance(next_at, (int, float)) and now < next_at:
            return
        port = self._embedding_port()
        if port is not None and not self._port_available("127.0.0.1", port):
            self._record_failure(
                {**record, "port": port},
                kind="port_busy",
                reason=f"port busy: port {port} is already in use by another process",
                now=now,
            )
            return
        self._launch_embedding(command, {**record, "port": port}, now)

    def _append_log(self, name: str, message: str) -> None:
        path = self.processes.log_path(name)
        if path is None:
            return
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"ledgermind: {message}\n")

    def _embedding_status(self) -> dict[str, object]:
        """Report a failed embedding to status and doctor; settles a finished try."""

        now = _wall_clock()
        record = self._settle_embedding(now)
        healthy: dict[str, object] = {
            "embedding_port_conflict": None,
            "embedding_failure": None,
        }
        if self._embedding_live() or not record.get("failures"):
            return healthy
        next_at = record.get("next_attempt_at")
        remaining = None
        if isinstance(next_at, (int, float)):
            remaining = max(int(next_at - now), 0)
        result: dict[str, object] = {
            **healthy,
            "embedding_failure": {
                "recall": "unavailable",
                "reason": record.get("reason"),
                "attempts": record.get("failures"),
                "next_attempt_in_seconds": remaining,
            },
        }
        if record.get("kind") == "port_busy":
            port = record.get("port")
            result["embedding_port_conflict"] = {
                "port": port,
                "recall": "unavailable",
                "message": (
                    f"port {port} is used by another process; "
                    "semantic recall is unavailable"
                ),
            }
        return result

    def _wait_for_owned_local(self, *, timeout_seconds: float = 30.0) -> None:
        """Verify that the authenticated endpoint belongs to this installation."""

        if "local" not in self.commands:
            return
        local_command = self.commands["local"]
        if not local_command or not _is_managed_local_launcher(local_command[0]):
            time.sleep(0.05)
            if self.processes.running():
                return
            raise RuntimeError("managed Local process exited during startup")
        token_file = self.paths.data_dir / "local" / "server.token"
        if not token_file.is_file():
            raise RuntimeError("Local API token is missing; run LedgerMind configure")
        token = token_file.read_text(encoding="utf-8").strip()
        if not token:
            raise RuntimeError("Local API token is empty; run LedgerMind configure")
        deadline = time.monotonic() + max(float(timeout_seconds), 0.1)
        last_error: BaseException | None = None
        while time.monotonic() < deadline:
            if not self.processes.running():
                break
            request = Request(
                self.endpoint + "/ping",
                headers={
                    "authorization": f"Bearer {token}",
                    "accept": "application/json",
                },
                method="GET",
            )
            try:
                with urlopen(request, timeout=0.5) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if isinstance(payload, dict) and payload.get("pong") == "true":
                    return
                last_error = RuntimeError("unexpected authenticated ping response")
            except HTTPError as exc:
                last_error = exc
                if exc.code in {401, 403}:
                    raise RuntimeError(
                        f"runtime endpoint conflict at {self.endpoint}: "
                        "another service is using the configured address"
                    ) from exc
            except (OSError, URLError, ValueError, json.JSONDecodeError) as exc:
                last_error = exc
            time.sleep(0.05)
        raise RuntimeError(
            f"LedgerMind Local failed to become ready at {self.endpoint}"
        ) from last_error

    def _stop(self, *, force: bool = False) -> dict[str, object]:
        if not force and self.leases.active():
            raise RuntimeError("runtime has active leases")
        state = self._reconcile_process_state()
        stopped = self.processes.stop()
        external = {
            **self._live_records(state.get("processes", {})),
            **self._registered_processes(),
        }
        for name in stopped:
            external.pop(name, None)
        stopped.update(ProcessManager.stop_external(external))
        self._register_processes({})
        state = load_state(self.paths.runtime_state)
        state["processes"] = {}
        # The next start of a stopped runtime probes the embedding port once more.
        state.pop("embedding", None)
        write_state(self.paths.runtime_state, state)
        self._write(running=False, last_release_at=time.time())
        return {"stopped": True, "processes": stopped}

    def acquire(
        self,
        *,
        client: str,
        session_id: str,
        ttl_seconds: float | None = None,
    ) -> dict[str, object]:
        with InstallerLock(self.paths.state_dir / "runtime.lock"):
            self._assert_update_not_in_progress()
            self.leases.reap_expired()
            requested_ttl = (
                None
                if ttl_seconds is None
                else min(
                    max(float(ttl_seconds), self.leases.ttl_seconds),
                    self.max_session_ttl_seconds,
                )
            )
            lease = self.leases.acquire(
                client=client,
                session_id=session_id,
                ttl_seconds=requested_ttl,
            )
            if not self.process_owner:
                return {
                    "lease_id": lease.lease_id,
                    "endpoint": self.endpoint,
                    "expires_at": lease.as_dict()["expires_at"],
                    "started": False,
                }
            state = self._reconcile_process_state()
            recorded_processes = self._live_records(state.get("processes", {}))
            started = not bool(state.get("running")) or not self._all_commands_running(
                recorded_processes
            )
            try:
                if started:
                    self._start()
                else:
                    self._update_embedding()
                    self._write(running=True)
                self._set_idle_since(None)
                self._ensure_idle_reaper()
            except BaseException:
                self.leases.release(lease.lease_id)
                raise
            return {
                "lease_id": lease.lease_id,
                "endpoint": self.endpoint,
                "expires_at": lease.as_dict()["expires_at"],
                "started": started,
            }

    def heartbeat(self, lease_id: str) -> dict[str, object]:
        with InstallerLock(self.paths.state_dir / "runtime.lock"):
            self._assert_update_not_in_progress()
            lease = self.leases.heartbeat(lease_id)
            if not self.process_owner:
                return {**lease.as_dict(), "endpoint": self.endpoint}
            state = self._reconcile_process_state()
            if not state.get("running") or (
                not self._all_commands_running(state.get("processes", {}))
            ):
                self._start()
            else:
                self._update_embedding()
            self._write(running=True)
            self._set_idle_since(None)
            self._ensure_idle_reaper()
            return {**lease.as_dict(), "endpoint": self.endpoint}

    def release(self, lease_id: str) -> dict[str, object]:
        with InstallerLock(self.paths.state_dir / "runtime.lock"):
            released = self.leases.release(lease_id)
            active = self.leases.active()
            if not self.process_owner:
                return {
                    "released": released,
                    "active_leases": len(active),
                    "stopped": False,
                    "activity": None,
                }
            stopped = False
            activity: RuntimeActivity | None = None
            if not active:
                current = load_state(self.paths.runtime_state)
                released_at = time.time()
                self._write(
                    running=bool(current.get("running", True)),
                    last_release_at=released_at,
                )
                activity, idle_since = self._update_idle_boundary(
                    active_leases=0,
                    now=released_at,
                )
                if (
                    self.automatic_shutdown
                    and idle_since is not None
                    and should_shutdown(
                        active_leases=0,
                        leased_tasks=activity.leased_tasks,
                        pending_writes=activity.pending_writes,
                        last_release_at=idle_since,
                        idle_grace_seconds=self.idle_shutdown_seconds,
                        now=released_at,
                    )
                ):
                    active = self.leases.active()
                    activity, idle_since = self._update_idle_boundary(
                        active_leases=len(active),
                        now=time.time(),
                    )
                    if idle_since is not None and activity.quiescent and not active:
                        self._stop(force=True)
                        stopped = True
                else:
                    self._ensure_idle_reaper()
            else:
                self._write(running=True)
                self._set_idle_since(None)
            return {
                "released": released,
                "active_leases": len(active),
                "stopped": stopped,
                "activity": activity.as_dict() if activity is not None else None,
            }

    def status(self) -> dict[str, object]:
        with InstallerLock(self.paths.state_dir / "runtime.lock"):
            expired = self.leases.reap_expired()
            active = self.leases.active()
            state = load_state(self.paths.runtime_state)
            if not self.process_owner:
                return {
                    "running": bool(state.get("running")),
                    "residency_mode": self.residency_mode,
                    "endpoint": state.get("endpoint") or self.endpoint,
                    "preferred_endpoint": self.endpoint,
                    "endpoint_failover": self.endpoint != self.configured_endpoint,
                    "endpoint_conflict": self._endpoint_conflict(
                        running=bool(state.get("running"))
                    ),
                    "active_leases": [lease.as_dict() for lease in active],
                    "expired_leases": list(expired),
                    "processes": state.get("processes", {}),
                    "activity": state.get("activity"),
                }
            state = self._reconcile_process_state()
            running = bool(state.get("running"))
            if running and not self._all_commands_running(state.get("processes", {})):
                self._write(running=False)
                state = self._reconcile_process_state()
                running = False
            activity: RuntimeActivity | None = None
            if running:
                now = time.time()
                activity, idle_since = self._update_idle_boundary(
                    active_leases=len(active),
                    now=now,
                )
                if (
                    self.automatic_shutdown
                    and idle_since is not None
                    and should_shutdown(
                        active_leases=len(active),
                        leased_tasks=activity.leased_tasks,
                        pending_writes=activity.pending_writes,
                        last_release_at=idle_since,
                        idle_grace_seconds=self.idle_shutdown_seconds,
                        now=now,
                    )
                ):
                    # Re-read both lease and work state immediately before stop.
                    active = self.leases.active()
                    activity, idle_since = self._update_idle_boundary(
                        active_leases=len(active),
                        now=time.time(),
                    )
                    if idle_since is not None and activity.quiescent and not active:
                        self._stop(force=True)
                        state = load_state(self.paths.runtime_state)
            return {
                "running": bool(state.get("running")),
                "residency_mode": self.residency_mode,
                "endpoint": state.get("endpoint"),
                "preferred_endpoint": self.endpoint,
                "endpoint_failover": self.endpoint != self.configured_endpoint,
                "endpoint_conflict": self._endpoint_conflict(
                    running=bool(state.get("running"))
                ),
                "active_leases": [lease.as_dict() for lease in active],
                "expired_leases": list(expired),
                "processes": state.get("processes", {}),
                **self._embedding_status(),
                "logs_dir": str(self.paths.logs_dir),
                "activity": (
                    activity.as_dict()
                    if activity is not None
                    else state.get("activity")
                ),
            }

    def watch_idle(self, *, poll_interval_seconds: float = 0.5) -> dict[str, object]:
        """Watch leases until the installed runtime reaches its idle deadline."""

        if not self.automatic_shutdown:
            return {"stopped": False, "reason": "automatic_shutdown_disabled"}

        poll_interval = max(float(poll_interval_seconds), 0.05)
        while True:
            with InstallerLock(self.paths.state_dir / "runtime.lock"):
                self.leases.reap_expired()
                active = self.leases.active()
                state = self._reconcile_process_state()
                if not state.get("running"):
                    return {"stopped": False, "reason": "runtime_not_running"}
                if not self._all_commands_running(state.get("processes", {})):
                    self._write(running=False)
                    return {"stopped": False, "reason": "runtime_process_missing"}
                now = time.time()
                activity, idle_since = self._update_idle_boundary(
                    active_leases=len(active),
                    now=now,
                )
                if idle_since is not None and should_shutdown(
                    active_leases=len(active),
                    leased_tasks=activity.leased_tasks,
                    pending_writes=activity.pending_writes,
                    last_release_at=float(idle_since),
                    idle_grace_seconds=self.idle_shutdown_seconds,
                    now=now,
                ):
                    # The lock excludes a concurrent acquire; the fresh
                    # activity read closes the final task-completion race.
                    active = self.leases.active()
                    activity, idle_since = self._update_idle_boundary(
                        active_leases=len(active),
                        now=time.time(),
                    )
                    if idle_since is not None and activity.quiescent and not active:
                        stopped = self._stop(force=True)
                        return {**stopped, "reason": "idle_timeout"}
            time.sleep(poll_interval)

    def stop(self, *, force: bool = False) -> dict[str, object]:
        with InstallerLock(self.paths.state_dir / "runtime.lock"):
            return self._stop(force=force)


__all__ = ["RuntimeSupervisor"]
