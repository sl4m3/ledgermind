"""User-scoped operation lock."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TextIO

from .errors import TransactionError


class InstallerLock:
    def __init__(self, path: str | Path, *, timeout_seconds: float = 30.0) -> None:
        self.path = Path(path).expanduser()
        self.timeout_seconds = max(float(timeout_seconds), 0.0)
        self._handle: TextIO | None = None

    def __enter__(self) -> InstallerLock:  # noqa: PYI034
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path.parent, 0o700)
        try:
            import fcntl
        except ImportError as exc:  # pragma: no cover - first release is Linux only
            raise TransactionError("user lock is unsupported on this platform") from exc
        handle = self.path.open("a+", encoding="utf-8")
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._handle = handle
                handle.write(f"pid={os.getpid()}\n")
                handle.flush()
                os.fchmod(handle.fileno(), 0o600)
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    handle.close()
                    raise TransactionError(
                        f"another LedgerMind operation holds {self.path}"
                    )
                time.sleep(0.05)
            except OSError as exc:
                handle.close()
                raise TransactionError(
                    f"cannot acquire installer lock: {self.path}"
                ) from exc

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        if self._handle is None:
            return
        import fcntl

        handle = self._handle
        self._handle = None
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


@contextmanager
def update_lock(path: str | Path) -> Iterator[Path]:
    """Acquire an exclusive non-blocking flock for update/rollback operations."""

    lock_path = Path(path).expanduser()
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(lock_path.parent, 0o700)
    try:
        import fcntl
    except ImportError as exc:  # pragma: no cover - first release is Linux only
        raise RuntimeError("update lock is unsupported on this platform") from exc

    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"another runtime update is already in progress ({lock_path})"
            ) from exc
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"pid={os.getpid()}\n".encode("utf-8"))
        yield lock_path
    finally:
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def is_update_lock_held(path: str | Path) -> bool:
    """Check non-blockingly whether an exclusive update lock is currently held."""

    lock_path = Path(path).expanduser()
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        import fcntl
    except ImportError:  # pragma: no cover - first release is Linux only
        os.close(fd)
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


__all__ = ["InstallerLock", "is_update_lock_held", "update_lock"]
