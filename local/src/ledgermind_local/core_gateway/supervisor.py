"""Lifecycle and serialized request transport for a Core child process."""

from __future__ import annotations

import os
import queue
import select
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from typing import Any

from ledgermind_inference.semantic_contract import RESOLUTION_PIPELINES
from ledgermind_protocol.core_ipc import (
    CORE_IPC_OPERATIONS,
    CoreError,
    CoreRequestEnvelope,
    CoreResponseEnvelope,
)

from .. import __version__
from ..platform import IS_WINDOWS
from .compatibility import SUPPORTED_PROTOCOL_MAX
from .contracts import ROUND_SEMANTIC_OUTPUT_BUDGET_ENV, parse_output_budget
from .framing import MAX_FRAME_BYTES, FrameError, read_frame, write_frame
from .isolation import IsolationCapabilities, IsolationRequirements
from .sandbox import SandboxUnavailableError, build_sandbox_plan


class CoreSupervisorError(RuntimeError):
    """Base error for Core process lifecycle and transport failures."""


class CoreSupervisorTimeout(CoreSupervisorError):
    """The Core process did not answer before the operation deadline."""


class CoreSupervisorBusy(CoreSupervisorError):
    """The serialized Core IPC channel is serving another operation."""

    reason_code = "core_activity_busy"


class CoreSupervisorRequestError(CoreSupervisorError):
    """The request cannot be sent at all; Core has not seen any of it."""


class CoreSupervisorCrashed(CoreSupervisorError):
    """The Core process exited or its protocol stream broke."""


class CoreSupervisorRemoteError(CoreSupervisorError):
    """Core returned a structured domain/protocol error response."""

    def __init__(self, error: CoreError) -> None:
        self.code = error.code
        self.detail = error.message
        self.retryable = error.retryable
        super().__init__(f"Core returned {self.code}: {self.detail}")


def _encode_request(
    operation: str, payload: Mapping[str, Any] | None, request_id: str | None
) -> tuple[CoreRequestEnvelope, bytes]:
    envelope = CoreRequestEnvelope(
        protocol_version=SUPPORTED_PROTOCOL_MAX,
        request_id=request_id or str(uuid.uuid4()),
        operation=operation,
        payload=dict(payload or {}),
    )
    return envelope, envelope.to_json().encode("utf-8")


