"""Local reranker policy for 5.0.x configurations and the target release check."""

from __future__ import annotations

from typing import Any

import pytest
from test_reranker_install_order import (
    _api_reranker,
    _config,
    _local_embedding,
    _local_reranker,
)

from ledgermind_local.installer import hardware
from ledgermind_local.installer.errors import (
    ConfigurationError,
    ExitCode,
    PreflightError,
    UnsupportedPlatformError,
)
from ledgermind_local.installer.manifest import InstallManifest
from ledgermind_local.installer.models import RerankerConfig, RerankerLocalConfig
from ledgermind_local.installer.reranker import validation
from ledgermind_local.installer.reranker.validation import (
    LEGACY_CPU_RERANKER,
    LEGACY_ENABLED,
    MESSAGES,
    MIXED_GPU_DEVICES,
    NO_GPU,
    REMEDIATION,
    ROLLBACK_GPU_BLOCKED,
    UNSUPPORTED_RELEASE_RERANKER,
    LocalModelPolicyError,
    ResolvedLocalDevices,
    check_release_capabilities,
    is_legacy_cpu_installer,
    policy_status,
    remediation_for,
    validate_static,
)

PLATFORM = "linux-x86_64"
CATALOG = "qwen3-reranker-0.6b"
EMBEDDING_CATALOG = "nemotron-3-embed-1b-bf16"
EXPLICIT_PATHS = {"model_path": "/models/qwen", "runtime_path": "/runtime/qwen"}
CANONICAL_REMEDIATION = (
    "edit the configuration or run `ledgermind configure --config <new.json>`, "
    "then `ledgermind doctor`"
)
CANONICAL_MESSAGES = {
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
}


def _local(**fields: Any) -> RerankerConfig:
    return RerankerConfig(mode="local", local=RerankerLocalConfig(**fields))


def _host(*gpus: str) -> tuple[hardware.Device, ...]:
    """Detected devices: every host has a CPU, plus the given GPUs."""

    return tuple(hardware.Device(kind, True, f"test {kind}") for kind in ("cpu", *gpus))


def _probe_must_not_run() -> tuple[hardware.Device, ...]:
    raise AssertionError("the device probe must not run")


def _release(
    *,
    reranker_models: tuple[str, ...] = (CATALOG,),
    gpu_devices: tuple[str, ...] = ("cuda", "rocm"),
    minimum_glibc: str | None = None,
) -> InstallManifest:
    """Signed target release, reduced to the fields the capability check reads."""

    artifact = {
        "url": "https://releases.example.invalid/ledgermind.tar.zst",
        "size": 0,
        "sha256": "0" * 64,
        "platform": PLATFORM,
        "minimum_glibc": minimum_glibc,
    }
    return InstallManifest.model_validate(
        {
            "schema_version": 1,
            "release_version": "5.1.0",
            "published_at": "2026-11-28T00:00:00Z",
            "public_key_fingerprint": "fingerprint",
            "platforms": {PLATFORM: {"installer": artifact, "bundle": artifact}},
            "embedding_catalog": [
                {
                    "id": EMBEDDING_CATALOG,
                    "devices": ["cpu"],
                    "gpu_devices": ["cuda", "rocm"],
                    "gpu_runtime_id": "torch-gpu",
                }
            ],
            "components": {
                "reranker_catalog": {
                    "schema_version": 1,
                    "models": [
                        {
                            "id": model,
                            "runtime_id": "torch-gpu",
                            "devices": ["cuda", "rocm"],
                        }
                        for model in reranker_models
                    ],
                },
                "gpu_runtime_catalog": {
                    "schema_version": 1,
                    "runtimes": [
                        {"runtime_id": "torch-gpu", "device": device, "wheels": []}
                        for device in gpu_devices
                    ],
                },
            },
        }
    )


@pytest.mark.parametrize(
    ("reranker", "legacy"),
    [
        pytest.param(
            _local(**EXPLICIT_PATHS, device="cpu"), True, id="cpu-explicit-paths"
        ),
        pytest.param(_local(catalog_id=CATALOG, device="cpu"), True, id="cpu-catalog"),
        pytest.param(_local(**EXPLICIT_PATHS), True, id="auto-without-catalog"),
        pytest.param(_local(catalog_id=CATALOG), False, id="auto-with-catalog"),
        pytest.param(
            _local(catalog_id=CATALOG, device="cuda"), False, id="cuda-catalog"
        ),
        pytest.param(
            _local(catalog_id=CATALOG, device="rocm"), False, id="rocm-catalog"
        ),
        pytest.param(
            _local(**EXPLICIT_PATHS, device="cuda"), False, id="cuda-explicit-paths"
        ),
        pytest.param(
            _local(**EXPLICIT_PATHS, device="rocm"), False, id="rocm-explicit-paths"
        ),
        pytest.param(_api_reranker(), False, id="api"),
        pytest.param(RerankerConfig(), False, id="disabled"),
    ],
)
def test_is_legacy_cpu_installer_follows_the_5_0_x_device_rules(
    reranker: RerankerConfig, legacy: bool
) -> None:
    assert is_legacy_cpu_installer(_config(reranker=reranker)) is legacy


