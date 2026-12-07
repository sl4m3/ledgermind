"""Windows AppContainer + Job Object sandbox launcher for LedgerMind Core."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from ctypes import wintypes
from pathlib import Path
from typing import Any

from ..platform import IS_WINDOWS

_ERROR_ALREADY_EXISTS = 0x800700B7
_LOGON_NO_NET = 0
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_SUSPENDED = 0x00000004
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_NO_WINDOW = 0x08000000
_STARTF_USESTDHANDLES = 0x00000100
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_STD_INPUT_HANDLE = -10 & 0xFFFFFFFF
_STD_OUTPUT_HANDLE = -11 & 0xFFFFFFFF
_STD_ERROR_HANDLE = -12 & 0xFFFFFFFF
_INFINITE = 0xFFFFFFFF
_INVALID_HANDLE_VALUE = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.c_void_p),
        ("CapabilityCount", ctypes.c_uint32),
        ("Reserved", ctypes.c_uint32),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("lpReserved", ctypes.c_wchar_p),
        ("lpDesktop", ctypes.c_wchar_p),
        ("lpTitle", ctypes.c_wchar_p),
        ("dwX", ctypes.c_uint32),
        ("dwY", ctypes.c_uint32),
        ("dwXSize", ctypes.c_uint32),
        ("dwYSize", ctypes.c_uint32),
        ("dwXCountChars", ctypes.c_uint32),
        ("dwYCountChars", ctypes.c_uint32),
        ("dwFillAttribute", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("wShowWindow", ctypes.c_uint16),
        ("cbReserved2", ctypes.c_uint16),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p),
        ("hStdError", ctypes.c_void_p),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p),
        ("hThread", ctypes.c_void_p),
        ("dwProcessId", ctypes.c_uint32),
        ("dwThreadId", ctypes.c_uint32),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _bind_win32_apis() -> tuple[Any, Any, Any]:
    """Bind explicit 64-bit-safe Win32 signatures (``use_last_error=True`` on native hosts)."""
    win_dll = getattr(ctypes, "WinDLL", None)
    windll = getattr(ctypes, "windll", None)
    use_loaded = callable(win_dll) and (
        windll is None or type(windll).__name__ == "LibraryLoader"
    )
    if use_loaded and win_dll is not None:
        kernel32 = win_dll("kernel32", use_last_error=True)
        advapi32 = win_dll("advapi32", use_last_error=True)
        userenv = win_dll("userenv", use_last_error=True)
    elif windll is not None:
        kernel32 = windll.kernel32
        advapi32 = windll.advapi32
        userenv = windll.userenv
    else:
        raise OSError("Windows ctypes libraries are unavailable")

    userenv.CreateAppContainerProfile.restype = ctypes.c_int32
    userenv.CreateAppContainerProfile.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_int32
    userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
    ]

    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.FreeSid.restype = ctypes.c_void_p
    advapi32.FreeSid.argtypes = [ctypes.c_void_p]

    kernel32.LocalFree.restype = wintypes.HANDLE
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.GetStdHandle.restype = wintypes.HANDLE
    kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    kernel32.DeleteProcThreadAttributeList.restype = None
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.CreateProcessW.restype = wintypes.BOOL
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOEXW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, wintypes.LPDWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32, advapi32, userenv


def _icacls_executable() -> str:
    root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"
    candidate = Path(root) / "System32" / "icacls.exe"
    return str(candidate) if candidate.is_file() else "icacls"


def is_appcontainer_supported() -> bool:
    """Return True on Windows hosts exposing AppContainer + attribute-list Win32 APIs."""
    if not IS_WINDOWS:
        return False
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False
    try:
        userenv = windll.userenv
        kernel32 = windll.kernel32
        return all(
            hasattr(userenv, sym)
            for sym in (
                "CreateAppContainerProfile",
                "DeriveAppContainerSidFromAppContainerName",
            )
        ) and all(
            hasattr(kernel32, sym)
            for sym in (
                "InitializeProcThreadAttributeList",
                "UpdateProcThreadAttribute",
                "CreateProcessW",
                "CreateJobObjectW",
            )
        )
    except OSError:
        return False


def appcontainer_profile_name(core_data_dir: Path) -> str:
    digest = hashlib.sha256(str(core_data_dir.resolve()).encode("utf-8")).hexdigest()[
        :16
    ]
    return f"ledgermind.core.{digest}"


def build_appcontainer_command(
    command: Sequence[str],
    core_data_dir: Path,
    *,
    runtime_paths: Sequence[Path] = (),
    environment: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Wrap *command* in the Python Win32 AppContainer launcher."""
    args: list[str] = [
        str(Path(sys.executable).expanduser().resolve()),
        "-m",
        "ledgermind_local.core_gateway.windows_sandbox",
        "--core-dir",
        str(core_data_dir),
    ]
    for path in runtime_paths:
        args.extend(("--runtime-path", str(path)))
    if environment is not None:
        args.extend(
            ("--env-json", json.dumps(dict(environment), separators=(",", ":")))
        )
    args.append("--")
    args.extend(str(part) for part in command)
    return tuple(args)


