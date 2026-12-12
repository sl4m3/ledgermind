from __future__ import annotations

import base64
import hashlib
import importlib
import json
import os
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import zstandard
from _signed_release import raw_public_key, target_release, write_signed_manifest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from ledgermind_local.installer import cli, hardware
from ledgermind_local.installer.download import download_artifact
from ledgermind_local.installer.errors import (
    ConfigurationError,
    InstallerError,
    SignatureVerificationError,
    UnsupportedPlatformError,
)
from ledgermind_local.installer.models import (
    EmbeddingApiConfig,
    EmbeddingConfig,
    GenerationConfig,
    InstallerConfig,
)
from ledgermind_local.installer.operations.common import (
    DEFAULT_RELEASE_BASE_URL,
    DEFAULT_RELEASE_TAG_BASE_URL,
    assemble_layered_bundle,
    compute_runtime_layer_digest,
    prune_old_releases,
    resolve_release_base_url,
    write_update_check_cache,
)
from ledgermind_local.installer.operations.update import check_update, rollback, update
from ledgermind_local.installer.paths import InstallerPaths
from ledgermind_local.installer.preflight import platform_id
from ledgermind_local.installer.reranker import validation as validation_module
from ledgermind_local.installer.verify import sha256_file, verify_bundle_tree

update_module = importlib.import_module("ledgermind_local.installer.operations.update")


def _config() -> InstallerConfig:
    return InstallerConfig(
        semantic_language="en",
        generation=GenerationConfig(
            endpoint="https://provider.example/v1",
            token="gen-secret",
            model="gen-model",
        ),
        embedding=EmbeddingConfig(
            mode="api",
            api=EmbeddingApiConfig(
                endpoint="https://provider.example/v1",
                token="emb-secret",
                model="emb-model",
                dimensions=3,
            ),
        ),
    )


