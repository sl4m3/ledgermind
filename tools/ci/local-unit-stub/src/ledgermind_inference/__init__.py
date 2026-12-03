"""CI-only import stub for `ledgermind-inference`; NOT a functional package.

See `tools/ci/local-unit-stub/README.md`.  Used only by the Windows unit-test job
where no inference wheel is published.
"""

from __future__ import annotations

from ._stub import Stub, StubError

CoreTaskExecutor = Stub
EmbeddingProvider = Stub
EmbeddingVectorCache = Stub
InferenceProfile = Stub
MissingProfileError = StubError

__all__ = [
    "CoreTaskExecutor",
    "EmbeddingProvider",
    "EmbeddingVectorCache",
    "InferenceProfile",
    "MissingProfileError",
]
