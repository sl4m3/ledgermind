"""Migration from 5.0.x local CPU reranker configurations (plan section 11)."""

from __future__ import annotations

import builtins
import getpass
import hashlib
import importlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _signed_release import raw_public_key, target_release, write_signed_manifest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_reranker_install_order import _local_reranker, _manifest_payload
from test_update_system import _config as _update_config

from ledgermind_local.installer import cli, hardware
from ledgermind_local.installer.config_writer import (
    load_installer_config,
    write_installer_config,
)
from ledgermind_local.installer.errors import (
    ConfigurationError,
    ExitCode,
    InstallerError,
)
from ledgermind_local.installer.manifest import InstallManifest
from ledgermind_local.installer.models import (
    EmbeddingConfig,
    InstallerConfig,
    LocalEmbeddingConfig,
    RerankerConfig,
    RerankerLocalConfig,
)
from ledgermind_local.installer.operations.status import status
from ledgermind_local.installer.paths import InstallerPaths
from ledgermind_local.installer.reranker import validation as validation_module
from ledgermind_local.installer.reranker.validation import (
    NO_GPU,
    REMEDIATION,
    LocalModelPolicyError,
)
from ledgermind_local.installer.secret_refs import GENERATION_SECRET_REF
from ledgermind_local.runtime.supervisor import RuntimeSupervisor

doctor_mod = importlib.import_module("ledgermind_local.installer.operations.doctor")
update_mod = importlib.import_module("ledgermind_local.installer.operations.update")
uninstall_mod = importlib.import_module(
    "ledgermind_local.installer.operations.uninstall"
)
configure_mod = importlib.import_module(
    "ledgermind_local.installer.operations.configure"
)
install_mod = importlib.import_module("ledgermind_local.installer.operations.install")

LEGACY = "LEGACY_CPU_RERANKER"
# RuntimeSupervisor.status() appends a pid line to this lock on every call,
# whatever the configuration; it is the only change allowed for doctor/status.
RUNTIME_LOCK = ".local/state/ledgermind/runtime.lock"
DRY_RUN_RERANKER_NOTE = (
    "Dry run: the reranker choice is not saved; ledgermind update will ask again."
)


def _legacy_cpu_config() -> InstallerConfig:
    """Configuration written by 5.0.x for a local CPU reranker."""

    return _update_config().model_copy(
        update={
            "reranker": RerankerConfig(
                mode="local",
                local=RerankerLocalConfig(
                    model_path="/legacy/reranker/model",
                    runtime_path="/legacy/reranker/runtime",
                    device="cpu",
                ),
            )
        }
    )


def _make_release(paths: InstallerPaths, version: str) -> Path:
    release = paths.release_dir(version)
    release.mkdir(parents=True, exist_ok=True)
    (release / "bundle-manifest.json").write_text(
        json.dumps({"release_version": version}), encoding="utf-8"
    )
    return release


def _install_release(paths: InstallerPaths, version: str) -> Path:
    paths.ensure()
    release = _make_release(paths, version)
    paths.current_link.parent.mkdir(parents=True, exist_ok=True)
    paths.current_link.symlink_to(release)
    return release


def _home_with_config(tmp_path: Path, config: InstallerConfig) -> InstallerPaths:
    """An installed 5.0.5 release whose configuration on disk is ``config``."""

    paths = InstallerPaths(home_override=tmp_path / "home")
    paths.ensure()
    write_installer_config(config, paths)
    _install_release(paths, "5.0.5")
    return paths


def _legacy_home(tmp_path: Path) -> InstallerPaths:
    """An installed 5.0.x layout whose reranker is a local CPU model."""

    return _home_with_config(tmp_path, _legacy_cpu_config())


def _tree(root: Path) -> dict[str, tuple[str, bytes | str]]:
    """Every file, directory and symlink under root, for no-change assertions."""

    tree: dict[str, tuple[str, bytes | str]] = {}
    for current, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            path = Path(current) / name
            key = path.relative_to(root).as_posix()
            if path.is_symlink():
                tree[key] = ("symlink", os.readlink(path))
            elif path.is_file():
                tree[key] = ("file", path.read_bytes())
            else:
                tree[key] = ("dir", "")
    return tree


def _changed(
    before: dict[str, tuple[str, bytes | str]],
    after: dict[str, tuple[str, bytes | str]],
) -> set[str]:
    """Relative paths whose type, content, or symlink target differs."""

    return {
        key for key in before.keys() | after.keys() if before.get(key) != after.get(key)
    }


