"""Hermes-facing on-demand runtime lease."""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field

from .client import (
    LedgerMindClient,
    LedgerMindNetworkError,
    LedgerMindPermanentError,
    LedgerMindResponseError,
    LedgerMindUnauthorizedError,
)
from .platform import detached_popen_kwargs

logger = logging.getLogger(__name__)

RUNTIME_BOOTSTRAP_TIMEOUT_SECONDS = 45.0


class RuntimeBootstrapPendingError(RuntimeError):
    """The runtime is still starting in the background because a hook budget ran out."""


@dataclass(slots=True)
class RuntimeLease:
    client: LedgerMindClient
    lease_id: str
    heartbeat_seconds: float = 10.0
    _stop: threading.Event = field(init=False, repr=False)
    _thread: threading.Thread | None = field(init=False, default=None, repr=False)

    def __post_init__(self) -> None:
        self._stop = threading.Event()

    @classmethod
    def acquire(
        cls,
        client: LedgerMindClient,
        *,
        client_id: str,
        session_id: str,
        heartbeat_seconds: float,
        bootstrap_command: str | Sequence[str] | None = None,
        ttl_seconds: float | None = None,
        start_heartbeat: bool = True,
        prefer_bootstrap: bool = False,
        deadline: float | None = None,
    ) -> RuntimeLease:
        """Acquire a lease. *deadline* is a ``time.monotonic()`` instant a hook must not pass."""
        if prefer_bootstrap:
            response = _bootstrap_runtime(
                client,
                client_id=client_id,
                session_id=session_id,
                command=bootstrap_command,
                ttl_seconds=ttl_seconds,
                deadline=deadline,
            )
        else:
            try:
                response = client.runtime_acquire(
                    client=client_id,
                    session_id=session_id,
                    ttl_seconds=ttl_seconds,
                )
            except (
                LedgerMindNetworkError,
                LedgerMindResponseError,
                LedgerMindPermanentError,
                LedgerMindUnauthorizedError,
            ):
                response = _bootstrap_runtime(
                    client,
                    client_id=client_id,
                    session_id=session_id,
                    command=bootstrap_command,
                    ttl_seconds=ttl_seconds,
                    deadline=deadline,
                )
        lease_id = response.get("lease_id")
        if not isinstance(lease_id, str) or not lease_id:
            response = _bootstrap_runtime(
                client,
                client_id=client_id,
                session_id=session_id,
                command=bootstrap_command,
                ttl_seconds=ttl_seconds,
                deadline=deadline,
            )
            lease_id = response.get("lease_id")
            if not isinstance(lease_id, str) or not lease_id:
                raise RuntimeError("runtime acquire returned no lease_id")
        lease = cls(client, lease_id, max(float(heartbeat_seconds), 0.1))
        if start_heartbeat:
            lease.start()
        return lease

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="ledgermind-hermes-lease",
            daemon=True,
        )
        self._thread.start()

    def release(self, *, deadline: float | None = None) -> None:
        self._stop.set()
        if self._thread is not None:
            # A hook passes its deadline, so an in-flight heartbeat cannot hold it past the budget.
            wait = (
                self.heartbeat_seconds + 1.0
                if deadline is None
                else max(deadline - time.monotonic(), 0.0)
            )
            self._thread.join(timeout=wait)
        self._thread = None
        try:
            self.client.runtime_release(self.lease_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("runtime lease release failed: %s", type(exc).__name__)

    def _run(self) -> None:
        while not self._stop.wait(self.heartbeat_seconds):
            try:
                self.client.runtime_heartbeat(self.lease_id)
            except Exception as exc:  # noqa: BLE001
                logger.debug("runtime lease heartbeat failed: %s", type(exc).__name__)


__all__ = ["RuntimeBootstrapPendingError", "RuntimeLease"]


def _bootstrap_failed_message(parts: Sequence[str]) -> str:
    # Reuse the configured command so the hint names the CLI that actually ran.
    status_command = shlex.join([*parts, "runtime", "status"])
    return f"LedgerMind runtime bootstrap failed; run `{status_command}` to see the log path"


def _bootstrap_runtime(
    client: LedgerMindClient,
    *,
    client_id: str,
    session_id: str,
    command: str | Sequence[str] | None,
    ttl_seconds: float | None = None,
    deadline: float | None = None,
) -> dict[str, object]:
    if command is None:
        raise RuntimeError("LedgerMind runtime is unavailable")
    parts = shlex.split(command) if isinstance(command, str) else [str(item) for item in command]
    if not parts:
        raise RuntimeError("LedgerMind runtime bootstrap command is empty")
    parts[0] = os.path.expanduser(parts[0])
    try:
        arguments = [
            *parts,
            "runtime",
            "acquire",
            "--client",
            client_id,
            "--session-id",
            session_id,
        ]
        if ttl_seconds is not None:
            arguments.extend(("--ttl-seconds", str(float(ttl_seconds))))
        arguments.append("--json")
        completed = _run_bootstrap(client, arguments, deadline=deadline)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(_bootstrap_failed_message(parts)) from exc
    if completed.returncode != 0:
        raise RuntimeError(_bootstrap_failed_message(parts))
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("LedgerMind runtime bootstrap returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise TypeError("LedgerMind runtime bootstrap returned an invalid result")
    runtime = payload.get("runtime")
    result = runtime if isinstance(runtime, dict) else payload
    lease_id = result.get("lease_id")

    def rollback() -> None:
        if not isinstance(lease_id, str) or not lease_id:
            return
        release = [*parts, "runtime", "release", "--lease-id", lease_id, "--json"]
        if deadline is not None:
            # A hook never waits for a release: the lease TTL is the fallback.
            _launch_detached(release)
            return
        try:
            subprocess.run(
                release,
                capture_output=True,
                text=True,
                timeout=max(client.timeout, 5.0),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            logger.debug("runtime bootstrap lease rollback failed")

    endpoint = result.get("endpoint")
    if isinstance(endpoint, str) and endpoint:
        client.endpoint = endpoint.rstrip("/")
        ready_until = time.monotonic() + max(client.timeout, 5.0)
        if deadline is not None:
            ready_until = min(ready_until, deadline)
        ready = False
        base_timeout = client.timeout
        try:
            while time.monotonic() < ready_until:
                if deadline is not None:
                    # A probe waits no longer than the budget left, not the full request timeout.
                    client.timeout = max(min(base_timeout, deadline - time.monotonic()), 0.1)
                try:
                    client.health_live()
                    ready = True
                    break
                except (
                    LedgerMindNetworkError,
                    LedgerMindResponseError,
                    LedgerMindPermanentError,
                    LedgerMindUnauthorizedError,
                ):
                    time.sleep(0.1)
        finally:
            client.timeout = base_timeout
        if not ready:
            rollback()
            if deadline is not None and time.monotonic() >= deadline:
                raise RuntimeBootstrapPendingError(
                    "LedgerMind runtime is still starting in the background"
                )
            raise RuntimeError("LedgerMind runtime did not become ready")
    return dict(result)


def _run_bootstrap(
    client: LedgerMindClient, arguments: list[str], *, deadline: float | None
) -> subprocess.CompletedProcess[str]:
    if deadline is None:
        # A cold secure-runtime start verifies the signed Core and waits
        # for Local readiness.  Killing the supervisor after the normal
        # HTTP request timeout leaves its detached child untracked.
        return subprocess.run(
            arguments,
            capture_output=True,
            text=True,
            timeout=max(client.timeout, RUNTIME_BOOTSTRAP_TIMEOUT_SECONDS),
            check=False,
        )
    # Inside a hook budget the start is waited for only until the deadline and never
    # killed. Anonymous files, not pipes, keep the child writing after the hook returns.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(
            arguments,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            **detached_popen_kwargs(),
        )
        try:
            returncode = process.wait(timeout=max(deadline - time.monotonic(), 0.0))
        except subprocess.TimeoutExpired as exc:
            raise RuntimeBootstrapPendingError(
                "LedgerMind runtime is still starting in the background"
            ) from exc
        stdout.seek(0)
        stderr.seek(0)
        return subprocess.CompletedProcess(
            arguments,
            returncode,
            stdout=stdout.read().decode("utf-8", errors="replace"),
            stderr=stderr.read().decode("utf-8", errors="replace"),
        )


def _launch_detached(arguments: list[str]) -> None:
    try:
        subprocess.Popen(
            arguments,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **detached_popen_kwargs(),
        )
    except OSError:
        logger.debug("runtime bootstrap lease rollback failed")
