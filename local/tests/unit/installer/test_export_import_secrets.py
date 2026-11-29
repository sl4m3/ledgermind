"""Reranker credential survives export/import without plaintext config."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ledgermind_local.installer.config_writer import (
    load_installer_config,
    select_secret_backend,
    write_installer_config,
)
from ledgermind_local.installer.models import (
    EmbeddingApiConfig,
    EmbeddingConfig,
    GenerationConfig,
    InstallerConfig,
    RerankerApiConfig,
    RerankerConfig,
)
from ledgermind_local.installer.operations.export_config import export_config
from ledgermind_local.installer.operations.import_config import import_config
from ledgermind_local.installer.paths import InstallerPaths


def _config() -> InstallerConfig:
    return InstallerConfig(
        semantic_language="en",
        generation=GenerationConfig(
            endpoint="https://provider.example/v1",
            token="generation-secret",
            model="generation",
        ),
        embedding=EmbeddingConfig(
            mode="api",
            api=EmbeddingApiConfig(
                endpoint="https://provider.example/v1",
                token="embedding-secret",
                model="embedding",
                dimensions=3,
            ),
        ),
        reranker=RerankerConfig(
            mode="api",
            api=RerankerApiConfig(
                endpoint="https://openrouter.ai/api/v1/rerank",
                token="reranker-secret",
                model="nvidia/nemotron-3.5-rerank-8b:free",
            ),
        ),
    )


def test_export_import_preserves_reranker_secret_ref(tmp_path: Path) -> None:
    source = InstallerPaths(home_override=tmp_path / "source")
    target = InstallerPaths(home_override=tmp_path / "target")
    write_installer_config(_config(), source)
    export_path = tmp_path / "export.json"
    result = export_config(paths=source, out=export_path, include_secrets=True)

    assert result["status"] == "passed"
    exported = json.loads(export_path.read_text(encoding="utf-8"))
    assert exported["secrets"]["reranker-api"] == "reranker-secret"
    assert os.stat(export_path).st_mode & 0o777 == 0o600
    assert "reranker-secret" not in source.config_file.read_text(encoding="utf-8")

    import_config(paths=target, file=export_path)
    backend = select_secret_backend(target)
    assert backend.get("reranker-api") == "reranker-secret"
    imported = load_installer_config(target.config_file)
    assert imported.reranker.api is not None
    assert imported.reranker.api.token is None
    assert imported.reranker.api.secret_ref == "reranker-api"
    assert "reranker-secret" not in target.config_file.read_text(encoding="utf-8")


def test_export_without_secrets_does_not_include_reranker_token(tmp_path: Path) -> None:
    paths = InstallerPaths(home_override=tmp_path / "home")
    write_installer_config(_config(), paths)
    output = tmp_path / "safe-export.json"
    export_config(paths=paths, out=output, include_secrets=False)

    exported = json.loads(output.read_text(encoding="utf-8"))
    assert "secrets" not in exported
    assert "reranker-secret" not in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", ["api", "local"])
def test_safe_config_never_contains_plaintext_reranker_token(
    tmp_path: Path, mode: str
) -> None:
    paths = InstallerPaths(home_override=tmp_path / "home")
    config = _config()
    if mode == "local":
        config = config.model_copy(
            update={
                "reranker": config.reranker.model_copy(
                    update={"api": None, "mode": "disabled"}
                )
            }
        )
    write_installer_config(config, paths)
    assert "reranker-secret" not in paths.config_file.read_text(encoding="utf-8")