class CoreSupervisor:
    """Own one long-lived Core process and serialize its request/response stream."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        startup_timeout_seconds: float = 5.0,
        operation_timeout_seconds: float = 5.0,
        client_name: str = "ledgermind-local",
        client_version: str = __version__,
        core_data_dir: str | Path | None = None,
        blocked_data_dirs: Sequence[str | Path] = (),
        require_network_isolation: bool = False,
        rounds_database_path: str | Path | None = None,
        runtime_paths: Sequence[str | Path] = (),
        isolation_requirements: IsolationRequirements | None = None,
        strict_isolation: bool | None = None,
        binary_signature_verified: bool = False,
        semantic_language: str | None = None,
        resolution_pipeline: str | None = None,
    ) -> None:
        if not command or any(not str(part) for part in command):
            raise ValueError("Core command must not be empty")
        self._command = tuple(str(part) for part in command)
        self._startup_timeout = max(float(startup_timeout_seconds), 0.01)
        self._operation_timeout = max(float(operation_timeout_seconds), 0.01)
        self._client_name = client_name
        self._client_version = client_version
        self._core_data_dir = Path(core_data_dir or Path.cwd()).expanduser()
        self._blocked_data_dirs = tuple(
            Path(item).expanduser() for item in blocked_data_dirs
        )
        if isolation_requirements is None:
            isolation_requirements = IsolationRequirements(
                require_network_isolation=require_network_isolation,
            )
        elif require_network_isolation and not isolation_requirements.require_network_isolation:
            isolation_requirements = replace(
                isolation_requirements,
                require_network_isolation=True,
            )
        self._isolation_requirements = isolation_requirements
        self._strict_isolation = (
            any(
                (
                    isolation_requirements.require_network_isolation,
                    isolation_requirements.require_rounds_database_hidden,
                    isolation_requirements.require_filesystem_allowlist,
                    isolation_requirements.require_environment_sanitized,
                    isolation_requirements.require_signature,
                )
            )
            if strict_isolation is None
            else strict_isolation
        )
        self._rounds_database_path = (
            Path(rounds_database_path).expanduser()
            if rounds_database_path is not None
            else None
        )
        self._runtime_paths = tuple(Path(item).expanduser() for item in runtime_paths)
        self._binary_signature_verified = binary_signature_verified
        if semantic_language is None or not semantic_language.strip():
            raise ValueError("semantic_language must be supplied by LocalConfig")
        self._semantic_language = semantic_language
        if resolution_pipeline is not None and resolution_pipeline not in RESOLUTION_PIPELINES:
            raise ValueError("invalid resolution pipeline")
        self._resolution_pipeline = resolution_pipeline
        self._isolation_capabilities = IsolationCapabilities(
            sandbox_backend="unavailable",
            detail="Core has not been launched",
        )
        self._isolation_missing_requirements = isolation_requirements.missing(
            self._isolation_capabilities
        )
        self._handshake_result: dict[str, Any] | None = None
        self._lock = threading.RLock()
        self._process: subprocess.Popen[bytes] | None = None
        # Not guarded by the main lock: a request holds that one while it waits
        # for an answer, and Core writes its last words just then.
        self._stderr_lock = threading.Lock()
        self._stderr_lines: deque[str] = deque(maxlen=100)
        self._stderr_thread: threading.Thread | None = None
        self._stdout_queue: queue.Queue[bytes | None] = queue.Queue()
        self._stdout_buffer = bytearray()
        self._stdout_thread: threading.Thread | None = None

    def start(self) -> None:
        with self._lock:
            if self._is_running_locked():
                return
            self._spawn_locked()
            try:
                result = self._exchange_locked(
                    "handshake",
                    {
                        "client_name": self._client_name,
                        "client_version": self._client_version,
                        "supported_operations": sorted(CORE_IPC_OPERATIONS),
                    },
                    timeout=self._startup_timeout,
                )
                if int(result.get("protocol_version", 0)) != SUPPORTED_PROTOCOL_MAX:
                    raise CoreSupervisorError(
                        "Core handshake returned unsupported version"
                    )
                self._handshake_result = result
            except Exception:
                self._terminate_locked()
                raise

    def request(
        self,
        operation: str,
        payload: Mapping[str, Any] | None = None,
        *,
        request_id: str | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        # Encoded before Core is involved: a request that is not JSON is the
        # caller's mistake, and a running Core must survive it.
        try:
            envelope, encoded = _encode_request(operation, payload, request_id)
        except (TypeError, ValueError) as exc:
            raise CoreSupervisorRequestError(str(exc)) from exc
        with self._lock:
            self.start()
            try:
                return self._send_locked(
                    envelope, encoded, timeout=timeout_seconds or self._operation_timeout
                )
            except CoreSupervisorTimeout:
                self._terminate_locked()
                raise
            except CoreSupervisorRemoteError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                self._terminate_locked()
                raise CoreSupervisorError("invalid Core response") from exc
            except CoreSupervisorError:
                self._terminate_locked()
                raise
            except (BrokenPipeError, ConnectionError, FrameError, OSError) as exc:
                self._terminate_locked()
                raise CoreSupervisorCrashed("Core protocol stream failed") from exc

    def try_request(
        self,
        operation: str,
        payload: Mapping[str, Any] | None = None,
        *,
        request_id: str | None = None,
        lock_timeout_seconds: float = 0.05,
        operation_timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Run a diagnostic request only when the IPC channel is available.

        Regular Core work keeps its existing serialized, blocking semantics.
        Diagnostics must not queue behind model-result persistence and create
        a pile of HTTP requests, so lock acquisition has its own short bound.
        """

        lock_timeout = max(float(lock_timeout_seconds), 0.0)
        if not self._lock.acquire(timeout=lock_timeout):
            raise CoreSupervisorBusy("Core IPC channel is busy")
        try:
            return self.request(
                operation,
                payload,
                request_id=request_id,
                timeout_seconds=operation_timeout_seconds,
            )
        finally:
            self._lock.release()

    def close(self) -> None:
        with self._lock:
            if self._is_running_locked():
                try:
                    self._exchange_locked(
                        "shutdown", {}, timeout=self._operation_timeout
                    )
                except (CoreSupervisorError, FrameError, OSError, ValueError):
                    self._terminate_locked()
            self._terminate_locked()

    def restart(self) -> None:
        with self._lock:
            self._terminate_locked()
            self.start()

    @property
    def pid(self) -> int | None:
        with self._lock:
            return self._process.pid if self._process is not None else None

    def stderr_lines(self) -> tuple[str, ...]:
        with self._stderr_lock:
            return tuple(self._stderr_lines)

    @property
    def sandbox_level(self) -> str:
        with self._lock:
            capabilities = self._isolation_capabilities
            if capabilities.sandbox_backend == "unavailable":
                return "unavailable"
            if all(
                (
                    capabilities.network_isolated,
                    capabilities.rounds_database_hidden,
                    capabilities.filesystem_allowlisted,
                    capabilities.environment_sanitized,
                    capabilities.file_descriptors_closed,
                )
            ):
                return "full"
            return "partial"

    @property
    def sandbox_detail(self) -> str:
        with self._lock:
            return self._isolation_capabilities.detail

    @property
    def isolation_capabilities(self) -> IsolationCapabilities:
        with self._lock:
            return self._isolation_capabilities

    @property
    def isolation_missing_requirements(self) -> tuple[str, ...]:
        with self._lock:
            return self._isolation_missing_requirements

    @property
    def handshake_result(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._handshake_result) if self._handshake_result else None

    def _spawn_locked(self) -> None:
        try:
            sandbox_plan = build_sandbox_plan(
                self._command,
                core_data_dir=self._core_data_dir,
                blocked_data_dirs=self._blocked_data_dirs,
                rounds_database_path=self._rounds_database_path,
                runtime_paths=self._runtime_paths,
                binary_signature_verified=self._binary_signature_verified,
                required=self._strict_isolation,
                requirements=self._isolation_requirements,
                strict=self._strict_isolation,
                semantic_language=self._semantic_language,
                resolution_pipeline=self._resolution_pipeline,
            )
        except SandboxUnavailableError as exc:
            self._isolation_capabilities = IsolationCapabilities(
                sandbox_backend="unavailable",
                detail=str(exc),
            )
            self._isolation_missing_requirements = self._isolation_requirements.missing(
                self._isolation_capabilities
            )
            raise CoreSupervisorError(str(exc)) from exc

        self._isolation_capabilities = sandbox_plan.capabilities
        self._isolation_missing_requirements = self._isolation_requirements.missing(
            self._isolation_capabilities
        )
        try:
            self._process = self._launch(sandbox_plan.command)
        except OSError as exc:
            raise CoreSupervisorCrashed("failed to start Core process") from exc
        self._stdout_queue = queue.Queue()
        self._stdout_buffer.clear()
        self._stdout_thread = None
        if IS_WINDOWS and self._process.stdout is not None:
            try:
                stdout_fd = self._process.stdout.fileno()
            except (AttributeError, OSError, ValueError):
                stdout_fd = None
            if stdout_fd is not None:
                self._stdout_thread = threading.Thread(
                    target=self._drain_stdout,
                    args=(stdout_fd, self._stdout_queue),
                    name="ledgermind-core-stdout",
                    daemon=True,
                )
                self._stdout_thread.start()

    def _launch(self, command: Sequence[str]) -> subprocess.Popen[bytes]:
        """Start the process from a thread that lives as long as the process.

        The sandbox ends Core together with its parent, and to Linux the parent
        is the thread that started it. Any request may have to restart Core, but
        its thread ends soon. The thread below reads the error output, which
        stays open until Core exits.
        """
        started: Future[subprocess.Popen[bytes]] = Future()

        def run() -> None:
            try:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    close_fds=True,
                    cwd=str(self._core_data_dir),
                    env=self._build_environment(),
                )
            except BaseException as exc:  # noqa: BLE001 - raised by the caller
                started.set_exception(exc)
                return
            started.set_result(process)
            self._drain_stderr(process.stderr)

        self._stderr_thread = threading.Thread(
            target=run, name="ledgermind-core-stderr", daemon=True
        )
        self._stderr_thread.start()
        return started.result()

    def _build_environment(self) -> dict[str, str]:
        environment = {
            "RUST_BACKTRACE": "0",
            "LEDGERMIND_CORE_DATA_DIR": str(self._core_data_dir),
            "LEDGERMIND_SEMANTIC_LANGUAGE": self._semantic_language,
            "PWD": str(self._core_data_dir),
        }
        if self._resolution_pipeline is not None:
            environment["LEDGERMIND_RESOLUTION_PIPELINE"] = self._resolution_pipeline
        env_keys: tuple[str, ...] = ("LANG", "LC_ALL")
        if IS_WINDOWS:
            env_keys = (*env_keys, "SYSTEMROOT", "WINDIR", "PATHEXT")
        for name in env_keys:
            value = os.environ.get(name)
            if value:
                environment[name] = value
        budget = parse_output_budget(os.environ.get(ROUND_SEMANTIC_OUTPUT_BUDGET_ENV))
        if budget is not None:
            environment[ROUND_SEMANTIC_OUTPUT_BUDGET_ENV] = str(budget)
        return environment

    def _exchange_locked(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        envelope, encoded = _encode_request(operation, payload, None)
        return self._send_locked(envelope, encoded, timeout=timeout)

    def _send_locked(
        self, envelope: CoreRequestEnvelope, encoded: bytes, *, timeout: float
    ) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdin is None or process.stdout is None:
            raise CoreSupervisorCrashed("Core process is not running")
        write_frame(process.stdin, encoded)
        response = CoreResponseEnvelope.from_json(
            self._read_frame_with_timeout(process.stdout, timeout).decode("utf-8")
        )
        if response.request_id != envelope.request_id:
            raise CoreSupervisorError("Core response request_id does not match request")
        if response.status == "error":
            assert response.error is not None
            raise CoreSupervisorRemoteError(response.error)
        return dict(response.result or {})

    def _read_frame_with_timeout(self, stream: Any, timeout: float) -> bytes:
        deadline = time.monotonic() + max(timeout, 0.01)
        if not hasattr(stream, "fileno"):
            return read_frame(stream)
        chunks = bytearray()
        header = self._read_exact_with_timeout(stream, 4, deadline)
        length = int.from_bytes(header, "big")
        if length > MAX_FRAME_BYTES:
            raise FrameError("Core frame exceeds maximum size")
        chunks.extend(self._read_exact_with_timeout(stream, length, deadline))
        return bytes(chunks)

    def _read_exact_with_timeout(self, stream: Any, size: int, deadline: float) -> bytes:
        if IS_WINDOWS and self._stdout_thread is not None:
            while len(self._stdout_buffer) < size:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    raise CoreSupervisorTimeout("Core response timed out")
                try:
                    chunk = self._stdout_queue.get(timeout=wait)
                except queue.Empty as exc:
                    raise CoreSupervisorTimeout("Core response timed out") from exc
                if chunk is None:
                    raise self._closed_stdout()
                self._stdout_buffer.extend(chunk)
            result = bytes(self._stdout_buffer[:size])
            del self._stdout_buffer[:size]
            return result

        chunks: list[bytes] = []
        remaining = size
        while remaining:
            wait = deadline - time.monotonic()
            if wait <= 0:
                raise CoreSupervisorTimeout("Core response timed out")
            ready, _, _ = select.select([stream], [], [], wait)
            if not ready:
                raise CoreSupervisorTimeout("Core response timed out")
            chunk = stream.read(remaining)
            if not chunk:
                raise self._closed_stdout()
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _closed_stdout(self) -> CoreSupervisorCrashed:
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1.0)
        stderr_text = "\n".join(self.stderr_lines())
        return CoreSupervisorCrashed(
            f"Core process closed stdout. Stderr:\n{stderr_text}"
        )

    @staticmethod
    def _drain_stdout(fd: int, target_queue: queue.Queue[bytes | None]) -> None:
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                target_queue.put(chunk)
        except (OSError, ValueError):
            pass
        finally:
            target_queue.put(None)

    def _is_running_locked(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _terminate_locked(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1.0)

    def _drain_stderr(self, stream: Any) -> None:
        try:
            for raw_line in iter(stream.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    with self._stderr_lock:
                        self._stderr_lines.append(line)
        except (OSError, ValueError):
            return


__all__ = [
    "CoreSupervisor",
    "CoreSupervisorCrashed",
    "CoreSupervisorError",
    "CoreSupervisorRemoteError",
    "CoreSupervisorTimeout",
]
