"""Shared numeric defaults for integrations that are overridable via config."""

from __future__ import annotations

DEFAULT_VISIBILITY_MAX_AGE_TOKENS = 200_000
DEFAULT_VISIBILITY_MAX_ENTRIES = 4_096
DEFAULT_DELIVERY_BASE_BACKOFF_SECONDS = 0.25
DEFAULT_DELIVERY_MAX_BACKOFF_SECONDS = 30.0
DEFAULT_DRAIN_MAX_SECONDS = 120.0
# An account without a Cloud Flex package gets HTTP 402 for every round until the
# package is bought. Delivery waits this long before the next attempt, and never
# less: a shorter pause would resend the queue to an account that cannot accept it.
DEFAULT_PLAN_REQUIRED_RETRY_SECONDS = 900.0
DEFAULT_PENDING_CAPTURE_MAX_ATTEMPTS = 3
DEFAULT_PENDING_CAPTURE_BACKOFF_SECONDS: tuple[float, ...] = (1.0, 3.0, 10.0, 30.0, 120.0)

__all__ = [
    "DEFAULT_DELIVERY_BASE_BACKOFF_SECONDS",
    "DEFAULT_DELIVERY_MAX_BACKOFF_SECONDS",
    "DEFAULT_DRAIN_MAX_SECONDS",
    "DEFAULT_PENDING_CAPTURE_BACKOFF_SECONDS",
    "DEFAULT_PENDING_CAPTURE_MAX_ATTEMPTS",
    "DEFAULT_PLAN_REQUIRED_RETRY_SECONDS",
    "DEFAULT_VISIBILITY_MAX_AGE_TOKENS",
    "DEFAULT_VISIBILITY_MAX_ENTRIES",
]
