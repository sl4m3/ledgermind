"""Transactional install orchestration."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from ...model_defaults import load_model_defaults
from ..config_writer import (
    build_local_config,
    persist_generation_probe,
    resolve_decision_token,
    resolve_provider_tokens,
    resolve_reranker_token,
    write_installer_config,
    write_local_config,
    write_local_profiles,
)
from ..embeddings.model_download import download_model
from ..embeddings.runtime_install import install_runtime, runtime_site_packages
from ..embeddings.verification import (
    verify_local_runtime_inference,
    verify_model_files,
)
from ..errors import ConfigurationError, InstallerError, ProviderProbeError
from ..gpu_runtime import bundle_python, provision_gpu_runtime, site_packages
from ..lock import InstallerLock
from ..manifest import InstallManifest
from ..models import InstallerConfig, RerankerLocalConfig
from ..paths import InstallerPaths
from ..preflight import check_preflight
from ..profiles.embedding_local import build_local_embedding_plan
from ..profiles.probes import (
    probe_embedding_api,
    probe_generation,
    probe_reranker_api,
    probe_resolution_decision,
)
from ..profiles.reranker_local import build_local_reranker_plan
from ..profiles.resolution_decision import build_runtime_profiles
from ..reranker.validation import (
    UNSUPPORTED_RELEASE_RERANKER,
    LocalModelPolicyError,
    ResolvedLocalDevices,
    resolve_local_devices,
    validate_static,
)
from ..reranker.verification import (
    verify_local_reranker_inference,
    verify_reranker_model_files,
)
from ..transaction import InstallTransaction
from ..verify import (
    public_key_from_environment,
    sha256_file,
    verify_artifact_signature,
    verify_bundle_tree,
    verify_file,
)
from .common import (
    fetch_bundle,
    fetch_manifest,
    format_transfer_progress,
    install_bin_link,
    platform_manifest,
    resolve_manifest,
    unpack_bundle,
    verify_manifest_signature,
    with_probed_generation_settings,
    write_install_history,
)
from .doctor import doctor
from .integrations import connect_integration


def _local_catalog_entries(
    config: InstallerConfig, manifest: InstallManifest | None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Signed catalog entries for the configured local models."""

    embedding_entry: dict[str, Any] | None = None
    reranker_entry: dict[str, Any] | None = None
    local_embedding = (
        config.embedding.local if config.embedding.mode == "local" else None
    )
    local_reranker = config.reranker.local if config.reranker.mode == "local" else None
    if local_embedding is None and (
        local_reranker is None or local_reranker.catalog_id is None
    ):
        return None, None
    if manifest is None:
        raise ConfigurationError("local models require a signed install manifest")
    if local_embedding is not None:
        embedding_entry = manifest.catalog_entry(local_embedding.catalog_id)
    if local_reranker is not None and local_reranker.catalog_id is not None:
        if not manifest.reranker_catalog or not manifest.gpu_runtime_catalog:
            raise LocalModelPolicyError(UNSUPPORTED_RELEASE_RERANKER)
        reranker_entry = manifest.reranker_catalog_entry(local_reranker.catalog_id)
    return embedding_entry, reranker_entry


def resolve_install_devices(
    config: InstallerConfig, manifest: InstallManifest | None
) -> ResolvedLocalDevices:
    """Resolve and validate local devices before anything is downloaded."""

    validate_static(config)
    if config.embedding.mode != "local" and config.reranker.mode != "local":
        return ResolvedLocalDevices(embedding=None, reranker=None)
    embedding_entry, reranker_entry = _local_catalog_entries(config, manifest)
    return resolve_local_devices(
        config,
        embedding_entry=embedding_entry,
        reranker_entry=reranker_entry,
        gpu_runtimes=manifest.gpu_runtime_catalog if manifest is not None else (),
    )


