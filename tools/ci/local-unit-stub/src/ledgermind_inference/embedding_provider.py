"""CI-only stub: embedding provider names needed at import time only."""

from __future__ import annotations

import threading
from typing import Any

from ._stub import Stub, StubError


class EmbeddingVectorCache(Stub):
    """Placeholder with the lock attribute Local's cache subclass expects."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._lock = threading.RLock()


EmbeddingBatch = Stub
EmbeddingBatchRequest = Stub
EmbeddingProvider = Stub
VectorizerFactory = Stub

EmbeddingBatchTooLargeError = StubError
EmbeddingCacheSchemaError = StubError
EmbeddingDimensionMismatchError = StubError
EmbeddingError = StubError
EmbeddingModelError = StubError
EmbeddingNonFiniteError = StubError
EmbeddingRequestError = StubError
EmbeddingTextTooLargeError = StubError

__all__ = [
    "EmbeddingBatch",
    "EmbeddingBatchRequest",
    "EmbeddingBatchTooLargeError",
    "EmbeddingCacheSchemaError",
    "EmbeddingDimensionMismatchError",
    "EmbeddingError",
    "EmbeddingModelError",
    "EmbeddingNonFiniteError",
    "EmbeddingProvider",
    "EmbeddingRequestError",
    "EmbeddingTextTooLargeError",
    "EmbeddingVectorCache",
    "VectorizerFactory",
]
