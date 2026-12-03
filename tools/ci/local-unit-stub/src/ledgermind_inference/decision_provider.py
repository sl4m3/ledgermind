"""CI-only stub: decision provider placeholders (no decisions are made)."""

from __future__ import annotations

from ._stub import stub_callable

jev_decide = stub_callable
validate_request = stub_callable

__all__ = ["jev_decide", "validate_request"]