def _create_signed_bundle(
    root: Path,
    *,
    release_version: str,
    manifest_key: Ed25519PrivateKey,
    core_key: Ed25519PrivateKey,
    marker_text: str,
    runtime_payload: bytes = b"python-runtime-bytes",
    weights_payload: bytes = b"embedding-runtime-weights",
) -> Path:
    bundle = root / "bundle"
    for rel in (
        "bin",
        "signatures",
        "python/local/ledgermind_local",
        "python/runtime/bin",
        "embedding-runtimes/model-a",
    ):
        (bundle / rel).mkdir(parents=True, exist_ok=True)
    core_bytes = f"#!/bin/sh\necho core-{release_version}\n".encode()
    (bundle / "bin" / "ledgermind-core").write_bytes(core_bytes)
    os.chmod(bundle / "bin" / "ledgermind-core", 0o700)
    (bundle / "bin" / "ledgermind").write_text(
        f"#!/bin/sh\necho cli-{release_version}\n", encoding="utf-8"
    )
    os.chmod(bundle / "bin" / "ledgermind", 0o700)
    (bundle / "python" / "local" / "ledgermind_local" / "marker.txt").write_text(
        marker_text, encoding="utf-8"
    )
    (bundle / "python" / "runtime" / "bin" / "python3.12").write_bytes(runtime_payload)
    os.chmod(bundle / "python" / "runtime" / "bin" / "python3.12", 0o755)
    link = bundle / "python" / "runtime" / "bin" / "python3"
    if not link.exists():
        link.symlink_to("python3.12")
    (bundle / "embedding-runtimes" / "model-a" / "weights.bin").write_bytes(
        weights_payload
    )

    pub_raw = manifest_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    core_pub = core_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    (bundle / "signatures" / "manifest.pub").write_bytes(pub_raw)
    (bundle / "signatures" / "ledgermind-core.pub").write_bytes(core_pub)
    (bundle / "signatures" / "ledgermind-core.sig").write_bytes(
        core_key.sign(core_bytes)
    )

    artifacts: dict[str, dict[str, object]] = {}
    for item in sorted(bundle.rglob("*")):
        if item.is_file() and not item.is_symlink():
            rel = str(item.relative_to(bundle))
            if rel in {"bundle-manifest.json", "signatures/manifest.sig"}:
                continue
            artifacts[rel] = {
                "size": item.stat().st_size,
                "sha256": sha256_file(item),
            }
    manifest_payload = {
        "schema_version": 1,
        "release_version": release_version,
        "platform": platform_id(),
        "artifacts": artifacts,
    }
    bm_bytes = (json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    (bundle / "bundle-manifest.json").write_bytes(bm_bytes)
    (bundle / "signatures" / "manifest.sig").write_bytes(manifest_key.sign(bm_bytes))
    return bundle


def _pack_zst(bundle_dir: Path, archive_path: Path, *, exclude_runtime: bool) -> None:
    tar_path = archive_path.with_suffix("")
    with tarfile.open(tar_path, "w") as tar:
        for item in sorted(bundle_dir.rglob("*")):
            rel = item.relative_to(bundle_dir)
            rel_posix = rel.as_posix()
            if exclude_runtime and (
                rel_posix in {"embedding-runtimes", "python/runtime"}
                or rel_posix.startswith(("embedding-runtimes/", "python/runtime/"))
            ):
                continue
            tar.add(item, arcname=f"bundle/{rel_posix}", recursive=False)
    compressed = zstandard.ZstdCompressor().compress(tar_path.read_bytes())
    archive_path.write_bytes(compressed)
    tar_path.unlink(missing_ok=True)


def test_runtime_layer_digest_ignores_reranker_and_gpu_catalogs(tmp_path: Path) -> None:
    # The GPU reranker ships no runtime in the bundle: its model and torch are
    # installed at install time, so the layered-update digest must stay exactly
    # the one existing 5.0.x installs compute (or every update falls back to a
    # full bundle download).
    artifacts = {
        "python/runtime/bin/python3.12": {"size": 5, "sha256": "a" * 64},
        "embedding-runtimes/model-a/weights.bin": {"size": 7, "sha256": "b" * 64},
        "reranker-catalog.json": {"size": 3, "sha256": "c" * 64},
        "gpu-runtime-catalog.json": {"size": 3, "sha256": "d" * 64},
    }
    bundle_manifest = tmp_path / "bundle-manifest.json"
    bundle_manifest.write_text(json.dumps({"artifacts": artifacts}), encoding="utf-8")
    legacy = tmp_path / "legacy-bundle-manifest.json"
    legacy.write_text(
        json.dumps(
            {
                "artifacts": {
                    key: value
                    for key, value in artifacts.items()
                    if not key.endswith("catalog.json")
                }
            }
        ),
        encoding="utf-8",
    )
    assert compute_runtime_layer_digest(bundle_manifest) == compute_runtime_layer_digest(
        legacy
    )


def _local_gpu_config(tmp_path: Path) -> InstallerConfig:
    from ledgermind_local.installer.models import RerankerConfig, RerankerLocalConfig

    return _config().model_copy(
        update={
            "reranker": RerankerConfig(
                mode="local",
                local=RerankerLocalConfig(
                    catalog_id="qwen3-reranker-0.6b",
                    model_path=str(tmp_path / "model"),
                    runtime_path=str(tmp_path / "gpu-runtime"),
                    device="cuda",
                ),
            )
        }
    )


def test_rollback_to_release_without_gpu_reranker_is_blocked_before_changes(
    tmp_path: Path,
) -> None:
    from ledgermind_local.installer.operations.update import (
        _assert_rollback_supports_local_models,
    )
    from ledgermind_local.installer.reranker.validation import LocalModelPolicyError

    old_release = tmp_path / "releases" / "5.0.5"
    (old_release / "python" / "local" / "ledgermind_local" / "inference").mkdir(
        parents=True
    )
    with pytest.raises(LocalModelPolicyError, match="ROLLBACK_GPU_BLOCKED"):
        _assert_rollback_supports_local_models(_local_gpu_config(tmp_path), old_release)
    # API/disabled rerankers keep rolling back freely.
    _assert_rollback_supports_local_models(_config(), old_release)
    (
        old_release / "python" / "local" / "ledgermind_local" / "inference" / "reranker_worker.py"
    ).write_text("", encoding="utf-8")
    _assert_rollback_supports_local_models(_local_gpu_config(tmp_path), old_release)


def test_resolve_release_base_url_defaults_tag_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LEDGERMIND_RELEASE_BASE_URL", raising=False)
    assert resolve_release_base_url() == f"{DEFAULT_RELEASE_BASE_URL}/"
    tag_prefix = f"{DEFAULT_RELEASE_TAG_BASE_URL}/v"
    assert resolve_release_base_url(version="1.0.1") == f"{tag_prefix}1.0.1/"
    assert resolve_release_base_url(version="v" + "1.0.2") == f"{tag_prefix}1.0.2/"
    monkeypatch.setenv("LEDGERMIND_RELEASE_BASE_URL", "https://mirror.example/rel")
    assert resolve_release_base_url(version="1.0.1") == "https://mirror.example/rel/"


def test_download_artifact_uses_verified_cache_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "downloads" / "artifact.tar.zst"
    dest.parent.mkdir(parents=True)
    payload = b"cached-signed-archive"
    dest.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    seen_progress: list[tuple[int, int | None]] = []

    def fail_urlopen(*_args, **_kwargs):
        raise AssertionError("network must not be touched on cache hit")

    monkeypatch.setattr("urllib.request.urlopen", fail_urlopen)

    result = download_artifact(
        "https://mirror.example/artifact.tar.zst",
        dest,
        expected_size=len(payload),
        expected_sha256=digest,
        progress=lambda done, total: seen_progress.append((done, total)),
    )

    assert result.path == dest
    assert result.size == len(payload)
    assert result.sha256 == digest
    assert seen_progress == [(len(payload), len(payload))]


def test_layered_patch_assembly_hardlinks_runtime_and_verifies_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LEDGERMIND_RELEASE_BASE_URL", raising=False)
    paths = InstallerPaths(home_override=tmp_path / "home")
    paths.ensure()
    manifest_key = Ed25519PrivateKey.generate()
    core_key = Ed25519PrivateKey.generate()
    pub_raw = manifest_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

    old_bundle = _create_signed_bundle(
        tmp_path / "build-old",
        release_version="1.0.0",
        manifest_key=manifest_key,
        core_key=core_key,
        marker_text="old-marker",
    )
    old_installed = paths.release_dir("1.0.0")
    old_installed.parent.mkdir(parents=True, exist_ok=True)
    old_bundle.rename(old_installed)
    paths.current_link.symlink_to(old_installed)

    runtime_digest = compute_runtime_layer_digest(
        old_installed / "bundle-manifest.json"
    )
    assert runtime_digest is not None

    new_bundle = _create_signed_bundle(
        tmp_path / "build-new",
        release_version="1.0.1",
        manifest_key=manifest_key,
        core_key=core_key,
        marker_text="new-marker",
    )
    assert (
        compute_runtime_layer_digest(new_bundle / "bundle-manifest.json")
        == runtime_digest
    )

    repo_dir = tmp_path / "release-repo"
    repo_dir.mkdir()
    plat = platform_id()
    full_archive = repo_dir / f"ledgermind-{plat}.tar.zst"
    patch_archive = repo_dir / f"ledgermind-patch-{plat}.tar.zst"
    _pack_zst(new_bundle, full_archive, exclude_runtime=False)
    _pack_zst(new_bundle, patch_archive, exclude_runtime=True)
    assert patch_archive.stat().st_size < full_archive.stat().st_size

    install_manifest_payload = {
        "schema_version": 1,
        "release_version": "1.0.1",
        "published_at": "2026-11-24T12:00:00Z",
        "public_key_fingerprint": hashlib.sha256(pub_raw).hexdigest(),
        "platforms": {
            plat: {
                "installer": {
                    "url": "ledgermind-installer",
                    "size": 1,
                    "sha256": "0" * 64,
                    "platform": plat,
                },
                "bundle": {
                    "url": full_archive.name,
                    "size": full_archive.stat().st_size,
                    "sha256": sha256_file(full_archive),
                    "signature": base64.b64encode(
                        manifest_key.sign(full_archive.read_bytes())
                    ).decode("ascii"),
                    "platform": plat,
                },
            }
        },
        "components": {
            "layered_update": {
                plat: {
                    "base_runtime_sha256": runtime_digest,
                    "patch": {
                        "url": patch_archive.name,
                        "size": patch_archive.stat().st_size,
                        "sha256": sha256_file(patch_archive),
                        "signature": base64.b64encode(
                            manifest_key.sign(patch_archive.read_bytes())
                        ).decode("ascii"),
                        "platform": plat,
                    },
                }
            }
        },
    }
    manifest_file = repo_dir / "install-manifest.json"
    sig_file = repo_dir / "install-manifest.sig"
    manifest_bytes = json.dumps(install_manifest_payload, indent=2).encode("utf-8")
    manifest_file.write_bytes(manifest_bytes)
    sig_file.write_bytes(manifest_key.sign(manifest_bytes))

    monkeypatch.setenv("LEDGERMIND_RELEASE_BASE_URL", repo_dir.as_uri())

    summary = check_update(paths=paths, public_key=pub_raw)
    assert summary["installed_version"] == "1.0.0"
    assert summary["latest_version"] == "1.0.1"
    assert summary["update_available"] is True
    assert summary["layered_patch_available"] is True
    assert summary["download_bytes"] == patch_archive.stat().st_size

    from ledgermind_local.installer.manifest import load_manifest

    loaded_manifest = load_manifest(manifest_file)
    assembled = assemble_layered_bundle(
        paths=paths,
        manifest=loaded_manifest,
        current_release=old_installed,
        public_key=pub_raw,
    )
    assert assembled is not None
    verified = verify_bundle_tree(assembled, public_key=pub_raw)
    assert verified["status"] == "passed"
    assert (
        assembled / "python" / "local" / "ledgermind_local" / "marker.txt"
    ).read_text(encoding="utf-8") == "new-marker"
    # Verify immutable runtime file was hardlinked when on same filesystem
    assert (
        os.stat(assembled / "embedding-runtimes" / "model-a" / "weights.bin").st_ino
        == os.stat(
            old_installed / "embedding-runtimes" / "model-a" / "weights.bin"
        ).st_ino
    )

    # Mismatched runtime digest must cleanly return None so caller falls back to full bundle
    bad_payload = json.loads(manifest_bytes.decode("utf-8"))
    bad_payload["components"]["layered_update"][plat]["base_runtime_sha256"] = "f" * 64
    bad_manifest = tmp_path / "bad-manifest.json"
    bad_manifest.write_text(json.dumps(bad_payload), encoding="utf-8")
    assert (
        assemble_layered_bundle(
            paths=paths,
            manifest=load_manifest(bad_manifest),
            current_release=old_installed,
            public_key=pub_raw,
        )
        is None
    )


def test_update_up_to_date_short_circuit_prune_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = InstallerPaths(home_override=tmp_path / "home")
    paths.ensure()
    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    from ledgermind_local.installer.config_writer import write_installer_config

    write_installer_config(_config(), paths)
    manifest_key = Ed25519PrivateKey.generate()
    core_key = Ed25519PrivateKey.generate()
    pub_raw = manifest_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

    for idx, ver in enumerate(("1.0.0", "1.0.1", "1.0.2")):
        built = _create_signed_bundle(
            tmp_path / f"b-{ver}",
            release_version=ver,
            manifest_key=manifest_key,
            core_key=core_key,
            marker_text=ver,
        )
        dest = paths.release_dir(ver)
        built.rename(dest)
        # Rollback is fail-closed on an unknown candidate schema: ship the
        # rounds migrations a real bundle carries (verify is mocked below).
        _ship_rounds_migrations(dest, 1)
        os.utime(dest, (1_700_000_000 + idx * 10, 1_700_000_000 + idx * 10))

    paths.current_link.symlink_to(paths.release_dir("1.0.2"))

    # Prune keeping 2 newest (1.0.2 + 1.0.1) removes 1.0.0
    pruned = prune_old_releases(paths, keep=2)
    assert pruned == ["1.0.0"]
    assert not paths.release_dir("1.0.0").exists()
    assert paths.release_dir("1.0.1").is_dir()
    assert paths.release_dir("1.0.2").is_dir()

    # Up-to-date online update returns immediately without calling install()
    update_mod = importlib.import_module("ledgermind_local.installer.operations.update")
    fake_manifest = SimpleNamespace(
        release_version="1.0.2",
        published_at="2026-11-24T12:00:00Z",
        components={},
    )
    monkeypatch.setattr(
        update_mod,
        "fetch_manifest",
        lambda *_a, **_k: (
            tmp_path / "m.json",
            tmp_path / "m.sig",
            fake_manifest,
        ),
    )
    monkeypatch.setattr(
        update_mod,
        "install",
        lambda **_k: pytest.fail("install must not run when already up to date"),
    )
    res = update(config=_config(), paths=paths, public_key=pub_raw)
    assert res["up_to_date"] is True
    assert res["delivery_mode"] == "up-to-date"

    # Rollback from 1.0.2 to 1.0.1 verifies bundle and updates current + bin symlink
    monkeypatch.setattr(
        update_mod,
        "verify_bundle_tree",
        lambda *_a, **_k: {"status": "passed"},
    )
    monkeypatch.setattr(
        update_mod,
        "doctor",
        lambda **_k: {"status": "passed"},
    )
    rb = rollback(paths=paths)
    assert rb["previous_version"] == "1.0.2"
    assert rb["release_version"] == "1.0.1"
    assert paths.current_link.resolve() == paths.release_dir("1.0.1").resolve()

    # Rollback failure preserves active release link (now 1.0.1)
    monkeypatch.setattr(
        update_mod,
        "doctor",
        lambda **_k: {"status": "failed"},
    )
    with pytest.raises(RuntimeError, match="rollback failed"):
        rollback(paths=paths, target_version="1.0.2")
    assert paths.current_link.resolve() == paths.release_dir("1.0.1").resolve()


def test_cli_update_check_rollback_and_status_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = InstallerPaths(home_override=tmp_path / "cli-home")
    paths.ensure()

    for argv, snippet in (
        (["update", "--help"], "layered patches"),
        (["rollback", "--help"], "Restore"),
    ):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 0
        assert snippet.lower() in capsys.readouterr().out.lower()

    monkeypatch.setattr(
        cli,
        "check_update",
        lambda **_k: {
            "status": "passed",
            "installed_version": "5.0.2",
            "latest_version": "5.0.3",
            "release_version": "5.0.3",
            "update_available": True,
            "layered_patch_available": True,
            "download_bytes": 24 * 1024 * 1024,
            "full_bundle_bytes": 670 * 1024 * 1024,
        },
    )
    assert cli.main(["update", "--check", "--home", str(paths.home_override)]) == 0
    check_out = capsys.readouterr().out
    assert "Update check:" in check_out
    assert "Latest:       5.0.3" in check_out
    assert "layered patch (~24.0 MiB vs 670.0 MiB full)" in check_out

    monkeypatch.setattr(
        cli,
        "rollback",
        lambda **_k: {
            "status": "passed",
            "previous_version": "5.0.3",
            "release_version": "5.0.2",
            "release_dir": str(paths.release_dir("5.0.2")),
            "doctor": {"status": "passed"},
        },
    )
    assert cli.main(["rollback", "--home", str(paths.home_override)]) == 0
    rb_out = capsys.readouterr().out
    assert "Rollback:" in rb_out
    assert "Version:      5.0.3 -> 5.0.2" in rb_out

    write_update_check_cache(
        paths,
        {
            "installed_version": "5.0.2",
            "latest_version": "5.0.3",
            "update_available": True,
        },
    )
    status_res = cli._result(
        "status",
        payload={
            "installed": True,
            "current": str(paths.release_dir("5.0.2")),
            "config": str(paths.config_file),
            "config_exists": True,
            "memory_health": {"status": "healthy"},
            "update_check": {
                "installed_version": "5.0.2",
                "latest_version": "5.0.3",
                "update_available": True,
            },
        },
    )
    cli._emit(status_res, json_output=False)
    status_out = capsys.readouterr().out
    assert "Available:    5.0.2 -> 5.0.3 (run 'ledgermind update')" in status_out


class _Reached(InstallerError):
    """Stands in for a step that runs only after the target release check."""


def _reached(*_args: Any, **_kwargs: Any) -> Any:
    raise _Reached("the update got past the target release check")


def _probe_must_not_run() -> list[hardware.Device]:
    raise AssertionError("the device probe must not run without local models")


def _devices(*kinds: str) -> list[hardware.Device]:
    return [hardware.Device(kind, True, f"test {kind}") for kind in kinds]


def _serve_online(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    payload: dict[str, Any],
    key: Ed25519PrivateKey,
) -> None:
    """Publish the signed target release where the online update fetches it."""

    repo = tmp_path / "release-repo"
    write_signed_manifest(repo, payload, key)
    monkeypatch.setenv("LEDGERMIND_RELEASE_BASE_URL", repo.as_uri())


def _installed_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: InstallerConfig,
    *,
    releases: tuple[str, ...] = ("5.0.5",),
) -> InstallerPaths:
    """Releases on disk with the configuration written; the last one is active."""

    from ledgermind_local.installer.config_writer import write_installer_config

    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    paths = InstallerPaths(home_override=tmp_path / "home")
    paths.ensure()
    write_installer_config(config, paths)
    for version in releases:
        release = paths.release_dir(version)
        release.mkdir(parents=True)
        (release / "bundle-manifest.json").write_text(
            json.dumps({"release_version": version}), encoding="utf-8"
        )
        # install_bin_link refuses a release without its executable.
        (release / "bin").mkdir()
        (release / "bin" / "ledgermind").write_text("", encoding="utf-8")
    paths.current_link.symlink_to(paths.release_dir(releases[-1]))
    return paths


