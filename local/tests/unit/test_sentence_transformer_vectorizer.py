from __future__ import annotations

from pathlib import Path

from ledgermind_local.inference.sentence_transformer_vectorizer import (
    SentenceTransformerVectorizer,
)


class _Rows(list[list[float]]):
    def tolist(self) -> list[list[float]]:
        return list(self)


class _Tokenizer:
    def encode(self, text: str, *, add_special_tokens: bool = True) -> list[int]:
        assert add_special_tokens is True
        return [0] * len(text)


class _Model:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.batch_sizes: list[int | None] = []
        self.tokenizer = _Tokenizer()

    def get_sentence_embedding_dimension(self) -> int:
        return 3

    def encode_query(self, texts: list[str], **kwargs: object) -> _Rows:
        self.calls.append(("query", texts))
        self.batch_sizes.append(kwargs.get("batch_size"))  # type: ignore[arg-type]
        return _Rows([[1.0, 2.0, 3.0] for _ in texts])

    def encode_document(self, texts: list[str], **kwargs: object) -> _Rows:
        self.calls.append(("passage", texts))
        self.batch_sizes.append(kwargs.get("batch_size"))  # type: ignore[arg-type]
        return _Rows([[3.0, 2.0, 1.0] for _ in texts])


def test_sentence_transformer_vectorizer_preserves_query_passage_roles(
    tmp_path: Path,
) -> None:
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    model = _Model()
    vectorizer = SentenceTransformerVectorizer(
        model_path=tmp_path,
        device="cpu",
        expected_dimension=3,
        model_builder=lambda _path, _device: model,
    )

    assert vectorizer.encode(["find"], role="query") == [[1.0, 2.0, 3.0]]
    assert vectorizer.encode(["knowledge"], role="passage") == [[3.0, 2.0, 1.0]]
    assert model.calls == [("query", ["find"]), ("passage", ["knowledge"])]


def test_sentence_transformer_vectorizer_keeps_each_batch_within_its_token_budget(
    tmp_path: Path,
) -> None:
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    model = _Model()
    budget = 5000
    vectorizer = SentenceTransformerVectorizer(
        model_path=tmp_path,
        device="cpu",
        expected_dimension=3,
        forward_token_budget=budget,
        model_builder=lambda _path, _device: model,
    )
    short, long = "short", "x" * 1000

    vectorizer.encode([short] * 8, role="passage")
    assert model.batch_sizes == [8]
    vectorizer.encode([short] * 8 + [long], role="passage")
    vectorizer.encode([long] * 8, role="passage")

    batches = [texts for _role, texts in model.calls]
    assert model.batch_sizes == [len(texts) for texts in batches]
    assert sum(model.batch_sizes) == 8 + 9 + 8
    # Every text of a batch is padded to the longest one.
    assert max(len(texts) * max(map(len, texts)) for texts in batches) <= budget


def test_sentence_transformer_vectorizer_reads_a_text_over_the_model_window_whole(
    tmp_path: Path,
) -> None:
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    model = _Model()
    vectorizer = SentenceTransformerVectorizer(
        model_path=tmp_path,
        device="cpu",
        expected_dimension=3,
        max_seq_length=10,
        model_builder=lambda _path, _device: model,
    )
    text = "abcdefghijklmnopqrstuvwxy"

    vectors = vectorizer.encode([text], role="passage")

    pieces = [piece for _role, texts in model.calls for piece in texts]
    assert "".join(pieces) == text
    assert max(map(len, pieces)) <= 10
    assert len(vectors) == 1
    assert vectorizer.truncated_texts == 0
