"""A platform bundle ships the Local and Core licenses under its signed manifest."""

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

LOCAL_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = LOCAL_ROOT / "scripts" / "build-platform-bundle.py"
LOCAL_LICENSES = ("LICENSE", "NOTICE", "COPYING")
CORE_LICENSE_TEXT = b"Core license text\n"
requires_bundle_tools = pytest.mark.skipif(
    shutil.which("objdump") is None or shutil.which("zstd") is None,
    reason="the bundle build needs objdump (binutils) and zstd",
)


def _fixture(tmp_path: Path) -> tuple[list[str], Path, Ed25519PrivateKey]:
    key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "signing.key"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    core = tmp_path / "ledgermind-core"
    core.write_bytes(b"core binary\n")
    (tmp_path / "ledgermind-core.sig").write_bytes(b"core signature\n")
    (tmp_path / "ledgermind-core.pub").write_bytes(b"core public key\n")
    core_license = tmp_path / "CORE-LICENSE"
    core_license.write_bytes(CORE_LICENSE_TEXT)
    installer = tmp_path / "ledgermind-installer"
    installer.write_bytes(b"installer\n")
    (tmp_path / "ledgermind-installer.json").write_text(
        json.dumps({"public_key_fingerprint": hashlib.sha256(public).hexdigest()}),
        encoding="utf-8",
    )
    local = tmp_path / "local-source"
    (local / "ledgermind_local").mkdir(parents=True)
    (local / "ledgermind_local" / "__init__.py").write_text("", encoding="utf-8")
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "bin" / "python3.12").write_bytes(b"#!/bin/sh\n")
    site_packages = tmp_path / "site-packages"
    lifecycle = site_packages / "ledgermind_integrations" / "adapters" / "lifecycle"
    lifecycle.mkdir(parents=True)
    for name in ("__init__.py", "bridge.py", "config.py"):
        (lifecycle / name).write_text("", encoding="utf-8")
    integrations = tmp_path / "integrations"
    for integration in ("hermes", "opencode", "openclaw"):
        (integrations / integration).mkdir(parents=True)
        (integrations / integration / "README.txt").write_text(integration, encoding="utf-8")
    output = tmp_path / "out"
    command = [
        sys.executable,
        str(SCRIPT),
        "--output",
        str(output),
        "--release-version",
        "0.0.0-test",
        "--platform",
        "linux-x86_64",
        "--core",
        str(core),
        "--core-license",
        str(core_license),
        "--local-source",
        str(local),
        "--integrations-source",
        str(integrations),
        "--installer",
        str(installer),
        "--signing-key",
        str(key_path),
        "--site-packages",
        str(site_packages),
        "--python-runtime",
        str(runtime),
    ]
    return command, output, key


@requires_bundle_tools
def test_bundle_ships_local_and_core_licenses_under_the_signed_manifest(
    tmp_path: Path,
) -> None:
    command, output, key = _fixture(tmp_path)

    completed = subprocess.run(command, capture_output=True, text=True, check=False)

    assert completed.returncode == 0, completed.stderr
    bundle = output / "bundle"
    licenses = bundle / "LICENSES"
    assert sorted(path.name for path in licenses.iterdir()) == sorted(
        [*LOCAL_LICENSES, "ledgermind-core-LICENSE"]
    )
    for name in LOCAL_LICENSES:
        assert (licenses / name).read_bytes() == (LOCAL_ROOT / name).read_bytes()
    assert (licenses / "ledgermind-core-LICENSE").read_bytes() == CORE_LICENSE_TEXT
    manifest = (bundle / "bundle-manifest.json").read_bytes()
    key.public_key().verify((bundle / "signatures" / "manifest.sig").read_bytes(), manifest)
    artifacts = json.loads(manifest)["artifacts"]
    for name in (*LOCAL_LICENSES, "ledgermind-core-LICENSE"):
        relative = f"LICENSES/{name}"
        assert artifacts[relative]["sha256"] == hashlib.sha256(
            (bundle / relative).read_bytes()
        ).hexdigest()


def test_bundle_build_fails_without_the_core_license(tmp_path: Path) -> None:
    command, output, _ = _fixture(tmp_path)
    missing = tmp_path / "missing-LICENSE"
    command[command.index("--core-license") + 1] = str(missing)

    completed = subprocess.run(command, capture_output=True, text=True, check=False)

    assert completed.returncode != 0
    assert f"license file does not exist: {missing}" in completed.stderr
    assert not output.exists()


def test_bundle_builder_refuses_linux_aarch64(tmp_path: Path) -> None:
    command, output, _ = _fixture(tmp_path)
    command[command.index("--platform") + 1] = "linux-aarch64"

    completed = subprocess.run(command, capture_output=True, text=True, check=False)

    assert completed.returncode == 2
    assert "invalid choice: 'linux-aarch64'" in completed.stderr
    assert not output.exists()
