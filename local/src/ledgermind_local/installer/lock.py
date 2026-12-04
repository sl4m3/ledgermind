"""User-scoped operation lock."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ..platform import (
    file_lock,
    is_file_lock_held,
    set_private_dir_mode,
    set_private_file_mode,
)
from .errors import TransactionError


class InstallerLock:
    def __init__(self, path: str | Path, *, timeout_seconds: float = 30.0) -> None:
        self.path = Path(path).expanduser()
        self.timeout_seconds = max(float(timeout_seconds), 0.0)
        self._stack: ExitStack | None = None

    def __enter__(self) -> InstallerLock:  # noqa: PYI034
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        set_private_dir_mode(self.path.parent)
        stack = ExitStack()
        try:
            acquired = stack.enter_context(
                file_lock(
                    self.path,
                    blocking=True,
                    timeout_seconds=self.timeout_seconds,
                )
            )
            if not acquired:
                stack.close()
                raise TransactionError(
                    f"another LedgerMind operation holds {self.path}"
                )
            set_private_file_mode(self.path)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(f"pid={os.getpid()}\n")
                handle.flush()
            self._stack = stack
            return self
        except TransactionError:
            raise
        except OSError as exc:
            stack.close()
            raise TransactionError(
                f"cannot acquire installer lock: {self.path}"
            ) from exc

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        if self._stack is None:
            return
        stack = self._stack
        self._stack = None
        stack.close()


@contextmanager
def update_lock(path: str | Path) -> Iterator[Path]:
    """Acquire an exclusive non-blocking lock for update/rollback operations."""

    lock_path = Path(path).expanduser()
    with file_lock(lock_path, blocking=False) as acquired:
        if not acquired:
            raise RuntimeError(
                f"another runtime update is already in progress ({lock_path})"
            )
        set_private_file_mode(lock_path)
        with lock_path.open("w", encoding="utf-8") as handle:
            handle.write(f"pid={os.getpid()}\n")
            handle.flush()
        yield lock_path


def is_update_lock_held(path: str | Path) -> bool:
    """Check non-blockingly whether an exclusive update lock is currently held."""

    return is_file_lock_held(Path(path).expanduser())


__all__ = ["InstallerLock", "is_update_lock_held", "update_lock"]
