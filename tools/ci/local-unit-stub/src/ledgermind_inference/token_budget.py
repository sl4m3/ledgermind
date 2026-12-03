"""CI-only stub: token budget placeholders (no estimation logic)."""

from __future__ import annotations

from ._stub import Stub
from .profiles import InputBudgetExceededError, OutputBudgetExceededError

TokenBudgetEstimator = Stub
TokenBudgetEstimate = Stub

__all__ = [
    "InputBudgetExceededError",
    "OutputBudgetExceededError",
    "TokenBudgetEstimate",
    "TokenBudgetEstimator",
]
