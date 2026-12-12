"""Signed release updates (online layered or full, offline) and atomic rollback."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from ...inference.profile_slots import ProfileSlot
from ...inference.profile_store import InferenceProfileStore
from ...inference.profiles import generation_profile_fingerprint
from ...persistence import open_sqlite_connection
from ...platform import is_dir_link, read_dir_link
from ...runtime.supervisor import RuntimeSupervisor
from ..config_writer import load_installer_config, write_local_config
from ..errors import ConfigurationError, InstallerError
from ..lock import InstallerLock, update_lock
from ..manifest import InstallManifest, load_manifest
from ..models import InstallerConfig
from ..paths import InstallerPaths
from ..preflight import platform_id
from ..reranker.validation import check_release_capabilities, validate_static
from ..transaction import FileBackup, _atomic_symlink
from ..verify import public_key_from_environment, verify_bundle_tree
from .common import (
    assemble_layered_bundle,
    compute_runtime_layer_digest,
    fetch_bundle,
    fetch_manifest,
    format_transfer_progress,
    install_bin_link,
    installed_release_version,
    layered_patch_record,
    prune_old_releases,
    verify_manifest_signature,
    write_install_history,
    write_update_check_cache,
)
from .doctor import doctor
from .install import install

_ROUNDS_MIGRATION_RE = re.compile(r"^(?P<version>\d{4})_.*\.sql$")
_ROLLBACK_SNAPSHOTS = "rollback-snapshots"
_SNAPSHOT_DATABASE = "rounds.db"
_SNAPSHOT_METADATA = "snapshot.json"


def _rounds_database_path(config: InstallerConfig, paths: InstallerPaths) -> Path:
    """Local's rounds.db, honoring a custom memory data path like install does."""

    root = (
        Path(config.memory_data_path).expanduser()
        if config.memory_data_path
        else paths.memory_data_dir
    )
    return root / "rounds.db"


def _rounds_schema_version(database: Path) -> int | None:
    """Highest applied rounds.db migration, or None when it cannot be read."""

    if not database.is_file():
        return None
    try:
        connection = sqlite3.connect(
            f"{database.resolve().as_uri()}?mode=ro", uri=True
        )
    except (sqlite3.Error, ValueError):
        return None
    try:
        row = connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def _release_rounds_schema_version(release: Path) -> int | None:
    """Highest rounds.db migration a release ships, or None when unknown.

    Layouts are tried in bundle PYTHONPATH order — ``python/local/src``,
    ``python/local``, ``python/site-packages`` — and the first *non-empty*
    migrations directory wins: an empty first layout must not mask a later
    one, and the runtime imports the package from the first layout that has
    it, so taking the max over all layouts could overstate the candidate.
    """

    for base in (
        release / "python" / "local" / "src",
        release / "python" / "local",
        release / "python" / "site-packages",
    ):
        directory = base / "ledgermind_local" / "persistence" / "rounds_migrations"
        if not directory.is_dir():
            continue
        versions = [
            int(match.group("version"))
            for entry in directory.iterdir()
            if (match := _ROUNDS_MIGRATION_RE.match(entry.name)) is not None
        ]
        if versions:
            return max(versions)
    return None


def _database_files(database: Path) -> tuple[Path, Path, Path]:
    return (
        database,
        database.with_name(database.name + "-wal"),
        database.with_name(database.name + "-shm"),
    )


def _snapshot_dir(paths: InstallerPaths, release_version: str) -> Path:
    return paths.state_dir / _ROLLBACK_SNAPSHOTS / release_version


def _write_sqlite_copy(source: Path, destination: Path) -> None:
    """Write one consistent SQLite file (WAL folded in) with owner-only access."""

    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination.unlink(missing_ok=True)
    reader = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
    try:
        writer = sqlite3.connect(destination)
        try:
            reader.backup(writer)
        finally:
            writer.close()
    finally:
        reader.close()
    os.chmod(destination, 0o600)


