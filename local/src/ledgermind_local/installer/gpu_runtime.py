"""Install-time provisioning of the shared, hash-pinned local GPU runtime.

The signed release never ships CUDA/ROCm torch.  Instead the signed install
manifest carries ``components["gpu_runtime_catalog"]``: for every device an
exact wheel set (cp312, manylinux x86_64) with download URL, size and SHA-256.

Provisioning downloads each wheel by its exact URL (resumable, size and digest
verified), then installs the local files with
``pip install --no-index --no-deps --require-hashes --target``.  pip never talks
to an index, so there is no dependency-confusion surface and no resolution at
install time.  The runtime is installed into a staging directory, smoke-tested
on the GPU and atomically swapped into
``<data_dir>/gpu-runtimes/<runtime_id>/<device>/site-packages``.

One runtime per device is shared by local GPU embeddings and the local GPU
reranker; ``installed-runtime.json`` records its consumers.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ..platform import IS_WINDOWS
from .download import download_artifact
from .errors import ConfigurationError, InstallerError
from .paths import InstallerPaths
from .permissions import ensure_private_dir

GPU_DEVICES = ("cuda", "rocm")
RUNTIME_DIRECTORY = "gpu-runtimes"
STATE_FILE = "installed-runtime.json"
ALLOWED_WHEEL_HOSTS = frozenset(
    {
        "download.pytorch.org",
        "download-r2.pytorch.org",
        "files.pythonhosted.org",
        "repo.radeon.com",
    }
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_WHEEL_RE = re.compile(r"^[A-Za-z0-9_.+-]+\.whl$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# torch wheels unpack to roughly 2.2x their compressed size; keep headroom for
# the staging copy and the cached wheels during one install.
_DISK_FACTOR = 3.5


class GpuRuntimeError(InstallerError):
    error_code = "gpu_runtime_failed"


def runtime_root(paths: InstallerPaths, runtime_id: str, device: str) -> Path:
    return paths.data_dir / RUNTIME_DIRECTORY / runtime_id / device


def site_packages(runtime_path: str | Path) -> Path:
    return Path(runtime_path).expanduser() / "site-packages"


def runtime_python_tag(python_executable: str | Path) -> str:
    completed = subprocess.run(
        (
            str(python_executable),
            "-I",
            "-c",
            "import sys; print(f'cp{sys.version_info[0]}{sys.version_info[1]}')",
        ),
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return completed.stdout.strip()


def wheel_matches_runtime(filename: str, python_tag: str) -> bool:
    """True when a wheel's tags install on CPython ``python_tag`` x86_64 Linux.

    Implemented without ``packaging`` (not shipped in the bundle runtime):
    ``name-version[-build]-python-abi-platform.whl`` with dotted tag sets.
    """

    parts = filename.removesuffix(".whl").split("-")
    if len(parts) not in {5, 6}:
        return False
    pythons = set(parts[-3].split("."))
    abis = set(parts[-2].split("."))
    platforms = set(parts[-1].split("."))
    minor = int(python_tag[3:])
    cpython_minors = [
        int(tag[3:]) for tag in pythons if tag.startswith("cp3") and tag[3:].isdigit()
    ]
    python_ok = (
        python_tag in pythons
        or "py3" in pythons
        or ("abi3" in abis and any(value <= minor for value in cpython_minors))
    )
    platform_ok = "any" in platforms or any(
        tag.endswith("_x86_64") and (tag.startswith("manylinux") or tag == "linux_x86_64")
        for tag in platforms
    )
    return python_ok and platform_ok


def validate_runtime_entry(entry: dict[str, Any], *, device: str) -> dict[str, Any]:
    """Return a normalized copy of one signed GPU runtime catalog entry."""

    if not isinstance(entry, dict):
        raise ConfigurationError("GPU runtime catalog entry is invalid")
    runtime_id = str(entry.get("runtime_id") or "").strip()
    if not _NAME_RE.fullmatch(runtime_id):
        raise ConfigurationError("GPU runtime catalog entry has no valid runtime_id")
    if entry.get("device") != device or device not in GPU_DEVICES:
        raise ConfigurationError(f"GPU runtime catalog entry is not for {device}")
    python_tag = str(entry.get("python_tag") or "").strip()
    if not re.fullmatch(r"cp3[0-9]{1,2}", python_tag):
        raise ConfigurationError("GPU runtime catalog entry has no python_tag")
    packages = entry.get("packages")
    if not isinstance(packages, dict) or "torch" not in packages:
        raise ConfigurationError("GPU runtime catalog entry must pin torch")
    wheels = entry.get("wheels")
    if not isinstance(wheels, list) or not wheels:
        raise ConfigurationError("GPU runtime catalog entry has no wheels")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for wheel in wheels:
        if not isinstance(wheel, dict):
            raise ConfigurationError("GPU runtime wheel record is invalid")
        name = str(wheel.get("name") or "").strip()
        version = str(wheel.get("version") or "").strip()
        url = str(wheel.get("url") or "").strip()
        filename = str(wheel.get("filename") or "").strip()
        sha = str(wheel.get("sha256") or "").strip().lower()
        size = wheel.get("size")
        parsed = urlparse(url)
        if not _NAME_RE.fullmatch(name) or not version:
            raise ConfigurationError("GPU runtime wheel has no name/version")
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_WHEEL_HOSTS:
            raise ConfigurationError(
                f"GPU runtime wheel is not from an approved index: {name}"
            )
        if not _WHEEL_RE.fullmatch(filename) or unquote(Path(parsed.path).name) != filename:
            raise ConfigurationError(f"GPU runtime wheel filename is invalid: {name}")
        if not wheel_matches_runtime(filename, python_tag):
            raise ConfigurationError(
                f"GPU runtime wheel does not match {python_tag}: {filename}"
            )
        if not _SHA256_RE.fullmatch(sha):
            raise ConfigurationError(f"GPU runtime wheel has no SHA-256: {name}")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise ConfigurationError(f"GPU runtime wheel has no size: {name}")
        key = name.lower().replace("_", "-")
        if key in seen:
            raise ConfigurationError(f"GPU runtime wheel is listed twice: {name}")
        seen.add(key)
        normalized.append(
            {
                "name": name,
                "version": version,
                "url": url,
                "filename": filename,
                "sha256": sha,
                "size": size,
            }
        )
    return {
        **entry,
        "runtime_id": runtime_id,
        "device": device,
        "python_tag": python_tag,
        "packages": {str(key): str(value) for key, value in packages.items()},
        "wheels": normalized,
    }


def _wheel_fingerprint(wheels: Iterable[dict[str, Any]]) -> list[list[str]]:
    return sorted(
        [str(wheel["name"]).lower(), str(wheel["version"]), str(wheel["sha256"])]
        for wheel in wheels
    )


def read_runtime_state(runtime_path: str | Path) -> dict[str, Any] | None:
    state = Path(runtime_path).expanduser() / STATE_FILE
    try:
        payload = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def runtime_is_current(runtime_path: str | Path, entry: dict[str, Any]) -> bool:
    state = read_runtime_state(runtime_path)
    return bool(
        state
        and site_packages(runtime_path).is_dir()
        and state.get("runtime_id") == entry["runtime_id"]
        and state.get("device") == entry["device"]
        and state.get("python_tag") == entry["python_tag"]
        and state.get("wheels") == _wheel_fingerprint(entry["wheels"])
    )


def _write_state(runtime_path: Path, entry: dict[str, Any], consumers: Sequence[str]) -> None:
    payload = {
        "schema_version": 1,
        "runtime_id": entry["runtime_id"],
        "device": entry["device"],
        "python_tag": entry["python_tag"],
        "packages": entry["packages"],
        "wheels": _wheel_fingerprint(entry["wheels"]),
        "consumers": sorted(set(consumers)),
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    target = runtime_path / STATE_FILE
    temporary = target.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.chmod(temporary, 0o600)
    temporary.replace(target)


def register_consumer(runtime_path: str | Path, consumer: str) -> None:
    path = Path(runtime_path).expanduser()
    state = read_runtime_state(path)
    if state is None:
        return
    consumers = set(state.get("consumers") or [])
    consumers.add(consumer)
    state["consumers"] = sorted(consumers)
    target = path / STATE_FILE
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(target)


def _clean_pip_environment() -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PIP_", "PYTHON")) and key not in {"VIRTUAL_ENV"}
    }
    # Never read user/global pip configuration (extra indexes, trusted hosts).
    environment["PIP_CONFIG_FILE"] = os.devnull
    environment["PIP_NO_INPUT"] = "1"
    environment["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return environment


def smoke_runtime(
    *,
    python_executable: str | Path,
    runtime_path: str | Path,
    entry: dict[str, Any],
    require_modules: Sequence[str] = ("torch", "transformers"),
    timeout_seconds: float = 300.0,
) -> dict[str, Any]:
    """Import the runtime with the production interpreter and require a GPU."""

    script = (
        "import importlib, json, sys\n"
        "mods = sys.argv[1].split(',')\n"
        "versions = {}\n"
        "for name in mods:\n"
        "    module = importlib.import_module(name)\n"
        "    versions[name] = getattr(module, '__version__', None)\n"
        "import torch\n"
        "available = bool(torch.cuda.is_available())\n"
        "print(json.dumps({'versions': versions, 'gpu_available': available,"
        " 'hip': getattr(torch.version, 'hip', None),"
        " 'cuda': getattr(torch.version, 'cuda', None),"
        " 'device_name': torch.cuda.get_device_name(0) if available else None}))\n"
    )
    environment = _clean_pip_environment()
    environment["PYTHONPATH"] = str(site_packages(runtime_path))
    # A user-level ~/.local torch must never shadow the provisioned runtime.
    environment["PYTHONNOUSERSITE"] = "1"
    try:
        completed = subprocess.run(
            (str(python_executable), "-s", "-c", script, ",".join(require_modules)),
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=environment,
        )
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip().splitlines()
        raise GpuRuntimeError(
            "GPU runtime import smoke failed"
            + (f": {detail[-1][:300]}" if detail else "")
        ) from exc
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        raise GpuRuntimeError("GPU runtime import smoke failed") from exc
    expected_torch = str(entry["packages"].get("torch", ""))
    torch_version = str(payload.get("versions", {}).get("torch") or "")
    if expected_torch and torch_version != expected_torch:
        raise GpuRuntimeError(
            f"GPU runtime torch version mismatch: {torch_version} != {expected_torch}"
        )
    if entry["device"] == "rocm" and not payload.get("hip"):
        raise GpuRuntimeError("GPU runtime for rocm does not contain a HIP torch build")
    if entry["device"] == "cuda" and not payload.get("cuda"):
        raise GpuRuntimeError("GPU runtime for cuda does not contain a CUDA torch build")
    if not payload.get("gpu_available"):
        raise GpuRuntimeError(
            f"GPU runtime installed, but torch cannot use the {entry['device']} device; "
            "check the GPU driver"
        )
    return {
        "status": "passed",
        "device": entry["device"],
        "device_name": payload.get("device_name"),
        "versions": payload.get("versions", {}),
    }


def provision_gpu_runtime(
    entry: dict[str, Any],
    *,
    device: str,
    paths: InstallerPaths,
    python_executable: str | Path,
    consumer: str,
    progress: Callable[[str, int, int | None], None] | None = None,
    smoke_modules: Sequence[str] = ("torch", "transformers"),
) -> dict[str, Any]:
    """Install (or reuse) the signed GPU runtime for ``device``; return metadata."""

    runtime = validate_runtime_entry(entry, device=device)
    target = runtime_root(paths, runtime["runtime_id"], device)
    python_executable = Path(python_executable)
    if not python_executable.is_file():
        raise GpuRuntimeError(f"runtime Python is missing: {python_executable}")
    python_tag = runtime_python_tag(python_executable)
    if python_tag != runtime["python_tag"]:
        raise GpuRuntimeError(
            f"GPU runtime is built for {runtime['python_tag']}, interpreter is {python_tag}"
        )
    if runtime_is_current(target, runtime):
        smoke = smoke_runtime(
            python_executable=python_executable,
            runtime_path=target,
            entry=runtime,
            require_modules=smoke_modules,
        )
        register_consumer(target, consumer)
        return {
            "status": "reused",
            "runtime_id": runtime["runtime_id"],
            "device": device,
            "runtime_path": str(target),
            "smoke": smoke,
        }

    total = sum(int(wheel["size"]) for wheel in runtime["wheels"])
    ensure_private_dir(target.parent)
    free = shutil.disk_usage(target.parent).free
    if free < total * _DISK_FACTOR:
        raise GpuRuntimeError(
            f"not enough free disk space for the {device} GPU runtime: need about "
            f"{int(total * _DISK_FACTOR / 2**30) + 1} GiB, have {free // 2**30} GiB"
        )
    wheel_cache = paths.cache_dir / "gpu-wheels" / device
    ensure_private_dir(wheel_cache)
    downloaded: list[Path] = []
    completed = 0
    for wheel in runtime["wheels"]:
        destination = wheel_cache / wheel["filename"]

        def report_download(
            transferred: int, _total: int | None, base: int = completed
        ) -> None:
            if progress is not None:
                progress("download", base + transferred, total)

        download_artifact(
            wheel["url"],
            destination,
            expected_size=int(wheel["size"]),
            expected_sha256=str(wheel["sha256"]),
            progress=report_download,
        )
        downloaded.append(destination)
        completed += int(wheel["size"])

    staging = Path(
        tempfile.mkdtemp(prefix=f".{device}-staging-", dir=target.parent)
    )
    try:
        requirements = staging / "requirements.txt"
        with requirements.open("w", encoding="utf-8") as handle:
            for wheel, path in zip(runtime["wheels"], downloaded, strict=True):
                handle.write(f"{path} --hash=sha256:{wheel['sha256']}\n")
        os.chmod(requirements, 0o600)
        if progress is not None:
            progress("install", 0, None)
        command = (
            str(python_executable),
            "-I",
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-index",
            "--no-deps",
            "--no-cache-dir",
            "--only-binary=:all:",
            "--require-hashes",
            "--no-compile",
            "--target",
            str(staging / "site-packages"),
            "-r",
            str(requirements),
        )
        try:
            subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
                timeout=3_600,
                env=_clean_pip_environment(),
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip().splitlines()
            raise GpuRuntimeError(
                "GPU runtime installation failed"
                + (f": {detail[-1][:300]}" if detail else "")
            ) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise GpuRuntimeError("GPU runtime installation failed") from exc
        requirements.unlink(missing_ok=True)
        if progress is not None:
            progress("smoke", 0, None)
        smoke = smoke_runtime(
            python_executable=python_executable,
            runtime_path=staging,
            entry=runtime,
            require_modules=smoke_modules,
        )
        previous_consumers: list[str] = []
        previous = read_runtime_state(target)
        if previous:
            previous_consumers = list(previous.get("consumers") or [])
        _write_state(staging, runtime, [*previous_consumers, consumer])
        if target.exists():
            retired = target.with_name(f".{device}-retired-{os.getpid()}")
            target.replace(retired)
            staging.replace(target)
            shutil.rmtree(retired, ignore_errors=True)
        else:
            staging.replace(target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    # The wheels now live unpacked in site-packages; do not keep gigabytes of
    # duplicates.  A failed install keeps them for a resumed retry instead.
    for path in downloaded:
        path.unlink(missing_ok=True)
    return {
        "status": "installed",
        "runtime_id": runtime["runtime_id"],
        "device": device,
        "runtime_path": str(target),
        "download_bytes": total,
        "smoke": smoke,
    }


def remove_runtime_if_unused(
    paths: InstallerPaths, *, runtime_id: str, device: str, active_consumers: Iterable[str]
) -> bool:
    """Delete one GPU runtime only when no configured consumer still needs it."""

    target = runtime_root(paths, runtime_id, device)
    if not target.exists() or set(active_consumers):
        return False
    shutil.rmtree(target, ignore_errors=True)
    return True


def bundle_python(bundle_root: str | Path) -> Path:
    """Interpreter shipped in the signed bundle; also used at runtime."""

    runtime_dir = Path(bundle_root) / "python" / "runtime"
    if IS_WINDOWS:
        win_python = runtime_dir / "python.exe"
        if win_python.is_file():
            return win_python
    return runtime_dir / "bin" / "python3.12"


def current_python(paths: InstallerPaths) -> Path:
    candidate = bundle_python(paths.current_link)
    return candidate if candidate.is_file() else Path(sys.executable)


__all__ = [
    "ALLOWED_WHEEL_HOSTS",
    "GPU_DEVICES",
    "GpuRuntimeError",
    "bundle_python",
    "current_python",
    "provision_gpu_runtime",
    "read_runtime_state",
    "register_consumer",
    "remove_runtime_if_unused",
    "runtime_is_current",
    "runtime_root",
    "site_packages",
    "smoke_runtime",
    "validate_runtime_entry",
]
