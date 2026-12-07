from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from ledgermind_integrations.adapters.hermes.config import HermesConfig
from ledgermind_integrations.adapters.hermes.runtime import HermesPluginRuntime
from ledgermind_integrations.runtime.client import (
    LedgerMindNetworkError,
    LedgerMindPlanRequiredError,
)
from ledgermind_integrations.runtime.spool import FileSpool


def _config(tmp_path: Path) -> HermesConfig:
    return HermesConfig(
        endpoint="http://127.0.0.1:8765",
        token_file=str(tmp_path / "token"),
        memory_space_id="workspace_01",
        source_instance_id="src_hermes_local",
        profile_id="default",
        state_db_path=str(tmp_path / "state.db"),
        spool_dir=str(tmp_path / "spool"),
        # Generous on purpose: a timeout takes the retry branch and would hide the count.
        context_timeout_seconds=5.0,
    )


class _FailingRecallClient:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.recalls = 0

    def retrieve_context(self, **_kwargs: object) -> dict[str, Any]:
        self.recalls += 1
        raise self.error


def _recall(tmp_path: Path, client: _FailingRecallClient) -> dict[str, str] | None:
    runtime = HermesPluginRuntime(
        config=_config(tmp_path),
        client=cast(Any, client),
        spool=FileSpool(tmp_path / "spool"),
    )
    try:
        return runtime.on_pre_llm_call(user_message="hello")
    finally:
        runtime.stop()


def test_recall_refused_without_package_is_requested_once_per_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setenv("LEDGERMIND_HERMES_TRACE_PATH", str(trace))
    client = _FailingRecallClient(
        LedgerMindPlanRequiredError("server returned 402: plan_required", code="plan_required")
    )

    assert _recall(tmp_path, client) is None
    assert client.recalls == 1
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    failures = [event for event in events if event["event"] == "pre_llm_call_failure"]
    assert [event["failure_code"] for event in failures] == [
        "context_LedgerMindPlanRequiredError"
    ]


def test_transient_recall_failure_is_still_retried_once(tmp_path: Path) -> None:
    client = _FailingRecallClient(LedgerMindNetworkError("connection reset"))

    assert _recall(tmp_path, client) is None
    assert client.recalls == 2
