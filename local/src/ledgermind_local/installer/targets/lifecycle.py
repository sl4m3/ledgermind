"""Ownership-safe lifecycle adapters for command-hook agent clients."""

from __future__ import annotations

import base64
import json
import os
import shlex
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from ...platform import IS_WINDOWS, set_private_dir_mode, set_private_file_mode
from ..errors import AdapterError
from ..permissions import ensure_private_dir
from .base import AdapterContext, BaseTargetAdapter, TargetDiscovery


@dataclass(frozen=True, slots=True)
class LifecycleTargetSpec:
    target_id: str
    label: str
    executable: str
    env_home: str
    default_home: tuple[str, ...]
    config_name: str
    events: tuple[tuple[str, str, int], ...]
    background_events: tuple[str, ...] = ()
    extra_executables: tuple[str, ...] = ()
    hook_format: Literal[
        "claude",
        "antigravity",
        "cursor",
        "copilot",
        "windsurf",
        "kiro",
        "cline",
    ] = "claude"


SPECS = (
    LifecycleTargetSpec(
        "codex",
        "Codex CLI",
        "codex",
        "CODEX_HOME",
        (".codex",),
        "hooks.json",
        (
            ("SessionStart", "SessionStart", 5),
            ("UserPromptSubmit", "UserPromptSubmit", 60),
            ("PreToolUse", "PreToolUse", 5),
            ("PostToolUse", "PostToolUse", 5),
            ("PostCompact", "PostCompact", 5),
            ("Stop", "Stop", 600),
            ("SessionEnd", "SessionEnd", 3),
        ),
        background_events=("Stop",),
    ),
    LifecycleTargetSpec(
        "claude-code",
        "Claude Code",
        "claude",
        "CLAUDE_CONFIG_DIR",
        (".claude",),
        "settings.json",
        (
            ("SessionStart", "SessionStart", 5),
            ("UserPromptSubmit", "UserPromptSubmit", 60),
            ("PreToolUse", "PreToolUse", 5),
            ("PostToolUse", "PostToolUse", 5),
            ("PostToolUseFailure", "PostToolUseFailure", 5),
            ("PostCompact", "PostCompact", 5),
            ("Stop", "Stop", 60),
            ("SessionEnd", "SessionEnd", 3),
        ),
    ),
    LifecycleTargetSpec(
        "factory-droid",
        "Factory Droid",
        "droid",
        "FACTORY_HOME",
        (".factory",),
        "settings.json",
        (
            ("SessionStart", "SessionStart", 5),
            ("UserPromptSubmit", "UserPromptSubmit", 60),
            ("PreToolUse", "PreToolUse", 5),
            ("PostToolUse", "PostToolUse", 5),
            ("PostCompact", "PostCompact", 5),
            ("Stop", "Stop", 60),
            ("SessionEnd", "SessionEnd", 3),
        ),
    ),
    LifecycleTargetSpec(
        "antigravity",
        "Antigravity",
        "agy",
        "ANTIGRAVITY_CONFIG_DIR",
        (".gemini", "config"),
        "hooks.json",
        (
            ("SessionStart", "SessionStart", 5),
            ("PreInvocation", "PreInvocation", 60),
            ("PreToolUse", "PreToolUse", 5),
            ("PostToolUse", "PostToolUse", 5),
            ("Stop", "Stop", 60),
        ),
        extra_executables=("antigravity",),
        hook_format="antigravity",
    ),
    LifecycleTargetSpec(
        "cursor",
        "Cursor",
        "cursor",
        "CURSOR_HOME",
        (".cursor",),
        "hooks.json",
        (
            ("sessionStart", "sessionStart", 5),
            ("beforeSubmitPrompt", "beforeSubmitPrompt", 60),
            ("preToolUse", "preToolUse", 5),
            ("postToolUse", "postToolUse", 5),
            ("afterAgentResponse", "afterAgentResponse", 5),
            ("stop", "stop", 60),
        ),
        extra_executables=("grok",),
        hook_format="cursor",
    ),
    LifecycleTargetSpec(
        "copilot",
        "GitHub Copilot / VS Code",
        "copilot",
        "COPILOT_HOME",
        (".copilot",),
        "hooks/ledgermind.json",
        (
            ("sessionStart", "sessionStart", 5),
            ("userPromptSubmitted", "userPromptSubmitted", 60),
            ("preToolUse", "preToolUse", 5),
            ("postToolUse", "postToolUse", 5),
            ("preCompact", "preCompact", 5),
            ("agentStop", "agentStop", 60),
            ("sessionEnd", "sessionEnd", 3),
        ),
        extra_executables=("code",),
        hook_format="copilot",
    ),
    LifecycleTargetSpec(
        "windsurf",
        "Windsurf",
        "windsurf",
        "WINDSURF_HOME",
        (".codeium", "windsurf"),
        "hooks.json",
        (
            ("pre_user_prompt", "pre_user_prompt", 60),
            ("pre_run_command", "pre_run_command", 5),
            ("post_run_command", "post_run_command", 5),
            ("pre_write_code", "pre_write_code", 5),
            ("post_write_code", "post_write_code", 5),
            ("pre_mcp_tool_use", "pre_mcp_tool_use", 5),
            ("post_mcp_tool_use", "post_mcp_tool_use", 5),
            (
                "post_cascade_response_with_transcript",
                "post_cascade_response_with_transcript",
                60,
            ),
        ),
        hook_format="windsurf",
    ),
    LifecycleTargetSpec(
        "kiro",
        "Kiro",
        "kiro",
        "KIRO_HOME",
        (".kiro",),
        "hooks/ledgermind.json",
        (
            ("SessionStart", "SessionStart", 5),
            ("UserPromptSubmit", "UserPromptSubmit", 60),
            ("PreToolUse", "PreToolUse", 5),
            ("PostToolUse", "PostToolUse", 5),
            ("Stop", "Stop", 60),
        ),
        extra_executables=("kiro-cli",),
        hook_format="kiro",
    ),
    LifecycleTargetSpec(
        "cline",
        "Cline",
        "cline",
        "CLINE_HOME",
        (".cline",),
        "hooks",
        (
            ("TaskStart", "TaskStart", 5),
            ("UserPromptSubmit", "UserPromptSubmit", 60),
            ("PreToolUse", "PreToolUse", 5),
            ("PostToolUse", "PostToolUse", 5),
            ("PreCompact", "PreCompact", 5),
            ("TaskComplete", "TaskComplete", 60),
        ),
        hook_format="cline",
    ),
)


