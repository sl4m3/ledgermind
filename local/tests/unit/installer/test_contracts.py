from __future__ import annotations

import io
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path
from urllib.request import Request, urlopen

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ledgermind_local.cli import _build_runtime_supervisor
from ledgermind_local.config import EmbeddingConfig as LocalEmbeddingConfig
from ledgermind_local.config import LocalConfig
from ledgermind_local.inference.secrets import SecretStore
from ledgermind_local.installer import cli as installer_cli
from ledgermind_local.installer.cli import _emit, _result, _runtime
from ledgermind_local.installer.config_writer import (
    bind_existing_profiles_for_agent,
    load_installer_config,
    persist_generation_probe,
    select_secret_backend,
    write_installer_config,
    write_local_config,
    write_local_profiles,
)
from ledgermind_local.installer.embeddings.service import EmbeddingService
from ledgermind_local.installer.errors import (
    ConfigurationError,
    SignatureVerificationError,
)
from ledgermind_local.installer.models import (
    AdvancedConfig,
    EmbeddingApiConfig,
    EmbeddingConfig,
    GenerationConfig,
    InstallerConfig,
    RerankerApiConfig,
    RerankerConfig,
)
from ledgermind_local.installer.models import (
    LocalEmbeddingConfig as InstallerLocalEmbeddingConfig,
)
from ledgermind_local.installer.operations.update import _update_barrier
from ledgermind_local.installer.paths import InstallerPaths
from ledgermind_local.installer.verify import verify_ed25519
from ledgermind_local.runtime.process import process_start_ticks
from ledgermind_local.runtime.supervisor import RuntimeSupervisor


def _config() -> InstallerConfig:
    return InstallerConfig(
        semantic_language="en",
        generation=GenerationConfig(
            endpoint="https://provider.example/v1",
            token="generation-secret",
            model="generation-model",
        ),
        embedding=EmbeddingConfig(
            mode="api",
            api=EmbeddingApiConfig(
                endpoint="https://provider.example/v1",
                token="embedding-secret",
                model="embedding-model",
                dimensions=3,
            ),
        ),
    )


def test_integration_hook_records_redacted_import_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "codex" / "config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"prompt":"secret prompt"}'))

    def fail_import(_name: str):
        raise ModuleNotFoundError("missing lifecycle package")

    monkeypatch.setattr(installer_cli.importlib, "import_module", fail_import)

    exit_code = installer_cli.main(
        [
            "integration-hook",
            "--config",
            str(config_path),
            "--event",
            "UserPromptSubmit",
        ]
    )

    assert exit_code == 0
    diagnostic_path = config_path.parent / "hook-errors.jsonl"
    diagnostic = json.loads(diagnostic_path.read_text(encoding="utf-8"))
    assert diagnostic["event"] == "UserPromptSubmit"
    assert diagnostic["error_type"] == "ModuleNotFoundError"
    assert diagnostic["error"] == "missing lifecycle package"
    assert "secret prompt" not in diagnostic_path.read_text(encoding="utf-8")
    assert stat.S_IMODE(diagnostic_path.stat().st_mode) == 0o600
    output = capsys.readouterr()
    assert "UserPromptSubmit hook failed" in output.err
    assert json.loads(output.out) == {}


