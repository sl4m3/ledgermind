"""The recall operation between Local and a running Core process."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import ledgermind_inference
import ledgermind_protocol
import pytest

import ledgermind_local
from ledgermind_local.core_gateway import (
    CoreCapabilityError,
    DomainRejectedError,
    ProcessCoreGateway,
    TransientCoreError,
)
from ledgermind_local.core_gateway.supervisor import CoreSupervisor
from ledgermind_local.recall import RecallModels, run_recall

FAKE_CORE = Path(__file__).resolve().parents[2] / "fixtures" / "fake_core_process.py"
SOURCES = [
    Path(package.__path__[0]).parent
    for package in (ledgermind_local, ledgermind_protocol, ledgermind_inference)
]


def supervisor(tmp_path: Path, *arguments: str) -> CoreSupervisor:
    paths = [part for source in SOURCES for part in ("--python-path", str(source))]
    return CoreSupervisor(
        [sys.executable, str(FAKE_CORE), *paths, *arguments],
        core_data_dir=tmp_path,
        semantic_language="en",
        startup_timeout_seconds=20,
        # Core runs in a sandbox that shows it only what is named here.
        runtime_paths=[sys.prefix, sys.base_prefix, FAKE_CORE.parent, *SOURCES],
    )


@pytest.fixture
def core(tmp_path: Path) -> Iterator[CoreSupervisor]:
    process = supervisor(tmp_path)
    try:
        yield process
    finally:
        process.close()


def start(request: dict[str, object], *models: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "step": {
            "start": {
                "retrieval_request_id": "request-1",
                "request": request,
                "models": list(models),
            }
        },
    }


def test_a_recall_runs_through_a_core_process(core: CoreSupervisor) -> None:
    asked: list[object] = []

    def embed(memory_space_id, inputs):
        asked.append((memory_space_id, inputs))
        return [[0.25, 0.5]], "embedder", "revision-a"

    answer = run_recall(
        ProcessCoreGateway(core, required_capabilities=("object_facet",)),
        RecallModels(embed=embed),
        {"memory_space_id": "space", "query": "какой порт?"},
        request_id="request-1",
    )

    assert asked == [("space", [{"text": "какой порт?", "role": "query"}])]
    assert answer["status"] == "completed"
    assert answer["context"]["retrieval_request_id"] == "request-1"


def test_a_request_core_refuses_is_a_rejection(core: CoreSupervisor) -> None:
    with pytest.raises(DomainRejectedError) as error:
        ProcessCoreGateway(core).advance_recall(
            start({"memory_space_id": "space"}), request_id="request-1"
        )

    assert error.value.code == "INVALID_REQUEST"
    assert "query" in error.value.detail


@pytest.mark.parametrize(
    ("query", "request_id"),
    [
        ("half of a pair: \ud83d", "request-1"),
        (float("nan"), "request-1"),
        ("port", " "),
    ],
)
def test_a_request_that_cannot_be_sent_leaves_core_running(
    core: CoreSupervisor, query: object, request_id: str
) -> None:
    gateway = ProcessCoreGateway(core)
    assert gateway.health().healthy
    process = core._process

    with pytest.raises(DomainRejectedError) as error:
        gateway.advance_recall(
            start({"memory_space_id": "space", "query": query}), request_id=request_id
        )

    assert error.value.code == "INVALID_REQUEST"
    assert gateway.health().healthy
    assert core._process is process


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"status": "later"},
        {"status": "completed"},
        {"status": "unavailable"},
        {"status": "needs_models", "task": {"kind": "embed"}},
        {"status": "needs_models", "task": None, "continuation": {}},
    ],
)
def test_an_answer_outside_the_contract_is_a_core_failure(answer) -> None:
    class Supervisor:
        def request(self, operation, payload, *, request_id):
            assert operation == "advance_recall"
            return answer

    gateway = ProcessCoreGateway(Supervisor())  # type: ignore[arg-type]
    with pytest.raises(TransientCoreError, match="malformed"):
        gateway.advance_recall(start({}), request_id="request-1")


def test_a_core_without_the_operation_is_refused_at_start(tmp_path: Path) -> None:
    with pytest.raises(CoreCapabilityError) as error:
        ProcessCoreGateway(
            supervisor(tmp_path, "--missing-operation", "advance_recall"),
            required_capabilities=("object_facet",),
        )

    assert error.value.missing_operations == ("advance_recall",)
