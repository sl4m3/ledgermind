from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from ledgermind_local.installer.config_writer import write_installer_config
from ledgermind_local.installer.lock import is_update_lock_held
from ledgermind_local.installer.models import (
    EmbeddingApiConfig,
    EmbeddingConfig,
    GenerationConfig,
    InstallerConfig,
)
from ledgermind_local.installer.operations.update import (
    _update_barrier,
    rollback,
    update,
)
from ledgermind_local.installer.paths import InstallerPaths
from ledgermind_local.runtime.supervisor import RuntimeSupervisor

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


def test_update_barrier_recovers_after_sigkill(tmp_path: Path) -> None:
    home = tmp_path / "home"
    paths = InstallerPaths(home_override=home)
    script = (
        "import time\n"
        "from ledgermind_local.installer.operations.update import _update_barrier\n"
        "from ledgermind_local.installer.paths import InstallerPaths\n"
        f"paths = InstallerPaths(home_override={str(home)!r})\n"
        "with _update_barrier(paths):\n"
        "    print('READY', flush=True)\n"
        "    time.sleep(60)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        ready = proc.stdout.readline().strip()
        assert ready == "READY", proc.stderr.read() if proc.stderr else ""
        assert is_update_lock_held(paths.update_lock)

        with pytest.raises(
            RuntimeError, match="another runtime update is already in progress"
        ) as exc_info, _update_barrier(paths):
            pass
        assert str(paths.update_lock) in str(exc_info.value)

        supervisor = RuntimeSupervisor(
            paths,
            commands={"local": ("/bin/sleep", "60")},
        )
        with pytest.raises(RuntimeError, match="update is in progress") as rt_exc:
            supervisor.acquire(client="agent", session_id="one")
        assert str(paths.update_lock) in str(rt_exc.value)
    finally:
        proc.kill()
        proc.wait(timeout=5)

    assert not is_update_lock_held(paths.update_lock)

    with _update_barrier(paths):
        assert is_update_lock_held(paths.update_lock)
    assert not is_update_lock_held(paths.update_lock)

    supervisor = RuntimeSupervisor(
        paths,
        commands={"local": ("/bin/sleep", "60")},
    )
    try:
        lease = supervisor.acquire(client="agent", session_id="after-sigkill")
        assert lease["started"] is True
    finally:
        supervisor.stop(force=True)


def test_runtime_heartbeat_blocked_during_update(tmp_path: Path) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    supervisor = RuntimeSupervisor(
        paths,
        commands={"local": ("/bin/sleep", "60")},
    )
    try:
        lease = supervisor.acquire(client="agent", session_id="one")
        lease_id = str(lease["lease_id"])
        with _update_barrier(paths):
            with pytest.raises(
                RuntimeError, match="update is in progress"
            ) as exc_info:
                supervisor.heartbeat(lease_id)
            assert str(paths.update_lock) in str(exc_info.value)
    finally:
        supervisor.stop(force=True)


def test_dry_run_update_and_rollback_do_not_acquire_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = InstallerPaths(home_override=tmp_path / "home")
    paths.ensure()
    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    cfg = _config()
    write_installer_config(cfg, paths)

    for version in ("1.0.1", "1.0.2"):
        rel = paths.release_dir(version)
        rel.mkdir(parents=True, exist_ok=True)
        (rel / "bundle-manifest.json").write_text(
            json.dumps({"release_version": version}),
            encoding="utf-8",
        )
        # Fail-closed rollback needs a known candidate schema (no database here).
        migrations = (
            rel
            / "python"
            / "local"
            / "ledgermind_local"
            / "persistence"
            / "rounds_migrations"
        )
        migrations.mkdir(parents=True, exist_ok=True)
        (migrations / "0001_initial.sql").write_text("SELECT 1;", encoding="utf-8")
    paths.current_link.symlink_to(paths.release_dir("1.0.2"))
    monkeypatch.setattr(
        update_module,
        "verify_bundle_tree",
        lambda *_a, **_k: {"status": "passed"},
    )

    update_res = update(config=cfg, paths=paths, dry_run=True)
    assert update_res["status"] == "dry_run"
    assert not paths.update_lock.exists()

    rollback_res = rollback(paths=paths, dry_run=True)
    assert rollback_res["status"] == "dry_run"
    assert rollback_res["release_version"] == "1.0.1"
    assert not paths.update_lock.exists()

    with _update_barrier(paths):
        assert update(config=cfg, paths=paths, dry_run=True)["status"] == "dry_run"
        assert rollback(paths=paths, dry_run=True)["status"] == "dry_run"


def test_legacy_update_in_progress_marker_file_does_not_block(tmp_path: Path) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    paths.runtime_dir.mkdir(parents=True, exist_ok=True)
    (paths.runtime_dir / "update-in-progress").write_text(
        "pid=999999\n", encoding="utf-8"
    )

    with _update_barrier(paths):
        assert is_update_lock_held(paths.update_lock)

    supervisor = RuntimeSupervisor(
        paths,
        commands={"local": ("/bin/sleep", "60")},
    )
    try:
        lease = supervisor.acquire(client="agent", session_id="one")
        assert lease["started"] is True
    finally:
        supervisor.stop(force=True)