def test_integrations_discover_human_output_lists_agents(
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = _result(
        "integrations discover",
        payload={
            "status": "passed",
            "integrations": {
                "codex": {
                    "label": "Codex CLI",
                    "detected": True,
                    "config_dir": "/tmp/codex",
                },
                "openclaw": {
                    "label": "OpenClaw",
                    "detected": False,
                    "detail": "OpenClaw was not found",
                },
            },
        },
    )

    assert _emit(result, json_output=False) == 0
    output = capsys.readouterr().out
    assert "Codex CLI (codex): found — /tmp/codex" in output
    assert "OpenClaw (openclaw): not found — OpenClaw was not found" in output


def test_integrations_status_human_output_lists_connection_state(
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = _result(
        "integrations status",
        payload={
            "status": "passed",
            "runtime": {
                "running": False,
                "preferred_endpoint": "http://127.0.0.1:8767",
                "endpoint_failover": True,
            },
            "integrations": {
                "codex": {
                    "installed_agent": True,
                    "connected": True,
                    "enabled": True,
                    "active": False,
                    "delivery": {
                        "queued_rounds": 12,
                        "last_failure_reason": "runtime_unavailable",
                    },
                    "discovery": {"label": "Codex CLI", "detected": True},
                    "verify": {
                        "status": "passed",
                        "activation_required": "Review hooks",
                    },
                }
            },
        },
    )

    assert _emit(result, json_output=False) == 0
    output = capsys.readouterr().out
    assert (
        "Codex CLI (codex): detected=yes, connected=yes, enabled=yes, "
        "verify=passed" in output
    )
    assert "active=" not in output
    assert "note: Review hooks" in output
    assert "Memory runtime: sleeping at http://127.0.0.1:8767 (fallback port)" in output
    assert "queued=12" in output
    assert "delivery: runtime_unavailable" in output


def test_config_writer_uses_0600_file_fallback_and_strips_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    paths = InstallerPaths(home_override=tmp_path)
    write_installer_config(_config(), paths)

    loaded = load_installer_config(paths.config_file)
    assert loaded.generation.secret_ref == "generation-api"
    assert loaded.generation.token is None
    assert "generation-secret" not in paths.config_file.read_text(encoding="utf-8")
    assert stat.S_IMODE(paths.config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.secrets_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.secrets_file.parent.stat().st_mode) == 0o700
    runtime_secrets = SecretStore(paths.secrets_file)
    assert runtime_secrets.get("generation-api") == "generation-secret"
    assert runtime_secrets.get("embedding-api") == "embedding-secret"
    server_token = paths.data_dir / "local" / "server.token"
    assert server_token.read_text(encoding="utf-8").strip()
    assert stat.S_IMODE(server_token.stat().st_mode) == 0o600
    assert "server.token" not in paths.config_file.read_text(encoding="utf-8")


def test_runtime_file_is_the_canonical_secret_store_even_with_dbus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LEDGERMIND_SECRET_BACKEND", raising=False)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/stale-desktop-keyring")
    paths = InstallerPaths(home_override=tmp_path)

    backend = select_secret_backend(paths)

    assert backend.__class__.__name__ == "FileSecretStore"
    assert backend.path == paths.secrets_file


def test_update_style_config_write_preserves_provider_credentials_byte_for_byte(
    tmp_path: Path,
) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    write_installer_config(_config(), paths)
    before = paths.secrets_file.read_bytes()
    changed_tokens = _config().model_copy(
        update={
            "generation": _config().generation.model_copy(
                update={"token": "must-not-replace-generation"}
            ),
            "embedding": _config().embedding.model_copy(
                update={
                    "api": _config().embedding.api.model_copy(
                        update={"token": "must-not-replace-embedding"}
                    )
                }
            ),
        }
    )

    write_installer_config(
        changed_tokens,
        paths,
        preserve_provider_credentials=True,
    )

    assert paths.secrets_file.read_bytes() == before


def test_config_writer_preserves_existing_local_server_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    paths = InstallerPaths(home_override=tmp_path)
    token_file = paths.data_dir / "local" / "server.token"
    token_file.parent.mkdir(parents=True)
    token_file.write_text("stable-token\n", encoding="utf-8")

    write_installer_config(_config(), paths)

    assert token_file.read_text(encoding="utf-8") == "stable-token\n"
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600


def test_local_service_config_is_written_under_xdg_data(tmp_path: Path) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    write_local_config(_config(), paths)

    service_config = paths.data_dir / "local" / "config.json"
    assert service_config.is_file()
    assert stat.S_IMODE(service_config.stat().st_mode) == 0o600


def test_installer_materializes_profiles_for_local_resolver(tmp_path: Path) -> None:
    from ledgermind_local.inference.profile_store import InferenceProfileStore
    from ledgermind_local.persistence import open_sqlite_connection

    paths = InstallerPaths(home_override=tmp_path)
    result = write_local_profiles(
        _config().model_copy(update={"memory_mode": "per_agent"}), paths
    )
    connection = open_sqlite_connection(result["database"])
    try:
        store = InferenceProfileStore(connection)
        slots = store.list_slots("hermes-default")
        materialized = [store.get(profile_id) for profile_id in slots.values()]
    finally:
        connection.close()

    assert slots == {
        "background": "generation-background",
        "embedding": "embedding-default",
        "operational": "generation-operational",
        "object_resolution": "generation-object-resolution",
    }
    assert {profile.secret_ref for profile in materialized} == {
        "generation-api",
        "embedding-api",
    }
    assert all(
        profile.max_output_tokens >= 2_048
        for profile in materialized
        if profile.profile_id.startswith("generation-")
    )
    by_id = {profile.profile_id: profile for profile in materialized}
    assert all(
        profile.max_input_tokens == 64_000
        for profile in materialized
        if profile.profile_id.startswith("generation-")
    )
    assert by_id["generation-operational"].max_output_tokens == 16_384
    assert by_id["generation-object-resolution"].max_output_tokens == 16_384
    assert by_id["generation-background"].max_output_tokens == 16_384
    assert all(
        profile.structured_output_preference == "strict_json_schema"
        for profile in materialized
        if profile.profile_id.startswith("generation-")
    )


def test_generation_ceilings_cover_round_semantic_budget_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.inference.profile_store import InferenceProfileStore
    from ledgermind_local.persistence import open_sqlite_connection

    monkeypatch.setenv("LEDGERMIND_ROUND_SEMANTIC_OUTPUT_BUDGET", "32000")
    paths = InstallerPaths(home_override=tmp_path)
    result = write_local_profiles(_config(), paths)
    connection = open_sqlite_connection(result["database"])
    try:
        store = InferenceProfileStore(connection)
        by_id = {
            profile_id: store.get(profile_id)
            for profile_id in (
                "generation-operational",
                "generation-object-resolution",
                "generation-background",
            )
        }
    finally:
        connection.close()

    # Core sends Round Semantic requests with the override; every generation
    # slot must accept it instead of failing as output_budget_exceeded.
    assert {profile.max_output_tokens for profile in by_id.values()} == {32_000}


def test_invalid_round_semantic_budget_override_keeps_slot_ceilings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.inference.profile_store import InferenceProfileStore
    from ledgermind_local.persistence import open_sqlite_connection

    monkeypatch.setenv("LEDGERMIND_ROUND_SEMANTIC_OUTPUT_BUDGET", "99999999")
    paths = InstallerPaths(home_override=tmp_path)
    result = write_local_profiles(_config(), paths)
    connection = open_sqlite_connection(result["database"])
    try:
        operational = InferenceProfileStore(connection).get("generation-operational")
    finally:
        connection.close()

    assert operational.max_output_tokens == 16_384


def test_missing_profile_ceiling_raises_named_configuration_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.installer import config_writer

    original = config_writer.build_runtime_profiles

    def without_ceiling(cfg):
        profiles = [dict(profile) for profile in original(cfg)]
        profiles[0].pop("max_output_tokens")
        return profiles

    monkeypatch.setattr(config_writer, "build_runtime_profiles", without_ceiling)

    with pytest.raises(ConfigurationError, match="max_output_tokens") as exc_info:
        write_local_profiles(_config(), InstallerPaths(home_override=tmp_path))

    assert "generation-operational" in str(exc_info.value)
    assert exc_info.value.error_code == "configuration_invalid"


def test_generation_max_output_above_ceiling_is_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.inference.profile_store import InferenceProfileStore
    from ledgermind_local.persistence import open_sqlite_connection

    monkeypatch.delenv("LEDGERMIND_ROUND_SEMANTIC_OUTPUT_BUDGET", raising=False)
    paths = InstallerPaths(home_override=tmp_path)
    config = _config().model_copy(
        update={"advanced": AdvancedConfig(generation_max_output=32_768)}
    )
    result = write_local_profiles(config, paths)
    connection = open_sqlite_connection(result["database"])
    try:
        store = InferenceProfileStore(connection)
        by_id = {
            profile_id: store.get(profile_id)
            for profile_id in (
                "generation-operational",
                "generation-object-resolution",
                "generation-background",
            )
        }
    finally:
        connection.close()

    assert {profile.max_output_tokens for profile in by_id.values()} == {32_768}


def test_generation_max_output_below_ceiling_is_raised_to_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.inference.profile_store import InferenceProfileStore
    from ledgermind_local.persistence import open_sqlite_connection

    monkeypatch.delenv("LEDGERMIND_ROUND_SEMANTIC_OUTPUT_BUDGET", raising=False)
    paths = InstallerPaths(home_override=tmp_path)
    config = _config().model_copy(
        update={"advanced": AdvancedConfig(generation_max_output=4_096)}
    )
    result = write_local_profiles(config, paths)
    connection = open_sqlite_connection(result["database"])
    try:
        store = InferenceProfileStore(connection)
        by_id = {
            profile_id: store.get(profile_id)
            for profile_id in (
                "generation-operational",
                "generation-object-resolution",
                "generation-background",
            )
        }
    finally:
        connection.close()

    # A user ceiling below the required generation ceiling is raised to it
    # instead of materializing profiles that reject built-in requests.
    assert {profile.max_output_tokens for profile in by_id.values()} == {16_384}


def test_connecting_agent_binds_only_missing_slots_without_rewriting_profiles(
    tmp_path: Path,
) -> None:
    from ledgermind_local.inference.profile_store import InferenceProfileStore
    from ledgermind_local.persistence import open_sqlite_connection

    paths = InstallerPaths(home_override=tmp_path)
    config = _config().model_copy(update={"memory_mode": "per_agent"})
    result = write_local_profiles(config, paths)
    connection = open_sqlite_connection(result["database"])
    try:
        store = InferenceProfileStore(connection)
        original = store.get("generation-operational")
        assert original is not None
    finally:
        connection.close()

    connection = open_sqlite_connection(result["database"])
    try:
        connection.execute(
            "INSERT INTO memory_spaces (memory_space_id, source_client, created_at, updated_at) "
            "VALUES ('opencode-default', 'ledgermind-integrations', 'now', 'now')"
        )
        connection.commit()
    finally:
        connection.close()

    added = bind_existing_profiles_for_agent(config, paths, "opencode")
    assert set(added) == {"operational", "object_resolution", "background", "embedding"}
    assert bind_existing_profiles_for_agent(config, paths, "opencode") == {}
    connection = open_sqlite_connection(result["database"])
    try:
        store = InferenceProfileStore(connection)
        assert store.get("generation-operational") == original
        assert store.list_slots("opencode-default") == added
    finally:
        connection.close()


def test_installer_persists_verified_generation_capabilities(tmp_path: Path) -> None:
    from ledgermind_local.inference.profile_store import InferenceProfileStore
    from ledgermind_local.inference.profiles import generation_profile_fingerprint
    from ledgermind_local.persistence import open_sqlite_connection

    paths = InstallerPaths(home_override=tmp_path)
    config = _config()
    profile_metadata = write_local_profiles(config, paths)
    result = persist_generation_probe(
        config,
        paths,
        {
            "strict_structured_outputs": True,
            "probed_models": ["generation-model", "object-resolution-model"],
            "probe_contract_digest": "sha256:test",
        },
    )
    connection = open_sqlite_connection(profile_metadata["database"])
    try:
        store = InferenceProfileStore(connection)
        for profile_id in result["profile_ids"]:
            profile = store.get(profile_id)
            assert profile is not None
            capabilities = store.get_capabilities(profile_id)
            assert capabilities is not None
            assert capabilities.supports("strict_json_schema")
            assert capabilities.profile_fingerprint == generation_profile_fingerprint(
                profile
            )
            assert capabilities.expires_at is None
    finally:
        connection.close()


def test_encoder_switch_rebinds_previously_connected_managed_spaces_only(
    tmp_path: Path,
) -> None:
    from ledgermind_local.inference.profile_store import InferenceProfileStore
    from ledgermind_local.persistence import open_sqlite_connection

    paths = InstallerPaths(home_override=tmp_path)
    api_config = _config().model_copy(update={"memory_mode": "per_agent"})
    result = write_local_profiles(api_config, paths)
    assert bind_existing_profiles_for_agent(api_config, paths, "opencode")
    connection = open_sqlite_connection(result["database"])
    try:
        store = InferenceProfileStore(connection)
        custom = store.get("embedding-default").model_copy(
            update={"profile_id": "my-encoder"}
        )
        store.upsert(custom)
        connection.execute(
            "INSERT INTO memory_spaces (memory_space_id, source_client, created_at, updated_at) "
            "VALUES ('custom-space', 'test', 'now', 'now')"
        )
        store.bind_slot("custom-space", slot="embedding", profile_id="my-encoder")
        before = store.list_slots("opencode-default")
        connection.commit()
    finally:
        connection.close()

    local_config = api_config.model_copy(
        update={
            "embedding": EmbeddingConfig(
                mode="local",
                local=InstallerLocalEmbeddingConfig(
                    catalog_id="nemotron-3-embed-1b-bf16",
                    device="cuda",
                ),
            ),
        }
    )
    switched = write_local_profiles(local_config, paths)
    assert switched["rebound_embedding_spaces"] == ["opencode-default"]
    assert write_local_profiles(local_config, paths)["rebound_embedding_spaces"] == []
    connection = open_sqlite_connection(result["database"])
    try:
        store = InferenceProfileStore(connection)
        assert store.list_slots("opencode-default") == {
            **before,
            "embedding": "embedding-local",
        }
        assert store.list_slots("custom-space")["embedding"] == "my-encoder"
    finally:
        connection.close()

    assert write_local_profiles(api_config, paths)["rebound_embedding_spaces"] == [
        "opencode-default"
    ]
    connection = open_sqlite_connection(result["database"])
    try:
        store = InferenceProfileStore(connection)
        assert store.list_slots("opencode-default") == before
        assert store.list_slots("custom-space")["embedding"] == "my-encoder"
    finally:
        connection.close()


def test_managed_encoder_rebind_rejects_unknown_or_missing_profile(
    tmp_path: Path,
) -> None:
    from ledgermind_local.inference.profile_store import InferenceProfileStore
    from ledgermind_local.installer.config_writer import rebind_managed_embedding_slots
    from ledgermind_local.persistence import open_sqlite_connection

    result = write_local_profiles(_config(), InstallerPaths(home_override=tmp_path))
    connection = open_sqlite_connection(result["database"])
    try:
        store = InferenceProfileStore(connection)
        with pytest.raises(ValueError, match="managed embedding profile"):
            rebind_managed_embedding_slots(store, connection, "custom")
        with pytest.raises(ValueError, match="missing"):
            rebind_managed_embedding_slots(store, connection, "embedding-local")
    finally:
        connection.close()


def test_installer_materializes_one_profile_space_for_shared_agent_memory(
    tmp_path: Path,
) -> None:
    from ledgermind_local.inference.profile_store import InferenceProfileStore
    from ledgermind_local.persistence import open_sqlite_connection

    paths = InstallerPaths(home_override=tmp_path)
    config = _config().model_copy(update={"memory_mode": "shared"})
    result = write_local_profiles(config, paths)
    connection = open_sqlite_connection(result["database"])
    try:
        store = InferenceProfileStore(connection)
        slots = store.list_slots("shared-default")
        spaces = connection.execute(
            "SELECT memory_space_id FROM memory_spaces ORDER BY memory_space_id"
        ).fetchall()
    finally:
        connection.close()

    assert result["memory_space_id"] == "shared-default"
    assert result["memory_space_ids"] == ["shared-default"]
    assert [row["memory_space_id"] for row in spaces] == ["shared-default"]
    assert slots == {
        "background": "generation-background",
        "embedding": "embedding-default",
        "operational": "generation-operational",
        "object_resolution": "generation-object-resolution",
    }


def test_ed25519_rejects_tampered_manifest() -> None:
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    payload = b"signed manifest"
    verify_ed25519(payload, private.sign(payload), public)
    with pytest.raises(SignatureVerificationError):
        verify_ed25519(b"tampered", private.sign(payload), public)


def test_runtime_supports_multiple_leases_and_ttl_cleanup(
    tmp_path: Path,
) -> None:
    supervisor = RuntimeSupervisor(
        InstallerPaths(home_override=tmp_path),
        lease_ttl_seconds=0.1,
        idle_shutdown_seconds=0,
    )
    first = supervisor.acquire(client="hermes", session_id="one")
    second = supervisor.acquire(client="hermes", session_id="two")
    assert first["started"] is True
    assert second["started"] is False
    assert len(supervisor.status()["active_leases"]) == 2
    time.sleep(0.15)
    assert supervisor.status()["active_leases"] == []
    assert supervisor.status()["running"] is False


def test_runtime_reuses_lease_for_the_same_client_session(tmp_path: Path) -> None:
    supervisor = RuntimeSupervisor(
        InstallerPaths(home_override=tmp_path),
        lease_ttl_seconds=0.1,
        max_session_ttl_seconds=10.0,
        idle_shutdown_seconds=0,
    )
    first = supervisor.acquire(client="codex", session_id="thread-1", ttl_seconds=2.0)
    second = supervisor.acquire(client="codex", session_id="thread-1", ttl_seconds=2.0)
    try:
        assert second["lease_id"] == first["lease_id"]
        assert second["started"] is False
        assert len(supervisor.status()["active_leases"]) == 1
    finally:
        supervisor.stop(force=True)


def test_runtime_selects_free_port_without_displacing_another_listener(
    tmp_path: Path,
) -> None:
    import socket

    paths = InstallerPaths(home_override=tmp_path)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        port = occupied.getsockname()[1]
        supervisor = RuntimeSupervisor(
            paths,
            endpoint=f"http://127.0.0.1:{port}",
            commands={"local": ("/test/ledgermind-local", "serve")},
        )
        assert supervisor.status()["endpoint_conflict"] is True
        supervisor._select_start_endpoint()
        assert supervisor.endpoint != f"http://127.0.0.1:{port}"
        assert supervisor.commands["local"][-2:] == (
            "--port",
            str(int(supervisor.endpoint.rsplit(":", 1)[1])),
        )
        supervisor._write(running=False)
        recovered = RuntimeSupervisor(paths)
        assert recovered.endpoint == supervisor.endpoint


def test_explicit_new_runtime_endpoint_overrides_previous_fallback(
    tmp_path: Path,
) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    paths.runtime_state.write_text(
        json.dumps(
            {
                "configured_endpoint": "http://127.0.0.1:8765",
                "preferred_endpoint": "http://127.0.0.1:8767",
            }
        ),
        encoding="utf-8",
    )
    supervisor = RuntimeSupervisor(paths, endpoint="http://127.0.0.1:9000")
    assert supervisor.endpoint == "http://127.0.0.1:9000"


def test_runtime_acquire_starts_on_fallback_port_after_real_bind_conflict(
    tmp_path: Path,
) -> None:
    import socket

    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    token_file = paths.data_dir / "local" / "server.token"
    token_file.parent.mkdir(parents=True)
    token_file.write_text("test-token", encoding="utf-8")
    fake_local = tmp_path / "ledgermind-local"
    fake_local.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        " def log_message(self, *args): pass\n"
        " def do_GET(self):\n"
        "  body = json.dumps({'pong': 'true'}).encode()\n"
        "  self.send_response(200)\n"
        "  self.send_header('Content-Length', str(len(body)))\n"
        "  self.end_headers()\n"
        "  self.wfile.write(body)\n"
        "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
        "HTTPServer(('127.0.0.1', port), Handler).serve_forever()\n",
        encoding="utf-8",
    )
    fake_local.chmod(0o700)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        supervisor = RuntimeSupervisor(
            paths,
            endpoint=f"http://127.0.0.1:{port}",
            commands={"local": (str(fake_local), "serve")},
            automatic_shutdown=False,
        )
        try:
            result = supervisor.acquire(client="opencode", session_id="test")
            assert result["endpoint"] != f"http://127.0.0.1:{port}"
            assert supervisor.status()["endpoint_failover"] is True
            assert supervisor.status()["running"] is True
        finally:
            supervisor.stop(force=True)


