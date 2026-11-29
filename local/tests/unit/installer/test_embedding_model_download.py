from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from ledgermind_local.installer.embeddings.model_download import download_model
from ledgermind_local.installer.embeddings.verification import (
    verify_local_runtime_inference,
    verify_model_files,
)
from ledgermind_local.installer.errors import ConfigurationError
from ledgermind_local.installer.paths import InstallerPaths


def test_signed_model_download_supports_sentence_transformer_subdirectories(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.json"
    source.write_bytes(b"{}")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    entry = {
        "id": "nemotron",
        "files": [
            {
                "name": "1_Pooling/config.json",
                "url": source.as_uri(),
                "size": 2,
                "sha256": digest,
            }
        ],
    }

    model_dir = download_model(entry, InstallerPaths(home_override=tmp_path / "home"))

    assert (model_dir / "1_Pooling" / "config.json").read_bytes() == b"{}"
    assert verify_model_files(model_dir, entry)["files_checked"] == 1


def test_signed_model_download_rejects_catalog_path_traversal(tmp_path: Path) -> None:
    entry = {
        "id": "nemotron",
        "files": [{"name": "../escape", "url": "https://example.invalid/file"}],
    }

    with pytest.raises(ConfigurationError, match="path is invalid"):
        download_model(entry, InstallerPaths(home_override=tmp_path / "home"))


def test_generalized_downloader_keeps_snapshot_revision_directory(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.json"
    source.write_bytes(b'{"model_type":"reranker"}\n')
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    revision = "e61197ed45024b0ed8a2d74b80b4d909f1255473"
    entry = {
        "id": "qwen3-reranker-0.6b",
        "files": [
            {
                "name": f"snapshots/{revision}/config.json",
                "url": source.as_uri(),
                "size": source.stat().st_size,
                "sha256": digest,
            }
        ],
    }

    model_dir = download_model(
        entry, InstallerPaths(home_override=tmp_path / "home"), label="reranker"
    )

    target = model_dir / "snapshots" / revision / "config.json"
    assert target.read_bytes() == source.read_bytes()
    assert verify_model_files(model_dir, entry, label="reranker")["files_checked"] == 1


def test_signed_download_rejects_wrong_size_and_hash(tmp_path: Path) -> None:
    from ledgermind_local.installer.errors import DownloadError

    source = tmp_path / "source.json"
    source.write_bytes(b"{}")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    paths = InstallerPaths(home_override=tmp_path / "home")

    bad_size = {
        "id": "model",
        "files": [
            {"name": "config.json", "url": source.as_uri(), "size": 3, "sha256": digest}
        ],
    }
    with pytest.raises(DownloadError, match="size does not match"):
        download_model(bad_size, paths)

    bad_hash = {
        "id": "other",
        "files": [
            {
                "name": "config.json",
                "url": source.as_uri(),
                "size": 2,
                "sha256": "0" * 64,
            }
        ],
    }
    with pytest.raises(DownloadError, match="SHA-256"):
        download_model(bad_hash, paths)


def test_local_runtime_smoke_uses_bundled_python_and_both_roles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The smoke never runs the runtime's own (virtualenv) bin/python3: its
    # pyvenv.cfg points at the machine that built it.  It uses the bundled
    # interpreter with the bundle code first and the runtime site-packages last.
    interpreter = tmp_path / "bundle" / "python" / "runtime" / "bin" / "python3.12"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("#!/bin/sh\n", encoding="utf-8")
    packages = tmp_path / "runtime" / "lib" / "python3.12" / "site-packages"
    packages.mkdir(parents=True)
    code = [tmp_path / "bundle" / "python" / "local", tmp_path / "bundle" / "python" / "site-packages"]
    model = tmp_path / "model"
    model.mkdir()
    captured: dict[str, object] = {}

    def fake_run(
        command: tuple[str, ...], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        captured["command"] = command
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            command, 0, stdout='{"status":"passed","dimensions":2048}\n', stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("PYTHONHOME", "/should/not/leak")

    result = verify_local_runtime_inference(
        python_executable=interpreter,
        code_paths=code,
        runtime_site_packages=packages,
        model_path=model,
        device="cpu",
        dimensions=2048,
    )

    assert result["status"] == "passed"
    command = captured["command"]
    assert isinstance(command, tuple)
    assert command[0] == str(interpreter)
    assert command[1] == "-s"
    assert 'role="query"' in command[3]
    assert 'role="passage"' in command[3]
    environment = captured["kwargs"]["env"]  # type: ignore[index]
    assert environment["PYTHONPATH"].split(":") == [*map(str, code), str(packages)]
    assert environment["PYTHONNOUSERSITE"] == "1"
    assert "PYTHONHOME" not in environment


def test_model_verification_checks_size_and_digest(tmp_path: Path) -> None:
    from ledgermind_local.installer.embeddings.verification import verify_model_files

    (tmp_path / "config.json").write_bytes(b"{}")
    entry = {
        "files": [
            {
                "name": "config.json",
                "size": 3,
                "sha256": hashlib.sha256(b"{}").hexdigest(),
            }
        ]
    }
    with pytest.raises(ValueError, match="size mismatch"):
        verify_model_files(tmp_path, entry)
    entry["files"][0]["size"] = 2
    assert verify_model_files(tmp_path, entry)["files_checked"] == 1
