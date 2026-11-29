"""Signed local GPU reranker catalog, GPU runtime provisioning and smoke."""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ledgermind_local.installer import gpu_runtime
from ledgermind_local.installer.errors import ConfigurationError
from ledgermind_local.installer.models import RerankerLocalConfig
from ledgermind_local.installer.paths import InstallerPaths
from ledgermind_local.installer.profiles.reranker_local import build_local_reranker_plan
from ledgermind_local.installer.reranker.catalog import validate_catalog_entry
from ledgermind_local.installer.reranker.verification import (
    verify_local_reranker_inference,
    verify_reranker_model_files,
)

REVISION = "e61197ed45024b0ed8a2d74b80b4d909f1255473"
UPSTREAM = "Qwen/Qwen3-Reranker-0.6B"


def _entry(**overrides: Any) -> dict[str, Any]:
    digest = hashlib.sha256(b"{}").hexdigest()
    entry: dict[str, Any] = {
        "id": "qwen3-reranker-0.6b",
        "runtime_id": "torch-gpu",
        "devices": ["cuda", "rocm"],
        "upstream_model": UPSTREAM,
        "upstream_revision": REVISION,
        "snapshot_path": f"snapshots/{REVISION}",
        "license": "Apache-2.0",
        "files": [
            {
                "name": f"snapshots/{REVISION}/{name}",
                "url": f"https://huggingface.co/{UPSTREAM}/resolve/{REVISION}/{name}",
                "size": 2,
                "sha256": digest,
            }
            for name in ("config.json", "tokenizer.json", "model.safetensors")
        ],
    }
    entry.update(overrides)
    return entry


def test_catalog_accepts_pinned_gpu_entry() -> None:
    entry = validate_catalog_entry(_entry())
    assert entry["devices"] == ["cuda", "rocm"]
    assert len(entry["files"]) == 3


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda e: e.update(devices=["cpu"]), "cuda and/or rocm"),
        (lambda e: e.update(devices=["cuda", "cpu"]), "cuda and/or rocm"),
        (lambda e: e.update(runtime_sha256={}), "must not carry runtime"),
        (lambda e: e.update(upstream_revision="main"), "full commit hash"),
        (
            lambda e: e["files"][0].update(
                url=f"https://example.com/{UPSTREAM}/resolve/{REVISION}/config.json"
            ),
            "pinned huggingface.co URL",
        ),
        (
            lambda e: e["files"][0].update(
                url=f"https://huggingface.co/{UPSTREAM}/resolve/main/config.json"
            ),
            "pinned huggingface.co URL",
        ),
        (lambda e: e["files"][0].update(url="file:///tmp/config.json"), "pinned"),
        (lambda e: e["files"][0].pop("size"), "file size"),
        (lambda e: e["files"][0].update(sha256="0"), "SHA-256"),
        (
            lambda e: e["files"].append(
                {
                    "name": f"snapshots/{REVISION}/.cache/huggingface/x",
                    "url": f"https://huggingface.co/{UPSTREAM}/resolve/{REVISION}/.cache/huggingface/x",
                    "size": 1,
                    "sha256": "a" * 64,
                }
            ),
            "not allowed",
        ),
        (lambda e: e.update(files=e["files"][:1]), "missing tokenizer.json"),
        (lambda e: e["files"][0].update(name="../escape"), "unsafe"),
    ],
)
def test_catalog_rejects_unsafe_or_unpinned_entries(mutate: Any, message: str) -> None:
    entry = _entry()
    mutate(entry)
    with pytest.raises(ConfigurationError, match=message):
        validate_catalog_entry(entry)


def test_plan_computes_snapshot_and_shared_gpu_runtime_paths(tmp_path: Path) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    plan = build_local_reranker_plan(
        RerankerLocalConfig(catalog_id="qwen3-reranker-0.6b"), _entry(), paths, device="rocm"
    )
    assert plan["model_path"] == str(
        paths.models_dir / "qwen3-reranker-0.6b" / "snapshots" / REVISION
    )
    assert plan["runtime_path"] == str(paths.data_dir / "gpu-runtimes" / "torch-gpu" / "rocm")
    assert plan["device"] == "rocm"
    with pytest.raises(ValueError, match="does not support device"):
        build_local_reranker_plan(
            RerankerLocalConfig(catalog_id="qwen3-reranker-0.6b"), _entry(), paths, device="cpu"
        )


def test_model_files_are_verified_by_size_and_digest(tmp_path: Path) -> None:
    snapshot = tmp_path / "snapshots" / REVISION
    snapshot.mkdir(parents=True)
    for name in ("config.json", "tokenizer.json", "model.safetensors"):
        (snapshot / name).write_bytes(b"{}")
    assert verify_reranker_model_files(tmp_path, _entry())["files_checked"] == 3
    (snapshot / "model.safetensors").write_bytes(b"{} ")
    with pytest.raises(ValueError, match="size mismatch"):
        verify_reranker_model_files(tmp_path, _entry())