def test_runtime_lease_bridge_does_not_mutate_process_ownership(
    tmp_path: Path,
) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    original = {
        "running": True,
        "endpoint": "http://127.0.0.1:8765",
        "processes": {"local": {"pid": os.getpid(), "command": ["local"]}},
    }
    paths.runtime_state.write_text(json.dumps(original), encoding="utf-8")
    bridge = RuntimeSupervisor(
        paths,
        commands={},
        automatic_shutdown=False,
        process_owner=False,
    )

    first = bridge.acquire(client="codex", session_id="thread-1")
    second = bridge.acquire(client="codex", session_id="thread-1")
    state = json.loads(paths.runtime_state.read_text(encoding="utf-8"))

    assert first["lease_id"] == second["lease_id"]
    assert state["running"] is True
    assert state["processes"] == original["processes"]
    assert len(bridge.status()["active_leases"]) == 1
    bridge.heartbeat(str(first["lease_id"]))
    assert paths.runtime_state.read_text(encoding="utf-8") == json.dumps(original)
    bridge.release(str(first["lease_id"]))
    assert paths.runtime_state.read_text(encoding="utf-8") == json.dumps(original)


def test_runtime_recovers_live_processes_from_registry_without_respawning(
    tmp_path: Path,
) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    commands = {
        "local": ("/bin/sleep", "60"),
        "embedding": ("/bin/sleep", "60"),
    }
    original = RuntimeSupervisor(paths, commands=commands, automatic_shutdown=False)
    original.acquire(client="codex", session_id="first")
    initial = original.status()["processes"]
    assert set(initial) == set(commands)
    assert (paths.runtime_dir / "processes.json").is_file()
    paths.runtime_state.write_text(
        json.dumps({"running": False, "processes": {}}), encoding="utf-8"
    )

    recovered = RuntimeSupervisor(paths, commands=commands, automatic_shutdown=False)
    try:
        assert recovered.status()["running"] is True
        assert recovered.status()["processes"] == initial
        lease = recovered.acquire(client="codex", session_id="second")
        assert lease["started"] is False
        assert recovered.status()["processes"] == initial
    finally:
        recovered.stop(force=True)
    assert not (paths.runtime_dir / "processes.json").exists()
    assert recovered.status()["running"] is False


