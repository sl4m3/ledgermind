from __future__ import annotations

import argparse
import hashlib
import importlib.util
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]


def _release_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "release_local_under_test", ROOT / "scripts" / "release-local.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _assets(tmp_path: Path) -> Path:
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "ledgermind-installer-linux-x86_64").write_bytes(b"installer")
    (assets / "install.sh").write_bytes(b"bootstrap")
    return assets


def test_checksums_command_records_every_asset_in_sha256sum_format(
    tmp_path: Path,
) -> None:
    release = _release_script()
    assets = _assets(tmp_path)
    checksums_dir = tmp_path / "checksums"

    exit_code = release.main(
        [
            "checksums",
            "--assets-dir",
            str(assets),
            "--checksums-dir",
            str(checksums_dir),
        ]
    )

    destination = checksums_dir / f"{release._version(ROOT)}.sha256"
    assert exit_code == 0
    assert destination.read_text(encoding="utf-8") == (
        f"{_digest(b'bootstrap')}  install.sh\n"
        f"{_digest(b'installer')}  ledgermind-installer-linux-x86_64\n"
    )


def test_checksums_command_never_replaces_an_existing_record(tmp_path: Path) -> None:
    release = _release_script()
    assets = _assets(tmp_path)
    checksums_dir = tmp_path / "checksums"
    namespace = argparse.Namespace(
        assets_dir=assets, checksums_dir=checksums_dir, command="checksums"
    )
    first = release.write_checksums(namespace)
    recorded = first.read_text(encoding="utf-8")
    (assets / "install.sh").write_bytes(b"changed after publication")

    try:
        release.write_checksums(namespace)
    except release.ReleaseError as exc:
        assert "already exists" in str(exc)
    else:
        raise AssertionError("an existing checksum record was replaced")
    assert first.read_text(encoding="utf-8") == recorded


def test_checksums_command_requires_a_directory_with_assets(tmp_path: Path) -> None:
    release = _release_script()
    empty = tmp_path / "empty"
    empty.mkdir()

    exit_code = release.main(
        [
            "checksums",
            "--assets-dir",
            str(empty),
            "--checksums-dir",
            str(tmp_path / "checksums"),
        ]
    )

    assert exit_code == 2
    assert not (tmp_path / "checksums").exists()
