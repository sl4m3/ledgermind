"""The public recall route. It carries requests to Core and answers back."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ledgermind_local.api.app import create_app
from ledgermind_local.api.context import create_context_router
from ledgermind_local.api.dependencies import Settings
from ledgermind_local.core_gateway import DomainRejectedError, TransientCoreError
from ledgermind_local.recall import RecallModels

CONTEXT = {
    "schema_version": 5,
    "retrieval_request_id": "request-1",
    "items": [
        {"value_id": "value-1", "content": "Порт 8080", "field_from_the_future": 1}
    ],
    "delivered_value_ids": ["value-1"],
    "memory_injection": {"text": "Порт 8080", "item_count": 1},
    "selection_diagnostics": {"mode": "reranked", "usage_status": "recorded"},
}


class Core:
    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.steps: list[dict[str, object]] = []
        self.request_ids: list[str] = []

    def advance_recall(self, request, *, request_id: str):
        self.steps.append(request["step"])
        self.request_ids.append(request_id)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def client(core: Core | None, **models: object) -> TestClient:
    app = FastAPI()
    app.include_router(
        create_context_router(
            lambda: "token",
            core,
            max_body_bytes=100_000,
            models=RecallModels(**models),  # type: ignore[arg-type]
        )
    )
    return TestClient(app)


def completed() -> dict[str, object]:
    return {
        "status": "completed",
        "context": {
            **CONTEXT,
            "selection_diagnostics": dict(CONTEXT["selection_diagnostics"]),
        },
    }


def test_the_request_and_the_answer_pass_through_unchanged() -> None:
    core = Core(completed())
    body = {
        "memory_space_id": "space",
        "query": "какой порт?",
        "limit": 500,
        "task_id": None,
        "field_from_the_future": ["kept"],
    }

    response = client(core).post(
        "/context/retrieve", json=body, headers={"X-Request-ID": "request-1"}
    )

    assert response.status_code == 200
    assert core.steps == [
        {"start": {"retrieval_request_id": "request-1", "request": body, "models": []}}
    ]
    assert core.request_ids == ["request-1"]
    answer = response.json()
    assert answer["selection_diagnostics"].pop("latency_ms") >= 0
    assert answer == CONTEXT
    assert response.headers["X-Request-ID"] == "request-1"


def test_every_request_gets_its_own_id() -> None:
    core = Core(completed(), completed())
    app = client(core)

    ids = [
        app.post("/context/retrieve", json={"query": "q"}).headers["X-Request-ID"]
        for _ in range(2)
    ]

    assert core.request_ids == ids
    assert len(set(ids)) == 2


def test_the_models_of_the_running_service_answer_core(tmp_path) -> None:
    class Runtime:
        def embed_recall_inputs(self, memory_space_id, inputs):
            assert memory_space_id == "space"
            return [[0.5]] * len(inputs), "embedder", "revision-a"

        retrieval_reranker = SimpleNamespace(
            score=lambda query, documents: [0.25] * len(documents)
        )

    def needs(**task: object) -> dict[str, object]:
        return {
            "status": "needs_models",
            "task": task,
            "continuation": {"memory_space_id": "space", "state": 1},
        }

    core = Core(
        needs(kind="embed", inputs=[{"text": "q", "role": "query"}]),
        needs(kind="rerank", queries=["q"], documents=["a", "b"]),
        completed(),
    )
    app = create_app(
        application=SimpleNamespace(runtime=Runtime(), core_gateway=core),  # type: ignore[arg-type]
        settings=Settings(database_path=tmp_path / "rounds.db", api_token="token"),
    )

    response = TestClient(app).post(
        "/context/retrieve",
        json={"memory_space_id": "space", "query": "q"},
        headers={"Authorization": "Bearer token"},
    )

    assert response.status_code == 200
    assert core.steps[0]["start"]["models"] == ["embed", "rerank"]
    assert [step["resume"]["result"] for step in core.steps[1:]] == [
        {
            "embeddings": {
                "vectors": [[0.5]],
                "model_id": "embedder",
                "model_version": "revision-a",
            }
        },
        {"scores": [[0.25, 0.25]]},
    ]


@pytest.mark.parametrize(
    ("answer", "status", "detail"),
    [
        (
            DomainRejectedError("INVALID_REQUEST", "query must not be empty"),
            422,
            {"code": "INVALID_REQUEST", "detail": "query must not be empty"},
        ),
        (
            TransientCoreError("Core is restarting"),
            503,
            {"code": "core_unavailable", "detail": "Core is restarting"},
        ),
        (
            {"status": "unavailable", "reason": "embedding profile is unavailable"},
            503,
            {"code": "core_unavailable", "detail": "embedding profile is unavailable"},
        ),
        (
            KeyError("a bug of ours"),
            503,
            {"code": "context_retrieval_failed", "detail": "context retrieval failed"},
        ),
    ],
)
def test_failures_reach_the_client_with_their_reason(answer, status, detail) -> None:
    response = client(Core(answer)).post("/context/retrieve", json={"query": "q"})

    assert response.status_code == status
    assert response.json()["detail"] == detail


def test_without_core_recall_is_unavailable() -> None:
    response = client(None).post("/context/retrieve", json={"query": "q"})

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "core_unavailable"


@pytest.mark.parametrize("body", [b"[1, 2]", b"{broken", b""])
def test_a_body_that_is_not_an_object_never_reaches_core(body: bytes) -> None:
    core = Core()

    response = client(core).post(
        "/context/retrieve", content=body, headers={"Content-Type": "application/json"}
    )

    assert response.status_code == 422
    assert core.steps == []


def test_a_body_of_another_type_is_refused() -> None:
    core = Core()

    response = client(core).post(
        "/context/retrieve",
        content=b'{"query": "q"}',
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code in {415, 422}
    assert core.steps == []


def test_injection_event_receipt_is_idempotent_and_distinct_from_selection() -> None:
    core = Core()
    payload = {
        "event_id": "event-1",
        "retrieval_request_id": "retrieval-1",
        "memory_space_id": "space",
        "session_id": "session",
        "stage": "hook_returned_assumed_visible",
        "value_ids": ["value-1"],
    }
    app = client(core)

    first = app.post("/context/injection-events", json=payload)
    second = app.post("/context/injection-events", json=payload)

    assert first.status_code == second.status_code == 202
    assert (
        first.json() == second.json() == {"status": "accepted", "event_id": "event-1"}
    )
    assert core.steps == []
