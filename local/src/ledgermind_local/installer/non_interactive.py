"""Non-interactive config loading with no hidden prompts."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import TextIO

from ..model_defaults import load_model_defaults
from .errors import ConfigurationError
from .models import InstallerConfig, ResolutionDecisionConfig
from .permissions import assert_private
from .reranker.validation import LEGACY_ENABLED, LocalModelPolicyError, validate_static
from .secret_refs import GENERATION_SECRET_REF


def load_non_interactive_config(
    path: str | Path | None,
    *,
    stdin: TextIO | None = None,
) -> tuple[InstallerConfig, str | None, str | None, str | None]:
    if path is None:
        raise ConfigurationError("--config is required in non-interactive mode")
    target = Path(path).expanduser()
    try:
        assert_private(target, directory=False)
    except Exception as exc:
        raise ConfigurationError("--config must be a 0600 private file") from exc
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"cannot read install config: {target}") from exc
    if isinstance(payload, dict):
        reranker_payload = payload.get("reranker")
        if isinstance(reranker_payload, dict) and "enabled" in reranker_payload:
            raise LocalModelPolicyError(LEGACY_ENABLED)
        _prefill_reranker_payload(payload)
    try:
        config = InstallerConfig.model_validate(payload)
    except ValueError as exc:
        raise ConfigurationError(f"install config is invalid: {exc}") from exc
    # Host-independent local model rules fail here with canonical codes; the
    # device-dependent rules are enforced by install before any download.
    validate_static(config)
    if (
        isinstance(payload, dict)
        and "resolution_decision" not in payload
        and config.resolution_decision is None
    ):
        config = config.model_copy(
            update={"resolution_decision": ResolutionDecisionConfig(backend="decisions")}
        )
    generation_stdin: str | None = None
    embedding_stdin: str | None = None
    if config.generation.token_stdin:
        stream = stdin or sys.stdin
        generation_stdin = stream.readline().rstrip("\r\n")
        if not generation_stdin:
            raise ConfigurationError(
                "generation token_stdin was requested but stdin is empty"
            )
    if (
        config.embedding.mode == "api"
        and config.embedding.api is not None
        and config.embedding.api.token_stdin
    ):
        stream = stdin or sys.stdin
        embedding_stdin = stream.readline().rstrip("\r\n")
        if not embedding_stdin:
            raise ConfigurationError(
                "embedding token_stdin was requested but stdin is empty"
            )
    for env_name in (
        config.generation.token_env,
        config.resolution_decision.token_env
        if config.resolution_decision is not None
        else None,
    ):
        if env_name and not os.environ.get(env_name):
            raise ConfigurationError(
                f"required secret environment variable is empty: {env_name}"
            )
    if config.embedding.mode == "api" and config.embedding.api is not None:
        env_name = config.embedding.api.token_env
        if env_name and not os.environ.get(env_name):
            raise ConfigurationError(
                f"required secret environment variable is empty: {env_name}"
            )
    reranker_stdin: str | None = None
    if config.reranker.mode == "api" and config.reranker.api is not None:
        defaults = load_model_defaults()
        api = config.reranker.api
        openrouter_base = defaults.reranker_api_endpoint.rsplit("/rerank", 1)[0]
        endpoint = api.endpoint.rstrip("/")
        openrouter_rerank = endpoint.startswith(openrouter_base.rstrip("/"))
        if openrouter_rerank or not endpoint:
            updates: dict[str, object] = {}
            if not endpoint:
                updates["endpoint"] = defaults.reranker_api_endpoint
            if not api.model:
                updates["model"] = defaults.reranker_api
            if not (api.token or api.token_env or api.secret_ref):
                # OpenRouter reranking reuses the generation credential.
                updates["secret_ref"] = (
                    config.generation.secret_ref or GENERATION_SECRET_REF
                )
                if config.generation.token_env:
                    updates["token_env"] = config.generation.token_env
            if updates:
                api = api.model_copy(update=updates)
                config = config.model_copy(
                    update={"reranker": config.reranker.model_copy(update={"api": api})}
                )
        if api.token_stdin:
            stream = stdin or sys.stdin
            reranker_stdin = stream.readline().rstrip("\r\n")
            if not reranker_stdin:
                raise ConfigurationError(
                    "reranker token_stdin was requested but stdin is empty"
                )
        if api.token_env and not os.environ.get(api.token_env):
            raise ConfigurationError(
                f"required secret environment variable is empty: {api.token_env}"
            )
    return config, generation_stdin, embedding_stdin, reranker_stdin


def _prefill_reranker_payload(payload: dict[str, object]) -> None:
    reranker = payload.get("reranker")
    if not isinstance(reranker, dict):
        return
    api = reranker.get("api")
    if not isinstance(api, dict):
        return
    defaults = load_model_defaults()
    openrouter_base = defaults.reranker_api_endpoint.rsplit("/rerank", 1)[0]
    endpoint = str(api.get("endpoint") or "").strip().rstrip("/")
    if endpoint and not endpoint.startswith(openrouter_base.rstrip("/")):
        return
    if not endpoint:
        api["endpoint"] = defaults.reranker_api_endpoint
    if not str(api.get("model") or "").strip():
        api["model"] = defaults.reranker_api
    has_secret = any(
        str(api.get(field) or "").strip()
        for field in ("token", "token_env", "secret_ref")
    ) or bool(api.get("token_stdin"))
    if not has_secret:
        generation = payload.get("generation")
        generation_env = (
            generation.get("token_env") if isinstance(generation, dict) else None
        )
        if generation_env:
            api["token_env"] = generation_env
        else:
            api["secret_ref"] = GENERATION_SECRET_REF


__all__ = ["load_non_interactive_config"]
