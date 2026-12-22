from __future__ import annotations

import pytest
from ledgermind_inference.profiles import InferenceProfile

from ledgermind_local import bootstrap
from ledgermind_local.bootstrap import LocalRuntime


@pytest.fixture
def calls(monkeypatch) -> list[tuple[tuple[str, ...], str | None]]:
    """Fake embedding service: the texts and model role of every call."""

    recorded: list[tuple[tuple[str, ...], str | None]] = []

    class Vectorizer:
        dimension = 2
        fingerprint = "sha256:fake"

        def encode(self, texts, *, role=None):
            recorded.append((tuple(texts), role))
            return [[float(len(text)), float(len(recorded))] for text in texts]

        def close(self) -> None:
            pass

    profile = InferenceProfile(
        profile_id="fixture",
        base_url="http://127.0.0.1:1/v1",
        model="fixture-model",
        secret_ref="fixture-secret",
    )

    class Resolver:
        def __init__(self, database_path) -> None:
            pass

        def resolve_profile(self, memory_space_id, slot):
            assert memory_space_id == "space"
            return profile

    monkeypatch.setattr(bootstrap, "DatabaseBackedProfileResolver", Resolver)
    monkeypatch.setattr(
        bootstrap,
        "_build_runtime_vectorizer_factory",
        lambda config, priority=None: lambda: Vectorizer(),
    )
    return recorded


@pytest.fixture
def runtime() -> LocalRuntime:
    runtime = object.__new__(LocalRuntime)
    runtime.database_path = "/tmp/fixture.db"
    runtime.config = None
    return runtime


def test_the_texts_of_one_recall_are_embedded_in_one_call(calls, runtime) -> None:
    vectors, model_id, model_version = runtime.embed_recall_inputs(
        "space",
        [{"text": "a", "role": "query"}, {"text": "bb", "role": "query"}],
    )

    assert calls == [(("a", "bb"), "query")]
    assert vectors == [(1.0, 1.0), (2.0, 1.0)]
    assert model_id == "fixture-model"
    assert model_version.startswith("sha256:")


def test_values_and_objects_are_separate_calls_in_the_order_core_asked(
    calls, runtime
) -> None:
    vectors, _, _ = runtime.embed_recall_inputs(
        "space",
        [
            {"text": "a", "role": "query"},
            {"text": "a", "role": "object_query"},
            {"text": "bb", "role": "query"},
        ],
    )

    assert calls == [(("a", "bb"), "query"), (("a",), "query")]
    assert vectors == [(1.0, 1.0), (1.0, 2.0), (2.0, 1.0)]


def test_a_role_this_version_does_not_know_is_an_error(calls, runtime) -> None:
    with pytest.raises(KeyError):
        runtime.embed_recall_inputs("space", [{"text": "a", "role": "passage"}])
    assert calls == []