def _gpu_runtime_entry_for_embeddings(
    manifest: InstallManifest, entry: dict[str, Any], device: str
) -> dict[str, Any]:
    runtime_id = str(entry.get("gpu_runtime_id") or "").strip()
    if not runtime_id:
        raise ConfigurationError("signed embedding model has no GPU runtime")
    return manifest.gpu_runtime_entry(runtime_id, device)


def _local_download_bytes(
    config: InstallerConfig,
    manifest: InstallManifest,
    resolved: ResolvedLocalDevices,
) -> int:
    """Upper bound of bytes the local models still need, for the disk preflight."""

    total = 0
    embedding_entry, reranker_entry = _local_catalog_entries(config, manifest)
    runtimes: dict[tuple[str, str], dict[str, Any]] = {}
    if embedding_entry is not None:
        total += sum(int(item.get("size") or 0) for item in embedding_entry.get("files", []))
        if resolved.embedding in {"cuda", "rocm"}:
            runtime = _gpu_runtime_entry_for_embeddings(
                manifest, embedding_entry, resolved.embedding
            )
            runtimes[(str(runtime["runtime_id"]), resolved.embedding)] = runtime
    if reranker_entry is not None and resolved.reranker is not None:
        total += sum(int(item.get("size") or 0) for item in reranker_entry.get("files", []))
        runtime = manifest.gpu_runtime_entry(
            str(reranker_entry["runtime_id"]), resolved.reranker
        )
        runtimes[(str(runtime["runtime_id"]), resolved.reranker)] = runtime
    for runtime in runtimes.values():
        # Unpacked wheels are larger than their archives; see gpu_runtime.
        total += int(
            2.5 * sum(int(wheel.get("size") or 0) for wheel in runtime.get("wheels", []))
        )
    return total


def install_plan(
    config: InstallerConfig,
    *,
    paths: InstallerPaths,
    manifest: InstallManifest | None = None,
    resolved: ResolvedLocalDevices | None = None,
) -> dict[str, Any]:
    profiles = build_runtime_profiles(config)
    if resolved is None and manifest is not None:
        resolved = resolve_install_devices(config, manifest)
    if config.embedding.mode == "api" and config.embedding.api is not None:
        profiles.append(
            {
                "profile_id": "embedding-default",
                "slot": "embedding",
                "endpoint": config.embedding.api.endpoint,
                "model": config.embedding.api.model,
                "dimensions": config.embedding.api.dimensions,
            }
        )
    else:
        assert config.embedding.local is not None
        if manifest is None:
            raise ConfigurationError(
                "local embeddings require a signed install manifest"
            )
        entry = manifest.catalog_entry(config.embedding.local.catalog_id)
        local_config = config.embedding.local
        if resolved is not None and resolved.embedding is not None:
            local_config = local_config.model_copy(update={"device": resolved.embedding})
        profiles.append(
            build_local_embedding_plan(
                local_config, _embedding_entry_for_device(entry, local_config.device)
            )
        )
    reranker_plan: dict[str, Any] = config.reranker.model_dump(mode="json")
    if (
        config.reranker.mode == "local"
        and config.reranker.local is not None
        and config.reranker.local.catalog_id is not None
    ):
        if manifest is None:
            raise ConfigurationError(
                "a local reranker requires a signed install manifest"
            )
        reranker_plan["artifacts"] = build_local_reranker_plan(
            config.reranker.local,
            manifest.reranker_catalog_entry(config.reranker.local.catalog_id),
            paths,
            device=str(resolved.reranker if resolved is not None else ""),
        )
    return {
        "integrations": [item.model_dump(mode="json") for item in config.integrations],
        "memory_mode": config.memory_mode,
        "platform": _platform_name(),
        "memory_data_path": config.memory_data_path or str(paths.memory_data_dir),
        "profiles": profiles,
        "reranker": reranker_plan,
        "local_devices": resolved.as_dict() if resolved is not None else None,
        "runtime": config.runtime.model_dump(mode="json"),
        "release_version": manifest.release_version if manifest else None,
        "requires_signed_bundle": True,
    }


