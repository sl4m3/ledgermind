"""Generation profile construction for all production generation slots."""

from __future__ import annotations

from typing import Any

from ..models import GenerationConfig
from ..provider_profiles import generation_provider_profile, reasoning_extra_body_for
from ..secret_refs import GENERATION_SECRET_REF

# Every generation slot gets the same explicit ceiling.  A slot without one
# would otherwise be materialized with a silent, much smaller limit and fail
# any larger Core request with a non-retryable output-budget error.
GENERATION_MAX_OUTPUT_TOKENS = 16_384


def build_generation_profiles(
    config: GenerationConfig,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    provider = generation_provider_profile(config.provider_profile)
    # Reasoning stays off by default for semantic roles; endpoints that require
    # mandatory reasoning (e.g. "minimal" detected during probe) preserve it.
    extra_body: dict[str, Any] = reasoning_extra_body_for(
        config.provider_profile,
        reasoning_effort=config.reasoning_effort,
    )
    if config.route:
        # Every generation task runs the memory_write pipeline, whose
        # transport accepts exactly one route with fallbacks disabled.  A
        # fallback route here makes every task fail with a configuration
        # error, so legacy ``fallback_routes`` are deliberately not applied.
        extra_body["provider"] = {
            "order": [config.route],
            "only": [config.route],
            "allow_fallbacks": False,
            "require_parameters": True,
        }
    common = {
        "endpoint": config.endpoint,
        "secret_ref": GENERATION_SECRET_REF,
        "timeout_seconds": config.timeout_seconds,
        "max_concurrency": config.max_concurrency,
        "structured_json_support": config.structured_json_support,
        "provider_kind": provider.provider_kind,
        "provider_profile": provider.profile_id,
        "extra_body": extra_body,
    }
    return (
        {
            "profile_id": "generation-operational",
            "slot": "operational",
            "model": config.model,
            "max_output_tokens": GENERATION_MAX_OUTPUT_TOKENS,
            **common,
        },
        {
            "profile_id": "generation-object-resolution",
            "slot": "object_resolution",
            "model": config.model,
            "max_output_tokens": GENERATION_MAX_OUTPUT_TOKENS,
            **common,
        },
        {
            "profile_id": "generation-background",
            "slot": "background",
            "model": config.model,
            "max_output_tokens": GENERATION_MAX_OUTPUT_TOKENS,
            **common,
        },
    )


__all__ = ["GENERATION_MAX_OUTPUT_TOKENS", "build_generation_profiles"]
