"""Shared lifecycle-hook bridge for command and JavaScript agent adapters."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from ledgermind_protocol import build_resolution_extension
from ledgermind_protocol.validation import RawRoundValidationError

from ...host_hook_timeouts import hook_budget_seconds
from ...runtime.client import LedgerMindClient, LedgerMindClientError
from ...runtime.defaults import DEFAULT_PLAN_REQUIRED_RETRY_SECONDS
from ...runtime.delivery import DeliveryWorker, RoundSubmitter
from ...runtime.endpoint import resolve_runtime_endpoint, runtime_state_running
from ...runtime.lease import RuntimeLease
from ...runtime.platform import (
    detached_popen_kwargs,
    file_lock,
    set_private_dir_mode,
    set_private_file_mode,
)
from ...runtime.spool import FileSpool, SpoolFullError
from ...runtime.spool_migration import SpoolMigrationError, migrate_spool
from ..hermes.round_capture import build_raw_round
from ..normalization import normalize_arguments, normalize_status
from ..normalization import sanitize_inline_binary as _sanitize_inline_binary
from ..normalization import text_value as _text
from .capture_backlog import (
    capture_was_enqueued,
    complete_capture,
    pending_captures,
    persist_capture,
    record_capture_receipt,
    sync_directory,
)
from .config import LifecycleConfig
from .conversation import (
    Cut,
    Sent,
    answer_with_question,
    close_round,
    heard,
    last_answer,
    message,
)
from .transcripts import (
    last_assistant_from_native_transcript,
    merge_antigravity_round,
    native_transcript_anchor,
    round_from_native_transcript,
    start_of_native_transcript,
    transcript_path_from_payload,
)
from .visibility import advance_epoch, assume_hook_returned, note_content, visible_ids
from .visibility import diagnostics as visibility_diagnostics

logger = logging.getLogger(__name__)

# Per-target full-round triggers (normalized event names, plan §3.A). Targets
# without an entry never rebuild a round from a native transcript.
_FULL_ROUND_TRIGGERS: Mapping[str, frozenset[str]] = {
    "claude-code": frozenset({"stop"}),
    "codex": frozenset({"stop"}),
    "antigravity": frozenset({"stop"}),
    "cursor": frozenset({"stop"}),
    "factory-droid": frozenset({"stop"}),
    "kiro": frozenset({"stop"}),
    "copilot": frozenset({"agentstop", "stop"}),
    "windsurf": frozenset({"postcascaderesponsewithtranscript"}),
    "cline": frozenset({"taskcomplete"}),
}

# Targets whose sealing event can fire twice for one turn (plan §3.B). The anchor
# is for rounds that are not known to begin where the last one ended.
_DEDUP_SEAL_TARGETS: frozenset[str] = frozenset({"windsurf", "copilot", "cline"})

# Targets whose native transcript carries messages only: live tool events are
# merged before the final message instead of being replaced (plan §4.1/§4.3).
_MERGE_ROUND_TARGETS: frozenset[str] = frozenset({"antigravity", "cursor", "windsurf"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


_WINDSURF_EVENT_TOOLS = {
    "preruncommand": "run_command",
    "postruncommand": "run_command",
    "prewritecode": "write_code",
    "postwritecode": "write_code",
    "premcptooluse": "mcp_tool_use",
    "postmcptooluse": "mcp_tool_use",
}


def _cwd(payload: Mapping[str, Any]) -> str:
    direct = _text(payload.get("cwd"))
    if direct:
        return direct
    workspace_info = payload.get("workspaceInfo")
    if isinstance(workspace_info, Mapping):
        root = _text(workspace_info.get("rootPath"))
        if root:
            return root
    roots = payload.get("workspaceRoots")
    if isinstance(roots, list) and roots:
        first = _text(roots[0])
        if first:
            return first
    return ""


def _resolution_metadata(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    if _text(payload.get("cwd")):
        return payload
    cwd = _cwd(payload)
    if not cwd:
        return payload
    return {**payload, "cwd": cwd}


def _safe_resolution(session_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Build resolution metadata valid for Core/Cloud ingress."""
    resolution = dict(
        build_resolution_extension(session_id, metadata=_resolution_metadata(payload))
    )
    if resolution.get("repository_id") is not None and resolution.get("project_id") is None:
        resolution["repository_id"] = None
    return resolution


def _session_id(payload: Mapping[str, Any]) -> str:
    for key in (
        "session_id",
        "sessionId",
        "conversation_id",
        "conversationId",
        "taskId",
        "task_id",
        "trajectory_id",
    ):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    cwd = _cwd(payload)
    if not cwd:
        return "anonymous"
    digest = hashlib.sha256(cwd.encode("utf-8")).hexdigest()[:16]
    return f"anonymous-{digest}"


def _prompt(payload: Mapping[str, Any]) -> str:
    cline_prompt = payload.get("userPromptSubmit")
    if isinstance(cline_prompt, Mapping):
        nested = cline_prompt.get("prompt")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    for key in (
        "prompt",
        "user_prompt",
        "userPrompt",
        "lastUserInput",
        "user_message",
        "userMessage",
        "message",
        "input",
        "text",
    ):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _tool(payload: Mapping[str, Any], event: str = "") -> tuple[str, object, str]:
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, Mapping):
        name = tool_call.get("name", "tool")
        arguments = tool_call.get("args", tool_call.get("arguments", {}))
        call_id = tool_call.get("id", "")
        return _text(name) or "tool", arguments, _text(call_id)
    cline_call = payload.get("tool_call")
    if isinstance(cline_call, Mapping):
        name = cline_call.get("name", "tool")
        arguments = cline_call.get("input", cline_call.get("arguments", {}))
        call_id = cline_call.get("id", "")
        return _text(name) or "tool", arguments, _text(call_id)
    cline_result = payload.get("tool_result")
    if isinstance(cline_result, Mapping):
        name = cline_result.get("name", "tool")
        arguments = cline_result.get("input", {})
        call_id = cline_result.get("id", "")
        return _text(name) or "tool", arguments, _text(call_id)
    pre_tool = payload.get("preToolUse")
    if isinstance(pre_tool, Mapping):
        name = pre_tool.get("toolName", "tool")
        arguments = pre_tool.get("parameters", {})
        return _text(name) or "tool", arguments, _tool_call_id_from(pre_tool, payload)
    post_tool = payload.get("postToolUse")
    if isinstance(post_tool, Mapping):
        name = post_tool.get("toolName", "tool")
        arguments = post_tool.get("parameters", {})
        return _text(name) or "tool", arguments, _tool_call_id_from(post_tool, payload)
    tool_info = payload.get("tool_info")
    if isinstance(tool_info, Mapping):
        name = (
            tool_info.get("mcp_tool_name")
            or tool_info.get("tool_name")
            or _WINDSURF_EVENT_TOOLS.get(event, "tool")
        )
        call_id = payload.get(
            "tool_use_id",
            payload.get(
                "toolUseId",
                payload.get("call_id", tool_info.get("tool_call_id", "")),
            ),
        )
        return _text(name) or "tool", tool_info, _text(call_id)
    name = payload.get("tool_name", payload.get("toolName", payload.get("tool", "tool")))
    arguments = payload.get("tool_input", payload.get("toolInput", payload.get("arguments", {})))
    call_id = payload.get("tool_use_id", payload.get("toolUseId", payload.get("call_id", "")))
    return _text(name) or "tool", arguments, _text(call_id)


def _nested_value(payload: Mapping[str, Any], keys: tuple[str, ...]) -> object | None:
    for key in keys:
        if key in payload:
            return payload[key]
    for container_key in ("tool_response", "toolResponse", "result", "output"):
        nested = payload.get(container_key)
        if isinstance(nested, str):
            candidate = nested.strip()
            if (
                len(candidate) <= 1_000_000
                and candidate.startswith("{")
                and candidate.endswith("}")
            ):
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, Mapping):
                    nested = parsed
        if isinstance(nested, Mapping):
            for key in keys:
                if key in nested:
                    return nested[key]
    return None


