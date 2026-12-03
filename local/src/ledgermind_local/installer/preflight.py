"""Installation preflight checks."""

from __future__ import annotations

import os
import platform
import shutil
import tempfile
from pathlib import Path

from ..core_gateway.windows_sandbox import is_appcontainer_supported
from ..platform import IS_LINUX, IS_MACOS, IS_WINDOWS, current_platform_id
from .errors import PreflightError, UnsupportedPlatformError
from .hardware import detect_devices
from .paths import InstallerPaths


def platform_id() -> str:
    try:
        return current_platform_id()
    except ValueError as exc:
        raise UnsupportedPlatformError(str(exc)) from exc


def check_minimum_glibc(
    minimum_glibc: str, *, libc_name: str, libc_version: str
) -> None:
    """Raise unless the host C library is glibc at or above ``minimum_glibc``."""

    try:
        current_parts = tuple(int(part) for part in libc_version.split("."))
        required_parts = tuple(int(part) for part in minimum_glibc.split("."))
    except ValueError as exc:
        raise PreflightError("glibc version could not be validated") from exc
    if libc_name != "glibc" or current_parts < required_parts:
        raise UnsupportedPlatformError(
            f"glibc {minimum_glibc} or newer is required; found "
            f"{libc_name or 'unknown'} {libc_version or 'unknown'}"
        )


def _sandbox_available() -> tuple[bool, str]:
    if IS_LINUX:
        return (
            shutil.which("bwrap") is not None,
            "bubblewrap (bwrap) is required for Core network and filesystem isolation",
        )
    if IS_MACOS:
        seatbelt = shutil.which("sandbox-exec") or (
            "/usr/bin/sandbox-exec" if Path("/usr/bin/sandbox-exec").is_file() else None
        )
        return (
            seatbelt is not None,
            "macOS sandbox-exec is required for Core network and filesystem isolation",
        )
    if IS_WINDOWS:
        return (
            is_appcontainer_supported(),
            "Windows AppContainer API is required for Core network and filesystem isolation",
        )
    return False, "platform sandbox backend is unavailable"


def check_preflight(
    paths: InstallerPaths,
    *,
    required_bytes: int = 0,
    require_linux: bool = False,
    minimum_glibc: str | None = None,
    require_bubblewrap: bool = True,
) -> dict[str, object]:
    if require_linux and not IS_LINUX:
        raise UnsupportedPlatformError("Linux is required for this operation")
    current_platform = platform_id()
    libc_name, libc_version = platform.libc_ver() if IS_LINUX else ("", "")
    if IS_LINUX and minimum_glibc is not None:
        check_minimum_glibc(
            minimum_glibc, libc_name=libc_name, libc_version=libc_version
        )
    sandbox_ok, sandbox_error = _sandbox_available()
    if require_bubblewrap and not sandbox_ok:
        raise PreflightError(sandbox_error)
    data_dir = paths.data_dir
    parent = data_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    if not os.access(parent, os.W_OK):
        raise PreflightError(f"installation path is not writable: {parent}")
    usage = shutil.disk_usage(parent)
    if usage.free < required_bytes:
        raise PreflightError("insufficient disk space for installation")
    descriptor, raw_probe = tempfile.mkstemp(
        prefix=".ledgermind-preflight-", dir=parent
    )
    os.close(descriptor)
    probe = Path(raw_probe)
    try:
        probe.unlink()
    except OSError as exc:
        raise PreflightError("cannot write installation staging path") from exc
    return {
        "platform": current_platform,
        "libc": libc_version or ("unknown" if IS_LINUX else "n/a"),
        "bubblewrap": sandbox_ok if IS_LINUX else False,
        "sandbox_available": sandbox_ok,
        "free_bytes": usage.free,
        "devices": [device.as_dict() for device in detect_devices()],
    }


__all__ = ["check_minimum_glibc", "check_preflight", "platform_id"]
