from types import SimpleNamespace

import pytest

from ledgermind_local.installer.models import GenerationConfig, ResolutionDecisionConfig
from ledgermind_local.installer.profiles.probes import probe_resolution_decision
from ledgermind_local.installer.profiles.resolution_decision import (
    build_resolution_profile,
    build_runtime_profiles,
)


def config(backend=None):
    return SimpleNamespace(
        resolution_decision=(
            None
            if backend is None
            else ResolutionDecisionConfig(backend=backend, token="decision-key")
        ),
        generation=GenerationConfig(
            endpoint="https://openrouter.ai/api/v1",
            model="generation-model",
            secret_ref="generation-key",
            route="primary",
            fallback_routes=("fallback",),
        ),
        runtime=SimpleNamespace(residency_mode="idle", idle_timeout_seconds=60),
    )


def test_old_config_is_legacy_and_generation_settings_are_unchanged():
    old = config()
    assert build_resolution_profile(old) is None
    assert len(build_runtime_profiles(old)) == 3
    new = config("decisions")
    assert build_runtime_profiles(new)[:3] == build_runtime_profiles(old)
    profile = build_resolution_profile(new)
    assert profile["model"] == "d1.3-ultra"
    assert profile["endpoint"] == "https://openrouter.ai/api/alpha/decisions"
    assert profile["secret_ref"] == "resolution-decision-api"
    assert profile["max_input_tokens"] == 64_000


def test_decision_probe_uses_technical_transport_probe_only(monkeypatch):
    seen = []

    def predict(profile, token, packet):
        seen.append((profile, token, packet))
        return {
            "data": {"choices": {"probe": "ready"}},
            "body": {"model": profile.model},
            "latency_ms": 1,
            "request_id": "req-1",
        }

    monkeypatch.setattr("ledgermind_inference.decision_provider.decision_decide", predict)
    result = probe_resolution_decision(config("decisions"), token="decision-key")
    assert result["status"] == "passed"
    assert result["backend"] == "decisions"
    assert result.get("accuracy") is None
    assert seen[0][0].model == "d1.3-ultra"
    assert seen[0][1] == "decision-key"
    assert seen[0][2]["questions"]["probe"]["criteria"].keys() == {"ready", "absent"}


def test_resolution_decision_only_accepts_decisions_backend():
    with pytest.raises(ValueError):
        ResolutionDecisionConfig(backend="generative")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ResolutionDecisionConfig(backend="kev")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ResolutionDecisionConfig(runtime_path="/tmp/kev")  # type: ignore[call-arg]