def _snapshot(paths: InstallerPaths) -> dict[str, tuple[str, bytes | str]]:
    """Every file, directory and link under the home, except the download cache and update lock."""

    assert paths.home_override is not None
    tree: dict[str, tuple[str, bytes | str]] = {}
    for current, dirnames, filenames in os.walk(paths.home_override):
        for name in (*dirnames, *filenames):
            path = Path(current) / name
            if (
                path == paths.downloads_dir
                or paths.downloads_dir in path.parents
                or path == paths.update_lock
            ):
                continue
            key = path.relative_to(paths.home_override).as_posix()
            if path.is_symlink():
                tree[key] = ("symlink", os.readlink(path))
            elif path.is_file():
                tree[key] = ("file", path.read_bytes())
            else:
                tree[key] = ("dir", "")
    return tree


def _forbid(monkeypatch: pytest.MonkeyPatch, module: Any, *names: str) -> None:
    """Fail the test if a refused update still reaches one of these functions."""

    def make(name: str) -> Any:
        def reached(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError(f"{name} must not run for a refused target release")

        return reached

    for name in names:
        monkeypatch.setattr(module, name, make(name))


def _record_stops(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> None:
    """Replace RuntimeSupervisor in update(); every stop is appended to events."""

    class _Supervisor:
        def __init__(self, _paths: InstallerPaths) -> None:
            pass

        def stop(self, *, force: bool = False) -> None:
            events.append("stop")

    monkeypatch.setattr(update_module, "RuntimeSupervisor", _Supervisor)


def test_target_without_gpu_reranker_refused_before_bundle_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _local_gpu_config(tmp_path)
    paths = _installed_home(tmp_path, monkeypatch, config)
    key = Ed25519PrivateKey.generate()
    _serve_online(monkeypatch, tmp_path, target_release(gpu_reranker=False), key)
    monkeypatch.setattr(validation_module, "detect_devices", lambda: _devices("cuda"))
    _forbid(
        monkeypatch,
        update_module,
        "assemble_layered_bundle",
        "fetch_bundle",
        "install",
    )
    events: list[str] = []
    _record_stops(monkeypatch, events)
    before = _snapshot(paths)

    with pytest.raises(validation_module.LocalModelPolicyError) as excinfo:
        update(config=config, paths=paths, public_key=raw_public_key(key))

    assert excinfo.value.code == validation_module.UNSUPPORTED_RELEASE_RERANKER
    assert events == []
    assert _snapshot(paths) == before


def test_target_no_gpu_on_host_refused_before_bundle_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _local_gpu_config(tmp_path)
    paths = _installed_home(tmp_path, monkeypatch, config)
    key = Ed25519PrivateKey.generate()
    _serve_online(monkeypatch, tmp_path, target_release(), key)
    monkeypatch.setattr(validation_module, "detect_devices", lambda: _devices())
    _forbid(
        monkeypatch,
        update_module,
        "assemble_layered_bundle",
        "fetch_bundle",
        "install",
    )
    events: list[str] = []
    _record_stops(monkeypatch, events)
    before = _snapshot(paths)

    with pytest.raises(validation_module.LocalModelPolicyError) as excinfo:
        update(config=config, paths=paths, public_key=raw_public_key(key))

    assert excinfo.value.code == validation_module.NO_GPU
    assert events == []
    assert _snapshot(paths) == before


def test_target_glibc_too_old_refused_before_bundle_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _local_gpu_config(tmp_path)
    paths = _installed_home(tmp_path, monkeypatch, config)
    key = Ed25519PrivateKey.generate()
    _serve_online(monkeypatch, tmp_path, target_release(minimum_glibc="2.39"), key)
    monkeypatch.setattr(validation_module, "detect_devices", lambda: _devices("cuda"))
    monkeypatch.setattr(validation_module, "libc_ver", lambda: ("glibc", "2.31"))
    _forbid(
        monkeypatch,
        update_module,
        "assemble_layered_bundle",
        "fetch_bundle",
        "install",
    )
    events: list[str] = []
    _record_stops(monkeypatch, events)
    before = _snapshot(paths)

    with pytest.raises(UnsupportedPlatformError):
        update(config=config, paths=paths, public_key=raw_public_key(key))

    assert events == []
    assert _snapshot(paths) == before


def test_offline_manifest_target_refused_before_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _local_gpu_config(tmp_path)
    paths = _installed_home(tmp_path, monkeypatch, config)
    key = Ed25519PrivateKey.generate()
    manifest = write_signed_manifest(
        tmp_path / "offline", target_release(gpu_reranker=False), key
    )
    monkeypatch.setattr(validation_module, "detect_devices", lambda: _devices("cuda"))
    _forbid(monkeypatch, update_module, "fetch_bundle", "install")
    events: list[str] = []
    _record_stops(monkeypatch, events)
    before = _snapshot(paths)

    with pytest.raises(validation_module.LocalModelPolicyError) as excinfo:
        update(
            config=config,
            paths=paths,
            manifest_path=manifest,
            bundle=tmp_path / "offline" / "bundle",
            public_key=raw_public_key(key),
        )

    assert excinfo.value.code == validation_module.UNSUPPORTED_RELEASE_RERANKER
    assert events == []
    assert _snapshot(paths) == before


@pytest.mark.parametrize(
    ("signature", "error"),
    [
        pytest.param("foreign-key", SignatureVerificationError, id="foreign-signature"),
        pytest.param("missing", ConfigurationError, id="missing-signature"),
    ],
)
def test_offline_manifest_signature_is_verified_before_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    signature: str,
    error: type[InstallerError],
) -> None:
    config = _config()
    paths = _installed_home(tmp_path, monkeypatch, config)
    key = Ed25519PrivateKey.generate()
    offline = tmp_path / "offline"
    manifest = write_signed_manifest(offline, target_release(), key)
    if signature == "missing":
        manifest.with_suffix(".sig").unlink()
    else:
        write_signed_manifest(offline, target_release(), Ed25519PrivateKey.generate())
    _forbid(monkeypatch, update_module, "fetch_bundle", "install")
    events: list[str] = []
    _record_stops(monkeypatch, events)
    before = _snapshot(paths)

    with pytest.raises(error):
        update(
            config=config,
            paths=paths,
            manifest_path=manifest,
            bundle=offline / "bundle",
            public_key=raw_public_key(key),
        )

    assert events == []
    assert _snapshot(paths) == before


def test_gpu_target_is_checked_once_before_the_bundle_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _local_gpu_config(tmp_path)
    paths = _installed_home(tmp_path, monkeypatch, config)
    key = Ed25519PrivateKey.generate()
    _serve_online(monkeypatch, tmp_path, target_release(), key)
    probes: list[str] = []

    def probe() -> list[hardware.Device]:
        probes.append("probe")
        return _devices("cuda")

    monkeypatch.setattr(validation_module, "detect_devices", probe)
    monkeypatch.setattr(update_module, "fetch_bundle", _reached)
    events: list[str] = []
    _record_stops(monkeypatch, events)

    with pytest.raises(_Reached):
        update(config=config, paths=paths, public_key=raw_public_key(key))

    assert probes == ["probe"]
    assert events == []


def test_api_config_is_checked_without_any_device_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config()
    paths = _installed_home(tmp_path, monkeypatch, config)
    key = Ed25519PrivateKey.generate()
    _serve_online(monkeypatch, tmp_path, target_release(gpu_reranker=False), key)
    monkeypatch.setattr(validation_module, "detect_devices", _probe_must_not_run)
    monkeypatch.setattr(update_module, "fetch_bundle", _reached)
    events: list[str] = []
    _record_stops(monkeypatch, events)

    with pytest.raises(_Reached):
        update(config=config, paths=paths, public_key=raw_public_key(key))

    assert events == []


def test_offline_update_checks_then_stops_then_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config()
    paths = _installed_home(tmp_path, monkeypatch, config)
    key = Ed25519PrivateKey.generate()
    manifest = write_signed_manifest(
        tmp_path / "offline", target_release(gpu_reranker=False), key
    )
    events: list[str] = []
    _record_stops(monkeypatch, events)

    def install(**_kwargs: Any) -> dict[str, Any]:
        events.append("install")
        raise _Reached("install runs only after the check and the stop")

    monkeypatch.setattr(update_module, "install", install)

    with pytest.raises(_Reached):
        update(
            config=config,
            paths=paths,
            manifest_path=manifest,
            bundle=tmp_path / "offline" / "bundle",
            public_key=raw_public_key(key),
        )

    assert events == ["stop", "install"]


@pytest.mark.parametrize(
    ("failure", "typed"),
    [
        pytest.param(
            ConfigurationError("local config refused after the switch"),
            True,
            id="installer-error",
        ),
        pytest.param(OSError("disk full after the switch"), False, id="other-error"),
    ],
)
def test_rollback_restores_the_active_release_when_a_step_after_the_switch_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    typed: bool,
) -> None:
    paths = _installed_home(
        tmp_path, monkeypatch, _config(), releases=("5.0.5", "5.0.6")
    )
    # Fail-closed rollback needs a known candidate schema even with no database.
    _ship_rounds_migrations(paths.release_dir("5.0.5"), 14)
    _ship_rounds_migrations(paths.release_dir("5.0.6"), 15)
    local_config = paths.config_dir / "local-config.json"
    local_config.write_text('{"local": "verified"}', encoding="utf-8")
    original = local_config.read_bytes()

    def write_then_fail(*_args: Any, **_kwargs: Any) -> None:
        local_config.write_bytes(b"half-written")
        raise failure

    monkeypatch.setattr(
        update_module, "verify_bundle_tree", lambda *_a, **_k: {"status": "passed"}
    )
    monkeypatch.setattr(update_module, "write_local_config", write_then_fail)
    events: list[str] = []
    _record_stops(monkeypatch, events)

    if typed:
        with pytest.raises(InstallerError) as excinfo:
            rollback(paths=paths)
        assert excinfo.value is failure
    else:
        with pytest.raises(
            RuntimeError, match="rollback failed and active release was restored"
        ) as excinfo:
            rollback(paths=paths)
        assert not isinstance(excinfo.value, InstallerError)
        assert excinfo.value.__cause__ is failure

    assert paths.current_link.resolve() == paths.release_dir("5.0.6").resolve()
    assert local_config.read_bytes() == original
    assert events == ["stop"]


