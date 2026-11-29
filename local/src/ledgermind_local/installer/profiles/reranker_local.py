"""Compute installer-owned paths for the local GPU reranker."""

from __future__ import annotations

from typing import Any

from ..gpu_runtime import runtime_root
from ..models import RerankerLocalConfig
from ..paths import InstallerPaths
from ..reranker.catalog import GPU_DEVICES, validate_catalog_entry


def build_local_reranker_plan(
    config: RerankerLocalConfig,
    catalog_entry: dict[str, Any],
    paths: InstallerPaths,
    *,
    device: str,
) -> dict[str, Any]:
    """Resolve a signed catalog entry into concrete model/runtime paths.

    ``device`` is the already resolved GPU (see
    ``installer.reranker.validation.resolve_local_devices``).
    """

    entry = validate_catalog_entry(catalog_entry)
    catalog_id = str(config.catalog_id or entry["id"])
    if catalog_id != entry["id"]:
        raise ValueError("local reranker catalog entry does not match config")
    if device not in GPU_DEVICES or device not in entry["devices"]:
        raise ValueError(f"local reranker does not support device: {device}")
    model_dir = paths.models_dir / catalog_id
    snapshot = entry["snapshot_path"]
    return {
        "catalog_id": catalog_id,
        "device": device,
        "model_id": catalog_id,
        "model_storage_path": str(model_dir),
        "model_path": str(model_dir / snapshot),
        "snapshot_path": snapshot,
        "upstream_model": entry.get("upstream_model"),
        "upstream_revision": entry.get("upstream_revision"),
        "runtime_id": entry["runtime_id"],
        "runtime_path": str(runtime_root(paths, entry["runtime_id"], device)),
        "files": entry["files"],
        "download_bytes": sum(int(record["size"]) for record in entry["files"]),
        "license": entry.get("license"),
    }


__all__ = ["build_local_reranker_plan"]