def test_runtime_rejects_recycled_pid_in_registry(tmp_path: Path) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    start_ticks = process_start_ticks(os.getpid())
    assert start_ticks is not None
    registry = paths.runtime_dir / "processes.json"
    registry.write_text(
        json.dumps(
            {
                "processes": {
                    "local": {"pid": os.getpid(), "start_ticks": start_ticks + 1}
                }
            }
        ),
        encoding="utf-8",
    )
    supervisor = RuntimeSupervisor(
        paths, commands={"local": ("/bin/sleep", "60")}, automatic_shutdown=False
    )
    assert supervisor.status()["running"] is False
    assert not registry.exists()


def test_runtime_session_lease_uses_extended_safety_ttl(tmp_path: Path) -> None:
    supervisor = RuntimeSupervisor(
        InstallerPaths(home_override=tmp_path),
        lease_ttl_seconds=0.1,
        max_session_ttl_seconds=10.0,
        idle_shutdown_seconds=0,
    )
    lease = supervisor.acquire(client="codex", session_id="long-turn", ttl_seconds=2.0)
    try:
        time.sleep(0.15)
        active = supervisor.status()["active_leases"]
        assert len(active) == 1
        assert active[0]["lease_id"] == lease["lease_id"]
        assert active[0]["ttl_seconds"] == 2.0
    finally:
        supervisor.stop(force=True)


