from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ledgermind_integrations.runtime.client import LedgerMindPlanRequiredError
from ledgermind_integrations.runtime.delivery import DeliveryWorker
from ledgermind_integrations.runtime.spool import (
    READ_FAILURE_MIN_INTERVAL_SECONDS,
    FileSpool,
    SpoolFullError,
    SpoolPermissionError,
)
from ledgermind_integrations.runtime.spool_migration import migrate_spool


class FakeClient:
    def __init__(self) -> None:
        self.payloads: list[dict[str, object]] = []

    def submit_round(self, payload: dict[str, object]) -> dict[str, object]:
        self.payloads.append(payload)
        return {"status": "accepted"}


class _Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Start from the real clock: file mtimes are real, and a claim counts as expired
        # only when the clock is past both its claimed_at and its mtime by the TTL.
        self.now = time.time()
        monkeypatch.setattr(time, "time", lambda: self.now)

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _fail_reads(monkeypatch: pytest.MonkeyPatch, name: str, budgets: dict[Path, int]) -> None:
    """Make reads of one record name raise while the budget of its directory lasts."""
    real_read_text = Path.read_text

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == name and budgets.get(self.parent, 0) > 0:
            budgets[self.parent] -= 1
            raise PermissionError("locked by antivirus")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)


def test_claim_whose_read_and_hand_back_both_fail_is_recovered_after_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pop_ready moved the record into inflight/, the read failed and so did the hand-back
    # to ready/. The claim has no claimed_at, so only its mtime shows whether it is alive.
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    claim = spool.inflight_dir / "round-1.json"
    ready = spool.ready_dir / "round-1.json"
    locked = {"on": True}
    real_read_text = Path.read_text
    real_replace = Path.replace

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if locked["on"] and self.parent == spool.inflight_dir:
            raise PermissionError("locked by antivirus")
        return real_read_text(self, *args, **kwargs)

    def replace(self: Path, target: Any) -> Path:
        to_ready = Path(target).parent == spool.ready_dir
        if locked["on"] and self.parent == spool.inflight_dir and to_ready:
            raise PermissionError("locked by antivirus")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(Path, "replace", replace)

    assert spool.pop_ready() == []
    assert spool.stats().inflight == 1
    assert "claimed_at" not in json.loads(real_read_text(claim, encoding="utf-8"))["delivery"]

    # Still locked, and the claim is fresh: a later pass must leave it alone.
    assert spool.pop_ready() == []
    assert claim.exists()

    # The lock is released and the claim has not been touched for longer than the TTL.
    locked["on"] = False
    old = time.time() - 3_600
    os.utime(claim, (old, old))
    spool._reclaim_expired_inflight()  # the next pass hands the record back to ready/
    assert not claim.exists()
    assert ready.exists()

    client = FakeClient()
    assert DeliveryWorker(spool, client).run_once() is True
    assert client.payloads == [{"idempotency_key": "round-1"}]
    assert spool.stats().inflight == 0
    assert spool.stats().ready_delivery == 0
    assert spool.stats().failed == 0