def _home(spec: LifecycleTargetSpec) -> Path:
    configured = os.environ.get(spec.env_home, "").strip()
    if configured:
        return Path(configured).expanduser()
    if spec.target_id in {"opencode", "kilocode"}:
        xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg_config:
            subdir = "opencode" if spec.target_id == "opencode" else "kilo"
            return Path(xdg_config).expanduser() / subdir
    return Path.home().joinpath(*spec.default_home)


def _read_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AdapterError(f"agent config is not valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise AdapterError(f"agent config must contain a JSON object: {path}")
    return payload


def _write_object(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def _format_hook_command(parts: Sequence[str]) -> str:
    items = [str(part) for part in parts]
    if IS_WINDOWS:
        return subprocess.list2cmdline(items)
    return shlex.join(items)


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _hook_parts(
    context: AdapterContext, target: str, event: str, config: Path
) -> tuple[str, ...]:
    return (
        str(context.paths.bin_link),
        "integration-hook",
        "--config",
        str(config),
        "--event",
        event,
    )


def _hook_command(
    context: AdapterContext, target: str, event: str, config: Path
) -> str:
    return _format_hook_command(_hook_parts(context, target, event, config))


def _owned(command: object) -> bool:
    return isinstance(command, str) and (
        " integration-hook " in f" {command} "
        or "'integration-hook'" in command
        or '"integration-hook"' in command
    )


def _record_file_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False}
    return {
        "exists": True,
        "content": base64.b64encode(path.read_bytes()).decode("ascii"),
        "mode": path.stat().st_mode & 0o777,
    }


def _preserved_before_state(
    previous_files: Mapping[str, Any], path: Path
) -> dict[str, Any]:
    prev_entry = previous_files.get(str(path))
    if (
        isinstance(prev_entry, Mapping)
        and isinstance(prev_entry.get("before"), Mapping)
        and path.is_file()
    ):
        try:
            expected_after = base64.b64decode(str(prev_entry.get("after", "")))
        except (ValueError, TypeError):
            expected_after = b""
        if path.read_bytes() == expected_after:
            return dict(prev_entry["before"])
    return _record_file_state(path)


def _restore_recorded_files(record: Mapping[str, Any]) -> tuple[int, int]:
    restored = 0
    skipped = 0
    for name, details in dict(record.get("files", {})).items():
        path = Path(name)
        if not isinstance(details, dict):
            continue
        expected = base64.b64decode(details.get("after", ""))
        if path.is_file() and path.read_bytes() != expected:
            skipped += 1
            continue
        before = details.get("before", {})
        if isinstance(before, dict) and before.get("exists"):
            path.write_bytes(base64.b64decode(before.get("content", "")))
            os.chmod(path, int(before.get("mode", 0o600)))
        else:
            path.unlink(missing_ok=True)
        restored += 1
    return restored, skipped


def _merge_hooks(
    payload: dict[str, Any],
    spec: LifecycleTargetSpec,
    commands: dict[str, tuple[str, int]],
) -> None:
    if spec.hook_format == "antigravity":
        block: dict[str, Any] = {}
        for host_event, (command, timeout) in commands.items():
            handler = {"type": "command", "command": command, "timeout": timeout}
            if host_event in {"PreToolUse", "PostToolUse"}:
                block[host_event] = [{"matcher": "*", "hooks": [handler]}]
            else:
                block[host_event] = [handler]
        payload["ledgermind"] = block
        return

    if spec.hook_format == "kiro":
        payload.setdefault("version", "v1")
        hooks = payload.setdefault("hooks", [])
        if not isinstance(hooks, list):
            raise AdapterError("Kiro hooks configuration must be a list")
        retained = [
            entry
            for entry in hooks
            if not (
                isinstance(entry, dict)
                and isinstance(entry.get("action"), dict)
                and _owned(entry["action"].get("command"))
            )
        ]
        for host_event, (command, _timeout) in commands.items():
            item: dict[str, Any] = {
                "name": f"ledgermind-{host_event.lower()}",
                "trigger": host_event,
                "action": {"type": "command", "command": command},
            }
            if host_event in {"PreToolUse", "PostToolUse"}:
                item["matcher"] = "*"
            retained.append(item)
        payload["hooks"] = retained
        return

    if spec.hook_format in {"cursor", "copilot"}:
        payload.setdefault("version", 1)

    hooks = payload.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise AdapterError("agent hooks configuration must be an object")

    if spec.hook_format in {"cursor", "copilot", "windsurf"}:
        cmd_keys = (
            ("bash", "powershell") if spec.hook_format == "copilot" else ("command",)
        )
        if spec.hook_format == "windsurf":
            # The plain event was replaced by _with_transcript in SPECS; drop
            # stale owned entries so verify()'s hook count stays exact. User
            # entries under the plain event are retained untouched.
            stale = hooks.get("post_cascade_response")
            if isinstance(stale, list):
                retained_stale = [
                    entry
                    for entry in stale
                    if not (
                        isinstance(entry, dict)
                        and any(_owned(entry.get(key)) for key in cmd_keys)
                    )
                ]
                if retained_stale:
                    hooks["post_cascade_response"] = retained_stale
                else:
                    hooks.pop("post_cascade_response", None)
        for host_event, (command, timeout) in commands.items():
            entries = hooks.setdefault(host_event, [])
            if not isinstance(entries, list):
                raise AdapterError(f"agent hook {host_event} must be a list")
            retained = [
                entry
                for entry in entries
                if not (
                    isinstance(entry, dict)
                    and any(_owned(entry.get(key)) for key in cmd_keys)
                )
            ]
            if spec.hook_format == "cursor":
                retained.append({"command": command})
            elif spec.hook_format == "copilot":
                shell_key = "powershell" if IS_WINDOWS else "bash"
                retained.append(
                    {"type": "command", shell_key: command, "timeoutSec": timeout}
                )
            else:
                retained.append({"command": command, "show_output": False})
            hooks[host_event] = retained
        return

    for host_event, (command, timeout) in commands.items():
        groups = hooks.setdefault(host_event, [])
        if not isinstance(groups, list):
            raise AdapterError(f"agent hook {host_event} must be a list")
        cleaned: list[Any] = []
        for group in groups:
            if not isinstance(group, dict):
                cleaned.append(group)
                continue
            group_hooks = group.get("hooks")
            if not isinstance(group_hooks, list):
                cleaned.append(group)
                continue
            retained = [
                item
                for item in group_hooks
                if not (isinstance(item, dict) and _owned(item.get("command")))
            ]
            if retained:
                copy = dict(group)
                copy["hooks"] = retained
                cleaned.append(copy)
        handler_entry: dict[str, Any] = {
            "type": "command",
            "command": command,
            "timeout": timeout,
        }
        if IS_WINDOWS and spec.target_id == "claude-code":
            handler_entry["shell"] = "bash"
        if host_event in spec.background_events:
            handler_entry["async"] = True
        cleaned.append({"hooks": [handler_entry]})
        hooks[host_event] = cleaned


def _remove_hooks(
    payload: dict[str, Any], spec: LifecycleTargetSpec | None = None
) -> int:
    if spec is not None and spec.hook_format == "antigravity":
        block = payload.get("ledgermind")
        if isinstance(block, dict):
            serialized = json.dumps(block, ensure_ascii=False)
            count = serialized.count(" integration-hook ")
            if count:
                payload.pop("ledgermind", None)
                return count
        return 0

    hooks = payload.get("hooks")
    if isinstance(hooks, list):
        retained_list = [
            entry
            for entry in hooks
            if not (
                isinstance(entry, dict)
                and isinstance(entry.get("action"), dict)
                and _owned(entry["action"].get("command"))
            )
        ]
        removed = len(hooks) - len(retained_list)
        payload["hooks"] = retained_list
        return removed

    if not isinstance(hooks, dict):
        return 0
    removed = 0
    for event, entries in tuple(hooks.items()):
        if not isinstance(entries, list):
            continue
        retained: list[Any] = []
        for entry in entries:
            if isinstance(entry, dict) and (
                _owned(entry.get("command"))
                or _owned(entry.get("bash"))
                or _owned(entry.get("powershell"))
            ):
                removed += 1
                continue
            if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                child = [
                    item
                    for item in entry["hooks"]
                    if not (isinstance(item, dict) and _owned(item.get("command")))
                ]
                removed += len(entry["hooks"]) - len(child)
                if child:
                    copy = dict(entry)
                    copy["hooks"] = child
                    retained.append(copy)
                continue
            retained.append(entry)
        if retained:
            hooks[event] = retained
        else:
            hooks.pop(event, None)
    return removed


class LifecycleTargetAdapter(BaseTargetAdapter):
    def __init__(self, spec: LifecycleTargetSpec) -> None:
        self.spec = spec
        self.id = spec.target_id
        self.label = spec.label

    def discover(self) -> TargetDiscovery:
        home = _home(self.spec).absolute()
        executable = next(
            (
                resolved
                for name in (self.spec.executable, *self.spec.extra_executables)
                if (resolved := shutil.which(name)) is not None
            ),
            None,
        )
        detected = home.is_dir() or executable is not None
        return TargetDiscovery(
            self.id,
            self.label,
            detected,
            home=home if detected else None,
            config_dir=home if detected else None,
            detail=(
                f"{self.label} discovered"
                if detected
                else f"{self.label} was not found; install {self.spec.executable} first"
            ),
        )

    def _home(self, context: AdapterContext) -> Path:
        discovery = context.discovery or self.discover()
        if not discovery.detected or discovery.home is None:
            raise AdapterError(discovery.detail or f"{self.label} was not discovered")
        return discovery.home

    def _integration_dir(self, context: AdapterContext) -> Path:
        return context.paths.integrations_dir / self.id

    def _config_path(self, context: AdapterContext) -> Path:
        return self._integration_dir(context) / "config.json"

    def _agent_config(self, context: AdapterContext) -> Path:
        return self._home(context) / self.spec.config_name

    def preflight(self, context: AdapterContext) -> dict[str, Any]:
        return {"target": self.id, "discovery": self._discovery(context).as_dict()}

    def _discovery(self, context: AdapterContext) -> TargetDiscovery:
        discovery = context.discovery or self.discover()
        if not discovery.detected:
            raise AdapterError(discovery.detail or f"{self.label} was not discovered")
        return discovery

    def install(self, context: AdapterContext) -> dict[str, Any]:
        target = self._agent_config(context)
        config_path = self._config_path(context)
        if context.dry_run:
            return {
                "status": "dry_run",
                "config": str(config_path),
                "agent_config": str(target),
            }
        ensure_private_dir(self._integration_dir(context))
        previous = _read_object(config_path) if config_path.is_file() else {}
        source_instance_id = previous.get("source_instance_id")
        if not isinstance(source_instance_id, str) or not source_instance_id:
            source_instance_id = f"{self.id}-{uuid4().hex}"
        runtime = {
            "target": self.id,
            "enabled": bool(context.metadata.get("enabled", True)),
            "endpoint": "http://127.0.0.1:8765",
            "token_file": str(context.paths.data_dir / "local" / "server.token"),
            "memory_space_id": context.config.memory_space_id_for(self.id),
            "source_instance_id": source_instance_id,
            "profile_id": "generation-operational",
            "spool_dir": str(self._integration_dir(context) / "spool"),
            "runtime_command": str(context.paths.bin_link),
            "runtime_state_file": str(context.paths.runtime_state),
            "retrieval_schema_version": 5,
            "heartbeat_seconds": context.config.runtime.heartbeat_seconds,
            "model_residency_mode": context.config.runtime.residency_mode,
            "session_safety_ttl_seconds": (
                context.config.runtime.session_safety_ttl_seconds
            ),
        }
        _write_object(config_path, runtime)
        commands: dict[str, tuple[str, int]] = {}
        for host_event, bridge_event, timeout in self.spec.events:
            parts = _hook_parts(context, self.id, bridge_event, config_path)
            if IS_WINDOWS and self.spec.hook_format == "copilot":
                rendered_command = "& " + " ".join(_ps_quote(part) for part in parts)
            elif IS_WINDOWS and self.id == "claude-code":
                rendered_command = shlex.join(parts)
            else:
                rendered_command = _format_hook_command(parts)
            commands[host_event] = (rendered_command, timeout)
        if self.spec.hook_format == "cline":
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
            set_private_dir_mode(target)
            record_path = self._integration_dir(context) / "installation-record.json"
            previous_record = _read_object(record_path) if record_path.is_file() else {}
            previous_files_value = previous_record.get("files")
            previous_files: Mapping[str, Any] = (
                previous_files_value if isinstance(previous_files_value, dict) else {}
            )
            record: dict[str, Any] = {
                "schema_version": 1,
                "target": self.id,
                "agent_config": str(target),
                "files": {},
            }
            for host_event, bridge_event, _timeout in self.spec.events:
                command, _ = commands[host_event]
                if IS_WINDOWS:
                    script = target / f"{host_event}.ps1"
                    invocation = " ".join(
                        _ps_quote(part)
                        for part in (
                            str(context.paths.bin_link),
                            "integration-hook",
                            "--config",
                            str(config_path),
                            "--event",
                            bridge_event,
                        )
                    )
                    content = f"# managed-by: ledgermind\n& {invocation}\nexit $LASTEXITCODE\n"
                else:
                    script = target / host_event
                    content = (
                        f"#!/usr/bin/env sh\n# managed-by: ledgermind\nexec {command}\n"
                    )
                before = _preserved_before_state(previous_files, script)
                temporary = script.with_name(f".{script.name}.{uuid4().hex}.tmp")
                # PowerShell 5.1 needs a UTF-8 BOM to decode non-ASCII paths.
                temporary.write_text(
                    content, encoding="utf-8-sig" if IS_WINDOWS else "utf-8"
                )
                if not IS_WINDOWS:
                    os.chmod(temporary, 0o700)
                temporary.replace(script)
                record["files"][str(script)] = {
                    "before": before,
                    "after": base64.b64encode(script.read_bytes()).decode("ascii"),
                }
            _write_object(record_path, record)
        else:
            payload = _read_object(target)
            _merge_hooks(payload, self.spec, commands)
            _write_object(target, payload)
            _write_object(
                self._integration_dir(context) / "installation-record.json",
                {"schema_version": 1, "target": self.id, "agent_config": str(target)},
            )
        return {
            "status": "passed",
            "config": str(config_path),
            "agent_config": str(target),
            "hooks": sorted(commands),
        }

    def configure(self, context: AdapterContext) -> dict[str, Any]:
        return self.install(context)

    def register_hooks(self, context: AdapterContext) -> dict[str, Any]:
        return self.install(context)

    def verify(self, context: AdapterContext) -> dict[str, Any]:
        config_path = self._config_path(context)
        agent_config = self._agent_config(context)
        if self.spec.hook_format == "cline":
            if not config_path.is_file() or not agent_config.is_dir():
                raise AdapterError(f"{self.label} integration files are missing")
            actual = 0
            for host_event, _, _ in self.spec.events:
                script = agent_config / (
                    f"{host_event}.ps1" if IS_WINDOWS else host_event
                )
                if (
                    script.is_file()
                    and (IS_WINDOWS or os.access(script, os.X_OK))
                    # utf-8-sig tolerates the BOM written for PowerShell 5.1.
                    and "integration-hook" in script.read_text(encoding="utf-8-sig")
                ):
                    actual += 1
            expected = len(self.spec.events)
            if actual != expected:
                raise AdapterError(
                    f"{self.label} requires {expected} LedgerMind hooks, found {actual}"
                )
            return {"status": "passed", "hooks": actual}

        if not config_path.is_file() or not agent_config.is_file():
            raise AdapterError(f"{self.label} integration files are missing")
        serialized = json.dumps(_read_object(agent_config), ensure_ascii=False)
        expected = len(self.spec.events)
        actual = serialized.count("integration-hook")
        if actual != expected:
            raise AdapterError(
                f"{self.label} requires {expected} LedgerMind hooks, found {actual}"
            )
        result: dict[str, Any] = {"status": "passed", "hooks": actual}
        if self.id == "codex":
            result["activation_required"] = (
                "Review and trust LedgerMind hooks with /hooks"
            )
        return result

    def repair(self, context: AdapterContext) -> dict[str, Any]:
        return self.install(context)

    def uninstall(
        self, context: AdapterContext, *, purge: bool = False
    ) -> dict[str, Any]:
        target = self._agent_config(context)
        integration_dir = self._integration_dir(context)
        if self.spec.hook_format == "cline":
            record_path = integration_dir / "installation-record.json"
            record = (
                _read_object(record_path) if record_path.is_file() else {"files": {}}
            )
            restored, skipped = _restore_recorded_files(record)
            if purge and integration_dir.exists():
                shutil.rmtree(integration_dir)
            else:
                (integration_dir / "config.json").unlink(missing_ok=True)
                record_path.unlink(missing_ok=True)
            return {
                "status": "passed",
                "removed_hooks": restored,
                "skipped_user_changes": skipped,
            }

        removed = 0
        if target.is_file():
            payload = _read_object(target)
            removed = _remove_hooks(payload, self.spec)
            _write_object(target, payload)
        if purge and integration_dir.exists():
            shutil.rmtree(integration_dir)
        else:
            (integration_dir / "config.json").unlink(missing_ok=True)
            (integration_dir / "installation-record.json").unlink(missing_ok=True)
        return {"status": "passed", "removed_hooks": removed}

    def runtime_environment(self, context: AdapterContext) -> dict[str, str]:
        key = f"LEDGERMIND_{self.id.upper().replace('-', '_')}_CONFIG"
        return {
            key: str(self._config_path(context)),
            "LEDGERMIND_RUNTIME_ENDPOINT": "http://127.0.0.1:8765",
        }


PLUGIN_SPECS = (
    LifecycleTargetSpec(
        "opencode",
        "OpenCode",
        "opencode",
        "OPENCODE_CONFIG_DIR",
        (".config", "opencode"),
        "opencode.json",
        (),
    ),
    LifecycleTargetSpec(
        "kilocode",
        "Kilo Code",
        "kilo",
        "KILO_CONFIG_DIR",
        (".config", "kilo"),
        "kilo.json",
        (),
        extra_executables=("kilocode",),
    ),
    LifecycleTargetSpec(
        "openclaw",
        "OpenClaw",
        "openclaw",
        "OPENCLAW_HOME",
        (".openclaw",),
        "openclaw.json",
        (),
    ),
)


class PluginTargetAdapter(LifecycleTargetAdapter):
    """Install a signed local JavaScript plugin and its private bridge config."""

    def _payload(self, context: AdapterContext) -> Path:
        if context.bundle_root is None:
            raise AdapterError(
                f"signed {self.label} payload is missing from platform bundle"
            )
        payload = context.bundle_root / "integrations" / self.id / "plugin"
        if not payload.is_dir() and self.id == "kilocode":
            payload = context.bundle_root / "integrations" / "opencode" / "plugin"
        if not payload.is_dir():
            raise AdapterError(
                f"signed {self.label} payload is missing from platform bundle"
            )
        return payload

    def _plugin_root(self, context: AdapterContext) -> Path:
        home = self._home(context)
        if self.id in {"opencode", "kilocode"}:
            return home / "plugins"
        return home / "extensions" / "ledgermind-memory"

    def _write_runtime_config(self, context: AdapterContext) -> Path:
        integration_dir = self._integration_dir(context)
        ensure_private_dir(integration_dir)
        path = self._config_path(context)
        previous = _read_object(path) if path.is_file() else {}
        source_instance_id = previous.get("source_instance_id")
        if not isinstance(source_instance_id, str) or not source_instance_id:
            source_instance_id = f"{self.id}-{uuid4().hex}"
        _write_object(
            path,
            {
                "target": self.id,
                "enabled": bool(context.metadata.get("enabled", True)),
                "endpoint": "http://127.0.0.1:8765",
                "token_file": str(context.paths.data_dir / "local" / "server.token"),
                "memory_space_id": context.config.memory_space_id_for(self.id),
                "source_instance_id": source_instance_id,
                "profile_id": "generation-operational",
                "spool_dir": str(integration_dir / "spool"),
                "runtime_command": str(context.paths.bin_link),
                "runtime_state_file": str(context.paths.runtime_state),
                "retrieval_schema_version": 5,
                "heartbeat_seconds": context.config.runtime.heartbeat_seconds,
                "model_residency_mode": context.config.runtime.residency_mode,
                "session_safety_ttl_seconds": (
                    context.config.runtime.session_safety_ttl_seconds
                ),
            },
        )
        return path

    @staticmethod
    def _record(path: Path) -> dict[str, Any]:
        return _record_file_state(path)

    def install(self, context: AdapterContext) -> dict[str, Any]:
        payload = self._payload(context)
        plugin_root = self._plugin_root(context)
        config_path = self._config_path(context)
        if context.dry_run:
            return {
                "status": "dry_run",
                "plugin_root": str(plugin_root),
                "config": str(config_path),
            }
        config_path = self._write_runtime_config(context)
        plugin_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        record_path = self._integration_dir(context) / "installation-record.json"
        previous_record = _read_object(record_path) if record_path.is_file() else {}
        previous_files_value = previous_record.get("files")
        previous_files: Mapping[str, Any] = (
            previous_files_value if isinstance(previous_files_value, dict) else {}
        )
        record: dict[str, Any] = {"schema_version": 1, "target": self.id, "files": {}}
        if self.id in {"opencode", "kilocode"}:
            sources = [payload / "ledgermind.js"]
        else:
            sources = [
                payload / name
                for name in ("index.js", "package.json", "openclaw.plugin.json")
            ]
        sources = [path for path in sources if path.is_file()]
        if not sources:
            raise AdapterError(f"signed {self.label} payload is empty")
        for source in sources:
            relative = source.relative_to(payload)
            destination = plugin_root / (
                "ledgermind.js" if self.id in {"opencode", "kilocode"} else relative
            )
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            before = _preserved_before_state(previous_files, destination)
            content = source.read_text(encoding="utf-8")
            escaped_cmd = json.dumps(str(context.paths.bin_link))[1:-1]
            escaped_cfg = json.dumps(str(config_path))[1:-1]
            content = content.replace("__LEDGERMIND_COMMAND__", escaped_cmd)
            content = content.replace("__LEDGERMIND_CONFIG__", escaped_cfg)
            destination.write_text(content, encoding="utf-8")
            set_private_file_mode(destination)
            record["files"][str(destination)] = {
                "before": before,
                "after": base64.b64encode(destination.read_bytes()).decode("ascii"),
            }
        if self.id == "openclaw":
            agent_config = self._agent_config(context)
            config = _read_object(agent_config)
            plugins = config.setdefault("plugins", {})
            if not isinstance(plugins, dict):
                raise AdapterError("OpenClaw plugins configuration must be an object")
            entries = plugins.setdefault("entries", {})
            if not isinstance(entries, dict):
                raise AdapterError("OpenClaw plugin entries must be an object")
            owned_entry = {
                "enabled": True,
                "hooks": {
                    "allowConversationAccess": True,
                    "allowPromptInjection": True,
                },
            }
            entries["ledgermind-memory"] = owned_entry
            allowed = plugins.setdefault("allow", [])
            if not isinstance(allowed, list):
                raise AdapterError("OpenClaw plugins.allow must be an array")
            already_allowed = "ledgermind-memory" in allowed
            if not already_allowed:
                allowed.append("ledgermind-memory")
            _write_object(agent_config, config)
            record["openclaw_entry"] = owned_entry
            record["openclaw_allow_added"] = bool(
                previous_record.get("openclaw_allow_added") or not already_allowed
            )
        _write_object(record_path, record)
        return {
            "status": "passed",
            "plugin_root": str(plugin_root),
            "config": str(config_path),
        }

    def verify(self, context: AdapterContext) -> dict[str, Any]:
        root = self._plugin_root(context)
        required = (
            (root / "ledgermind.js",)
            if self.id in {"opencode", "kilocode"}
            else (
                root / "index.js",
                root / "package.json",
                root / "openclaw.plugin.json",
            )
        )
        missing = [str(path) for path in required if not path.is_file()]
        if missing or not self._config_path(context).is_file():
            raise AdapterError(
                f"{self.label} integration files are missing: {', '.join(missing)}"
            )
        return {"status": "passed", "plugin_root": str(root)}

    def uninstall(
        self, context: AdapterContext, *, purge: bool = False
    ) -> dict[str, Any]:
        record_path = self._integration_dir(context) / "installation-record.json"
        record = _read_object(record_path) if record_path.is_file() else {"files": {}}
        restored = 0
        skipped = 0
        if self.id == "openclaw":
            agent_config = self._agent_config(context)
            config = _read_object(agent_config)
            plugins = config.get("plugins")
            entries = plugins.get("entries") if isinstance(plugins, dict) else None
            current = (
                entries.get("ledgermind-memory") if isinstance(entries, dict) else None
            )
            if current == record.get("openclaw_entry"):
                assert isinstance(entries, dict)
                entries.pop("ledgermind-memory", None)
                restored += 1
            elif current is not None:
                skipped += 1
            allowed = plugins.get("allow") if isinstance(plugins, dict) else None
            if (
                record.get("openclaw_allow_added")
                and isinstance(plugins, dict)
                and isinstance(allowed, list)
            ):
                filtered_allow = [
                    item for item in allowed if item != "ledgermind-memory"
                ]
                plugins["allow"] = filtered_allow
                restored += len(allowed) - len(filtered_allow)
            _write_object(agent_config, config)
        file_restored, file_skipped = _restore_recorded_files(record)
        restored += file_restored
        skipped += file_skipped
        if purge and self._integration_dir(context).exists():
            shutil.rmtree(self._integration_dir(context))
        else:
            self._config_path(context).unlink(missing_ok=True)
            record_path.unlink(missing_ok=True)
        return {
            "status": "passed",
            "restored": restored,
            "skipped_user_changes": skipped,
        }


__all__ = [
    "PLUGIN_SPECS",
    "SPECS",
    "LifecycleTargetAdapter",
    "LifecycleTargetSpec",
    "PluginTargetAdapter",
]