@pytest.mark.parametrize(
    "reranker",
    [
        pytest.param(_local(**EXPLICIT_PATHS, device="cpu"), id="cpu"),
        pytest.param(_local(**EXPLICIT_PATHS), id="auto-without-catalog"),
    ],
)
def test_validate_static_rejects_both_legacy_cpu_forms(
    reranker: RerankerConfig,
) -> None:
    with pytest.raises(LocalModelPolicyError) as excinfo:
        validate_static(_config(reranker=reranker))

    assert excinfo.value.code == LEGACY_CPU_RERANKER
    assert excinfo.value.details == {
        "code": LEGACY_CPU_RERANKER,
        "remediation": REMEDIATION[LEGACY_CPU_RERANKER],
    }


def test_validate_static_accepts_auto_with_catalog_and_explicit_gpu() -> None:
    validate_static(_config(reranker=_local_reranker()))
    validate_static(_config(reranker=_local(**EXPLICIT_PATHS, device="cuda")))


def test_legacy_cpu_remediation_offers_the_interactive_choice() -> None:
    assert remediation_for(LEGACY_CPU_RERANKER) == (
        "run `ledgermind update` in a terminal to choose a GPU, API or no reranker "
        "(or `ledgermind install --existing-mode reconfigure`); alternatively edit "
        "the configuration or run `ledgermind configure --config <new.json>`, then "
        "`ledgermind doctor`"
    )


@pytest.mark.parametrize(
    "code",
    [
        LEGACY_ENABLED,
        NO_GPU,
        UNSUPPORTED_RELEASE_RERANKER,
        ROLLBACK_GPU_BLOCKED,
        MIXED_GPU_DEVICES,
    ],
)
def test_other_codes_get_the_canonical_remediation(code: str) -> None:
    assert remediation_for(code) == CANONICAL_REMEDIATION
    assert LocalModelPolicyError(code).details == {
        "code": code,
        "remediation": CANONICAL_REMEDIATION,
    }


def test_policy_status_uses_the_code_specific_remediation() -> None:
    legacy = policy_status(_config(reranker=_local(**EXPLICIT_PATHS, device="cpu")))
    assert legacy["code"] == LEGACY_CPU_RERANKER
    assert legacy["remediation"] == REMEDIATION[LEGACY_CPU_RERANKER]

    # Embeddings and the reranker are independent: GPU embeddings with a disabled
    # reranker are a valid combination.
    gpu_embeddings = policy_status(
        _config(reranker=RerankerConfig(), embedding=_local_embedding("cuda"))
    )
    assert gpu_embeddings == {"status": "passed"}


@pytest.mark.parametrize(("code", "message"), list(CANONICAL_MESSAGES.items()))
def test_code_messages_stay_as_planned(code: str, message: str) -> None:
    assert MESSAGES[code] == message


@pytest.mark.parametrize(
    "release_kwargs",
    [
        pytest.param({"reranker_models": ()}, id="no-reranker-catalog"),
        pytest.param({"reranker_models": ("other-model",)}, id="model-not-in-catalog"),
        pytest.param({"gpu_devices": ()}, id="no-gpu-runtime"),
    ],
)
def test_target_without_a_gpu_reranker_artifact_is_unsupported(
    release_kwargs: dict[str, Any],
) -> None:
    with pytest.raises(LocalModelPolicyError) as excinfo:
        check_release_capabilities(
            _config(reranker=_local_reranker()),
            _release(**release_kwargs),
            detected=_host("cuda"),
            platform=PLATFORM,
        )

    assert excinfo.value.code == UNSUPPORTED_RELEASE_RERANKER


def test_target_supporting_cuda_on_a_cpu_only_host_reports_no_gpu() -> None:
    with pytest.raises(LocalModelPolicyError) as excinfo:
        check_release_capabilities(
            _config(reranker=_local_reranker()),
            _release(gpu_devices=("cuda",)),
            detected=_host(),
            platform=PLATFORM,
        )

    assert excinfo.value.code == NO_GPU


def test_host_gpu_the_target_does_not_support_reports_no_gpu() -> None:
    with pytest.raises(LocalModelPolicyError) as excinfo:
        check_release_capabilities(
            _config(reranker=_local_reranker()),
            _release(gpu_devices=("cuda",)),
            detected=_host("rocm"),
            platform=PLATFORM,
        )

    assert excinfo.value.code == NO_GPU


def test_target_supporting_cuda_on_a_cuda_host_resolves_the_reranker() -> None:
    resolved = check_release_capabilities(
        _config(reranker=_local_reranker()),
        _release(gpu_devices=("cuda",)),
        detected=_host("cuda"),
        platform=PLATFORM,
    )

    assert resolved == ResolvedLocalDevices(embedding=None, reranker="cuda")


