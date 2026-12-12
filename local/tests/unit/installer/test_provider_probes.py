from __future__ import annotations

import json

import httpx
import pytest

from ledgermind_local.installer.errors import ProviderProbeError
from ledgermind_local.installer.models import (
    EmbeddingApiConfig,
    GenerationConfig,
    RerankerApiConfig,
)
from ledgermind_local.installer.profiles.generation import build_generation_profiles
from ledgermind_local.installer.profiles.probes import (
    discover_embedding_dimensions,
    probe_embedding_api,
    probe_generation,
    probe_reranker_api,
)


def _config() -> GenerationConfig:
    return GenerationConfig(
        endpoint="https://provider.example/v1",
        token="secret",
        model="strict-model",
    )


def test_installer_generation_probe_uses_strict_schema_and_verifies_shape() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "strict-model",
                "choices": [
                    {
                        "message": {
                            "content": '{"schema_version":1,"state":"ok","items":[1]}'
                        }
                    }
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = probe_generation(_config(), token="secret", client=client)

    assert seen["response_format"]["type"] == "json_schema"  # type: ignore[index]
    assert seen["max_tokens"] == 256
    schema = seen["response_format"]["json_schema"]["schema"]  # type: ignore[index]
    assert schema["additionalProperties"] is False  # type: ignore[index]
    assert schema["properties"]["state"]["enum"] == ["ok"]  # type: ignore[index]
    assert schema["properties"]["items"]["minItems"] == 1  # type: ignore[index]
    assert result["strict_structured_outputs"] is True
    assert result["schema_profile_version"] == "ledgermind-strict-schema"


def test_openrouter_generation_probe_disables_reasoning() -> None:
    seen: dict[str, object] = {}
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        seen_headers.update(
            {key.lower(): value for key, value in request.headers.items()}
        )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"schema_version":1,"state":"ok","items":[1]}'
                        }
                    }
                ]
            },
        )

    config = _config().model_copy(
        update={
            "provider_profile": "openrouter",
            "endpoint": "https://openrouter.ai/api/v1",
            "route": "provider-a/fp8",
            "fallback_routes": ("provider-b/fp8",),
        }
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        probe_generation(config, token="secret", client=client)

    assert seen["reasoning"] == {"effort": "none", "exclude": True}
    assert seen_headers["http-referer"] == "https://ledgermind.org"
    assert seen_headers["x-title"] == "LedgerMind"
    # The probe checks the single no-fallback route that memory_write uses.
    assert seen["provider"] == {
        "order": ["provider-a/fp8"],
        "only": ["provider-a/fp8"],
        "allow_fallbacks": False,
        "require_parameters": True,
    }


def test_generic_generation_probe_disables_reasoning() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"schema_version":1,"state":"ok","items":[1]}'
                        }
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        probe_generation(_config(), token="secret", client=client)

    assert seen["reasoning_effort"] == "none"


def test_nvidia_generation_probe_uses_guided_json_and_disables_thinking() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"schema_version":1,"state":"ok","items":[1]}'
                        }
                    }
                ]
            },
        )

    config = _config().model_copy(
        update={
            "provider_profile": "nvidia_nim",
            "endpoint": "https://integrate.api.nvidia.com/v1",
        }
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        probe_generation(config, token="secret", client=client)

    assert "response_format" not in seen
    guided_json = seen["guided_json"]
    assert isinstance(guided_json, dict)
    assert guided_json["additionalProperties"] is False
    assert seen["chat_template_kwargs"] == {"enable_thinking": False}


def test_generation_probe_explains_empty_reasoning_response() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": None},
                        "finish_reason": "length",
                        "native_finish_reason": "MAX_TOKENS",
                    }
                ],
                "usage": {
                    "completion_tokens": 32,
                    "completion_tokens_details": {"reasoning_tokens": 32},
                },
            },
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ProviderProbeError) as captured,
    ):
        probe_generation(_config(), token="secret", client=client)

    message = str(captured.value)
    assert "finish_reason='length'" in message
    assert "native_finish_reason='MAX_TOKENS'" in message
    assert "completion_tokens=32" in message
    assert "reasoning_tokens=32" in message


def test_installer_generation_probe_rejects_parseable_but_wrong_shape() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"ok":true}'}}]},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ProviderProbeError, match="strict probe schema"),
    ):
        probe_generation(_config(), token="secret", client=client)


def test_embedding_probe_reports_provider_message_model_and_endpoint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://openrouter.ai/api/v1/embeddings"
        return httpx.Response(
            404,
            json={"error": {"message": "No endpoints found for this model"}},
        )

    config = EmbeddingApiConfig(
        endpoint="https://openrouter.ai/api/v1/embeddings",
        token="secret",
        model="missing/embed-model",
        dimensions=2048,
    )
    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ProviderProbeError) as captured,
    ):
        probe_embedding_api(config, token="secret", client=client)

    message = str(captured.value)
    assert "missing/embed-model" in message
    assert "https://openrouter.ai/api/v1" in message
    assert "HTTP 404" in message
    assert "No endpoints found for this model" in message


