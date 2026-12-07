from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest

from ledgermind_integrations.runtime.client import (
    LedgerMindConflictError,
    LedgerMindNetworkError,
    LedgerMindPermanentError,
    LedgerMindPlanRequiredError,
)
from ledgermind_integrations.runtime.defaults import DEFAULT_PLAN_REQUIRED_RETRY_SECONDS
from ledgermind_integrations.runtime.delivery import DeliveryWorker, RoundSubmitter
from ledgermind_integrations.runtime.spool import READ_FAILURE_MIN_INTERVAL_SECONDS, FileSpool
from ledgermind_integrations.runtime.spool_migration import migrate_spool


class FakeClient:
    def __init__(self) -> None:
        self.payloads: list[dict[str, object]] = []

    def submit_round(self, payload: dict[str, object]) -> dict[str, object]:
        self.payloads.append(payload)
        return {"status": "accepted"}


def test_delivery_sends_only_request_and_completes(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    payload = {
        "schema_version": 2,
        "memory_space_id": "workspace",
        "source": {},
        "round": {},
        "payload_digest": "sha256:" + "a" * 64,
        "idempotency_key": "sha256:" + "a" * 64,
    }
    spool.enqueue_ready(payload["idempotency_key"], payload)
    client = FakeClient()
    worker = DeliveryWorker(spool, client)

    assert worker.run_once() is True
    assert client.payloads == [payload]
    assert spool.stats().ready_delivery == 0


def test_spool_file_names_are_windows_safe(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    key = "sha256:" + "b" * 64
    path = spool.enqueue_ready(key, {"idempotency_key": key})

    # ':' is an NTFS alternate-data-stream separator, so the durable file
    # cannot use the raw idempotency key on Windows.
    assert ":" not in path.name
    assert path.is_file()


def test_committed_local_receipt_completes_delivery_without_repeating(tmp_path):
    class QueuedClient:
        def submit_round(self, _payload):
            return {"schema_version": 2, "raw_round_id": "stored-1", "status": "queued_for_core"}

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("capture", {"idempotency_key": "capture"})
    worker = DeliveryWorker(spool, QueuedClient())
    assert worker.run_once()
    assert spool.stats().ready_delivery == 0
    assert not worker.run_once()


def test_delivery_failure_metadata_does_not_include_exception_payload(tmp_path: Path) -> None:
    class FailingClient:
        def submit_round(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
            raise RuntimeError("payload=TOP_SECRET")

    spool = FileSpool(tmp_path / "spool")
    payload = {
        "schema_version": 2,
        "memory_space_id": "workspace",
        "source": {},
        "round": {},
        "payload_digest": "sha256:" + "b" * 64,
        "idempotency_key": "sha256:" + "b" * 64,
    }
    spool.enqueue_ready(payload["idempotency_key"], payload)

    DeliveryWorker(spool, cast(RoundSubmitter, FailingClient())).run_once()

    queued = next(spool.ready_dir.glob("*.json"))
    failed_text = queued.read_text(encoding="utf-8")
    assert "TOP_SECRET" not in failed_text
    assert json.loads(failed_text)["delivery"]["attempts"] == 1
    assert json.loads(failed_text)["delivery"]["last_error_type"] == "RuntimeError"


def test_unconfirmed_round_stays_queued_and_new_round_is_added(tmp_path: Path) -> None:
    class UnconfirmedClient:
        def submit_round(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
            return {}

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    DeliveryWorker(spool, UnconfirmedClient()).run_once()
    spool.enqueue_ready("second", {"idempotency_key": "second"})
    assert sorted(path.name for path in spool.ready_dir.glob("*.json")) == [
        "first.json",
        "second.json",
    ]
    assert spool.stats().failed == 0


def test_transient_failures_do_not_exhaust_delivery_queue(tmp_path: Path) -> None:
    class FailingClient:
        def submit_round(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
            raise ConnectionError("offline")

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    worker = DeliveryWorker(spool, FailingClient())
    for _ in range(10):
        queued = spool.ready_dir / "first.json"
        data = json.loads(queued.read_text(encoding="utf-8"))
        data["delivery"]["next_attempt_at"] = 0
        spool.retry("first.json", data)
        worker.run_once()
    assert spool.stats().ready_delivery == 1
    assert spool.stats().failed == 0
    assert json.loads(queued.read_text(encoding="utf-8"))["delivery"]["attempts"] == 10


def test_server_5xx_retries_forever_until_confirmed(tmp_path: Path) -> None:
    """Transient core (5xx) retries without a ceiling; the round never quarantines."""

    class DownCoreClient:
        def submit_round(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
            raise LedgerMindNetworkError("server returned 503")

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    worker = DeliveryWorker(spool, DownCoreClient())
    for _ in range(10):
        queued = spool.ready_dir / "first.json"
        data = json.loads(queued.read_text(encoding="utf-8"))
        data["delivery"]["next_attempt_at"] = 0
        spool.retry("first.json", data)
        worker.run_once()
    assert spool.stats().ready_delivery == 1
    assert spool.stats().failed == 0
    assert json.loads(queued.read_text(encoding="utf-8"))["delivery"]["attempts"] == 10


def test_permanent_4xx_failure_is_quarantined_retryable(tmp_path: Path) -> None:
    class DeniedClient:
        def submit_round(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
            raise LedgerMindPermanentError("server returned 413", status=413, reason="http_413")

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    worker = DeliveryWorker(spool, cast(RoundSubmitter, DeniedClient()))

    assert worker.run_once() is True
    assert spool.stats().ready_delivery == 0
    assert spool.stats().inflight == 0
    assert spool.stats().failed == 1
    failed = json.loads(next(spool.failed_dir.glob("*.json")).read_text(encoding="utf-8"))
    assert failed["delivery"]["failure_reason"] == "http_413"
    assert failed["delivery"]["retryable"] is True
    assert failed["delivery"]["attempts"] == 1


def test_conflict_is_permanent_with_source_round_reason(tmp_path: Path) -> None:
    class ConflictClient:
        def submit_round(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
            raise LedgerMindConflictError()

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    DeliveryWorker(spool, cast(RoundSubmitter, ConflictClient())).run_once()

    assert spool.stats().failed == 1
    failed = json.loads(next(spool.failed_dir.glob("*.json")).read_text(encoding="utf-8"))
    assert failed["delivery"]["failure_reason"] == "source_round_conflict"
    assert failed["delivery"]["retryable"] is True


def test_invalid_request_envelope_is_quarantined_retryable(tmp_path: Path) -> None:
    # A malformed envelope (no "request" mapping) is quarantined retryable rather
    # than retried forever. enqueue_ready always wraps a valid request, so build
    # the malformed envelope directly through the worker entry point.
    spool = FileSpool(tmp_path / "spool")
    worker = DeliveryWorker(spool, FakeClient())
    worker._process("first.json", {"delivery": {"attempts": 0}})

    assert spool.stats().failed == 1
    failed = json.loads(next(spool.failed_dir.glob("*.json")).read_text(encoding="utf-8"))
    assert failed["delivery"]["failure_reason"] == "invalid_request_envelope"
    assert failed["delivery"]["retryable"] is True


def test_core_503_then_202_delivers_without_quarantine(tmp_path: Path) -> None:
    """A server 503 must retry until it accepts (202); no ceiling, no failed/."""

    class FlakyCoreClient:
        def __init__(self) -> None:
            self.calls = 0

        def submit_round(self, payload: dict[str, object]) -> dict[str, object]:
            self.calls += 1
            if self.calls < 3:
                raise LedgerMindNetworkError("server returned 503")
            return {"status": "accepted", "round_id": "round-1"}

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    client = FlakyCoreClient()
    worker = DeliveryWorker(spool, client)

    for _ in range(3):
        queued = spool.ready_dir / "first.json"
        data = json.loads(queued.read_text(encoding="utf-8"))
        data["delivery"]["next_attempt_at"] = 0
        spool.retry("first.json", data)
        worker.run_once()

    assert spool.stats().ready_delivery == 0
    assert spool.stats().inflight == 0
    assert spool.stats().failed == 0
    assert client.calls == 3


def test_unconfirmed_then_accepted_is_transient_without_quarantine(tmp_path: Path) -> None:
    """An unconfirmed ack is server-side/transient: keep retrying until confirmed."""

    class UnconfirmedOnceClient:
        def __init__(self) -> None:
            self.calls = 0

        def submit_round(self, payload: dict[str, object]) -> dict[str, object]:
            self.calls += 1
            if self.calls == 1:
                return {}
            return {"status": "accepted", "round_id": "round-1"}

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    client = UnconfirmedOnceClient()
    worker = DeliveryWorker(spool, client)

    worker.run_once()  # unconfirmed -> stays queued
    assert spool.stats().ready_delivery == 1
    assert spool.stats().failed == 0
    queued = spool.ready_dir / "first.json"
    data = json.loads(queued.read_text(encoding="utf-8"))
    data["delivery"]["next_attempt_at"] = 0
    spool.retry("first.json", data)
    worker.run_once()  # accepted -> completed

    assert spool.stats().ready_delivery == 0
    assert spool.stats().failed == 0
    assert client.calls == 2


def test_retry_remains_possible_when_queue_reaches_byte_limit(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    spool.max_bytes = (spool.ready_dir / "first.json").stat().st_size
    item_name, envelope = spool.pop_ready()[0]
    envelope["delivery"]["attempts"] = 1
    envelope["delivery"]["next_attempt_at"] = 123.0
    spool.retry(item_name, envelope)
    assert spool.stats().ready_delivery == 1
    assert spool.stats().inflight == 0


def test_backoff_on_old_round_does_not_block_new_round(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("a-old", {"idempotency_key": "old"})
    name, envelope = spool.pop_ready(limit=1)[0]
    envelope["delivery"]["next_attempt_at"] = 10**12
    spool.retry(name, envelope)
    spool.enqueue_ready("z-new", {"idempotency_key": "new"})
    claimed = spool.pop_ready(limit=1)
    assert [item[1]["request"]["idempotency_key"] for item in claimed] == ["new"]


def test_spool_delivery_status_is_content_free_and_clearable(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")

    spool.note_delivery_failure("RuntimeError: payload=TOP_SECRET")

    payload = json.loads(spool.delivery_status_path.read_text(encoding="utf-8"))
    assert payload["status"] == "pending"
    assert payload["reason"] == "RuntimeError"
    assert "TOP_SECRET" not in spool.delivery_status_path.read_text(encoding="utf-8")
    # Windows does not reflect POSIX permission bits.
    if os.name != "nt":
        assert stat.S_IMODE(spool.delivery_status_path.stat().st_mode) == 0o600
    spool.clear_delivery_failure()
    assert not spool.delivery_status_path.exists()


def test_full_spool_can_still_record_failure_diagnostic(tmp_path):
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("capture", {"idempotency_key": "capture"})
    spool.max_bytes = 1
    spool.note_delivery_failure("SpoolFullError")
    assert json.loads(spool.delivery_status_path.read_text())["reason"] == "SpoolFullError"


def test_worker_defaults_come_from_runtime_defaults(tmp_path: Path) -> None:
    from ledgermind_integrations.runtime.defaults import (
        DEFAULT_DELIVERY_BASE_BACKOFF_SECONDS,
        DEFAULT_DELIVERY_MAX_BACKOFF_SECONDS,
    )

    worker = DeliveryWorker(FileSpool(tmp_path / "spool"), FakeClient())
    assert worker.base_backoff_seconds == DEFAULT_DELIVERY_BASE_BACKOFF_SECONDS
    assert worker.max_backoff_seconds == DEFAULT_DELIVERY_MAX_BACKOFF_SECONDS


class UnpaidClient:
    """Every round is refused with HTTP 402 until a Cloud Flex package is bought."""

    def __init__(self) -> None:
        self.calls = 0

    def submit_round(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
        self.calls += 1
        raise LedgerMindPlanRequiredError(
            "server returned 402: plan_required", code="plan_required"
        )


class _Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Start from the real clock: file mtimes are real, and a claim counts as expired
        # only when the clock is past both its claimed_at and its mtime by the TTL.
        self.now = time.time()
        monkeypatch.setattr(time, "time", lambda: self.now)

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _fail_reads_of(monkeypatch: pytest.MonkeyPatch, name: str, error: Exception) -> dict[str, int]:
    """Make reads of one spool record raise ``error`` while the returned budget lasts."""
    budget = {"left": 0}
    real_read_text = Path.read_text

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == name and budget["left"] > 0:
            budget["left"] -= 1
            raise error
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    return budget


def test_plan_required_keeps_round_queued_without_counting_an_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    client = UnpaidClient()

    assert DeliveryWorker(spool, client, max_attempts=1).run_once() is True
    assert client.calls == 1
    assert spool.stats().ready_delivery == 1
    assert spool.stats().inflight == 0
    assert spool.stats().failed == 0
    queued = json.loads((spool.ready_dir / "first.json").read_text(encoding="utf-8"))
    assert queued["delivery"]["attempts"] == 0
    assert "failed_at" not in queued["delivery"]
    assert queued["delivery"]["last_error_type"] == "LedgerMindPlanRequiredError"
    assert queued["delivery"]["next_attempt_at"] == pytest.approx(
        clock.now + DEFAULT_PLAN_REQUIRED_RETRY_SECONDS
    )


def test_plan_required_pauses_all_delivery_for_the_retry_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    spool.enqueue_ready("second", {"idempotency_key": "second"})
    client = UnpaidClient()
    worker = DeliveryWorker(spool, client)
    worker.run_once()
    assert client.calls == 1

    clock.advance(DEFAULT_PLAN_REQUIRED_RETRY_SECONDS - 1)
    assert worker.run_once() is False
    assert client.calls == 1
    assert spool.stats().ready_delivery == 2
    assert spool.stats().inflight == 0

    clock.advance(1)
    worker.run_once()
    assert client.calls == 2


def test_plan_required_stops_the_pass_and_releases_the_rest_of_the_batch(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    for key in ("a", "b", "c"):
        spool.enqueue_ready(key, {"idempotency_key": key})
    client = UnpaidClient()

    assert DeliveryWorker(spool, client).run_once(limit=10) is True
    assert client.calls == 1
    assert spool.stats().ready_delivery == 3
    assert spool.stats().inflight == 0
    for key in ("a", "b", "c"):
        queued = json.loads((spool.ready_dir / f"{key}.json").read_text(encoding="utf-8"))
        assert queued["delivery"]["attempts"] == 0
    # Only the refused round is parked; the released ones keep their due time.
    for key in ("b", "c"):
        queued = json.loads((spool.ready_dir / f"{key}.json").read_text(encoding="utf-8"))
        assert queued["delivery"]["next_attempt_at"] == 0.0


def test_round_parked_by_402_returns_to_ready_without_claim_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The parked round outlives the claim TTL (900 s pause, 300 s TTL). A claim left in
    # ready/ would look expired to a concurrent reclaim, so the claim fields must be gone.
    clock = _Clock(monkeypatch)
    spool = FileSpool(tmp_path / "spool")
    for key in ("first", "second"):
        spool.enqueue_ready(key, {"idempotency_key": key})
    DeliveryWorker(spool, UnpaidClient()).run_once()

    for key in ("first", "second"):
        queued = json.loads((spool.ready_dir / f"{key}.json").read_text(encoding="utf-8"))
        assert "claimed_at" not in queued["delivery"]
        assert "worker_id" not in queued["delivery"]

    clock.advance(DEFAULT_PLAN_REQUIRED_RETRY_SECONDS)
    accepted = FakeClient()
    assert DeliveryWorker(spool, accepted).run_once() is True
    assert len(accepted.payloads) == 2
    assert spool.stats().ready_delivery == 0


def test_transient_failure_returns_round_to_ready_without_claim_fields(tmp_path: Path) -> None:
    class DownClient:
        def submit_round(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
            raise ConnectionError("offline")

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    DeliveryWorker(spool, DownClient()).run_once()

    queued = json.loads((spool.ready_dir / "first.json").read_text(encoding="utf-8"))
    assert queued["delivery"]["attempts"] == 1
    assert "claimed_at" not in queued["delivery"]
    assert "worker_id" not in queued["delivery"]


def test_plan_required_round_is_never_quarantined_by_ceilings_or_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool = FileSpool(
        tmp_path / "spool",
        retryable_failed_max_attempts=1,
        retryable_failed_max_age_seconds=86_400,
    )
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    client = UnpaidClient()
    worker = DeliveryWorker(spool, client, max_attempts=1)

    # Each pass comes after the 5-attempt ceiling and well past the 86 400 s max age.
    for _ in range(7):
        clock.advance(86_401)
        migrate_spool(spool)
        worker.run_once()

    assert client.calls == 7
    assert spool.stats().ready_delivery == 1
    assert spool.stats().failed == 0
    queued = json.loads((spool.ready_dir / "first.json").read_text(encoding="utf-8"))
    assert queued["delivery"]["attempts"] == 0


def test_successful_delivery_after_purchase_lifts_the_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    DeliveryWorker(spool, UnpaidClient()).run_once()
    assert spool.plan_required_since() is not None

    clock.advance(DEFAULT_PLAN_REQUIRED_RETRY_SECONDS)
    accepted = FakeClient()
    assert DeliveryWorker(spool, accepted).run_once() is True
    assert accepted.payloads == [{"idempotency_key": "first"}]
    assert spool.stats().ready_delivery == 0
    assert spool.plan_required_since() is None
    assert not spool.plan_required_path.exists()


CLOUD_FINAL_ROUND_STATUSES = ("completed", "failed", "partial", "skipped", "no_semantic_candidates")


@pytest.mark.parametrize("status", CLOUD_FINAL_ROUND_STATUSES)
def test_cloud_final_status_completes_delivery_without_retry(tmp_path: Path, status: str) -> None:
    """A 202 with the round id and a final Core status is delivered: no retry, no queue."""

    class FinalCloudClient:
        def __init__(self) -> None:
            self.calls = 0

        def submit_round(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
            self.calls += 1
            return {"round_id": "round-1", "status": status, "duplicate": False}

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    client = FinalCloudClient()

    assert DeliveryWorker(spool, client).run_once() is True
    assert client.calls == 1
    assert spool.stats().ready_delivery == 0
    assert spool.stats().inflight == 0
    assert spool.stats().failed == 0


def test_cloud_final_status_without_round_id_stays_queued(tmp_path: Path) -> None:
    class UnidentifiedClient:
        def submit_round(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
            return {"status": "no_semantic_candidates"}

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    DeliveryWorker(spool, UnidentifiedClient()).run_once()

    assert spool.stats().ready_delivery == 1
    assert spool.stats().failed == 0


def test_round_held_by_402_completes_after_purchase_with_final_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    DeliveryWorker(spool, UnpaidClient()).run_once()
    clock.advance(DEFAULT_PLAN_REQUIRED_RETRY_SECONDS)

    class PurchasedCloudClient:
        def submit_round(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
            return {"round_id": "round-1", "status": "no_semantic_candidates"}

    assert DeliveryWorker(spool, PurchasedCloudClient()).run_once() is True
    assert spool.stats().ready_delivery == 0
    assert spool.plan_required_since() is None


def test_plan_required_retry_window_is_never_shorter_than_900_seconds(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    assert DEFAULT_PLAN_REQUIRED_RETRY_SECONDS == 900
    assert DeliveryWorker(spool, FakeClient()).plan_required_retry_seconds == 900
    shorter = DeliveryWorker(spool, FakeClient(), plan_required_retry_seconds=5)
    assert shorter.plan_required_retry_seconds == 900
    longer = DeliveryWorker(spool, FakeClient(), plan_required_retry_seconds=1800)
    assert longer.plan_required_retry_seconds == 1800


def test_transient_read_error_keeps_round_queued_for_next_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    budget = _fail_reads_of(monkeypatch, "first.json", PermissionError("locked by antivirus"))
    budget["left"] = 1
    client = FakeClient()

    assert DeliveryWorker(spool, client).run_once() is False
    assert spool.stats().ready_delivery == 1
    assert spool.stats().inflight == 0
    assert spool.stats().failed == 0
    assert client.payloads == []

    assert DeliveryWorker(spool, client).run_once() is True
    assert client.payloads == [{"idempotency_key": "first"}]
    assert spool.stats().ready_delivery == 0


def test_invalid_json_record_is_quarantined_not_retried(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("broken", {"idempotency_key": "broken"})
    (spool.ready_dir / "broken.json").write_bytes(b"{not json")
    client = FakeClient()

    DeliveryWorker(spool, client).run_once()

    assert client.payloads == []
    assert spool.stats().ready_delivery == 0
    assert spool.stats().inflight == 0
    assert spool.stats().failed == 1
    failed = json.loads(next(spool.failed_dir.glob("*.json")).read_text(encoding="utf-8"))
    assert failed["delivery"]["failure_reason"] == "invalid_json"


def test_undecodable_record_is_quarantined_with_its_bytes(tmp_path: Path) -> None:
    # Bytes that are not UTF-8 are moved as they are, for manual recovery; the quarantine
    # file is not rewritten into a JSON envelope.
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("broken", {"idempotency_key": "broken"})
    content = b"\xff\xfe\x00"
    (spool.ready_dir / "broken.json").write_bytes(content)
    client = FakeClient()

    DeliveryWorker(spool, client).run_once()

    assert client.payloads == []
    assert spool.stats().ready_delivery == 0
    assert spool.stats().inflight == 0
    assert spool.stats().failed == 1
    assert (spool.failed_dir / "undecodable-broken.json").read_bytes() == content


def test_five_consecutive_read_errors_quarantine_with_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool_root = tmp_path / "spool"
    FileSpool(spool_root).enqueue_ready("first", {"idempotency_key": "first"})
    budget = _fail_reads_of(monkeypatch, "first.json", PermissionError("locked"))
    budget["left"] = 10**6
    client = FakeClient()

    # A new instance per pass: every drain runs in its own process. Failures are
    # counted once a minute, so the passes are a minute apart.
    for _ in range(4):
        DeliveryWorker(FileSpool(spool_root), client).run_once()
        assert FileSpool(spool_root).stats().ready_delivery == 1
        assert FileSpool(spool_root).stats().failed == 0
        clock.advance(READ_FAILURE_MIN_INTERVAL_SECONDS)

    DeliveryWorker(FileSpool(spool_root), client).run_once()
    spool = FileSpool(spool_root)
    assert spool.stats().ready_delivery == 0
    assert spool.stats().inflight == 0
    assert spool.stats().failed == 1
    quarantined = next(spool.failed_dir.glob("*.json"))
    assert quarantined.name == "unreadable-first.json"
    # The bytes are moved untouched, so the round can still be recovered by hand.
    assert json.loads(quarantined.read_text(encoding="utf-8"))["request"] == {
        "idempotency_key": "first"
    }
    assert json.loads(spool.delivery_status_path.read_text(encoding="utf-8"))["reason"] == (
        "max_read_attempts_exceeded"
    )
    assert client.payloads == []


def test_read_error_streak_restarts_after_a_successful_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool_root = tmp_path / "spool"
    spool = FileSpool(spool_root)
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    # Not due yet, so a successful read returns the round to ready/ without sending it.
    spool.retry(
        "first.json",
        {"request": {"idempotency_key": "first"}, "delivery": {"next_attempt_at": 1e12}},
    )
    budget = _fail_reads_of(monkeypatch, "first.json", OSError("flaky"))
    client = FakeClient()

    # Four counted failures stop one short of the quarantine ceiling.
    budget["left"] = 4
    for _ in range(4):
        DeliveryWorker(FileSpool(spool_root), client).run_once()
        clock.advance(READ_FAILURE_MIN_INTERVAL_SECONDS)
    budget["left"] = 0
    DeliveryWorker(FileSpool(spool_root), client).run_once()  # successful read clears the streak
    # Without the reset, the first of these four would be the fifth counted failure.
    budget["left"] = 4
    for _ in range(4):
        DeliveryWorker(FileSpool(spool_root), client).run_once()
        clock.advance(READ_FAILURE_MIN_INTERVAL_SECONDS)

    assert FileSpool(spool_root).stats().ready_delivery == 1
    assert FileSpool(spool_root).stats().failed == 0
    assert client.payloads == []


def test_unreadable_pending_capture_is_quarantined_only_after_repeated_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool_root = tmp_path / "spool"
    FileSpool(spool_root).enqueue_pending("capture", {"idempotency_key": "capture"})
    budget = _fail_reads_of(monkeypatch, "capture.json", PermissionError("locked"))
    budget["left"] = 10**6

    for _ in range(4):
        assert FileSpool(spool_root).pop_pending() == []
        assert FileSpool(spool_root).stats().failed == 0
        clock.advance(READ_FAILURE_MIN_INTERVAL_SECONDS)
    assert FileSpool(spool_root).pop_pending() == []

    spool = FileSpool(spool_root)
    assert spool.stats().failed == 1
    assert [path.name for path in spool.failed_dir.glob("*.json")] == [
        "unreadable-pending-capture.json"
    ]


def test_expired_claim_with_read_error_is_reclaimed_once_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60)
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    spool.pop_ready()  # a worker claims the round and then dies
    clock.advance(61)
    budget = _fail_reads_of(monkeypatch, "first.json", PermissionError("locked"))
    budget["left"] = 1

    assert spool.pop_ready() == []  # the reclaim read failed: the claim stays in inflight/
    assert spool.stats().inflight == 1
    assert spool.stats().failed == 0

    assert [name for name, _ in spool.pop_ready()] == ["first.json"]


def test_read_errors_within_one_minute_count_as_one_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_pending("capture", {"idempotency_key": "capture"})
    budget = _fail_reads_of(monkeypatch, "capture.json", PermissionError("locked"))
    budget["left"] = 10**6

    # Twenty failed reads inside one minute are one counted failure, not five.
    for _ in range(20):
        assert FileSpool(spool.root).pop_pending() == []
        clock.advance(2)

    assert spool.stats().failed == 0
    counted = json.loads(spool.read_failures_path.read_text(encoding="utf-8"))
    assert counted["pending/capture.json"]["count"] == 1


def test_quarantine_needs_five_counted_failures_and_not_before_four_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool_root = tmp_path / "spool"
    FileSpool(spool_root).enqueue_pending("capture", {"idempotency_key": "capture"})
    budget = _fail_reads_of(monkeypatch, "capture.json", PermissionError("locked"))
    budget["left"] = 10**6

    # Failures at 0, 60, 120 and 180 seconds are counted. The others fall inside the
    # minute after the last counted one, so the fifth counted failure is at 240 s.
    start = clock.now
    for offset in (0, 30, 60, 90, 120, 180, 200, 239):
        clock.now = start + offset
        assert FileSpool(spool_root).pop_pending() == []
        assert FileSpool(spool_root).stats().failed == 0
    clock.now = start + 4 * READ_FAILURE_MIN_INTERVAL_SECONDS
    assert FileSpool(spool_root).pop_pending() == []
    assert FileSpool(spool_root).stats().failed == 1


def test_claim_is_kept_when_its_body_cannot_be_reread_for_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    spool.pop_ready()  # the round is claimed in inflight/ with its body
    budget = _fail_reads_of(monkeypatch, "first.json", PermissionError("locked"))
    budget["left"] = 1

    # Quarantine needs the body: a failed re-read must not write a bodyless record.
    spool.fail("first.json", "invalid_request_envelope", retryable=True)

    assert spool.stats().failed == 0
    assert spool.stats().inflight == 0
    body = json.loads((spool.ready_dir / "first.json").read_text(encoding="utf-8"))
    assert body["request"] == {"idempotency_key": "first"}
    assert [name for name, _ in spool.pop_ready()] == ["first.json"]


def test_pending_capture_is_kept_when_its_body_cannot_be_reread_for_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_pending("capture", {"idempotency_key": "capture"})
    budget = _fail_reads_of(monkeypatch, "capture.json", PermissionError("locked"))
    budget["left"] = 1

    spool.fail_pending("capture.json", "invalid_source_data")

    assert spool.stats().failed == 0
    body = json.loads((spool.pending_dir / "capture.json").read_text(encoding="utf-8"))
    assert body["idempotency_key"] == "capture"


def test_corrupt_pending_capture_is_quarantined_without_a_body(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool._ensure()
    (spool.pending_dir / "broken.json").write_bytes(b"{not json")

    assert spool.pop_pending() == []

    assert spool.stats().pending_capture == 0
    failed = json.loads(next(spool.failed_dir.glob("*.json")).read_text(encoding="utf-8"))
    assert failed == {"failure_reason": "invalid_json"}
