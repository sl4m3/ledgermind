"""CI-only stub: inference profile placeholders (no profile validation)."""

from __future__ import annotations

from ._stub import Stub, StubError, stub_callable


class InferenceProfile(Stub):
    """Accepts profile kwargs and exposes the attributes Local reads."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.enabled = kwargs.get("enabled", True)
        self.profile_id = kwargs.get("profile_id", "")


ProviderKind = str
StructuredOutputMode = str
StructuredOutputPreference = str
TokenParameter = str
ProbeStatus = Stub
ProviderCapabilities = Stub

EMBEDDING_PROFILE_DIGEST_ALGORITHM = "ci-stub"
EMBEDDING_PROFILE_DIGEST_SCHEMA_VERSION = "ci-stub"
GENERATION_PROFILE_DIGEST_ALGORITHM = "ci-stub"
GENERATION_PROFILE_DIGEST_SCHEMA_VERSION = "ci-stub"
DEFAULT_GENERATION_MAX_INPUT_TOKENS = 32768

EmbeddingProfileIdentity = Stub
EmbeddingProfileReadiness = Stub
InputBudgetExceededError = StubError
OutputBudgetExceededError = StubError
PROBE_MODE_ORDER: tuple[str, ...] = ()

embedding_profile_fingerprint = stub_callable
generation_profile_fingerprint = stub_callable

__all__ = [
    "DEFAULT_GENERATION_MAX_INPUT_TOKENS",
    "EMBEDDING_PROFILE_DIGEST_ALGORITHM",
    "EMBEDDING_PROFILE_DIGEST_SCHEMA_VERSION",
    "GENERATION_PROFILE_DIGEST_ALGORITHM",
    "GENERATION_PROFILE_DIGEST_SCHEMA_VERSION",
    "PROBE_MODE_ORDER",
    "EmbeddingProfileIdentity",
    "EmbeddingProfileReadiness",
    "InferenceProfile",
    "InputBudgetExceededError",
    "OutputBudgetExceededError",
    "ProbeStatus",
    "ProviderCapabilities",
    "ProviderKind",
    "StructuredOutputMode",
    "StructuredOutputPreference",
    "TokenParameter",
    "embedding_profile_fingerprint",
    "generation_profile_fingerprint",
]
