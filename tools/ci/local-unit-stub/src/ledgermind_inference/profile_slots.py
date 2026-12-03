"""CI-only stub: profile slot placeholders (no profile resolution)."""

from __future__ import annotations

from ._stub import Stub, StubError


class ProfileSlot:
    """Minimal enum-like value object used by Local profile-slot annotations."""

    def __init__(self, value: str) -> None:
        self.value = value


ProfileResolver = Stub
MissingProfileError = StubError

__all__ = ["MissingProfileError", "ProfileResolver", "ProfileSlot"]
