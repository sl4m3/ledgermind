"""Private, atomic filesystem queues for Hermes capture and delivery."""

from __future__ import annotations

import json
import logging
import math
import os
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

logger = logging.getLogger(__name__)


class SpoolFullError(RuntimeError):
    """The configured queue byte or file limit would be exceeded."""


class SpoolPermissionError(RuntimeError):
    """The spool cannot be created or kept private."""


@dataclass(frozen=True, slots=True)
class SpoolStats:
    pending_capture: int
    ready_delivery: int
    inflight: int
    failed: int


# Promotion of a quarantined retryable record back to ready/ is bounded: a
# permanent 4xx (bad key, rejected payload) never becomes valid by retrying, so
# an unlimited promotion loop would resend it forever. Both limits are
# defaults here and overridable through integration config; the migration code
# only ever reads them from the spool instance.
DEFAULT_RETRYABLE_FAILED_MAX_ATTEMPTS = 5
DEFAULT_RETRYABLE_FAILED_MAX_AGE_SECONDS = 86_400.0
# A record that cannot be read (OSError, e.g. a file lock held by antivirus on
# Windows) is not evidence of a corrupt round. It stays queued and is read again;
# only DEFAULT_READ_FAILURE_MAX_ATTEMPTS failed reads move it to failed/. Reads that
# fail within READ_FAILURE_MIN_INTERVAL_SECONDS of the last counted failure are not
# counted, so the quarantine needs failures spread over at least four minutes.
DEFAULT_READ_FAILURE_MAX_ATTEMPTS = 5
READ_FAILURE_MIN_INTERVAL_SECONDS = 60.0
READ_FAILURE_REASON = "max_read_attempts_exceeded"
# Bytes that are not UTF-8 never become a valid record by being read again, so they are
# kept byte for byte in failed/ under this reason instead of being rewritten.
UNDECODABLE_REASON = "invalid_utf8"

# A waiting capture is not taken back this close to the moment when a worker may take it.
PENDING_CLAIM_MARGIN_SECONDS = 60.0