def _embedding_entry_for_device(entry: dict[str, Any], device: str) -> dict[str, Any]:
    """Catalog entry whose ``devices`` include a provisioned GPU device."""

    if device in {"cuda", "rocm"} and device in (entry.get("gpu_devices") or []):
        return {**entry, "devices": [*entry.get("devices", []), device]}
    return entry


def _probe_opt_in_reranker_api(
    config: InstallerConfig,
    paths: InstallerPaths,
    report: Callable[[str, str], None],
    *,
    stdin: str | None = None,
) -> dict[str, Any]:
    """Smoke the API reranker before the bundle is downloaded."""

    if config.reranker.mode != "api" or config.reranker.api is None:
        return {}
    api = config.reranker.api
    token = resolve_reranker_token(config, paths, reranker_stdin=stdin)
    if not token:
        raise ConfigurationError("a reranker provider token could not be resolved")
    report("reranker", "Checking reranker API")
    try:
        return probe_reranker_api(api, token=token)
    except (ProviderProbeError, OSError, ValueError, TypeError) as exc:
        raise ConfigurationError(
            f"reranker API preflight failed ({type(exc).__name__}: {exc}); "
            "check its endpoint/model/token or select Core-only ranking"
        ) from exc


def _smoke_code_paths(bundle_path: Path) -> list[Path]:
    """Import path of the signed bundle: Local code first, then its packages."""

    return [bundle_path / "python" / "local", bundle_path / "python" / "site-packages"]