def test_runtime_always_on_ignores_idle_shutdown(tmp_path: Path) -> None:
    supervisor = RuntimeSupervisor(
        InstallerPaths(home_override=tmp_path),
        commands={"local": ("/bin/sleep", "60")},
        idle_shutdown_seconds=0,
        automatic_shutdown=False,
    )
    lease = supervisor.acquire(client="agent", session_id="always-on")
    try:
        supervisor.release(str(lease["lease_id"]))
        assert supervisor.watch_idle()["reason"] == "automatic_shutdown_disabled"
        assert supervisor.status()["running"] is True
    finally:
        supervisor.stop(force=True)


def test_runtime_enables_persistent_content_free_provider_telemetry(
    tmp_path: Path,
) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    report = tmp_path / "provider-telemetry-path.txt"
    probe = (
        "import os, pathlib; "
        f"pathlib.Path({str(report)!r}).write_text("
        "os.environ.get('LEDGERMIND_PROVIDER_TELEMETRY_PATH', ''), encoding='utf-8')"
    )
    supervisor = RuntimeSupervisor(
        paths,
        commands={"probe": (sys.executable, "-c", probe)},
        idle_shutdown_seconds=0,
    )

    try:
        supervisor.acquire(client="test", session_id="telemetry")
        deadline = time.monotonic() + 2
        while not report.exists() and time.monotonic() < deadline:
            time.sleep(0.01)

        assert report.read_text(encoding="utf-8") == str(
            paths.logs_dir / "provider-telemetry.jsonl"
        )
    finally:
        supervisor.stop(force=True)


def test_runtime_restarts_missing_process_while_a_lease_is_active(
    tmp_path: Path,
) -> None:
    supervisor = RuntimeSupervisor(
        InstallerPaths(home_override=tmp_path),
        commands={"local": ("/bin/sleep", "60")},
    )
    first = supervisor.acquire(client="agent", session_id="one")
    try:
        supervisor.stop(force=True)
        second = supervisor.acquire(client="agent", session_id="two")
        assert first["started"] is True
        assert second["started"] is True
        assert supervisor.status()["processes"]
    finally:
        supervisor.stop(force=True)


def test_runtime_does_not_start_or_restart_during_update(tmp_path: Path) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    supervisor = RuntimeSupervisor(
        paths,
        commands={"local": ("/bin/sleep", "60")},
    )

    with _update_barrier(paths):
        with pytest.raises(RuntimeError, match="update is in progress") as exc_info:
            supervisor.acquire(client="agent", session_id="one")
        assert str(paths.update_lock) in str(exc_info.value)

    assert supervisor.processes.running() == {}


def test_runtime_reuses_live_process_after_last_lease_is_released(
    tmp_path: Path,
) -> None:
    supervisor = RuntimeSupervisor(
        InstallerPaths(home_override=tmp_path),
        commands={"local": ("/bin/sleep", "60")},
        idle_shutdown_seconds=60,
    )
    first = supervisor.acquire(client="agent", session_id="one")
    try:
        supervisor.release(str(first["lease_id"]))
        second = supervisor.acquire(client="agent", session_id="two")
        assert second["started"] is False
    finally:
        supervisor.stop(force=True)


def test_runtime_idle_grace_starts_at_the_current_release(
    tmp_path: Path,
) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    supervisor = RuntimeSupervisor(
        paths,
        commands={"local": ("/bin/sleep", "60")},
        idle_shutdown_seconds=60,
    )
    first = supervisor.acquire(client="agent", session_id="one")
    try:
        state = json.loads(paths.runtime_state.read_text(encoding="utf-8"))
        state["last_release_at"] = time.time() - 120
        paths.runtime_state.write_text(json.dumps(state), encoding="utf-8")

        result = supervisor.release(str(first["lease_id"]))

        assert result["stopped"] is False
        assert supervisor.status()["running"] is True
    finally:
        supervisor.stop(force=True)


def test_runtime_idle_watcher_stops_after_grace(tmp_path: Path) -> None:
    supervisor = RuntimeSupervisor(
        InstallerPaths(home_override=tmp_path),
        commands={"local": ("/bin/sleep", "60")},
        idle_shutdown_seconds=0.05,
    )
    lease = supervisor.acquire(client="agent", session_id="one")
    supervisor.release(str(lease["lease_id"]))

    result = supervisor.watch_idle(poll_interval_seconds=0.01)

    assert result["stopped"] is True
    assert result["reason"] == "idle_timeout"
    assert supervisor.status()["running"] is False


def test_runtime_idle_reaper_preserves_home_override(tmp_path: Path) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    installer = paths.current_link / "bin" / "ledgermind"
    installer.parent.mkdir(parents=True)
    installer.write_text("#!/bin/sh\n", encoding="utf-8")
    installer.chmod(0o700)
    supervisor = RuntimeSupervisor(paths, commands={"local": ("/bin/sleep", "60")})

    assert supervisor._idle_reaper_command() == (
        str(installer),
        "runtime",
        "_idle-reap",
        "--home",
        str(tmp_path),
    )


def test_runtime_idle_watcher_reaps_crashed_agent_lease(tmp_path: Path) -> None:
    supervisor = RuntimeSupervisor(
        InstallerPaths(home_override=tmp_path),
        commands={"local": ("/bin/sleep", "60")},
        idle_shutdown_seconds=0.05,
        lease_ttl_seconds=0.05,
    )
    supervisor.acquire(client="agent", session_id="crashed")

    result = supervisor.watch_idle(poll_interval_seconds=0.01)

    assert result["stopped"] is True
    assert result["reason"] == "idle_timeout"
    status = supervisor.status()
    assert status["running"] is False
    assert status["active_leases"] == []


def test_runtime_idle_watcher_cancels_and_rearms_for_new_lease(
    tmp_path: Path,
) -> None:
    supervisor = RuntimeSupervisor(
        InstallerPaths(home_override=tmp_path),
        commands={"local": ("/bin/sleep", "60")},
        idle_shutdown_seconds=0.12,
    )
    first = supervisor.acquire(client="agent", session_id="one")
    supervisor.release(str(first["lease_id"]))
    outcome: dict[str, object] = {}

    def watch() -> None:
        outcome.update(supervisor.watch_idle(poll_interval_seconds=0.01))

    watcher = threading.Thread(target=watch)
    watcher.start()
    time.sleep(0.04)
    second = supervisor.acquire(client="agent", session_id="two")
    time.sleep(0.1)
    assert supervisor.status()["running"] is True
    supervisor.release(str(second["lease_id"]))
    watcher.join(timeout=1)

    assert not watcher.is_alive()
    assert outcome["stopped"] is True
    assert outcome["reason"] == "idle_timeout"


