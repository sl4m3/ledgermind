"""Local's part of a recall: run the models Core asks for and decide nothing."""

from __future__ import annotations

import threading

import pytest

from ledgermind_local.inference.retrieval_reranker import ApiReranker
from ledgermind_local.recall import RecallModels, run_recall

CONTINUATION = {"memory_space_id": "space-of-core", "state": {"anything": [1, None]}}
COMPLETED = {"status": "completed", "context": {"items": []}}


class Core:
    """Gives the prepared answers in turn and keeps the steps it was asked for."""

    def __init__(self, *answers: dict[str, object]) -> None:
        self.answers = list(answers)
        self.steps: list[object] = []

    def advance_recall(self, request, *, request_id: str):
        assert request["schema_version"] == 1
        assert request_id == "request-1"
        self.steps.append(request["step"])
        return self.answers.pop(0)


def needs(kind: str, **task: object) -> dict[str, object]:
    return {
        "status": "needs_models",
        "task": {"kind": kind, **task},
        "continuation": CONTINUATION,
    }


class Reranker:
    def score(self, query: str, documents: list[str]) -> list[float]:
        return [float(len(query)), *(0.5 for _ in documents[1:])]


def embed(memory_space_id: str, inputs):
    assert memory_space_id == "space-of-core"
    return (
        [[float(len(item["text"])), 1.0] for item in inputs],
        "embedder",
        "revision-a",
    )


def test_the_request_reaches_core_as_it_came() -> None:
    body = {
        "memory_space_id": "space",
        "query": "port",
        "limit": -5,
        "project_id": None,
        "field_from_the_future": {"kept": True},
    }
    core = Core(COMPLETED)

    answer = run_recall(core, RecallModels(), body, request_id="request-1")

    assert answer == COMPLETED
    assert core.steps == [
        {"start": {"retrieval_request_id": "request-1", "request": body, "models": []}}
    ]


@pytest.mark.parametrize(
    ("models", "names"),
    [
        (RecallModels(), []),
        (RecallModels(embed=embed), ["embed"]),
        (RecallModels(reranker=Reranker()), ["rerank"]),
        (RecallModels(embed=embed, reranker=Reranker()), ["embed", "rerank"]),
    ],
)
def test_core_is_told_which_models_this_installation_has(models, names) -> None:
    core = Core(COMPLETED)

    run_recall(core, models, {}, request_id="request-1")

    assert core.steps[0]["start"]["models"] == names


def test_models_run_until_core_has_its_answer() -> None:
    core = Core(
        needs("embed", inputs=[{"text": "ab", "role": "query"}]),
        needs("rerank", queries=["q", "query"], documents=["one", "two"]),
        COMPLETED,
    )

    answer = run_recall(
        core,
        RecallModels(embed=embed, reranker=Reranker()),
        {},
        request_id="request-1",
    )

    assert answer == COMPLETED
    assert core.steps[1:] == [
        {
            "resume": {
                "continuation": CONTINUATION,
                "result": {
                    "embeddings": {
                        "vectors": [[2.0, 1.0]],
                        "model_id": "embedder",
                        "model_version": "revision-a",
                    }
                },
            }
        },
        {
            "resume": {
                "continuation": CONTINUATION,
                "result": {"scores": [[1.0, 0.5], [5.0, 0.5]]},
            }
        },
    ]


def test_a_failed_model_is_reported_to_core_and_never_raised() -> None:
    def broken_embed(memory_space_id: str, inputs):
        raise TimeoutError("embedding service is silent")

    class BrokenReranker:
        def score(self, query: str, documents: list[str]) -> list[float]:
            raise RuntimeError("reranker API request failed")

    core = Core(
        needs("embed", inputs=[{"text": "ab", "role": "query"}]),
        needs("rerank", queries=["q"], documents=["one"]),
        COMPLETED,
    )

    run_recall(
        core,
        RecallModels(embed=broken_embed, reranker=BrokenReranker()),
        {},
        request_id="request-1",
    )

    assert [step["resume"]["result"] for step in core.steps[1:]] == [
        {"failed": "TimeoutError"},
        {"failed": "RuntimeError"},
    ]


@pytest.mark.parametrize("score", [float("nan"), float("inf")])
def test_scores_that_json_cannot_carry_are_a_failure(score: float) -> None:
    class Overflowing:
        def score(self, query: str, documents: list[str]) -> list[float]:
            return [score]

    core = Core(needs("rerank", queries=["q"], documents=["one"]), COMPLETED)

    run_recall(core, RecallModels(reranker=Overflowing()), {}, request_id="request-1")

    assert core.steps[1]["resume"]["result"] == {"failed": "ValueError"}


class ParallelApi(ApiReranker):
    """Answers only when every query of the task is in flight at once."""

    def __init__(self, parties: int, *, fails_together: bool = False) -> None:
        super().__init__("https://example.test/rerank", "", "model", timeout_seconds=1)
        self.meeting = threading.Barrier(parties)
        self.fails_together = fails_together
        self.calls = 0
        self.lock = threading.Lock()

    def score(self, query: str, documents: list[str]) -> list[float]:
        with self.lock:
            self.calls += 1
        if self.meeting.broken:
            return [float(len(query))]
        self.meeting.wait(timeout=5)
        if self.fails_together:
            self.meeting.abort()
            raise RuntimeError("too many requests at once")
        return [float(len(query))]


def test_an_api_scores_the_queries_together_and_keeps_their_order() -> None:
    task = {"kind": "rerank", "queries": ["aaa", "b", "cc"], "documents": ["one"]}

    result = RecallModels(reranker=ParallelApi(3)).run(task, "space")

    assert result == {"scores": [[3.0], [1.0], [2.0]]}


def test_an_api_that_refuses_parallel_queries_gets_them_one_by_one() -> None:
    task = {"kind": "rerank", "queries": ["aaa", "b"], "documents": ["one"]}
    api = ParallelApi(2, fails_together=True)

    result = RecallModels(reranker=api).run(task, "space")

    assert result == {"scores": [[3.0], [1.0]]}
    assert api.calls == 4


def test_a_local_model_gets_one_query_at_a_time() -> None:
    class Worker:
        def __init__(self) -> None:
            self.busy = threading.Lock()

        def score(self, query: str, documents: list[str]) -> list[float]:
            assert self.busy.acquire(blocking=False), "two queries at once"
            try:
                threading.Event().wait(0.01)
                return [float(len(query))]
            finally:
                self.busy.release()

    task = {"kind": "rerank", "queries": ["aaa", "b", "cc"], "documents": ["one"]}

    result = RecallModels(reranker=Worker()).run(task, "space")

    assert result == {"scores": [[3.0], [1.0], [2.0]]}
