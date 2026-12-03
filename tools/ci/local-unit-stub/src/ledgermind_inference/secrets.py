"""CI-only stub: secret store names (no secret storage is provided)."""

from __future__ import annotations

from ._stub import Stub, StubError

SecretNotFoundError = StubError
SecretStoreFormatError = StubError
SecretStore = Stub

__all__ = ["SecretNotFoundError", "SecretStore", "SecretStoreFormatError"]