def test_runtime_idle_watcher_waits_for_durable_work_then_full_grace(
    tmp_path: Path,
) -> None:
    work_pending = threading.Event()
    work_pending.set()

    def activity() -> dict[str, object]:
        return {
            "known": True,
            "leased_tasks": 0,
            "pending_writes": 1 if work_pending.is_set() else 0,
        }

    supervisor = RuntimeSupervisor(
        InstallerPaths(home_override=tmp_path),
        commands={"local": ("/bin/sleep", "60")},
        idle_shutdown_seconds=0.12,
        activity_probe=activity,
    )
    lease = supervisor.acquire(client="agent", session_id="long-response")
    supervisor.release(str(lease["lease_id"]))
    outcome: dict[str, object] = {}

    def watch() -> None:
        outcome.update(supervisor.watch_idle(poll_interval_seconds=0.01))

    watcher = threading.Thread(target=watch)
    watcher.start()
    time.sleep(0.18)
    assert supervisor.status()["running"] is True

    work_pending.clear()
    time.sleep(0.06)
    assert supervisor.status()["running"] is True
    watcher.join(timeout=1)

    assert not watcher.is_alive()
    assert outcome["stopped"] is True
    assert outcome["reason"] == "idle_timeout"


def test_runtime_idle_watcher_fails_closed_when_activity_is_unknown(
    tmp_path: Path,
) -> None:
    activity_known = threading.Event()

    def activity() -> dict[str, object]:
        return {
            "known": activity_known.is_set(),
            "leased_tasks": 0,
            "pending_writes": 0,
            "error_code": None if activity_known.is_set() else "core_unavailable",
        }

    supervisor = RuntimeSupervisor(
        InstallerPaths(home_override=tmp_path),
        commands={"local": ("/bin/sleep", "60")},
        idle_shutdown_seconds=0.08,
        activity_probe=activity,
    )
    lease = supervisor.acquire(client="agent", session_id="provider-retry")
    supervisor.release(str(lease["lease_id"]))
    outcome: dict[str, object] = {}

    def watch() -> None:
        outcome.update(supervisor.watch_idle(poll_interval_seconds=0.01))

    watcher = threading.Thread(target=watch)
    watcher.start()
    time.sleep(0.12)
    status = supervisor.status()
    assert status["running"] is True
    assert status["activity"]["known"] is False

    activity_known.set()
    watcher.join(timeout=1)

    assert not watcher.is_alive()
    assert outcome["stopped"] is True
    assert outcome["reason"] == "idle_timeout"


def test_runtime_status_rejects_stale_running_state(tmp_path: Path) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    paths.runtime_state.write_text(
        json.dumps(
            {
                "running": True,
                "endpoint": "http://127.0.0.1:8765",
                "processes": {"local": {"pid": 999_999_999}},
            }
        ),
        encoding="utf-8",
    )
    supervisor = RuntimeSupervisor(
        paths,
        commands={"local": ("/bin/sleep", "60")},
    )

    assert supervisor.status()["running"] is False


def test_runtime_status_requires_every_configured_process(tmp_path: Path) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    paths.runtime_state.write_text(
        json.dumps(
            {
                "running": True,
                "endpoint": "http://127.0.0.1:8765",
                "processes": {
                    "embedding": {"pid": os.getpid(), "command": ["embedding"]}
                },
            }
        ),
        encoding="utf-8",
    )
    supervisor = RuntimeSupervisor(
        paths,
        commands={"local": ("/bin/sleep", "60")},
    )

    assert supervisor.status()["running"] is False


def test_installer_runtime_places_global_home_before_local_subcommand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    write_installer_config(_config(), paths)
    release = paths.release_dir("test")
    local = release / "bin" / "ledgermind-local"
    local.parent.mkdir(parents=True)
    local.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    local.chmod(0o700)
    paths.current_link.symlink_to(release)

    supervisor = _runtime(paths)

    assert tuple(supervisor.commands["local"]) == (
        str(paths.current_link / "bin" / "ledgermind-local"),
        "--home",
        str(paths.data_dir / "local"),
        "serve",
    )


def test_runtime_default_command_uses_installed_local_home(
    tmp_path: Path,
) -> None:
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    release = paths.release_dir("test")
    local = release / "bin" / "ledgermind-local"
    local.parent.mkdir(parents=True)
    local.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    local.chmod(0o700)
    paths.current_link.symlink_to(release)

    supervisor = RuntimeSupervisor(paths)

    assert tuple(supervisor.commands["local"]) == (
        str(paths.current_link / "bin" / "ledgermind-local"),
        "--home",
        str(paths.data_dir / "local"),
        "serve",
    )