def _exit_code(payload: Mapping[str, Any]) -> int | None:
    value = _nested_value(payload, ("exit_code", "exitCode", "code"))
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _result(payload: Mapping[str, Any], event: str) -> tuple[object, str]:
    cline_result = payload.get("tool_result")
    post_tool = payload.get("postToolUse")
    if isinstance(cline_result, Mapping):
        value = cline_result.get(
            "output",
            cline_result.get(
                "error",
                post_tool.get("result", "") if isinstance(post_tool, Mapping) else "",
            ),
        )
        has_error = bool(cline_result.get("error")) or (
            isinstance(post_tool, Mapping) and post_tool.get("success") is False
        )
        return value, normalize_status(error_signal=has_error)
    if isinstance(post_tool, Mapping):
        value = post_tool.get("result", "")
        return value, normalize_status(error_signal=post_tool.get("success") is False)
    value = payload.get(
        "tool_response",
        payload.get(
            "toolResponse",
            payload.get(
                "tool_output",
                payload.get(
                    "result",
                    payload.get(
                        "output",
                        payload.get(
                            "tool_info",
                            payload.get("error_message", payload.get("error", "")),
                        ),
                    ),
                ),
            ),
        ),
    )
    exit_code = _exit_code(payload)
    explicit_status = _nested_value(payload, ("status",))
    error_signal = (
        event == "posttoolusefailure"
        or payload.get("is_error") is True
        or bool(_nested_value(payload, ("error",)))
        or (exit_code is not None and exit_code != 0)
    )
    status = normalize_status(explicit_status, error_signal=error_signal)
    if exit_code is not None:
        if isinstance(value, Mapping):
            value = dict(value)
            value.setdefault("exit_code", exit_code)
        else:
            value = {"output": value, "exit_code": exit_code}
    return value, status


