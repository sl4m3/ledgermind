"""Cross-platform unit tests for LedgerMind Local (Linux, macOS, Windows)."""

from __future__ import annotations

import importlib
import json
import os
import select
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from ledgermind_local import paths as service_paths_mod
from ledgermind_local import platform as lm_platform
from ledgermind_local.core_gateway import sandbox, windows_sandbox
from ledgermind_local.core_gateway.isolation import IsolationCapabilities
from ledgermind_local.installer import hardware, preflight
from ledgermind_local.installer import paths as installer_paths_mod
from ledgermind_local.installer.errors import UnsupportedPlatformError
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


@pytest.mark.parametrize("machine", ["aarch64", "arm64"])
def test_linux_aarch64_is_refused_with_a_clear_message(machine: str) -> None:
    with (
        mock.patch.object(lm_platform.std_platform, "system", return_value="Linux"),
        mock.patch.object(lm_platform.std_platform, "machine", return_value=machine),
    ):
        with pytest.raises(ValueError, match="published for Linux x86_64 only"):
            lm_platform.current_platform_id()
        with pytest.raises(
            UnsupportedPlatformError, match="published for Linux x86_64 only"
        ):
            preflight.platform_id()


def test_update_check_refuses_linux_aarch64_before_any_release_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    update_module = importlib.import_module(
        "ledgermind_local.installer.operations.update"
    )
    monkeypatch.setattr(lm_platform.std_platform, "system", lambda: "Linux")
    monkeypatch.setattr(lm_platform.std_platform, "machine", lambda: "aarch64")
    # The fetched manifest is a placeholder: the platform check must refuse
    # before the update reads any platform record from it.
    placeholder = (tmp_path / "manifest.json", tmp_path / "sig", object())
    monkeypatch.setattr(
        update_module, "fetch_manifest", lambda *_args, **_kwargs: placeholder
    )
    paths = installer_paths_mod.InstallerPaths(home_override=tmp_path / "home")

    with pytest.raises(
        UnsupportedPlatformError, match="published for Linux x86_64 only"
    ):
        update_module.check_update(paths=paths, public_key=b"\x00" * 32)
    assert not paths.current_link.exists()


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


def test_macos_keychain_put_passes_secret_on_stdin_not_argv() -> None:
    store = secret_service.SecretServiceStore()
    secret = "s3cr3t value & $HOME 'quoted'"
    with (
        mock.patch.object(secret_service, "IS_MACOS", True),
        mock.patch.object(
            secret_service.shutil, "which", return_value="/usr/bin/security"
        ),
        mock.patch.object(
            secret_service.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
        ) as run_mock,
    ):
        store.put("api-key", secret)

    argv = run_mock.call_args.args[0]
    assert argv == ["security", "-i"]
    assert all(secret not in part for part in argv)
    assert run_mock.call_args.kwargs["input"] == (
        f'add-generic-password -U -s "ledgermind" -a "api-key" -w "{secret}"\n'
    )


def test_macos_keychain_put_reports_nonzero_status_without_secret() -> None:
    store = secret_service.SecretServiceStore()
    secret = "failing-SECRET-value"
    with (
        mock.patch.object(secret_service, "IS_MACOS", True),
        mock.patch.object(
            secret_service.shutil, "which", return_value="/usr/bin/security"
        ),
        mock.patch.object(
            secret_service.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=1, stdout="", stderr=""),
        ),
        pytest.raises(RuntimeError, match="status 1") as exc_info,
    ):
        store.put("api-key", secret)

    assert secret not in str(exc_info.value)


@pytest.mark.parametrize("unsafe", ['pa"ss', "pa\\ss", "pa\nss", "pa\rss", "pa\x00ss"])
def test_macos_keychain_put_rejects_unsafe_secret_without_running_security(
    unsafe: str,
) -> None:
    store = secret_service.SecretServiceStore()
    secret = f"front{unsafe}SECRET-tail"
    with (
        mock.patch.object(secret_service, "IS_MACOS", True),
        mock.patch.object(
            secret_service.shutil, "which", return_value="/usr/bin/security"
        ),
        mock.patch.object(secret_service.subprocess, "run") as run_mock,
        pytest.raises(ValueError, match="secret contains") as exc_info,
    ):
        store.put("api-key", secret)

    run_mock.assert_not_called()
    assert "SECRET" not in str(exc_info.value)


