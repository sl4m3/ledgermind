"""CI-only stub: strict JSON schema constants and placeholder validators."""

from __future__ import annotations

from ._stub import stub_callable

STRICT_JSON_SCHEMA_MODE = "strict_json_schema"
STRICT_SCHEMA_PROFILE_VERSION = "ledgermind-strict-schema"

validate_strict_requirement = stub_callable
validate_strict_schema_profile = stub_callable
strict_requirement_for_contract = stub_callable

__all__ = [
    "STRICT_JSON_SCHEMA_MODE",
    "STRICT_SCHEMA_PROFILE_VERSION",
    "strict_requirement_for_contract",
    "validate_strict_requirement",
    "validate_strict_schema_profile",
]
