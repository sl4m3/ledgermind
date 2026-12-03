"""CI-only stub: structured JSON provider placeholders."""

from __future__ import annotations

from ._stub import Stub, stub_callable

StructuredJsonProvider = Stub
default_provider_factory = stub_callable

__all__ = ["StructuredJsonProvider", "default_provider_factory"]
