"""Install the complete LedgerMind Hermes plugin directory."""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Mapping, Sequence
from importlib.resources import files
from pathlib import Path
from uuid import uuid4

_PLUGIN_INIT = 'from ledgermind_integrations.adapters.hermes.plugin_entry import register\n\n__all__ = ["register"]\n'
# A site-packages directory bound to one CPython minor version, e.g. lib/python3.14/site-packages.
_SITE_PACKAGES_VERSION = re.compile(r"python(\d+)\.(\d+)[\\/]site-packages")


def _plugin_init(extra_python_paths: Sequence[str | Path] | None = None) -> str:
    paths: list[str] = []
    for raw in extra_python_paths or ():
        text = str(raw).strip()
        if text and text not in paths:
            paths.append(text)
    if not paths:
        return _PLUGIN_INIT
    lines = ["import sys", ""]
    for path in paths:
        rendered = repr(path)
        condition = f"if {rendered} not in sys.path:"
        version = _SITE_PACKAGES_VERSION.search(path)
        if version is not None:
            # Compiled wheels (pydantic_core and similar) load only in the CPython minor version
            # they were built for, so such a directory is injected only into that interpreter.
            major, minor = version.group(1), version.group(2)
            condition = (
                f"if sys.version_info[:2] == ({major}, {minor}) and {rendered} not in sys.path:"
            )
        lines.extend((condition, f"    sys.path.append({rendered})"))
    lines.extend(["", _PLUGIN_INIT.rstrip()])
    return "\n".join(lines) + "\n"


def _cleanup_pycache(root: Path) -> None:
    pycache = root / "__pycache__"
    if not pycache.is_dir():
        return
    for compiled in pycache.glob("__init__.*.pyc"):
        compiled.unlink(missing_ok=True)
    try:
        pycache.rmdir()
    except OSError:
        pass


def _write_private(path: Path, content: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("wb") as handle:
            temporary.chmod(0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
        path.chmod(0o600)
    finally:
        temporary.unlink(missing_ok=True)


def _default_config() -> dict[str, object]:
    hermes_home = Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()
    return {
        "endpoint": "http://127.0.0.1:8765",
        "token_file": "~/.ledgermind/local/server.token",
        "memory_space_id": "project-main",
        "source_instance_id": f"hermes-{uuid4().hex}",
        "profile_id": "default",
        "state_db_path": str(hermes_home / "state.db"),
        "spool_dir": "~/.ledgermind/integrations/hermes",
    }


def _plugin_root(destination: str | Path | None) -> Path:
    plugin_root = (
        Path(destination).expanduser()
        if destination is not None
        else Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser() / "plugins"
    )
    return plugin_root / "ledgermind-hermes"


def install_hermes(
    destination: str | Path | None = None,
    *,
    config: Mapping[str, object] | None = None,
    extra_python_paths: Sequence[str | Path] | None = None,
) -> Path:
    root = _plugin_root(destination)
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root.chmod(0o700)
        files_record: dict[str, object] = {}
        record: dict[str, object] = {
            "schema_version": 1,
            "target": "hermes",
            "files": files_record,
        }

        def remember(path: Path, content: bytes, mode: int = 0o600) -> None:
            before: dict[str, object]
            if path.is_file():
                before = {
                    "exists": True,
                    "mode": path.stat().st_mode & 0o777,
                    "content": base64.b64encode(path.read_bytes()).decode("ascii"),
                }
            else:
                before = {"exists": False}
            files_record[path.name] = {
                "before": before,
                "after": {"content": base64.b64encode(content).decode("ascii")},
            }
            _write_private(path, content)
            path.chmod(mode)

        source = files("ledgermind_integrations.adapters.hermes").joinpath("plugin.yaml")
        plugin_yaml = root / "plugin.yaml"
        with source.open("rb") as source_handle:
            remember(plugin_yaml, source_handle.read())
        remember(root / "__init__.py", _plugin_init(extra_python_paths).encode("utf-8"))
        effective_config = dict(config) if config is not None else _default_config()
        config_bytes = (
            json.dumps(effective_config, ensure_ascii=False, indent=2, sort_keys=True).encode(
                "utf-8"
            )
            + b"\n"
        )
        remember(root / "config.json", config_bytes)
        record_path = root / "installation-record.json"
        record_path.write_text(
            json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        record_path.chmod(0o600)
    except OSError as exc:
        raise RuntimeError("cannot install private Hermes plugin files") from exc
    return plugin_yaml


def uninstall_hermes(destination: str | Path | None = None) -> bool:
    root = _plugin_root(destination)
    if not root.exists():
        return False
    if not root.is_dir():
        raise RuntimeError(f"Hermes plugin path is not a directory: {root}")
    record_path = root / "installation-record.json"
    if record_path.is_file():
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("Hermes installation record is invalid") from exc
        removed = False
        init_removed = False
        for name, details in dict(record.get("files", {})).items():
            path = root / name
            after = details.get("after", {}) if isinstance(details, dict) else {}
            expected = (
                base64.b64decode(after.get("content", ""))
                if isinstance(after, dict) and after.get("content")
                else None
            )
            if expected is not None and path.is_file() and path.read_bytes() != expected:
                continue
            before = details.get("before", {}) if isinstance(details, dict) else {}
            if isinstance(before, dict) and before.get("exists"):
                path.write_bytes(base64.b64decode(str(before.get("content", ""))))
                path.chmod(int(before.get("mode", 0o600)))
            else:
                path.unlink(missing_ok=True)
                if name == "__init__.py":
                    init_removed = True
            removed = True
        record_path.unlink(missing_ok=True)
        if init_removed and not (root / "__init__.py").exists():
            _cleanup_pycache(root)
        try:
            root.rmdir()
        except OSError:
            pass
        return removed

    removed = False
    for name in ("plugin.yaml", "__init__.py", "config.json"):
        path = root / name
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise RuntimeError("cannot uninstall private Hermes plugin files") from exc
        removed = True
    if not (root / "__init__.py").exists():
        _cleanup_pycache(root)
    try:
        root.rmdir()
    except OSError:
        pass
    return removed


__all__ = ["install_hermes", "uninstall_hermes"]
