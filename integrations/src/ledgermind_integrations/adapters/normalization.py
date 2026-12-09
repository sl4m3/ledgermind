"""Shared tool-call normalization helpers for every adapter.

Both the lifecycle bridge and the Hermes adapter capture host tool events
whose shapes vary by host. These helpers give every capture point one
policy for ``arguments`` and ``status`` so a round is never lost because a
host sent a JSON string, a synonym status, or an error nested inside the
tool response.
"""

from __future__ import annotations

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
