from __future__ import annotations

from pathlib import Path
from typing import cast

from ledgermind_integrations.runtime.delivery import DeliveryWorker, RoundSubmitter
from ledgermind_integrations.runtime.spool import FileSpool


class CountingClient:
    def __init__(self) -> None:
        self.submitted: list[str] = []

    def submit_round(self, payload: dict[str, object]) -> dict[str, object]:
        self.submitted.append(str(payload["idempotency_key"]))
        return {"status": "accepted"}


def test_run_once_hands_back_the_claims_the_budget_cannot_cover(tmp_path: Path) -> None:
    spool = FileSpool(tmp_path / "spool")
    for key in ("a", "b", "c"):
        spool.enqueue_ready(key, {"idempotency_key": key, "schema_version": 2})
    client = CountingClient()
    budget_steps = iter([True, False])
    worker = DeliveryWorker(spool, cast(RoundSubmitter, client))

    worker.run_once(limit=10, may_start=lambda: next(budget_steps))

    # The round that started in budget is sent; the other two stay queued, not lost.
    assert client.submitted == ["a"]
    worker.run_once(limit=10)
    assert client.submitted == ["a", "b", "c"]
