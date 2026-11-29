"""Repair release links, permissions, and Hermes hooks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config_writer import (
    ensure_runtime_tokens,
    load_installer_config,
    write_installer_config,
    write_local_config,
    write_local_profiles,
)
from ..embeddings.runtime_install import runtime_site_packages
from ..models import InstallerConfig
from ..paths import InstallerPaths
from ..reranker.readiness import reranker_readiness
from ..reranker.validation import validate_static
from ..targets.base import AdapterContext
from ..targets.registry import get_target_adapter
from .common import install_bin_link
from .doctor import doctor


def _local_artifacts_missing(config: InstallerConfig, paths: InstallerPaths) -> bool:
    """True when a configured local model lost its weights or runtime."""

    local_embedding = config.embedding.local if config.embedding.mode == "local" else None
    if local_embedding is not None and local_embedding.model_path is None:
        model = local_embedding.model_storage_path
        runtime = local_embedding.runtime_path
        if (
            not model
            or not Path(model).expanduser().is_dir()
            or not runtime
            or not runtime_site_packages(runtime).is_dir()
        ):
            return True
    if config.reranker.mode == "local":
        return bool(reranker_readiness(config, paths)["status"] == "missing-artifacts")
    return False


def repair(*, paths: InstallerPaths, dry_run: bool = False) -> dict[str, Any]:
    if not paths.config_file.is_file():
        raise RuntimeError("LedgerMind configuration is missing")
    config = load_installer_config(paths.config_file)
    if not paths.current_link.exists():
        raise RuntimeError("current release symlink is missing")
    # Invalid local model combinations are refused before anything changes.
    validate_static(config)
    if dry_run:
        return {"status": "dry_run", "current": str(paths.current_link)}
    install_bin_link(paths)
    local_models: dict[str, Any] = {}
    if _local_artifacts_missing(config, paths):
        from .install import provision_local_models

        config, local_models = provision_local_models(config, paths)
        write_installer_config(config, paths, preserve_provider_credentials=True)
    ensure_runtime_tokens(
        paths,
        include_local_embedding=(
            config.embedding.mode == "local" or config.reranker.mode == "local"
        ),
    )
    local_config_path = write_local_config(config, paths)
    local_profiles = write_local_profiles(config, paths)
    integrations: dict[str, Any] = {}
    for selected in config.integrations:
        adapter = get_target_adapter(selected.id)
        discovery = adapter.discover()
        if not discovery.detected:
            integrations[selected.id] = {
                "status": "failed",
                "error": discovery.detail or "agent was not discovered",
            }
            continue
        context = AdapterContext(
            config=config,
            paths=paths,
            discovery=discovery,
            bundle_root=paths.current_link,
            metadata={"enabled": selected.enabled},
        )
        integrations[selected.id] = adapter.repair(context)
    # Repair is a local filesystem/runtime operation. Provider availability is
    # orthogonal and probing it here would add billable calls and make repair
    # fail during an unrelated upstream outage.
    doctor_report = doctor(paths=paths, probe_providers=False)
    verified = sum(
        1
        for item in integrations.values()
        if isinstance(item, dict) and item.get("status") == "passed"
    )
    return {
        "status": (
            "passed"
            if doctor_report.get("status") == "passed" and verified == len(integrations)
            else "failed"
        ),
        "doctor": doctor_report,
        "local_models": local_models,
        "local_config": str(local_config_path),
        "local_profiles": local_profiles,
        "integrations": integrations,
        "current": str(paths.current_link),
        "readiness": {
            "platform": doctor_report.get("platform", "linux"),
            "core": doctor_report.get("status", "unknown"),
            "generation": "preserved-not-probed",
            "embeddings": "preserved-not-probed",
            "smoke_test": doctor_report.get("smoke_test", {}).get("status", "unknown"),
            "reranker": reranker_readiness(config, paths)["readiness"],
            "agents": f"{verified}/{len(integrations)} verified",
            "memory_mode": config.memory_mode,
        },
    }


__all__ = ["repair"]
