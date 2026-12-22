"""Outcomes queued by releases before Core recorded usage itself.

An upgrade can find such rows in the outbox. They have to reach Core exactly
once, with the time the values were shown.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from pathlib import Path

from ledgermind_local.core_gateway.contracts import (
    RecordRetrievalOutcomeCommand,
    TransientCoreError,
)
from ledgermind_local.persistence import (
    SQLiteUnitOfWork,
    open_sqlite_connection,
    rounds_migrations,
)
from ledgermind_local.persistence.raw_round_repository import SQLiteRawRoundRepository
from ledgermind_local.scheduler.core_command_worker import CoreCommandWorker


def database(tmp_path: Path) -> Path:
    path = tmp_path / "rounds.db"
    connection = open_sqlite_connection(path)
    rounds_migrations.apply_migrations(connection)
    connection.close()
    return path


def outcome(*, request_id="http-1", value_id="v1"):
    return RecordRetrievalOutcomeCommand(
        request_id=request_id,
        retrieval_request_id="retrieval-1",
        candidate_value_ids=(value_id, "v2"),
        delivered_value_ids=(value_id,),
    )


def queue(
    path: Path, memory_space_id: str, command: RecordRetrievalOutcomeCommand
) -> str:
    """Leave a row the way the earlier release did."""

    payload = json.dumps(command.to_payload(), sort_keys=True, separators=(",", ":"))
    request = hashlib.sha256(command.retrieval_request_id.encode()).hexdigest()
    with SQLiteUnitOfWork(path, write_transaction=True) as uow:
        stored = uow.raw_rounds.create_core_command(
            command_id=str(uuid.uuid4()),
            command_type="record_retrieval_outcome",
            memory_space_id=memory_space_id,
            idempotency_key="retrieval-usage:" + request,
            payload_json=payload,
            payload_digest="sha256:" + hashlib.sha256(payload.encode()).hexdigest(),
        )
        uow.commit()
    return stored.command_id


class Gateway:
    def __init__(self, failures=0):
        self.failures = failures
        self.outcomes = []
        self.committed = set()

    def record_retrieval_outcome(self, command):
        self.outcomes.append(command)
        self.committed.add(command.retrieval_request_id)
        if self.failures:
            self.failures -= 1
            raise TransientCoreError("simulated lost acknowledgement after Core commit")


def test_restart_delivers_original_event_time_and_no_duplicate_work(tmp_path):
    path, gateway = database(tmp_path), Gateway()
    command_id = queue(path, "space", outcome())
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE core_commands SET created_at='2026-01-01T00:00:00+00:00'"
        )
    worker = CoreCommandWorker(database_path=path, gateway=gateway)
    assert worker.process_once().status == "completed"
    assert worker.process_once() is None
    assert gateway.outcomes[0].request_id == command_id
    assert gateway.outcomes[0].created_at == "2026-01-01T00:00:00+00:00"
    assert gateway.outcomes[0].candidate_value_ids == ("v1", "v2")
    assert gateway.outcomes[0].delivered_value_ids == ("v1",)


def test_lost_core_acknowledgement_replays_without_losing_event(tmp_path):
    path, gateway = database(tmp_path), Gateway(failures=1)
    queue(path, "space", outcome())
    worker = CoreCommandWorker(
        database_path=path, gateway=gateway, retry_delay_seconds=0
    )
    assert worker.process_once().status == "retry_wait"
    assert worker.process_once().status == "completed"
    assert len(gateway.outcomes) == 2
    assert len(gateway.committed) == 1
    assert gateway.outcomes[0] == gateway.outcomes[1]


def test_restart_reclaims_expired_lease(tmp_path):
    path, gateway = database(tmp_path), Gateway()
    queue(path, "space", outcome())
    connection = open_sqlite_connection(path)
    claimed = SQLiteRawRoundRepository(connection).claim_core_command(
        worker_id="crashed"
    )
    assert claimed is not None
    connection.execute(
        "UPDATE core_commands SET lease_expires_at='2000-01-01T00:00:00+00:00'"
    )
    connection.commit()
    connection.close()
    result = CoreCommandWorker(
        database_path=path, gateway=gateway, worker_id="recovered"
    ).process_once()
    assert result.status == "completed"


def test_exhausted_retries_keep_the_event_and_error(tmp_path):
    path, gateway = database(tmp_path), Gateway(failures=9)
    queue(path, "space", outcome())
    worker = CoreCommandWorker(
        database_path=path, gateway=gateway, max_attempts=2, retry_delay_seconds=0
    )
    assert worker.process_once().status == "retry_wait"
    assert worker.process_once().status == "failed"
    with sqlite3.connect(path) as connection:
        row = connection.execute(
            "SELECT status,attempts,payload_json,last_error_code FROM core_commands"
        ).fetchone()
        assert row[0:2] == ("failed", 2)
        assert "retrieval-1" in row[2] and row[3] == "core_delivery_error"


def test_invalid_outcome_is_rejected_not_interpreted_as_delivery(tmp_path):
    path, gateway = database(tmp_path), Gateway()
    queue(path, "space", outcome())
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE core_commands SET payload_json='{}'")
    result = CoreCommandWorker(database_path=path, gateway=gateway).process_once()
    assert result.status == "rejected"
    assert not gateway.outcomes
