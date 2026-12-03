"""CI-only stub: provider lane enum used for task-type annotations only."""

from __future__ import annotations

from enum import Enum

from ._stub import stub_callable


class TaskLane(str, Enum):
    """Minimal stand-in for the shared execution lane enum."""

    DECISION = "decision"
    GENERATION = "generation"
    EMBEDDING = "embedding"
    SERIAL = "serial"


task_lane = stub_callable

__all__ = ["TaskLane", "task_lane"]
