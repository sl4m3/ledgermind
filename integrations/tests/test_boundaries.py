from __future__ import annotations

import ast
from pathlib import Path

import pytest
from ledgermind_integrations.host_hook_timeouts import HOST_HOOK_TIMEOUTS, host_hook_events

SRC = Path(__file__).resolve().parents[1] / "src"
LOCAL_LIFECYCLE = (
    Path(__file__).resolve().parents[2]
    / "local"
    / "src"
    / "ledgermind_local"
    / "installer"
    / "targets"
    / "lifecycle.py"
)
# Field order of ledgermind_local.installer.targets.lifecycle.LifecycleTargetSpec.
_LOCAL_SPEC_FIELDS = (
    "target_id",
    "label",
    "executable",
    "env_home",
    "default_home",
    "config_name",
    "events",
)


def test_integration_package_does_not_import_core_or_local() -> None:
    forbidden = ("ledgermind_core", "ledgermind_local")
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        modules = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.append(node.module)
        assert not any(
            module == prefix or module.startswith(prefix + ".")
            for module in modules
            for prefix in forbidden
        ), path


def test_packaging_declares_no_local_or_core_dependency() -> None:
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert "ledgermind-core" not in pyproject
    assert "ledgermind-local" not in pyproject


def test_integrations_has_no_semantic_model_provider_call() -> None:
    forbidden_modules = {"openai", "anthropic", "litellm"}
    forbidden_call_names = {
        "chat_completion",
        "complete_chat",
        "create_embedding",
        "embed_texts",
        "generate_json",
    }
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] not in forbidden_modules for alias in node.names), path
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden_modules, path
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_call_names, path


def _local_spec_events(source: str) -> dict[str, tuple[tuple[str, str, int], ...]]:
    """Read target -> (host event, bridge event, timeout) rows from Local SPECS by parsing it."""
    tree = ast.parse(source)
    specs = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "SPECS" for target in node.targets)
    ]
    assert len(specs) == 1, "Local lifecycle.py must assign SPECS exactly once"
    rows: dict[str, tuple[tuple[str, str, int], ...]] = {}
    for entry in specs[0].elts:
        assert isinstance(entry, ast.Call), "every Local SPECS entry is a LifecycleTargetSpec call"
        fields = dict(zip(_LOCAL_SPEC_FIELDS, entry.args))
        fields.update({keyword.arg: keyword.value for keyword in entry.keywords if keyword.arg})
        rows[ast.literal_eval(fields["target_id"])] = ast.literal_eval(fields["events"])
    return rows


def test_local_lifecycle_specs_match_the_host_hook_table() -> None:
    # Local keeps its own SPECS literal and is read as text: importing it would cross the boundary.
    if not LOCAL_LIFECYCLE.is_file():
        pytest.skip("ledgermind-local is not part of this checkout")
    local = _local_spec_events(LOCAL_LIFECYCLE.read_text(encoding="utf-8"))
    assert local == {target: host_hook_events(target) for target in HOST_HOOK_TIMEOUTS}
