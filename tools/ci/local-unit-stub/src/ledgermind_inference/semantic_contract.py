"""CI-only stub: resolution-pipeline contract constants only."""

from __future__ import annotations

RESOLUTION_PIPELINES = frozenset({"memory_write"})


def configured_resolution_pipeline(*, has_decision_profile: bool) -> str:
    """Return the fixed pipeline name; no inference or decision logic."""
    return "memory_write"


__all__ = ["RESOLUTION_PIPELINES", "configured_resolution_pipeline"]