def test_core_supervisor_windows_pipe_thread_real_ipc_timeout_and_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.core_gateway import supervisor as supervisor_mod
    from ledgermind_local.core_gateway.isolation import IsolationRequirements

    monkeypatch.setattr(supervisor_mod, "IS_WINDOWS", True)
    monkeypatch.setattr(
        supervisor_mod,
        "build_sandbox_plan",
        lambda cmd, **_kw: SimpleNamespace(
            command=tuple(cmd),
            capabilities=IsolationCapabilities(sandbox_backend="test-pipe"),
        ),
    )

    core_bin = Path(
        "/home/stanislav/Проекты/ledgermind/ledgermind-platform/core/target/debug/ledgermind-core"
    )
    core_data = tmp_path / "core"
    core_data.mkdir()

    # 1. Real compiled Core daemon binary (when present on dev/build host) or Python IPC responder.
    if core_bin.is_file():
        db_path = core_data / "knowledge.db"
        sup = supervisor_mod.CoreSupervisor(
            [str(core_bin), "--database", str(db_path)],
            startup_timeout_seconds=5.0,
            operation_timeout_seconds=5.0,
            core_data_dir=core_data,
            semantic_language="ru",
            isolation_requirements=IsolationRequirements(),
            strict_isolation=False,
        )
        try:
            health = sup.request("health", {})
            assert health["healthy"] is True
        finally:
            sup.close()

    # 2. Slow responder triggers CoreSupervisorTimeout via queue timeout without select.select.
    slow_script = tmp_path / "slow_core.py"
    slow_script.write_text(
        "import json, sys, time\n"
        "def read_frame():\n"
        "    hdr = sys.stdin.buffer.read(4)\n"
        "    if not hdr: return None\n"
        "    n = int.from_bytes(hdr, 'big')\n"
        "    return json.loads(sys.stdin.buffer.read(n).decode('utf-8'))\n"
        "def write_frame(obj):\n"
        "    b = json.dumps(obj).encode('utf-8')\n"
        "    sys.stdout.buffer.write(len(b).to_bytes(4, 'big') + b)\n"
        "    sys.stdout.buffer.flush()\n"
        "hs = read_frame()\n"
        "write_frame({'protocol_version': 1, 'request_id': hs['request_id'], 'status': 'ok', 'result': {'protocol_version': 1, 'core_version': '0.1.0', 'knowledge_schema_version': 1, 'supported_operations': ['handshake', 'health']}})\n"
        "req = read_frame()\n"
        "if req:\n"
        "    time.sleep(2.0)\n",
        encoding="utf-8",
    )
    slow_sup = supervisor_mod.CoreSupervisor(
        [sys.executable, str(slow_script)],
        startup_timeout_seconds=3.0,
        operation_timeout_seconds=0.15,
        core_data_dir=core_data,
        semantic_language="en",
        isolation_requirements=IsolationRequirements(),
        strict_isolation=False,
    )
    with mock.patch.object(
        select,
        "select",
        side_effect=AssertionError("select.select must not be used on Windows pipes"),
    ):
        try:
            with pytest.raises(supervisor_mod.CoreSupervisorTimeout):
                slow_sup.request("health", {})
        finally:
            slow_sup.close()

    # 3. Immediate-exit responder triggers CoreSupervisorCrashed.
    crash_script = tmp_path / "crash_core.py"
    crash_script.write_text(
        "import json, sys\n"
        "hdr = sys.stdin.buffer.read(4)\n"
        "n = int.from_bytes(hdr, 'big')\n"
        "hs = json.loads(sys.stdin.buffer.read(n).decode('utf-8'))\n"
        "b = json.dumps({'protocol_version': 1, 'request_id': hs['request_id'], 'status': 'ok', 'result': {'protocol_version': 1, 'core_version': '0.1.0', 'knowledge_schema_version': 1, 'supported_operations': ['handshake', 'health']}}).encode('utf-8')\n"
        "sys.stdout.buffer.write(len(b).to_bytes(4, 'big') + b)\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stderr.write('simulated crash\\n')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    crash_sup = supervisor_mod.CoreSupervisor(
        [sys.executable, str(crash_script)],
        startup_timeout_seconds=3.0,
        operation_timeout_seconds=1.0,
        core_data_dir=core_data,
        semantic_language="en",
        isolation_requirements=IsolationRequirements(),
        strict_isolation=False,
    )
    try:
        with pytest.raises(supervisor_mod.CoreSupervisorCrashed):
            crash_sup.request("health", {})
    finally:
        crash_sup.close()