def _ship_rounds_migrations(release: Path, latest: int) -> None:
    directory = (
        release / "python" / "local" / "ledgermind_local" / "persistence" / "rounds_migrations"
    )
    directory.mkdir(parents=True, exist_ok=True)
    for version in range(1, latest + 1):
        (directory / f"{version:04d}_step.sql").write_text("SELECT 1;", encoding="utf-8")


def _write_rounds_db(path: Path, schema: int, marker: str) -> None:
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE schema_migrations (version INTEGER, checksum TEXT)")
        connection.executemany(
            "INSERT INTO schema_migrations VALUES (?, 'x')",
            [(version,) for version in range(1, schema + 1)],
        )
        connection.execute("CREATE TABLE marker (value TEXT)")
        connection.execute("INSERT INTO marker VALUES (?)", (marker,))
        connection.commit()
    finally:
        connection.close()


def _rounds_marker(path: Path) -> str:
    import sqlite3

    connection = sqlite3.connect(path)
    try:
        return str(connection.execute("SELECT value FROM marker").fetchone()[0])
    finally:
        connection.close()


def _schema_change_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[InstallerPaths, Path]:
    """5.0.5 ships rounds migrations up to 14, the active 5.0.6 up to 15."""

    paths = _installed_home(
        tmp_path, monkeypatch, _config(), releases=("5.0.5", "5.0.6")
    )
    _ship_rounds_migrations(paths.release_dir("5.0.5"), 14)
    _ship_rounds_migrations(paths.release_dir("5.0.6"), 15)
    database = paths.memory_data_dir / "rounds.db"
    _write_rounds_db(database, 15, "after-update")
    monkeypatch.setattr(
        update_module, "verify_bundle_tree", lambda *_a, **_k: {"status": "passed"}
    )
    monkeypatch.setattr(update_module, "doctor", lambda **_k: {"status": "passed"})
    monkeypatch.setattr(update_module, "write_local_config", lambda *_a, **_k: None)
    return paths, database