def test_capacity_reached_at_the_boundary(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool", max_payload_bytes=100)
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    size = (spool.ready_dir / "first.json").stat().st_size

    # A round of the largest allowed size (100 bytes) still fits exactly.
    spool.max_bytes = size + 100
    assert not spool.capacity_reached()
    spool._check_limits(spool.ready_dir / "second.json", 100)

    # One byte less and a largest round no longer fits: the queue counts as full.
    spool.max_bytes = size + 99
    assert spool.capacity_reached()
    with pytest.raises(SpoolFullError):
        spool._check_limits(spool.ready_dir / "second.json", 100)

    spool.max_bytes = size
    assert spool.capacity_reached()


def test_same_name_in_pending_and_ready_counts_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_pending("same", {"idempotency_key": "capture"})
    spool.enqueue_ready("same", {"idempotency_key": "round"})
    budgets = {spool.pending_dir: 10**6}
    _fail_reads(monkeypatch, "same.json", budgets)

    # Four failed reads of the pending record, one counted per minute: not quarantined yet.
    for _ in range(4):
        assert spool.pop_pending() == []
        clock.advance(READ_FAILURE_MIN_INTERVAL_SECONDS)
    counted = json.loads(spool.read_failures_path.read_text(encoding="utf-8"))
    assert set(counted) == {"pending/same.json"}
    assert counted["pending/same.json"]["count"] == 4

    # The ready round has its own count: one failed claim read does not add to the pending one.
    budgets[spool.pending_dir] = 0
    budgets[spool.inflight_dir] = 1
    assert spool.pop_ready() == []
    assert spool.stats().failed == 0
    counted = json.loads(spool.read_failures_path.read_text(encoding="utf-8"))
    assert counted["ready/same.json"]["count"] == 1
    assert counted["pending/same.json"]["count"] == 4

    # A fifth failure of the pending record quarantines only the pending record.
    clock.advance(READ_FAILURE_MIN_INTERVAL_SECONDS)
    budgets[spool.pending_dir] = 1
    assert spool.pop_pending() == []
    assert [path.name for path in spool.failed_dir.glob("*.json")] == [
        "unreadable-pending-same.json"
    ]
    assert [name for name, _ in spool.pop_ready()] == ["same.json"]


def test_legacy_read_failure_keys_are_ignored_and_dropped_on_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_pending("capture", {"idempotency_key": "capture"})
    # An old file keyed by the bare name would make this read a fifth failure if it still counted.
    legacy = {"capture.json": {"count": 4, "last_at": time.time() - 3_600}}
    spool.read_failures_path.write_text(json.dumps(legacy), encoding="utf-8")
    _fail_reads(monkeypatch, "capture.json", {spool.pending_dir: 1})

    assert spool.pop_pending() == []

    assert spool.stats().failed == 0
    counted = json.loads(spool.read_failures_path.read_text(encoding="utf-8"))
    assert set(counted) == {"pending/capture.json"}
    assert counted["pending/capture.json"]["count"] == 1


def test_undecodable_claim_keeps_its_bytes_in_failed(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool._ensure()
    content = b"\xff\xfe\x00"
    (spool.ready_dir / "broken.json").write_bytes(content)

    assert spool.pop_ready() == []

    assert spool.stats().ready_delivery == 0
    assert spool.stats().inflight == 0
    assert spool.stats().failed == 1
    assert (spool.failed_dir / "undecodable-broken.json").read_bytes() == content
    status = json.loads(spool.delivery_status_path.read_text(encoding="utf-8"))
    assert status["reason"] == "invalid_utf8"


def test_undecodable_pending_record_keeps_its_bytes_in_failed(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool._ensure()
    content = b"\xff\xfe\x00"
    (spool.pending_dir / "capture.json").write_bytes(content)

    assert spool.pop_pending() == []

    assert spool.stats().pending_capture == 0
    assert spool.stats().failed == 1
    assert (spool.failed_dir / "undecodable-pending-capture.json").read_bytes() == content


def test_undecodable_quarantine_is_counted_and_never_promoted(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool._ensure()
    content = b"\xff\xfe\x00"
    (spool.ready_dir / "broken.json").write_bytes(content)
    spool.pop_ready()

    result = migrate_spool(spool)  # the migration skips the quarantined file, it must not abort

    assert result.promoted_failed == 0
    assert result.retired_failed == 0
    assert spool.stats().failed == 1
    assert spool.stats().ready_delivery == 0
    assert (spool.failed_dir / "undecodable-broken.json").read_bytes() == content


def test_quarantine_never_overwrites_an_earlier_quarantine_file(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool._ensure()
    (spool.failed_dir / "undecodable-broken.json").write_bytes(b"earlier record")
    (spool.ready_dir / "broken.json").write_bytes(b"\xff\xfe\x00")

    spool.pop_ready()

    assert (spool.failed_dir / "undecodable-broken.json").read_bytes() == b"earlier record"
    assert spool.stats().failed == 2


def test_retry_returns_the_round_without_claim_fields(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("first", {"idempotency_key": "first"})
    name, envelope = spool.pop_ready()[0]
    assert envelope["delivery"]["claimed_at"]

    spool.retry(name, envelope)

    queued = json.loads((spool.ready_dir / name).read_text(encoding="utf-8"))
    assert "claimed_at" not in queued["delivery"]
    assert "worker_id" not in queued["delivery"]
    assert spool.stats().inflight == 0


def _deny_rename(
    monkeypatch: pytest.MonkeyPatch, source_dir: Path, target_dir: Path
) -> dict[str, bool]:
    """Make renames from source_dir into target_dir fail the way a Windows file lock does.

    The returned switch lifts the denial when it is set to False.
    """
    real_replace = Path.replace
    switch = {"on": True}

    def replace(self: Path, target: Any) -> Path:
        if switch["on"] and self.parent == source_dir and Path(target).parent == target_dir:
            raise PermissionError("locked by antivirus")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    return switch


def _homes(spool: FileSpool, name: str) -> list[str]:
    """The queue directories that hold a record called name: one entry per copy."""
    directories = (spool.pending_dir, spool.ready_dir, spool.inflight_dir, spool.failed_dir)
    return [directory.name for directory in directories if (directory / name).exists()]


def _expired_claim(spool: FileSpool, name: str) -> Path:
    """Put a claim into inflight/ whose claimed_at and mtime are both an hour old."""
    spool._ensure()
    old = time.time() - 3_600
    claim = spool.inflight_dir / name
    delivery = {"attempts": 0, "next_attempt_at": 0.0, "claimed_at": old, "worker_id": "dead"}
    body = {"request": {"idempotency_key": name.removesuffix(".json")}, "delivery": delivery}
    claim.write_text(json.dumps(body), encoding="utf-8")
    os.utime(claim, (old, old))
    return claim


def _guarded_pass(spool: FileSpool, worker: DeliveryWorker) -> bool | None:
    """One drain pass as the real callers run it: None when the transition lock is busy."""
    with spool.transition_lock() as acquired:
        if not acquired:
            return None
        return worker.run_once()


def _refuse_writes(
    monkeypatch: pytest.MonkeyPatch,
    refused: Callable[[Path], bool],
    error: type[Exception] = SpoolPermissionError,
) -> None:
    """Refuse every spool write whose destination is refused, the way a locked file is."""
    real_write = FileSpool._write

    def write(self: FileSpool, destination: Path, payload: Any, **kwargs: Any) -> Path:
        if refused(destination):
            raise error("locked by antivirus")
        return real_write(self, destination, payload, **kwargs)

    monkeypatch.setattr(FileSpool, "_write", write)


def _refuse_move(
    monkeypatch: pytest.MonkeyPatch, refusal: str, source_dir: Path, target_dir: Path
) -> None:
    """Refuse one move from source_dir into target_dir at the step that refusal names.

    "rename" refuses the rename after the body was rewritten in place. "body" refuses the
    rewrite itself with SpoolPermissionError, and "full" refuses it with SpoolFullError.
    """
    if refusal == "rename":
        _deny_rename(monkeypatch, source_dir, target_dir)
        return
    error = SpoolFullError if refusal == "full" else SpoolPermissionError
    _refuse_writes(monkeypatch, lambda path: path.parent == source_dir, error=error)


def _refuse_touch(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """Refuse the mtime touch of every record in directory, the way a locked file is."""
    real_utime = os.utime

    def utime(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).parent == directory:
            raise PermissionError("locked by antivirus")
        real_utime(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", utime)


def _refuse_unlinks_in(monkeypatch: pytest.MonkeyPatch, *directories: Path) -> None:
    """Refuse every unlink in the given directories: a move into failed/ must not need one."""
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.parent in directories:
            raise PermissionError("locked by antivirus")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)


def test_retry_keeps_one_copy_when_the_rename_into_ready_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    name, envelope = spool.pop_ready()[0]
    switch = _deny_rename(monkeypatch, spool.inflight_dir, spool.ready_dir)

    with caplog.at_level(logging.WARNING):
        spool.retry(name, envelope)  # must not raise

    assert _homes(spool, name) == ["inflight"]
    body = json.loads((spool.inflight_dir / name).read_text(encoding="utf-8"))
    assert "claimed_at" not in body["delivery"]  # the body was rewritten in place
    assert "not moved from inflight" in caplog.text

    # Once the TTL has passed and the rename works again, the reclaim returns the round.
    switch["on"] = False
    old = time.time() - 3_600
    os.utime(spool.inflight_dir / name, (old, old))
    spool._reclaim_expired_inflight()
    assert _homes(spool, name) == ["ready-delivery"]


def test_not_due_release_keeps_one_copy_when_the_rename_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    spool.enqueue_ready("later", {"idempotency_key": "later"})
    path = spool.ready_dir / "later.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["delivery"]["next_attempt_at"] = time.time() + 3_600
    path.write_text(json.dumps(envelope), encoding="utf-8")
    _deny_rename(monkeypatch, spool.inflight_dir, spool.ready_dir)

    assert spool.pop_ready() == []  # not due: the claim goes back, and that rename is refused

    assert _homes(spool, "later.json") == ["inflight"]


def test_reclaim_keeps_one_copy_when_the_rename_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    claim = _expired_claim(spool, "round-1.json")
    switch = _deny_rename(monkeypatch, spool.inflight_dir, spool.ready_dir)

    spool._reclaim_expired_inflight()  # must not raise

    assert _homes(spool, "round-1.json") == ["inflight"]
    switch["on"] = False
    old = time.time() - 3_600
    os.utime(claim, (old, old))  # the rewrite refreshed the mtime: age the claim again
    spool._reclaim_expired_inflight()
    assert _homes(spool, "round-1.json") == ["ready-delivery"]


def test_migration_keeps_one_copy_when_the_rename_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    _expired_claim(spool, "round-1.json")
    _deny_rename(monkeypatch, spool.inflight_dir, spool.ready_dir)

    result = migrate_spool(spool)  # must not raise

    assert result.recovered_inflight == 0
    assert _homes(spool, "round-1.json") == ["inflight"]


def test_claim_is_touched_before_it_is_renamed_into_inflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    old = time.time() - 3_600
    os.utime(spool.ready_dir / "round-1.json", (old, old))  # it has waited in ready/ an hour
    real_replace = Path.replace
    ages_at_rename: list[float] = []

    def replace(self: Path, target: Any) -> Path:
        if self.parent == spool.ready_dir:
            ages_at_rename.append(time.time() - self.stat().st_mtime)
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", replace)

    assert [name for name, _ in spool.pop_ready()] == ["round-1.json"]
    # The rename keeps the mtime, so the claim is already recent when it appears in inflight/.
    assert len(ages_at_rename) == 1
    assert ages_at_rename[0] < 60
    assert spool.stats().inflight == 1


@pytest.mark.parametrize(
    ("error", "reason"),
    [(PermissionError, "cannot touch it"), (FileNotFoundError, "vanished before it was claimed")],
)
def test_claim_is_skipped_when_the_touch_before_the_rename_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: type[OSError],
    reason: str,
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    real_utime = os.utime

    def utime(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).parent == spool.ready_dir:
            raise error("locked by antivirus")
        real_utime(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", utime)
    with caplog.at_level(logging.WARNING):
        assert spool.pop_ready() == []

    assert _homes(spool, "round-1.json") == ["ready-delivery"]
    assert reason in caplog.text


def test_claim_is_left_in_ready_when_its_rename_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    _deny_rename(monkeypatch, spool.ready_dir, spool.inflight_dir)

    with caplog.at_level(logging.WARNING):
        assert spool.pop_ready() == []

    assert _homes(spool, "round-1.json") == ["ready-delivery"]
    assert "cannot claim it" in caplog.text


def test_claim_whose_stamp_is_refused_goes_back_to_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    real_write = FileSpool._write

    def write(self: FileSpool, destination: Path, payload: Any, **kwargs: Any) -> Path:
        # Only the stamp of a fresh claim is refused; handing back the released body is not.
        if destination.parent == self.inflight_dir and "worker_id" in payload.get("delivery", {}):
            raise SpoolPermissionError("cannot write private spool file")
        return real_write(self, destination, payload, **kwargs)

    monkeypatch.setattr(FileSpool, "_write", write)

    assert spool.pop_ready() == []  # nothing is sent when the claim cannot be stamped

    assert _homes(spool, "round-1.json") == ["ready-delivery"]
    body = json.loads((spool.ready_dir / "round-1.json").read_text(encoding="utf-8"))
    assert "claimed_at" not in body["delivery"]


def test_complete_keeps_the_claim_when_its_unlink_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    name, _ = spool.pop_ready()[0]
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.parent == spool.inflight_dir:
            raise PermissionError("locked by antivirus")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    with caplog.at_level(logging.WARNING):
        spool.complete(name)  # must not raise

    assert _homes(spool, name) == ["inflight"]
    assert "could not be removed" in caplog.text


def test_retry_refuses_a_second_drain_and_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Drain A returns its round with retry(). Drain B starts between the rewrite of the claim
    # and its rename: the rewritten claim is not visible to a pop, and the lock refuses B.
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    name, envelope = spool.pop_ready()[0]
    rival = FileSpool(tmp_path / "spool")
    rival_client = FakeClient()
    rival_worker = DeliveryWorker(rival, rival_client)
    seen: list[tuple[list[str], list[str], bool | None]] = []
    real_replace = Path.replace

    def replace(self: Path, target: Any) -> Path:
        if self.parent == spool.inflight_dir and Path(target).parent == spool.ready_dir:
            seen.append(
                (
                    _homes(spool, name),
                    [claimed for claimed, _ in rival.pop_ready()],
                    _guarded_pass(rival, rival_worker),
                )
            )
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    with spool.transition_lock() as acquired:
        assert acquired, "drain A holds the transition lock"
        spool.retry(name, envelope)

    assert seen == [(["inflight"], [], None)]
    assert _homes(spool, name) == ["ready-delivery"]
    assert rival_client.payloads == []

    client = FakeClient()
    assert _guarded_pass(spool, DeliveryWorker(spool, client)) is True
    assert client.payloads == [{"idempotency_key": "round-1"}]
    assert _homes(spool, name) == []


def test_reclaim_refuses_a_second_drain_and_neither_loses_nor_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Drain A reclaims a claim whose holder died. Drain B starts after A has decided that the claim
    # is expired and before A rewrites it. Without the lock B would reclaim and claim the same
    # round, and A's rewrite would then overwrite B's live claim: the lock must refuse B.
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    _expired_claim(spool, "round-1.json")
    rival = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    rival_client = FakeClient()
    rival_worker = DeliveryWorker(rival, rival_client)
    seen: list[tuple[list[str], bool | None]] = []
    real_replace = Path.replace

    def replace(self: Path, target: Any) -> Path:
        # The first rewrite of the claim is the reclaim's own: the stamp comes later in the pass.
        if not seen and self.parent == spool.inflight_dir and Path(target) == claim:
            seen.append((_homes(spool, "round-1.json"), _guarded_pass(rival, rival_worker)))
        return real_replace(self, target)

    claim = spool.inflight_dir / "round-1.json"

    monkeypatch.setattr(Path, "replace", replace)
    client = FakeClient()
    assert _guarded_pass(spool, DeliveryWorker(spool, client)) is True

    assert seen == [(["inflight"], None)]
    assert client.payloads == [{"idempotency_key": "round-1"}]  # delivered once, by drain A
    assert rival_client.payloads == []
    assert _homes(spool, "round-1.json") == []


def test_migration_refuses_a_second_drain_and_neither_loses_nor_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    _expired_claim(spool, "round-1.json")
    rival = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    rival_client = FakeClient()
    rival_worker = DeliveryWorker(rival, rival_client)
    seen: list[tuple[list[str], bool | None]] = []
    real_replace = Path.replace
    claim = spool.inflight_dir / "round-1.json"

    def replace(self: Path, target: Any) -> Path:
        # Migration decides on the expired claim, then rewrites it: drain B starts in between.
        if not seen and self.parent == spool.inflight_dir and Path(target) == claim:
            seen.append((_homes(spool, "round-1.json"), _guarded_pass(rival, rival_worker)))
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    with spool.transition_lock() as acquired:
        assert acquired, "migration runs under the transition lock"
        result = migrate_spool(spool)

    assert result.recovered_inflight == 1
    assert seen == [(["inflight"], None)]
    assert _homes(spool, "round-1.json") == ["ready-delivery"]
    assert rival_client.payloads == []

    client = FakeClient()
    assert _guarded_pass(spool, DeliveryWorker(spool, client)) is True
    assert client.payloads == [{"idempotency_key": "round-1"}]
    assert _homes(spool, "round-1.json") == []


def test_transition_lock_is_held_by_one_handle_at_a_time(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    rival = FileSpool(tmp_path / "spool")

    with spool.transition_lock() as first:
        assert first is True
        with rival.transition_lock() as second:
            assert second is False  # a busy queue is skipped, never waited for
    with rival.transition_lock() as third:
        assert third is True
    assert (spool.root / "delivery.lock").exists()


@pytest.mark.parametrize("refusal", ["rename", "body", "full"])
def test_fail_inflight_keeps_one_copy_when_its_move_into_failed_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    refusal: str,
) -> None:
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    name, _ = spool.pop_ready()[0]
    _refuse_move(monkeypatch, refusal, spool.inflight_dir, spool.failed_dir)

    with caplog.at_level(logging.WARNING):
        kept = spool.fail_inflight(name, "invalid_payload")  # must not raise

    assert kept == spool.inflight_dir / name
    assert _homes(spool, name) == ["inflight"]
    assert f"{name} not moved from inflight to failed" in caplog.text


@pytest.mark.parametrize("refusal", ["rename", "body", "full"])
def test_fail_pending_keeps_one_copy_when_its_move_into_failed_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    refusal: str,
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_pending("capture", {"idempotency_key": "capture"})
    _refuse_move(monkeypatch, refusal, spool.pending_dir, spool.failed_dir)

    with caplog.at_level(logging.WARNING):
        kept = spool.fail_pending("capture.json", "invalid_payload")  # must not raise

    assert kept == spool.pending_dir / "capture.json"
    assert _homes(spool, "capture.json") == ["pending-capture"]
    assert "capture.json not moved from pending-capture to failed" in caplog.text


def test_fail_inflight_moves_the_record_into_failed_without_an_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    name, _ = spool.pop_ready()[0]
    _refuse_unlinks_in(monkeypatch, spool.pending_dir, spool.ready_dir, spool.inflight_dir)

    target = spool.fail_inflight(
        name, "invalid_payload", retryable=True, delivery_patch={"attempts": 2}
    )

    assert target == spool.failed_dir / name
    assert _homes(spool, name) == ["failed"]
    body = json.loads(target.read_text(encoding="utf-8"))
    assert body["request"] == {"idempotency_key": "round-1"}
    assert body["delivery"]["failure_reason"] == "invalid_payload"
    assert body["delivery"]["retryable"] is True
    assert body["delivery"]["attempts"] == 2


def test_fail_pending_moves_the_record_into_failed_without_an_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_pending("capture", {"idempotency_key": "capture"})
    _refuse_unlinks_in(monkeypatch, spool.pending_dir, spool.ready_dir, spool.inflight_dir)

    target = spool.fail_pending("capture.json", "invalid_payload")

    assert target == spool.failed_dir / "pending-capture.json"
    assert _homes(spool, "capture.json") == []
    assert _homes(spool, "pending-capture.json") == ["failed"]
    body = json.loads(target.read_text(encoding="utf-8"))
    assert body["failure_reason"] == "invalid_payload"
    assert body["idempotency_key"] == "capture"


def test_fail_inflight_writes_the_quarantine_record_when_the_claim_is_gone(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool._ensure()

    target = spool.fail_inflight("gone.json", "invalid_json")

    assert target == spool.failed_dir / "gone.json"
    body = json.loads(target.read_text(encoding="utf-8"))
    assert body["delivery"]["failure_reason"] == "invalid_json"


def test_complete_pending_keeps_the_capture_when_its_unlink_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_pending("capture", {"idempotency_key": "capture"})
    _refuse_unlinks_in(monkeypatch, spool.pending_dir)

    with caplog.at_level(logging.WARNING):
        spool.complete_pending("capture.json")  # must not raise

    assert _homes(spool, "capture.json") == ["pending-capture"]
    assert "could not be removed from pending/" in caplog.text


@pytest.mark.parametrize(
    ("branch", "reason"),
    [("touch", "cannot touch it"), ("claim", "cannot claim it")],
)
def test_pop_ready_skips_the_record_when_its_status_note_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    branch: str,
    reason: str,
) -> None:
    # The status note sits in the handler of each refusal and is refused as well: the error
    # being handled is still the one logged, and the pass goes on without raising.
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    if branch == "touch":
        _refuse_touch(monkeypatch, spool.ready_dir)
    else:
        _deny_rename(monkeypatch, spool.ready_dir, spool.inflight_dir)
    _refuse_writes(monkeypatch, lambda path: path == spool.delivery_status_path)

    with caplog.at_level(logging.WARNING):
        assert spool.pop_ready() == []  # must not raise

    assert _homes(spool, "round-1.json") == ["ready-delivery"]
    assert reason in caplog.text
    assert "delivery status not recorded" in caplog.text


@pytest.mark.parametrize("error", [SpoolPermissionError, SpoolFullError, OSError])
def test_status_notes_are_best_effort_when_their_write_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: type[Exception],
) -> None:
    spool = FileSpool(tmp_path / "spool")
    refused = (spool.delivery_status_path, spool.plan_required_path)
    _refuse_writes(monkeypatch, lambda path: path in refused, error=error)

    with caplog.at_level(logging.WARNING):
        spool.note_delivery_failure("delivery_pending_retry")  # must not raise
        spool.note_plan_required()  # must not raise

    assert "delivery status not recorded" in caplog.text
    assert "plan-required marker not recorded" in caplog.text
    assert not spool.delivery_status_path.exists()
    assert not spool.plan_required_path.exists()


def test_plan_required_round_stays_queued_when_its_marker_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class PlanRequiredClient:
        def submit_round(self, payload: Any) -> dict[str, Any]:
            raise LedgerMindPlanRequiredError()

    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    _refuse_writes(monkeypatch, lambda path: path == spool.plan_required_path)

    with caplog.at_level(logging.WARNING):
        assert DeliveryWorker(spool, PlanRequiredClient()).run_once() is True  # must not raise

    assert _homes(spool, "round-1.json") == ["ready-delivery"]
    assert "plan-required marker not recorded" in caplog.text
    body = json.loads((spool.ready_dir / "round-1.json").read_text(encoding="utf-8"))
    assert body["delivery"]["last_error_type"] == "LedgerMindPlanRequiredError"
    assert body["delivery"]["attempts"] == 0  # a 402 counts no attempt
    assert "claimed_at" not in body["delivery"]


def test_read_failure_count_is_best_effort_inside_the_error_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_pending("capture", {"idempotency_key": "capture"})
    _fail_reads(monkeypatch, "capture.json", {spool.pending_dir: 1})
    _refuse_writes(monkeypatch, lambda path: path == spool.read_failures_path)

    with caplog.at_level(logging.WARNING):
        assert spool.pop_pending() == []  # the failed read is kept, and must not raise

    assert _homes(spool, "capture.json") == ["pending-capture"]
    assert "read failure of capture.json not recorded" in caplog.text


def test_read_failure_count_clear_is_best_effort_after_a_good_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_pending("capture", {"idempotency_key": "capture"})
    _fail_reads(monkeypatch, "capture.json", {spool.pending_dir: 1})
    assert spool.pop_pending() == []  # one failed read is counted
    assert spool.read_failures_path.exists()
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == spool.read_failures_path:
            raise PermissionError("locked by antivirus")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)

    with caplog.at_level(logging.WARNING):
        assert [name for name, _ in spool.pop_pending()] == ["capture.json"]  # must not raise

    assert "read-failure count of capture.json not cleared" in caplog.text


def test_reclaim_keeps_the_backoff_of_a_retry_whose_move_back_was_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The retry's move back to ready/ is refused, so the round stays in inflight/ with its
    # backoff. Once the claim has expired, the reclaim must not make the round due early.
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    name, envelope = spool.pop_ready()[0]
    switch = _deny_rename(monkeypatch, spool.inflight_dir, spool.ready_dir)
    backed_off = {
        "request": envelope["request"],
        "delivery": {
            **envelope["delivery"],
            "attempts": 1,
            "next_attempt_at": time.time() + 3_600,
        },
    }
    spool.retry(name, backed_off)  # must not raise
    assert _homes(spool, name) == ["inflight"]

    switch["on"] = False
    old = time.time() - 3_600
    os.utime(spool.inflight_dir / name, (old, old))  # the claim has expired
    client = FakeClient()
    assert _guarded_pass(spool, DeliveryWorker(spool, client)) is False  # not due: nothing sent
    assert client.payloads == []
    assert _homes(spool, name) == ["ready-delivery"]
    queued = json.loads((spool.ready_dir / name).read_text(encoding="utf-8"))
    assert queued["delivery"]["next_attempt_at"] > time.time() + 3_000


def test_not_due_round_keeps_its_backoff_after_a_refused_move_back_and_an_expired_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The round is claimed while it is not due and its move back to ready/ is refused. Once
    # the claim has expired, the reclaim keeps the backoff and the round is not sent early.
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    later = {
        "request": {"idempotency_key": "later"},
        "delivery": {"attempts": 0, "next_attempt_at": time.time() + 3_600},
    }
    spool._write(spool.ready_dir / "later.json", later)
    switch = _deny_rename(monkeypatch, spool.inflight_dir, spool.ready_dir)
    client = FakeClient()
    assert _guarded_pass(spool, DeliveryWorker(spool, client)) is False  # claimed, then refused
    assert _homes(spool, "later.json") == ["inflight"]

    switch["on"] = False
    old = time.time() - 3_600
    os.utime(spool.inflight_dir / "later.json", (old, old))  # the claim has expired
    assert _guarded_pass(spool, DeliveryWorker(spool, client)) is False
    assert client.payloads == []
    assert _homes(spool, "later.json") == ["ready-delivery"]


def test_migration_keeps_the_backoff_of_a_recovered_claim(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    claim = _expired_claim(spool, "round-1.json")
    body = json.loads(claim.read_text(encoding="utf-8"))
    body["delivery"]["next_attempt_at"] = time.time() + 3_600
    claim.write_text(json.dumps(body), encoding="utf-8")
    old = time.time() - 3_600
    os.utime(claim, (old, old))  # the rewrite refreshed the mtime: age the claim again

    with spool.transition_lock() as acquired:
        assert acquired, "migration runs under the transition lock"
        result = migrate_spool(spool)

    assert result.recovered_inflight == 1
    assert _homes(spool, "round-1.json") == ["ready-delivery"]
    queued = json.loads((spool.ready_dir / "round-1.json").read_text(encoding="utf-8"))
    assert queued["delivery"]["next_attempt_at"] > time.time() + 3_000
    client = FakeClient()
    assert _guarded_pass(spool, DeliveryWorker(spool, client)) is False  # not due: nothing sent
    assert client.payloads == []


def test_retry_pending_keeps_the_capture_when_its_rewrite_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_pending("capture", {"idempotency_key": "capture"})
    payload = json.loads((spool.pending_dir / "capture.json").read_text(encoding="utf-8"))
    pending_path = spool.pending_dir / "capture.json"
    _refuse_writes(monkeypatch, lambda path: path == pending_path, error=OSError)

    with caplog.at_level(logging.WARNING):
        spool.retry_pending("capture.json", payload)  # must not raise

    assert _homes(spool, "capture.json") == ["pending-capture"]
    assert "not retried" in caplog.text


def test_claim_with_a_claimed_at_far_ahead_expires_by_its_mtime(tmp_path: Path) -> None:
    # A claimed_at more than one TTL ahead of this clock comes from a clock that was set back.
    # It must not keep the claim alive: the mtime decides.
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    spool._ensure()
    now = time.time()
    claim = spool.inflight_dir / "round-1.json"
    delivery = {"attempts": 0, "next_attempt_at": 0.0, "claimed_at": now + 3_600}
    claim.write_text(
        json.dumps({"request": {"idempotency_key": "round-1"}, "delivery": delivery}),
        encoding="utf-8",
    )
    old = now - 3_600
    os.utime(claim, (old, old))

    assert spool._claim_expired(claim, now, now + 3_600) is True
    assert spool._claim_expired(claim, now, now + 30) is False  # within one TTL: still counted
    spool._reclaim_expired_inflight()
    assert _homes(spool, "round-1.json") == ["ready-delivery"]


def test_pop_ready_warns_and_returns_nothing_when_the_spool_cannot_be_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spool = FileSpool(tmp_path / "spool")
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})

    def denied(path: Path) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr("ledgermind_integrations.runtime.platform.set_private_dir_mode", denied)
    with caplog.at_level(logging.WARNING):
        assert spool.pop_ready() == []  # must not raise

    assert _homes(spool, "round-1.json") == ["ready-delivery"]
    assert "ready queue not drained" in caplog.text


def test_fail_keeps_the_claim_in_place_when_it_cannot_be_inspected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spool = FileSpool(tmp_path / "spool", inflight_ttl_seconds=60.0)
    spool.enqueue_ready("round-1", {"idempotency_key": "round-1"})
    name, _ = spool.pop_ready()[0]
    real_exists = Path.exists
    switch = {"on": True}

    def exists(self: Path) -> bool:
        if switch["on"] and self.parent == spool.inflight_dir:
            raise PermissionError("locked by antivirus")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", exists)
    with caplog.at_level(logging.WARNING):
        kept = spool.fail(name, "permanent_refusal")  # must not raise

    switch["on"] = False
    assert kept == spool.inflight_dir / name
    assert _homes(spool, name) == ["inflight"]
    assert "cannot inspect" in caplog.text