def test_local_embedding_service_is_openai_compatible() -> None:
    service = EmbeddingService(
        backend=lambda texts: [[float(len(text)), 1.0, 0.0] for text in texts],
        model="local-model",
        dimensions=3,
        device="cpu",
    )
    endpoint = service.start()
    try:
        request = Request(
            endpoint + "/embeddings",
            data=json.dumps({"model": "local-model", "input": ["hello"]}).encode(),
            headers={"content-type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=2) as response:
            payload = json.loads(response.read().decode())
        assert payload["data"][0]["embedding"] == [5.0, 1.0, 0.0]
    finally:
        service.stop()


def test_local_embedding_service_forwards_query_passage_role() -> None:
    roles: list[str | None] = []

    def backend(texts: list[str], *, role: str | None = None) -> list[list[float]]:
        roles.append(role)
        return [[1.0, 0.0, 0.0] for _ in texts]

    service = EmbeddingService(
        backend=backend,
        model="local-model",
        dimensions=3,
        device="cpu",
    )
    endpoint = service.start()
    try:
        request = Request(
            endpoint + "/embeddings",
            data=json.dumps(
                {"model": "local-model", "input": ["hello"], "input_type": "query"}
            ).encode(),
            headers={"content-type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=2) as response:
            assert response.status == 200
        assert roles == ["query"]
    finally:
        service.stop()


def test_api_embedding_profile_does_not_spawn_local_embedding_service() -> None:
    config = LocalConfig(
        config_version=2,
        semantic_language="en",
        embedding=LocalEmbeddingConfig(
            enabled=True,
            provider_mode="api",
            endpoint="https://provider.example/v1",
            model="embedding-model",
            dimensions=3,
        ),
    )

    supervisor = _build_runtime_supervisor(config=config, host="127.0.0.1", port=8765)

    assert "embedding" not in supervisor.commands
    assert supervisor.automatic_shutdown is False
    assert supervisor.process_owner is False


def test_local_embedding_profile_does_not_give_bridge_process_ownership() -> None:
    config = LocalConfig(
        config_version=2,
        semantic_language="en",
        embedding=LocalEmbeddingConfig(
            enabled=True,
            provider_mode="local",
            model="embedding-model",
            model_path="/tmp/embedding-model",
            dimensions=3,
        ),
    )

    supervisor = _build_runtime_supervisor(config=config, host="127.0.0.1", port=8765)

    assert supervisor.commands == {}
    assert supervisor.process_owner is False


def _release_with_bundled_python(paths: InstallerPaths) -> Path:
    release = paths.release_dir("test")
    (release / "bin").mkdir(parents=True)
    local = release / "bin" / "ledgermind-local"
    local.write_text("#!/bin/sh\n", encoding="utf-8")
    local.chmod(0o700)
    interpreter = release / "python" / "runtime" / "bin" / "python3.12"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("#!/bin/sh\n", encoding="utf-8")
    interpreter.chmod(0o700)
    paths.current_link.symlink_to(release)
    return interpreter


def test_installed_local_embedding_uses_its_signed_device_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    _release_with_bundled_python(paths)
    runtime = paths.data_dir / "gpu-runtimes" / "torch-gpu" / "cuda"
    (runtime / "site-packages").mkdir(parents=True)
    config = _config().model_copy(
        update={
            "embedding": EmbeddingConfig(
                mode="local",
                local=InstallerLocalEmbeddingConfig(
                    catalog_id="nemotron",
                    device="cuda",
                    model_storage_path=str(paths.models_dir / "nemotron"),
                    runtime_id="torch-gpu",
                    runtime_path=str(runtime),
                    dimensions=2048,
                ),
            ),
            "reranker": RerankerConfig(
                mode="api",
                api=RerankerApiConfig(
                    endpoint="https://openrouter.ai/api/v1/rerank",
                    model="nvidia/nemotron-3.5-rerank-8b:free",
                    token="rerank-key",
                ),
            ),
        }
    )
    write_installer_config(config, paths)

    command = tuple(_runtime(paths).commands["embedding"])

    # The bundled interpreter, never a runtime virtualenv's bin/python3.
    assert command[0] == str(paths.current_link / "python" / "runtime" / "bin" / "python3.12")
    assert command[1:3] == ("-s", "-c")
    assert str(runtime / "site-packages") in command[3]
    assert "sentence_transformers" not in " ".join(command)
    assert command[command.index("--model") + 1] == "nemotron"
    assert command[command.index("--dimensions") + 1] == "2048"
    assert command[command.index("--device") + 1] == "cuda"
    assert command[command.index("--gpu-layers") + 1] == "99"
    assert command[command.index("--port") + 1] == "8767"
    assert "--token-file" in command
    assert (
        paths.data_dir / "embedding" / "server.token"
    ).stat().st_mode & 0o777 == 0o600
    assert "embedding-local" not in " ".join(command)


def test_installed_local_embedding_on_cuda_runs_without_reranker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.installer.errors import ConfigurationError

    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    _release_with_bundled_python(paths)
    runtime = paths.data_dir / "gpu-runtimes" / "torch-gpu" / "cuda"
    (runtime / "site-packages").mkdir(parents=True)
    config = _config().model_copy(
        update={
            "embedding": EmbeddingConfig(
                mode="local",
                local=InstallerLocalEmbeddingConfig(
                    catalog_id="nemotron",
                    device="cuda",
                    model_storage_path=str(paths.models_dir / "nemotron"),
                    runtime_id="torch-gpu",
                    runtime_path=str(runtime),
                    dimensions=2048,
                ),
            ),
            "reranker": RerankerConfig(mode="disabled"),
        }
    )
    write_installer_config(config, paths)
    token_file = paths.data_dir / "embedding" / "server.token"
    assert token_file.stat().st_mode & 0o777 == 0o600

    command = tuple(_runtime(paths).commands["embedding"])

    assert command[command.index("--device") + 1] == "cuda"
    assert command[command.index("--gpu-layers") + 1] == "99"
    assert command[command.index("--token-file") + 1] == str(token_file)
    assert not [part for part in command if part.startswith("--reranker-")]

    token_file.unlink()
    with pytest.raises(ConfigurationError, match="credential is missing"):
        _runtime(paths)


def test_installed_local_embedding_and_local_reranker_share_model_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.installer.models import RerankerConfig, RerankerLocalConfig

    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    interpreter = _release_with_bundled_python(paths)
    runtime = paths.data_dir / "embedding-runtimes" / "nemotron" / "cpu"
    cpu_packages = runtime / "lib" / "python3.12" / "site-packages"
    cpu_packages.mkdir(parents=True)
    gpu_runtime = paths.data_dir / "gpu-runtimes" / "torch-gpu" / "cuda"
    (gpu_runtime / "site-packages").mkdir(parents=True)
    reranker_model_path = (
        paths.models_dir / "qwen3-reranker-0.6b" / "snapshots" / "e61197ed45024b0ed8a2d74b80b4d909f1255473"
    )
    config = _config().model_copy(
        update={
            "embedding": EmbeddingConfig(
                mode="local",
                local=InstallerLocalEmbeddingConfig(
                    catalog_id="nemotron",
                    device="cpu",
                    model_storage_path=str(paths.models_dir / "nemotron"),
                    runtime_id="nemotron",
                    runtime_path=str(runtime),
                    dimensions=2048,
                ),
            ),
            "reranker": RerankerConfig(
                mode="local",
                local=RerankerLocalConfig(
                    catalog_id="qwen3-reranker-0.6b",
                    model_path=str(reranker_model_path),
                    runtime_id="torch-gpu",
                    runtime_path=str(gpu_runtime),
                    device="cuda",
                ),
            ),
        }
    )
    write_installer_config(config, paths)

    command = tuple(_runtime(paths).commands["embedding"])

    # Combo (b): CPU embeddings in the service, GPU reranker in its worker.
    assert Path(command[0]).name == interpreter.name
    assert str(cpu_packages) in command[3]
    assert str(gpu_runtime) not in command[3]  # the parent never imports GPU torch
    assert command[command.index("--device") + 1] == "cpu"
    assert command[command.index("--gpu-layers") + 1] == "0"
    assert command[command.index("--port") + 1] == "8767"
    assert command[command.index("--reranker-model-path") + 1] == str(
        reranker_model_path
    )
    assert command[command.index("--reranker-device") + 1] == "cuda"
    assert command[command.index("--reranker-runtime") + 1] == str(gpu_runtime)
    assert float(command[command.index("--reranker-startup-timeout") + 1]) > 0
    assert float(command[command.index("--reranker-score-timeout") + 1]) > 0


def test_manifest_reads_signed_catalogs_from_components_only() -> None:
    from ledgermind_local.installer.manifest import InstallManifest

    base = {
        "schema_version": 1,
        "release_version": "test",
        "published_at": "now",
        "public_key_fingerprint": "fingerprint",
        "platforms": {},
    }
    legacy = InstallManifest.model_validate(base)
    assert legacy.reranker_catalog == []
    assert legacy.gpu_runtime_catalog == []
    signed = InstallManifest.model_validate(
        {
            **base,
            "components": {
                "reranker_catalog": {
                    "schema_version": 1,
                    "models": [{"id": "qwen3-reranker-0.6b", "runtime_id": "torch-gpu"}],
                },
                "gpu_runtime_catalog": {
                    "schema_version": 1,
                    "runtimes": [{"runtime_id": "torch-gpu", "device": "cuda"}],
                },
            },
        }
    )
    assert signed.reranker_catalog_entry("qwen3-reranker-0.6b")["id"] == (
        "qwen3-reranker-0.6b"
    )
    assert signed.gpu_runtime_entry("torch-gpu", "cuda")["device"] == "cuda"
    from ledgermind_local.installer.errors import ConfigurationError

    with pytest.raises(ConfigurationError, match="no signed rocm GPU runtime"):
        signed.gpu_runtime_entry("torch-gpu", "rocm")
    # Installers of earlier releases validate with extra="forbid": a new
    # top-level key would make every existing install reject the manifest.
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        InstallManifest.model_validate({**base, "reranker_catalog": []})


def test_legacy_enabled_migration_and_api_secret_reference() -> None:
    from ledgermind_local.installer.models import (
        RerankerApiConfig,
        RerankerConfig,
    )

    legacy = RerankerConfig.model_validate(
        {
            "enabled": True,
            "model_path": "/models/qwen/snapshots/revision",
            "runtime_path": "/runtime/qwen",
            "device": "cpu",
        }
    )
    assert legacy.mode == "local"
    assert legacy.model_path == "/models/qwen/snapshots/revision"
    assert legacy.runtime_path == "/runtime/qwen"
    assert RerankerConfig.model_validate({"enabled": False}).mode == "disabled"
    assert RerankerConfig().mode == "disabled"

    with pytest.raises(
        ValueError, match="token, token_env, token_stdin, or secret_ref"
    ):
        RerankerApiConfig(
            endpoint="https://openrouter.ai/api/v1/rerank", model="rerank-model"
        )
    secret_ref_only = RerankerApiConfig(
        endpoint="https://openrouter.ai/api/v1/rerank",
        model="rerank-model",
        secret_ref="reranker-api",
    )
    assert secret_ref_only.secret_ref == "reranker-api"


def test_supervisor_refuses_local_reranker_without_gpu_runtime_or_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.installer.errors import ConfigurationError
    from ledgermind_local.installer.models import RerankerConfig, RerankerLocalConfig

    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    _release_with_bundled_python(paths)

    def configure(local: RerankerLocalConfig) -> None:
        write_installer_config(
            _config().model_copy(
                update={"reranker": RerankerConfig(mode="local", local=local)}
            ),
            paths,
        )

    configure(RerankerLocalConfig(catalog_id="qwen3-reranker-0.6b", device="auto"))
    with pytest.raises(ConfigurationError, match="not resolved"):
        _runtime(paths)
    configure(
        RerankerLocalConfig(
            catalog_id="qwen3-reranker-0.6b",
            model_path=str(tmp_path / "model"),
            runtime_path=str(tmp_path / "missing-runtime"),
            device="cuda",
        )
    )
    with pytest.raises(ConfigurationError, match="model or runtime is missing"):
        _runtime(paths)


def test_supervisor_starts_without_reranker_for_legacy_cpu_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledgermind_local.installer.models import RerankerConfig, RerankerLocalConfig

    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    paths = InstallerPaths(home_override=tmp_path)
    paths.ensure()
    _release_with_bundled_python(paths)
    write_installer_config(
        _config().model_copy(
            update={
                "reranker": RerankerConfig(
                    mode="local",
                    local=RerankerLocalConfig(
                        model_path=str(tmp_path / "model"),
                        runtime_path=str(tmp_path / "runtime"),
                        device="cpu",
                    ),
                )
            }
        ),
        paths,
    )

    # A 5.0.x CPU reranker is never run, and API embeddings need no model service.
    supervisor = _runtime(paths)

    assert "embedding" not in supervisor.commands
    assert not [
        part
        for command in supervisor.commands.values()
        for part in command
        if str(part).startswith("--reranker")
    ]


def test_local_reranker_config_projection_uses_computed_paths(tmp_path: Path) -> None:
    from ledgermind_local.installer.config_writer import build_local_config
    from ledgermind_local.installer.models import RerankerConfig, RerankerLocalConfig

    paths = InstallerPaths(home_override=tmp_path)
    revision = "e61197ed45024b0ed8a2d74b80b4d909f1255473"
    config = _config().model_copy(
        update={
            "reranker": RerankerConfig(
                mode="local",
                local=RerankerLocalConfig(
                    catalog_id="qwen3-reranker-0.6b",
                    model_path=str(
                        paths.models_dir
                        / "qwen3-reranker-0.6b"
                        / "snapshots"
                        / revision
                    ),
                    runtime_id="qwen3-reranker",
                    runtime_path=str(
                        paths.data_dir / "reranker-runtimes" / "qwen3-reranker" / "cpu"
                    ),
                    device="cpu",
                ),
            )
        }
    )
    local = build_local_config(config, paths)
    assert local.reranker.mode == "api"
    assert local.reranker.endpoint == "http://127.0.0.1:8767/rerank"
    assert local.reranker.model_path == config.reranker.model_path
    assert local.reranker.runtime_path == config.reranker.runtime_path
    assert local.reranker.model.endswith("Qwen3-Reranker-0.6B")


def _assert_matches_install_result_schema(payload: dict[str, object]) -> None:
    """Top-level type check of an install-result document (no jsonschema dependency)."""

    from ledgermind_local.installer.schema import INSTALL_RESULT_SCHEMA

    assert set(INSTALL_RESULT_SCHEMA["required"]) <= payload.keys()
    json_types: dict[str, type] = {
        "string": str,
        "integer": int,
        "array": list,
        "object": dict,
    }
    for key, value in payload.items():
        spec = INSTALL_RESULT_SCHEMA["properties"].get(key)
        if spec is None:
            continue
        allowed = spec["type"] if isinstance(spec["type"], list) else [spec["type"]]
        assert any(
            value is None if kind == "null" else isinstance(value, json_types[kind])
            for kind in allowed
        ), f"{key}={value!r} does not match {allowed}"


def test_install_result_schema_declares_optional_remediation() -> None:
    from ledgermind_local.installer.schema import INSTALL_RESULT_SCHEMA

    assert INSTALL_RESULT_SCHEMA["properties"]["remediation"] == {
        "type": ["string", "null"]
    }
    assert "remediation" not in INSTALL_RESULT_SCHEMA["required"]


def test_failed_json_result_carries_remediation_and_matches_the_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ledgermind_local.installer.errors import ExitCode
    from ledgermind_local.installer.models import RerankerLocalConfig
    from ledgermind_local.installer.reranker.validation import (
        LEGACY_CPU_RERANKER,
        REMEDIATION,
    )

    monkeypatch.setenv("LEDGERMIND_SECRET_BACKEND", "file")
    home = tmp_path / "home"
    paths = InstallerPaths(home_override=home)
    paths.ensure()
    legacy = _config().model_copy(
        update={
            "reranker": RerankerConfig(
                mode="local",
                local=RerankerLocalConfig(
                    model_path="/legacy/model",
                    runtime_path="/legacy/runtime",
                    device="cpu",
                ),
            )
        }
    )
    write_installer_config(legacy, paths)

    assert installer_cli.main(["update", "--json", "--home", str(home)]) == int(
        ExitCode.CONFIGURATION_INVALID
    )
    payload = json.loads(capsys.readouterr().out)
    _assert_matches_install_result_schema(payload)
    assert payload["remediation"] == REMEDIATION[LEGACY_CPU_RERANKER]

    # The check itself must reject a remediation that is neither a string nor null.
    with pytest.raises(AssertionError):
        _assert_matches_install_result_schema({**payload, "remediation": 7})