def _keep_snapshot(paths: InstallerPaths, schema: int, marker: str) -> None:
    directory = paths.state_dir / "rollback-snapshots" / "5.0.5"
    _write_rounds_db(directory / "rounds.db", schema, marker)
    (directory / "snapshot.json").write_text(
        json.dumps(
            {"release_version": "5.0.5", "schema_version": schema, "created_at": 0}
        ),
        encoding="utf-8",
    )


def test_rollback_refuses_a_release_that_cannot_open_the_memory_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, database = _schema_change_home(tmp_path, monkeypatch)
    events: list[str] = []
    _record_stops(monkeypatch, events)

    with pytest.raises(ConfigurationError, match="no database snapshot"):
        rollback(paths=paths)

    assert events == []
    assert paths.current_link.resolve() == paths.release_dir("5.0.6").resolve()
    assert _rounds_marker(database) == "after-update"


def test_rollback_across_schema_change_needs_explicit_snapshot_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, database = _schema_change_home(tmp_path, monkeypatch)
    _keep_snapshot(paths, 14, "before-update")
    events: list[str] = []
    _record_stops(monkeypatch, events)

    with pytest.raises(ConfigurationError, match="--restore-database-snapshot"):
        rollback(paths=paths)
    assert events == []
    assert _rounds_marker(database) == "after-update"
    assert rollback(paths=paths, dry_run=True)["database_snapshot_required"] is True

    result = rollback(paths=paths, restore_database_snapshot=True)

    assert events == ["stop"]
    assert paths.current_link.resolve() == paths.release_dir("5.0.5").resolve()
    assert _rounds_marker(database) == "before-update"
    kept = Path(result["replaced_database_copy"]) / "rounds.db"
    assert _rounds_marker(kept) == "after-update"