def test_local_embedding_needs_a_gpu_runtime_on_the_target() -> None:
    with pytest.raises(ConfigurationError, match="unsupported by this release"):
        check_release_capabilities(
            _config(reranker=_api_reranker(), embedding=_local_embedding("cuda")),
            _release(gpu_devices=()),
            detected=_host("cuda"),
            platform=PLATFORM,
        )


def test_device_probe_runs_once_when_no_host_devices_are_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probes: list[str] = []

    def probe() -> tuple[hardware.Device, ...]:
        probes.append("probe")
        return _host("cuda")

    monkeypatch.setattr(validation, "detect_devices", probe)

    resolved = check_release_capabilities(
        _config(reranker=_local_reranker(), embedding=_local_embedding()),
        _release(),
        platform=PLATFORM,
    )

    assert probes == ["probe"]
    assert resolved == ResolvedLocalDevices(embedding="cuda", reranker="cuda")


def test_given_host_devices_skip_the_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(validation, "detect_devices", _probe_must_not_run)

    check_release_capabilities(
        _config(reranker=_local_reranker()),
        _release(),
        detected=_host("cuda"),
        platform=PLATFORM,
    )


def test_api_or_disabled_reranker_needs_no_device_and_no_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(validation, "detect_devices", _probe_must_not_run)

    for reranker in (_api_reranker(), RerankerConfig()):
        assert (
            check_release_capabilities(
                _config(reranker=reranker), _release(), platform=PLATFORM
            )
            is None
        )


@pytest.mark.parametrize(
    "reranker",
    [
        pytest.param(_local(**EXPLICIT_PATHS, device="cpu"), id="cpu"),
        pytest.param(_local(**EXPLICIT_PATHS), id="auto-without-catalog"),
    ],
)
def test_legacy_config_is_refused_before_the_host_or_glibc_is_consulted(
    monkeypatch: pytest.MonkeyPatch, reranker: RerankerConfig
) -> None:
    monkeypatch.setattr(validation, "detect_devices", _probe_must_not_run)
    monkeypatch.setattr(
        validation, "libc_ver", lambda: pytest.fail("glibc must not be checked")
    )

    with pytest.raises(LocalModelPolicyError) as excinfo:
        check_release_capabilities(
            _config(reranker=reranker),
            _release(minimum_glibc="2.39"),
            detected=_host("cuda"),
            platform=PLATFORM,
        )

    assert excinfo.value.code == LEGACY_CPU_RERANKER


def test_release_without_this_platform_is_refused() -> None:
    with pytest.raises(
        ConfigurationError, match="does not support platform linux-aarch64"
    ):
        check_release_capabilities(
            _config(reranker=_api_reranker()),
            _release(),
            platform="linux-aarch64",
        )


@pytest.mark.parametrize("libc_version", ["2.39", "2.40"])
def test_host_glibc_at_or_above_the_release_minimum_is_accepted(
    monkeypatch: pytest.MonkeyPatch, libc_version: str
) -> None:
    monkeypatch.setattr(validation, "libc_ver", lambda: ("glibc", libc_version))

    resolved = check_release_capabilities(
        _config(reranker=_local_reranker()),
        _release(minimum_glibc="2.39"),
        detected=_host("cuda"),
        platform=PLATFORM,
    )

    assert resolved == ResolvedLocalDevices(embedding=None, reranker="cuda")


@pytest.mark.parametrize(
    ("libc", "error", "exit_code"),
    [
        pytest.param(
            ("glibc", "2.31"),
            UnsupportedPlatformError,
            ExitCode.UNSUPPORTED_PLATFORM,
            id="older-glibc",
        ),
        pytest.param(
            ("musl", "1.2"),
            UnsupportedPlatformError,
            ExitCode.UNSUPPORTED_PLATFORM,
            id="not-glibc",
        ),
        pytest.param(
            ("glibc", "2.x"),
            PreflightError,
            ExitCode.PREFLIGHT_FAILED,
            id="unparsable",
        ),
        # Same as install(): an unknown libc version is a preflight failure.
        pytest.param(
            ("", ""),
            PreflightError,
            ExitCode.PREFLIGHT_FAILED,
            id="no-version",
        ),
    ],
)
def test_host_glibc_below_the_release_minimum_is_refused_like_install(
    monkeypatch: pytest.MonkeyPatch,
    libc: tuple[str, str],
    error: type[Exception],
    exit_code: ExitCode,
) -> None:
    monkeypatch.setattr(validation, "libc_ver", lambda: libc)

    with pytest.raises(error) as excinfo:
        check_release_capabilities(
            _config(reranker=_local_reranker()),
            _release(minimum_glibc="2.39"),
            detected=_host("cuda"),
            platform=PLATFORM,
        )

    assert excinfo.value.exit_code == exit_code