def test_reranker_smoke_runs_production_worker_with_bundled_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_run(command: tuple[str, ...], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["command"] = command
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(
            command, 0, stdout='{"status": "passed", "scores": 2}\n', stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    interpreter = tmp_path / "python3.12"
    code = [tmp_path / "local", tmp_path / "site-packages"]
    result = verify_local_reranker_inference(
        python_executable=interpreter,
        code_paths=code,
        runtime_path=tmp_path / "gpu-runtime",
        model_path=tmp_path / "model",
        device="cuda",
        startup_timeout_seconds=12,
        score_timeout_seconds=3,
    )
    assert result == {"status": "passed", "scores": 2, "device": "cuda"}
    command = captured["command"]
    assert command[0] == str(interpreter)
    assert "LocalGpuReranker" in command[3]
    assert "reranker parent process imported torch" in command[3]
    assert command[4:] == (
        str(tmp_path / "model"), "cuda", str(tmp_path / "gpu-runtime"), "12", "3"
    )
    # The GPU runtime is *not* on the parent's import path; only the worker adds it.
    assert captured["env"]["PYTHONPATH"].split(":") == [str(path) for path in code]


# --------------------------------------------------------------------------
# GPU runtime catalog and provisioning
# --------------------------------------------------------------------------


def _runtime_entry(tmp_path: Path, device: str = "cuda") -> tuple[dict[str, Any], dict[str, bytes]]:
    blobs = {
        "torch-2.13.0+cu130-cp312-cp312-manylinux_2_28_x86_64.whl": b"torch-wheel",
        "transformers-5.16.1-py3-none-any.whl": b"transformers-wheel",
    }
    wheels = []
    for filename, blob in blobs.items():
        name, version = filename.split("-")[:2]
        host = "download.pytorch.org/whl/cu130" if name == "torch" else "files.pythonhosted.org/packages/aa"
        wheels.append(
            {
                "name": name,
                "version": version,
                "filename": filename,
                "url": f"https://{host}/{filename.replace('+', '%2B')}",
                "sha256": hashlib.sha256(blob).hexdigest(),
                "size": len(blob),
            }
        )
    return (
        {
            "runtime_id": "torch-gpu",
            "device": device,
            "python_tag": "cp312",
            "packages": {"torch": "2.13.0+cu130", "transformers": "5.16.1"},
            "wheels": wheels,
        },
        blobs,
    )


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda e: e["wheels"][0].update(url="http://download.pytorch.org/whl/x.whl"), "approved index"),
        (lambda e: e["wheels"][0].update(url="https://evil.example/torch.whl"), "approved index"),
        (lambda e: e["wheels"][0].update(sha256="nope"), "SHA-256"),
        (lambda e: e["wheels"][0].update(size=0), "size"),
        (lambda e: e.update(packages={}), "pin torch"),
        (lambda e: e["wheels"].append(dict(e["wheels"][0])), "listed twice"),
        (
            lambda e: e["wheels"][0].update(
                filename="torch-2.13.0+cu130-cp311-cp311-manylinux_2_28_x86_64.whl",
                url="https://download.pytorch.org/whl/cu130/torch-2.13.0%2Bcu130-cp311-cp311-manylinux_2_28_x86_64.whl",
            ),
            "does not match cp312",
        ),
    ],
)
def test_gpu_runtime_entry_validation(tmp_path: Path, mutate: Any, message: str) -> None:
    entry, _ = _runtime_entry(tmp_path)
    mutate(entry)
    with pytest.raises(ConfigurationError, match=message):
        gpu_runtime.validate_runtime_entry(entry, device="cuda")


def _fake_provisioning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blobs: dict[str, bytes],
    calls: list[tuple[str, ...]],
    *,
    gpu_available: bool = True,
) -> Path:
    interpreter = tmp_path / "bundle" / "python" / "runtime" / "bin" / "python3.12"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("", encoding="utf-8")

    def fake_download(url: str, destination: Path, **kwargs: Any) -> None:
        filename = Path(destination).name
        Path(destination).write_bytes(blobs[filename])
        calls.append(("download", url))

    def fake_run(command: tuple[str, ...], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        command = tuple(str(part) for part in command)
        if "-m" in command and "pip" in command:
            calls.append(("pip", *command))
            env = kwargs["env"]
            assert env["PIP_CONFIG_FILE"] == "/dev/null"
            assert "PYTHONPATH" not in env
            target = Path(command[command.index("--target") + 1])
            (target / "torch").mkdir(parents=True)
            requirements = Path(command[command.index("-r") + 1]).read_text(encoding="utf-8")
            calls.append(("requirements", requirements))
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if "sys.version_info" in command[-1]:
            return subprocess.CompletedProcess(command, 0, stdout="cp312\n", stderr="")
        calls.append(("smoke", kwargs["env"]["PYTHONPATH"]))
        payload = {
            "versions": {"torch": "2.13.0+cu130", "transformers": "5.16.1"},
            "gpu_available": gpu_available,
            "cuda": "13.0",
            "hip": None,
            "device_name": "Test RTX",
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload) + "\n", stderr="")

    monkeypatch.setattr(gpu_runtime, "download_artifact", fake_download)
    monkeypatch.setattr(gpu_runtime.subprocess, "run", fake_run)
    monkeypatch.setattr(
        gpu_runtime.shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(10**13, 0, 10**13)
    )
    return interpreter


