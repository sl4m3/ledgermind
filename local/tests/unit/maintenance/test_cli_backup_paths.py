from __future__ import annotations

from pathlib import Path

import pytest
from ledgermind_local import cli
from ledgermind_local.config import LocalConfig
from ledgermind_local.paths import ServicePaths


class _Gateway:
    def close(self) -> None:  # pragma: no cover - only used on failure
        pass


def _config(**overrides: object) -> LocalConfig:
    return LocalConfig(config_version=1, semantic_language="ru", **overrides)


def test_backup_service_uses_core_dir_of_installed_knowledge_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The installer writes absolute paths under the memory data root, which is
    # not <home>/../core. Core's exchange directory lives next to knowledge.db.
    home = tmp_path / "install" / "local"
    memory_root = tmp_path / "data" / "memory"
    config = _config(
        rounds_database_path=str(memory_root / "rounds.db"),
        knowledge_database_path=str(memory_root / "core" / "knowledge.db"),
    )
    monkeypatch.setattr(cli, "_build_core_gateway", lambda **_kwargs: _Gateway())

    _gateway, service = cli._build_core_backup_service(
        paths=ServicePaths(home), config=config
    )

    assert service.core_data_dir == memory_root / "core"
    assert service.rounds_database_path == memory_root / "rounds.db"


def test_backup_service_default_layout_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "local"
    monkeypatch.setattr(cli, "_build_core_gateway", lambda **_kwargs: _Gateway())

    _gateway, service = cli._build_core_backup_service(
        paths=ServicePaths(home), config=_config()
    )

    assert service.core_data_dir.resolve() == (tmp_path / "core").resolve()
