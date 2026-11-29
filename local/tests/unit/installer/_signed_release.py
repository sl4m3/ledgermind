"""Signed release fixtures shared by the installer update tests.

Test modules in this directory import each other by module name, so this file is
imported as ``_signed_release``.  It holds helpers only, no tests.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from ledgermind_local.installer.preflight import platform_id


def target_release(
    *,
    version: str = "5.0.6",
    gpu_reranker: bool = True,
    minimum_glibc: str | None = None,
) -> dict[str, Any]:
    """Signed target release for this platform, with or without a GPU reranker."""

    artifact: dict[str, Any] = {
        "url": "ledgermind-target.tar.zst",
        "size": 1,
        "sha256": "0" * 64,
        "platform": platform_id(),
        "minimum_glibc": minimum_glibc,
    }
    components: dict[str, Any] = {
        "gpu_runtime_catalog": {
            "schema_version": 1,
            "runtimes": [
                {"runtime_id": "torch-gpu", "device": device, "wheels": []}
                for device in ("cuda", "rocm")
            ],
        }
    }
    if gpu_reranker:
        components["reranker_catalog"] = {
            "schema_version": 1,
            "models": [
                {
                    "id": "qwen3-reranker-0.6b",
                    "runtime_id": "torch-gpu",
                    "devices": ["cuda", "rocm"],
                }
            ],
        }
    return {
        "schema_version": 1,
        "release_version": version,
        "published_at": "2026-11-28T00:00:00Z",
        "public_key_fingerprint": "fingerprint",
        "platforms": {platform_id(): {"installer": artifact, "bundle": artifact}},
        "components": components,
    }


def write_signed_manifest(
    directory: Path, payload: dict[str, Any], key: Ed25519PrivateKey
) -> Path:
    """Write install-manifest.json and its signature as a release publishes them."""

    directory.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, indent=2).encode("utf-8")
    manifest = directory / "install-manifest.json"
    manifest.write_bytes(body)
    (directory / "install-manifest.sig").write_bytes(key.sign(body))
    return manifest


def raw_public_key(key: Ed25519PrivateKey) -> bytes:
    """Raw 32-byte public key, as ``update(public_key=...)`` accepts it."""

    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