def _keep_rollback_snapshot(
    paths: InstallerPaths, *, release_version: str, staged: Path, schema_version: int
) -> None:
    """Keep the pre-update rounds.db so a rollback to ``release_version`` can open it."""

    target = _snapshot_dir(paths, release_version)
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.move(str(staged), target / _SNAPSHOT_DATABASE)
    metadata = target / _SNAPSHOT_METADATA
    metadata.write_text(
        json.dumps(
            {
                "release_version": release_version,
                "schema_version": schema_version,
                "created_at": time.time(),
            }
        ),
        encoding="utf-8",
    )
    os.chmod(metadata, 0o600)


def _prune_rollback_snapshots(paths: InstallerPaths) -> None:
    """Drop snapshots whose release is no longer kept under ``releases/``.

    ``replaced-*`` copies kept by a snapshot rollback are never pruned.
    """

    root = paths.state_dir / _ROLLBACK_SNAPSHOTS
    if not root.is_dir():
        return
    for entry in root.iterdir():
        if entry.name.startswith("replaced-"):
            continue
        if entry.is_dir() and not paths.release_dir(entry.name).is_dir():
            shutil.rmtree(entry, ignore_errors=True)


def _load_rollback_snapshot(
    paths: InstallerPaths, release_version: str, *, max_schema: int
) -> tuple[Path, dict[str, Any]] | None:
    directory = _snapshot_dir(paths, release_version)
    database = directory / _SNAPSHOT_DATABASE
    try:
        metadata = json.loads(
            (directory / _SNAPSHOT_METADATA).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(metadata, dict) or not database.is_file():
        return None
    schema = _rounds_schema_version(database)
    if schema is None or schema > max_schema:
        return None
    return database, metadata


def _format_snapshot_time(value: object) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return "an earlier update"


def _assert_generation_capabilities_ready(database: Path) -> None:
    """Reject an update that leaves strict generation locally disabled.

    ``--skip-provider-probe`` is safe only when the installed release preserves
    fresh capability observations for the exact materialized profiles.  A
    release may change a fingerprinted transport field (for example an output
    budget); silently accepting the update would make every semantic task fail
    locally before an HTTP request is attempted.
    """

    if not database.is_file():
        raise RuntimeError("generation profile database is missing after update")
    connection = open_sqlite_connection(database)
    try:
        store = InferenceProfileStore(connection)
        missing: list[str] = []
        for slot in (
            ProfileSlot.OPERATIONAL,
            ProfileSlot.OBJECT_RESOLUTION,
            ProfileSlot.BACKGROUND,
            ProfileSlot.RESOLUTION_DECISION,
        ):
            rows = connection.execute(
                "SELECT DISTINCT profile_id FROM memory_space_model_profiles "
                "WHERE profile_slot = ? ORDER BY profile_id",
                (slot.value,),
            ).fetchall()
            if not rows:
                if slot == ProfileSlot.RESOLUTION_DECISION:
                    continue
                missing.append(f"{slot.value}:unbound")
                continue
            for row in rows:
                profile_id = str(row[0])
                profile = store.get(profile_id)
                if profile is None:
                    missing.append(f"{slot.value}:{profile_id}:missing_profile")
                    continue
                if slot == ProfileSlot.RESOLUTION_DECISION:
                    continue
                capabilities = store.get_capabilities(
                    profile_id,
                    profile_fingerprint=generation_profile_fingerprint(profile),
                    fresh_only=True,
                )
                if capabilities is None or not capabilities.supports(
                    "strict_json_schema"
                ):
                    missing.append(f"{slot.value}:{profile_id}:unverified")
        if missing:
            raise RuntimeError(
                "provider probe is required because the update changed or "
                "invalidated generation capabilities: " + ", ".join(missing)
            )
    finally:
        connection.close()


@contextmanager
def _update_barrier(paths: InstallerPaths):
    with update_lock(paths.update_lock):
        yield


def _backup_files(*targets: Path) -> list[FileBackup]:
    backups: list[FileBackup] = []
    for path in targets:
        if path.is_file():
            backups.append(
                FileBackup(
                    path,
                    True,
                    path.read_bytes(),
                    path.stat().st_mode & 0o777,
                )
            )
        else:
            backups.append(FileBackup(path, False))
    return backups


def _restore_files(backups: list[FileBackup]) -> None:
    for item in backups:
        if item.existed:
            item.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            item.path.write_bytes(item.content)
            os.chmod(item.path, item.mode)
        else:
            item.path.unlink(missing_ok=True)


def check_update(
    *,
    paths: InstallerPaths,
    version: str | None = None,
    public_key: bytes | str | None = None,
) -> dict[str, Any]:
    """Check for a signed LedgerMind release without modifying the installation."""

    paths.ensure()
    key = public_key or public_key_from_environment()
    _manifest_path, _signature_path, manifest = fetch_manifest(
        paths, public_key=key, version=version
    )
    installed_version = installed_release_version(paths)
    plat = platform_id()
    full_record = manifest.platform(plat).bundle
    patch_available = False
    download_bytes = full_record.size
    patch_info = layered_patch_record(manifest, platform=plat)
    if patch_info is not None and paths.current_link.exists():
        patch_artifact, expected_base_sha = patch_info
        current_release = paths.current_link.resolve()
        actual_base_sha = compute_runtime_layer_digest(
            current_release / "bundle-manifest.json"
        )
        if (
            actual_base_sha == expected_base_sha
            and (current_release / "embedding-runtimes").is_dir()
            and (current_release / "python" / "runtime").is_dir()
        ):
            patch_available = True
            download_bytes = patch_artifact.size
    payload = {
        "status": "passed",
        "installed_version": installed_version,
        "latest_version": manifest.release_version,
        "release_version": manifest.release_version,
        "published_at": manifest.published_at,
        "update_available": installed_version != manifest.release_version,
        "layered_patch_available": patch_available,
        "download_bytes": download_bytes,
        "full_bundle_bytes": full_record.size,
    }
    write_update_check_cache(paths, payload)
    return payload


def _verified_offline_manifest(
    *,
    manifest_path: str | Path,
    manifest_signature: str | Path | None,
    public_key: bytes | str | None,
) -> InstallManifest:
    """Read an offline manifest and verify its signature the way install() does."""

    manifest_file = Path(manifest_path).expanduser()
    signature_file = (
        Path(manifest_signature).expanduser()
        if manifest_signature
        else manifest_file.with_suffix(".sig")
    )
    manifest = load_manifest(manifest_file)
    if not signature_file.is_file():
        raise ConfigurationError("manifest signature is required")
    verify_manifest_signature(manifest_file, signature_file, public_key)
    return manifest


def _update_transaction(
    *,
    config: InstallerConfig,
    paths: InstallerPaths,
    manifest_path: str | Path | None = None,
    bundle: str | Path | None = None,
    manifest_signature: str | Path | None = None,
    version: str | None = None,
    force: bool = False,
    keep_releases: int = 2,
    public_key: bytes | str | None = None,
    dry_run: bool = False,
    skip_provider_probe: bool = False,
    generation_stdin: str | None = None,
    embedding_stdin: str | None = None,
    progress: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    if (manifest_path is None) != (bundle is None):
        raise ConfigurationError("--manifest and --bundle must be provided together")
    if dry_run:
        return {
            "status": "dry_run",
            "operation": "update",
            "source": "offline" if manifest_path is not None else "online",
            "version": version,
        }

    report = progress or (lambda _phase, _message: None)
    key = public_key or public_key_from_environment()
    previous_version = installed_release_version(paths)
    previous_target = (
        read_dir_link(paths.current_link) if is_dir_link(paths.current_link) else None
    )
    previous_release_path = (
        paths.current_link.resolve() if paths.current_link.exists() else None
    )
    delivery_mode = "offline-bundle"
    assembled_dir: Path | None = None

    try:
        if manifest_path is None and bundle is None:
            report("download", "Checking for available release updates")
            fetched_manifest, fetched_signature, manifest = fetch_manifest(
                paths, public_key=key, version=version
            )
            manifest_path = fetched_manifest
            manifest_signature = fetched_signature
            if previous_version == manifest.release_version and not force:
                write_update_check_cache(
                    paths,
                    {
                        "installed_version": previous_version,
                        "latest_version": manifest.release_version,
                        "release_version": manifest.release_version,
                        "update_available": False,
                    },
                )
                return {
                    "status": "passed",
                    "up_to_date": True,
                    "installed_version": previous_version,
                    "release_version": manifest.release_version,
                    "delivery_mode": "up-to-date",
                }
            # The signed target must be runnable on this host before any patch,
            # bundle download, or runtime stop.
            check_release_capabilities(config, manifest, platform=platform_id())
            if previous_release_path is not None:
                report("download", "Checking fast layered update availability")
                assembled_dir = assemble_layered_bundle(
                    paths=paths,
                    manifest=manifest,
                    current_release=previous_release_path,
                    public_key=key,
                    version=version,
                    progress=lambda transferred, total: report(
                        "download",
                        format_transfer_progress("Update patch", transferred, total),
                    ),
                )
            if assembled_dir is not None:
                bundle = assembled_dir
                delivery_mode = "layered-patch"
            else:
                bundle = fetch_bundle(
                    paths,
                    manifest,
                    public_key=key,
                    version=version,
                    progress=lambda transferred, total: report(
                        "download",
                        format_transfer_progress("Release bundle", transferred, total),
                    ),
                )
                delivery_mode = "full-bundle"
        elif manifest_path is not None:
            # Offline manifests get the same target check, before the runtime stops.
            check_release_capabilities(
                config,
                _verified_offline_manifest(
                    manifest_path=manifest_path,
                    manifest_signature=manifest_signature,
                    public_key=key,
                ),
                platform=platform_id(),
            )

        RuntimeSupervisor(paths).stop(force=True)
        backups = _backup_files(
            paths.config_file,
            paths.profiles_file,
            paths.secrets_file,
            paths.config_dir / "local-config.json",
            paths.data_dir / "local" / "config.json",
            paths.data_dir / "embedding" / "server.token",
        )
        # Installation materializes profiles in Local's SQLite database. Preserve
        # that file separately so a failed post-install diagnostic cannot leave a
        # partially upgraded database behind after the release link rolls back.
        database = _rounds_database_path(config, paths)
        database_files = (
            database,
            database.with_name("rounds.db-wal"),
            database.with_name("rounds.db-shm"),
        )
        paths.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(
            prefix=".update-rollback-", dir=paths.state_dir
        ) as temporary_name:
            rollback_dir = Path(temporary_name)
            database_backups: dict[Path, tuple[bool, Path | None]] = {}
            for index, path in enumerate(database_files):
                if path.is_file():
                    destination = rollback_dir / f"database-{index}"
                    shutil.copy2(path, destination)
                    database_backups[path] = (True, destination)
                else:
                    database_backups[path] = (False, None)
            # A one-file copy of the pre-update database, kept after a successful
            # update so that `ledgermind rollback --restore-database-snapshot` can
            # return to a release that cannot open a newer rounds.db schema.
            previous_schema = _rounds_schema_version(database)
            staged_snapshot: Path | None = None
            if previous_schema is not None and previous_version:
                staged_snapshot = rollback_dir / "snapshot.db"
                try:
                    _write_sqlite_copy(database, staged_snapshot)
                except (OSError, sqlite3.Error):
                    staged_snapshot = None
            result: dict[str, Any] = {}
            try:
                install_kwargs: dict[str, Any] = {
                    "config": config,
                    "paths": paths,
                    "manifest_path": manifest_path,
                    "bundle": bundle,
                    "skip_provider_probe": skip_provider_probe,
                    "generation_stdin": generation_stdin,
                    "embedding_stdin": embedding_stdin,
                    "preserve_provider_credentials": True,
                }
                if manifest_signature is not None:
                    install_kwargs["manifest_signature"] = manifest_signature
                if public_key is not None:
                    install_kwargs["public_key"] = public_key
                if force:
                    install_kwargs["replace_existing"] = True
                if progress is not None:
                    install_kwargs["progress"] = progress
                result = install(**install_kwargs)
                if skip_provider_probe:
                    _assert_generation_capabilities_ready(database)
                # Provider preflight already ran inside install unless the caller
                # explicitly skipped it. Do not duplicate billable network calls,
                # and honor the skip flag during the post-update local diagnostic.
                result["doctor"] = doctor(paths=paths, probe_providers=False)
                if result["doctor"].get("status") != "passed":
                    raise RuntimeError("doctor failed after update")
                protect_paths = (
                    (previous_release_path,)
                    if (previous_release_path is not None and keep_releases >= 2)
                    else ()
                )
                pruned = prune_old_releases(
                    paths, keep=keep_releases, protect=protect_paths
                )
                new_version = str(result.get("release_version") or "")
                write_update_check_cache(
                    paths,
                    {
                        "installed_version": new_version,
                        "latest_version": new_version,
                        "release_version": new_version,
                        "update_available": False,
                    },
                )
                write_install_history(
                    paths,
                    {
                        "operation": "update",
                        "previous_version": previous_version,
                        "release_version": new_version,
                        "delivery_mode": delivery_mode,
                        "timestamp": time.time(),
                        "current": str(paths.current_link),
                    },
                )
                result["previous_version"] = previous_version
                result["delivery_mode"] = delivery_mode
                result["pruned_releases"] = pruned
                rollback_possible = bool(
                    previous_release_path is not None
                    and previous_release_path.is_dir()
                    and previous_version != new_version
                )
                new_schema = _rounds_schema_version(database)
                previous_release_schema = (
                    _release_rounds_schema_version(previous_release_path)
                    if previous_release_path is not None
                    else None
                )
                needs_snapshot = (
                    new_schema is not None
                    and previous_release_schema is not None
                    and new_schema > previous_release_schema
                )
                snapshot_kept = False
                if (
                    rollback_possible
                    and needs_snapshot
                    and staged_snapshot is not None
                    and previous_schema is not None
                    and previous_release_schema is not None
                    and previous_schema <= previous_release_schema
                ):
                    with suppress(OSError):
                        _keep_rollback_snapshot(
                            paths,
                            release_version=str(previous_version),
                            staged=staged_snapshot,
                            schema_version=previous_schema,
                        )
                        snapshot_kept = True
                with suppress(OSError):
                    _prune_rollback_snapshots(paths)
                result["rollback_available"] = rollback_possible and (
                    not needs_snapshot or snapshot_kept
                )
                result["rollback_restores_database_snapshot"] = bool(
                    result["rollback_available"] and needs_snapshot
                )
                return result
            except Exception as exc:
                if previous_target is not None:
                    _atomic_symlink(Path(previous_target), paths.current_link)
                _restore_files(backups)
                for path, (existed, backup) in database_backups.items():
                    if existed and backup is not None:
                        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        shutil.copy2(backup, path)
                    else:
                        path.unlink(missing_ok=True)
                # Keep the previous release and remove only the newly committed one.
                if previous_target is not None:
                    new_release = (
                        paths.releases_dir / str(result.get("release_version", ""))
                        if result
                        else None
                    )
                    if (
                        new_release is not None
                        and str(result.get("release_version", ""))
                        and new_release != Path(previous_target)
                    ):
                        shutil.rmtree(new_release, ignore_errors=True)
                if isinstance(exc, InstallerError):
                    # Typed failures keep their stable code and remediation for the CLI.
                    raise
                raise RuntimeError(
                    f"update failed and previous release was retained: {exc}"
                ) from exc
    finally:
        if assembled_dir is not None:
            shutil.rmtree(paths.staging_dir / "bundle-layered", ignore_errors=True)


def update(
    *,
    config: InstallerConfig,
    paths: InstallerPaths,
    manifest_path: str | Path | None = None,
    bundle: str | Path | None = None,
    manifest_signature: str | Path | None = None,
    version: str | None = None,
    force: bool = False,
    keep_releases: int = 2,
    public_key: bytes | str | None = None,
    dry_run: bool = False,
    skip_provider_probe: bool = False,
    generation_stdin: str | None = None,
    embedding_stdin: str | None = None,
    progress: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Run one update while preventing hooks from restarting the old runtime."""

    # An invalid local reranker configuration is refused before any fetch, runtime
    # stop, or file change, including for dry runs.
    validate_static(config)
    if (manifest_path is None) != (bundle is None):
        raise ConfigurationError("--manifest and --bundle must be provided together")
    if dry_run:
        return {
            "status": "dry_run",
            "operation": "update",
            "source": "offline" if manifest_path is not None else "online",
            "version": version,
        }
    with _update_barrier(paths):
        return _update_transaction(
            config=config,
            paths=paths,
            manifest_path=manifest_path,
            bundle=bundle,
            manifest_signature=manifest_signature,
            version=version,
            force=force,
            keep_releases=keep_releases,
            public_key=public_key,
            dry_run=False,
            skip_provider_probe=skip_provider_probe,
            generation_stdin=generation_stdin,
            embedding_stdin=embedding_stdin,
            progress=progress,
        )


def _select_rollback_candidate(
    paths: InstallerPaths, *, current_dir: Path, target_version: str | None
) -> Path:
    if target_version is not None and target_version.strip():
        candidate = paths.release_dir(target_version.strip())
        if not candidate.is_dir():
            raise ConfigurationError(
                f"requested rollback release does not exist: {target_version}"
            )
        if candidate.resolve() == current_dir:
            raise ConfigurationError(
                f"release {target_version} is already the active version"
            )
        if not (candidate / "bundle-manifest.json").is_file():
            raise ConfigurationError(
                f"release {target_version} has no bundle manifest"
            )
        return candidate.resolve()

    candidates: list[tuple[float, Path]] = []
    if paths.releases_dir.is_dir():
        for entry in paths.releases_dir.iterdir():
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if resolved == current_dir:
                continue
            if not (resolved / "bundle-manifest.json").is_file():
                continue
            candidates.append((entry.stat().st_mtime, resolved))
    if not candidates:
        raise ConfigurationError("no previous release is available to roll back to")
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _assert_rollback_supports_local_models(
    config: InstallerConfig, candidate: Path
) -> None:
    """Refuse a rollback that would strand local reranker or GPU models.

    Any ``reranker.mode="local"`` configuration is refused, including a legacy
    ``device="cpu"`` one, when the candidate has no GPU reranker worker.  Releases
    before the GPU-only local reranker cannot read its configuration (new fields
    under ``extra="forbid"``) and cannot launch provisioned GPU runtimes.  Such a
    rollback is blocked *before* any file changes.
    """

    from ..reranker.validation import ROLLBACK_GPU_BLOCKED, LocalModelPolicyError

    uses_gpu_runtime = config.reranker.mode == "local" or (
        config.embedding.mode == "local"
        and config.embedding.local is not None
        and config.embedding.local.device in {"cuda", "rocm"}
    )
    supports = (
        candidate / "python" / "local" / "ledgermind_local" / "inference" / "reranker_worker.py"
    ).is_file()
    if uses_gpu_runtime and not supports:
        raise LocalModelPolicyError(ROLLBACK_GPU_BLOCKED)


def rollback(
    *,
    paths: InstallerPaths,
    target_version: str | None = None,
    dry_run: bool = False,
    restore_database_snapshot: bool = False,
) -> dict[str, Any]:
    """Switch back cleanly to a verified previous release under ``releases/``.

    A release can only open a rounds.db whose applied migrations it ships.  When
    the current database is newer than the candidate understands, the rollback
    is refused unless the database snapshot taken before the update exists and
    ``restore_database_snapshot`` is set; the current database is then kept as a
    copy next to the snapshots, never deleted.
    """

    if not paths.config_file.is_file() or not paths.current_link.exists():
        raise ConfigurationError("LedgerMind must be installed before rollback")
    config = load_installer_config(paths.config_file)
    current_dir = paths.current_link.resolve()
    previous_version = installed_release_version(paths) or current_dir.name
    candidate = _select_rollback_candidate(
        paths, current_dir=current_dir, target_version=target_version
    )
    verify_bundle_tree(candidate)
    try:
        manifest_payload = json.loads(
            (candidate / "bundle-manifest.json").read_text(encoding="utf-8")
        )
        candidate_version = str(manifest_payload.get("release_version") or candidate.name)
    except (OSError, ValueError):
        candidate_version = candidate.name
    _assert_rollback_supports_local_models(config, candidate)
    # An invalid local reranker configuration is refused before any file change,
    # dry runs included, as in update().
    validate_static(config)

    database = _rounds_database_path(config, paths)
    database_schema = _rounds_schema_version(database)
    candidate_schema = _release_rounds_schema_version(candidate)
    snapshot: tuple[Path, dict[str, Any]] | None = None
    # Fail-closed guard: an unknown candidate schema can never be checked
    # against the database or a snapshot, so rollback is refused outright.
    # An unreadable existing database is refused too, except for an explicit
    # restore of a verified snapshot (the unreadable bytes are kept as a
    # replaced-copy). A *missing* database is fine: there is nothing to open.
    if candidate_schema is None:
        raise ConfigurationError(
            f"candidate release {candidate_version} schema unknown: no rounds "
            "migrations detected in any bundle layout (python/local/src, "
            "python/local, python/site-packages), so it cannot be verified "
            "against the current memory database; the active release and the "
            "memory database were not changed"
        )
    if database_schema is None and database.is_file():
        snapshot = _load_rollback_snapshot(
            paths, candidate_version, max_schema=candidate_schema
        )
        if snapshot is None:
            raise ConfigurationError(
                f"release {candidate_version} supports rounds schema up to "
                f"{candidate_schema}, but the current memory database schema "
                "cannot be read and no database snapshot usable for this "
                "release is kept; the active release was not changed"
            )
        if not restore_database_snapshot and not dry_run:
            raise ConfigurationError(
                f"release {candidate_version} supports rounds schema up to "
                f"{candidate_schema}, but the current memory database schema "
                "cannot be read. Run 'ledgermind rollback "
                "--restore-database-snapshot' to restore the memory database "
                f"saved on {_format_snapshot_time(snapshot[1].get('created_at'))} "
                "before the update. The current database is kept under "
                f"{paths.state_dir / _ROLLBACK_SNAPSHOTS}. "
                "The active release was not changed"
            )
    if (
        database_schema is not None
        and candidate_schema is not None
        and database_schema > candidate_schema
    ):
        snapshot = _load_rollback_snapshot(
            paths, candidate_version, max_schema=candidate_schema
        )
        if snapshot is None:
            raise ConfigurationError(
                f"release {candidate_version} cannot open the current memory "
                f"database (schema {database_schema}, release supports up to "
                f"{candidate_schema}) and no database snapshot from before the "
                "update is kept; the active release was not changed"
            )
        if not restore_database_snapshot and not dry_run:
            raise ConfigurationError(
                f"release {candidate_version} cannot open the current memory "
                f"database (schema {database_schema}, release supports up to "
                f"{candidate_schema}). Run 'ledgermind rollback "
                "--restore-database-snapshot' to restore the memory database "
                f"saved on {_format_snapshot_time(snapshot[1].get('created_at'))} "
                "before the update. Rounds captured since then are not lost: the "
                f"current database is kept under {paths.state_dir / _ROLLBACK_SNAPSHOTS}. "
                "The active release was not changed"
            )

    if dry_run:
        return {
            "status": "dry_run",
            "operation": "rollback",
            "previous_version": previous_version,
            "release_version": candidate_version,
            "release_dir": str(candidate),
            "database_snapshot_required": snapshot is not None,
        }

    with _update_barrier(paths), InstallerLock(paths.install_lock):
        backups = _backup_files(
            paths.profiles_file,
            paths.config_dir / "local-config.json",
            paths.data_dir / "local" / "config.json",
        )
        previous_target = (
            read_dir_link(paths.current_link)
            if is_dir_link(paths.current_link)
            else str(current_dir)
        )
        RuntimeSupervisor(paths).stop(force=True)
        replaced_copy: Path | None = None
        if snapshot is not None:
            replaced_copy = (
                paths.state_dir
                / _ROLLBACK_SNAPSHOTS
                / f"replaced-{previous_version}-{int(time.time())}"
            )
            replaced_copy.mkdir(parents=True, exist_ok=True, mode=0o700)
            for path in _database_files(database):
                if path.is_file():
                    shutil.copy2(path, replaced_copy / path.name)
        try:
            if snapshot is not None:
                for path in _database_files(database):
                    path.unlink(missing_ok=True)
                shutil.copy2(snapshot[0], database)
                os.chmod(database, 0o600)
            _atomic_symlink(candidate, paths.current_link)
            install_bin_link(paths)
            write_local_config(config, paths, release_dir=candidate)
            doctor_report = doctor(
                paths=paths,
                full_smoke=True,
                probe_providers=False,
                verify_integrations=False,
            )
            if doctor_report.get("status") != "passed":
                raise RuntimeError("doctor verification failed after rollback")
        except Exception as exc:
            _atomic_symlink(Path(previous_target), paths.current_link)
            _restore_files(backups)
            if replaced_copy is not None:
                for path in _database_files(database):
                    path.unlink(missing_ok=True)
                    kept = replaced_copy / path.name
                    if kept.is_file():
                        shutil.copy2(kept, path)
                shutil.rmtree(replaced_copy, ignore_errors=True)
            with suppress(Exception):
                install_bin_link(paths)
            if isinstance(exc, InstallerError):
                # Typed failures keep their stable code and remediation for the CLI.
                raise
            raise RuntimeError(
                f"rollback failed and active release was restored: {exc}"
            ) from exc

        write_update_check_cache(
            paths,
            {
                "installed_version": candidate_version,
                "latest_version": previous_version,
                "release_version": previous_version,
                "update_available": candidate_version != previous_version,
            },
        )
        write_install_history(
            paths,
            {
                "operation": "rollback",
                "previous_version": previous_version,
                "release_version": candidate_version,
                "timestamp": time.time(),
                "current": str(paths.current_link),
            },
        )
        payload: dict[str, Any] = {
            "status": "passed",
            "previous_version": previous_version,
            "release_version": candidate_version,
            "current": str(paths.current_link),
            "release_dir": str(candidate),
            "doctor": doctor_report,
        }
        if snapshot is not None and replaced_copy is not None:
            payload["database_snapshot_restored"] = _format_snapshot_time(
                snapshot[1].get("created_at")
            )
            payload["replaced_database_copy"] = str(replaced_copy)
        return payload


__all__ = ["check_update", "rollback", "update"]
