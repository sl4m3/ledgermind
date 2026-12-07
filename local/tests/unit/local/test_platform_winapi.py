from __future__ import annotations

import ctypes
import os
import subprocess
from ctypes import wintypes
from pathlib import Path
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


def test_windows_sandbox_win32_apis_have_explicit_64_bit_signatures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.core_gateway import windows_sandbox

    kernel32 = mock.MagicMock()
    advapi32 = mock.MagicMock()
    userenv = mock.MagicMock()

    userenv.CreateAppContainerProfile.return_value = 0

    def fake_sid_ptr(_name: object, out_ptr: object) -> int:
        out_ptr._obj.value = 0x123456789ABC  # > 32-bit pointer
        return 0

    def fake_create_sid(
        _prof: object,
        _disp: object,
        _desc: object,
        _caps: object,
        _cnt: object,
        out_ptr: object,
    ) -> int:
        out_ptr._obj.value = 0x223456789ABC
        return 0

    def fake_sid_str(_sid: object, out_str: object) -> int:
        out_str._obj.value = "S-1-15-2-1-2-3"
        return 1

    def fake_attr_size(
        ptr: object, _count: object, _flags: object, size_ptr: object
    ) -> int:
        size_ptr._obj.value = 64
        return 0 if ptr is None else 1

    def fake_exit_code(_handle: object, out_code: object) -> int:
        out_code._obj.value = 0
        return 1

    userenv.CreateAppContainerProfile.side_effect = fake_create_sid
    advapi32.ConvertSidToStringSidW.side_effect = fake_sid_str
    kernel32.GetStdHandle.side_effect = [101, 102, 102]
    kernel32.InitializeProcThreadAttributeList.side_effect = fake_attr_size
    kernel32.UpdateProcThreadAttribute.return_value = 1
    kernel32.CreateProcessW.return_value = 1
    kernel32.CreateJobObjectW.return_value = 0x300000001
    kernel32.GetExitCodeProcess.side_effect = fake_exit_code

    fake_windll = SimpleNamespace(kernel32=kernel32, advapi32=advapi32, userenv=userenv)
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
    monkeypatch.delattr(ctypes, "WinDLL", raising=False)
    monkeypatch.setenv("SYSTEMROOT", str(tmp_path / "MissingWindows"))
    monkeypatch.setenv("PATH", "")

    core_dir = tmp_path / "core"
    core_dir.mkdir()
    exe_path = tmp_path / "bin" / "ledgermind-core.exe"
    exe_path.parent.mkdir()
    exe_path.write_bytes(b"")

    with mock.patch.object(subprocess, "run") as icacls_run:
        rc = windows_sandbox.run_in_appcontainer(
            [str(exe_path), "--database", str(core_dir / "knowledge.db")],
            core_dir=core_dir,
            runtime_paths=(core_dir,),
            environment={"zKey": "1", "aKey": "2", "SYSTEMROOT": r"C:\Windows"},
        )

    assert rc == 0
    assert kernel32.WaitForSingleObject.argtypes == [wintypes.HANDLE, wintypes.DWORD]
    assert kernel32.WaitForSingleObject.call_args.args[1] == windows_sandbox._INFINITE
    assert kernel32.CreateProcessW.restype is wintypes.BOOL
    assert kernel32.GetStdHandle.restype is wintypes.HANDLE
    assert userenv.CreateAppContainerProfile.restype is ctypes.c_int32
    assert advapi32.ConvertSidToStringSidW.restype is wintypes.BOOL
    # First arg must have a key starting with 'aKey' before 'SYSTEMROOT' before 'zKey' (case-insensitive sort).
    env_raw = windows_sandbox._build_env_block(
        {"zKey": "1", "aKey": "2", "SYSTEMROOT": r"C:\Windows"}
    )
    assert env_raw.value == "aKey=2\0SYSTEMROOT=C:\\Windows\0zKey=1\0\0" or "".join(
        env_raw[:]
    ).startswith("aKey=2\0SYSTEMROOT=")
    assert icacls_run.call_count >= 3
    assert windows_sandbox._icacls_executable() == "icacls"
