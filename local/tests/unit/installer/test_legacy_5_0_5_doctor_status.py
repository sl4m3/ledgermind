"""doctor and status on the real 5.0.5 configuration fixtures.

``tests/fixtures/legacy_5_0_5`` holds outputs of the 5.0.5 code; see
``test_legacy_5_0_5_formats.py`` for how they were generated.  They are laid out
in a temporary installation, and their ``/fixture-home`` placeholder is rebased
onto that installation.  Provider probes are stubbed, so nothing goes online.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from ledgermind_local.installer import cli
from ledgermind_local.installer.config_writer import (
    build_local_config,
    ensure_runtime_tokens,
    load_installer_config,
)
from ledgermind_local.installer.errors import ExitCode
from ledgermind_local.installer.operations.doctor import doctor
from ledgermind_local.installer.operations.status import status
from ledgermind_local.installer.paths import InstallerPaths
from ledgermind_local.installer.permissions import ensure_private_file
from ledgermind_local.installer.reranker.validation import (
    LEGACY_CPU_RERANKER,
    remediation_for,
)

doctor_mod = importlib.import_module("ledgermind_local.installer.operations.doctor")

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "legacy_5_0_5"
PLACEHOLDER_HOME = "/fixture-home"
# RuntimeSupervisor.status() appends a pid line to this lock on every call, whatever
# the configuration; it is the only change allowed for doctor and status.
RUNTIME_LOCK = ".local/state/ledgermind/runtime.lock"


def _rebase(value: Any, home: Path) -> Any:
    """Replace the placeholder home in every string path of a fixture payload."""

    if isinstance(value, str) and value.startswith(PLACEHOLDER_HOME):
        return str(home) + value[len(PLACEHOLDER_HOME) :]
    if isinstance(value, dict):
        return {key: _rebase(item, home) for key, item in value.items()}
    if isinstance(value, list):
        return [_rebase(item, home) for item in value]
    return value


def _place(name: str, target: Path, home: Path) -> None:
    payload = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    text = json.dumps(
        _rebase(payload, home), ensure_ascii=False, indent=2, sort_keys=True
    )
    ensure_private_file(target)
    target.write_text(text + "\n", encoding="utf-8")


def _make_release(paths: InstallerPaths, version: str) -> Path:
    release: Path = paths.release_dir(version)
    release.mkdir(parents=True, exist_ok=True)
    (release / "bundle-manifest.json").write_text(
        json.dumps({"release_version": version}), encoding="utf-8"
    )
    return release


def _install_release(paths: InstallerPaths, version: str) -> Path:
    paths.ensure()
    release = _make_release(paths, version)
    paths.current_link.parent.mkdir(parents=True, exist_ok=True)
    paths.current_link.symlink_to(release)
    return release


def _tree(root: Path) -> dict[str, tuple[str, bytes | str]]:
    """Every file, directory and symlink under root, for no-change assertions."""

    tree: dict[str, tuple[str, bytes | str]] = {}
    for current, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            path = Path(current) / name
            key = path.relative_to(root).as_posix()
            if path.is_symlink():
                tree[key] = ("symlink", os.readlink(path))
            elif path.is_file():
                tree[key] = ("file", path.read_bytes())
            else:
                tree[key] = ("dir", "")
    return tree


def _changed(
    before: dict[str, tuple[str, bytes | str]],
    after: dict[str, tuple[str, bytes | str]],
) -> set[str]:
    """Relative paths whose type, content, or symlink target differs."""

    return {
        key for key in before.keys() | after.keys() if before.get(key) != after.get(key)
    }


def _stub_provider_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep doctor offline: the CLI runs provider probes by default."""

    monkeypatch.setattr(
        doctor_mod, "probe_generation", lambda *_a, **_k: {"status": "passed"}
    )
    monkeypatch.setattr(
        doctor_mod, "probe_embedding_api", lambda *_a, **_k: {"status": "passed"}
    )