def test_seatbelt_profile_orders_nested_blocked_parent_and_rounds_sidecars(
    tmp_path: Path,
) -> None:
    blocked_parent = tmp_path / "local"
    core_dir = blocked_parent / "core"
    rounds_db = blocked_parent / "rounds.db"
    blocked_parent.mkdir()
    core_dir.mkdir()
    rounds_db.write_bytes(b"")

    profile = sandbox._build_seatbelt_profile(
        ["/usr/local/bin/ledgermind-core"],
        core_dir,
        [blocked_parent],
        rounds_database_path=rounds_db,
    )
    deny_parent = f'(deny file-read* file-write* (subpath "{blocked_parent}"))'
    allow_core = f'(allow file-read* file-write* (subpath "{core_dir}"))'
    assert profile.index(deny_parent) < profile.index(allow_core)
    assert f'(literal "{rounds_db}")' in profile
    assert f'(literal "{rounds_db.with_name(rounds_db.name + "-wal")}")' in profile
    assert f'(literal "{rounds_db.with_name(rounds_db.name + "-shm")}")' in profile


def test_windows_junction_and_bin_copy_fallback_without_symlink_privilege(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.installer import paths as paths_mod
    from ledgermind_local.installer import transaction as tx_mod
    from ledgermind_local.installer.operations import common as common_ops

    paths = paths_mod.InstallerPaths(home_override=tmp_path / "home")
    release = paths.release_dir("5.10.0")
    bin_dir = release / "bin"
    bin_dir.mkdir(parents=True)
    exe = bin_dir / "ledgermind.exe"
    exe.write_bytes(b"MZ-test")
    paths.releases_dir.mkdir(parents=True, exist_ok=True)
    paths.bin_home.mkdir(parents=True, exist_ok=True)

    created_junctions: list[tuple[str, str]] = []

    def fake_create_junction(src: str, dst: str) -> None:
        created_junctions.append((src, dst))
        Path(dst).mkdir(parents=True, exist_ok=True)

    orig_symlink = Path.symlink_to

    def deny_symlink(self: Path, target: object, target_is_directory: bool = False) -> None:
        raise OSError(1314, "A required privilege is not held by the client")

    monkeypatch.setattr(lm_platform, "IS_WINDOWS", True)
    monkeypatch.setattr(tx_mod, "IS_WINDOWS", True)
    monkeypatch.setattr(common_ops, "IS_WINDOWS", True)
    monkeypatch.setattr(
        common_ops, "executable_name", lambda b: f"{b}.exe" if not b.endswith(".exe") else b
    )
    paths.bin_link = paths.bin_home / "ledgermind.exe"

    fake_winapi = SimpleNamespace(CreateJunction=fake_create_junction)
    with (
        mock.patch.dict(sys.modules, {"_winapi": fake_winapi}),
        mock.patch.object(Path, "symlink_to", deny_symlink),
    ):
        lm_platform.atomic_dir_link(release, paths.current_link)
        assert created_junctions
        assert paths.current_link.is_dir()

        # Simulate junctions being recognized during bin copy fallback.
        with mock.patch.object(Path, "exists", return_value=True):
            # Restore real exists for non-current paths; simpler: just write real file under junction dir.
            pass
    (paths.current_link / "bin").mkdir(parents=True, exist_ok=True)
    (paths.current_link / "bin" / "ledgermind.exe").write_bytes(b"MZ-test")
    with mock.patch.object(Path, "symlink_to", deny_symlink):
        common_ops.install_bin_link(paths)
    assert paths.bin_link.is_file()
    assert paths.bin_link.read_bytes() == b"MZ-test"
    # Avoid leaving custom patched symlink around.
    assert Path.symlink_to is orig_symlink


def test_runtime_supervisor_windows_and_coordinated_restore_sync_and_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.installer import cli as installer_cli
    from ledgermind_local.installer import paths as paths_mod
    from ledgermind_local.maintenance import coordinated_restore
    from ledgermind_local.runtime import supervisor as rt_sup

    # 1. RuntimeSupervisor._live_pid uses is_pid_running on Windows (never os.kill)
    with (
        mock.patch.object(rt_sup, "is_pid_running", return_value=True) as running_mock,
        mock.patch.object(os, "kill", side_effect=AssertionError("os.kill forbidden")),
    ):
        assert rt_sup.RuntimeSupervisor._live_pid(4242) == 4242
        running_mock.assert_called_once_with(4242)

    # 2. CoordinatedRestoreService._sync_directory is a no-op on Windows even without os.O_DIRECTORY
    with (
        mock.patch.object(coordinated_restore, "IS_WINDOWS", True),
        mock.patch.object(os, "open", side_effect=AssertionError("no open on win")),
    ):
        coordinated_restore._sync_directory(tmp_path)

    # 3. LifecycleTargetAdapter Windows copilot (`& '...'`) + claude-code (`"shell": "bash"`)
    paths = paths_mod.InstallerPaths(home_override=tmp_path / "home")
    paths.bin_home.mkdir(parents=True, exist_ok=True)
    paths.bin_link = tmp_path / "Bin Folder" / "ledgermind.exe"
    config = InstallerConfig(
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
    (tmp_path / "copilot").mkdir()
    (tmp_path / "claude").mkdir()
    specs_by_id = {spec.target_id: spec for spec in SPECS}
    ctx = AdapterContext(config=config, paths=paths)
    with (
        mock.patch("ledgermind_local.installer.targets.lifecycle.IS_WINDOWS", True),
        mock.patch.dict(os.environ, {"COPILOT_HOME": str(tmp_path / "copilot"), "CLAUDE_CONFIG_DIR": str(tmp_path / "claude")}),
    ):
        copilot = LifecycleTargetAdapter(specs_by_id["copilot"])
        copilot.install(ctx)
        cop_json = json.loads((tmp_path / "copilot" / "hooks" / "ledgermind.json").read_text(encoding="utf-8"))
        assert cop_json["hooks"]["sessionStart"][0]["powershell"].startswith("& '")
        assert copilot.verify(ctx)["status"] == "passed"
        assert copilot.uninstall(ctx)["removed_hooks"] == len(specs_by_id["copilot"].events)

        claude = LifecycleTargetAdapter(specs_by_id["claude-code"])
        claude.install(ctx)
        cl_json = json.loads((tmp_path / "claude" / "settings.json").read_text(encoding="utf-8"))
        assert cl_json["hooks"]["SessionStart"][0]["hooks"][0]["shell"] == "bash"
        assert claude.verify(ctx)["status"] == "passed"
        assert claude.uninstall(ctx)["removed_hooks"] == len(specs_by_id["claude-code"].events)

    # 4. installer.cli integration-hook handles UTF-8 BOM + empty stdin
    import io

    hook_cfg = tmp_path / "int-config.json"
    hook_cfg.write_text('{"target":"codex"}', encoding="utf-8")
    seen_payloads: list[dict[str, object]] = []

    def fake_handle_hook(
        _config: object, _event: object, payload: dict[str, object]
    ) -> dict[str, str]:
        seen_payloads.append(payload)
        return {"additional_context": "Привет"}

    fake_lifecycle = SimpleNamespace(
        load_lifecycle_config=lambda _p: SimpleNamespace(target="codex"),
        handle_hook=fake_handle_hook,
        format_hook_output=lambda _t, _e, r: json.dumps(r, ensure_ascii=False),
    )
    with (
        mock.patch.object(importlib, "import_module", return_value=fake_lifecycle),
        mock.patch.object(sys, "stdin", io.StringIO('\ufeff{"session_id":"s1","prompt":"Тест"}')),
        mock.patch.object(sys, "stdout", io.StringIO()),
    ):
        assert installer_cli.main(["integration-hook", "--config", str(hook_cfg), "--event", "UserPromptSubmit"]) == 0
    assert seen_payloads[-1]["prompt"] == "Тест"

    with (
        mock.patch.object(importlib, "import_module", return_value=fake_lifecycle),
        mock.patch.object(sys, "stdin", io.StringIO("")),
        mock.patch.object(sys, "stdout", io.StringIO()),
    ):
        assert installer_cli.main(["integration-hook", "--config", str(hook_cfg), "--event", "SessionStart"]) == 0
    assert seen_payloads[-1] == {}


def test_windows_probe_context_uses_crt_pipe_instead_of_socket_fileno(tmp_path: Path) -> None:
    """On Windows, WinSock fileno() is not a CRT FD; sentinel_fd must use os.pipe()."""

    class _FakeWinSock:
        def bind(self, _addr: object) -> None:
            return None

        def listen(self, _backlog: int) -> None:
            return None

        def fileno(self) -> int:
            return 999_999

        def getsockname(self) -> tuple[str, int]:
            return ("127.0.0.1", 43210)

        def close(self) -> None:
            return None

    with (
        mock.patch.object(sandbox, "IS_WINDOWS", True),
        mock.patch.object(socket, "socket", return_value=_FakeWinSock()),
    ):
        with sandbox._ProbeContext(
            core_data_dir=tmp_path,
            blocked_data_dirs=(),
            rounds_database_path=None,
        ) as ctx:
            assert ctx.sentinel_fd is not None
            assert ctx.sentinel_fd >= 1000
            os.fstat(ctx.sentinel_fd)
            sentinel_fd = ctx.sentinel_fd
        with pytest.raises(OSError):
            os.fstat(sentinel_fd)
