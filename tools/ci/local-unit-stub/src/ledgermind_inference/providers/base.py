"""CI-only stub: base provider names for Local's compatibility re-export."""

from __future__ import annotations

from .._stub import StubError, stub_callable
from . import (
    ChatMessage,
    GenerationTransport,
    InferenceProvider,
    ModelRequest,
    ModelResponse,
    ProviderAuthenticationError,
    ProviderConfigurationError,
    ProviderDegenerateOutputError,
    ProviderError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderTransportError,
    TransientProviderError,
    normalize_error,
    normalize_usage,
)

ProviderCancelledError = StubError
ProviderExecutorError = StubError
ProviderLengthTruncationError = StubError
messages_as_dicts = stub_callable

__all__ = [
    "ChatMessage",
    "GenerationTransport",
    "InferenceProvider",
    "ModelRequest",
    "ModelResponse",
    "ProviderAuthenticationError",
    "ProviderCancelledError",
    "ProviderConfigurationError",
    "ProviderDegenerateOutputError",
    "ProviderError",
    "ProviderExecutorError",
    "ProviderLengthTruncationError",
    "ProviderResponseError",
    "ProviderTimeoutError",
    "ProviderTransportError",
    "TransientProviderError",
    "messages_as_dicts",
    "normalize_error",
    "normalize_usage",
]
