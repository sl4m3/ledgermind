"""Cross-platform OS primitives for LedgerMind Local."""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import platform as std_platform
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from ctypes import wintypes
from pathlib import Path
from typing import Any
from uuid import uuid4

logger = logging.getLogger(__name__)

IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

if IS_WINDOWS:  # pragma: no cover - exercised on Windows CI
    import msvcrt

    _msvcrt: Any = msvcrt
    _win_locking: Any = _msvcrt.locking
    _WIN_LOCK_NBLCK: int = _msvcrt.LK_NBLCK
    _WIN_LOCK_UNLCK: int = _msvcrt.LK_UNLCK
else:
    import fcntl

WINDOWS_BASE_ENV_KEYS: tuple[str, ...] = (
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERNAME",
    "USERDOMAIN",
)


class _FileTime(ctypes.Structure):
    """Win32 FILETIME; module-level so GetProcessTimes argtypes stay stable."""

    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


def _win_kernel32() -> Any:
    """Return kernel32 with explicit signatures, or None when unavailable.

    ctypes.windll defaults to 32-bit c_int for handles and arguments. On
    64-bit Windows that truncates HANDLE values and corrupts process queries,
    so every function used below gets an explicit restype/argtypes exactly
    once, before the first call.
    """
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    kernel32 = windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, wintypes.LPDWORD]
    file_time_ptr = ctypes.POINTER(_FileTime)
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        file_time_ptr,
        file_time_ptr,
        file_time_ptr,
        file_time_ptr,
    ]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetLastError.restype = wintypes.DWORD
    kernel32.GetLastError.argtypes = []
    return kernel32


def current_platform_id() -> str:
    """Return canonical LedgerMind platform identifier (`<os>-<arch>`)."""
    system = std_platform.system().lower()
    raw_arch = std_platform.machine().lower()
    if raw_arch in {"x86_64", "amd64"}:
        arch = "x86_64"
    elif raw_arch in {"aarch64", "arm64"}:
        arch = "aarch64" if system == "linux" else "arm64"
    else:
        arch = raw_arch
    if system == "linux":
        if arch == "aarch64":
            raise ValueError(
                "Linux on ARM (aarch64) is not available yet: LedgerMind Local "
                "is published for Linux x86_64 only (glibc 2.34+)"
            )
        if arch != "x86_64":
            raise ValueError(f"unsupported Linux architecture: {raw_arch}")
        return "linux-x86_64"
    if system == "darwin":
        if arch not in {"arm64", "x86_64"}:
            raise ValueError(f"unsupported macOS architecture: {raw_arch}")
        return f"darwin-{arch}"
    if system == "windows":
        if arch != "x86_64":
            raise ValueError(f"unsupported Windows architecture: {raw_arch}")
        return "windows-x86_64"
    raise ValueError(f"unsupported operating system: {system}")


def executable_name(base: str) -> str:
    """Append `.exe` on Windows when not already present."""
    if IS_WINDOWS and not base.lower().endswith(".exe"):
        return f"{base}.exe"
    return base


def is_dir_link(path: Path) -> bool:
    """Return True if *path* is a symlink or a Windows NTFS junction."""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:
            return False
    return False


def read_dir_link(path: Path) -> str:
    """Return the link target string for a symlink or junction."""
    return os.readlink(path)


def remove_dir_link(path: Path) -> None:
    """Remove a directory symlink or Windows NTFS junction without deleting target contents."""
    if not is_dir_link(path):
        return
    if IS_WINDOWS:
        try:
            os.rmdir(path)
            return
        except OSError:
            pass
    path.unlink(missing_ok=True)


def _create_windows_dir_link(target: Path, link_path: Path) -> None:
    try:
        link_path.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        pass
    import _winapi

    _winapi.CreateJunction(str(target.resolve()), str(link_path))  # type: ignore[attr-defined]


def atomic_dir_link(target: Path, link: Path) -> None:
    """Atomically create or replace a directory link (symlink on POSIX, symlink/junction on Windows)."""
    temporary = link.with_name(f".{link.name}.{uuid4().hex}.tmp")
    remove_dir_link(temporary)
    temporary.unlink(missing_ok=True)
    if not IS_WINDOWS:
        temporary.symlink_to(target)
        temporary.replace(link)
        return

    _create_windows_dir_link(target, temporary)
    had_existing = is_dir_link(link) or link.exists()
    backup: Path | None = None
    try:
        if had_existing:
            backup = link.with_name(f".{link.name}.{uuid4().hex}.bak")
            if is_dir_link(link):
                previous_target = read_dir_link(link)
                remove_dir_link(link)
                _create_windows_dir_link(Path(previous_target), backup)
            else:
                os.rename(link, backup)
        os.rename(temporary, link)
    except BaseException:
        remove_dir_link(temporary)
        temporary.unlink(missing_ok=True)
        if (
            backup is not None
            and (is_dir_link(backup) or backup.exists())
            and not (is_dir_link(link) or link.exists())
        ):
            with suppress(OSError):
                if is_dir_link(backup):
                    restored_target = read_dir_link(backup)
                    remove_dir_link(backup)
                    _create_windows_dir_link(Path(restored_target), link)
                else:
                    os.rename(backup, link)
        raise
    else:
        if backup is not None:
            remove_dir_link(backup)
            backup.unlink(missing_ok=True)


def set_private_dir_mode(path: Path) -> None:
    """Restrict a directory to the current user where POSIX modes apply."""
    if IS_WINDOWS:
        return
    os.chmod(path, 0o700)