def test_failed_snapshot_rollback_puts_the_newer_database_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, database = _schema_change_home(tmp_path, monkeypatch)
    _keep_snapshot(paths, 14, "before-update")
    _record_stops(monkeypatch, [])
    monkeypatch.setattr(update_module, "doctor", lambda **_k: {"status": "failed"})

    with pytest.raises(RuntimeError, match="rollback failed"):
        rollback(paths=paths, restore_database_snapshot=True)

    assert paths.current_link.resolve() == paths.release_dir("5.0.6").resolve()
    assert _rounds_marker(database) == "after-update"
    assert not list((paths.state_dir / "rollback-snapshots").glob("replaced-*"))


def test_snapshot_newer_than_the_release_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, _database = _schema_change_home(tmp_path, monkeypatch)
    _keep_snapshot(paths, 15, "also-too-new")
    _record_stops(monkeypatch, [])

    with pytest.raises(ConfigurationError, match="no database snapshot"):
        rollback(paths=paths, restore_database_snapshot=True)


def test_rollback_with_compatible_schema_leaves_the_database_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, database = _schema_change_home(tmp_path, monkeypatch)
    _write_rounds_db(database, 14, "compatible")
    _record_stops(monkeypatch, [])

    result = rollback(paths=paths)

    assert paths.current_link.resolve() == paths.release_dir("5.0.5").resolve()
    assert _rounds_marker(database) == "compatible"
    assert "replaced_database_copy" not in result


