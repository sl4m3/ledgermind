"""Structural Hermes event -> RawRound conversion."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from ledgermind_protocol import (
    LedgerMindResolution,
    build_resolution_extension,
    validate_raw_round,
    validate_raw_round_extensions,
    with_payload_digest,
)

from ..normalization import normalize_arguments, normalize_status

_KIND_FIELDS: dict[str, frozenset[str]] = {
    "message": frozenset({"role"}),
    "tool_call": frozenset({"tool_call_id", "tool_name", "arguments"}),
    "tool_result": frozenset({"tool_call_id", "tool_name", "arguments", "status"}),
}

logger = logging.getLogger(__name__)


def _valid_tool_call_id(value: object) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _prefilter_tool_events(
    events: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """First-wins de-duplication and orphan-result drop before normalization.

    Capture points synthesize missing calls; this central safety net only
    drops events that cannot form a valid round, and logs every drop.
    """

    kept_call_ids: set[str] = set()
    for event in events:
        if event.get("kind") != "tool_call":
            continue
        call_id = _valid_tool_call_id(event.get("tool_call_id"))
        if call_id and call_id not in kept_call_ids:
            kept_call_ids.add(call_id)
    result: list[Mapping[str, Any]] = []
    seen_call_ids: set[str] = set()
    for event in events:
        kind = event.get("kind")
        if kind == "tool_call":
            call_id = _valid_tool_call_id(event.get("tool_call_id"))
            if not call_id:
                logger.warning("dropping tool_call without a tool_call_id")
                continue
            if call_id in seen_call_ids:
                logger.warning("dropping duplicate tool_call id=%s", call_id)
                continue
            seen_call_ids.add(call_id)
        elif kind == "tool_result":
            call_id = _valid_tool_call_id(event.get("tool_call_id"))
            if call_id not in kept_call_ids:
                logger.warning(
                    "dropping orphan tool_result id=%s",
                    event.get("tool_call_id"),
                )
                continue
        result.append(event)
    return result


def _is_canonical_content_part(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    if not set(value).issubset({"type", "text", "data", "uri"}):
        return False
    part_type = value.get("type")
    if part_type == "text":
        return isinstance(value.get("text"), str)
    if part_type == "json":
        return value.get("data") is not None
    if part_type == "reference":
        return isinstance(value.get("uri"), str)
    return False


# Protocol limits for one RawRound event: each text part holds at most
# MAX_TEXT_PART_CHARS characters and an event holds at most MAX_CONTENT_PARTS
# parts.  A longer message is split instead of failing validation, which would
# otherwise leave the whole turn undeliverable forever.
MAX_TEXT_PART_CHARS = 200_000
MAX_CONTENT_PARTS = 256


def _split_text(text: str) -> list[dict[str, Any]]:
    if len(text) <= MAX_TEXT_PART_CHARS:
        return [{"type": "text", "text": text}]
    return [
        {"type": "text", "text": text[start : start + MAX_TEXT_PART_CHARS]}
        for start in range(0, len(text), MAX_TEXT_PART_CHARS)
    ]


def _bounded_parts(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    split: list[dict[str, Any]] = []
    for part in parts:
        text = part.get("text")
        if part.get("type") == "text" and isinstance(text, str):
            split.extend(_split_text(text))
        else:
            split.append(part)
    if len(split) <= MAX_CONTENT_PARTS:
        return split
    omitted = len(split) - (MAX_CONTENT_PARTS - 1)
    return [
        *split[: MAX_CONTENT_PARTS - 1],
        {
            "type": "text",
            "text": f"[LedgerMind omitted {omitted} content parts over the event limit]",
        },
    ]


def _content(value: object) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, str):
        return _bounded_parts([{"type": "text", "text": value}])
    if isinstance(value, list) and all(_is_canonical_content_part(item) for item in value):
        return _bounded_parts([dict(item) for item in value])
    return [{"type": "json", "data": value}]


def normalize_event(event: Mapping[str, Any], sequence: int, round_id: str) -> dict[str, Any]:
    event_id = str(event.get("event_id") or event.get("id") or f"{round_id}:{sequence}")
    kind = str(event.get("kind") or "message")
    if kind not in {"message", "tool_call", "tool_result"}:
        kind = "message"
    result: dict[str, Any] = {
        "event_id": event_id,
        "sequence": sequence,
        "kind": kind,
        "content": _content(event.get("content", event.get("api_content"))),
        "final": bool(event.get("final", False)),
    }
    allowed = _KIND_FIELDS[kind]
    for key in ("role", "tool_call_id", "tool_name", "arguments", "status"):
        if key in allowed and key in event and event[key] is not None:
            result[key] = event[key]
    if "arguments" in result:
        result["arguments"] = normalize_arguments(result["arguments"])
    if "status" in result:
        result["status"] = normalize_status(result["status"])
    if kind == "tool_call" and "arguments" not in result:
        result["arguments"] = {}
    if kind == "tool_result" and "status" not in result:
        result["status"] = "unknown"
    return result


def build_raw_round(
    *,
    memory_space_id: str,
    source_system: str,
    source_instance_id: str,
    profile_id: str,
    session_id: str,
    round_id: str,
    started_at: str,
    completed_at: str,
    events: Sequence[Mapping[str, Any]],
    adapter_version: str = "hermes-python/0.1.0",
    source_schema_version: int = 1,
    extensions: Mapping[str, Any] | None = None,
    source_extensions: Mapping[str, Any] | None = None,
    resolution: Mapping[str, Any] | LedgerMindResolution | None = None,
    resolution_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    events = _prefilter_tool_events(events)
    normalized = [normalize_event(event, index, round_id) for index, event in enumerate(events)]
    event_ids = [event["event_id"] for event in normalized]
    top_level_extensions = dict(extensions) if extensions is not None else None
    canonical_source_extensions = dict(source_extensions or {})
    if resolution is not None and resolution_context is not None:
        raise ValueError("resolution and resolution_context were supplied together")
    if resolution is None:
        resolution = resolution_context
    if top_level_extensions is not None and "ledgermind_resolution" in top_level_extensions:
        if "ledgermind_resolution" in canonical_source_extensions or resolution is not None:
            raise ValueError("ledgermind_resolution was supplied more than once")
        canonical_source_extensions["ledgermind_resolution"] = top_level_extensions.pop(
            "ledgermind_resolution"
        )
    if resolution is not None:
        if "ledgermind_resolution" in canonical_source_extensions:
            raise ValueError("ledgermind_resolution was supplied more than once")
        resolution_values = (
            resolution.model_dump(mode="json")
            if isinstance(resolution, LedgerMindResolution)
            else dict(resolution)
        )
        resolution_payload = build_resolution_extension(
            session_id,
            metadata=resolution_values,
        )
        canonical_source_extensions["ledgermind_resolution"] = resolution_payload
    if source_system == "hermes" and "ledgermind_resolution" not in canonical_source_extensions:
        canonical_source_extensions["ledgermind_resolution"] = build_resolution_extension(
            session_id
        )

    source: dict[str, Any] = {
        "system": source_system,
        "instance_id": source_instance_id,
        "profile_id": profile_id,
        "session_id": session_id,
        "round_id": round_id,
        "first_event_id": event_ids[0],
        "final_event_id": event_ids[-1],
        "event_ids": event_ids,
        "source_schema_version": source_schema_version,
        "adapter_version": adapter_version,
    }
    if canonical_source_extensions:
        source["extensions"] = canonical_source_extensions
    payload = {
        "schema_version": 2,
        "idempotency_key": "sha256:" + "0" * 64,
        "memory_space_id": memory_space_id,
        "source": source,
        "round": {
            "started_at": started_at,
            "completed_at": completed_at,
            "events": normalized,
        },
    }
    if top_level_extensions:
        payload["extensions"] = top_level_extensions
    result = with_payload_digest(payload)
    result["idempotency_key"] = result["payload_digest"]
    if top_level_extensions is not None:
        validate_raw_round_extensions(result["extensions"])
    validate_raw_round(result)
    return result