def test_provisioning_installs_verified_wheels_offline_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = InstallerPaths(home_override=tmp_path / "home")
    entry, blobs = _runtime_entry(tmp_path)
    calls: list[tuple[str, ...]] = []
    interpreter = _fake_provisioning(tmp_path, monkeypatch, blobs, calls)

    result = gpu_runtime.provision_gpu_runtime(
        entry, device="cuda", paths=paths, python_executable=interpreter, consumer="reranker"
    )
    target = paths.data_dir / "gpu-runtimes" / "torch-gpu" / "cuda"
    assert result["status"] == "installed"
    assert result["runtime_path"] == str(target)
    assert (target / "site-packages" / "torch").is_dir()
    pip = next(call for call in calls if call[0] == "pip")
    for flag in ("--no-index", "--no-deps", "--require-hashes", "--only-binary=:all:", "--target"):
        assert flag in pip
    assert not any("index-url" in part for part in pip)  # never an index, never extra
    requirements = next(call[1] for call in calls if call[0] == "requirements")
    for wheel in entry["wheels"]:
        assert f"--hash=sha256:{wheel['sha256']}" in requirements
    state = json.loads((target / "installed-runtime.json").read_text(encoding="utf-8"))
    assert state["consumers"] == ["reranker"]
    assert not list((paths.cache_dir / "gpu-wheels" / "cuda").iterdir())  # wheels cleaned

    calls.clear()
    again = gpu_runtime.provision_gpu_runtime(
        entry, device="cuda", paths=paths, python_executable=interpreter, consumer="embedding"
    )
    assert again["status"] == "reused"
    assert not any(call[0] in {"download", "pip"} for call in calls)
    state = json.loads((target / "installed-runtime.json").read_text(encoding="utf-8"))
    assert state["consumers"] == ["embedding", "reranker"]

    changed = copy.deepcopy(entry)
    changed["wheels"][1]["version"] = "5.16.2"
    calls.clear()
    replaced = gpu_runtime.provision_gpu_runtime(
        changed, device="cuda", paths=paths, python_executable=interpreter, consumer="reranker"
    )
    assert replaced["status"] == "installed"  # pins changed -> atomic reinstall
    assert any(call[0] == "pip" for call in calls)


def test_provisioning_refuses_a_runtime_without_usable_gpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = InstallerPaths(home_override=tmp_path / "home")
    entry, blobs = _runtime_entry(tmp_path)
    calls: list[tuple[str, ...]] = []
    interpreter = _fake_provisioning(tmp_path, monkeypatch, blobs, calls, gpu_available=False)
    with pytest.raises(gpu_runtime.GpuRuntimeError, match="cannot use the cuda device"):
        gpu_runtime.provision_gpu_runtime(
            entry, device="cuda", paths=paths, python_executable=interpreter, consumer="reranker"
        )
    target = paths.data_dir / "gpu-runtimes" / "torch-gpu" / "cuda"
    assert not target.exists()  # staging discarded, nothing half-installed
    # The verified wheels stay cached so a retry does not re-download gigabytes.
    assert sorted(p.name for p in (paths.cache_dir / "gpu-wheels" / "cuda").iterdir()) == sorted(
        blobs
    )


def test_provisioning_checks_interpreter_abi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = InstallerPaths(home_override=tmp_path / "home")
    entry, blobs = _runtime_entry(tmp_path)
    entry["python_tag"] = "cp313"
    for wheel in entry["wheels"]:
        wheel["filename"] = wheel["filename"].replace("cp312", "cp313")
        wheel["url"] = wheel["url"].replace("cp312", "cp313")
    interpreter = _fake_provisioning(tmp_path, monkeypatch, blobs, [])
    with pytest.raises(gpu_runtime.GpuRuntimeError, match="built for cp313"):
        gpu_runtime.provision_gpu_runtime(
            entry, device="cuda", paths=paths, python_executable=interpreter, consumer="reranker"
        )