def _grant_acl(sid_str: str, path: Path, permission: str) -> None:
    if not path.exists():
        return
    perm = f"(OI)(CI){permission}" if path.is_dir() else permission
    subprocess.run(
        [_icacls_executable(), str(path), "/grant", f"*{sid_str}:{perm}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        creationflags=_CREATE_NO_WINDOW,
    )


def _ensure_appcontainer_sid(
    profile_name: str,
    *,
    userenv: Any | None = None,
    advapi32: Any | None = None,
    kernel32: Any | None = None,
) -> tuple[ctypes.c_void_p, str]:
    if userenv is None or advapi32 is None or kernel32 is None:
        kernel32, advapi32, userenv = _bind_win32_apis()

    sid = ctypes.c_void_p()
    hr = userenv.CreateAppContainerProfile(
        profile_name,
        "LedgerMind Core Sandbox",
        "Network and filesystem isolated AppContainer for LedgerMind Core",
        None,
        0,
        ctypes.byref(sid),
    )
    if (hr & 0xFFFFFFFF) == _ERROR_ALREADY_EXISTS or not sid.value:
        hr2 = userenv.DeriveAppContainerSidFromAppContainerName(
            profile_name,
            ctypes.byref(sid),
        )
        if hr2 != 0 or not sid.value:
            raise OSError(f"DeriveAppContainerSidFromAppContainerName failed: {hr2:#x}")
    elif hr != 0:
        raise OSError(f"CreateAppContainerProfile failed: {hr:#x}")

    sid_ptr = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(sid_ptr)):
        advapi32.FreeSid(sid)
        raise OSError("ConvertSidToStringSidW failed")
    try:
        sid_str = sid_ptr.value or ""
    finally:
        kernel32.LocalFree(sid_ptr)
    return sid, sid_str


def _build_env_block(environment: Mapping[str, str]) -> ctypes.Array[ctypes.c_wchar]:
    if not environment:
        return ctypes.create_unicode_buffer("\0\0")
    ordered = sorted(environment.items(), key=lambda kv: kv[0].upper())
    entries = "".join(f"{k}={v}\0" for k, v in ordered) + "\0"
    return ctypes.create_unicode_buffer(entries)