def _ship_migrations_at(base: Path, latest: int) -> None:
    directory = base / "ledgermind_local" / "persistence" / "rounds_migrations"
    directory.mkdir(parents=True, exist_ok=True)
    for version in range(1, latest + 1):
        (directory / f"{version:04d}_step.sql").write_text(
            "SELECT 1;", encoding="utf-8"
        )


def test_release_rounds_schema_version_skips_empty_first_layout(tmp_path: Path) -> None:
    release = tmp_path / "release"
    empty = (
        release
        / "python"
        / "local"
        / "ledgermind_local"
        / "persistence"
        / "rounds_migrations"
    )
    empty.mkdir(parents=True)
    _ship_migrations_at(release / "python" / "site-packages", 15)

    assert update_module._release_rounds_schema_version(release) == 15


def test_release_rounds_schema_version_supports_src_layout(tmp_path: Path) -> None:
    release = tmp_path / "release"
    _ship_migrations_at(release / "python" / "local" / "src", 9)

    assert update_module._release_rounds_schema_version(release) == 9


def test_release_rounds_schema_version_first_non_empty_layout_wins(
    tmp_path: Path,
) -> None:
    release = tmp_path / "release"
    _ship_migrations_at(release / "python" / "local", 14)
    _ship_migrations_at(release / "python" / "site-packages", 99)

    assert update_module._release_rounds_schema_version(release) == 14


def _remove_candidate_migrations(paths: InstallerPaths) -> None:
    import shutil

    candidate = paths.release_dir("5.0.5")
    for base in (
        candidate / "python" / "local" / "src",
        candidate / "python" / "local",
        candidate / "python" / "site-packages",
    ):
        shutil.rmtree(
            base / "ledgermind_local" / "persistence" / "rounds_migrations",
            ignore_errors=True,
        )


def test_rollback_refuses_when_candidate_schema_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, database = _schema_change_home(tmp_path, monkeypatch)
    _remove_candidate_migrations(paths)
    events: list[str] = []
    _record_stops(monkeypatch, events)

    with pytest.raises(ConfigurationError, match="schema unknown"):
        rollback(paths=paths)
    with pytest.raises(ConfigurationError, match="schema unknown"):
        rollback(paths=paths, dry_run=True)

    assert events == []
    assert paths.current_link.resolve() == paths.release_dir("5.0.6").resolve()
    assert _rounds_marker(database) == "after-update"


def test_rollback_refuses_unknown_candidate_even_with_snapshot_and_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, database = _schema_change_home(tmp_path, monkeypatch)
    _remove_candidate_migrations(paths)
    _keep_snapshot(paths, 14, "before-update")
    events: list[str] = []
    _record_stops(monkeypatch, events)

    with pytest.raises(ConfigurationError, match="schema unknown"):
        rollback(paths=paths, restore_database_snapshot=True)

    assert events == []
    assert _rounds_marker(database) == "after-update"


def test_rollback_refuses_when_database_unreadable_without_snapshot_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, database = _schema_change_home(tmp_path, monkeypatch)
    database.write_bytes(b"not sqlite")
    _keep_snapshot(paths, 14, "before-update")
    events: list[str] = []
    _record_stops(monkeypatch, events)

    with pytest.raises(ConfigurationError, match="--restore-database-snapshot"):
        rollback(paths=paths)

    assert events == []
    assert database.read_bytes() == b"not sqlite"
    assert paths.current_link.resolve() == paths.release_dir("5.0.6").resolve()


def test_rollback_restores_snapshot_when_database_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, database = _schema_change_home(tmp_path, monkeypatch)
    database.write_bytes(b"not sqlite")
    _keep_snapshot(paths, 14, "before-update")
    events: list[str] = []
    _record_stops(monkeypatch, events)

    assert rollback(paths=paths, dry_run=True)["database_snapshot_required"] is True
    result = rollback(paths=paths, restore_database_snapshot=True)

    assert events == ["stop"]
    assert paths.current_link.resolve() == paths.release_dir("5.0.5").resolve()
    assert _rounds_marker(database) == "before-update"
    kept = Path(result["replaced_database_copy"]) / "rounds.db"
    assert kept.read_bytes() == b"not sqlite"


def test_rollback_refuses_when_database_unreadable_and_no_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, database = _schema_change_home(tmp_path, monkeypatch)
    database.write_bytes(b"not sqlite")
    events: list[str] = []
    _record_stops(monkeypatch, events)

    with pytest.raises(ConfigurationError, match="schema cannot be read"):
        rollback(paths=paths, restore_database_snapshot=True)

    assert events == []
    assert database.read_bytes() == b"not sqlite"


def test_rollback_allowed_when_database_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, database = _schema_change_home(tmp_path, monkeypatch)
    database.unlink(missing_ok=True)
    events: list[str] = []
    _record_stops(monkeypatch, events)

    assert rollback(paths=paths, dry_run=True)["database_snapshot_required"] is False
    result = rollback(paths=paths)

    assert events == ["stop"]
    assert paths.current_link.resolve() == paths.release_dir("5.0.5").resolve()
    assert not database.exists()
    assert "replaced_database_copy" not in result


