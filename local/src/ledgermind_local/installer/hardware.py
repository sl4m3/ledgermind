"""Conservative CPU/GPU detection for signed embedding assets."""

from __future__ import annotations

import ctypes
import os
import platform
import re
import subprocess
from ctypes import wintypes
from dataclasses import dataclass

from ..platform import IS_LINUX, IS_MACOS, IS_WINDOWS


@dataclass(frozen=True, slots=True)
class Device:
    kind: str
    available: bool
    name: str
    memory_bytes: int | None = None
    detail: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "available": self.available,
            "name": self.name,
            "memory_bytes": self.memory_bytes,
            "detail": self.detail,
        }


def _command_output(command: list[str]) -> str | None:
    try:
        completed = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip()


def detect_devices() -> tuple[Device, ...]:
    ram_bytes = _ram_bytes()
    devices = [
        Device(
            "cpu",
            True,
            platform.processor() or platform.machine(),
            memory_bytes=ram_bytes,
            detail=f"{os.cpu_count() or 1} threads",
        )
    ]
    nvidia = _command_output(
        ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"]
    )
    if nvidia:
        first = nvidia.splitlines()[0]
        name, _, memory = first.partition(",")
        number = re.search(r"[0-9]+", memory)
        devices.append(
            Device(
                "cuda",
                True,
                name.strip() or "NVIDIA GPU",
                int(number.group()) * 1024 * 1024 if number else None,
            )
        )
    rocm = _command_output(["rocminfo"]) if IS_LINUX else None
    if IS_LINUX and (rocm or os.path.exists("/dev/kfd")):
        devices.append(
            Device(
                "rocm", True, "AMD ROCm device", detail="rocminfo or /dev/kfd detected"
            )
        )
    if IS_MACOS and platform.machine().lower() in {"arm64", "aarch64"}:
        devices.append(
            Device(
                "mps",
                True,
                "Apple Silicon GPU (Metal/MPS)",
                memory_bytes=ram_bytes,
                detail="Apple Silicon unified memory",
            )
        )
    return tuple(devices)


def _ram_bytes() -> int | None:
    if IS_WINDOWS:
        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            global_memory_status = windll.kernel32.GlobalMemoryStatusEx
            global_memory_status.argtypes = [ctypes.POINTER(_MemoryStatusEx)]
            global_memory_status.restype = wintypes.BOOL
            if global_memory_status(ctypes.byref(status)):
                return int(status.ullTotalPhys)
        return None
    if IS_MACOS:
        raw = _command_output(["sysctl", "-n", "hw.memsize"])
        if raw:
            try:
                return int(raw)
            except ValueError:
                return None
        return None
    try:
        with open("/proc/meminfo", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def choose_device(requested: str, *, supported: set[str] | None = None) -> Device:
    devices = {device.kind: device for device in detect_devices()}
    supported = supported or set(devices)
    if requested == "auto":
        for kind in ("cuda", "rocm", "cpu"):
            if (
                kind in supported
                and devices.get(kind, Device(kind, False, kind)).available
            ):
                return devices[kind]
        raise RuntimeError("no supported embedding device is available")
    device = devices.get(requested)
    if requested not in supported or device is None or not device.available:
        raise RuntimeError(f"requested embedding device is unavailable: {requested}")
    return device


__all__ = ["Device", "choose_device", "detect_devices"]
