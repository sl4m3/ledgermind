from __future__ import annotations

import os
import time

import pytest

from ledgermind_local.config import RerankerConfig
from ledgermind_local.inference.retrieval_reranker import (
    ApiReranker,
    QwenWorkerReranker,
)


def test_api_reranker_restores_provider_order_to_input_order(monkeypatch) -> None:
    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "results": [
                    {"index": 1, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.2},
                ]
            }

    captured: dict[str, object] = {}

    def post(url: str, **kwargs: object) -> Response:
        captured.update({"url": url, **kwargs})
        return Response()

    monkeypatch.setattr("httpx.post", post)
    scorer = ApiReranker(
        "https://reranker.example/v1/rerank", "secret", "rerank-model",
        timeout_seconds=10,
    )

    assert scorer.score("query", ["first", "second"]) == [0.2, 0.9]
    assert captured["url"] == "https://reranker.example/v1/rerank"
    assert captured["json"] == {
        "model": "rerank-model",
        "query": "query",
        "documents": ["first", "second"],
        "top_n": 2,
    }


def test_api_reranker_rejects_partial_provider_response(monkeypatch) -> None:
    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"results": [{"index": 0, "relevance_score": 0.9}]}

    monkeypatch.setattr("httpx.post", lambda *_args, **_kwargs: Response())
    scorer = ApiReranker(
        "https://reranker.example/v1/rerank", "secret", "rerank-model",
        timeout_seconds=10,
    )
    with pytest.raises(ValueError, match="incomplete"):
        scorer.score("query", ["first", "second"])


def test_api_reranker_supports_nvidia_reranking_envelope(monkeypatch) -> None:
    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"rankings": [{"index": 0, "logit": 1.5}]}

    captured: dict[str, object] = {}

    def post(_url: str, **kwargs: object) -> Response:
        captured.update(kwargs)
        return Response()

    monkeypatch.setattr("httpx.post", post)
    scorer = ApiReranker(
        "https://ai.api.nvidia.com/v1/retrieval/nvidia/reranking",
        "secret",
        "nvidia/reranker",
        timeout_seconds=10,
    )
    assert scorer.score("query", ["document"]) == [1.5]
    assert captured["json"] == {
        "model": "nvidia/reranker",
        "query": {"text": "query"},
        "passages": [{"text": "document"}],
    }


def _fake_worker(connection: object, model_path: str, device: str) -> None:
    del model_path, device
    connection.send(("ready", None))
    while True:
        query, documents = connection.recv()
        if query is None:
            connection.send(("counts", [len(text) for text in documents]))
        elif query == "hang":
            time.sleep(3)
        elif query == "slow":
            time.sleep(0.3)
            connection.send(("scores", [1.0 for _ in documents]))
        elif query == "exit":
            connection.close()
            return
        else:
            connection.send(("scores", [float(index) for index, _ in enumerate(documents)]))


def test_reranker_requires_explicit_local_model_when_enabled() -> None:
    assert not RerankerConfig().enabled
    try:
        RerankerConfig(enabled=True, device="cuda")
    except ValueError as exc:
        assert "model_path" in str(exc)
    else:
        raise AssertionError("missing local model path was accepted")


def test_local_reranker_runtime_config_is_gpu_only() -> None:
    with pytest.raises(ValueError, match="LEGACY_CPU_RERANKER"):
        RerankerConfig(enabled=True, device="cpu")
    with pytest.raises(ValueError, match="cuda or rocm"):
        RerankerConfig(mode="local", model_path="/m", runtime_path="/r")
    local = RerankerConfig(mode="local", model_path="/m", runtime_path="/r", device="rocm")
    assert local.device == "rocm"
    assert local.startup_timeout_seconds > 0 and local.score_timeout_seconds > 0


def test_legacy_cpu_device_is_dropped_for_disabled_and_api_rerankers() -> None:
    # 5.0.x wrote device="cpu" into every local-config.json; it must keep loading.
    assert RerankerConfig(mode="disabled", device="cpu").device is None
    api = RerankerConfig(
        mode="api",
        device="cpu",
        endpoint="https://openrouter.ai/api/v1/rerank",
        model="nvidia/nemotron-3.5-rerank-8b:free",
        secret_ref="reranker-default",
    )
    assert api.device is None


def test_cpu_worker_default_wait_is_unlimited_and_dead_worker_is_detected() -> None:
    worker = QwenWorkerReranker("unused", "cpu", worker_target=_fake_worker)
    try:
        assert worker.startup_timeout is None
        assert worker.score_timeout is None
        assert worker.score("slow", ["a"]) == [1.0]
        with pytest.raises((EOFError, RuntimeError)):
            worker.score("exit", ["a"])
        assert worker.score("ok", ["a"]) == [0.0]
    finally:
        worker.close()


def test_worker_timeout_terminates_child_and_next_request_recovers() -> None:
    worker = QwenWorkerReranker(
        "unused", "cpu", startup_timeout=2, score_timeout=0.2,
        worker_target=_fake_worker,
    )
    try:
        assert worker.score("ok", ["a", "b"]) == [0.0, 1.0]
        assert worker.count_tokens("abc") == 3
        try:
            worker.score("hang", ["a"])
        except TimeoutError:
            pass
        else:
            raise AssertionError("hung worker did not time out")
        assert worker.score("ok", ["a"]) == [0.0]
    finally:
        worker.close()


@pytest.mark.skipif(
    not os.environ.get("LEDGERMIND_TEST_QWEN_SNAPSHOT"),
    reason="requires a predownloaded pinned local model",
)
def test_real_local_qwen_worker_without_provider_calls() -> None:
    worker = QwenWorkerReranker(
        os.environ["LEDGERMIND_TEST_QWEN_SNAPSHOT"], "cpu",
        runtime_path=os.environ.get("LEDGERMIND_TEST_RERANKER_RUNTIME"),
    )
    try:
        scores = worker.score("release procedure", [
            "object: Release\nfacet: procedure\ncontent: Run checks before publish.",
        ])
        assert len(scores) == 1
        assert 0 <= scores[0] <= 1
    finally:
        worker.close()
