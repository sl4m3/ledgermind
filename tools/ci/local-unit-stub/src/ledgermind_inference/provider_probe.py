"""CI-only stub: provider probe placeholders (no provider calls)."""

from __future__ import annotations

from ._stub import Stub

ProviderProbe = Stub
ProviderProbeResult = Stub
ProbeCapabilityStore = Stub
PROBE_MODE_ORDER: tuple[str, ...] = ()

__all__ = [
    "PROBE_MODE_ORDER",
    "ProbeCapabilityStore",
    "ProviderProbe",
    "ProviderProbeResult",
]
