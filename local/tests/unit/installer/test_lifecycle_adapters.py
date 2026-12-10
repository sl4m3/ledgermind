from __future__ import annotations

import json
from pathlib import Path

import pytest

from ledgermind_local.installer.models import (
    EmbeddingApiConfig,
    EmbeddingConfig,
    GenerationConfig,
    InstallerConfig,
    IntegrationConfig,
)
from ledgermind_local.installer.paths import InstallerPaths
from ledgermind_local.installer.targets.base import AdapterContext
from ledgermind_local.installer.targets.lifecycle import (
    PLUGIN_SPECS,
    SPECS,
    LifecycleTargetAdapter,
    PluginTargetAdapter,
)
from ledgermind_local.installer.targets.registry import target_ids


def _config() -> InstallerConfig:
    return InstallerConfig(
        semantic_language="en",
        generation=GenerationConfig(
            endpoint="https://provider.example/v1",
            token="token",
            model="model",
        ),
        embedding=EmbeddingConfig(
            mode="api",
            api=EmbeddingApiConfig(
                endpoint="https://provider.example/v1",
                token="token",
                model="embedding",
                dimensions=3,
            ),
        ),
    )


def _seed_user_hook(config_path: Path, hook_format: str) -> None:
    if hook_format == "cline":
        config_path.mkdir(parents=True, exist_ok=True)
        (config_path / "CustomHook").write_text("#!/bin/sh\necho user-hook\n", encoding="utf-8")
        return
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if hook_format == "kiro":
        payload: dict[str, object] = {
            "version": "v1",
            "hooks": [
                {
                    "name": "user-hook",
                    "trigger": "PreToolUse",
                    "action": {"type": "command", "command": "user-hook"},
                }
            ],
        }
    elif hook_format == "antigravity":
        payload = {
            "user-hook": {
                "PreInvocation": [{"type": "command", "command": "user-hook"}]
            }
        }
    elif hook_format == "copilot":
        payload = {
            "version": 1,
            "hooks": {"userPromptSubmitted": [{"type": "command", "bash": "user-hook"}]},
        }
    elif hook_format in {"cursor", "windsurf"}:
        payload = {"hooks": {"user": [{"command": "user-hook"}]}}
    else:
        payload = {
            "hooks": {
                "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "user-hook"}]}]
            }
        }
    config_path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.target_id)
def test_command_adapter_preserves_user_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spec
) -> None:
    home = tmp_path / spec.target_id
    home.mkdir()
    monkeypatch.setenv(spec.env_home, str(home))
    config_path = home / spec.config_name
    _seed_user_hook(config_path, spec.hook_format)
    adapter = LifecycleTargetAdapter(spec)
    context = AdapterContext(
        config=_config(),
        paths=InstallerPaths(home_override=tmp_path / "install"),
        discovery=adapter.discover(),
    )

    adapter.install(context)
    assert adapter.verify(context)["status"] == "passed"
    runtime_config = context.paths.integrations_dir / spec.target_id / "config.json"
    first_instance = json.loads(runtime_config.read_text(encoding="utf-8"))[
        "source_instance_id"
    ]
    adapter.repair(context)
    assert json.loads(runtime_config.read_text(encoding="utf-8"))[
        "source_instance_id"
    ] == first_instance

    if spec.hook_format == "cline":
        assert (config_path / "CustomHook").is_file()
        assert "user-hook" in (config_path / "CustomHook").read_text(encoding="utf-8")
        for host_event, _, _ in spec.events:
            script = config_path / host_event
            assert script.is_file()
            assert "integration-hook" in script.read_text(encoding="utf-8")
    else:
        installed = config_path.read_text(encoding="utf-8")
        assert "user-hook" in installed
        assert installed.count("integration-hook") == len(spec.events)
        payload = json.loads(installed)
        if spec.target_id == "codex":
            prompt_handler = payload["hooks"]["UserPromptSubmit"][-1]["hooks"][0]
            stop_handler = payload["hooks"]["Stop"][-1]["hooks"][0]
            assert prompt_handler["timeout"] == 60
            assert stop_handler["timeout"] == 600
            assert stop_handler["async"] is True
        elif spec.target_id == "antigravity":
            assert "ledgermind" in payload
            assert payload["ledgermind"]["PreToolUse"][0]["matcher"] == "*"
            assert payload["ledgermind"]["PreInvocation"][0]["type"] == "command"
        elif spec.target_id == "cursor":
            assert payload["version"] == 1
            assert "command" in payload["hooks"]["beforeSubmitPrompt"][-1]
        elif spec.target_id == "copilot":
            assert payload["version"] == 1
            assert "bash" in payload["hooks"]["userPromptSubmitted"][-1]
        elif spec.target_id == "kiro":
            assert payload["version"] == "v1"
            assert isinstance(payload["hooks"], list)

    adapter.uninstall(context)
    if spec.hook_format == "cline":
        assert "user-hook" in (config_path / "CustomHook").read_text(encoding="utf-8")
        for host_event, _, _ in spec.events:
            assert not (config_path / host_event).exists()
    else:
        restored = config_path.read_text(encoding="utf-8")
        assert "user-hook" in restored
        assert "integration-hook" not in restored


