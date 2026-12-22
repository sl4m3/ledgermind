"""Local's part of a recall: run the models Core asks for.

Core owns the whole recall: what a request may contain, what to search for, how
to rank it and what to deliver. It makes no model calls itself, so it stops
whenever it needs one and says which texts to run. This module runs them and
hands the raw result back.

A rule about memory never belongs here: Cloud would not get it. It belongs in
Core, in ``contours/retrieval``.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol, TypeAlias

from ledgermind_local.inference.retrieval_reranker import ApiReranker, Reranker

logger = logging.getLogger(__name__)

RECALL_SCHEMA_VERSION = 1

# (memory space, inputs of the task) -> (vectors, model id, model version)
EmbedInputs: TypeAlias = Callable[
    [str, Sequence[Mapping[str, str]]], tuple[Sequence[Sequence[float]], str, str]
]


class RecallGateway(Protocol):
    """The one Core operation a recall consists of."""

    def advance_recall(
        self, request: Mapping[str, Any], *, request_id: str
    ) -> dict[str, Any]: ...


class RecallModels:
    """The models this installation has."""

    def __init__(
        self, *, embed: EmbedInputs | None = None, reranker: Reranker | None = None
    ) -> None:
        self._embed = embed
        self._reranker = reranker

    @property
    def names(self) -> list[str]:
        available = {"embed": self._embed, "rerank": self._reranker}
        return [name for name, model in available.items() if model is not None]

    def run(self, task: Mapping[str, Any], memory_space_id: str) -> dict[str, Any]:
        """Run one task. What a failure means for the recall is Core's decision."""

        try:
            if task["kind"] == "embed":
                return self._run_embed(task["inputs"], memory_space_id)
            return self._run_rerank(task["queries"], task["documents"])
        except Exception as exc:  # noqa: BLE001 - any failure is an answer to Core
            logger.warning(
                "recall model failed: task=%s error=%s: %s",
                task.get("kind"),
                type(exc).__name__,
                str(exc)[:240],
            )
            return {"failed": type(exc).__name__}

    def _run_embed(
        self, inputs: Sequence[Mapping[str, str]], memory_space_id: str
    ) -> dict[str, Any]:
        assert self._embed is not None
        vectors, model_id, model_version = self._embed(memory_space_id, inputs)
        return {
            "embeddings": {
                "vectors": [list(vector) for vector in vectors],
                "model_id": model_id,
                "model_version": model_version,
            }
        }

    def _run_rerank(self, queries: list[str], documents: list[str]) -> dict[str, Any]:
        scores = self._score(queries, documents)
        if not all(math.isfinite(score) for row in scores for score in row):
            raise ValueError("reranker scores must be finite")
        return {"scores": scores}

    def _score(self, queries: list[str], documents: list[str]) -> list[list[float]]:
        reranker = self._reranker
        assert reranker is not None

        def score(query: str) -> list[float]:
            return reranker.score(query, documents)

        # A remote service takes several queries at once; a local model does not.
        if isinstance(reranker, ApiReranker) and len(queries) > 1:
            try:
                with ThreadPoolExecutor(max_workers=len(queries)) as executor:
                    return list(executor.map(score, queries))
            except Exception as exc:  # noqa: BLE001 - e.g. a limit on parallel calls
                logger.warning(
                    "parallel rerank failed (%s); repeating one by one",
                    type(exc).__name__,
                )
        return [score(query) for query in queries]


def run_recall(
    gateway: RecallGateway,
    models: RecallModels,
    request: Mapping[str, Any],
    *,
    request_id: str,
) -> dict[str, Any]:
    """Pass the client's request to Core and run its models until it answers."""

    step: dict[str, Any] = {
        "start": {
            "retrieval_request_id": request_id,
            "request": request,
            "models": models.names,
        }
    }
    while True:
        answer = gateway.advance_recall(
            {"schema_version": RECALL_SCHEMA_VERSION, "step": step},
            request_id=request_id,
        )
        if answer["status"] != "needs_models":
            return answer
        continuation = answer["continuation"]
        result = models.run(answer["task"], continuation["memory_space_id"])
        step = {"resume": {"continuation": continuation, "result": result}}


__all__ = ["EmbedInputs", "RecallGateway", "RecallModels", "run_recall"]
