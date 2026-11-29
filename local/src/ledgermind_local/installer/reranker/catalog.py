"""Validation of signed local reranker catalog entries."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..errors import ConfigurationError

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
GPU_DEVICES = ("cuda", "rocm")


def _text(value: object, field: str) -> str:
    result = str(value or "").strip()
    if not result:
        raise ConfigurationError(f"reranker catalog entry has no {field}")
    return result


def _safe_relative(value: object, field: str) -> Path:
    relative = Path(str(value or "").strip().replace("\\", "/"))
    if (
        not str(relative)
        or relative.is_absolute()
        or ".." in relative.parts
        or relative == Path(".")
    ):
        raise ConfigurationError(f"reranker catalog contains an unsafe {field}")
    return relative


def canonical_file_url(upstream_model: str, revision: str, name: str) -> str:
    """The only accepted download URL for one file of a pinned HF snapshot."""

    return f"https://huggingface.co/{upstream_model}/resolve/{revision}/{name}"


def validate_catalog_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a normalized copy of a signed reranker catalog entry.

    Every model file must be pinned to the full upstream commit on
    huggingface.co and carry both its size and SHA-256.  Runtime archives and
    runtime hashes are not part of the catalog: the GPU runtime is provisioned
    from the separately signed GPU runtime catalog.
    """

    if not isinstance(entry, dict):
        raise ConfigurationError("reranker catalog entry is invalid")
    catalog_id = _text(entry.get("id"), "id")
    runtime_id = _text(entry.get("runtime_id"), "runtime id")
    if "runtime_sha256" in entry:
        raise ConfigurationError(
            "reranker catalog must not carry runtime archives; GPU runtimes are "
            "provisioned from the signed GPU runtime catalog"
        )
    devices = entry.get("devices")
    if not isinstance(devices, (list, tuple)) or not devices:
        raise ConfigurationError("reranker catalog entry has no devices")
    devices = [str(device).strip() for device in devices if str(device).strip()]
    if not devices or any(device not in GPU_DEVICES for device in devices):
        raise ConfigurationError("reranker catalog devices must be cuda and/or rocm")
    upstream_model = _text(entry.get("upstream_model"), "upstream model")
    if not _REPO_RE.fullmatch(upstream_model):
        raise ConfigurationError("reranker catalog upstream model is invalid")
    revision = _text(entry.get("upstream_revision"), "upstream revision")
    if not _REVISION_RE.fullmatch(revision):
        raise ConfigurationError(
            "reranker catalog upstream revision must be a full commit hash"
        )
    snapshot = _safe_relative(entry.get("snapshot_path"), "snapshot path")
    if snapshot.name != revision or snapshot.parent.name != "snapshots":
        raise ConfigurationError(
            "reranker catalog snapshot_path must be snapshots/<revision>"
        )
    files = entry.get("files")
    if not isinstance(files, list) or not files:
        raise ConfigurationError("reranker catalog entry has no signed files")
    prefix = f"{snapshot.as_posix()}/"
    normalized_files: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in files:
        if not isinstance(record, dict):
            raise ConfigurationError("reranker catalog contains an invalid file record")
        name = _safe_relative(record.get("name"), "model file path").as_posix()
        if not name.startswith(prefix):
            raise ConfigurationError(
                "reranker catalog files must use the snapshots/<revision> prefix"
            )
        relative = name[len(prefix) :]
        if relative.startswith(".cache/") or relative in seen:
            raise ConfigurationError(f"reranker catalog file is not allowed: {relative}")
        seen.add(relative)
        url = _text(record.get("url"), "model file URL")
        if url != canonical_file_url(upstream_model, revision, relative):
            raise ConfigurationError(
                f"reranker model file URL is not the pinned huggingface.co URL: {relative}"
            )
        size = record.get("size")
        sha = str(record.get("sha256") or "")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ConfigurationError("signed reranker catalog requires a file size")
        if not _SHA256_RE.fullmatch(sha):
            raise ConfigurationError(
                "signed reranker catalog requires a SHA-256 digest"
            )
        normalized_files.append(
            {"name": name, "url": url, "size": size, "sha256": sha.lower()}
        )
    for required in ("config.json", "tokenizer.json", "model.safetensors"):
        if required not in seen:
            raise ConfigurationError(f"reranker catalog is missing {required}")
    return {
        **entry,
        "id": catalog_id,
        "runtime_id": runtime_id,
        "devices": devices,
        "upstream_model": upstream_model,
        "upstream_revision": revision,
        "snapshot_path": snapshot.as_posix(),
        "files": normalized_files,
    }


__all__ = ["GPU_DEVICES", "canonical_file_url", "validate_catalog_entry"]
