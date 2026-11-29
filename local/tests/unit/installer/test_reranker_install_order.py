"""Order and completeness of local model installation inside ``install``."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
from typing import Any, Self

import pytest

from ledgermind_local.installer import hardware
from ledgermind_local.installer.config_writer import build_local_config
from ledgermind_local.installer.errors import ProviderProbeError
from ledgermind_local.installer.manifest import InstallManifest
from ledgermind_local.installer.models import (
    EmbeddingApiConfig,
    EmbeddingConfig,
    GenerationConfig,
    InstallerConfig,
    LocalEmbeddingConfig,
    RerankerApiConfig,
    RerankerConfig,
    RerankerLocalConfig,
)
from ledgermind_local.installer.non_interactive import load_non_interactive_config
from ledgermind_local.installer.paths import InstallerPaths
from ledgermind_local.installer.reranker import validation as validation_module
from ledgermind_local.installer.reranker.validation import LocalModelPolicyError

REVISION = "e61197ed45024b0ed8a2d74b80b4d909f1255473"
UPSTREAM = "Qwen/Qwen3-Reranker-0.6B"
_install_module = importlib.import_module(
    "ledgermind_local.installer.operations.install"
)


def _api_embedding() -> EmbeddingConfig:
    return EmbeddingConfig(
        mode="api",
        api=EmbeddingApiConfig(
            endpoint="https://openrouter.ai/api/v1",
            token="embedding-secret",
            model="embedding-model",
            dimensions=3,
        ),
    )


def _local_embedding(device: str = "auto") -> EmbeddingConfig:
    return EmbeddingConfig(
        mode="local",
        local=LocalEmbeddingConfig(catalog_id="nemotron-3-embed-1b-bf16", device=device),
    )


def _local_reranker(device: str = "auto") -> RerankerConfig:
    return RerankerConfig(
        mode="local",
        local=RerankerLocalConfig(catalog_id="qwen3-reranker-0.6b", device=device),
    )


def _api_reranker() -> RerankerConfig:
    return RerankerConfig(
        mode="api",
        api=RerankerApiConfig(
            endpoint="https://openrouter.ai/api/v1/rerank",
            model="nvidia/nemotron-3.5-rerank-8b:free",
            token="rerank-secret",
        ),
    )


def _config(
    *, reranker: RerankerConfig, embedding: EmbeddingConfig | None = None
) -> InstallerConfig:
    return InstallerConfig(
        semantic_language="en",
        generation=GenerationConfig(
            endpoint="https://provider.example/v1",
            token="generation-secret",
            model="generation-model",
        ),
        embedding=embedding or _api_embedding(),
        reranker=reranker,
    )


class _Lock:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _Transaction:
    def __init__(self, _paths: InstallerPaths, **_kwargs: Any) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def copy_bundle(self, _bundle: Path) -> Path:
        return Path("/staged")

    def write_marker(self, _payload: dict[str, Any]) -> None:
        return None

    def commit(self, **_kwargs: Any) -> None:
        return None

    def backup_file(self, _path: Path) -> None:
        return None

    def switch_current(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def restore_backups(self) -> None:
        return None


def _manifest_payload(*, with_gpu: bool = True) -> dict[str, Any]:
    digest = hashlib.sha256(b"{}").hexdigest()
    files = [
        {
            "name": f"snapshots/{REVISION}/{name}",
            "url": f"https://huggingface.co/{UPSTREAM}/resolve/{REVISION}/{name}",
            "size": 2,
            "sha256": digest,
        }
        for name in ("config.json", "tokenizer.json", "model.safetensors")
    ]
    payload: dict[str, Any] = {
        "schema_version": 1,
        "release_version": "test-release",
        "published_at": "now",
        "public_key_fingerprint": "fingerprint",
        "platforms": {},
        "embedding_catalog": [
            {
                "id": "nemotron-3-embed-1b-bf16",
                # Old installers only read ``devices``; GPU support is additive.
                "devices": ["cpu"],
                "gpu_devices": ["cuda", "rocm"],
                "gpu_runtime_id": "torch-gpu",
                "dimensions": 2048,
                "runtime_id": "sentence-transformers-nemotron",
                "files": [{"name": "config.json", "url": "x", "size": 2, "sha256": digest}],
            }
        ],
        "components": {},
    }
    if with_gpu:
        payload["components"] = {
            "reranker_catalog": {
                "schema_version": 1,
                "models": [
                    {
                        "id": "qwen3-reranker-0.6b",
                        "runtime_id": "torch-gpu",
                        "devices": ["cuda", "rocm"],
                        "upstream_model": UPSTREAM,
                        "upstream_revision": REVISION,
                        "snapshot_path": f"snapshots/{REVISION}",
                        "files": files,
                    }
                ],
            },
            "gpu_runtime_catalog": {
                "schema_version": 1,
                "runtimes": [
                    {"runtime_id": "torch-gpu", "device": device, "wheels": []}
                    for device in ("cuda", "rocm")
                ],
            },
        }
    return payload


_captured: dict[str, InstallerConfig] = {}


def _prepare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    *,
    config: InstallerConfig,
    devices: tuple[str, ...] = ("cpu", "cuda"),
    with_gpu: bool = True,
) -> tuple[InstallerConfig, InstallerPaths, Path]:
    install_module = _install_module
    paths = InstallerPaths(home_override=tmp_path / "home")
    bundle = tmp_path / "bundle"
    bundle.mkdir(exist_ok=True)
    manifest = InstallManifest.model_validate(_manifest_payload(with_gpu=with_gpu))
    manifest_path = tmp_path / "install-manifest.json"
    manifest_path.write_text(manifest.model_dump_json(), encoding="utf-8")
    (tmp_path / "install-manifest.sig").write_bytes(b"signature")
    detected = tuple(hardware.Device(kind, True, f"test {kind}") for kind in devices)
    monkeypatch.setattr(hardware, "detect_devices", lambda: detected)
    monkeypatch.setattr(validation_module, "detect_devices", lambda: detected)

    monkeypatch.setattr(install_module, "verify_manifest_signature", lambda *_a: None)
    monkeypatch.setattr(
        install_module,
        "platform_manifest",
        lambda _m: type(
            "Record",
            (),
            {"bundle": type("Bundle", (), {"size": 0, "minimum_glibc": None})()},
        )(),
    )
    monkeypatch.setattr(
        install_module,
        "check_preflight",
        lambda *_a, **_k: events.append("preflight") or {"platform": "linux-x86_64"},
    )
    monkeypatch.setattr(
        install_module,
        "resolve_provider_tokens",
        lambda *_a, **_k: ("generation-secret", "embedding-secret"),
    )
    monkeypatch.setattr(
        install_module,
        "resolve_reranker_token",
        lambda *_a, **_k: "rerank-secret",
    )
    monkeypatch.setattr(
        install_module,
        "probe_generation",
        lambda *_a, **_k: events.append("generation-probe")
        or {"status": "passed", "strict_structured_outputs": True},
    )
    monkeypatch.setattr(
        install_module,
        "probe_embedding_api",
        lambda *_a, **_k: events.append("api-probe") or {"status": "passed"},
    )
    monkeypatch.setattr(
        install_module,
        "probe_reranker_api",
        lambda *_a, **_k: events.append("reranker-api-probe") or {"status": "passed"},
    )
    monkeypatch.setattr(
        install_module,
        "fetch_bundle",
        lambda *_a, **_k: events.append("bundle-download") or bundle,
    )

    def download_model(entry: dict[str, Any], _paths: InstallerPaths, **_kw: Any) -> Path:
        events.append(f"model-download:{entry['id']}")
        return tmp_path / "models" / str(entry["id"])

    monkeypatch.setattr(install_module, "download_model", download_model)
    monkeypatch.setattr(
        install_module,
        "verify_reranker_model_files",
        lambda *_a, **_k: events.append("reranker-model-verify") or {"files_checked": 3},
    )
    monkeypatch.setattr(
        install_module,
        "verify_model_files",
        lambda *_a, **_k: events.append("embedding-model-verify") or {"files_checked": 1},
    )

    def provision(
        entry: dict[str, Any], *, device: str, paths: InstallerPaths, **kw: Any
    ) -> dict[str, Any]:
        events.append(f"gpu-provision:{device}:{kw['consumer']}")
        return {
            "status": "installed",
            "runtime_id": entry["runtime_id"],
            "device": device,
            "runtime_path": str(
                paths.data_dir / "gpu-runtimes" / entry["runtime_id"] / device
            ),
        }

    monkeypatch.setattr(install_module, "provision_gpu_runtime", provision)
    monkeypatch.setattr(
        install_module,
        "install_runtime",
        lambda entry, device, bundle_root, paths: (
            events.append(f"cpu-runtime-copy:{device}")
            or (paths.data_dir / "embedding-runtimes" / entry["runtime_id"] / device)
        ),
    )
    monkeypatch.setattr(
        install_module,
        "verify_local_runtime_inference",
        lambda **kw: events.append(f"embedding-smoke:{kw['device']}")
        or {"status": "passed", "dimensions": 2048},
    )
    monkeypatch.setattr(
        install_module,
        "verify_local_reranker_inference",
        lambda **kw: events.append(f"reranker-smoke:{kw['device']}")
        or {"status": "passed"},
    )
    monkeypatch.setattr(install_module, "unpack_bundle", lambda *_a: bundle)
    monkeypatch.setattr(
        install_module, "verify_bundle_tree", lambda *_a, **_k: {"status": "passed"}
    )
    monkeypatch.setattr(install_module, "InstallerLock", _Lock)
    monkeypatch.setattr(install_module, "InstallTransaction", _Transaction)
    monkeypatch.setattr(install_module, "install_bin_link", lambda _paths: None)
    monkeypatch.setattr(install_module, "write_install_history", lambda *_a: None)

    def write_config(config: InstallerConfig, _paths: InstallerPaths, **_kw: Any):
        events.append("write-config")
        _captured["config"] = config
        return {"config": "captured"}

    monkeypatch.setattr(install_module, "write_installer_config", write_config)
    monkeypatch.setattr(
        install_module,
        "write_local_config",
        lambda config, _paths, **_kw: str(tmp_path / "local-config.json"),
    )
    monkeypatch.setattr(install_module, "write_local_profiles", lambda *_a: {})
    monkeypatch.setattr(
        install_module, "persist_generation_probe", lambda *_a: {"status": "passed"}
    )
    monkeypatch.setattr(
        install_module,
        "doctor",
        lambda **_kw: {"status": "passed", "smoke_test": {"status": "passed"}},
    )
    return config, paths, manifest_path


def _install(
    config: InstallerConfig, paths: InstallerPaths, manifest_path: Path
) -> dict[str, Any]:
    return _install_module.install(
        config=config,
        paths=paths,
        manifest_path=manifest_path,
        bundle=manifest_path.parent / "bundle",
        manifest_signature=manifest_path.with_suffix(".sig"),
    )


def test_api_smoke_runs_before_bundle_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    config, paths, manifest_path = _prepare(
        tmp_path, monkeypatch, events, config=_config(reranker=_api_reranker())
    )
    result = _install_module.install(
        config=config,
        paths=paths,
        manifest_path=manifest_path,
        manifest_signature=manifest_path.with_suffix(".sig"),
    )
    assert result["status"] == "success"
    assert events.index("reranker-api-probe") < events.index("bundle-download")
    assert not any(
        event.startswith(("gpu-provision", "reranker-smoke")) for event in events
    )
    assert result["readiness"]["reranker"].startswith("api-ready")


def test_api_reranker_probe_failure_stops_before_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    config, paths, manifest_path = _prepare(
        tmp_path, monkeypatch, events, config=_config(reranker=_api_reranker())
    )

    def failing_probe(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise ProviderProbeError("reranker returned 1 of 2 results")

    monkeypatch.setattr(_install_module, "probe_reranker_api", failing_probe)
    with pytest.raises(Exception, match="1 of 2 results"):
        _install_module.install(
            config=config,
            paths=paths,
            manifest_path=manifest_path,
            manifest_signature=manifest_path.with_suffix(".sig"),
        )
    assert "bundle-download" not in events


@pytest.mark.parametrize(
    ("config", "devices", "code"),
    [
        (_config(reranker=_local_reranker()), ("cpu",), "NO_GPU"),
        (
            _config(
                reranker=_local_reranker("rocm"), embedding=_local_embedding("cuda")
            ),
            ("cpu", "cuda", "rocm"),
            "MIXED_GPU_DEVICES",
        ),
        (
            _config(
                reranker=RerankerConfig(
                    mode="local",
                    local=RerankerLocalConfig(
                        model_path="/old/model", runtime_path="/old/runtime", device="cpu"
                    ),
                )
            ),
            ("cpu",),
            "LEGACY_CPU_RERANKER",
        ),
    ],
)
def test_invalid_local_combinations_fail_before_any_download_or_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: InstallerConfig,
    devices: tuple[str, ...],
    code: str,
) -> None:
    events: list[str] = []
    config, paths, manifest_path = _prepare(
        tmp_path, monkeypatch, events, config=config, devices=devices
    )
    with pytest.raises(LocalModelPolicyError) as excinfo:
        _install(config, paths, manifest_path)
    assert excinfo.value.code == code
    assert events == []  # no preflight, no provider calls, no downloads


def test_release_without_gpu_artifacts_rejects_local_reranker_up_front(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    config, paths, manifest_path = _prepare(
        tmp_path,
        monkeypatch,
        events,
        config=_config(reranker=_local_reranker()),
        with_gpu=False,
    )
    with pytest.raises(LocalModelPolicyError) as excinfo:
        _install(config, paths, manifest_path)
    assert excinfo.value.code == "UNSUPPORTED_RELEASE_RERANKER"
    assert events == []


def test_api_embeddings_with_local_gpu_reranker_installs_completely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Combo (d): API embeddings + local GPU reranker.
    events: list[str] = []
    config, paths, manifest_path = _prepare(
        tmp_path, monkeypatch, events, config=_config(reranker=_local_reranker())
    )
    result = _install(config, paths, manifest_path)

    assert result["status"] == "success"
    ordered = [
        "api-probe",
        "model-download:qwen3-reranker-0.6b",
        "reranker-model-verify",
        "gpu-provision:cuda:reranker",
        "reranker-smoke:cuda",
        "write-config",
    ]
    assert [event for event in events if event in ordered] == ordered
    effective = _captured["config"]
    local = effective.reranker.local
    assert local is not None
    assert local.device == "cuda"
    assert local.catalog_id == "qwen3-reranker-0.6b"
    assert local.model_path is not None
    assert local.model_path.endswith(f"snapshots/{REVISION}")
    assert local.runtime_path == str(
        paths.data_dir / "gpu-runtimes" / "torch-gpu" / "cuda"
    )
    assert result["readiness"]["reranker"].startswith("local-ready")
    assert result["readiness"]["reranker"].endswith("device=cuda")
    projected = build_local_config(effective, paths).reranker
    assert projected.mode == "api"
    assert projected.endpoint == "http://127.0.0.1:8767/rerank"
    assert projected.device == "cuda"


def test_cpu_embeddings_with_local_gpu_reranker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Combo (b): CPU embeddings from the bundle + GPU reranker.
    events: list[str] = []
    config, paths, manifest_path = _prepare(
        tmp_path,
        monkeypatch,
        events,
        config=_config(reranker=_local_reranker(), embedding=_local_embedding("cpu")),
    )
    result = _install(config, paths, manifest_path)
    assert result["status"] == "success"
    assert "cpu-runtime-copy:cpu" in events
    assert "embedding-smoke:cpu" in events
    assert "gpu-provision:cuda:reranker" in events
    assert "gpu-provision:cuda:embedding" not in events
    effective = _captured["config"]
    assert effective.embedding.local is not None
    assert effective.embedding.local.device == "cpu"
    assert effective.reranker.local is not None
    assert effective.reranker.local.device == "cuda"


def test_gpu_embeddings_and_reranker_share_one_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Combo (a): both local on the same GPU; auto/auto never mixes devices.
    events: list[str] = []
    config, paths, manifest_path = _prepare(
        tmp_path,
        monkeypatch,
        events,
        config=_config(
            reranker=_local_reranker("auto"), embedding=_local_embedding("auto")
        ),
        devices=("cpu", "rocm", "cuda"),
    )
    result = _install(config, paths, manifest_path)
    assert result["status"] == "success"
    provisions = [event for event in events if event.startswith("gpu-provision")]
    assert provisions == ["gpu-provision:cuda:embedding"]  # provisioned once, shared
    assert "embedding-smoke:cuda" in events
    assert "reranker-smoke:cuda" in events
    effective = _captured["config"]
    assert effective.embedding.local is not None
    assert effective.reranker.local is not None
    assert (
        effective.embedding.local.runtime_path == effective.reranker.local.runtime_path
    )
    assert result["plan"]["local_devices"] == {"embedding": "cuda", "reranker": "cuda"}


def test_cpu_embeddings_without_reranker_need_no_gpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Combo (c): CPU embeddings + reranker disabled on a CPU-only host.
    events: list[str] = []
    config, paths, manifest_path = _prepare(
        tmp_path,
        monkeypatch,
        events,
        config=_config(reranker=RerankerConfig(), embedding=_local_embedding("auto")),
        devices=("cpu",),
    )
    result = _install(config, paths, manifest_path)
    assert result["status"] == "success"
    assert "cpu-runtime-copy:cpu" in events
    assert not any(event.startswith("gpu-provision") for event in events)
    assert result["readiness"]["reranker"] == "disabled; Core ranking"


def test_gpu_embeddings_with_disabled_reranker_are_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Embeddings and the reranker are independent: local GPU embeddings with the
    # reranker disabled pass the static check, resolve to cuda with no reranker,
    # and install from a non-interactive config without any reranker work.
    payload = _config(
        reranker=RerankerConfig(), embedding=_local_embedding("auto")
    ).model_dump(mode="json")
    config_file = tmp_path / "install.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(config_file, 0o600)
    config = load_non_interactive_config(config_file)[0]
    assert config.reranker.mode == "disabled"

    validation_module.validate_static(config)
    resolved = validation_module.resolve_local_devices(
        config,
        embedding_entry=_manifest_payload()["embedding_catalog"][0],
        gpu_runtimes=[{"runtime_id": "torch-gpu", "device": "cuda"}],
        detected=(
            hardware.Device("cpu", True, "cpu"),
            hardware.Device("cuda", True, "cuda"),
        ),
    )
    assert resolved == validation_module.ResolvedLocalDevices(
        embedding="cuda", reranker=None
    )

    events: list[str] = []
    config, paths, manifest_path = _prepare(
        tmp_path, monkeypatch, events, config=config, devices=("cpu", "cuda")
    )
    result = _install(config, paths, manifest_path)
    assert result["status"] == "success"
    assert result["plan"]["local_devices"] == {"embedding": "cuda", "reranker": None}
    assert "gpu-provision:cuda:embedding" in events
    assert not any("reranker" in event for event in events)
    assert result["readiness"]["reranker"] == "disabled; Core ranking"