def test_update_that_changes_the_schema_keeps_a_snapshot_for_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config()
    paths = _installed_home(tmp_path, monkeypatch, config, releases=("5.0.6",))
    _ship_rounds_migrations(paths.release_dir("5.0.6"), 14)
    database = paths.memory_data_dir / "rounds.db"
    _write_rounds_db(database, 14, "before-update")
    key = Ed25519PrivateKey.generate()
    manifest = write_signed_manifest(
        tmp_path / "offline", target_release(gpu_reranker=False), key
    )
    _record_stops(monkeypatch, [])

    def install(**_kwargs: Any) -> dict[str, Any]:
        release = paths.release_dir("5.0.7")
        release.mkdir(parents=True)
        _ship_rounds_migrations(release, 15)
        paths.current_link.unlink()
        paths.current_link.symlink_to(release)
        _write_rounds_db(database, 15, "after-update")
        return {"status": "passed", "release_version": "5.0.7"}

    monkeypatch.setattr(update_module, "install", install)
    monkeypatch.setattr(update_module, "doctor", lambda **_k: {"status": "passed"})

    result = update(
        config=config,
        paths=paths,
        manifest_path=manifest,
        bundle=tmp_path / "offline" / "bundle",
        public_key=raw_public_key(key),
    )

    assert result["rollback_available"] is True
    assert result["rollback_restores_database_snapshot"] is True
    snapshot = paths.state_dir / "rollback-snapshots" / "5.0.6"
    assert _rounds_marker(snapshot / "rounds.db") == "before-update"
    assert json.loads((snapshot / "snapshot.json").read_text())["schema_version"] == 14


def test_replaced_database_copy_survives_snapshot_prune_on_next_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config()
    paths = _installed_home(tmp_path, monkeypatch, config, releases=("5.0.6",))
    _ship_rounds_migrations(paths.release_dir("5.0.6"), 14)
    database = paths.memory_data_dir / "rounds.db"
    _write_rounds_db(database, 14, "before-update")
    # A rollback with --restore-database-snapshot keeps the newer database
    # beside the snapshots as replaced-<version>-<time>; pruning must never
    # delete it, while a snapshot whose release is gone is still dropped.
    snapshots = paths.state_dir / "rollback-snapshots"
    replaced = snapshots / "replaced-5.0.6-1700000000"
    _write_rounds_db(replaced / "rounds.db", 15, "replaced-copy")
    orphan = snapshots / "9.9.9"
    _write_rounds_db(orphan / "rounds.db", 14, "orphaned-snapshot")
    key = Ed25519PrivateKey.generate()
    manifest = write_signed_manifest(
        tmp_path / "offline", target_release(gpu_reranker=False), key
    )
    _record_stops(monkeypatch, [])

    def install(**_kwargs: Any) -> dict[str, Any]:
        release = paths.release_dir("5.0.7")
        release.mkdir(parents=True)
        _ship_rounds_migrations(release, 15)
        paths.current_link.unlink()
        paths.current_link.symlink_to(release)
        _write_rounds_db(database, 15, "after-update")
        return {"status": "passed", "release_version": "5.0.7"}

    monkeypatch.setattr(update_module, "install", install)
    monkeypatch.setattr(update_module, "doctor", lambda **_k: {"status": "passed"})

    update(
        config=config,
        paths=paths,
        manifest_path=manifest,
        bundle=tmp_path / "offline" / "bundle",
        public_key=raw_public_key(key),
    )

    assert _rounds_marker(replaced / "rounds.db") == "replaced-copy"
    assert not orphan.exists()


def test_rounds_schema_version_accepts_a_relative_database_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_rounds_db(tmp_path / "relative" / "rounds.db", 7, "relative-path")
    monkeypatch.chdir(tmp_path)
    relative = Path("relative") / "rounds.db"
    assert not relative.is_absolute()
    assert update_module._rounds_schema_version(relative) == 7
    assert (
        update_module._rounds_schema_version(Path("relative") / "missing.db") is None
    )


def test_write_sqlite_copy_accepts_a_relative_source_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_rounds_db(tmp_path / "relative" / "rounds.db", 7, "relative-path")
    monkeypatch.chdir(tmp_path)
    relative = Path("relative") / "rounds.db"
    assert not relative.is_absolute()

    destination = tmp_path / "copy" / "rounds.db"
    update_module._write_sqlite_copy(relative, destination)

    assert _rounds_marker(destination) == "relative-path"
    assert update_module._rounds_schema_version(destination) == 7
    assert destination.stat().st_mode & 0o777 == 0o600


def test_update_with_a_relative_memory_data_path_keeps_a_rollback_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config().model_copy(update={"memory_data_path": "relative-memory"})
    paths = _installed_home(tmp_path, monkeypatch, config, releases=("5.0.6",))
    _ship_rounds_migrations(paths.release_dir("5.0.6"), 14)
    monkeypatch.chdir(tmp_path)
    database = Path("relative-memory") / "rounds.db"
    assert not database.is_absolute()
    _write_rounds_db(database, 14, "before-update")
    key = Ed25519PrivateKey.generate()
    manifest = write_signed_manifest(
        tmp_path / "offline", target_release(gpu_reranker=False), key
    )
    _record_stops(monkeypatch, [])

    def install(**_kwargs: Any) -> dict[str, Any]:
        release = paths.release_dir("5.0.7")
        release.mkdir(parents=True)
        _ship_rounds_migrations(release, 15)
        paths.current_link.unlink()
        paths.current_link.symlink_to(release)
        _write_rounds_db(database, 15, "after-update")
        return {"status": "passed", "release_version": "5.0.7"}

    monkeypatch.setattr(update_module, "install", install)
    monkeypatch.setattr(update_module, "doctor", lambda **_k: {"status": "passed"})

    result = update(
        config=config,
        paths=paths,
        manifest_path=manifest,
        bundle=tmp_path / "offline" / "bundle",
        public_key=raw_public_key(key),
    )

    assert result["rollback_available"] is True
    assert result["rollback_restores_database_snapshot"] is True
    assert _rounds_marker(database) == "after-update"
    snapshot = paths.state_dir / "rollback-snapshots" / "5.0.6"
    assert _rounds_marker(snapshot / "rounds.db") == "before-update"
    assert json.loads((snapshot / "snapshot.json").read_text())["schema_version"] == 14
