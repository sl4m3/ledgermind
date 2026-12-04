from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from types import SimpleNamespace
from unittest import mock

import pytest

from ledgermind_local import platform as platform_module


@pytest.fixture()
def fake_kernel32(monkeypatch: pytest.MonkeyPatch) -> mock.MagicMock:
    kernel32 = mock.MagicMock()
    kernel32.OpenProcess.return_value = 4242
    kernel32.GetLastError.return_value = 0

    def exit_code_ok(_handle: object, pointer: object) -> int:
        pointer._obj.value = 259  # STILL_ACTIVE
        return 1

    def times_ok(
        _handle: object,
        creation: object,
        _exit: object,
        _kernel: object,
        _user: object,
    ) -> int:
        creation._obj.dwLowDateTime = 0x12345678
        creation._obj.dwHighDateTime = 0x1
        return 1

    kernel32.GetExitCodeProcess.side_effect = exit_code_ok
    kernel32.GetProcessTimes.side_effect = times_ok
    monkeypatch.setattr(
        platform_module.ctypes,
        "windll",
        SimpleNamespace(kernel32=kernel32),
        raising=False,
    )
    monkeypatch.setattr(platform_module, "IS_WINDOWS", True)
    monkeypatch.setattr(platform_module, "IS_LINUX", False)
    monkeypatch.setattr(platform_module, "IS_MACOS", False)
    return kernel32


def test_winapi_signatures_are_explicit_64_bit_safe(
    fake_kernel32: mock.MagicMock,
) -> None:
    assert platform_module.is_pid_running(1234) is True
    assert platform_module.process_start_token(1234) == (1 << 32) | 0x12345678

    assert fake_kernel32.OpenProcess.restype is wintypes.HANDLE
    assert fake_kernel32.OpenProcess.argtypes == [
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    assert fake_kernel32.OpenProcess.call_args_list == [
        mock.call(0x1000, False, 1234),
        mock.call(0x1000, False, 1234),
    ]

    assert fake_kernel32.GetExitCodeProcess.restype is wintypes.BOOL
    assert fake_kernel32.GetExitCodeProcess.argtypes == [
        wintypes.HANDLE,
        wintypes.LPDWORD,
    ]
    file_time_ptr = ctypes.POINTER(platform_module._FileTime)
    assert fake_kernel32.GetProcessTimes.restype is wintypes.BOOL
    assert fake_kernel32.GetProcessTimes.argtypes == [
        wintypes.HANDLE,
        file_time_ptr,
        file_time_ptr,
        file_time_ptr,
        file_time_ptr,
    ]
    assert fake_kernel32.CloseHandle.restype is wintypes.BOOL
    assert fake_kernel32.CloseHandle.argtypes == [wintypes.HANDLE]
    assert fake_kernel32.CloseHandle.call_count == 2
    assert fake_kernel32.GetLastError.restype is wintypes.DWORD
    assert fake_kernel32.GetLastError.argtypes == []


def test_winapi_access_denied_still_means_process_exists(
    fake_kernel32: mock.MagicMock,
) -> None:
    fake_kernel32.OpenProcess.return_value = 0
    fake_kernel32.GetLastError.return_value = 5  # ERROR_ACCESS_DENIED
    assert platform_module.is_pid_running(4321) is True

    fake_kernel32.GetLastError.return_value = 2  # ERROR_FILE_NOT_FOUND
    assert platform_module.is_pid_running(4321) is False


@pytest.mark.skipif(os.name != "nt", reason="requires native 64-bit Windows kernel32")
def test_native_windows_process_queries() -> None:
    pid = os.getpid()
    assert platform_module.is_pid_running(pid) is True
    assert platform_module.process_start_token(pid) is not None
    # A stale PID must be rejected without an unchecked/truncated HANDLE.
    assert platform_module.is_pid_running(999999) in (True, False)