def run_in_appcontainer(
    command: Sequence[str],
    *,
    core_dir: Path,
    runtime_paths: Sequence[Path],
    environment: Mapping[str, str],
) -> int:
    """Execute *command* inside a network-less Windows AppContainer."""
    kernel32, advapi32, userenv = _bind_win32_apis()

    profile = appcontainer_profile_name(core_dir)
    sid, sid_str = _ensure_appcontainer_sid(
        profile,
        userenv=userenv,
        advapi32=advapi32,
        kernel32=kernel32,
    )
    try:
        _grant_acl(sid_str, core_dir, "M")
        exe_path = Path(command[0]).expanduser()
        if exe_path.exists():
            _grant_acl(sid_str, exe_path.parent, "RX")
            if exe_path.is_file():
                _grant_acl(sid_str, exe_path, "RX")
        for extra in runtime_paths:
            _grant_acl(sid_str, extra, "RX")

        sec_caps = _SECURITY_CAPABILITIES()
        sec_caps.AppContainerSid = sid
        sec_caps.Capabilities = None
        sec_caps.CapabilityCount = 0
        sec_caps.Reserved = 0

        std_in = kernel32.GetStdHandle(_STD_INPUT_HANDLE)
        std_out = kernel32.GetStdHandle(_STD_OUTPUT_HANDLE)
        std_err = kernel32.GetStdHandle(_STD_ERROR_HANDLE)
        raw_handles = [
            h
            for h in (std_in, std_out, std_err)
            if h and h not in (-1, _INVALID_HANDLE_VALUE)
        ]
        unique_handles = list(dict.fromkeys(raw_handles))
        attr_count = 2 if unique_handles else 1
        list_size = ctypes.c_size_t(0)
        kernel32.InitializeProcThreadAttributeList(
            None, attr_count, 0, ctypes.byref(list_size)
        )
        attr_buf = ctypes.create_string_buffer(list_size.value)
        attr_ptr = ctypes.cast(attr_buf, ctypes.c_void_p)
        if not kernel32.InitializeProcThreadAttributeList(
            attr_ptr, attr_count, 0, ctypes.byref(list_size)
        ):
            raise ctypes.WinError(ctypes.get_last_error() or None)  # type: ignore[attr-defined]

        handle_array = None
        try:
            if not kernel32.UpdateProcThreadAttribute(
                attr_ptr,
                0,
                _PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                ctypes.byref(sec_caps),
                ctypes.sizeof(sec_caps),
                None,
                None,
            ):
                raise ctypes.WinError(ctypes.get_last_error() or None)  # type: ignore[attr-defined]

            if unique_handles:
                handle_array = (ctypes.c_void_p * len(unique_handles))(*unique_handles)
                if not kernel32.UpdateProcThreadAttribute(
                    attr_ptr,
                    0,
                    _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                    handle_array,
                    ctypes.sizeof(handle_array),
                    None,
                    None,
                ):
                    raise ctypes.WinError(ctypes.get_last_error() or None)  # type: ignore[attr-defined]

            si = _STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
            si.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
            si.StartupInfo.hStdInput = std_in
            si.StartupInfo.hStdOutput = std_out
            si.StartupInfo.hStdError = std_err
            si.lpAttributeList = attr_ptr

            pi = _PROCESS_INFORMATION()
            cmdline = subprocess.list2cmdline([str(part) for part in command])
            env_block = _build_env_block(environment)
            flags = (
                _EXTENDED_STARTUPINFO_PRESENT
                | _CREATE_SUSPENDED
                | _CREATE_UNICODE_ENVIRONMENT
                | _CREATE_NO_WINDOW
            )
            if not kernel32.CreateProcessW(
                None,
                ctypes.create_unicode_buffer(cmdline),
                None,
                None,
                bool(unique_handles),
                flags,
                ctypes.cast(env_block, ctypes.c_void_p),
                str(core_dir),
                ctypes.byref(si),
                ctypes.byref(pi),
            ):
                raise ctypes.WinError(ctypes.get_last_error() or None)  # type: ignore[attr-defined]

            job = kernel32.CreateJobObjectW(None, None)
            try:
                if job:
                    limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                    limits.BasicLimitInformation.LimitFlags = (
                        _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                    )
                    kernel32.SetInformationJobObject(
                        job,
                        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                        ctypes.byref(limits),
                        ctypes.sizeof(limits),
                    )
                    kernel32.AssignProcessToJobObject(job, pi.hProcess)
                kernel32.ResumeThread(pi.hThread)
                kernel32.CloseHandle(pi.hThread)
                kernel32.WaitForSingleObject(pi.hProcess, _INFINITE)
                exit_code = wintypes.DWORD(1)
                kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
                kernel32.CloseHandle(pi.hProcess)
                return int(exit_code.value)
            finally:
                if job:
                    kernel32.CloseHandle(job)
        finally:
            kernel32.DeleteProcThreadAttributeList(attr_ptr)
    finally:
        advapi32.FreeSid(sid)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-dir", type=Path, required=True)
    parser.add_argument("--runtime-path", type=Path, action="append", default=[])
    parser.add_argument("--env-json", default="{}")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        return 2
    if not IS_WINDOWS:
        raise SystemExit("windows_sandbox can only execute on Windows")
    env = json.loads(args.env_json)
    return run_in_appcontainer(
        cmd,
        core_dir=args.core_dir.expanduser(),
        runtime_paths=args.runtime_path,
        environment=env if isinstance(env, dict) else {},
    )


if __name__ == "__main__":
    raise SystemExit(main())