def _forbid(monkeypatch: pytest.MonkeyPatch, module: Any, *names: str) -> None:
    """Make each named function fail the test if it is reached."""

    def make(name: str) -> Any:
        def reached(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError(f"{name} must not run for an invalid configuration")

        return reached

    for name in names:
        monkeypatch.setattr(module, name, make(name))


def _stub_supervisor(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[str]:
    """Replace RuntimeSupervisor in one module; the returned list records stops."""

    calls: list[str] = []

    class _Supervisor:
        def __init__(self, _paths: InstallerPaths) -> None:
            pass

        def stop(self, *, force: bool = False) -> None:
            calls.append("stop")

    monkeypatch.setattr(module, "RuntimeSupervisor", _Supervisor)
    return calls


def _stub_provider_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep doctor offline: the CLI runs provider probes by default."""

    monkeypatch.setattr(
        doctor_mod, "probe_generation", lambda *_a, **_k: {"status": "passed"}
    )
    monkeypatch.setattr(
        doctor_mod, "probe_embedding_api", lambda *_a, **_k: {"status": "passed"}
    )


def test_update_refuses_legacy_cpu_reranker_before_fetch_stop_or_file_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _legacy_home(tmp_path)
    home = tmp_path / "home"
    before = _tree(home)
    _forbid(
        monkeypatch,
        update_mod,
        "fetch_manifest",
        "fetch_bundle",
        "assemble_layered_bundle",
        "install",
    )
    stops = _stub_supervisor(monkeypatch, update_mod)

    with pytest.raises(LocalModelPolicyError) as excinfo:
        update_mod.update(config=_legacy_cpu_config(), paths=paths)

    assert isinstance(excinfo.value, InstallerError)
    assert excinfo.value.code == LEGACY
    assert excinfo.value.details == {"code": LEGACY, "remediation": REMEDIATION[LEGACY]}
    assert stops == []
    assert _tree(home) == before


def test_update_dry_run_refuses_legacy_cpu_reranker_before_any_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _legacy_home(tmp_path)
    home = tmp_path / "home"
    before = _tree(home)
    _forbid(
        monkeypatch,
        update_mod,
        "fetch_manifest",
        "fetch_bundle",
        "assemble_layered_bundle",
        "install",
    )
    stops = _stub_supervisor(monkeypatch, update_mod)

    with pytest.raises(LocalModelPolicyError) as excinfo:
        update_mod.update(config=_legacy_cpu_config(), paths=paths, dry_run=True)

    assert excinfo.value.code == LEGACY
    assert stops == []
    assert _tree(home) == before
    # The same validation leaves a valid configuration's dry run unchanged.
    result = update_mod.update(config=_update_config(), paths=paths, dry_run=True)
    assert result["status"] == "dry_run"


def test_cli_update_prints_code_and_remediation_for_legacy_cpu_reranker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    before = _tree(home)

    assert cli.main(["update", "--home", str(home)]) == int(
        ExitCode.CONFIGURATION_INVALID
    )
    stderr_lines = capsys.readouterr().err.splitlines()
    assert stderr_lines[0].startswith(f"error: {LEGACY}:")
    assert stderr_lines[-1] == f"Remediation: {REMEDIATION[LEGACY]}"
    assert _tree(home) == before

    assert cli.main(["update", "--json", "--home", str(home)]) == int(
        ExitCode.CONFIGURATION_INVALID
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
    assert payload["remediation"] == REMEDIATION[LEGACY]
    assert _tree(home) == before


def test_install_refusal_inside_update_keeps_installer_error_and_previous_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = InstallerPaths(home_override=tmp_path / "home")
    previous = _install_release(paths, "5.0.4")
    key = Ed25519PrivateKey.generate()
    # A genuinely signed target that this host can run, so the target check passes.
    manifest = write_signed_manifest(tmp_path / "offline", target_release(), key)
    _forbid(monkeypatch, update_mod, "fetch_bundle", "assemble_layered_bundle")
    stops = _stub_supervisor(monkeypatch, update_mod)

    def refuse_inside_install(**_kwargs: Any) -> None:
        # Raised only after the runtime stop, from inside the installation.
        raise LocalModelPolicyError(NO_GPU, detail="requested=cuda; detected=[]")

    monkeypatch.setattr(update_mod, "install", refuse_inside_install)

    with pytest.raises(LocalModelPolicyError) as excinfo:
        update_mod.update(
            config=_update_config(),
            paths=paths,
            manifest_path=manifest,
            bundle=tmp_path / "offline" / "bundle",
            public_key=raw_public_key(key),
        )

    assert isinstance(excinfo.value, InstallerError)
    assert excinfo.value.code == NO_GPU
    assert stops == ["stop"]
    assert paths.current_link.resolve() == previous.resolve()


def test_other_update_failures_stay_wrapped_as_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = InstallerPaths(home_override=tmp_path / "home")
    previous = _install_release(paths, "5.0.4")
    key = Ed25519PrivateKey.generate()
    # A genuinely signed target that this host can run, so the target check passes.
    manifest = write_signed_manifest(tmp_path / "offline", target_release(), key)
    stops = _stub_supervisor(monkeypatch, update_mod)

    def fail_inside_install(**_kwargs: Any) -> None:
        raise OSError("no space left while the release was being installed")

    monkeypatch.setattr(update_mod, "install", fail_inside_install)

    with pytest.raises(RuntimeError, match="previous release was retained") as excinfo:
        update_mod.update(
            config=_update_config(),
            paths=paths,
            manifest_path=manifest,
            bundle=tmp_path / "offline" / "bundle",
            public_key=raw_public_key(key),
        )

    assert not isinstance(excinfo.value, InstallerError)
    assert stops == ["stop"]
    assert paths.current_link.resolve() == previous.resolve()


@pytest.mark.parametrize("dry_run", [False, True])
def test_rollback_to_pre_gpu_release_is_blocked_for_legacy_cpu_reranker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    paths = _legacy_home(tmp_path)
    # A 5.0.x release has no GPU reranker worker, so it cannot serve this config.
    _make_release(paths, "5.0.4")
    home = tmp_path / "home"
    before = _tree(home)
    monkeypatch.setattr(
        update_mod, "verify_bundle_tree", lambda *_a, **_k: {"status": "passed"}
    )
    stops = _stub_supervisor(monkeypatch, update_mod)

    with pytest.raises(LocalModelPolicyError) as excinfo:
        update_mod.rollback(paths=paths, target_version="5.0.4", dry_run=dry_run)

    assert excinfo.value.code == "ROLLBACK_GPU_BLOCKED"
    assert stops == []
    assert _tree(home) == before


@pytest.mark.parametrize("dry_run", [False, True])
def test_rollback_to_gpu_release_still_refuses_legacy_cpu_reranker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    paths = _legacy_home(tmp_path)
    # The release ships the GPU reranker worker, so only the CPU device rule can
    # refuse this rollback.
    candidate = _make_release(paths, "5.1.0")
    worker_dir = candidate / "python" / "local" / "ledgermind_local" / "inference"
    worker_dir.mkdir(parents=True)
    (worker_dir / "reranker_worker.py").write_text("", encoding="utf-8")
    home = tmp_path / "home"
    before = _tree(home)
    monkeypatch.setattr(
        update_mod, "verify_bundle_tree", lambda *_a, **_k: {"status": "passed"}
    )
    _forbid(monkeypatch, update_mod, "doctor")
    stops = _stub_supervisor(monkeypatch, update_mod)

    with pytest.raises(LocalModelPolicyError) as excinfo:
        update_mod.rollback(paths=paths, target_version="5.1.0", dry_run=dry_run)

    assert excinfo.value.code == LEGACY
    assert excinfo.value.details == {"code": LEGACY, "remediation": REMEDIATION[LEGACY]}
    assert stops == []
    assert paths.current_link.resolve() == paths.release_dir("5.0.5").resolve()
    assert _tree(home) == before


def test_doctor_and_status_report_legacy_reranker_code_without_file_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = _legacy_home(tmp_path)
    home = tmp_path / "home"
    before = _tree(home)
    _stub_provider_probes(monkeypatch)

    report = doctor_mod.doctor(
        paths=paths, full_smoke=False, probe_providers=False, verify_integrations=False
    )
    assert report["status"] == "failed"
    assert report["reranker"]["status"] == "invalid"
    assert report["reranker"]["code"] == LEGACY
    assert report["reranker"]["remediation"] == REMEDIATION[LEGACY]
    assert status(paths=paths)["reranker"]["code"] == LEGACY
    assert _changed(before, _tree(home)) <= {RUNTIME_LOCK}

    assert cli.main(["doctor", "--json", "--no-smoke", "--home", str(home)]) == int(
        ExitCode.DOCTOR_FAILED
    )
    doctor_payload = json.loads(capsys.readouterr().out)
    assert doctor_payload["steps"][-1]["data"]["reranker"]["code"] == LEGACY

    assert cli.main(["status", "--json", "--home", str(home)]) == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert status_payload["steps"][-1]["data"]["reranker"]["code"] == LEGACY
    assert _changed(before, _tree(home)) <= {RUNTIME_LOCK}


def test_doctor_and_status_text_show_legacy_reranker_code_and_remediation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    _stub_provider_probes(monkeypatch)
    message = f"{LEGACY}: reranker device=cpu is not supported"

    assert cli.main(["doctor", "--no-smoke", "--home", str(home)]) == int(
        ExitCode.DOCTOR_FAILED
    )
    doctor_text = capsys.readouterr().out
    assert message in doctor_text
    assert REMEDIATION[LEGACY] in doctor_text

    assert cli.main(["status", "--home", str(home)]) == 0
    status_text = capsys.readouterr().out
    assert message in status_text
    assert REMEDIATION[LEGACY] in status_text


def test_export_config_reads_legacy_reranker_without_touching_installation(
    tmp_path: Path,
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    before = _tree(home)
    out = tmp_path / "exported" / "config.json"

    assert cli.main(["export-config", "--out", str(out), "--home", str(home)]) == 0
    exported = json.loads(out.read_text(encoding="utf-8"))
    assert exported["reranker"]["mode"] == "local"
    assert exported["reranker"]["local"]["device"] == "cpu"
    assert _tree(home) == before


def test_uninstall_tolerates_legacy_reranker_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _legacy_home(tmp_path)
    stops = _stub_supervisor(monkeypatch, uninstall_mod)

    result = uninstall_mod.uninstall(paths=paths)

    assert result["status"] == "passed"
    assert result["preserved_config"] is True
    assert stops == ["stop"]
    assert paths.config_file.is_file()


def _host(monkeypatch: pytest.MonkeyPatch, *gpus: str) -> None:
    """One CPU plus the given GPU kinds, as the wizard's device probe reports them."""

    devices = (
        hardware.Device("cpu", True, "test cpu"),
        *(hardware.Device(kind, True, f"test {kind}") for kind in gpus),
    )
    monkeypatch.setattr(hardware, "detect_devices", lambda: devices)


def _signed_catalogs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reranker and embedding catalogs of a signed release, offered without a fetch."""

    manifest = InstallManifest.model_validate(_manifest_payload())
    monkeypatch.setattr(
        cli,
        "_resolve_catalogs",
        lambda *_args: (
            manifest.embedding_catalog,
            manifest.reranker_catalog,
            manifest.gpu_runtime_catalog,
        ),
    )


def _terminal(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """Stdin and stdout count as a terminal that types ``answers``, one per prompt.

    The returned list records every prompt, so it stays empty when none ran.
    """

    replies = iter(answers)
    prompts: list[str] = []

    def answer(prompt: str = "") -> str:
        prompts.append(prompt)
        return next(replies)

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(builtins, "input", answer)
    monkeypatch.setattr(getpass, "getpass", answer)
    return prompts


def _pipes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """No terminal.  A prompt that runs anyway is recorded and fails the call."""

    prompts: list[str] = []

    def refuse(prompt: str = "") -> str:
        prompts.append(prompt)
        raise AssertionError(f"must not prompt without a terminal: {prompt!r}")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(builtins, "input", refuse)
    monkeypatch.setattr(getpass, "getpass", refuse)
    return prompts


def _record_update(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace update() by a stand-in that records its arguments and succeeds."""

    received: dict[str, Any] = {}

    def fake_update(**kwargs: Any) -> dict[str, Any]:
        received.update(kwargs)
        return {
            "status": "passed",
            "previous_version": "5.0.5",
            "release_version": "5.0.6",
        }

    monkeypatch.setattr(cli, "update", fake_update)
    return received


def _legacy_gpu_embedding_config() -> InstallerConfig:
    """A 5.0.x configuration with local GPU embeddings and the 5.0.x CPU reranker."""

    return _legacy_cpu_config().model_copy(
        update={
            "embedding": EmbeddingConfig(
                mode="local",
                local=LocalEmbeddingConfig(
                    catalog_id="nemotron-3-embed-1b-bf16", device="cuda"
                ),
            )
        }
    )


def test_supervisor_starts_without_model_service_for_legacy_api_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _legacy_home(tmp_path)
    home = tmp_path / "home"
    # API embeddings need no local model service, so no local credential either.
    (paths.data_dir / "embedding" / "server.token").unlink()
    before = _tree(home)

    supervisor = cli._runtime(paths)

    assert "embedding" not in supervisor.commands
    assert not [
        part
        for command in supervisor.commands.values()
        for part in command
        if str(part).startswith("--reranker")
    ]
    # Building the supervisor starts nothing, so it announces nothing either.
    assert capsys.readouterr().err == ""
    assert _changed(before, _tree(home)) == set()


def test_supervisor_starts_embedding_without_reranker_args_for_legacy_cpu_embeddings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ledgermind_local.installer.embeddings import runtime_install
    from ledgermind_local.installer.models import LocalEmbeddingConfig

    runtime_root = tmp_path / "embedding-runtime"
    (runtime_root / "site-packages").mkdir(parents=True)
    monkeypatch.setattr(
        runtime_install,
        "runtime_site_packages",
        lambda _runtime_path: runtime_root / "site-packages",
    )
    config = _legacy_cpu_config().model_copy(
        update={
            "embedding": EmbeddingConfig(
                mode="local",
                local=LocalEmbeddingConfig(
                    catalog_id="nemotron-3-embed-1b-bf16",
                    device="cpu",
                    runtime_path=str(runtime_root),
                ),
            )
        }
    )
    paths = _home_with_config(tmp_path, config)

    supervisor = cli._runtime(paths)

    embedding = [str(part) for part in supervisor.commands["embedding"]]
    assert embedding[embedding.index("--device") + 1] == "cpu"
    assert not [part for part in embedding if part.startswith("--reranker")]
    assert capsys.readouterr().err == ""


def _runtime_reply(
    monkeypatch: pytest.MonkeyPatch, command: str, reply: dict[str, Any]
) -> None:
    """Make one RuntimeSupervisor command answer ``reply``; nothing real starts."""

    def answer(_self: object, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return reply

    monkeypatch.setattr(RuntimeSupervisor, command, answer)


def test_runtime_acquire_that_starts_services_warns_once_for_legacy_cpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    _runtime_reply(
        monkeypatch,
        "acquire",
        {
            "lease_id": "lease-1",
            "endpoint": "http://127.0.0.1:8767",
            "expires_at": "2026-11-28T12:00:00Z",
            "started": True,
        },
    )

    assert (
        cli.main(
            [
                "runtime",
                "acquire",
                "--client",
                "test",
                "--session-id",
                "s1",
                "--home",
                str(home),
            ]
        )
        == 0
    )

    stderr = capsys.readouterr().err
    assert stderr.count(f"warning: {LEGACY}:") == 1
    assert REMEDIATION[LEGACY] in stderr


def test_runtime_acquire_on_running_services_prints_no_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    _runtime_reply(
        monkeypatch,
        "acquire",
        {
            "lease_id": "lease-2",
            "endpoint": "http://127.0.0.1:8767",
            "expires_at": "2026-11-28T12:00:00Z",
            "started": False,
        },
    )

    assert (
        cli.main(
            [
                "runtime",
                "acquire",
                "--client",
                "test",
                "--session-id",
                "s2",
                "--home",
                str(home),
            ]
        )
        == 0
    )

    assert LEGACY not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "command", "reply"),
    [
        (
            ["heartbeat", "--lease-id", "lease-1"],
            "heartbeat",
            {"lease_id": "lease-1", "endpoint": "http://127.0.0.1:8767"},
        ),
        (
            ["release", "--lease-id", "lease-1"],
            "release",
            {"released": True, "active_leases": 0, "stopped": False},
        ),
        (["status"], "status", {"running": True, "active_leases": 1}),
    ],
)
def test_runtime_commands_that_start_nothing_print_no_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    command: str,
    reply: dict[str, Any],
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    _runtime_reply(monkeypatch, command, reply)

    assert cli.main(["runtime", *argv, "--home", str(home)]) == 0

    assert LEGACY not in capsys.readouterr().err


def test_tty_update_choose_api_passes_new_config_to_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _legacy_home(tmp_path)
    home = tmp_path / "home"
    before = _tree(home)
    _host(monkeypatch)
    _signed_catalogs(monkeypatch)
    prompts = _terminal(
        monkeypatch,
        "1",  # API
        "https://provider.example/v1/rerank",  # no default outside OpenRouter
        "",  # reuse the generation token (default: yes)
        "rerank-model",
        "yes",  # apply this reranker
    )
    received = _record_update(monkeypatch)

    assert cli.main(["update", "--home", str(home)]) == 0

    assert len(prompts) == 5
    new_config = received["config"]
    assert new_config.reranker.mode == "api"
    assert new_config.reranker.api is not None
    assert new_config.reranker.api.endpoint == "https://provider.example/v1/rerank"
    assert new_config.reranker.api.model == "rerank-model"
    assert new_config.reranker.api.secret_ref == GENERATION_SECRET_REF
    stored = load_installer_config(paths.config_file)
    assert new_config.model_dump(exclude={"reranker"}) == stored.model_dump(
        exclude={"reranker"}
    )
    # The choice is only held in memory; update() is the step that writes it.
    assert _tree(home) == before


def test_tty_dry_run_update_says_the_reranker_choice_is_not_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _legacy_home(tmp_path)
    home = tmp_path / "home"
    config_sha = hashlib.sha256(paths.config_file.read_bytes()).hexdigest()
    before = _tree(home)
    _host(monkeypatch)
    _signed_catalogs(monkeypatch)
    prompts = _terminal(
        monkeypatch,
        "1",  # API
        "https://provider.example/v1/rerank",  # no default outside OpenRouter
        "",  # reuse the generation token (default: yes)
        "rerank-model",
        "yes",  # apply this reranker
    )

    assert cli.main(["update", "--dry-run", "--home", str(home)]) == 0

    assert len(prompts) == 5
    stderr_lines = capsys.readouterr().err.splitlines()
    assert stderr_lines.count(DRY_RUN_RERANKER_NOTE) == 1
    assert hashlib.sha256(paths.config_file.read_bytes()).hexdigest() == config_sha
    assert _tree(home) == before


def test_tty_update_without_dry_run_prints_no_dry_run_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    _host(monkeypatch)
    _signed_catalogs(monkeypatch)
    prompts = _terminal(
        monkeypatch,
        "1",  # API
        "https://provider.example/v1/rerank",  # no default outside OpenRouter
        "",  # reuse the generation token (default: yes)
        "rerank-model",
        "yes",  # apply this reranker
    )
    _record_update(monkeypatch)

    assert cli.main(["update", "--home", str(home)]) == 0

    assert len(prompts) == 5
    assert DRY_RUN_RERANKER_NOTE not in capsys.readouterr().err.splitlines()


def test_tty_update_choose_gpu_when_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    _host(monkeypatch, "cuda")
    _signed_catalogs(monkeypatch)
    _terminal(monkeypatch, "1", "yes")  # the local GPU is the first offer; confirm
    received = _record_update(monkeypatch)

    assert cli.main(["update", "--home", str(home)]) == 0

    assert "Local GPU" in capsys.readouterr().err
    reranker = received["config"].reranker
    assert reranker.mode == "local"
    assert reranker.local is not None
    assert reranker.local.catalog_id == "qwen3-reranker-0.6b"
    assert reranker.local.device == "cuda"


def test_tty_hides_gpu_option_without_detected_gpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    _host(monkeypatch)
    _signed_catalogs(monkeypatch)
    # Without a GPU the menu is: 1 API, 2 No reranker, 3 Cancel.
    _terminal(monkeypatch, "2", "yes")
    received = _record_update(monkeypatch)

    assert cli.main(["update", "--home", str(home)]) == 0

    stderr = capsys.readouterr().err
    assert "API" in stderr  # the menu was shown, so the absence below is real
    assert "Local GPU" not in stderr
    assert "No reranker" in stderr
    assert received["config"].reranker.mode == "disabled"


def test_tty_shows_no_reranker_with_gpu_embeddings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _home_with_config(tmp_path, _legacy_gpu_embedding_config())
    home = tmp_path / "home"
    _host(monkeypatch, "cuda")
    _signed_catalogs(monkeypatch)
    # Menu: 1 Local GPU on the embeddings' device, 2 API, 3 No reranker, 4 Cancel.
    _terminal(monkeypatch, "1", "yes")
    received = _record_update(monkeypatch)

    assert cli.main(["update", "--home", str(home)]) == 0

    stderr = capsys.readouterr().err
    assert "Local GPU" in stderr  # the menu was shown, so the check below is real
    assert "No reranker" in stderr
    reranker = received["config"].reranker
    assert reranker.mode == "local"
    assert reranker.local is not None
    assert reranker.local.device == "cuda"


def test_tty_accepts_no_reranker_with_gpu_embeddings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_config(tmp_path, _legacy_gpu_embedding_config())
    home = tmp_path / "home"
    _host(monkeypatch, "cuda")
    _signed_catalogs(monkeypatch)
    _terminal(monkeypatch, "3", "yes")  # 3 No reranker, next to GPU embeddings
    received = _record_update(monkeypatch)

    assert cli.main(["update", "--home", str(home)]) == 0

    assert received["config"].reranker.mode == "disabled"
    embedding = received["config"].embedding
    assert embedding.mode == "local"
    assert embedding.local is not None
    assert embedding.local.device == "cuda"


@pytest.mark.parametrize("answer", ["3", "q"])
def test_tty_cancel_refuses_without_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: str,
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    before = _tree(home)
    _host(monkeypatch)
    _signed_catalogs(monkeypatch)
    prompts = _terminal(monkeypatch, answer)  # "3" picks Cancel, "q" leaves the menu
    _forbid(monkeypatch, cli, "update", "configure")

    assert cli.main(["update", "--home", str(home)]) == int(
        ExitCode.CONFIGURATION_INVALID
    )

    assert len(prompts) == 1
    stderr_lines = capsys.readouterr().err.splitlines()
    assert any(line.startswith(f"error: {LEGACY}:") for line in stderr_lines)
    assert stderr_lines[-1] == f"Remediation: {REMEDIATION[LEGACY]}"
    assert _tree(home) == before


def test_up_to_date_applies_choice_via_configure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _legacy_home(tmp_path)
    home = tmp_path / "home"
    _host(monkeypatch)
    _signed_catalogs(monkeypatch)
    _terminal(
        monkeypatch,
        "1",  # API
        "https://provider.example/v1/rerank",
        "",  # reuse the generation token
        "rerank-model",
        "yes",  # apply this reranker
    )
    # The signed release is the installed one, so update() installs nothing.
    monkeypatch.setattr(update_mod, "public_key_from_environment", lambda: b"\x00" * 32)
    monkeypatch.setattr(
        update_mod,
        "fetch_manifest",
        lambda *_a, **_k: (
            tmp_path / "manifest.json",
            tmp_path / "manifest.sig",
            SimpleNamespace(release_version="5.0.5"),
        ),
    )
    _forbid(
        monkeypatch, update_mod, "install", "fetch_bundle", "assemble_layered_bundle"
    )
    stops = _stub_supervisor(monkeypatch, configure_mod)

    assert cli.main(["update", "--skip-provider-probe", "--home", str(home)]) == 0

    assert stops == ["stop"]
    stored = load_installer_config(paths.config_file)
    assert stored.reranker.mode == "api"
    assert stored.reranker.api is not None
    assert stored.reranker.api.model == "rerank-model"
    assert paths.current_link.resolve() == paths.release_dir("5.0.5").resolve()
    assert "chosen configuration applied" in capsys.readouterr().out


def test_configure_provisioning_failure_keeps_previous_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _legacy_home(tmp_path)
    previous_config = paths.config_file.read_bytes()
    previous_profiles = paths.profiles_file.read_bytes()
    devices = (
        hardware.Device("cpu", True, "test cpu"),
        hardware.Device("cuda", True, "test cuda"),
    )
    monkeypatch.setattr(hardware, "detect_devices", lambda: devices)
    monkeypatch.setattr(validation_module, "detect_devices", lambda: devices)
    manifest = InstallManifest.model_validate(_manifest_payload())
    monkeypatch.setattr(install_mod, "load_installed_manifest", lambda _paths: manifest)

    def download_fails(*_args: Any, **_kwargs: Any) -> Any:
        raise ConfigurationError("reranker model download failed")

    monkeypatch.setattr(install_mod, "download_model", download_fails)
    _stub_supervisor(monkeypatch, configure_mod)
    gpu_config = _legacy_cpu_config().model_copy(
        update={"reranker": _local_reranker("cuda")}
    )

    with pytest.raises(ConfigurationError, match="download failed"):
        configure_mod.configure(config=gpu_config, paths=paths)

    # Local models are provisioned before any file is written, so nothing changed.
    assert paths.config_file.read_bytes() == previous_config
    assert paths.profiles_file.read_bytes() == previous_profiles


@pytest.mark.parametrize("flag", ["--json", "--non-interactive"])
def test_json_and_non_interactive_never_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    before = _tree(home)
    _host(monkeypatch, "cuda")
    _signed_catalogs(monkeypatch)
    # A terminal is present, but the flag must still forbid every prompt.
    prompts = _terminal(monkeypatch, "1", "2", "3")
    _forbid(monkeypatch, cli, "update")

    assert cli.main(["update", flag, "--home", str(home)]) == int(
        ExitCode.CONFIGURATION_INVALID
    )

    assert prompts == []
    assert _tree(home) == before
    captured = capsys.readouterr()
    if flag == "--json":
        payload = json.loads(captured.out)
        assert payload["status"] == "failed"
        assert payload["remediation"] == REMEDIATION[LEGACY]
    else:
        assert captured.err.splitlines()[-1] == f"Remediation: {REMEDIATION[LEGACY]}"


def test_web_existing_install_refuses_legacy_without_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    before = _tree(home)
    prompts = _pipes(monkeypatch)
    _forbid(monkeypatch, cli, "update")

    assert cli.main(
        ["install", "--web", "--existing-mode", "update", "--home", str(home)]
    ) == int(ExitCode.CONFIGURATION_INVALID)

    assert prompts == []
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"Remediation: {REMEDIATION[LEGACY]}"
    )
    assert _tree(home) == before


