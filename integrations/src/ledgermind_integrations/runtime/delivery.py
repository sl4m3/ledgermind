"""Retry worker that sends only validated RawRound request envelopes."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from .client import (
    LedgerMindPermanentError,
    LedgerMindPlanRequiredError,
    LedgerMindResponseError,
    round_acceptance_confirmed,
)
from .defaults import (
    DEFAULT_DELIVERY_BASE_BACKOFF_SECONDS,
    DEFAULT_DELIVERY_MAX_BACKOFF_SECONDS,
    DEFAULT_PLAN_REQUIRED_RETRY_SECONDS,
)
from .spool import FileSpool


class RoundSubmitter(Protocol):
    def submit_round(self, payload: Mapping[str, Any]) -> dict[str, Any]: ...


class DeliveryWorker:
    def __init__(
        self,
        spool: FileSpool,
        client: RoundSubmitter,
        *,
        max_attempts: int | None = None,
        base_backoff_seconds: float = DEFAULT_DELIVERY_BASE_BACKOFF_SECONDS,
        max_backoff_seconds: float = DEFAULT_DELIVERY_MAX_BACKOFF_SECONDS,
        plan_required_retry_seconds: float = DEFAULT_PLAN_REQUIRED_RETRY_SECONDS,
    ) -> None:
        self.spool = spool
        self.client = client
        self.max_attempts = None if max_attempts is None else max(int(max_attempts), 1)
        self.base_backoff_seconds = max(float(base_backoff_seconds), 0.01)
        self.max_backoff_seconds = max(float(max_backoff_seconds), self.base_backoff_seconds)
        # Never shorter than the default: an account without a package must not be
        # sent the queue again any sooner.
        self.plan_required_retry_seconds = max(
            float(plan_required_retry_seconds), DEFAULT_PLAN_REQUIRED_RETRY_SECONDS
        )

    def run_once(self, limit: int = 10, *, may_start: Callable[[], bool] | None = None) -> bool:
        if self.plan_required_paused():
            # Sending anything now would only repeat the 402: the rounds stay queued.
            return False
        processed = False
        items = self.spool.pop_ready(limit)
        for position, (item_name, envelope) in enumerate(items):
            if may_start is not None and not may_start():
                # The caller's budget cannot cover another request: hand the claims back.
                for rest_name, rest_envelope in items[position:]:
                    self.spool.retry(rest_name, rest_envelope)
                break
            processed = True
            if not self._process(item_name, envelope):
                # The first 402 ends the pass. Claims that were not sent yet go back to
                # ready/ unchanged, so the rest of the batch does not hit the server.
                for rest_name, rest_envelope in items[position + 1 :]:
                    self.spool.retry(rest_name, rest_envelope)
                break
        return processed

    def plan_required_paused(self) -> bool:
        """True while a plan_required refusal holds all delivery back (see run_once)."""
        since = self.spool.plan_required_since()
        return since is not None and time.time() < since + self.plan_required_retry_seconds

    def _process(self, item_name: str, envelope: Mapping[str, Any]) -> bool:
        """Send one claimed round. Return False when the pass must stop (HTTP 402)."""
        request = envelope.get("request")
        if not isinstance(request, Mapping):
            # A malformed request envelope will never be accepted by the server.
            # Quarantine it (retryable) instead of retrying forever.
            self.spool.fail(item_name, "invalid_request_envelope", retryable=True)
            return True
        delivery = dict(envelope.get("delivery", {}))
        attempts = int(delivery.get("attempts", 0)) + 1
        delivery["attempts"] = attempts
        mutable = {"request": dict(request), "delivery": delivery}
        if self.max_attempts is not None and attempts > self.max_attempts:
            # Only callers that explicitly set a ceiling use this branch; the
            # production delivery paths keep max_attempts=None and retry forever.
            self.spool.fail(item_name, "max_attempts_exceeded")
            return True
        try:
            response = self.client.submit_round(request)
            if not round_acceptance_confirmed(response):
                # The server answered but did not confirm durable acceptance:
                # treat as transient and keep retrying until it confirms.
                raise LedgerMindResponseError("round acceptance was not confirmed")
        except LedgerMindPlanRequiredError as exc:
            # No Cloud Flex package: the same round is accepted once one is bought, so
            # this is not a failure of the round. The attempt is not counted, nothing is
            # quarantined, and the round is parked with its original attempt count.
            held = dict(envelope.get("delivery", {}))
            held["last_error_type"] = type(exc).__name__
            held["next_attempt_at"] = time.time() + self.plan_required_retry_seconds
            self.spool.note_plan_required()
            self.spool.retry(item_name, {"request": dict(request), "delivery": held})
            return False
        except LedgerMindPermanentError as exc:
            # Non-core failure (4xx, invalid payload): quarantine immediately so it
            # does not block the queue. retryable keeps it recoverable after the
            # client (key/limit/payload) is fixed, but the promotion back to
            # ready/ is bounded: migration reads this attempt count as a ceiling.
            self.spool.fail(
                item_name,
                exc.reason or type(exc).__name__,
                retryable=True,
                delivery_patch={"attempts": attempts},
            )
            return True
        except Exception as exc:  # noqa: BLE001 - keep transient/core deliveries queued
            # Server/network/transient failures: retry without a ceiling until the
            # server confirms acceptance (200/202).
            delivery["last_error_type"] = type(exc).__name__
            delay = min(self.max_backoff_seconds, self.base_backoff_seconds * (2 ** min(attempts - 1, 16)))
            delivery["next_attempt_at"] = time.time() + delay
            self.spool.retry(item_name, mutable)
            return True
        else:
            self.spool.complete(item_name)
            self.spool.clear_plan_required()
            return True