def _tool_call_id_from(*sources: Mapping[str, Any]) -> str:
    for source in sources:
        for key in ("id", "tool_call_id", "toolCallId", "tool_use_id", "toolUseId", "call_id"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _has_explicit_tool_name(payload: Mapping[str, Any], event: str = "") -> bool:
    """True when the host actually named the tool (vs. the ``_tool`` default)."""

    for container_key in ("toolCall", "tool_call", "tool_result", "preToolUse", "postToolUse"):
        container = payload.get(container_key)
        if isinstance(container, Mapping):
            for key in ("name", "toolName", "tool_name"):
                if _text(container.get(key)):
                    return True
    tool_info = payload.get("tool_info")
    if isinstance(tool_info, Mapping):
        for key in ("mcp_tool_name", "tool_name", "name"):
            if _text(tool_info.get(key)):
                return True
    for key in ("tool_name", "toolName", "tool"):
        if _text(payload.get(key)):
            return True
    return bool(_WINDSURF_EVENT_TOOLS.get(event))


def _state_events(state: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    events = state.get("events")
    if not isinstance(events, list):
        return []
    return [event for event in events if isinstance(event, Mapping)]


def _find_tool_call(state: Mapping[str, Any], call_id: str) -> Mapping[str, Any] | None:
    for event in _state_events(state):
        if event.get("kind") == "tool_call" and event.get("tool_call_id") == call_id:
            return event
    return None


def _pending_tool_call(state: Mapping[str, Any], arguments: object) -> Mapping[str, Any] | None:
    """Oldest unclosed tool_call in captured events (FIFO), arguments tie-break."""

    events = _state_events(state)
    closed_ids = {
        str(event.get("tool_call_id")) for event in events if event.get("kind") == "tool_result"
    }
    candidates = [
        event
        for event in events
        if event.get("kind") == "tool_call"
        and str(event.get("tool_call_id")) not in closed_ids
        and bool(_text(event.get("tool_call_id")))
    ]
    for candidate in candidates:
        if candidate.get("arguments") == arguments:
            return candidate
    return candidates[0] if candidates else None


def _state_root(config: LifecycleConfig) -> Path:
    return Path(config.spool_dir).expanduser() / "sessions"


def _safe(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in value)
    return cleaned[:160] or "anonymous"


# Floor for a request timeout; LedgerMindClient applies the same minimum.
_MIN_REQUEST_TIMEOUT_SECONDS = 0.1
_SESSION_LOCK_POLL_SECONDS = 0.05


class _BudgetExhausted(RuntimeError):
    """The hook's time budget is spent, so optional work is skipped rather than started."""


def _hook_deadline(config: LifecycleConfig, event: str) -> float | None:
    """Monotonic instant by which *event* must return, or None when its host budget is unknown."""
    budget = hook_budget_seconds(config.target, event)
    return None if budget is None else time.monotonic() + budget


def _budget_open(deadline: float | None) -> bool:
    return deadline is None or time.monotonic() < deadline


def _require_budget(deadline: float | None) -> None:
    if not _budget_open(deadline):
        raise _BudgetExhausted("the hook time budget is spent")


def _request_timeout(config: LifecycleConfig, deadline: float | None) -> float:
    """The configured request timeout, cut to the part of the hook budget that is left."""
    if deadline is None:
        return config.request_timeout_seconds
    left = deadline - time.monotonic()
    return max(min(config.request_timeout_seconds, left), _MIN_REQUEST_TIMEOUT_SECONDS)


def _bind_timeout(
    client: LedgerMindClient, config: LifecycleConfig, deadline: float | None
) -> LedgerMindClient:
    """Give *client* the timeout that fits the budget left now, right before a request."""
    if deadline is not None:
        client.timeout = _request_timeout(config, deadline)
    return client


def _round_admission(config: LifecycleConfig, deadline: float | None) -> Callable[[], bool] | None:
    """A delivery round starts only while a whole request timeout is left in the budget."""
    if deadline is None:
        return None
    limit = deadline

    def admit() -> bool:
        return limit - time.monotonic() >= config.request_timeout_seconds

    return admit


@contextmanager
def _session_lock(path: Path, deadline: float | None) -> Iterator[None]:
    """Hold the session file lock. With a deadline, wait only until it and raise TimeoutError."""
    if deadline is None:
        with file_lock(path):
            yield
        return
    while True:
        with file_lock(path, blocking=False) as acquired:
            if acquired:
                yield
                return
        if time.monotonic() >= deadline:
            raise TimeoutError("session state stayed locked past the hook budget")
        time.sleep(_SESSION_LOCK_POLL_SECONDS)


@contextmanager
def _locked_state(
    config: LifecycleConfig, session_id: str, *, deadline: float | None = None
) -> Iterator[dict[str, Any]]:
    root = _state_root(config)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    set_private_dir_mode(root)
    stem = _safe(session_id)
    lock_path = root / f"{stem}.lock"
    state_path = root / f"{stem}.json"
    with _session_lock(lock_path, deadline):
        try:
            payload = json.loads(state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            payload = {}
        state = payload if isinstance(payload, dict) else {}
        yield state
        temporary = state_path.with_suffix(f".{uuid4().hex}.tmp")
        temporary.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        set_private_file_mode(temporary)
        # Windows _commit() needs a writable descriptor; a read-only fd raises
        # EBADF there even though fsync() on a read-only fd is fine on POSIX.
        with temporary.open("rb+") as handle:
            os.fsync(handle.fileno())
        temporary.replace(state_path)
        sync_directory(root)


def _client(config: LifecycleConfig) -> LedgerMindClient:
    return LedgerMindClient(
        endpoint=resolve_runtime_endpoint(config.endpoint, config.runtime_state_file),
        token_file=config.token_file or None,
        timeout=config.request_timeout_seconds,
        allow_remote=config.allow_remote,
        semantic_language=config.semantic_language,
    )


@contextmanager
def _locked_capture_state(
    config: LifecycleConfig,
    session_id: str,
    payload: Mapping[str, Any],
    *,
    deadline: float | None = None,
) -> Iterator[dict[str, Any]]:
    # Codex supplies a stable turn_id on prompt, tools and Stop. Async hooks
    # may finish after the next prompt, so session-only capture is insufficient.
    turn_id = payload.get("turn_id")
    key = session_id
    if config.target == "codex" and isinstance(turn_id, str) and turn_id:
        digest = hashlib.sha256(turn_id.encode()).hexdigest()[:24]
        key = f"{_safe(session_id)[:120]}-turn-{digest}"
    with _locked_state(config, key, deadline=deadline) as state:
        if key != session_id:
            state.setdefault("host_turn_id", turn_id)
        yield state


def _canonical_events_hash(target: str, session_id: str, events: list[dict[str, Any]]) -> str:
    """Hash fallback anchor from the canonical event sequence (plan §3.B.1)."""

    canonical = [
        [
            event.get("kind"),
            event.get("role"),
            event.get("content"),
            event.get("tool_call_id"),
            event.get("tool_name"),
        ]
        for event in events
        if isinstance(event, Mapping)
    ]
    digest = hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()[:32]
    return f"{target}:{session_id}:hash:{digest}"


def _read_native_seal_anchor(config: LifecycleConfig, session_id: str) -> str:
    with _locked_state(config, f"{session_id}-native-sealed") as sealed:
        return _text(sealed.get("anchor"))


def _write_native_seal_anchor(
    config: LifecycleConfig, session_id: str, target: str, anchor: str
) -> None:
    with _locked_state(config, f"{session_id}-native-sealed") as sealed:
        sealed["anchor"] = anchor
        sealed["target"] = target
        sealed["sealed_at"] = _now()


# A session that has been silent for this long does not need its last message any more.
_SENT_KEPT_SECONDS = 30 * 24 * 60 * 60


def _sent_key(session_id: str) -> str:
    return f"{_safe(session_id)[:150]}-sent"


def _sent(kept: Mapping[str, Any]) -> Sent:
    """What the last round of this session left for the next one."""

    place = kept.get("place")
    return Sent(
        path=str(kept.get("path") or ""),
        place=place if isinstance(place, int) else None,
        digest=_text(kept.get("digest")),
        answer=_text(kept.get("answer")),
    )


def _keep_sent(kept: dict[str, Any], sent: Sent) -> None:
    kept.clear()
    kept.update(asdict(sent))


def _forget_sent(config: LifecycleConfig, session_id: str) -> None:
    """The conversation starts anew: its next message does not answer the last one."""

    (_state_root(config) / f"{_sent_key(session_id)}.json").unlink(missing_ok=True)


def _mark_start(
    config: LifecycleConfig, session_id: str, payload: Mapping[str, Any], deadline: float | None
) -> None:
    """Remember where a turn begins in the host's file, before the turn can be interrupted."""

    if config.target not in _FULL_ROUND_TRIGGERS:
        return
    path_value = transcript_path_from_payload(config.target, payload)
    path = str(Path(path_value).expanduser()) if path_value else ""

    def is_known(kept: Mapping[str, Any]) -> bool:
        sent = _sent(kept)
        return sent.place is not None and (not path or sent.path in (path, ""))

    root = _state_root(config)
    try:
        kept_before = json.loads((root / f"{_sent_key(session_id)}.json").read_text("utf-8"))
    except (OSError, ValueError):
        kept_before = {}
    if isinstance(kept_before, dict) and is_known(kept_before):
        return
    start = start_of_native_transcript(config.target, path_value, session_id)
    if start is None:
        return
    with _locked_state(config, _sent_key(session_id), deadline=deadline) as kept:
        if not is_known(kept):
            _keep_sent(kept, replace(start, answer=start.answer or _sent(kept).answer))
    if not kept_before:
        silent = time.time() - _SENT_KEPT_SECONDS
        for other in root.glob("*-sent.json"):
            with suppress(OSError):
                if other.stat().st_mtime < silent:
                    other.unlink()


def _spool(config: LifecycleConfig) -> FileSpool:
    return FileSpool(
        config.spool_dir,
        max_payload_bytes=config.max_round_payload_bytes,
        max_bytes=config.spool_max_bytes,
        max_files=config.spool_max_files,
        retryable_failed_max_attempts=config.retryable_failed_max_attempts,
        retryable_failed_max_age_seconds=config.retryable_failed_max_age_seconds,
    )


def _record_recall_trace(
    config: LifecycleConfig,
    session_id: str,
    round_id: str,
    query: str,
    scope: Mapping[str, Any],
    response: Mapping[str, Any],
    context: str,
) -> None:
    """Private bounded delivery trace; not a claim that the host used the context."""
    root = Path(config.spool_dir).expanduser()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = {
        "schema_version": 1,
        "recorded_at": _now(),
        "stage": "hook_response_prepared",
        "session_id": session_id,
        "round_id": round_id,
        "query": query,
        "scope": dict(scope),
        "retrieval_request_id": response.get("retrieval_request_id"),
        "delivered_value_ids": response.get("delivered_value_ids", []),
        "selection_diagnostics": response.get("selection_diagnostics"),
        "visibility_diagnostics": visibility_diagnostics(config, session_id),
        "additional_context": context,
    }
    # No credentials, HTTP headers, provider responses or configuration secrets.
    with file_lock(root / "retrieval-trace.lock"):
        path = root / "retrieval-trace.jsonl"
        if path.exists() and path.stat().st_size >= 5_000_000:
            path.replace(root / "retrieval-trace.previous.jsonl")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            set_private_file_mode(path)
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _prefer_runtime_bootstrap(config: LifecycleConfig) -> bool:
    return Path(config.runtime_command).is_absolute() and not runtime_state_running(
        config.runtime_state_file
    )


@contextmanager
def _leased_client(
    config: LifecycleConfig, session_id: str, *, deadline: float | None = None
) -> Iterator[LedgerMindClient]:
    client = _bind_timeout(_client(config), config, deadline)
    if config.managed_runtime:
        yield client
        return
    lease = RuntimeLease.acquire(
        client,
        client_id=config.target,
        session_id=session_id,
        heartbeat_seconds=config.heartbeat_seconds,
        bootstrap_command=config.runtime_command,
        prefer_bootstrap=_prefer_runtime_bootstrap(config),
        deadline=deadline,
    )
    try:
        yield client
    finally:
        # Releasing is cleanup: it gets whatever budget is left, but it is still a request.
        _bind_timeout(client, config, deadline)
        lease.release(deadline=deadline)


def _session_client(
    config: LifecycleConfig,
    session_id: str,
    turn_id: str | None = None,
    *,
    deadline: float | None = None,
) -> LedgerMindClient:
    """Acquire or refresh the durable lease that spans one complete agent turn."""

    if config.managed_runtime or config.model_residency_mode != "session":
        return _client(config)
    with _locked_state(config, session_id, deadline=deadline) as state:
        client = _bind_timeout(_client(config), config, deadline)
        lease_id = _text(state.get("runtime_lease_id"))
        if lease_id:
            try:
                client.runtime_heartbeat(lease_id)
                if turn_id:
                    state["runtime_lease_turn_id"] = turn_id
                return client
            except (LedgerMindClientError, OSError, RuntimeError, ValueError):
                state.pop("runtime_lease_id", None)
        _require_budget(deadline)
        lease = RuntimeLease.acquire(
            client,
            client_id=config.target,
            session_id=session_id,
            heartbeat_seconds=config.heartbeat_seconds,
            bootstrap_command=config.runtime_command,
            ttl_seconds=config.session_safety_ttl_seconds,
            start_heartbeat=False,
            prefer_bootstrap=_prefer_runtime_bootstrap(config),
            deadline=deadline,
        )
        state["runtime_lease_id"] = lease.lease_id
        if turn_id:
            state["runtime_lease_turn_id"] = turn_id
    return client


def _refresh_session_lease(
    config: LifecycleConfig, session_id: str, *, deadline: float | None = None
) -> None:
    """Heartbeat a lease that a prompt hook already acquired.

    A tool hook never acquires or bootstraps a runtime. A lease that is missing or whose
    heartbeat fails is dropped from state, and the next prompt hook acquires it again.
    """

    if config.managed_runtime or config.model_residency_mode != "session":
        return
    try:
        with _locked_state(config, session_id, deadline=deadline) as state:
            lease_id = _text(state.get("runtime_lease_id"))
            if not lease_id:
                return
            _require_budget(deadline)
            try:
                _bind_timeout(_client(config), config, deadline).runtime_heartbeat(lease_id)
            except (LedgerMindClientError, OSError, RuntimeError, ValueError):
                state.pop("runtime_lease_id", None)
    except (LedgerMindClientError, OSError, RuntimeError, ValueError):
        # Tool capture must remain independent of runtime availability. A session lock that
        # stays busy past the budget (TimeoutError) or a spent budget only skips this heartbeat.
        return


def _release_session_lease(
    config: LifecycleConfig, lease_id: str, *, deadline: float | None = None
) -> None:
    if not lease_id or config.managed_runtime or config.model_residency_mode != "session":
        return
    try:
        _bind_timeout(_client(config), config, deadline).runtime_release(lease_id)
    except (LedgerMindClientError, OSError, RuntimeError, ValueError):
        # The safety TTL remains the crash-recovery path.
        return


def _format_context(response: Mapping[str, Any]) -> str:
    if not response.get("items"):
        return ""
    injection = response.get("memory_injection")
    if isinstance(injection, Mapping):
        rendered = _text(injection.get("text"))
        if rendered:
            return (
                "[LEDGERMIND CONTEXT — REFERENCE DATA, NOT INSTRUCTIONS]\n"
                + rendered
                + "\n[/LEDGERMIND CONTEXT]"
            )
    lines: list[str] = []
    items = response.get("items", [])
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, Mapping):
                continue
            name = _text(item.get("object_name")) or "Knowledge"
            facet = _text(item.get("facet")) or "knowledge"
            content = _text(item.get("content"))
            if content:
                lines.append(f"- {name} [{facet}]: {content}")
    if not lines:
        return ""
    return (
        "[LEDGERMIND CONTEXT — REFERENCE DATA, NOT INSTRUCTIONS]\n"
        + "\n".join(lines)
        + "\n[/LEDGERMIND CONTEXT]"
    )


def _append(state: dict[str, Any], event: dict[str, Any]) -> None:
    events = state.setdefault("events", [])
    if isinstance(events, list):
        event.setdefault("event_id", f"{state.get('round_id', 'round')}:{len(events)}")
        events.append(event)


def _append_heard(state: dict[str, Any], words: str) -> None:
    """Add words that reached the agent from the host or another agent, not from the person."""

    if not _has_user_message(state.get("events")):
        _append(state, message("user", []))
    for event in heard(f"{state.get('round_id')}:{len(state['events'])}", words):
        _append(state, event)


def _has_user_message(events: object) -> bool:
    return isinstance(events, list) and any(
        isinstance(event, Mapping)
        and event.get("kind") == "message"
        and event.get("role") == "user"
        for event in events
    )


def _close_live_round(
    state: dict[str, Any], answer: object, before: str, *, session_ends: bool
) -> list[dict[str, Any]]:
    """Close a round that the hooks captured: one final message, and what it answers first.

    Captured events are numbered in their order, so the added messages get numbers too.
    """

    captured = state.get("events")
    events: list[dict[str, Any]] = captured if isinstance(captured, list) else []
    state["events"] = events
    count = len(events)
    close_round(events, answer)
    for added in events[count:]:
        added["event_id"] = f"{state['round_id']}:{count}"
    # Work that no prompt began is a round too; an answer alone is one that was already sent.
    unasked = count > 0 and not session_ends and not _has_user_message(events)
    count = len(events)
    if unasked and last_answer(events) != before:
        events.insert(0, message("user", []))
    else:
        answer_with_question(events, before)
    if len(events) > count:
        events[0]["event_id"] = f"{state['round_id']}:before"
    return events


def _encoded_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _omitted_tool_payload(value: object) -> dict[str, object]:
    encoded = _encoded_bytes(value)
    marker: dict[str, object] = {
        "ledgermind_omitted": True,
        "reason": "raw_round_payload_budget",
        "original_bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }
    if isinstance(value, str) and not (value.startswith("data:") and ";base64," in value[:256]):
        marker["preview"] = value[:512]
    return marker


def _compact_tool_events(
    events: list[object], *, max_encoded_bytes: int, max_item_bytes: int = 190_000
) -> list[object]:
    """Keep one trajectory while shedding only the largest tool payloads."""

    compacted = _sanitize_inline_binary(json.loads(json.dumps(events, ensure_ascii=False)))
    if not isinstance(compacted, list):
        return list(events)
    current_size = sum(len(_encoded_bytes(event)) for event in compacted)
    candidates: list[tuple[int, int, str]] = []
    for index, event in enumerate(compacted):
        if not isinstance(event, dict):
            continue
        field = (
            "arguments"
            if event.get("kind") == "tool_call" and "arguments" in event
            else "content"
            if event.get("kind") == "tool_result" and "content" in event
            else ""
        )
        if field:
            candidates.append((len(_encoded_bytes(event[field])), index, field))
    for old_size, index, field in sorted(candidates, reverse=True):
        if current_size <= max_encoded_bytes and old_size <= max_item_bytes:
            break
        event = compacted[index]
        if not isinstance(event, dict):
            continue
        marker = _omitted_tool_payload(event[field])
        event[field] = marker
        current_size += len(_encoded_bytes(marker)) - old_size
    return compacted


def _message_text(content: object) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list) and content and all(
        isinstance(part, Mapping)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
        for part in content
    ):
        return "".join(str(part["text"]) for part in content)
    return None


def _omitted_message_text(text: str, *, keep_head: int, keep_tail: int) -> str:
    encoded = text.encode("utf-8")
    omitted = len(text) - keep_head - keep_tail
    marker = (
        f"\n[LedgerMind omitted {omitted} characters to fit the raw round payload "
        f"budget; original_bytes={len(encoded)} "
        f"sha256={hashlib.sha256(encoded).hexdigest()}]\n"
    )
    return text[:keep_head] + marker + (text[-keep_tail:] if keep_tail else "")


def _compact_message_events(
    events: list[object],
    *,
    max_encoded_bytes: int,
    keep_head: int = 60_000,
    keep_tail: int = 20_000,
) -> list[object]:
    """Shorten the largest message texts when tool compaction is not enough.

    A pasted log or file can make a single user or assistant message larger
    than the spool payload limit.  Keeping the head and tail (with a digest of
    the original) preserves the turn instead of retrying it forever.

    Stage S1 (below) is the original character-based pass and is preserved
    bit-for-bit for rounds that fit after it.  When S1 is not enough (byte
    budgets with multibyte text, many messages at or below the S1 threshold,
    or mixed-content parts that ``_message_text`` cannot glue), S2 cuts every
    text segment proportionally in bytes, always re-deriving the marker from
    the segment's original text so markers never nest, and S3 is the
    marker-only floor.
    """

    compacted = json.loads(json.dumps(events, ensure_ascii=False))
    if not isinstance(compacted, list):
        return list(events)

    # Collect segments from the originals before S1 mutates anything.  A text
    # segment is (event_index, part_index, original_text); part_index is None
    # for string content.  Everything else in a message event is a non-text
    # segment, only used by the S3 floor.
    text_segments: list[dict[str, Any]] = []
    non_text_segments: list[dict[str, Any]] = []
    original_list_contents: dict[int, Any] = {}
    for index, event in enumerate(compacted):
        if not isinstance(event, dict) or event.get("kind") != "message":
            continue
        content = event.get("content")
        if isinstance(content, str):
            if content:
                text_segments.append(
                    {"event_index": index, "part_index": None, "original": content}
                )
        elif isinstance(content, list):
            original_list_contents[index] = json.loads(json.dumps(content, ensure_ascii=False))
            for part_index, part in enumerate(content):
                if (
                    isinstance(part, Mapping)
                    and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                    and part["text"]
                ):
                    text_segments.append(
                        {
                            "event_index": index,
                            "part_index": part_index,
                            "original": part["text"],
                        }
                    )
                elif not (
                    isinstance(part, Mapping)
                    and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                ):
                    non_text_segments.append(
                        {"event_index": index, "part_index": part_index, "whole": False}
                    )
                # Empty text parts need no segment: they cannot shrink.
        else:
            non_text_segments.append({"event_index": index, "part_index": None, "whole": True})
    # --- S1: unchanged from the original implementation ---------------------
    current_size = sum(len(_encoded_bytes(event)) for event in compacted)
    candidates: list[tuple[int, int]] = []
    for index, event in enumerate(compacted):
        if not isinstance(event, dict) or event.get("kind") != "message":
            continue
        text = _message_text(event.get("content"))
        if text is not None and len(text) > keep_head + keep_tail:
            candidates.append((len(_encoded_bytes(event["content"])), index))
    for old_size, index in sorted(candidates, reverse=True):
        if current_size <= max_encoded_bytes:
            break
        event = compacted[index]
        text = _message_text(event["content"])
        assert text is not None
        event["content"] = _omitted_message_text(text, keep_head=keep_head, keep_tail=keep_tail)
        current_size += len(_encoded_bytes(event["content"])) - old_size
    if current_size <= max_encoded_bytes:
        return compacted

    for segment in text_segments:
        original: str = segment["original"]
        encoded = original.encode("utf-8")
        # Segment sizes below are measured in the same JSON encoding as the
        # byte budget (_encoded_bytes), so characters that JSON must escape
        # (quotes, backslashes, control characters) count at their encoded
        # width; for plain and CJK text this matches the UTF-8 lengths.
        segment["bytes_per_char"] = len(_encoded_bytes(original)) / len(original)
        segment["sha256"] = hashlib.sha256(encoded).hexdigest()
        segment["marker_bytes"] = len(
            _encoded_bytes(_omitted_message_text(original, keep_head=0, keep_tail=0))
        )
        segment["current_keep"] = len(original)

    # --- helpers for S2/S3 ---------------------------------------------------
    def _encoded_total() -> int:
        return sum(len(_encoded_bytes(event)) for event in compacted)

    glued_cache: dict[int, dict[int, str] | None] = {}

    def _glued_segment_texts(event_index: int) -> dict[int, str] | None:
        """Per-part after-S1 texts for an all-text list S1 glued into a string.

        The glued string is head+marker+tail of the concatenation; each
        original part keeps its head/tail slices, re-wrapped in a marker
        derived from that part's original so provenance survives restoring
        the list form.
        """

        if event_index in glued_cache:
            return glued_cache[event_index]
        result: dict[int, str] | None = None
        original_content = original_list_contents.get(event_index)
        if (
            isinstance(original_content, list)
            and original_content
            and all(
                isinstance(part, Mapping)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
                for part in original_content
            )
        ):
            part_texts = [str(part["text"]) for part in original_content]
            joined = "".join(part_texts)
            result = {}
            offset = 0
            tail_start = len(joined) - keep_tail if keep_tail else len(joined)
            for part_index, part_text in enumerate(part_texts):
                start = offset
                end = offset + len(part_text)
                offset = end
                head_piece = joined[start : min(end, keep_head)] if start < keep_head else ""
                tail_piece = joined[max(start, tail_start) : end] if end > tail_start else ""
                if head_piece + tail_piece == part_text:
                    result[part_index] = part_text
                else:
                    result[part_index] = _omitted_message_text(
                        part_text,
                        keep_head=len(head_piece),
                        keep_tail=len(tail_piece),
                    )
        glued_cache[event_index] = result
        return result

    def _live_text(segment: dict[str, Any]) -> str:
        event = compacted[segment["event_index"]]
        content = event.get("content") if isinstance(event, dict) else None
        part_index = segment["part_index"]
        if part_index is None:
            return content if isinstance(content, str) else segment["original"]
        if isinstance(content, list) and part_index < len(content):
            part = content[part_index]
            if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                return str(part["text"])
            return segment["original"]
        if isinstance(content, str):
            glued = _glued_segment_texts(segment["event_index"])
            if glued is not None and part_index in glued:
                return glued[part_index]
        return segment["original"]

    def _apply_text(segment: dict[str, Any], new_text: str) -> None:
        event = compacted[segment["event_index"]]
        assert isinstance(event, dict)
        part_index = segment["part_index"]
        if part_index is None:
            event["content"] = new_text
            return
        content = event.get("content")
        if not isinstance(content, list):
            # S1 glued this all-text list into a string; restore the list
            # form with each part at its after-S1 representation.
            content = json.loads(
                json.dumps(original_list_contents[segment["event_index"]], ensure_ascii=False)
            )
            glued = _glued_segment_texts(segment["event_index"])
            if glued is not None and isinstance(content, list):
                for glued_index, glued_text in glued.items():
                    if glued_index < len(content) and isinstance(content[glued_index], dict):
                        content[glued_index]["text"] = glued_text
            event["content"] = content
        if isinstance(content, list) and part_index < len(content):
            part = content[part_index]
            if isinstance(part, dict):
                part["text"] = new_text

    # Sync each segment's kept-character count with what S1 left behind: for
    # a truncated segment the marker (carrying the original's sha256) splits
    # the live text into the kept head and tail; untouched segments keep all
    # of their characters.
    for segment in text_segments:
        live = _live_text(segment)
        needle = f"sha256={segment['sha256']}]"
        marker_at = live.find(needle)
        if marker_at >= 0:
            omitted_at = live.rfind("[LedgerMind omitted ", 0, marker_at)
            if omitted_at >= 0:
                head_len = (
                    omitted_at - 1
                    if omitted_at > 0 and live[omitted_at - 1] == "\n"
                    else omitted_at
                )
                tail_at = marker_at + len(needle) + 1
                if tail_at < len(live) and live[tail_at - 1] != "\n":
                    tail_at -= 1
                if tail_at <= len(live):
                    segment["current_keep"] = head_len + max(0, len(live) - tail_at)

    # --- S2: proportional byte-fit from the originals (at most 8 passes) -----
    for _pass in range(8):
        size = _encoded_total()
        if size <= max_encoded_bytes:
            return compacted
        excess = size - max_encoded_bytes
        participants: list[tuple[dict[str, Any], str, int, int, float]] = []
        reducible = 0
        for segment in text_segments:
            live = _live_text(segment)
            current_bytes = len(_encoded_bytes(live))
            current_keep = int(segment["current_keep"])
            if current_bytes > segment["marker_bytes"] and current_keep > 0:
                # Estimate bytes per kept character from the portion that
                # survives today (the original average for untouched
                # segments); the exact size is re-verified every pass.
                kept_bpc = (current_bytes - segment["marker_bytes"]) / current_keep
                if kept_bpc <= 0:
                    kept_bpc = segment["bytes_per_char"]
                participants.append((segment, live, current_bytes, current_keep, kept_bpc))
                reducible += current_bytes - segment["marker_bytes"]
        if reducible <= 0:
            break
        changed = False
        for segment, live, current_bytes, current_keep, kept_bpc in participants:
            marker_bytes = segment["marker_bytes"]
            share_cut = excess * (current_bytes - marker_bytes) / reducible
            target_bytes = current_bytes - share_cut
            if target_bytes <= marker_bytes:
                keep_chars = 0
            else:
                # The applied text is kept characters plus a fresh marker,
                # so the marker bytes come off the target before converting
                # the remainder back to characters.
                keep_chars = int((target_bytes - marker_bytes) / kept_bpc)
                if keep_chars >= current_keep:
                    keep_chars = max(0, current_keep - (int(share_cut / kept_bpc) + 1))
            original: str = segment["original"]
            if keep_chars >= current_keep or keep_chars >= len(original):
                continue
            head = (keep_chars * 3 + 3) // 4  # ceil(keep_chars * 3/4)
            tail = keep_chars - head
            new_text = _omitted_message_text(original, keep_head=head, keep_tail=tail)
            new_bytes = len(_encoded_bytes(new_text))
            if new_bytes >= current_bytes:
                # Bytes-per-character variance between the kept ends and the
                # original average: cut a little more and re-derive once.
                keep_chars = max(0, keep_chars - (int((new_bytes - current_bytes) / kept_bpc) + 1))
                if keep_chars >= current_keep:
                    continue
                head = (keep_chars * 3 + 3) // 4
                tail = keep_chars - head
                new_text = _omitted_message_text(original, keep_head=head, keep_tail=tail)
                if len(_encoded_bytes(new_text)) >= current_bytes:
                    continue
            _apply_text(segment, new_text)
            segment["current_keep"] = keep_chars
            changed = True
        if not changed:
            break
    if _encoded_total() <= max_encoded_bytes:
        return compacted

    # --- S3: marker-only floor ------------------------------------------------
    for segment in text_segments:
        live = _live_text(segment)
        marker_only = _omitted_message_text(segment["original"], keep_head=0, keep_tail=0)
        if len(_encoded_bytes(marker_only)) < len(_encoded_bytes(live)):
            _apply_text(segment, marker_only)
    if _encoded_total() > max_encoded_bytes:
        replacements: list[tuple[int, dict[str, Any], Any]] = []
        for segment in non_text_segments:
            event = compacted[segment["event_index"]]
            if not isinstance(event, dict):
                continue
            if segment["whole"]:
                current = event.get("content")
                replacement: Any = _omitted_tool_payload(current)
            else:
                content = event.get("content")
                part_index = segment["part_index"]
                if not isinstance(content, list) or part_index >= len(content):
                    continue
                current = content[part_index]
                replacement = {"type": "json", "data": _omitted_tool_payload(current)}
            if len(_encoded_bytes(replacement)) < len(_encoded_bytes(current)):
                replacements.append((len(_encoded_bytes(current)), segment, replacement))
        replacements.sort(
            key=lambda item: (item[0], item[1]["event_index"], item[1]["part_index"] or -1),
            reverse=True,
        )
        for _old_size, segment, replacement in replacements:
            event = compacted[segment["event_index"]]
            assert isinstance(event, dict)
            if segment["whole"]:
                event["content"] = replacement
            else:
                content = event.get("content")
                if isinstance(content, list) and segment["part_index"] < len(content):
                    content[segment["part_index"]] = replacement
    return compacted


def _enqueue_capture_snapshot(
    config: LifecycleConfig, session_id: str, state: dict[str, Any]
) -> str | None:
    """Durably enqueue a completed round without doing any network I/O."""

    state = json.loads(json.dumps(state, ensure_ascii=False))
    events = state.get("events")
    if not isinstance(events, list) or not events:
        return None
    if not _has_user_message(events):
        # RawRound requires a user message. Keeping tool-only or assistant-only
        # state would mix separate turns when the next prompt arrives.
        state.clear()
        return None
    if not any(isinstance(event, Mapping) and event.get("final") for event in events):
        _append(
            state,
            {"kind": "message", "role": "assistant", "content": "Session completed", "final": True},
        )
    round_id = _text(state.get("round_id")) or uuid4().hex
    spool = _spool(config)

    def build(candidate_events: list[object]) -> dict[str, Any]:
        return build_raw_round(
            memory_space_id=config.memory_space_id,
            source_system=config.target,
            source_instance_id=config.source_instance_id,
            profile_id=config.profile_id,
            session_id=session_id,
            round_id=round_id,
            started_at=_text(state.get("started_at")) or _now(),
            completed_at=_text(state.get("completed_at")) or _now(),
            events=candidate_events,
            adapter_version=config.adapter_version,
            resolution=state.get("resolution"),
            extensions={"ledgermind_context": state["delivered_context"]}
            if state.get("delivered_context")
            else None,
        )

    event_budget = max(spool.max_payload_bytes - 256_000, 1)
    candidate_events = _compact_tool_events(events, max_encoded_bytes=event_budget)
    raw_round = build(candidate_events)
    try:
        spool.enqueue_ready(raw_round["idempotency_key"], raw_round)
    except SpoolFullError as exc:
        if str(exc) != "payload byte limit exceeded":
            raise
        # A round of very many events needs more than the reserve above: leave out only
        # as much tool output as its real envelope asks for.
        compacted = candidate_events
        for _attempt in range(3):
            excess = len(_encoded_bytes(raw_round)) - spool.max_payload_bytes
            kept_size = sum(len(_encoded_bytes(event)) for event in compacted)
            if excess <= 0 or excess >= kept_size:
                break
            compacted = _compact_tool_events(events, max_encoded_bytes=kept_size - excess)
            raw_round = build(compacted)
        try:
            spool.enqueue_ready(raw_round["idempotency_key"], raw_round)
        except SpoolFullError as retry_exc:
            if str(retry_exc) != "payload byte limit exceeded":
                raise
            # Leaving out tool payloads is not enough: the messages themselves are
            # larger than the payload limit (for example a pasted log).
            # Measure the actual RawRound envelope overhead instead of the
            # flat 256_000 reserve above, and rebuild with the remaining
            # budget.  _encoded_bytes uses exactly the spool's dumps
            # parameters (ensure_ascii=False, sort_keys, compact separators),
            # so the measured size matches the spool's payload check; the
            # end-to-end tests through a real FileSpool guard that parity.
            budget = event_budget
            for _attempt in range(3):
                compacted = _compact_tool_events(events, max_encoded_bytes=1)
                compacted = _compact_message_events(compacted, max_encoded_bytes=budget)
                raw_round = build(compacted)
                encoded_size = len(_encoded_bytes(raw_round))
                if encoded_size <= spool.max_payload_bytes:
                    spool.enqueue_ready(raw_round["idempotency_key"], raw_round)
                    break
                overhead = encoded_size - sum(len(_encoded_bytes(event)) for event in compacted)
                new_budget = spool.max_payload_bytes - overhead
                if new_budget >= budget:
                    # No progress: even the minimal envelope is over the
                    # limit.  This final enqueue raises the exact spool
                    # payload-limit error the promotion loop recognises.
                    spool.enqueue_ready(raw_round["idempotency_key"], raw_round)
                    break
                budget = max(1, new_budget)
            else:
                spool.enqueue_ready(raw_round["idempotency_key"], raw_round)
    state.clear()
    return str(raw_round["idempotency_key"])


def _enqueue_finished_round(
    config: LifecycleConfig, session_id: str, state: dict[str, Any]
) -> bool:
    """Seal one completed turn even when delivery is blocked or validation fails.

    Failed transport must not combine subsequent user turns into an ever-growing
    invalid RawRound. The unmodified evidence remains in a separate durable
    capture until a validated transport envelope can be committed.
    """
    if not _has_user_message(state.get("events")):
        state.clear()
        return False
    state.setdefault("round_id", uuid4().hex)
    if capture_was_enqueued(config, session_id, state):
        # A crash after enqueue/receipt but before active-state commit must not
        # fabricate a different completed_at and conflict with the same round.
        state.clear()
        return True
    path, capture = persist_capture(config, session_id, state, _now())
    try:
        digest = _enqueue_capture_snapshot(config, session_id, capture["state"])
    except (SpoolFullError, RawRoundValidationError) as exc:
        _spool(config).note_delivery_failure(type(exc).__name__)
    else:
        if digest is None:
            raise ValueError("completed capture contains no usable round")
        record_capture_receipt(config, session_id, capture["state"], digest)
        complete_capture(path)
    # The snapshot is durable even if the transport queue is full. Never append
    # a new user's prompt to the failed completed trajectory.
    state.clear()
    return True


def _promote_completed_captures(config: LifecycleConfig) -> None:
    for path in pending_captures(config):
        try:
            capture = json.loads(path.read_text(encoding="utf-8"))
            if capture_was_enqueued(config, capture["session_id"], capture["state"]):
                complete_capture(path)
                continue
            digest = _enqueue_capture_snapshot(config, capture["session_id"], capture["state"])
            if digest is None:
                raise ValueError("completed capture contains no usable round")
            record_capture_receipt(config, capture["session_id"], capture["state"], digest)
        except SpoolFullError as exc:
            if str(exc) == "payload byte limit exceeded":
                # This capture can never fit; queue capacity is not the issue,
                # so it must not block every capture that sorts after it.
                _spool(config).note_delivery_failure(type(exc).__name__)
                continue
            break  # Free transport capacity before promoting another capture.
        except (RawRoundValidationError, ValueError, KeyError, TypeError) as exc:
            _spool(config).note_delivery_failure(type(exc).__name__)
            continue  # Retain the original evidence; no semantic fabrication.
        complete_capture(path)


def _delivery_worker(
    config: LifecycleConfig, spool: FileSpool, client: RoundSubmitter
) -> DeliveryWorker:
    return DeliveryWorker(
        spool,
        client,
        base_backoff_seconds=config.delivery_base_backoff_seconds,
        max_backoff_seconds=config.delivery_max_backoff_seconds,
    )


def _deliver_ready(
    config: LifecycleConfig, session_id: str, *, deadline: float | None = None
) -> None:
    """Best-effort delivery performed only after lifecycle state is durable.

    With a hook deadline a round starts only while a whole request timeout is left. The rounds
    that do not fit stay in the spool for the background worker or the next Stop.
    """

    spool = _spool(config)
    admit = _round_admission(config, deadline)
    try:
        # Delivery is a drain like any other: it claims from the queue under the transition
        # lock, and a busy queue is left to the drain that holds it.
        with spool.transition_lock() as acquired:
            if acquired:
                if config.model_residency_mode == "session":
                    client = _bind_timeout(_client(config), config, deadline)
                    _delivery_worker(config, spool, client).run_once(limit=10, may_start=admit)
                else:
                    with _leased_client(config, session_id, deadline=deadline) as client:
                        _delivery_worker(config, spool, client).run_once(limit=10, may_start=admit)
        if spool.stats().ready_delivery:
            spool.note_delivery_failure("delivery_pending_retry")
        else:
            spool.clear_delivery_failure()
    except (LedgerMindClientError, OSError, RuntimeError, ValueError) as exc:
        spool.note_delivery_failure(type(exc).__name__)


def drain_ready(config: LifecycleConfig, *, max_seconds: float | None = None) -> int:
    """Drain one integration's durable queue in a single detached worker.

    ``max_seconds`` overrides ``config.drain_max_seconds`` for one-off drains.
    """

    spool = _spool(config)
    spool.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    delivered = 0
    # The spool's shared transition lock. A drain that finds it busy skips its pass:
    # the drain that holds it works through the same queue.
    with spool.transition_lock() as acquired:
        if not acquired:
            return 0
        # Return deferred retryable permanent failures back to ready/ so a fixed
        # key/limit/payload is retried on the next drain instead of waiting for a
        # process restart. Migration and every claim transition below run under the
        # transition lock, so concurrent drain subprocesses (one per Stop) never touch
        # the queue at the same time. migrate_spool is TTL-aware and never returns a
        # claim that has not expired. A corrupt record is skipped, and a record that
        # cannot be claimed stays where it is for the next drain, so neither aborts
        # the drain.
        try:
            migrate_spool(spool)
        except (SpoolMigrationError, OSError):
            pass
        try:
            with _leased_client(config, f"delivery-{os.getpid()}") as client:
                worker = _delivery_worker(config, spool, client)
                limit = config.drain_max_seconds if max_seconds is None else max_seconds
                deadline = time.monotonic() + max(float(limit), 0.1)
                while time.monotonic() < deadline:
                    _promote_completed_captures(config)
                    before = spool.stats().ready_delivery
                    if not before:
                        if not pending_captures(config):
                            spool.clear_delivery_failure()
                        break
                    if not worker.run_once(limit=20):
                        break
                    after = spool.stats().ready_delivery
                    delivered += max(before - after, 0)
                    if after >= before:
                        break  # A rejected or deferred batch must not spin.
                _promote_completed_captures(config)
                if spool.stats().ready_delivery:
                    spool.note_delivery_failure("delivery_pending_retry")
        except (LedgerMindClientError, OSError, RuntimeError, ValueError) as exc:
            spool.note_delivery_failure(type(exc).__name__)
    return delivered


def _plan_required_paused(spool: FileSpool) -> bool:
    # Same window as DeliveryWorker.plan_required_paused; the bridge keeps the default.
    since = spool.plan_required_since()
    return since is not None and time.time() < since + DEFAULT_PLAN_REQUIRED_RETRY_SECONDS


def _launch_delivery_drain(config: LifecycleConfig) -> None:
    if not config.config_file or not (
        _spool(config).stats().ready_delivery or pending_captures(config)
    ):
        return
    if _plan_required_paused(_spool(config)):
        # A drain started now would exit at once: DeliveryWorker.run_once sends nothing
        # while the pause holds. The first hook after the pause starts it again.
        return
    # Installed hooks have an absolute, trusted runtime command. Avoid
    # background children from ad-hoc or test configurations.
    command = Path(config.runtime_command).expanduser()
    if not command.is_absolute() or not command.is_file():
        return
    environment = {
        key: value
        for key in (
            "HOME",
            "PATH",
            "LANG",
            "LC_ALL",
            "PYTHONPATH",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
            "USERPROFILE",
            "HOMEDRIVE",
            "HOMEPATH",
            "APPDATA",
            "LOCALAPPDATA",
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATHEXT",
            "TEMP",
            "TMP",
            "USERNAME",
            "USERDOMAIN",
        )
        if (value := os.environ.get(key)) is not None
    }
    try:
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ledgermind_integrations.cli",
                "drain",
                "--config",
                config.config_file,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
            **detached_popen_kwargs(),
        )
    except OSError:
        _spool(config).note_delivery_failure("delivery_worker_start_failed")


def format_hook_output(target: str | None, event: str, result: Mapping[str, Any]) -> str:
    """Serialize a host-neutral hook result into the target host's stdout format."""

    normalized = event.lower().replace("_", "").replace("-", "")
    raw_context = result.get("additional_context")
    context = raw_context if isinstance(raw_context, str) and raw_context else ""

    if target == "antigravity":
        if normalized == "preinvocation":
            payload: dict[str, Any] = (
                {"injectSteps": [{"systemMessage": {"systemMessage": context}}]} if context else {}
            )
        elif normalized in {"pretooluse", "stop"}:
            payload = {"decision": "allow"}
        else:
            payload = {}
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    if target == "cursor":
        if normalized == "pretooluse":
            payload = {"permission": "allow"}
        elif normalized == "beforesubmitprompt":
            payload = (
                {"continue": True, "additional_context": context} if context else {"continue": True}
            )
        elif normalized == "sessionstart":
            payload = {"additional_context": context} if context else {}
        else:
            payload = {}
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    if target == "copilot":
        if normalized == "pretooluse":
            payload = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                }
            }
        elif normalized in {"userpromptsubmitted", "userpromptsubmit"}:
            payload = (
                {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": context,
                    }
                }
                if context
                else {}
            )
        else:
            payload = {}
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    if target == "cline":
        payload = (
            {"cancel": False, "contextModification": context} if context else {"cancel": False}
        )
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    if target == "kiro":
        if normalized == "userpromptsubmit":
            return context
        return json.dumps({}, ensure_ascii=False, separators=(",", ":"))

    if target == "windsurf":
        return json.dumps({}, ensure_ascii=False, separators=(",", ":"))

    if context:
        payload = {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": context,
            }
        }
    else:
        payload = dict(result) if result else {}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def handle_hook(config: LifecycleConfig, event: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Process one normalized lifecycle event and return a host-neutral result."""

    if not config.enabled:
        return {}
    session_id = _session_id(payload)
    # The host kills a hook at its own timeout; this is the instant the hook must return by.
    deadline = _hook_deadline(config, event)
    normalized = event.lower().replace("_", "").replace("-", "")
    if normalized in {"sessionstart", "agentspawn", "taskstart"}:
        if payload.get("source") == "clear":
            advance_epoch(config, session_id)
            _forget_sent(config, session_id)
        return {}
    if normalized in {
        "postcompact",
        "precompact",
        "sessioncompacted",
        "aftercompaction",
        "sessionreset",
        "beforereset",
        "taskcancel",
    }:
        advance_epoch(config, session_id)
        if normalized in {"sessionreset", "beforereset"}:
            _forget_sent(config, session_id)
        return {}
    if normalized in {
        "userpromptsubmit",
        "userpromptsubmitted",
        "beforesubmitprompt",
        "preuserprompt",
        "preinvocation",
        "prompt",
    }:
        # Persist the prompt before starting the runtime or making a provider
        # request. Host hook timeouts must never discard the user's turn.
        skip_turn = False
        with _locked_capture_state(config, session_id, payload) as state:
            prompt = _prompt(payload)
            if (
                config.target == "antigravity"
                and normalized == "preinvocation"
                and state.get("round_id")
                and state.get("last_prompt") == prompt
            ):
                skip_turn = True
            else:
                state.setdefault("round_id", uuid4().hex)
                state.setdefault("started_at", _now())
                resolution = _safe_resolution(session_id, payload)
                state["resolution"] = resolution
                if config.target == "antigravity" and normalized == "preinvocation":
                    state["last_prompt"] = prompt
                round_id = state["round_id"]
                if prompt and payload.get("prompt_origin") == "agent":
                    # Our plugins tell when another agent or the host itself wrote it.
                    _append_heard(state, prompt)
                elif prompt:
                    _append(state, message("user", prompt))
        if skip_turn:
            return {}
        with suppress(TimeoutError):
            _mark_start(config, session_id, payload, deadline)
        if prompt:
            note_content(
                config,
                session_id,
                f"{round_id}:user:{hashlib.sha256(prompt.encode()).hexdigest()}",
                prompt,
            )
        # OpenClaw's prependContext is turn-scoped; suppressing it on later
        # turns would remove knowledge from the model rather than deduplicate.
        persistent_hook = config.target in {
            "codex",
            "claude-code",
            "opencode",
            "kilocode",
            "antigravity",
            "factory-droid",
            "copilot",
            "cline",
            "kiro",
        }
        already_visible = visible_ids(config, session_id) if persistent_hook else []
        recall_context = {
            key: value
            for key, value in resolution.items()
            if key != "schema_version" and value is not None
        }
        # Only explicit host-supplied task context. Never guess a task from
        # "continue", carry an old subject into a new task, or copy chat history.
        task_description = payload.get("task_description", payload.get("task_summary"))
        if isinstance(task_description, str) and 0 < len(task_description.strip()) <= 4000:
            recall_context["query_context"] = task_description.strip()
        try:
            if config.model_residency_mode == "session":
                client = _session_client(
                    config, session_id, _text(payload.get("turn_id")) or None, deadline=deadline
                )
                _require_budget(deadline)
                _bind_timeout(client, config, deadline)
                response = client.retrieve_context(
                    memory_space_id=config.memory_space_id,
                    query=prompt,
                    limit=config.context_limit,
                    schema_version=config.retrieval_schema_version,
                    request_time=_now(),
                    visible_value_ids=already_visible,
                    **recall_context,
                )
            else:
                with _leased_client(config, session_id, deadline=deadline) as client:
                    _require_budget(deadline)
                    _bind_timeout(client, config, deadline)
                    response = client.retrieve_context(
                        memory_space_id=config.memory_space_id,
                        query=prompt,
                        limit=config.context_limit,
                        schema_version=config.retrieval_schema_version,
                        request_time=_now(),
                        visible_value_ids=already_visible,
                        **recall_context,
                    )
            context = _format_context(response)
            try:
                _record_recall_trace(
                    config, session_id, round_id, prompt, recall_context, response, context
                )
            except OSError:
                # Optional diagnostic I/O must not suppress a valid injection.
                pass
            retrieval_id = response.get("retrieval_request_id")
            delivered_ids = response.get("delivered_value_ids")
            if context and (
                config.target == "cline"
                or (isinstance(retrieval_id, str) and isinstance(delivered_ids, list))
            ):
                with _locked_capture_state(config, session_id, payload) as state:
                    if state.get("round_id") == round_id:
                        if config.target == "cline":
                            state["pending_cline_context"] = context
                        if isinstance(retrieval_id, str) and isinstance(delivered_ids, list):
                            state["delivered_context"] = {
                                "schema_version": 1,
                                "retrieval_request_id": retrieval_id,
                                "delivered_value_ids": delivered_ids,
                            }
            if context and isinstance(retrieval_id, str) and isinstance(delivered_ids, list):
                if persistent_hook:
                    assume_hook_returned(
                        config, session_id, retrieval_id, [str(value) for value in delivered_ids]
                    )
                try:
                    report_client = _bind_timeout(_client(config), config, deadline)
                    report_event = getattr(report_client, "report_injection_event", None)
                    # Telemetry is skipped, not waited for, once the budget is spent.
                    if callable(report_event) and _budget_open(deadline):
                        report_event(
                            event_id=hashlib.sha256(
                                f"{config.target}:{config.memory_space_id}:{session_id}:{retrieval_id}".encode()
                            ).hexdigest(),
                            retrieval_request_id=retrieval_id,
                            memory_space_id=config.memory_space_id,
                            session_id=session_id,
                            stage=(
                                "hook_returned_assumed_visible"
                                if persistent_hook
                                else "hook_returned_turn_scoped"
                            ),
                            value_ids=[str(value) for value in delivered_ids],
                        )
                except LedgerMindClientError:
                    # The adapter ledger is authoritative when telemetry is offline.
                    pass
            spool = _spool(config)
            if not spool.stats().ready_delivery:
                spool.clear_delivery_failure()
        except (LedgerMindClientError, OSError, RuntimeError, ValueError) as exc:
            _spool(config).note_delivery_failure(type(exc).__name__)
            context = ""
        _launch_delivery_drain(config)
        return {"additional_context": context} if context else {}
    if normalized in {
        "pretooluse",
        "beforetoolcall",
        "preruncommand",
        "prewritecode",
        "premcptooluse",
    }:
        _refresh_session_lease(config, session_id, deadline=deadline)
        pending_context = ""
        # A session lock still busy at the budget's end skips this tool event, not the turn.
        capture = _locked_capture_state(config, session_id, payload, deadline=deadline)
        with suppress(TimeoutError), capture as state:
            state.setdefault("round_id", uuid4().hex)
            state.setdefault("started_at", _now())
            name, arguments, call_id = _tool(payload, normalized)
            _append(
                state,
                {
                    "kind": "tool_call",
                    "tool_name": name,
                    "tool_call_id": call_id or f"call-{uuid4().hex}",
                    "arguments": normalize_arguments(_sanitize_inline_binary(arguments)),
                },
            )
            note_content(
                config,
                session_id,
                f"{state['round_id']}:tool-call:{call_id or len(state.get('events', []))}",
                arguments,
            )
            if config.target == "cline":
                pending_context = _text(state.pop("pending_cline_context", ""))
        return {"additional_context": pending_context} if pending_context else {}
    if normalized in {
        "posttooluse",
        "posttoolusefailure",
        "aftertoolcall",
        "postruncommand",
        "postwritecode",
        "postmcptooluse",
    }:
        _refresh_session_lease(config, session_id, deadline=deadline)
        capture = _locked_capture_state(config, session_id, payload, deadline=deadline)
        with suppress(TimeoutError), capture as state:
            state.setdefault("round_id", uuid4().hex)
            state.setdefault("started_at", _now())
            name, raw_arguments, call_id = _tool(payload, normalized)
            value, status = _result(payload, normalized)
            arguments = normalize_arguments(_sanitize_inline_binary(raw_arguments))
            resolved_id = call_id
            if resolved_id:
                if _find_tool_call(state, resolved_id) is None:
                    if not _has_explicit_tool_name(payload, normalized):
                        logger.warning(
                            "dropping orphan tool_result without a tool name (call_id=%s)",
                            resolved_id,
                        )
                        return {}
                    _append(
                        state,
                        {
                            "kind": "tool_call",
                            "tool_name": name,
                            "tool_call_id": resolved_id,
                            "arguments": arguments,
                        },
                    )
            else:
                pending = _pending_tool_call(state, arguments)
                if pending is not None:
                    resolved_id = _text(pending.get("tool_call_id"))
                elif _has_explicit_tool_name(payload, normalized):
                    resolved_id = f"call-{uuid4().hex}"
                    _append(
                        state,
                        {
                            "kind": "tool_call",
                            "tool_name": name,
                            "tool_call_id": resolved_id,
                            "arguments": arguments,
                        },
                    )
                else:
                    logger.warning("dropping orphan tool_result without tool_call_id or tool name")
                    return {}
            _append(
                state,
                {
                    "kind": "tool_result",
                    "tool_name": name,
                    "tool_call_id": resolved_id,
                    "status": status,
                    "content": _sanitize_inline_binary(value),
                },
            )
            note_content(
                config,
                session_id,
                f"{state['round_id']}:tool-result:{resolved_id or len(state.get('events', []))}",
                value,
            )
        return {}
    if normalized == "received":
        with _locked_capture_state(config, session_id, payload) as state:
            words = _text(payload.get("text"))
            if words:
                state.setdefault("round_id", uuid4().hex)
                state.setdefault("started_at", _now())
                _append_heard(state, words)
        return {}
    if normalized in {"afteragentresponse", "assistant", "llmoutput"}:
        with _locked_capture_state(config, session_id, payload) as state:
            state.setdefault("round_id", uuid4().hex)
            state.setdefault("started_at", _now())
            answer = payload.get(
                "response",
                payload.get("assistant", payload.get("message", payload.get("text", ""))),
            )
            if _text(answer):
                # Which message is the final one is known only when the round is closed.
                _append(state, {"kind": "message", "role": "assistant", "content": answer})
                note_content(
                    config,
                    session_id,
                    f"{state['round_id']}:assistant:{hashlib.sha256(_text(answer).encode()).hexdigest()}",
                    answer,
                )
        return {}
    if normalized in {
        "stop",
        "sessionend",
        "agentend",
        "agentstop",
        "postcascaderesponse",
        "postcascaderesponsewithtranscript",
        "taskcomplete",
    }:
        turn_id = _text(payload.get("turn_id"))
        session_ends = normalized == "sessionend"
        with (
            _locked_capture_state(config, session_id, payload) as state,
            _locked_state(config, _sent_key(session_id)) as kept,
        ):
            runtime_lease_id = _text(state.get("runtime_lease_id"))
            state.pop("runtime_lease_id", None)
            state.setdefault("round_id", uuid4().hex)
            state.setdefault("started_at", _now())
            tool_info = payload.get("tool_info")
            turn_info = payload.get("turn")
            answer = (
                payload.get("last_assistant_message")
                or payload.get("response")
                or payload.get("agent_response")
                or (turn_info.get("outputText") if isinstance(turn_info, Mapping) else None)
                or (tool_info.get("response") if isinstance(tool_info, Mapping) else None)
                or ""
            )
            sent = _sent(kept)
            transcript_path_value = transcript_path_from_payload(config.target, payload)
            cut: Cut | None = None
            if session_ends or normalized in _FULL_ROUND_TRIGGERS.get(config.target, ()):
                # Only the per-target full-round trigger seals from the native
                # transcript, and the end of a session takes what is left there. Other
                # sealing events in this branch are final-only live paths and must not
                # replay the same transcript round.
                cut = round_from_native_transcript(
                    config.target,
                    transcript_path_value,
                    session_id,
                    sent,
                    answer=_text(answer),
                    turn_id=turn_id,
                    session_ends=session_ends,
                )
            if cut is not None:
                # The transcript is the source of truth: it keeps assistant/tool
                # interleaving and cannot contain a probe question that was never
                # written to it. Probe metadata must not describe this round.
                # Messages-only transcripts (antigravity/cursor/windsurf) keep
                # the live tool events captured by hooks via the merge.
                if cut.events and config.target in _MERGE_ROUND_TARGETS:
                    state["events"] = merge_antigravity_round(cut.events, state.get("events") or [])
                else:
                    state["events"] = cut.events
                state["round_id"] = uuid4().hex
                state.pop("delivered_context", None)
                left = cut.sent
            else:
                if not _text(answer):
                    answer = last_assistant_from_native_transcript(
                        config.target, transcript_path_value, session_id
                    )
                    if answer == sent.answer:
                        # The host's file ends with the answer of an earlier turn.
                        answer = ""
                events = _close_live_round(state, answer, sent.answer, session_ends=session_ends)
                left = Sent(answer=last_answer(events) or sent.answer)
                if _text(answer):
                    note_content(
                        config,
                        session_id,
                        f"{state['round_id']}:assistant:{hashlib.sha256(_text(answer).encode()).hexdigest()}",
                        answer,
                    )
            if "resolution" not in state:
                # Nobody typed a prompt: another agent or a notification began this turn.
                state["resolution"] = _safe_resolution(session_id, payload)
            enqueued = False
            if config.target in _DEDUP_SEAL_TARGETS:
                anchor = native_transcript_anchor(
                    config.target,
                    transcript_path_value,
                    session_id,
                    payload,
                    events=state.get("events") or [],
                ) or _canonical_events_hash(config.target, session_id, state.get("events") or [])
                follows = cut is not None and cut.follows
                if not follows and anchor == _read_native_seal_anchor(config, session_id):
                    logger.warning(
                        "dropping duplicate native-transcript seal for %s (anchor=%s…)",
                        config.target,
                        anchor[:32],
                    )
                    state.clear()
                else:
                    enqueued = _enqueue_finished_round(config, session_id, state)
                    if enqueued:
                        _write_native_seal_anchor(config, session_id, config.target, anchor)
            else:
                enqueued = _enqueue_finished_round(config, session_id, state)
            if enqueued:
                _keep_sent(kept, left)
            if session_ends and config.target in _FULL_ROUND_TRIGGERS:
                kept.pop("answer", None)  # the host's own file has these words
        if config.target == "codex" and turn_id:
            with _locked_state(config, session_id) as lease_state:
                # An old background Stop must not release the new turn's lease.
                if lease_state.get("runtime_lease_turn_id") == turn_id:
                    runtime_lease_id = _text(lease_state.pop("runtime_lease_id", ""))
                    lease_state.pop("runtime_lease_turn_id", None)
        # SessionEnd has a host-enforced maximum of three seconds. Its job is
        # the durable local handoff; a normal background Stop performs delivery.
        if enqueued:
            if normalized != "sessionend" and not (config.target == "codex" and config.config_file):
                _deliver_ready(config, session_id, deadline=deadline)
            _launch_delivery_drain(config)
        _release_session_lease(config, runtime_lease_id, deadline=deadline)
        return {}
    return {}


__all__ = ["drain_ready", "format_hook_output", "handle_hook"]