def _provision_shared_gpu_runtime(
    runtime_entry: dict[str, Any],
    *,
    device: str,
    consumer: str,
    paths: InstallerPaths,
    bundle_path: Path,
    report: Callable[[str, str], None],
    provisioned: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    key = (str(runtime_entry.get("runtime_id")), device)
    if key in provisioned:
        return provisioned[key]
    report("gpu-runtime", f"Preparing the {device.upper()} GPU runtime")

    def progress(stage: str, transferred: int, total: int | None) -> None:
        if stage == "download":
            report(
                "gpu-runtime",
                _download_progress(f"{device.upper()} runtime", transferred, total),
            )
        elif stage == "install":
            report("gpu-runtime", f"Installing the {device.upper()} GPU runtime")
        elif stage == "smoke":
            report("gpu-runtime", f"Checking the {device.upper()} GPU runtime")

    try:
        result = provision_gpu_runtime(
            runtime_entry,
            device=device,
            paths=paths,
            python_executable=bundle_python(bundle_path),
            consumer=consumer,
            progress=progress,
            smoke_modules=("torch", "transformers", "sentence_transformers"),
        )
    except InstallerError as exc:
        raise ConfigurationError(f"{device} GPU runtime could not be installed: {exc}") from exc
    provisioned[key] = result
    return result


def _install_local_embeddings(
    config: InstallerConfig,
    *,
    manifest: InstallManifest,
    paths: InstallerPaths,
    bundle_path: Path,
    resolved: ResolvedLocalDevices,
    report: Callable[[str, str], None],
    provisioned: dict[tuple[str, str], dict[str, Any]],
) -> tuple[dict[str, Any] | None, InstallerConfig]:
    if config.embedding.mode != "local" or config.embedding.local is None:
        return None, config
    local = config.embedding.local
    device = str(resolved.embedding or "cpu")
    report("embeddings", f"Preparing the local embedding model ({device})")
    entry = manifest.catalog_entry(local.catalog_id)
    local_plan = build_local_embedding_plan(
        local.model_copy(update={"device": device}),
        _embedding_entry_for_device(entry, device),
    )
    if local.model_path is not None:
        model_path = Path(local.model_path).expanduser()
        if not model_path.is_file():
            raise ConfigurationError(f"custom embedding model is missing: {model_path}")
        catalog_compatibility = entry.get("runtime_compatibility")
        configured_compatibility = config.advanced.custom_runtime_compatibility
        if (
            catalog_compatibility is not None
            and str(catalog_compatibility) != configured_compatibility
        ):
            raise ConfigurationError(
                "custom embedding runtime compatibility does not match catalog"
            )
        expected_digest = config.advanced.custom_model_sha256
        if (
            expected_digest is None
            or sha256_file(model_path).lower() != expected_digest.lower()
        ):
            raise ConfigurationError(
                "custom embedding model SHA-256 does not match configuration"
            )
        local_plan["model"] = {
            "status": "passed",
            "source": "advanced-custom-model",
            "files_checked": 1,
            "sha256": expected_digest,
            "license": entry.get("license"),
        }
    else:
        model_dir = download_model(
            entry,
            paths,
            progress=lambda transferred, total: report(
                "embeddings",
                _download_progress("Embedding model", transferred, total),
            ),
        )
        local_plan["model"] = verify_model_files(model_dir, entry)
        model_path = model_dir
    if device in {"cuda", "rocm"}:
        runtime_entry = _gpu_runtime_entry_for_embeddings(manifest, entry, device)
        gpu = _provision_shared_gpu_runtime(
            runtime_entry,
            device=device,
            consumer="embedding",
            paths=paths,
            bundle_path=bundle_path,
            report=report,
            provisioned=provisioned,
        )
        runtime_path = Path(gpu["runtime_path"])
        runtime_id = str(gpu["runtime_id"])
        packages = site_packages(runtime_path)
        local_plan["gpu_runtime"] = gpu
    else:
        runtime_path = install_runtime(
            entry,
            device=device,
            bundle_root=bundle_path,
            paths=paths,
        )
        runtime_id = str(local_plan["runtime_id"])
        packages = runtime_site_packages(runtime_path)
    local_plan["runtime"] = str(runtime_path)
    report("embeddings", "Checking local embedding inference")
    local_plan["inference_smoke"] = verify_local_runtime_inference(
        python_executable=bundle_python(bundle_path),
        code_paths=_smoke_code_paths(bundle_path),
        runtime_site_packages=packages,
        model_path=model_path,
        device=device,
        dimensions=int(local_plan["dimensions"]),
    )
    effective = config.model_copy(
        update={
            "embedding": config.embedding.model_copy(
                update={
                    "local": local.model_copy(
                        update={
                            "device": device,
                            "model_storage_path": str(model_path),
                            "runtime_id": runtime_id,
                            "runtime_path": str(runtime_path),
                            "dimensions": int(local_plan["dimensions"]),
                        }
                    )
                }
            )
        }
    )
    return local_plan, effective


def _install_local_reranker(
    config: InstallerConfig,
    *,
    manifest: InstallManifest,
    paths: InstallerPaths,
    bundle_path: Path,
    resolved: ResolvedLocalDevices,
    report: Callable[[str, str], None],
    provisioned: dict[tuple[str, str], dict[str, Any]],
) -> tuple[dict[str, Any] | None, InstallerConfig]:
    """Install the local GPU reranker and return its computed paths."""

    local = config.reranker.local
    if config.reranker.mode != "local" or local is None:
        return None, config
    device = str(resolved.reranker or "")
    if local.catalog_id is None:
        # Explicit model/runtime paths (advanced): only verified, never downloaded.
        if not local.model_path or not local.runtime_path:
            raise ConfigurationError("local reranker requires a model and GPU runtime")
        report("reranker", "Checking the configured local GPU reranker")
        smoke = verify_local_reranker_inference(
            python_executable=bundle_python(bundle_path),
            code_paths=_smoke_code_paths(bundle_path),
            runtime_path=local.runtime_path,
            model_path=local.model_path,
            device=device,
            startup_timeout_seconds=local.startup_timeout_seconds,
            score_timeout_seconds=local.score_timeout_seconds,
        )
        return (
            {
                "catalog_id": None,
                "device": device,
                "model_path": local.model_path,
                "runtime_path": local.runtime_path,
                "inference_smoke": smoke,
            },
            config.model_copy(
                update={
                    "reranker": config.reranker.model_copy(
                        update={"local": local.model_copy(update={"device": device})}
                    )
                }
            ),
        )
    entry = manifest.reranker_catalog_entry(local.catalog_id)
    plan = build_local_reranker_plan(local, entry, paths, device=device)
    report("reranker", "Downloading the local reranker model")
    model_dir = download_model(
        entry,
        paths,
        label="reranker",
        progress=lambda transferred, total: report(
            "reranker",
            _download_progress("Reranker model", transferred, total),
        ),
    )
    plan["model"] = verify_reranker_model_files(model_dir, entry)
    runtime_entry = manifest.gpu_runtime_entry(str(plan["runtime_id"]), device)
    plan["gpu_runtime"] = _provision_shared_gpu_runtime(
        runtime_entry,
        device=device,
        consumer="reranker",
        paths=paths,
        bundle_path=bundle_path,
        report=report,
        provisioned=provisioned,
    )
    report("reranker", f"Checking local reranker inference on {device.upper()}")
    plan["inference_smoke"] = verify_local_reranker_inference(
        python_executable=bundle_python(bundle_path),
        code_paths=_smoke_code_paths(bundle_path),
        runtime_path=plan["runtime_path"],
        model_path=plan["model_path"],
        device=device,
        startup_timeout_seconds=local.startup_timeout_seconds,
        score_timeout_seconds=local.score_timeout_seconds,
    )
    effective = config.model_copy(
        update={
            "reranker": config.reranker.model_copy(
                update={
                    "local": local.model_copy(
                        update={
                            "catalog_id": str(plan["catalog_id"]),
                            "model_path": str(plan["model_path"]),
                            "model_storage_path": str(plan["model_storage_path"]),
                            "runtime_id": str(plan["runtime_id"]),
                            "runtime_path": str(plan["runtime_path"]),
                            "device": device,
                        }
                    )
                }
            )
        }
    )
    return plan, effective


def load_installed_manifest(paths: InstallerPaths) -> InstallManifest:
    """Signed install manifest of the *installed* release (verified)."""

    from ..manifest import load_manifest
    from .common import installed_release_version

    installed = installed_release_version(paths)
    if installed is None:
        raise ConfigurationError("LedgerMind must be installed first")
    cached = paths.downloads_dir / "install-manifest.json"
    signature = paths.downloads_dir / "install-manifest.sig"
    key = public_key_from_environment()
    if cached.is_file() and signature.is_file():
        manifest = load_manifest(cached)
        if manifest.release_version == installed:
            verify_manifest_signature(cached, signature, key)
            return manifest
    _manifest_path, _signature_path, manifest = fetch_manifest(
        paths, public_key=key, version=installed
    )
    if manifest.release_version != installed:
        raise ConfigurationError(
            f"the signed manifest of the installed release {installed} is unavailable; "
            "run ledgermind update first"
        )
    return manifest


def provision_local_models(
    config: InstallerConfig,
    paths: InstallerPaths,
    *,
    manifest: InstallManifest | None = None,
    progress: Callable[[str, str], None] | None = None,
) -> tuple[InstallerConfig, dict[str, Any]]:
    """Install and verify every local model artifact the config needs.

    Used by ``configure``/``reconfigure`` against the installed release, so that
    switching to local embeddings or the local GPU reranker always installs the
    models and runtimes completely instead of writing a configuration that
    points at missing files.
    """

    report = progress or (lambda _phase, _message: None)
    validate_static(config)
    if config.embedding.mode != "local" and config.reranker.mode != "local":
        return config, {}
    if not paths.current_link.exists():
        raise ConfigurationError("LedgerMind must be installed first")
    release = paths.current_link.resolve()
    signed = manifest or load_installed_manifest(paths)
    resolved = resolve_install_devices(config, signed)
    provisioned: dict[tuple[str, str], dict[str, Any]] = {}
    embedding_metadata, config = _install_local_embeddings(
        config,
        manifest=signed,
        paths=paths,
        bundle_path=release,
        resolved=resolved,
        report=report,
        provisioned=provisioned,
    )
    reranker_metadata, config = _install_local_reranker(
        config,
        manifest=signed,
        paths=paths,
        bundle_path=release,
        resolved=resolved,
        report=report,
        provisioned=provisioned,
    )
    return config, {
        "devices": resolved.as_dict(),
        "local_embedding": embedding_metadata,
        "local_reranker": reranker_metadata,
    }


def _platform_name() -> str:
    from ..preflight import platform_id

    return platform_id()


_download_progress = format_transfer_progress


def install(
    *,
    config: InstallerConfig,
    paths: InstallerPaths,
    manifest_path: str | Path | None = None,
    bundle: str | Path | None = None,
    manifest_signature: str | Path | None = None,
    public_key: bytes | str | None = None,
    dry_run: bool = False,
    skip_provider_probe: bool = False,
    bundle_root_override: str | Path | None = None,
    generation_stdin: str | None = None,
    embedding_stdin: str | None = None,
    reranker_stdin: str | None = None,
    preserve_provider_credentials: bool = False,
    replace_existing: bool = False,
    progress: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Install one release and return safe operation metadata."""

    paths.ensure()
    report = progress or (lambda _phase, _message: None)
    manifest, bundle_root = resolve_manifest(
        manifest_path, bundle_root_override or bundle
    )
    if dry_run:
        plan = install_plan(config, paths=paths, manifest=manifest)
        plan["status"] = "dry_run"
        return plan
    if manifest is None:
        report("download", "Downloading the signed release manifest")
        fetched_manifest, fetched_signature, manifest = fetch_manifest(
            paths,
            public_key=public_key or public_key_from_environment(),
        )
        manifest_path = fetched_manifest
        manifest_signature = fetched_signature
    manifest_file = (
        Path(manifest_path).expanduser()
        if manifest_path
        else (Path(bundle_root) / "install-manifest.json" if bundle_root else None)
    )
    signature_file = (
        Path(manifest_signature).expanduser()
        if manifest_signature
        else (manifest_file.with_suffix(".sig") if manifest_file else None)
    )
    if manifest_file is None or signature_file is None or not signature_file.is_file():
        raise ConfigurationError("manifest signature is required")
    verify_manifest_signature(
        manifest_file, signature_file, public_key or public_key_from_environment()
    )
    release_record = platform_manifest(manifest)
    # Resolve and validate local devices before anything is downloaded: an
    # impossible combination (no GPU, mixed devices, legacy CPU reranker) must
    # fail in seconds, not after a gigabyte of bundle download.
    report("preflight", "Checking local model devices")
    resolved = resolve_install_devices(config, manifest)
    preflight = check_preflight(
        paths,
        required_bytes=release_record.bundle.size
        + _local_download_bytes(config, manifest, resolved),
        minimum_glibc=release_record.bundle.minimum_glibc,
    )
    # Validate user-supplied provider settings before downloading or unpacking
    # the platform bundle. A bad endpoint/model should fail fast and cheaply.
    provider_probes: dict[str, Any] = {}
    if not skip_provider_probe:
        report("providers", "Checking generation and embedding providers")
        generation_token, embedding_token = resolve_provider_tokens(
            config,
            paths,
            generation_stdin=generation_stdin,
            embedding_stdin=embedding_stdin,
        )
        provider_probes["generation_probe"] = probe_generation(
            config.generation, token=generation_token
        )
        config = with_probed_generation_settings(
            config, provider_probes["generation_probe"]
        )
        if config.resolution_decision is not None:
            provider_probes["resolution_decision_probe"] = probe_resolution_decision(
                config, token=resolve_decision_token(config, paths)
            )
        if config.embedding.mode == "api" and config.embedding.api is not None:
            assert embedding_token is not None
            provider_probes["embedding_probe"] = probe_embedding_api(
                config.embedding.api, token=embedding_token
            )
        # API reranker smoke happens here, before any bundle download. Local
        # reranker smoke happens only after its signed artifacts are installed.
        if config.reranker.mode == "api":
            provider_probes["reranker_probe"] = _probe_opt_in_reranker_api(
                config, paths, report, stdin=reranker_stdin
            )
    report("verify", "Verifying release signatures and platform compatibility")
    if bundle_root is None:
        bundle_root = fetch_bundle(
            paths,
            manifest,
            public_key=public_key or public_key_from_environment(),
            progress=lambda transferred, total: report(
                "download",
                _download_progress("Signed runtime", transferred, total),
            ),
        )
    plan = install_plan(config, paths=paths, manifest=manifest, resolved=resolved)
    plan.update(provider_probes)
    bundle_source = Path(bundle_root)
    if bundle_source.is_file():
        bundle_record = platform_manifest(manifest).bundle
        verify_file(bundle_source, bundle_record)
        verify_artifact_signature(
            bundle_source,
            bundle_record,
            public_key=public_key or public_key_from_environment(),
        )
    bundle_path = unpack_bundle(bundle_root, paths.staging_dir / "bundle-unpacked")
    plan["bundle_verification"] = verify_bundle_tree(
        bundle_path, public_key=public_key or public_key_from_environment()
    )
    provisioned: dict[tuple[str, str], dict[str, Any]] = {}
    local_embedding_metadata, effective_config = _install_local_embeddings(
        config,
        manifest=manifest,
        paths=paths,
        bundle_path=bundle_path,
        resolved=resolved,
        report=report,
        provisioned=provisioned,
    )
    local_reranker_metadata, effective_config = _install_local_reranker(
        effective_config,
        manifest=manifest,
        paths=paths,
        bundle_path=bundle_path,
        resolved=resolved,
        report=report,
        provisioned=provisioned,
    )
    release_dir = paths.release_dir(manifest.release_version)
    platform_config = effective_config.model_copy(update={"integrations": ()})
    local_database_path = Path(
        build_local_config(platform_config, paths).rounds_database_path
    )
    doctor_report: dict[str, Any] = {}
    report("install", "Installing the local runtime")
    with (
        InstallerLock(paths.install_lock),
        InstallTransaction(
            paths, release_version=manifest.release_version
        ) as transaction,
    ):
        staged = transaction.copy_bundle(bundle_path)
        transaction.write_marker(
            {
                "release_version": manifest.release_version,
                "platform": preflight["platform"],
            }
        )
        transaction.commit(
            staged_bundle=staged,
            switch_current=False,
            replace_existing=replace_existing,
        )
        try:
            for path in (
                paths.config_file,
                paths.profiles_file,
                paths.secrets_file,
                paths.config_dir / "local-config.json",
                paths.data_dir / "local" / "config.json",
                paths.data_dir / "local" / "server.token",
                paths.data_dir / "embedding" / "server.token",
                local_database_path,
                Path(f"{local_database_path}-wal"),
                Path(f"{local_database_path}-shm"),
            ):
                transaction.backup_file(path)
            config_metadata = write_installer_config(
                platform_config,
                paths,
                generation_stdin=generation_stdin,
                embedding_stdin=embedding_stdin,
                reranker_stdin=reranker_stdin,
                preserve_provider_credentials=preserve_provider_credentials,
            )
            config_metadata["local_config"] = str(
                write_local_config(platform_config, paths, release_dir=release_dir)
            )
            config_metadata["local_profiles"] = write_local_profiles(
                platform_config, paths
            )
            if not skip_provider_probe:
                config_metadata["generation_capabilities"] = persist_generation_probe(
                    platform_config,
                    paths,
                    provider_probes["generation_probe"],
                )
            transaction.switch_current()
            install_bin_link(paths)
            doctor_report = doctor(
                paths=paths,
                full_smoke=True,
                # Providers were already validated before any download. Do
                # not spend more API calls repeating the same probe here.
                probe_providers=False,
                verify_integrations=False,
            )
            if doctor_report.get("status") != "passed":
                raise InstallerError("post-install doctor or sandbox smoke failed")
        except Exception:
            transaction.rollback()
            transaction.restore_backups()
            raise
    integration_results: dict[str, Any] = {}
    integration_failures: list[str] = []
    report("agents", "Connecting selected agents")
    for selected in effective_config.integrations:
        try:
            integration_results[selected.id] = connect_integration(
                paths=paths, target_id=selected.id, enabled=selected.enabled
            )
        except Exception as exc:  # noqa: BLE001
            integration_results[selected.id] = {
                "status": "failed",
                "error": str(exc),
            }
            integration_failures.append(selected.id)
    write_install_history(
        paths,
        {
            "operation": "install",
            "release_version": manifest.release_version,
            "platform": preflight["platform"],
            "timestamp": time.time(),
            "current": str(paths.current_link),
        },
    )
    report("complete", "Installation completed")
    connected_agents = sum(
        1
        for item in integration_results.values()
        if isinstance(item, dict) and item.get("status") == "passed"
    )
    total_agents = len(effective_config.integrations)
    generation_status = (
        "skipped"
        if skip_provider_probe
        else str(provider_probes.get("generation_probe", {}).get("status", "passed"))
    )
    if effective_config.embedding.mode == "local":
        embedding_status = "local-ready"
    elif skip_provider_probe:
        embedding_status = "skipped"
    else:
        embedding_status = str(
            provider_probes.get("embedding_probe", {}).get("status", "passed")
        )
    generation_route = " -> ".join(
        item
        for item in (
            effective_config.generation.route,
            *effective_config.generation.fallback_routes,
        )
        if item
    )
    generation_readiness = (
        f"{generation_status}; model={effective_config.generation.model}"
        + (f"; route={generation_route}" if generation_route else "")
    )
    if effective_config.embedding.mode == "api":
        assert effective_config.embedding.api is not None
        embedding_readiness = (
            f"{embedding_status}; model={effective_config.embedding.api.model}; "
            f"dimensions={effective_config.embedding.api.dimensions}"
        )
    else:
        assert effective_config.embedding.local is not None
        embedding_readiness = (
            f"{embedding_status}; model={effective_config.embedding.local.catalog_id}"
        )
    readiness = {
        "platform": preflight["platform"],
        "core": doctor_report.get("status", "unknown"),
        "generation": generation_readiness,
        "embeddings": embedding_readiness,
        "reranker": (
            (
                "local-ready; model="
                f"{(cast(RerankerLocalConfig, effective_config.reranker.local).catalog_id or load_model_defaults().reranker_local)}; "
                f"device={effective_config.reranker.device}"
            )
            if effective_config.reranker.mode == "local"
            else (
                f"api-ready; model={effective_config.reranker.api.model}"
                if effective_config.reranker.api is not None
                else "disabled; Core ranking"
            )
        ),
        "smoke_test": doctor_report.get("smoke_test", {}).get("status", "unknown"),
        "agents": f"{connected_agents}/{total_agents} connected"
        if total_agents
        else "none selected",
        "memory_mode": effective_config.memory_mode,
    }
    return {
        "status": "partial" if integration_failures else "success",
        "release_version": manifest.release_version,
        "platform": preflight["platform"],
        "preflight": preflight,
        "plan": plan,
        "local_embedding": local_embedding_metadata,
        "local_reranker": local_reranker_metadata,
        "config": config_metadata,
        "integrations": integration_results,
        "integration_failures": integration_failures,
        "doctor": doctor_report,
        "smoke_test": doctor_report.get("smoke_test", {}),
        "current": str(paths.current_link),
        "release_dir": str(release_dir),
        "doctor_required": True,
        "smoke_test_required": True,
        "readiness": readiness,
    }


__all__ = [
    "install",
    "install_plan",
    "load_installed_manifest",
    "provision_local_models",
    "resolve_install_devices",
]
