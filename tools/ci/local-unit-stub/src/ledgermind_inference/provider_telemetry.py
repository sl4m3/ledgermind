"""CI-only stub: telemetry hook placeholders (no telemetry is written)."""

from __future__ import annotations

from ._stub import StubContext, stub_callable

TELEMETRY_ENV = "LEDGERMIND_PROVIDER_TELEMETRY_PATH"

operation_context = StubContext
record_task = stub_callable

__all__ = ["TELEMETRY_ENV", "operation_context", "record_task"]