def test_embedding_dimensions_are_inferred_from_real_vector() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/embeddings")
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]},
        )

    config = EmbeddingApiConfig(
        endpoint="https://provider.example/v1",
        token="secret",
        model="embedding-model",
        dimensions=1,
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        dimensions = discover_embedding_dimensions(
            config, token="secret", client=client
        )

    assert dimensions == 4


def test_openrouter_mandatory_reasoning_retries_with_minimal_effort() -> None:
    seen_payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_payloads.append(body)
        if body.get("reasoning", {}).get("effort") == "none":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Reasoning is mandatory for this endpoint and cannot be disabled."
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "meta/muse-ember",
                "choices": [
                    {
                        "message": {
                            "content": '{"schema_version":1,"state":"ok","items":[1]}'
                        }
                    }
                ],
            },
        )

    config = _config().model_copy(
        update={
            "provider_profile": "openrouter",
            "endpoint": "https://openrouter.ai/api/v1",
            "model": "meta/muse-ember",
            "route": "google-vertex/global",
        }
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = probe_generation(config, token="secret", client=client)

    assert len(seen_payloads) == 2
    assert seen_payloads[0]["reasoning"] == {"effort": "none", "exclude": True}
    assert seen_payloads[1]["reasoning"] == {"effort": "minimal", "exclude": True}
    assert seen_payloads[1]["max_tokens"] == 1024
    assert result["reasoning_effort"] == "minimal"

    updated = config.model_copy(update={"reasoning_effort": result["reasoning_effort"]})
    profiles = build_generation_profiles(updated)
    assert profiles[0]["extra_body"]["reasoning"] == {
        "effort": "minimal",
        "exclude": True,
    }


def _reranker_config() -> RerankerApiConfig:
    return RerankerApiConfig(
        endpoint="https://openrouter.ai/api/v1/rerank",
        token="generation-secret",
        model="nvidia/nemotron-3.5-rerank-8b:free",
    )


def test_reranker_probe_uses_runtime_contract_with_openrouter_bearer() -> None:
    seen: dict[str, object] = {}
    headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        headers.update({key.lower(): value for key, value in request.headers.items()})
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.05},
                    {"index": 0, "relevance_score": 0.75},
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = probe_reranker_api(_reranker_config(), token="gen-key", client=client)

    # Same envelope as the runtime ApiReranker: every document, top_n = count.
    assert seen == {
        "model": "nvidia/nemotron-3.5-rerank-8b:free",
        "query": "LedgerMind reranker probe",
        "documents": [
            "content: LedgerMind reranker probe",
            "content: Unrelated text about weather",
        ],
        "top_n": 2,
    }
    assert headers["authorization"] == "Bearer gen-key"
    assert headers["http-referer"] == "https://ledgermind.org"
    assert result["status"] == "passed"
    assert result["request_count"] == 1
    assert result["top_n"] == 2


def test_reranker_probe_supports_nim_ranking_envelope() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(
            200, json={"rankings": [{"index": 0, "logit": 2.0}, {"index": 1, "logit": -3.0}]}
        )

    config = RerankerApiConfig(
        endpoint="https://ai.api.nvidia.com/v1/retrieval/nvidia/reranking",
        model="nvidia/llama-3.2-nv-rerankqa-1b-v2",
        token="nim-key",
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = probe_reranker_api(config, token="nim-key", client=client)
    assert seen["query"] == {"text": "LedgerMind reranker probe"}
    assert len(seen["passages"]) == 2  # type: ignore[arg-type]
    assert result["status"] == "passed"


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"results": []}, "0 of 2 results"),
        (
            {"results": [{"index": 0, "relevance_score": 0.9}]},
            "1 of 2 results",
        ),
        (
            {
                "results": [
                    {"index": 0, "relevance_score": "bad"},
                    {"index": 1, "relevance_score": 0.1},
                ]
            },
            "score is invalid",
        ),
        (
            (
                '{"results":[{"index":0,"relevance_score":NaN},'
                '{"index":1,"relevance_score":0.1}]}'
            ),
            "not finite",
        ),
        (
            {
                "results": [
                    {"index": 0, "relevance_score": 0.5},
                    {"index": 0, "relevance_score": 0.4},
                ]
            },
            "index is invalid",
        ),
        (
            {
                "results": [
                    {"index": 0, "relevance_score": 0.5},
                    {"index": 2, "relevance_score": 0.4},
                ]
            },
            "index is invalid",
        ),
        ({"rankings": []}, "no ranked results"),
    ],
)
def test_reranker_probe_keeps_strict_score_validation(
    payload: dict[str, object], message: str
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        if isinstance(payload, str):
            return httpx.Response(200, text=payload)
        return httpx.Response(200, json=payload)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ProviderProbeError, match=message),
    ):
        probe_reranker_api(_reranker_config(), token="gen-key", client=client)