def _fixture_installation(tmp_path: Path) -> InstallerPaths:
    """A 5.0.5 installation whose configuration files are the fixtures.

    profiles.json and the tokens are not fixtures.  They exist so that doctor
    reaches its runtime-config checks, and the tokens are random as the installer
    makes them.
    """

    home = tmp_path / "home"
    paths = InstallerPaths(home_override=home)
    paths.ensure()
    _install_release(paths, "5.0.5")
    _place("installer-config.json", paths.config_file, home)
    _place("local-config.json", paths.config_dir / "local-config.json", home)
    _place("local-config.json", paths.data_dir / "local" / "config.json", home)
    ensure_private_file(paths.profiles_file)
    paths.profiles_file.write_text('{"profiles": []}\n', encoding="utf-8")
    ensure_runtime_tokens(paths)
    return paths


def _config_files(paths: InstallerPaths) -> tuple[Path, ...]:
    return (
        paths.config_file,
        paths.config_dir / "local-config.json",
        paths.data_dir / "local" / "config.json",
    )


def _digests(paths: InstallerPaths) -> dict[Path, str]:
    return {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in _config_files(paths)
    }


def _assert_legacy_reranker(reranker: dict[str, Any]) -> None:
    assert reranker["status"] == "invalid"
    assert reranker["code"] == LEGACY_CPU_RERANKER
    assert reranker["remediation"] == remediation_for(LEGACY_CPU_RERANKER)


def _assert_text_reports_legacy_reranker(text: str) -> None:
    assert f"invalid ({LEGACY_CPU_RERANKER}: " in text
    remediations = [
        line.split("Remediation:", 1)[1].strip()
        for line in text.splitlines()
        if "Remediation:" in line
    ]
    assert remediation_for(LEGACY_CPU_RERANKER) in remediations


def test_doctor_and_status_operations_report_the_legacy_reranker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _fixture_installation(tmp_path)
    home = tmp_path / "home"
    digests = _digests(paths)
    tree = _tree(home)
    _stub_provider_probes(monkeypatch)

    report = doctor(
        paths=paths, full_smoke=False, probe_providers=False, verify_integrations=False
    )
    payload = status(paths=paths)

    assert report["status"] == "failed"
    _assert_legacy_reranker(report["reranker"])
    _assert_legacy_reranker(payload["reranker"])
    # The runtime-config checks parsed the 5.0.5 projection and compared both
    # copies without raising; the only failure there is the Core binary, which
    # the fixtures do not ship.
    local_config = report["configuration"]["local_config"]
    assert local_config["status"] == "failed"
    assert local_config["error"].startswith("configured Core artifact is missing")
    assert _digests(paths) == digests
    assert _changed(tree, _tree(home)) <= {RUNTIME_LOCK}


def test_cli_doctor_and_status_json_report_the_legacy_reranker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = _fixture_installation(tmp_path)
    home = tmp_path / "home"
    digests = _digests(paths)
    tree = _tree(home)
    _stub_provider_probes(monkeypatch)

    exit_code = cli.main(["doctor", "--json", "--no-smoke", "--home", str(home)])
    assert exit_code == int(ExitCode.DOCTOR_FAILED)
    doctor_payload = json.loads(capsys.readouterr().out)
    _assert_legacy_reranker(doctor_payload["steps"][-1]["data"]["reranker"])

    exit_code = cli.main(["status", "--json", "--home", str(home)])
    assert exit_code == int(ExitCode.SUCCESS)
    status_payload = json.loads(capsys.readouterr().out)
    _assert_legacy_reranker(status_payload["steps"][-1]["data"]["reranker"])

    assert _digests(paths) == digests
    assert _changed(tree, _tree(home)) <= {RUNTIME_LOCK}


def test_cli_doctor_and_status_text_show_code_and_remediation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _fixture_installation(tmp_path)
    home = tmp_path / "home"
    _stub_provider_probes(monkeypatch)

    exit_code = cli.main(["doctor", "--no-smoke", "--home", str(home)])
    assert exit_code == int(ExitCode.DOCTOR_FAILED)
    _assert_text_reports_legacy_reranker(capsys.readouterr().out)

    exit_code = cli.main(["status", "--home", str(home)])
    assert exit_code == int(ExitCode.SUCCESS)
    _assert_text_reports_legacy_reranker(capsys.readouterr().out)


def test_installer_projection_of_the_legacy_fixture_builds(tmp_path: Path) -> None:
    """doctor never builds this projection; the projection itself must not raise."""

    config = load_installer_config(FIXTURES / "installer-config.json")
    projection = build_local_config(
        config, InstallerPaths(home_override=tmp_path / "home")
    )

    assert projection.semantic_language == config.semantic_language
