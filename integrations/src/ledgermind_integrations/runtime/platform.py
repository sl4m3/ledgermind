"""Cross-platform filesystem, locking, and process helpers for LedgerMind runtime."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

IS_WINDOWS = os.name == "nt"

if IS_WINDOWS:  # pragma: no cover - exercised on Windows CI
    import msvcrt
else:
    import fcntl


def set_private_dir_mode(path: Path) -> None:
    """Restrict a directory to the current user where supported."""
    if IS_WINDOWS:
        return
    os.chmod(path, 0o700)


def set_private_file_mode(path: Path, *, restrict_acl: bool = False) -> None:
    """Restrict a file to the current user (mode 0o600 on POSIX, optional ACL on Windows)."""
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


def sync_directory(path: Path) -> None:
    """Flush directory entry updates on POSIX; no-op on Windows."""
    if IS_WINDOWS:
        return
    o_directory = getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, os.O_RDONLY | o_directory)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def detached_popen_kwargs() -> dict[str, Any]:
    """Return subprocess.Popen keyword arguments for a detached background child."""
    if IS_WINDOWS:
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        return {"creationflags": flags, "close_fds": True}
    return {"start_new_session": True, "close_fds": True}


@contextmanager
def file_lock(path: Path, *, blocking: bool = True) -> Iterator[bool]:
    """Acquire an advisory exclusive lock on *path*.

    Yields ``True`` when the lock is held, or ``False`` when ``blocking=False``
    and another process currently owns the lock.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    set_private_dir_mode(path.parent)
    with path.open("a+b") as handle:
        set_private_file_mode(path)
        fd = handle.fileno()
        acquired = False
        # sys.platform rather than IS_WINDOWS: mypy narrows only on sys.platform, so the msvcrt
        # calls below are type-checked only when checking for Windows.
        if sys.platform != "win32":
            mode = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(fd, mode)
                acquired = True
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                if acquired:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            return

        # Windows: msvcrt.locking locks relative to the current file offset.
        contended_errnos = {errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLOCK", 36)}
        while True:
            handle.seek(0)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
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
                time.sleep(0.005)
        try:
            yield True
        finally:
            if acquired:
                handle.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
