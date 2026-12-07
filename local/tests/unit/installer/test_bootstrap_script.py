from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BOOTSTRAP = Path(__file__).resolve().parents[3] / "install.sh"
X86_64_ASSET = "ledgermind-installer-linux-x86_64"
PLATFORM_SUPPORT_URL = (
    "https://github.com/sl4m3/ledgermind/blob/main/local/docs/platform-support.md"
)


def _script() -> str:
    return BOOTSTRAP.read_text(encoding="utf-8")


def test_bootstrap_downloads_into_a_private_mktemp_directory() -> None:
    script = _script()

    assert "mktemp -d" in script
    assert '"$asset.$$"' not in script
    assert 'destination="$tmp_dir/$asset"' in script
    assert "cannot create a temporary directory" in script


def test_bootstrap_removes_temporary_directory_on_exit_and_signals() -> None:
    script = _script()

    assert "trap cleanup EXIT\n" in script
    assert "trap 'exit 130' INT\n" in script
    assert "trap 'exit 143' TERM\n" in script
    assert 'rm -rf "$tmp_dir"' in script


def test_bootstrap_runs_installer_as_child_so_the_trap_still_fires() -> None:
    script = _script()

    assert re.search(r'^\s*exec\s+"\$destination"', script, re.MULTILINE) is None
    assert '"$destination" "$@" || status=$?' in script
    assert 'exit "$status"' in script


@pytest.mark.skipif(shutil.which("sh") is None, reason="sh is not installed")
def test_bootstrap_parses_as_sh() -> None:
    # Parse only (sh -n); the execution tests below use a local release directory.
    subprocess.run(["sh", "-n", str(BOOTSTRAP)], check=True)


def test_bootstrap_mirror_in_scripts_is_byte_identical() -> None:
    mirror = BOOTSTRAP.parent / "scripts" / "install.sh"

    assert mirror.read_bytes() == BOOTSTRAP.read_bytes()


def _require_linux_with_sh() -> None:
    if not sys.platform.startswith("linux") or shutil.which("sh") is None:
        pytest.skip("bootstrap execution tests need Linux with sh")


def _require_linux_x86_64_with_curl() -> None:
    _require_linux_with_sh()
    if platform.machine() not in {"x86_64", "amd64"}:
        pytest.skip("install.sh selects the asset from uname; needs Linux x86_64")
    if shutil.which("curl") is None:
        pytest.skip("curl is required because it reads file:// URLs")


def _write_fake_installer(
    path: Path, *, exit_status: int, args_file: Path | None = None
) -> None:
    lines = ["#!/bin/sh"]
    if args_file is not None:
        # NUL-separated, so empty and spaced arguments survive the round trip.
        lines.append(f"printf '%s\\0' \"$@\" > {shlex.quote(str(args_file))}")
    lines.append(f"exit {exit_status}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _recorded_arguments(args_file: Path) -> list[str]:
    raw = args_file.read_bytes()
    assert raw.endswith(b"\0")
    return [item.decode("utf-8") for item in raw.split(b"\0")[:-1]]


def _write_uname_shim(bin_dir: Path, *, system: str, machine: str) -> Path:
    bin_dir.mkdir()
    shim = bin_dir / "uname"
    shim.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        f"  -s) echo '{system}' ;;\n"
        f"  -m) echo '{machine}' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return bin_dir


def _bootstrap_env(
    release_dir: Path, temp_root: Path, *, path_prefix: Path | None = None
) -> dict[str, str]:
    env = dict(os.environ)
    # A file:// base keeps every download local; the bootstrap never reaches GitHub.
    env["LEDGERMIND_RELEASE_BASE_URL"] = release_dir.as_uri()
    env["TMPDIR"] = str(temp_root)
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}{os.pathsep}{env.get('PATH', '')}"
    return env


def _run_bootstrap(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(BOOTSTRAP), *args],
        capture_output=True,
        check=False,
        env=env,
        stdin=subprocess.DEVNULL,
        text=True,
        timeout=60,
    )


