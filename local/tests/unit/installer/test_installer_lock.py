from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from ledgermind_local.installer import lock as lock_module
from ledgermind_local.installer.lock import InstallerLock, update_lock

LOCK_OPENERS = [InstallerLock, update_lock]
LOCK_OPENER_IDS = ["installer", "update"]


@pytest.mark.parametrize("open_lock", LOCK_OPENERS, ids=LOCK_OPENER_IDS)
def test_repeated_acquisition_does_not_grow_lock_file(
    tmp_path: Path, open_lock: Callable[[Path], Any]
) -> None:
    lock_path = tmp_path / "runtime.lock"

    for _ in range(5):
        with open_lock(lock_path):
            assert lock_path.stat().st_size == 0
    assert lock_path.stat().st_size == 0


@pytest.mark.parametrize("open_lock", LOCK_OPENERS, ids=LOCK_OPENER_IDS)
def test_lock_file_is_not_opened_for_writing_while_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    open_lock: Callable[[Path], Any],
) -> None:
    lock_path = tmp_path / "install.lock"
    real_file_lock = lock_module.file_lock  # type: ignore[attr-defined]
    real_open = Path.open
    held = False
    write_modes: list[str] = []

    @contextmanager
    def tracking_file_lock(path: Path, **kwargs: Any) -> Iterator[bool]:
        nonlocal held
        with real_file_lock(path, **kwargs) as acquired:
            held = acquired
            try:
                yield acquired
            finally:
                held = False

    def recording_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if held and self == lock_path and any(flag in mode for flag in "wax+"):
            write_modes.append(mode)
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(lock_module, "file_lock", tracking_file_lock)
    monkeypatch.setattr(Path, "open", recording_open)

    with open_lock(lock_path):
        assert held
    assert write_modes == []