@pytest.mark.parametrize("owned_only", [True, False])
def test_windsurf_install_removes_stale_owned_plain_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owned_only: bool
) -> None:
    spec = next(item for item in SPECS if item.target_id == "windsurf")
    home = tmp_path / spec.target_id
    home.mkdir()
    monkeypatch.setenv(spec.env_home, str(home))
    config_path = home / spec.config_name
    plain_entries: list[dict[str, object]] = [
        {
            "command": (
                "ledgermind integration-hook --event post_cascade_response"
            ),
            "show_output": False,
        }
    ]
    if not owned_only:
        plain_entries.append({"command": "user-hook"})
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({"hooks": {"post_cascade_response": plain_entries}}),
        encoding="utf-8",
    )
    adapter = LifecycleTargetAdapter(spec)
    context = AdapterContext(
        config=_config(),
        paths=InstallerPaths(home_override=tmp_path / "install"),
        discovery=adapter.discover(),
    )

    adapter.install(context)

    payload = json.loads(config_path.read_text(encoding="utf-8"))
    hooks = payload["hooks"]
    if owned_only:
        assert "post_cascade_response" not in hooks
    else:
        assert hooks["post_cascade_response"] == [{"command": "user-hook"}]
    with_transcript = hooks["post_cascade_response_with_transcript"]
    assert len(with_transcript) == 1
    assert "integration-hook" in with_transcript[0]["command"]
    assert "post_cascade_response_with_transcript" in with_transcript[0]["command"]
    result = adapter.verify(context)
    assert result["status"] == "passed"
    assert result["hooks"] == len(spec.events)


@pytest.mark.parametrize("spec", PLUGIN_SPECS, ids=lambda spec: spec.target_id)
def test_plugin_adapter_installs_signed_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spec
) -> None:
    home = tmp_path / spec.target_id
    home.mkdir()
    monkeypatch.setenv(spec.env_home, str(home))
    bundle_target = "opencode" if spec.target_id == "kilocode" else spec.target_id
    bundle = tmp_path / "bundle" / "integrations" / bundle_target / "plugin"
    bundle.mkdir(parents=True)
    if spec.target_id in {"opencode", "kilocode"}:
        (bundle / "ledgermind.js").write_text(
            'const a="__LEDGERMIND_COMMAND__"; const b="__LEDGERMIND_CONFIG__";',
            encoding="utf-8",
        )
    else:
        for name in ("index.js", "package.json", "openclaw.plugin.json"):
            (bundle / name).write_text(
                '{"path":"__LEDGERMIND_CONFIG__"}' if name.endswith(".json") else 'const p="__LEDGERMIND_CONFIG__";',
                encoding="utf-8",
            )
    adapter = PluginTargetAdapter(spec)
    context = AdapterContext(
        config=_config().model_copy(update={"memory_mode": "shared"}),
        paths=InstallerPaths(home_override=tmp_path / "install"),
        bundle_root=tmp_path / "bundle",
        discovery=adapter.discover(),
    )

    adapter.install(context)
    assert adapter.verify(context)["status"] == "passed"
    runtime_config = context.paths.integrations_dir / spec.target_id / "config.json"
    assert json.loads(runtime_config.read_text(encoding="utf-8"))[
        "memory_space_id"
    ] == "shared-default"
    assert "__LEDGERMIND_CONFIG__" not in "".join(
        path.read_text(encoding="utf-8")
        for path in adapter._plugin_root(context).glob("*")
        if path.is_file()
    )
    if spec.target_id == "openclaw":
        agent_config = home / "openclaw.json"
        payload = json.loads(agent_config.read_text(encoding="utf-8"))
        assert payload["plugins"]["allow"] == ["ledgermind-memory"]
        assert payload["plugins"]["entries"]["ledgermind-memory"]["hooks"] == {
            "allowConversationAccess": True,
            "allowPromptInjection": True,
        }
        adapter.repair(context)
        payload = json.loads(agent_config.read_text(encoding="utf-8"))
        assert payload["plugins"]["allow"] == ["ledgermind-memory"]
        payload["user_setting"] = "keep"
        agent_config.write_text(json.dumps(payload), encoding="utf-8")
        adapter.uninstall(context)
        restored = json.loads(agent_config.read_text(encoding="utf-8"))
        assert restored["user_setting"] == "keep"
        assert "ledgermind-memory" not in restored["plugins"]["entries"]
        assert "ledgermind-memory" not in restored["plugins"]["allow"]
    else:
        adapter.repair(context)
        adapter.uninstall(context)
        assert not (adapter._plugin_root(context) / "ledgermind.js").exists()


def test_registry_exposes_all_supported_clients() -> None:
    assert set(target_ids()) == {
        "hermes",
        "codex",
        "claude-code",
        "opencode",
        "openclaw",
        "antigravity",
        "cursor",
        "copilot",
        "windsurf",
        "kiro",
        "factory-droid",
        "cline",
        "kilocode",
    }


def test_new_targets_are_installable_and_unknown_target_rejected() -> None:
    for target in (
        "antigravity",
        "cursor",
        "copilot",
        "windsurf",
        "kiro",
        "factory-droid",
        "cline",
        "kilocode",
    ):
        assert target in target_ids()
        assert IntegrationConfig.model_validate({"id": target}).id == target
    with pytest.raises(ValueError):
        IntegrationConfig.model_validate({"id": "unknown-agent"})


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.target_id)
def test_command_adapters_use_the_shared_memory_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spec
) -> None:
    home = tmp_path / spec.target_id
    home.mkdir()
    monkeypatch.setenv(spec.env_home, str(home))
    adapter = LifecycleTargetAdapter(spec)
    context = AdapterContext(
        config=_config().model_copy(update={"memory_mode": "shared"}),
        paths=InstallerPaths(home_override=tmp_path / "install"),
        discovery=adapter.discover(),
    )

    adapter.install(context)

    runtime_config = context.paths.integrations_dir / spec.target_id / "config.json"
    assert json.loads(runtime_config.read_text(encoding="utf-8"))[
        "memory_space_id"
    ] == "shared-default"
