"""CI-only stub: provider protocol placeholders (no provider implementations)."""

from __future__ import annotations

from .._stub import Stub, StubError, stub_callable

ChatMessage = Stub
GenerationTransport = Stub
GoogleGenerationTransport = Stub
InferenceProvider = Stub
ModelRequest = Stub
ModelResponse = Stub
OpenAICompatibleProvider = Stub

ProviderAuthenticationError = StubError
ProviderConfigurationError = StubError
ProviderDegenerateOutputError = StubError
ProviderError = StubError
ProviderResponseError = StubError
ProviderTimeoutError = StubError
ProviderTransportError = StubError
TransientProviderError = StubError

normalize_error = stub_callable
normalize_usage = stub_callable

__all__ = [
    "ChatMessage",
    "GenerationTransport",
    "GoogleGenerationTransport",
    "InferenceProvider",
    "ModelRequest",
    "ModelResponse",
    "OpenAICompatibleProvider",
    "ProviderAuthenticationError",
    "ProviderConfigurationError",
    "ProviderDegenerateOutputError",
    "ProviderError",
    "ProviderResponseError",
    "ProviderTimeoutError",
    "ProviderTransportError",
    "TransientProviderError",
    "normalize_error",
    "normalize_usage",
]
