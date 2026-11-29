"""Legacy 5.0.5 formats must load, and the 5.0.5 CPU reranker must never start.

Fixtures in ``tests/fixtures/legacy_5_0_5`` are outputs of the 5.0.5 code, not
hand-written files.  They were generated from HEAD ``cae7756f``::

    git -C <repo> archive cae7756f local/src | tar -x -C <dir>
    PYTHONPATH=<dir>/local/src <repo>/local/.venv/bin/python -B <generator>

The generator is a one-off helper and is not committed.  It writes
``installer-config*.json`` with ``persist_installer_config`` (the payload HEAD
stores as ``config.json``) and ``local-config*.json`` with ``write_local_config``
(the runtime projection).  Its only edit is rebasing the scratch home to
``/fixture-home`` so that no user path is committed.  Secrets are fictitious:
the files carry ``secret_ref`` names and no token values.
``installer-config-auto.json`` keeps ``device="auto"`` because HEAD stores it
unresolved; its runtime projection depends on the host, so there is no runtime
fixture for it.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from ledgermind_local import bootstrap
from ledgermind_local.bootstrap import LocalRuntime, initialize_local_layout
from ledgermind_local.config import LocalConfig, RerankerConfig
from ledgermind_local.constants import (
    LEGACY_CPU_RERANKER_CODE,
    LEGACY_CPU_RERANKER_MESSAGE,
    LEGACY_CPU_RERANKER_REMEDIATION,
    LOCAL_MODEL_SERVICE_ENDPOINT,
    LOCAL_RERANKER_ENDPOINT,
)
from ledgermind_local.inference import reranker_worker, retrieval_reranker
from ledgermind_local.installer import config_writer
from ledgermind_local.installer.config_writer import load_installer_config
from ledgermind_local.installer.reranker import validation
from ledgermind_local.paths import ServicePaths

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "legacy_5_0_5"


def _fixture(name: str) -> dict[str, Any]:
    payload = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _runtime_payload(reranker: dict[str, object]) -> dict[str, Any]:
    payload = _fixture("local-config.json")
    payload["reranker"] = reranker
    return payload


def _forbidden(*args: object, **kwargs: object) -> object:
    raise AssertionError("the legacy CPU reranker must not be constructed")


def _forbidden_http(*args: object, **kwargs: object) -> object:
    raise AssertionError("the legacy CPU reranker endpoint must not be called")


def test_runtime_fixture_is_the_5_0_5_cpu_projection() -> None:
    reranker = _fixture("local-config.json")["reranker"]

    assert reranker["mode"] == "api"
    assert reranker["device"] == "cpu"
    assert reranker["endpoint"] == LOCAL_RERANKER_ENDPOINT
    assert reranker["secret_ref"] == "embedding-local"
    assert reranker["timeout_seconds"] == 30.0


@pytest.mark.parametrize(
    "name",
    ["local-config.json", "local-config-local-cpu-embeddings.json"],
)
def test_5_0_5_runtime_config_loads_as_legacy_and_reranker_is_disabled(
    name: str,
) -> None:
    config = LocalConfig.from_file(FIXTURES / name)

    assert config.reranker.legacy_cpu_reranker is True
    assert config.reranker.mode == "disabled"
    assert config.reranker.enabled is False
    # Nothing from the removed reranker stays in memory: the block equals the default.
    assert config.reranker.model_dump() == RerankerConfig().model_dump()
    assert "legacy_cpu_reranker" not in json.loads(config.to_json())["reranker"]


def test_legacy_flag_cannot_be_set_from_a_file() -> None:
    config = LocalConfig.from_dict(
        _runtime_payload({"mode": "disabled", "legacy_cpu_reranker": True})
    )

    assert config.reranker.legacy_cpu_reranker is False


@pytest.mark.parametrize("device", [None, "cuda", "rocm"])
def test_gpu_local_projection_is_not_legacy(device: str | None) -> None:
    config = LocalConfig.from_dict(
        _runtime_payload(
            {
                "mode": "api",
                "device": device,
                "endpoint": LOCAL_RERANKER_ENDPOINT,
                "model": "Qwen/Qwen3-Reranker-0.6B",
                "secret_ref": "embedding-local",
                "timeout_seconds": 30.0,
            }
        )
    )

    assert config.reranker.legacy_cpu_reranker is False
    assert config.reranker.mode == "api"
    assert config.reranker.device == device
    assert config.reranker.endpoint == LOCAL_RERANKER_ENDPOINT


@pytest.mark.parametrize(
    "endpoint",
    ["https://openrouter.ai/api/v1/rerank", "http://127.0.0.1:9000/rerank"],
)
def test_external_api_with_cpu_device_is_not_legacy(endpoint: str) -> None:
    config = LocalConfig.from_dict(
        _runtime_payload(
            {
                "mode": "api",
                "device": "cpu",
                "endpoint": endpoint,
                "model": "nvidia/nemotron-3.5-rerank-8b:free",
                "secret_ref": "reranker-default",
                "timeout_seconds": 30.0,
            }
        )
    )

    assert config.reranker.legacy_cpu_reranker is False
    assert config.reranker.mode == "api"
    assert config.reranker.device is None
    assert config.reranker.endpoint == endpoint


@pytest.mark.parametrize("endpoint", [None, LOCAL_RERANKER_ENDPOINT])
def test_local_mode_with_cpu_device_is_still_rejected(endpoint: str | None) -> None:
    with pytest.raises(ValidationError, match="LEGACY_CPU_RERANKER"):
        LocalConfig.from_dict(
            _runtime_payload(
                {
                    "mode": "local",
                    "device": "cpu",
                    "endpoint": endpoint,
                    "model_path": "/fixture-home/models/qwen3-reranker-0.6b",
                    "runtime_path": "/fixture-home/runtime/reranker-cpu",
                }
            )
        )


def test_legacy_runtime_builds_no_reranker_and_never_calls_its_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(retrieval_reranker, "ApiReranker", _forbidden)
    monkeypatch.setattr(reranker_worker, "LocalGpuReranker", _forbidden)
    monkeypatch.setattr(bootstrap, "SecretStore", _forbidden)
    monkeypatch.setattr(httpx.Client, "send", _forbidden_http)
    runtime = LocalRuntime(
        paths=ServicePaths(tmp_path / "service"),
        config=LocalConfig.from_file(FIXTURES / "local-config.json"),
        api_token="test-token",
        database_path=tmp_path / "rounds.db",
    )

    with caplog.at_level(logging.WARNING, logger="ledgermind_local.bootstrap"):
        assert runtime.retrieval_reranker is None
        assert runtime.retrieval_reranker is None

    warnings = [
        record.getMessage()
        for record in caplog.records
        if LEGACY_CPU_RERANKER_CODE in record.getMessage()
    ]
    assert len(warnings) == 1
    assert LEGACY_CPU_RERANKER_MESSAGE in warnings[0]
    assert LEGACY_CPU_RERANKER_REMEDIATION in warnings[0]


def test_legacy_runtime_config_file_is_left_unchanged_on_startup(
    tmp_path: Path,
) -> None:
    payload = _fixture("local-config.json")
    # The fixture's absolute database path belongs to the generator's home.  Only
    # that one value is rebased into tmp_path; the reranker block stays as written.
    payload["rounds_database_path"] = "rounds.db"
    home = tmp_path / "home"
    home.mkdir()
    config_file = home / "config.json"
    config_file.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    before = config_file.read_bytes()

    _, config, _ = initialize_local_layout(home=home)

    assert config.reranker.legacy_cpu_reranker is True
    assert config_file.read_bytes() == before


@pytest.mark.parametrize(
    "name",
    [
        "installer-config.json",
        "installer-config-local-cpu-embeddings.json",
        "installer-config-auto.json",
    ],
)
def test_5_0_5_installer_config_loads(name: str) -> None:
    config = load_installer_config(FIXTURES / name)

    assert config.reranker.mode == "local"
    assert config.reranker.device == "cpu"


def test_5_0_5_auto_embedding_device_is_stored_unresolved() -> None:
    config = load_installer_config(FIXTURES / "installer-config-auto.json")

    assert config.embedding.local is not None
    assert config.embedding.local.device == "auto"


def test_runtime_endpoints_match_installer_projection() -> None:
    assert LOCAL_MODEL_SERVICE_ENDPOINT == config_writer.LOCAL_MODEL_SERVICE_ENDPOINT
    assert LOCAL_RERANKER_ENDPOINT == config_writer.LOCAL_RERANKER_ENDPOINT


def test_legacy_code_message_and_remediation_match_installer_validation() -> None:
    assert LEGACY_CPU_RERANKER_CODE == validation.LEGACY_CPU_RERANKER
    assert (
        LEGACY_CPU_RERANKER_MESSAGE
        == validation.MESSAGES[validation.LEGACY_CPU_RERANKER]
    )
    assert LEGACY_CPU_RERANKER_REMEDIATION == validation.remediation_for(
        validation.LEGACY_CPU_RERANKER
    )
