from __future__ import annotations

from pathlib import Path

import pytest

from ledgermind_local.cli import main


@pytest.fixture
def user_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.delenv("LEDGERMIND_HOME", raising=False)
    return home


def _installed(user_home: Path) -> Path:
    return user_home / ".local" / "share" / "ledgermind" / "local"


def _legacy(user_home: Path) -> Path:
    return user_home / ".ledgermind" / "local"


def test_rotate_token_without_home_rotates_the_installed_service_token(
    user_home: Path,
) -> None:
    installed = _installed(user_home)
    assert main(["--home", str(installed), "init", "--semantic-language", "ru"]) == 0
    original = (installed / "server.token").read_text(encoding="utf-8")

    assert main(["rotate-token"]) == 0

    assert (installed / "server.token").read_text(encoding="utf-8") != original
    assert not _legacy(user_home).exists()


def test_init_without_home_uses_the_installed_directory_without_legacy(
    user_home: Path,
) -> None:
    assert main(["init", "--semantic-language", "ru"]) == 0

    installed = _installed(user_home)
    assert (installed / "config.json").is_file()
    assert (installed / "server.token").is_file()
    assert not _legacy(user_home).exists()


def test_legacy_directory_is_used_with_a_warning_when_no_installation_exists(
    user_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    legacy = _legacy(user_home)
    assert main(["--home", str(legacy), "init", "--semantic-language", "ru"]) == 0
    original = (legacy / "server.token").read_text(encoding="utf-8")
    capsys.readouterr()

    assert main(["rotate-token"]) == 0

    assert (legacy / "server.token").read_text(encoding="utf-8") != original
    assert "using legacy directory" in capsys.readouterr().err


def test_installed_service_takes_precedence_over_legacy_directory(
    user_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    installed = _installed(user_home)
    legacy = _legacy(user_home)
    assert main(["--home", str(installed), "init", "--semantic-language", "ru"]) == 0
    assert main(["--home", str(legacy), "init", "--semantic-language", "ru"]) == 0
    installed_token = (installed / "server.token").read_text(encoding="utf-8")
    legacy_token = (legacy / "server.token").read_text(encoding="utf-8")
    capsys.readouterr()

    assert main(["rotate-token"]) == 0

    assert (installed / "server.token").read_text(encoding="utf-8") != installed_token
    assert (legacy / "server.token").read_text(encoding="utf-8") == legacy_token
    assert "legacy" not in capsys.readouterr().err
