"""Cross-platform unit tests for LedgerMind Local (Linux, macOS, Windows)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from ledgermind_local import paths as service_paths_mod
from ledgermind_local import platform as lm_platform
from ledgermind_local.core_gateway import sandbox, windows_sandbox
from ledgermind_local.installer import hardware, preflight
from ledgermind_local.installer import paths as installer_paths_mod
from ledgermind_local.installer.models import (
    EmbeddingApiConfig,
    EmbeddingConfig,
    GenerationConfig,
    InstallerConfig,
)
from ledgermind_local.installer.secrets import secret_service
from ledgermind_local.installer.targets.base import AdapterContext
from ledgermind_local.installer.targets.lifecycle import SPECS, LifecycleTargetAdapter


def test_current_platform_id_across_oses() -> None:
    cases = [
        ("Linux", "x86_64", "linux-x86_64"),
        ("Linux", "aarch64", "linux-aarch64"),
        ("Darwin", "arm64", "darwin-arm64"),
        ("Darwin", "x86_64", "darwin-x86_64"),
        ("Windows", "AMD64", "windows-x86_64"),
    ]
    for system, machine, expected in cases:
        with (
            mock.patch.object(lm_platform.std_platform, "system", return_value=system),
            mock.patch.object(
                lm_platform.std_platform, "machine", return_value=machine
            ),
        ):
            assert lm_platform.current_platform_id() == expected
            assert preflight.platform_id() == expected


def test_file_lock_and_is_file_lock_held_across_processes(tmp_path: Path) -> None:
    lock_path = tmp_path / "update.lock"
    assert lm_platform.is_file_lock_held(lock_path) is False

    src_dir = str(Path(lm_platform.__file__).resolve().parents[1])
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from ledgermind_local.platform import file_lock\n"
        "with file_lock(Path(sys.argv[1]), blocking=False) as acquired:\n"
        "    print(acquired, flush=True)\n"
        "    sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**lm_platform.os.environ, "PYTHONPATH": src_dir},
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "True"
        assert lm_platform.is_file_lock_held(lock_path) is True
        with lm_platform.file_lock(lock_path, blocking=False) as second:
            assert second is False
    finally:
        assert proc.stdin is not None
        proc.stdin.close()
        proc.wait(timeout=5)
    assert proc.returncode == 0
    assert lm_platform.is_file_lock_held(lock_path) is False


def test_windows_paths_and_executables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = tmp_path / "Local"
    roaming = tmp_path / "Roaming"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.delenv("LEDGERMIND_HOME", raising=False)

    with (
        mock.patch.object(lm_platform, "IS_WINDOWS", True),
        mock.patch.object(service_paths_mod, "IS_WINDOWS", True),
        mock.patch.object(installer_paths_mod, "IS_WINDOWS", True),
    ):
        sp = service_paths_mod.ServicePaths()
        assert sp.home == local / "ledgermind" / "local"
        assert sp.core_binary_file == sp.core_data_dir / "bin" / "ledgermind-core.exe"

        ip = installer_paths_mod.InstallerPaths()
        assert ip.config_dir == roaming / "ledgermind"
        assert ip.data_dir == local / "ledgermind"
        assert ip.bin_link == local / "ledgermind" / "bin" / "ledgermind.exe"


@pytest.mark.skipif(os.name == "nt", reason="seatbelt profile is macOS-only")
def test_seatbelt_profile_isolates_network_and_blocks_rounds_db(tmp_path: Path) -> None:
    core_dir = tmp_path / "core"
    local_dir = tmp_path / "local"
    rounds_db = local_dir / "rounds.db"
    core_bin_dir = tmp_path / "bin"
    core_dir.mkdir()
    local_dir.mkdir()
    core_bin_dir.mkdir()
    core_bin = core_bin_dir / "ledgermind-core"
    core_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    rounds_db.write_text("", encoding="utf-8")

    profile = sandbox._build_seatbelt_profile(
        (str(core_bin), "--database", str(core_dir / "knowledge.db")),
        core_dir,
        (local_dir,),
        rounds_database_path=rounds_db,
    )
    assert "(version 1)" in profile
    assert "(deny default)" in profile
    assert "(deny network*)" in profile
    assert f'(allow file-read* file-write* (subpath "{core_dir}"))' in profile
    assert f'(deny file-read* file-write* (subpath "{local_dir}"))' in profile
    assert f'(deny file-read* file-write* (literal "{rounds_db}"))' in profile


def test_windows_appcontainer_command_wrapping(tmp_path: Path) -> None:
    core_dir = tmp_path / "core"
    core_dir.mkdir()
    cmd = windows_sandbox.build_appcontainer_command(
        ("C:\\ledgermind\\ledgermind-core.exe", "--help"),
        core_dir,
        runtime_paths=(tmp_path / "runtime",),
        environment={"LEDGERMIND_CORE_DATA_DIR": str(core_dir), "RUST_BACKTRACE": "0"},
    )
    assert cmd[1:3] == ("-m", "ledgermind_local.core_gateway.windows_sandbox")
    assert "--core-dir" in cmd
    assert "--env-json" in cmd
    assert cmd[-2:] == ("C:\\ledgermind\\ledgermind-core.exe", "--help")


def test_preflight_macos_and_windows_skip_glibc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = installer_paths_mod.InstallerPaths(home_override=tmp_path / "home")
    monkeypatch.setattr(preflight, "detect_devices", lambda: ())

    with (
        mock.patch.object(preflight, "IS_LINUX", False),
        mock.patch.object(preflight, "IS_MACOS", True),
        mock.patch.object(preflight, "IS_WINDOWS", False),
        mock.patch.object(preflight, "platform_id", return_value="darwin-arm64"),
        mock.patch.object(
            preflight.shutil, "which", return_value="/usr/bin/sandbox-exec"
        ),
    ):
        result = preflight.check_preflight(
            paths, minimum_glibc="2.39", require_bubblewrap=True
        )
        assert result["platform"] == "darwin-arm64"
        assert result["libc"] == "n/a"
        assert result["sandbox_available"] is True

    with (
        mock.patch.object(preflight, "IS_LINUX", False),
        mock.patch.object(preflight, "IS_MACOS", False),
        mock.patch.object(preflight, "IS_WINDOWS", True),
        mock.patch.object(preflight, "platform_id", return_value="windows-x86_64"),
        mock.patch.object(preflight, "is_appcontainer_supported", return_value=True),
    ):
        result = preflight.check_preflight(
            paths, minimum_glibc="2.39", require_bubblewrap=True
        )
        assert result["platform"] == "windows-x86_64"
        assert result["sandbox_available"] is True


def test_hardware_macos_mps_and_ram_bytes() -> None:
    with (
        mock.patch.object(hardware, "IS_LINUX", False),
        mock.patch.object(hardware, "IS_MACOS", True),
        mock.patch.object(hardware, "IS_WINDOWS", False),
        mock.patch.object(hardware.platform, "machine", return_value="arm64"),
        mock.patch.object(
            hardware,
            "_command_output",
            side_effect=lambda cmd: "17179869184" if cmd[0] == "sysctl" else None,
        ),
    ):
        devices = hardware.detect_devices()
        kinds = {d.kind: d for d in devices}
        assert kinds["cpu"].memory_bytes == 17179869184
        assert "mps" in kinds
        assert kinds["mps"].memory_bytes == 17179869184


@pytest.mark.parametrize("home_name", ["home", "Иван Петров"])
def test_windows_lifecycle_hooks_copilot_and_cline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home_name: str
) -> None:
    from ledgermind_local.installer.targets import lifecycle as lc_mod

    home = tmp_path / home_name
    home.mkdir(parents=True, exist_ok=True)
    paths = installer_paths_mod.InstallerPaths(home_override=home)
    win_bin = tmp_path / "bin" / "ledgermind.exe"
    win_bin.parent.mkdir(parents=True)
    win_bin.write_text("exe", encoding="utf-8")
    paths.bin_link = win_bin

    cfg = InstallerConfig(
        semantic_language="en",
        generation=GenerationConfig(
            endpoint="https://provider.example/v1",
            token="token",
            model="model",
        ),
        embedding=EmbeddingConfig(
            mode="api",
            api=EmbeddingApiConfig(
                endpoint="https://provider.example/v1",
                token="token",
                model="embedding",
                dimensions=3,
            ),
        ),
    )
    context = AdapterContext(config=cfg, paths=paths)
    copilot_home = tmp_path / "copilot"
    cline_home = tmp_path / "cline"
    copilot_home.mkdir()
    cline_home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    monkeypatch.setenv("CLINE_HOME", str(cline_home))

    specs_by_id = {spec.target_id: spec for spec in SPECS}
    with mock.patch.object(lc_mod, "IS_WINDOWS", True):
        copilot = LifecycleTargetAdapter(specs_by_id["copilot"])
        copilot.install(context)
        copilot_data = json.loads(
            (tmp_path / "copilot" / "hooks" / "ledgermind.json").read_text()
        )
        first = copilot_data["hooks"]["sessionStart"][0]
        assert "powershell" in first
        assert "bash" not in first
        assert "ledgermind.exe" in first["powershell"]
        assert copilot.verify(context)["status"] == "passed"
        copilot.uninstall(context)

        cline = LifecycleTargetAdapter(specs_by_id["cline"])
        cline.install(context)
        ps_hook = tmp_path / "cline" / "hooks" / "UserPromptSubmit.ps1"
        assert ps_hook.is_file()
        assert ps_hook.read_bytes().startswith(b"\xef\xbb\xbf")
        assert "ledgermind.exe" in ps_hook.read_text(encoding="utf-8-sig")
        assert cline.verify(context)["status"] == "passed"
        cline.uninstall(context)
        assert not ps_hook.exists()


def test_macos_keychain_secret_store() -> None:
    store = secret_service.SecretServiceStore()
    with (
        mock.patch.object(secret_service, "IS_MACOS", True),
        mock.patch.object(
            secret_service.shutil, "which", return_value="/usr/bin/security"
        ),
        mock.patch.object(
            secret_service.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout="secret-val\n"),
        ) as run_mock,
    ):
        assert store.available() is True
        assert store.get("api-key") == "secret-val"
        assert run_mock.call_args.args[0][:3] == [
            "security",
            "find-generic-password",
            "-s",
        ]
