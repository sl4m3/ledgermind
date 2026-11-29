"""Local, non-billable reranker readiness reporting."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..gpu_runtime import read_runtime_state, site_packages
from ..models import InstallerConfig
from ..paths import InstallerPaths
from .validation import policy_status


def reranker_readiness(
    config: InstallerConfig, paths: InstallerPaths
) -> dict[str, Any]:
    """Describe reranker state from installed files, without provider calls."""

    del paths  # paths are recorded in the effective installer config
    reranker = config.reranker
    if reranker.mode == "disabled":
        return {"status": "disabled", "readiness": "disabled; Core ranking"}
    if reranker.mode == "api":
        api = reranker.api
        return {
            "status": "configured",
            "model": api.model if api else None,
            "endpoint": api.endpoint if api else None,
            "readiness": (
                f"api-configured; model={api.model}" if api else "api-misconfigured"
            ),
        }
    policy = policy_status(config)
    if policy["status"] != "passed":
        return {
            "status": "invalid",
            "code": policy["code"],
            "message": policy["message"],
            "remediation": policy["remediation"],
            "readiness": f"{policy['code']}: {policy['message']}",
        }
    local = reranker.local
    model_path = local.model_path if local else None
    runtime_path = local.runtime_path if local else None
    model_ok = bool(
        model_path and (Path(model_path).expanduser() / "model.safetensors").is_file()
    )
    runtime_ok = bool(runtime_path and site_packages(runtime_path).is_dir())
    state = read_runtime_state(runtime_path) if runtime_path else None
    missing: list[str] = []
    if not model_ok:
        missing.append("model")
    if not runtime_ok:
        missing.append("gpu-runtime")
    status = "ready" if not missing else "missing-artifacts"
    model_id = local.catalog_id if local and local.catalog_id else "explicit-paths"
    readiness = (
        f"local-ready; model={model_id}; device={reranker.device}"
        if status == "ready"
        else "local-missing; " + ", ".join(missing) + "; run ledgermind repair"
    )
    return {
        "status": status,
        "catalog_id": local.catalog_id if local else None,
        "runtime_id": local.runtime_id if local else None,
        "model_path": model_path,
        "runtime_path": runtime_path,
        "runtime_packages": (state or {}).get("packages"),
        "device": reranker.device,
        "missing": missing,
        "readiness": readiness,
    }


__all__ = ["reranker_readiness"]