def test_existing_install_update_mode_uses_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    before = _tree(home)
    _host(monkeypatch)
    _signed_catalogs(monkeypatch)
    _terminal(
        monkeypatch,
        "1",  # API
        "https://provider.example/v1/rerank",
        "",  # reuse the generation token
        "rerank-model",
        "yes",  # apply this reranker
    )
    received = _record_update(monkeypatch)

    assert cli.main(["install", "--existing-mode", "update", "--home", str(home)]) == 0

    assert received["config"].reranker.mode == "api"
    assert _tree(home) == before


def _sized_catalogs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Catalogs whose sizes match the signed release: about 1.2 GB and 2.8 GB."""

    reranker_entry: dict[str, object] = {
        "id": "qwen3-reranker-0.6b",
        "runtime_id": "torch-gpu",
        "devices": ["cuda", "rocm"],
        "files": [{"name": "model.safetensors", "size": 1_207_488_344}],
    }
    gpu_runtimes: list[dict[str, object]] = [
        {
            "runtime_id": "torch-gpu",
            "device": "cuda",
            "wheels": [{"name": "torch-cuda.whl", "size": 2_831_684_625}],
        },
        {
            "runtime_id": "torch-gpu",
            "device": "rocm",
            "wheels": [{"name": "torch-rocm.whl", "size": 6_625_478_974}],
        },
    ]
    monkeypatch.setattr(
        cli,
        "_resolve_catalogs",
        lambda *_args: ([], [reranker_entry], gpu_runtimes),
    )


def test_tty_refused_confirmation_returns_to_the_menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    _host(monkeypatch, "cuda")
    _signed_catalogs(monkeypatch)
    # GPU, refused, so the menu comes back; then 3 No reranker, confirmed.
    prompts = _terminal(monkeypatch, "1", "no", "3", "yes")
    received = _record_update(monkeypatch)

    assert cli.main(["update", "--home", str(home)]) == 0

    assert len(prompts) == 4
    stderr = capsys.readouterr().err
    assert stderr.count("Choose a reranker for this release") == 2
    assert "reranker disabled; Core formula order" in stderr
    assert received["config"].reranker.mode == "disabled"


def test_tty_gpu_choice_summary_states_download_sizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _legacy_home(tmp_path)
    home = tmp_path / "home"
    _host(monkeypatch, "cuda")
    _sized_catalogs(monkeypatch)
    _terminal(monkeypatch, "1", "yes")
    received = _record_update(monkeypatch)

    assert cli.main(["update", "--home", str(home)]) == 0

    assert "~1.2 GB model + ~2.8 GB CUDA runtime" in capsys.readouterr().err
    reranker = received["config"].reranker
    assert reranker.mode == "local"
    assert reranker.local is not None
    assert reranker.local.device == "cuda"