def set_private_file_mode(path: Path, *, restrict_acl: bool = False) -> None:
    """Restrict a file to the current user (0o600 on POSIX, optional ACL on Windows)."""
    if not IS_WINDOWS:
        os.chmod(path, 0o600)
        return
    if not restrict_acl:
        return
    username = os.environ.get("USERNAME")
    if not username:
        return
    domain = os.environ.get("USERDOMAIN")
    principal = f"{domain}\\{username}" if domain else username
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:(R,W)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            creationflags=creationflags,
        )
    except OSError:
        pass


def detached_popen_kwargs() -> dict[str, Any]:
    """Return Popen keyword arguments to launch a detached background child."""
    if IS_WINDOWS:
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        return {"creationflags": flags, "close_fds": True}
    return {"start_new_session": True, "close_fds": True}


@contextmanager
def file_lock(
    path: Path,
    *,
    blocking: bool = True,
    timeout_seconds: float | None = None,
    best_effort_dir_mode: bool = False,
) -> Iterator[bool]:
    """Acquire an advisory exclusive lock on *path*.

    Yields ``True`` if locked, or ``False`` if non-blocking / timed out.
    With ``best_effort_dir_mode`` a failed chmod of the parent directory is only
    logged, for example when the directory belongs to another user.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        set_private_dir_mode(path.parent)
    except OSError as error:
        if not best_effort_dir_mode:
            raise
        logger.debug(
            "cannot restrict permissions of %s, continuing: %s", path.parent, error
        )
    with path.open("a+b") as handle:
        set_private_file_mode(path)
        fd = handle.fileno()
        acquired = False
        deadline = (
            None
            if timeout_seconds is None
            else time.monotonic() + max(float(timeout_seconds), 0.0)
        )
        if not IS_WINDOWS:
            use_nonblocking = (not blocking) or (deadline is not None)
            mode = (fcntl.LOCK_EX | fcntl.LOCK_NB) if use_nonblocking else fcntl.LOCK_EX
            while True:
                try:
                    fcntl.flock(fd, mode)
                    acquired = True
                    break
                except BlockingIOError:
                    if not blocking:
                        yield False
                        return
                    if deadline is not None and time.monotonic() >= deadline:
                        yield False
                        return
                    time.sleep(0.05)
            try:
                yield True
            finally:
                if acquired:
                    with suppress(OSError):
                        fcntl.flock(fd, fcntl.LOCK_UN)
            return

        contended_errnos = {errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLOCK", 36)}
        while True:
            handle.seek(0)
            try:
                _win_locking(fd, _WIN_LOCK_NBLCK, 1)
                acquired = True
                break
            except OSError as exc:
                is_contended = isinstance(exc, (BlockingIOError, PermissionError)) or (
                    exc.errno in contended_errnos
                )
                if not is_contended:
                    raise
                if not blocking:
                    yield False
                    return
                if deadline is not None and time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        try:
            yield True
        finally:
            if acquired:
                with suppress(OSError):
                    handle.seek(0)
                    _win_locking(fd, _WIN_LOCK_UNLCK, 1)


def is_file_lock_held(path: Path) -> bool:
    """Return True if *path* exists and an exclusive lock is held on it."""
    if not IS_WINDOWS:
        try:
            fd = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            return False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)

    try:
        handle = path.open("r+b")
    except FileNotFoundError:
        return False
    except PermissionError:
        return True
    try:
        fd = handle.fileno()
        handle.seek(0)
        try:
            _win_locking(fd, _WIN_LOCK_NBLCK, 1)
        except OSError:
            return True
        with suppress(OSError):
            handle.seek(0)
            _win_locking(fd, _WIN_LOCK_UNLCK, 1)
        return False
    finally:
        handle.close()


def is_pid_running(pid: int) -> bool:
    """Return True if *pid* refers to a live OS process."""
    if pid <= 0:
        return False
    if not IS_WINDOWS:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    kernel32 = _win_kernel32()
    if kernel32 is None:
        return False
    access = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
    still_active = 259
    handle = kernel32.OpenProcess(access, False, int(pid))
    if not handle:
        err = kernel32.GetLastError()
        return bool(err == 5)  # ERROR_ACCESS_DENIED means process exists
    try:
        exit_code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def process_start_token(pid: int) -> int | str | None:
    """Return a platform-specific birth token so recycled PIDs are detected."""
    if pid <= 0:
        return None
    if IS_LINUX:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            return int(stat.rsplit(") ", 1)[1].split()[19])
        except (OSError, ValueError, IndexError):
            return None
    if IS_MACOS:
        try:
            completed = subprocess.run(
                ["ps", "-p", str(pid), "-o", "lstart="],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            value = completed.stdout.strip()
            return value or None
        except (OSError, subprocess.SubprocessError):
            return None
    if IS_WINDOWS:
        kernel32 = _win_kernel32()
        if kernel32 is None:
            return None
        access = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
        handle = kernel32.OpenProcess(access, False, int(pid))
        if not handle:
            return None
        try:
            creation = _FileTime()
            exit_t = _FileTime()
            kernel_t = _FileTime()
            user_t = _FileTime()
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            ):
                return None
            return int((creation.dwHighDateTime << 32) | creation.dwLowDateTime)
        finally:
            kernel32.CloseHandle(handle)
    return None


def terminate_pid_tree(pid: int, *, timeout_seconds: float = 5.0) -> None:
    """Gracefully terminate *pid* (and its process group/tree), forcing on timeout."""
    if not is_pid_running(pid):
        return
    if not IS_WINDOWS:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except PermissionError:
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if not is_pid_running(pid):
                return
            time.sleep(0.05)
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pid, signal.SIGKILL)
        return

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    with suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=3,
            creationflags=creationflags,
        )
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not is_pid_running(pid):
            return
        time.sleep(0.05)
    with suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=3,
            creationflags=creationflags,
        )
