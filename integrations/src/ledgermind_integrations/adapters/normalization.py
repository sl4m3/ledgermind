"""Shared tool-call normalization helpers for every adapter.

Both the lifecycle bridge and the Hermes adapter capture host tool events
whose shapes vary by host. These helpers give every capture point one
policy for ``arguments`` and ``status`` so a round is never lost because a
host sent a JSON string, a synonym status, or an error nested inside the
tool response.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

_STATUS_SYNONYMS: dict[str, str] = {
    "success": "success",
    "ok": "success",
    "completed": "success",
    "error": "error",
    "failed": "error",
    "failure": "error",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "unknown": "unknown",
}


def normalize_arguments(value: object) -> Any:
    """Return canonical tool arguments without losing host evidence.

    Mappings are copied, JSON strings are decoded, empty/missing values
    become ``{}``, and anything else is preserved as sent. A string that is
    not valid JSON is kept verbatim rather than discarded.
    """

    if isinstance(value, Mapping):
        return dict(value)
    if value is None:
        return {}
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            parsed: object = json.loads(text)
        except ValueError:
            return value
        if isinstance(parsed, Mapping):
            return dict(parsed)
        if parsed is None:
            return {}
        return parsed
    return value


def normalize_status(explicit: object = None, *, error_signal: bool = False) -> str:
    """Map a host status (or its absence) to the canonical protocol value.

    Priority: an explicit ``cancelled``/``canceled`` is the most specific
    terminal signal and always wins (never rewritten to ``error``); an
    explicit error synonym is ``error``; otherwise a strong error signal
    (failure event, ``is_error``, nonzero exit code, nested ``error``)
    beats an explicit ``success`` — observed failure evidence outweighs a
    contradictory success claim. Without any of these, an explicit
    ``success``/``unknown`` is preserved and the default is ``success``.
    """

    mapped = _STATUS_SYNONYMS.get(explicit.strip().lower()) if isinstance(explicit, str) else None
    if mapped == "cancelled":
        return "cancelled"
    if mapped == "error" or error_signal:
        return "error"
    if mapped == "success":
        return "success"
    if mapped == "unknown":
        return "unknown"
    return "success"


def text_value(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _inline_binary_marker(value: str) -> dict[str, object]:
    encoded = value.encode("utf-8")
    header = value.split(",", 1)[0]
    media_type = header[5:].split(";", 1)[0].strip().lower()
    return {
        "ledgermind_omitted": True,
        "reason": "inline_binary_payload",
        "media_type": media_type or "application/octet-stream",
        "original_bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }


def sanitize_inline_binary(value: object) -> object:
    """Remove inline binary encodings without discarding surrounding evidence."""

    if isinstance(value, str):
        if value.startswith("data:") and ";base64," in value[:256]:
            return _inline_binary_marker(value)
        return value
    if isinstance(value, list):
        return [sanitize_inline_binary(item) for item in value]
    if isinstance(value, dict):
        return {key: sanitize_inline_binary(item) for key, item in value.items()}
    return value
