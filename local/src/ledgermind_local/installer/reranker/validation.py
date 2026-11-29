"""Single source of truth for local embedding/reranker combinations.

Embeddings and the reranker are independent.  Embeddings are required and run
through the API, on local CPU, or on a local GPU (cuda/rocm).  The reranker is
optional and runs through the API, on a local GPU (cuda/rocm), or is disabled.
The local reranker never runs on CPU.  The only rule between the two local
models: when both run on a GPU, they use the same device.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from platform import libc_ver
from typing import Any

from ..errors import ConfigurationError
from ..hardware import Device, detect_devices
from ..manifest import InstallManifest
from ..models import InstallerConfig, RerankerLocalConfig
from ..preflight import check_minimum_glibc, platform_id

GPU_DEVICES = ("cuda", "rocm")

LEGACY_CPU_RERANKER = "LEGACY_CPU_RERANKER"
LEGACY_ENABLED = "LEGACY_ENABLED"
NO_GPU = "NO_GPU"
UNSUPPORTED_RELEASE_RERANKER = "UNSUPPORTED_RELEASE_RERANKER"
ROLLBACK_GPU_BLOCKED = "ROLLBACK_GPU_BLOCKED"
MIXED_GPU_DEVICES = "MIXED_GPU_DEVICES"

MESSAGES: dict[str, str] = {
    LEGACY_CPU_RERANKER: (
        "reranker device=cpu is not supported; switch to cuda/rocm or set "
        "reranker.mode=disabled"
    ),
    LEGACY_ENABLED: (
        "legacy reranker.enabled is not migrated; reconfigure with ledgermind "
        "configure --config <new.json> then ledgermind doctor"
    ),
    NO_GPU: (
        "reranker requires a GPU (cuda or rocm); disable the reranker or use the "
        "API reranker"
    ),
    UNSUPPORTED_RELEASE_RERANKER: (
        "this release has no local GPU reranker artifact; select the API reranker "
        "or a signed release with a GPU reranker"
    ),
    ROLLBACK_GPU_BLOCKED: (
        "rollback to a CPU-only reranker release is blocked while "
        "reranker.mode=local; reconfigure first"
    ),
    MIXED_GPU_DEVICES: (
        "embeddings and reranker must use the same GPU device when both are local"
    ),
}

DEFAULT_REMEDIATION = (
    "edit the configuration or run `ledgermind configure --config <new.json>`, "
    "then `ledgermind doctor`"
)

# Codes whose fix differs from DEFAULT_REMEDIATION.  The legacy CPU reranker can
# be replaced interactively by ``ledgermind update`` (GPU, API or no reranker).
REMEDIATION: dict[str, str] = {
    LEGACY_CPU_RERANKER: (
        "run `ledgermind update` in a terminal to choose a GPU, API or no reranker "
        "(or `ledgermind install --existing-mode reconfigure`); alternatively edit "
        "the configuration or run `ledgermind configure --config <new.json>`, then "
        "`ledgermind doctor`"
    ),
}


def remediation_for(code: str) -> str:
    """Hint shown with a policy code; codes without their own hint get the default."""

    return REMEDIATION.get(code, DEFAULT_REMEDIATION)


class LocalModelPolicyError(ConfigurationError):
    """A structured, canonical rejection of a local model combination."""

    error_code = "local_model_policy"

    def __init__(self, code: str, *, detail: str | None = None) -> None:
        message = f"{code}: {MESSAGES[code]}"
        if detail:
            message = f"{message} ({detail})"
        super().__init__(
            message, details={"code": code, "remediation": remediation_for(code)}
        )
        self.code = code


@dataclass(frozen=True, slots=True)
class ResolvedLocalDevices:
    """Concrete devices chosen for the local models of one configuration."""

    embedding: str | None
    reranker: str | None

    def as_dict(self) -> dict[str, str | None]:
        return {"embedding": self.embedding, "reranker": self.reranker}


def _available(devices: Iterable[Device]) -> set[str]:
    return {device.kind for device in devices if device.available}


def embedding_supported_devices(
    entry: dict[str, Any] | None, gpu_runtimes: Sequence[dict[str, Any]] = ()
) -> set[str]:
    """CPU devices shipped in the bundle plus GPUs with a signed runtime."""

    if not entry:
        return set()
    supported = {str(device) for device in entry.get("devices", [])}
    gpu_runtime_id = str(entry.get("gpu_runtime_id") or "").strip()
    for device in entry.get("gpu_devices", []) or []:
        device = str(device)
        if device in GPU_DEVICES and any(
            runtime.get("runtime_id") == gpu_runtime_id
            and runtime.get("device") == device
            for runtime in gpu_runtimes
        ):
            supported.add(device)
    return supported


def reranker_supported_devices(
    entry: dict[str, Any] | None, gpu_runtimes: Sequence[dict[str, Any]] = ()
) -> set[str]:
    if not entry:
        return set()
    runtime_id = str(entry.get("runtime_id") or "").strip()
    return {
        str(device)
        for device in entry.get("devices", [])
        if str(device) in GPU_DEVICES
        and any(
            runtime.get("runtime_id") == runtime_id and runtime.get("device") == device
            for runtime in gpu_runtimes
        )
    }


def is_legacy_cpu_installer(config: InstallerConfig) -> bool:
    """Whether a local reranker configuration is a 5.0.x CPU configuration.

    5.0.x resolved an unpinned ``auto`` device to CPU, and every GPU configuration
    written by the installer names a catalog model.  So ``auto`` without
    ``catalog_id`` is legacy too; explicit model/runtime paths need cuda or rocm.
    """

    reranker = config.reranker
    if reranker.mode != "local" or reranker.local is None:
        return False
    local = reranker.local
    if local.device == "cpu":
        return True
    return local.device == "auto" and local.catalog_id is None


def validate_static(config: InstallerConfig) -> None:
    """Reject combinations that are invalid on every host (no hardware probe)."""

    if is_legacy_cpu_installer(config):
        raise LocalModelPolicyError(LEGACY_CPU_RERANKER)
    reranker = config.reranker
    local = reranker.local if reranker.mode == "local" else None
    embedding_device = (
        config.embedding.local.device
        if config.embedding.mode == "local" and config.embedding.local is not None
        else None
    )
    if (
        local is not None
        and embedding_device in GPU_DEVICES
        and local.device in GPU_DEVICES
        and local.device != embedding_device
    ):
        raise LocalModelPolicyError(MIXED_GPU_DEVICES)


def _choose(requested: str, candidates: Sequence[str], available: set[str]) -> str | None:
    if requested != "auto":
        return requested if requested in candidates and requested in available else None
    for kind in candidates:
        if kind in available:
            return kind
    return None


def resolve_local_devices(
    config: InstallerConfig,
    *,
    embedding_entry: dict[str, Any] | None = None,
    reranker_entry: dict[str, Any] | None = None,
    gpu_runtimes: Sequence[dict[str, Any]] = (),
    detected: Iterable[Device] | None = None,
) -> ResolvedLocalDevices:
    """Resolve ``auto`` for both local models, then validate the result.

    Embeddings prefer CUDA, then ROCm, then CPU.  The reranker first follows a
    local GPU embedding device, so ``auto``/``auto`` can never produce a mixed
    CUDA/ROCm pair; otherwise it takes the first detected GPU that the signed
    catalog supports.  There is no CPU fallback for the reranker.
    """

    validate_static(config)
    available = _available(detect_devices() if detected is None else detected)
    embedding_device: str | None = None
    if config.embedding.mode == "local" and config.embedding.local is not None:
        supported = embedding_supported_devices(embedding_entry, gpu_runtimes)
        order: list[str] = [
            kind for kind in ("cuda", "rocm", "cpu") if kind in supported
        ]
        embedding_device = _choose(config.embedding.local.device, order, available)
        if embedding_device is None:
            raise ConfigurationError(
                "local embedding device is unavailable or unsupported by this "
                f"release: {config.embedding.local.device}"
            )
    reranker_device: str | None = None
    if config.reranker.mode == "local" and config.reranker.local is not None:
        local = config.reranker.local
        if local.catalog_id is not None:
            supported = reranker_supported_devices(reranker_entry, gpu_runtimes)
            if not supported:
                raise LocalModelPolicyError(UNSUPPORTED_RELEASE_RERANKER)
        else:
            # Explicit model/runtime paths need an explicit GPU (validate_static);
            # without a catalog the configured GPU is trusted.
            supported = set(GPU_DEVICES)
        order = [kind for kind in GPU_DEVICES if kind in supported]
        requested: str = local.device
        if requested == "auto" and embedding_device in GPU_DEVICES:
            requested = embedding_device
        reranker_device = _choose(requested, order, available)
        if reranker_device is None:
            raise LocalModelPolicyError(
                NO_GPU, detail=f"requested={local.device}; detected={sorted(available)}"
            )
    resolved = ResolvedLocalDevices(embedding=embedding_device, reranker=reranker_device)
    validate_resolved(config, resolved)
    return resolved


def validate_resolved(config: InstallerConfig, resolved: ResolvedLocalDevices) -> None:
    if (
        resolved.embedding in GPU_DEVICES
        and resolved.reranker in GPU_DEVICES
        and resolved.embedding != resolved.reranker
    ):
        raise LocalModelPolicyError(MIXED_GPU_DEVICES)
    if config.reranker.mode == "local" and resolved.reranker not in GPU_DEVICES:
        raise LocalModelPolicyError(NO_GPU)


def _target_reranker_entry(
    manifest: InstallManifest, local: RerankerLocalConfig | None
) -> dict[str, Any] | None:
    """Signed reranker entry of the target release, or None if it has none."""

    if local is None or local.catalog_id is None:
        return None
    try:
        return manifest.reranker_catalog_entry(local.catalog_id)
    except ConfigurationError:
        # A release whose catalog lacks this model has no artifact for it.
        return None


def check_release_capabilities(
    config: InstallerConfig,
    manifest: InstallManifest,
    *,
    detected: Iterable[Device] | None = None,
    platform: str | None = None,
) -> ResolvedLocalDevices | None:
    """Check that a signed target release can run ``config`` on this host.

    Only the target manifest and the host are read.  No code of the target
    release runs and nothing is downloaded or changed, so callers can run this
    before the bundle download and before stopping the runtime.  The caller must
    have verified the manifest signature.  ``platform`` defaults to this host's
    platform id; ``detected`` replaces the device probe, which runs at most once.

    Returns the resolved local devices, or None when no local model is configured.
    Raises LocalModelPolicyError for the local model rules (legacy CPU reranker,
    no GPU, release without a GPU reranker), ConfigurationError when the release
    lacks the platform or the embedding model, and UnsupportedPlatformError or
    PreflightError when the host glibc is older than the release requires.
    """

    # Config-only rules come first: they fail for every target release.
    validate_static(config)
    record = manifest.platform(platform if platform is not None else platform_id())
    local_embedding = (
        config.embedding.local if config.embedding.mode == "local" else None
    )
    local_reranker = config.reranker.local if config.reranker.mode == "local" else None
    resolved: ResolvedLocalDevices | None = None
    if local_embedding is not None or local_reranker is not None:
        resolved = resolve_local_devices(
            config,
            embedding_entry=(
                manifest.catalog_entry(local_embedding.catalog_id)
                if local_embedding is not None
                else None
            ),
            reranker_entry=_target_reranker_entry(manifest, local_reranker),
            gpu_runtimes=manifest.gpu_runtime_catalog,
            detected=tuple(detect_devices() if detected is None else detected),
        )
    minimum_glibc = record.bundle.minimum_glibc
    if minimum_glibc is not None:
        libc_name, libc_version = libc_ver()
        check_minimum_glibc(
            minimum_glibc, libc_name=libc_name, libc_version=libc_version
        )
    return resolved


def policy_status(config: InstallerConfig) -> dict[str, Any]:
    """Non-raising structured verdict for doctor/status (no hardware probe)."""

    try:
        validate_static(config)
    except LocalModelPolicyError as exc:
        return {
            "status": "failed",
            "code": exc.code,
            "message": MESSAGES[exc.code],
            "remediation": remediation_for(exc.code),
        }
    return {"status": "passed"}


__all__ = [
    "DEFAULT_REMEDIATION",
    "GPU_DEVICES",
    "LEGACY_CPU_RERANKER",
    "LEGACY_ENABLED",
    "MESSAGES",
    "MIXED_GPU_DEVICES",
    "NO_GPU",
    "REMEDIATION",
    "ROLLBACK_GPU_BLOCKED",
    "UNSUPPORTED_RELEASE_RERANKER",
    "LocalModelPolicyError",
    "ResolvedLocalDevices",
    "check_release_capabilities",
    "embedding_supported_devices",
    "is_legacy_cpu_installer",
    "policy_status",
    "remediation_for",
    "reranker_supported_devices",
    "resolve_local_devices",
    "validate_resolved",
    "validate_static",
]