class FileSpool:
    def __init__(
        self,
        root: str | Path,
        *,
        max_payload_bytes: int = 5_000_000,
        max_bytes: int = 50_000_000,
        max_files: int = 1_000,
        inflight_ttl_seconds: float = 300.0,
        retryable_failed_max_attempts: int = DEFAULT_RETRYABLE_FAILED_MAX_ATTEMPTS,
        retryable_failed_max_age_seconds: float = DEFAULT_RETRYABLE_FAILED_MAX_AGE_SECONDS,
        worker_id: str | None = None,
    ) -> None:
        self.root = Path(root).expanduser()
        self.pending_dir = self.root / "pending-capture"
        self.ready_dir = self.root / "ready-delivery"
        self.inflight_dir = self.root / "inflight"
        self.failed_dir = self.root / "failed"
        self.max_payload_bytes = max(int(max_payload_bytes), 1)
        self.max_bytes = max(int(max_bytes), 1)
        self.max_files = max(int(max_files), 1)
        self.inflight_ttl_seconds = max(float(inflight_ttl_seconds), 0.1)
        self.retryable_failed_max_attempts = max(int(retryable_failed_max_attempts), 1)
        self.retryable_failed_max_age_seconds = max(float(retryable_failed_max_age_seconds), 1.0)
        self.worker_id = worker_id or f"worker-{uuid4().hex}"
        self.delivery_status_path = self.root / "delivery-status.json"
        self.plan_required_path = self.root / "plan-required.json"
        self.read_failures_path = self.root / "read-failures.json"
        self.read_failures_lock_path = self.root / "read-failures.lock"

    def _ensure(self) -> None:
        from .platform import set_private_dir_mode

        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            set_private_dir_mode(self.root)
            for directory in (
                self.pending_dir,
                self.ready_dir,
                self.inflight_dir,
                self.failed_dir,
            ):
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                set_private_dir_mode(directory)
        except OSError as exc:
            raise SpoolPermissionError("cannot create private spool directories") from exc

    @contextmanager
    def transition_lock(self, *, blocking: bool = False) -> Iterator[bool]:
        """Hold the one lock that serialises every claim transition of this spool root.

        Drains take it around the transitions they make: the claim in pop_ready, retry,
        the release of a not-due claim, the reclaim of expired claims, migration and
        capture promotion. It is the outer lock; read-failures.lock is only ever taken
        inside it, never the other way round. With the default blocking=False, a drain
        that finds the lock busy yields False and skips its pass instead of waiting.
        The spool methods do not take this lock themselves (a file lock is not
        re-entrant), so their callers hold it.
        """
        from .platform import file_lock

        with file_lock(self.root / "delivery.lock", blocking=blocking) as acquired:
            yield acquired

    @staticmethod
    def _encode(payload: Mapping[str, Any]) -> bytes:
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def _payload_size(cls, payload: Mapping[str, Any]) -> int:
        request = payload.get("request")
        if isinstance(request, Mapping):
            return len(cls._encode(request))
        return len(cls._encode(payload))

    def _check_limits(
        self,
        destination: Path,
        size: int,
        *,
        exclude: Sequence[Path] = (),
    ) -> None:
        queue_dirs = (self.pending_dir, self.ready_dir, self.inflight_dir)
        excluded = set(exclude)
        files = [
            path
            for directory in queue_dirs
            for path in directory.glob("*.json")
            if path not in excluded
        ]
        current_size = 0
        for path in files:
            try:
                current_size += path.stat().st_size
            except OSError:
                continue
        replacing = destination.exists()
        if replacing:
            try:
                current_size -= destination.stat().st_size
            except OSError:
                pass
        current_files = len(files) - int(replacing)
        if replacing or any(source.exists() for source in excluded):
            # Claim/retry/promotion updates an existing durable item, not a
            # new round. Metadata growth at a full queue must not strand it.
            return
        if current_files + 1 > self.max_files:
            raise SpoolFullError("spool file limit exceeded")
        if current_size + size > self.max_bytes:
            raise SpoolFullError("spool byte limit exceeded")

    def _write(
        self,
        destination: Path,
        payload: Mapping[str, Any],
        *,
        exclude: Sequence[Path] = (),
        check_queue_capacity: bool = True,
    ) -> Path:
        self._ensure()
        encoded = self._encode(payload)
        if self._payload_size(payload) > self.max_payload_bytes:
            raise SpoolFullError("payload byte limit exceeded")
        if check_queue_capacity:
            self._check_limits(destination, len(encoded), exclude=exclude)
        temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
        try:
            from .platform import set_private_file_mode

            with temporary.open("wb") as handle:
                set_private_file_mode(temporary)
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(destination)
            set_private_file_mode(destination)
        except PermissionError as exc:
            temporary.unlink(missing_ok=True)
            raise SpoolPermissionError("cannot write private spool file") from exc
        except OSError:
            temporary.unlink(missing_ok=True)
            raise
        return destination

    @staticmethod
    def _copy(payload: Mapping[str, Any]) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(json.dumps(dict(payload), ensure_ascii=False)))

    @staticmethod
    def _release_claim(record: dict[str, Any]) -> None:
        """Drop the claim fields from a record that goes back to ready/.

        Otherwise an old claimed_at looks expired to a concurrent reclaim: a 402 pause
        alone outlasts the claim TTL.
        """
        delivery = record.get("delivery")
        if isinstance(delivery, dict):
            delivery.pop("claimed_at", None)
            delivery.pop("worker_id", None)

    @staticmethod
    def _safe_key(key: str) -> str:
        # ':' is valid in POSIX file names but is an NTFS alternate-data-stream
        # separator on Windows: a spool file such as 'sha256:<digest>.json'
        # cannot be renamed into place there. The idempotency key is kept in
        # the payload, so the file name only needs to stay unique/stable.
        cleaned = "".join(
            character if character.isalnum() or character in "._-" else "_"
            for character in str(key)
        )
        if cleaned in {"", ".", ".."}:
            return f"item-{uuid4().hex}"
        return cleaned[:200]

    def enqueue_pending(
        self, key: str, payload: Mapping[str, Any], *, not_before: float = 0.0
    ) -> Path:
        pending = self._copy(payload)
        pending["delivery"] = {"attempts": 0, "next_attempt_at": not_before}
        return self._write(self.pending_dir / f"{self._safe_key(key)}.json", pending)

    def waiting_pending(self, key_prefix: str) -> list[tuple[str, dict[str, Any]]]:
        """Captures under this prefix that no worker may promote yet.

        One that is due, or about to be, may be in a worker's hands already.
        """
        soon = time.time() + PENDING_CLAIM_MARGIN_SECONDS
        waiting: list[tuple[str, dict[str, Any]]] = []
        for path in sorted(self.pending_dir.glob(f"{self._safe_key(key_prefix)}*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                not_before = float(payload["delivery"]["next_attempt_at"])
            except (OSError, ValueError, KeyError, TypeError):
                continue  # a damaged record is handled by the worker
            if not_before > soon:
                waiting.append((path.name, payload))
        return waiting

    def enqueue_ready(
        self,
        key: str,
        payload: Mapping[str, Any],
        *,
        exclude: Sequence[Path] = (),
    ) -> Path:
        envelope = {
            "request": self._copy(payload),
            "delivery": {"attempts": 0, "next_attempt_at": 0.0},
        }
        return self._write(
            self.ready_dir / f"{self._safe_key(key)}.json",
            envelope,
            exclude=exclude,
        )

    def pop_pending(self, limit: int = 10) -> list[tuple[str, dict[str, Any]]]:
        self._ensure()
        now = time.time()
        due_items: list[tuple[float, Path, dict[str, Any]]] = []
        for path in self.pending_dir.glob("*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except UnicodeDecodeError:
                # Not text: the bytes are kept untouched for manual recovery.
                self._quarantine_unreadable(
                    path, f"undecodable-pending-{path.name}", UNDECODABLE_REASON
                )
                continue
            except json.JSONDecodeError:
                self.fail_pending(path.name, "invalid_json")
                continue
            except OSError:
                # Pending records are not claimed: an unreadable one stays in
                # pending/ and is read again on the next pass.
                if self._note_read_failure(path) >= DEFAULT_READ_FAILURE_MAX_ATTEMPTS:
                    self._quarantine_unreadable(path, f"unreadable-pending-{path.name}")
                continue
            self._clear_read_failure(path)
            if not isinstance(payload, dict):
                self.fail_pending(path.name, "invalid_payload")
                continue
            delivery = payload.get("delivery")
            next_attempt_at: float
            if isinstance(delivery, Mapping):
                try:
                    next_attempt_at = float(delivery.get("next_attempt_at", 0.0))
                except (TypeError, ValueError):
                    next_attempt_at = 0.0
            else:
                next_attempt_at = 0.0
            if next_attempt_at <= now:
                due_items.append((next_attempt_at, path, payload))
        due_items.sort(key=lambda item: (item[0], item[1].name))
        return [(path.name, payload) for _, path, payload in due_items[: max(int(limit), 1)]]

    def retry_pending(self, item_name: str, payload: Mapping[str, Any]) -> None:
        try:
            self._write(self.pending_dir / item_name, self._copy(payload))
        except (OSError, SpoolPermissionError, SpoolFullError) as exc:
            # The capture keeps the body it had in pending/, and the next pass retries it.
            logger.warning(
                "pending capture %s not retried: its body could not be rewritten (%s)",
                item_name,
                type(exc).__name__,
            )

    def complete_pending(self, item_name: str) -> None:
        try:
            (self.pending_dir / item_name).unlink(missing_ok=True)
        except OSError as exc:
            # The capture is already queued in ready/. The next pass queues this record again,
            # so a round that was delivered in the meantime can be sent twice.
            logger.warning(
                "promoted capture %s could not be removed from pending/ (%s)",
                item_name,
                type(exc).__name__,
            )

    def fail_pending(self, item_name: str, reason: str) -> Path:
        source = self.pending_dir / item_name
        payload: dict[str, Any] = {"failure_reason": reason}
        try:
            raw = json.loads(source.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, FileNotFoundError):
            raw = None  # not a JSON object, or already gone: quarantined without a body
        except OSError:
            # The body exists but cannot be read now. A quarantine record without it
            # would lose the round, so the record stays in pending/ for the next pass.
            return source
        if isinstance(raw, dict):
            payload = {**raw, "failure_reason": reason}
        target = self.failed_dir / f"pending-{item_name}"
        if not self._move(source, target, payload):
            return source
        self._clear_read_failure(source)
        return target

    def _reclaim_expired_inflight(self) -> None:
        self._ensure()
        now = time.time()
        for path in sorted(self.inflight_dir.glob("*.json")):
            try:
                envelope = json.loads(path.read_text(encoding="utf-8"))
            except UnicodeDecodeError:
                # Not text: the bytes are kept untouched for manual recovery.
                self._quarantine_unreadable(path, f"undecodable-{path.name}", UNDECODABLE_REASON)
                continue
            except json.JSONDecodeError:
                self.fail_inflight(path.name, "invalid_json")
                continue
            except OSError:
                # A failed read says nothing about the claim: the record stays in
                # inflight/ and is read again later. After repeated failures it is
                # quarantined only once the claim has expired, judged by mtime alone
                # because claimed_at cannot be read either.
                failures = self._note_read_failure(path)
                if failures >= DEFAULT_READ_FAILURE_MAX_ATTEMPTS and self._claim_expired(path, now):
                    self._quarantine_unreadable(path, f"unreadable-{path.name}")
                continue
            self._clear_read_failure(path)
            if not isinstance(envelope, dict):
                self.fail_inflight(path.name, "invalid_envelope")
                continue
            delivery = envelope.get("delivery")
            claimed_at = delivery.get("claimed_at") if isinstance(delivery, dict) else None
            # pop_ready touches the mtime before its rename, and the rename keeps it, so a
            # record that is being claimed right now is recent even before claimed_at is
            # written: it stays live.
            if not self._claim_expired(path, now, claimed_at):
                continue
            if isinstance(delivery, dict):
                delivery.pop("worker_id", None)
                delivery.pop("claimed_at", None)
            # next_attempt_at is kept: the round is due only once its own backoff has passed,
            # also when an earlier move back was refused and the claim has expired again.
            self._move_to_ready(path, envelope)

    def pop_ready(self, limit: int = 10) -> list[tuple[str, dict[str, Any]]]:
        try:
            self._reclaim_expired_inflight()
        except SpoolPermissionError as exc:
            # Nothing can be claimed while the spool directories cannot be prepared: this pass
            # sends nothing, and the next pass tries again.
            logger.warning("ready queue not drained: %s", exc)
            return []
        result: list[tuple[str, dict[str, Any]]] = []
        for path in sorted(self.ready_dir.glob("*.json")):
            if len(result) >= max(int(limit), 1):
                break
            claimed = self.inflight_dir / path.name
            try:
                # rename() keeps the mtime, and a record that waited in ready/ can carry one
                # that is days old. The touch comes first, so the claim is recent from the moment
                # it appears in inflight/: a reclaim that looks at it right after the rename does
                # not judge it expired. A record that cannot be touched stays in ready/.
                os.utime(path)
            except FileNotFoundError:
                logger.warning("ready record %s vanished before it was claimed", path.name)
                continue
            except OSError as exc:
                logger.warning(
                    "ready record %s stays in ready/: cannot touch it (%s)",
                    path.name,
                    type(exc).__name__,
                )
                self.note_delivery_failure(type(exc).__name__)
                continue
            try:
                path.replace(claimed)
            except FileNotFoundError:
                # The record left ready/ after the glob. Only a drain that does not hold the
                # transition lock can take it, and its live claim stays untouched here.
                logger.warning("ready record %s vanished before it was claimed", path.name)
                continue
            except OSError as exc:
                # A transient filesystem error says nothing about the record: leave it in
                # ready/ for the next drain instead of turning it into a quarantine (which
                # would be a loss, not a protection).
                logger.warning(
                    "ready record %s stays in ready/: cannot claim it (%s)",
                    path.name,
                    type(exc).__name__,
                )
                self.note_delivery_failure(type(exc).__name__)
                continue
            try:
                payload = json.loads(claimed.read_text(encoding="utf-8"))
            except UnicodeDecodeError:
                # The rename succeeded, so this record is our own claim: the by-name
                # quarantine cannot touch a rival worker's claim. The bytes are kept.
                self._quarantine_unreadable(
                    claimed, f"undecodable-{claimed.name}", UNDECODABLE_REASON
                )
                continue
            except json.JSONDecodeError:
                # The rename succeeded, so this record is our own claim: the by-name
                # quarantine cannot touch a rival worker's claim.
                self.fail_inflight(claimed.name, "invalid_json")
                continue
            except OSError:
                # A transient read error (e.g. a file lock held by antivirus on
                # Windows) says nothing about the record: hand the claim back.
                self._return_unreadable(claimed)
                continue
            self._clear_read_failure(claimed)
            if not isinstance(payload, dict):
                self.fail_inflight(path.name, "invalid_envelope")
                continue
            delivery = payload.get("delivery")
            if not isinstance(delivery, dict):
                delivery = {}
                payload["delivery"] = delivery
            try:
                due = float(delivery.get("next_attempt_at", 0.0)) <= time.time()
            except (TypeError, ValueError):
                due = True
            if not due:
                self._release_claim(payload)
                self._move_to_ready(claimed, payload)
                continue
            delivery["worker_id"] = self.worker_id
            delivery["claimed_at"] = time.time()
            try:
                self._write(claimed, payload)
            except (OSError, SpoolPermissionError, SpoolFullError):
                # The claim could not be stamped, so nothing is sent: the record goes back.
                self._release_claim(payload)
                self._move_to_ready(claimed, payload)
                continue
            result.append((path.name, payload))
        return result

    def complete(self, item_name: str) -> None:
        claimed = self.inflight_dir / item_name
        try:
            claimed.unlink(missing_ok=True)
        except OSError as exc:
            # The round was delivered. The claim stays in inflight/ until its TTL passes, and
            # the reclaim may then send the round once more.
            logger.warning(
                "delivered claim %s could not be removed from inflight/ (%s)",
                item_name,
                type(exc).__name__,
            )

    def retry(self, item_name: str, payload: Mapping[str, Any]) -> None:
        """Return a claimed round to ready/ without its claim fields (see _release_claim)."""
        released = self._copy(payload)
        self._release_claim(released)
        self._move_to_ready(self.inflight_dir / item_name, released)

    def fail_inflight(
        self,
        item_name: str,
        reason: str,
        *,
        retryable: bool = False,
        delivery_patch: Mapping[str, Any] | None = None,
    ) -> Path:
        source = self.inflight_dir / item_name
        try:
            claimed = source.exists()
        except OSError as exc:
            # The claim cannot be inspected now, so nothing is moved: it stays in inflight/ and
            # the expired-claim reclaim decides about it.
            logger.warning(
                "claim %s not failed: cannot inspect inflight/ (%s)",
                item_name,
                type(exc).__name__,
            )
            return source
        if not claimed:
            source = self.ready_dir / item_name
        try:
            payload = json.loads(source.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, FileNotFoundError):
            # Not a JSON object, or absent from both queues: quarantined without a body.
            payload = {"delivery": {}}
        except OSError:
            # The body exists but cannot be read now. A quarantine record without it
            # would lose the round, so the record is kept for another attempt.
            return self._keep_unreadable(source)
        if not isinstance(payload, dict):
            payload = {"delivery": {}}
        delivery = payload.get("delivery")
        if not isinstance(delivery, dict):
            delivery = {}
        delivery["failure_reason"] = reason
        delivery["retryable"] = retryable
        # Promotion back to ready/ is bounded by attempt count and by the age
        # of the latest failure, so this timestamp is always refreshed. The
        # attempt ceiling stays the primary bound; the age catches records that
        # sat in failed/ without new attempts (e.g. a stop of the drain loop).
        delivery["failed_at"] = time.time()
        if delivery_patch:
            # Persist extra per-attempt metadata (e.g. attempts) into the
            # quarantine record so it is visible without replaying delivery.
            delivery.update(delivery_patch)
        payload["delivery"] = delivery
        target = self.failed_dir / item_name
        if not self._move(source, target, payload):
            return source
        self._clear_read_failure(source)
        return target

    def fail(
        self,
        item_name: str,
        reason: str,
        *,
        retryable: bool = False,
        delivery_patch: Mapping[str, Any] | None = None,
    ) -> Path:
        return self.fail_inflight(
            item_name, reason, retryable=retryable, delivery_patch=delivery_patch
        )

    def stats(self) -> SpoolStats:
        self._ensure()
        return SpoolStats(
            pending_capture=(
                len(list(self.pending_dir.glob("*.json")))
                + len(list((self.root / "completed-capture").glob("*.json")))
            ),
            ready_delivery=len(list(self.ready_dir.glob("*.json"))),
            inflight=len(list(self.inflight_dir.glob("*.json"))),
            failed=len(list(self.failed_dir.glob("*.json"))),
        )

    def note_delivery_failure(self, reason: str) -> None:
        """Persist a content-free operational diagnostic beside the durable queue.

        Best effort: it is called from error handlers, so a refused write is logged and
        not raised, and the error being handled is not replaced.
        """

        safe_reason = self._safe_key(str(reason).split(":", 1)[0])[:120]
        try:
            self._write(
                self.delivery_status_path,
                {"status": "pending", "reason": safe_reason, "updated_at": time.time()},
                check_queue_capacity=False,
            )
        except (OSError, SpoolPermissionError, SpoolFullError) as exc:
            logger.warning("delivery status not recorded (%s)", type(exc).__name__)

    def clear_delivery_failure(self) -> None:
        self.delivery_status_path.unlink(missing_ok=True)

    def note_plan_required(self) -> None:
        """Record that the server asked for a Cloud Flex package; delivery pauses.

        Best effort, like note_delivery_failure: a refused write is logged and not raised.
        """
        try:
            self._write(
                self.plan_required_path,
                {"reason": "plan_required", "updated_at": time.time()},
                check_queue_capacity=False,
            )
        except (OSError, SpoolPermissionError, SpoolFullError) as exc:
            logger.warning("plan-required marker not recorded (%s)", type(exc).__name__)

    def plan_required_since(self) -> float | None:
        """Return when the latest plan_required marker was written, or None."""
        try:
            payload = json.loads(self.plan_required_path.read_text(encoding="utf-8"))
            return float(payload["updated_at"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def clear_plan_required(self) -> None:
        self.plan_required_path.unlink(missing_ok=True)

    def capacity_reached(self) -> bool:
        """True when a round of the largest allowed size no longer fits (see _check_limits).

        _check_limits refuses a round that would push the queued bytes over max_bytes, so
        the round that decides whether the queue is full is one of max_payload_bytes.
        The check fires before the queue is completely full, not at the limit itself.
        """
        files = 0
        size = 0
        for directory in (self.pending_dir, self.ready_dir, self.inflight_dir):
            for path in directory.glob("*.json"):
                files += 1
                try:
                    size += path.stat().st_size
                except OSError:
                    continue
        return files >= self.max_files or size + self.max_payload_bytes > self.max_bytes

    def _return_unreadable(self, claimed: Path) -> None:
        """Hand back a claim whose record could not be read, unless reads keep failing."""
        if self._note_read_failure(claimed) >= DEFAULT_READ_FAILURE_MAX_ATTEMPTS:
            self._quarantine_unreadable(claimed, f"unreadable-{claimed.name}")
            return
        self._move_to_ready(claimed)

    def _move_to_ready(self, source: Path, envelope: Mapping[str, Any] | None = None) -> bool:
        """Move a record into ready/ (see _move)."""
        return self._move(source, self.ready_dir / source.name, envelope)

    def _move(
        self, source: Path, destination: Path, envelope: Mapping[str, Any] | None = None
    ) -> bool:
        """Move a record to destination with one rename, after rewriting its body in place.

        With an envelope, the new body replaces the record's own file through a temporary
        file, and only then is that file renamed to destination. The rename is the step that
        changes the queue, so no second copy exists that would need an unlink by name. Without
        an envelope the body cannot be read, and the file is renamed as it is. A record that is
        already gone is written to destination from the envelope.

        A step that fails with an OSError (a PermissionError from an antivirus lock on Windows,
        for one) or with a SpoolPermissionError or SpoolFullError leaves the record where it is,
        logs it and returns False: nothing is raised and there is still exactly one copy. A
        claim that stays in inflight/ is returned by the expired-claim reclaim once its TTL has
        passed and its body can be read. The caller holds transition_lock.
        """
        try:
            if envelope is None:
                source.replace(destination)
            elif source.exists():
                self._write(source, envelope, check_queue_capacity=False)
                source.replace(destination)
            else:
                self._write(destination, envelope, check_queue_capacity=False)
        except (OSError, SpoolPermissionError, SpoolFullError) as exc:
            logger.warning(
                "%s not moved from %s to %s (%s)",
                source.name,
                source.parent.name,
                destination.parent.name,
                type(exc).__name__,
            )
            return False
        return True

    def _keep_unreadable(self, source: Path) -> Path:
        """Keep a record whose body cannot be read and return the path where it now is.

        A claim is handed back to ready/ so the next pass reads it again. If that rename
        fails, the claim stays in inflight/ and the expired-claim reclaim picks it up.
        """
        if source.parent != self.inflight_dir:
            return source
        return self.ready_dir / source.name if self._move_to_ready(source) else source

    def _quarantine_unreadable(
        self, source: Path, target_name: str, reason: str = READ_FAILURE_REASON
    ) -> None:
        """Move a record that cannot be used into failed/ without changing its bytes.

        The bytes are moved untouched so they can still be recovered by hand, and the
        target name carries the reason because the content cannot be rewritten. An
        earlier quarantine file with the same name is never overwritten.
        """
        target = self.failed_dir / target_name
        if target.exists():
            target = self.failed_dir / f"{Path(target_name).stem}-{uuid4().hex[:8]}.json"
        if not self._move(source, target):
            return  # retried on the next pass
        self._clear_read_failure(source)
        self.note_delivery_failure(reason)

    def _claim_expired(self, path: Path, now: float, claimed_at: Any = None) -> bool:
        """True when the claim is older than the TTL by both claimed_at and mtime.

        A claim is live while either timestamp is recent: claimed_at is written when the
        claim is taken, and mtime is refreshed before pop_ready renames the record into
        inflight/ (the rename keeps that mtime) and when it writes the claim. A claimed_at
        that is missing, not a finite number, or more than one TTL ahead of now is ignored.
        A claimed_at that far ahead comes from a clock that has since been set back, and it
        would keep the claim alive until that clock catches up. An unreadable record has no
        claimed_at to read, so its mtime alone decides.
        """
        try:
            last_seen = path.stat().st_mtime
        except OSError:
            return False  # gone or locked: nothing to reclaim in this pass
        if claimed_at is not None:
            try:
                claimed = float(claimed_at)
            except (TypeError, ValueError):
                claimed = math.nan
            if math.isfinite(claimed) and claimed <= now + self.inflight_ttl_seconds:
                last_seen = max(last_seen, claimed)
        return now - last_seen >= self.inflight_ttl_seconds

    def _read_failures(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self.read_failures_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            str(key): entry
            for key, entry in raw.items()
            if self._is_read_failure_key(str(key))
            and isinstance(entry, dict)
            and isinstance(entry.get("count"), int)
            and entry["count"] > 0
            and isinstance(entry.get("last_at"), (int, float))
        }

    def _save_read_failures(self, failures: Mapping[str, Mapping[str, Any]]) -> None:
        # Keep counts only for records still queued, so a count cannot outlive a
        # record that left the queue by other means and bias a new one with the same name.
        live = {
            key: entry for key, entry in failures.items() if self._queued_record_exists(key)
        }
        if live:
            self._write(self.read_failures_path, live, check_queue_capacity=False)
        else:
            self.read_failures_path.unlink(missing_ok=True)

    @staticmethod
    def _is_read_failure_key(key: str) -> bool:
        # Keys without a queue prefix are the old name-only format: they are ignored
        # here and dropped by the next write.
        queue, separator, name = key.partition("/")
        return separator == "/" and bool(name) and queue in ("pending", "ready")

    def _read_failure_key(self, path: Path) -> str:
        """Name a queued record in read-failures.json as '<queue>/<name>'.

        A claimed round in inflight/ is still a ready round, so its count survives the
        claim and the hand-back. Equal names in pending/ and ready/ are different
        records and must not share one count.
        """
        queue = "pending" if path.parent == self.pending_dir else "ready"
        return f"{queue}/{path.name}"

    def _queued_record_exists(self, key: str) -> bool:
        queue, _, name = key.partition("/")
        directories = {
            "pending": (self.pending_dir,),
            "ready": (self.ready_dir, self.inflight_dir),
        }.get(queue, ())
        return any((directory / name).exists() for directory in directories)

    def _note_read_failure(self, path: Path) -> int:
        """Count one failed read of a queued record and return the counted total.

        A failure within READ_FAILURE_MIN_INTERVAL_SECONDS of the last counted one is not
        counted, so a burst of retries cannot quarantine a record on its own. The file
        is read and written under a lock, so two processes cannot lose each other's counts.
        It is called from read-error handlers: a refused save is logged, and the count of
        this pass is still returned.
        """
        from .platform import file_lock

        key = self._read_failure_key(path)
        count = 0
        try:
            with file_lock(self.read_failures_lock_path):
                failures = self._read_failures()
                now = time.time()
                entry = failures.get(key)
                count = 1
                if entry is not None:
                    elapsed = now - float(entry["last_at"])
                    if 0 <= elapsed < READ_FAILURE_MIN_INTERVAL_SECONDS:
                        return int(entry["count"])
                    count = int(entry["count"]) + 1
                failures[key] = {"count": count, "last_at": now}
                self._save_read_failures(failures)
        except (OSError, SpoolPermissionError, SpoolFullError) as exc:
            logger.warning("read failure of %s not recorded (%s)", path.name, type(exc).__name__)
        return count

    def _clear_read_failure(self, path: Path) -> None:
        if not self.read_failures_path.exists():
            return
        from .platform import file_lock

        key = self._read_failure_key(path)
        try:
            with file_lock(self.read_failures_lock_path):
                failures = self._read_failures()
                if failures.pop(key, None) is not None:
                    self._save_read_failures(failures)
        except (OSError, SpoolPermissionError, SpoolFullError) as exc:
            # Best effort: this also runs inside read-error handlers. A count that stays behind
            # is dropped by the next save once its record has left the queue.
            logger.warning(
                "read-failure count of %s not cleared (%s)", path.name, type(exc).__name__
            )


__all__ = [
    "FileSpool",
    "SpoolFullError",
    "SpoolPermissionError",
    "SpoolStats",
]
