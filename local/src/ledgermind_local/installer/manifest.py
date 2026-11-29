"""Signed release manifest models and loading."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .errors import ConfigurationError

# New signed catalogs live under ``components`` on purpose: installers from
# earlier releases validate the manifest with ``extra="forbid"`` and run
# ``ledgermind update`` with that old code, so any new top-level key would make
# every existing installation reject the next release.  Unknown keys inside
# ``components`` are ignored by those installers.
RERANKER_CATALOG_COMPONENT = "reranker_catalog"
GPU_RUNTIME_CATALOG_COMPONENT = "gpu_runtime_catalog"


def _component_entries(
    components: dict[str, dict[str, Any]], name: str, key: str
) -> list[dict[str, Any]]:
    component = components.get(name)
    if not isinstance(component, dict):
        return []
    entries = component.get(key)
    if not isinstance(entries, list):
        return []
    return [dict(entry) for entry in entries if isinstance(entry, dict)]


class ArtifactRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    signature: str | None = None
    platform: str
    minimum_glibc: str | None = None
    component_compatibility: dict[str, Any] = Field(default_factory=dict)


class PlatformRelease(BaseModel):
    model_config = ConfigDict(extra="forbid")

    installer: ArtifactRecord
    bundle: ArtifactRecord


class InstallManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(ge=1)
    release_version: str = Field(min_length=1)
    published_at: str
    public_key_fingerprint: str = Field(min_length=1)
    platforms: dict[str, PlatformRelease]
    components: dict[str, dict[str, Any]] = Field(default_factory=dict)
    embedding_catalog: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def reranker_catalog(self) -> list[dict[str, Any]]:
        """Signed local reranker models (empty for releases without one)."""

        return _component_entries(
            self.components, RERANKER_CATALOG_COMPONENT, "models"
        )

    @property
    def gpu_runtime_catalog(self) -> list[dict[str, Any]]:
        """Signed, hash-pinned GPU runtime wheel sets provisioned at install time."""

        return _component_entries(
            self.components, GPU_RUNTIME_CATALOG_COMPONENT, "runtimes"
        )

    def gpu_runtime_entry(self, runtime_id: str, device: str) -> dict[str, Any]:
        for entry in self.gpu_runtime_catalog:
            if entry.get("runtime_id") == runtime_id and entry.get("device") == device:
                return dict(entry)
        raise ConfigurationError(
            f"this release has no signed {device} GPU runtime: {runtime_id}"
        )

    def platform(self, platform: str) -> PlatformRelease:
        try:
            return self.platforms[platform]
        except KeyError as exc:
            raise ConfigurationError(
                f"release does not support platform {platform}"
            ) from exc

    def catalog_entry(self, catalog_id: str) -> dict[str, Any]:
        for entry in self.embedding_catalog:
            if entry.get("id") == catalog_id:
                return dict(entry)
        raise ConfigurationError(
            f"embedding model is not in the signed catalog: {catalog_id}"
        )

    def reranker_catalog_entry(self, catalog_id: str) -> dict[str, Any]:
        for entry in self.reranker_catalog:
            if entry.get("id") == catalog_id:
                return dict(entry)
        raise ConfigurationError(
            f"reranker model is not in the signed catalog: {catalog_id}"
        )


def load_manifest(path: str | Path) -> InstallManifest:
    target = Path(path).expanduser()
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
        return InstallManifest.model_validate(payload)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise ConfigurationError(f"invalid install manifest: {target}") from exc


def dump_manifest(manifest: InstallManifest, path: str | Path) -> None:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            manifest.model_dump(mode="json"),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


__all__ = [
    "GPU_RUNTIME_CATALOG_COMPONENT",
    "RERANKER_CATALOG_COMPONENT",
    "ArtifactRecord",
    "InstallManifest",
    "PlatformRelease",
    "dump_manifest",
    "load_manifest",
]