def _empty_dir(path: Path) -> Path:
    path.mkdir()
    return path


@pytest.mark.parametrize(
    "exit_status",
    [0, 7],
    ids=["installer-exits-0", "installer-exits-7"],
)
def test_bootstrap_returns_installer_status_and_removes_temporary_directory(
    tmp_path: Path, exit_status: int
) -> None:
    _require_linux_x86_64_with_curl()
    release_dir = _empty_dir(tmp_path / "release")
    _write_fake_installer(release_dir / X86_64_ASSET, exit_status=exit_status)
    temp_root = _empty_dir(tmp_path / "tmp")
    env = _bootstrap_env(release_dir, temp_root)

    result = _run_bootstrap(env, "--non-interactive")

    assert result.returncode == exit_status
    assert list(temp_root.iterdir()) == []


def test_bootstrap_removes_temporary_directory_when_the_asset_is_missing(
    tmp_path: Path,
) -> None:
    _require_linux_x86_64_with_curl()
    release_dir = _empty_dir(tmp_path / "release")
    temp_root = _empty_dir(tmp_path / "tmp")
    env = _bootstrap_env(release_dir, temp_root)

    result = _run_bootstrap(env, "--non-interactive")

    assert result.returncode != 0
    assert list(temp_root.iterdir()) == []


def test_bootstrap_passes_arguments_to_installer_unchanged(tmp_path: Path) -> None:
    _require_linux_x86_64_with_curl()
    release_dir = _empty_dir(tmp_path / "release")
    args_file = tmp_path / "arguments.bin"
    _write_fake_installer(
        release_dir / X86_64_ASSET, exit_status=0, args_file=args_file
    )
    temp_root = _empty_dir(tmp_path / "tmp")
    env = _bootstrap_env(release_dir, temp_root)
    arguments = ["--non-interactive", "--yes", "a b", "*", ""]

    result = _run_bootstrap(env, *arguments)

    assert result.returncode == 0
    assert _recorded_arguments(args_file) == arguments
    assert list(temp_root.iterdir()) == []


@pytest.mark.parametrize("machine", ["aarch64", "arm64"])
def test_bootstrap_refuses_linux_aarch64_before_any_download(
    tmp_path: Path, machine: str
) -> None:
    _require_linux_with_sh()
    shim_dir = _write_uname_shim(tmp_path / "bin", system="Linux", machine=machine)
    temp_root = _empty_dir(tmp_path / "tmp")
    # The release directory is never created: nothing may be fetched.
    env = _bootstrap_env(tmp_path / "release", temp_root, path_prefix=shim_dir)

    result = _run_bootstrap(env)

    assert result.returncode == 3
    assert result.stderr == (
        "The LedgerMind Local installer is published for Linux x86_64 only "
        "(glibc 2.34+). Linux on ARM (aarch64) is not available yet: "
        f"{PLATFORM_SUPPORT_URL}\n"
    )
    assert list(temp_root.iterdir()) == []


@pytest.mark.parametrize(
    ("system", "machine"),
    [("Darwin", "arm64"), ("Linux", "i686")],
)
def test_bootstrap_refuses_other_platforms_with_platform_support_link(
    tmp_path: Path, system: str, machine: str
) -> None:
    _require_linux_with_sh()
    shim_dir = _write_uname_shim(tmp_path / "bin", system=system, machine=machine)
    temp_root = _empty_dir(tmp_path / "tmp")
    env = _bootstrap_env(tmp_path / "release", temp_root, path_prefix=shim_dir)

    result = _run_bootstrap(env)

    assert result.returncode == 3
    assert result.stderr == (
        "The LedgerMind Local installer is published for Linux x86_64 only "
        "(glibc 2.34+). macOS, Windows and Linux on ARM are not available yet: "
        f"{PLATFORM_SUPPORT_URL}\n"
    )
    assert "install from source" not in result.stderr
    assert list(temp_root.iterdir()) == []
