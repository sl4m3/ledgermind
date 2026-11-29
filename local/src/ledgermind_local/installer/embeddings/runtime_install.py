"""Install the signed CPU embedding runtime from the platform bundle.

GPU embedding runtimes are never copied from the bundle: they are provisioned
at install time from the signed GPU runtime catalog (see ``installer.gpu_runtime``).
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from ..errors import ConfigurationError
from ..paths import InstallerPaths
from ..permissions import ensure_private_dir
from ..verify import sha256_file


def runtime_site_packages(runtime_path: str | Path) -> Path:
    """Import directory of an installed local model runtime.

    Provisioned GPU runtimes are flat (``<runtime>/site-packages``); the signed
    CPU runtime is a virtualenv tree (``<runtime>/lib/python3.X/site-packages``).
    """

    root = Path(runtime_path).expanduser()
    flat = root / "site-packages"
    if flat.is_dir():
        return flat
    candidates = sorted(root.glob("lib/python3.*/site-packages"))
    if candidates:
        return candidates[-1]
    return flat


def install_runtime(
    entry: dict[str, Any],
    *,
    device: str,
    bundle_root: str | Path,
    paths: InstallerPaths,
    directory: str = "embedding-runtimes",
    label: str = "embedding",
) -> Path:
    runtime_id = str(entry.get("runtime_id", "")).strip()
    if not runtime_id:
        raise ConfigurationError(f"{label} runtime id is missing")
    devices = entry.get("devices", [])
    if device not in devices:
        raise ConfigurationError(f"{label} runtime is not approved for {device}")
    source = Path(bundle_root) / directory / device
    if not source.is_dir():
        raise ConfigurationError(
            f"signed {label} runtime is missing from bundle: {source}"
        )
    destination = paths.data_dir / directory / runtime_id / device
    if destination.exists():
        shutil.rmtree(destination)
    ensure_private_dir(destination.parent)
    shutil.copytree(source, destination, symlinks=True)
    for name, expected in dict(entry.get("runtime_sha256", {})).items():
        relative = Path(str(name).replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts or relative == Path("."):
            raise ConfigurationError(f"{label} runtime contains an unsafe file path")
        file_path = destination / relative
        if not file_path.is_file() or sha256_file(file_path) != str(expected).lower():
            raise ConfigurationError(f"{label} runtime checksum mismatch: {name}")
    if not runtime_site_packages(destination).is_dir():
        raise ConfigurationError(f"{label} runtime has no site-packages directory")
    # The runtime is a virtualenv built elsewhere; its pyvenv.cfg ``home``
    # points at the build machine.  It is always executed with the bundled
    # interpreter and PYTHONPATH, never through its own bin/python3.
    return destination


__all__ = ["install_runtime", "runtime_site_packages"]
