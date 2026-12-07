from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ledgermind_local.core_gateway.contracts import (
    MAX_OUTPUT_TOKENS,
    ROUND_SEMANTIC_OUTPUT_BUDGET_ENV,
    CoreExecutionTask,
    parse_output_budget,
)
from ledgermind_local.core_gateway.sandbox import (
    _sandbox_environment,
    _sanitized_environment,
)
from ledgermind_local.core_gateway.supervisor import CoreSupervisor

KEY = ROUND_SEMANTIC_OUTPUT_BUDGET_ENV
MALFORMED_OR_OUT_OF_RANGE = [
    "0",
    "-1",
    "+5",
    "1_000",
    # ARABIC-INDIC DIGITS FIVE ZERO: int() accepts them, the budget does not.
    "٥٠",
    "50001",
    "262144",
    "abc",
    "",
]
BWRAP_COMMAND = ("/opt/ledgermind-core/bin/ledgermind-core",)


def _generate_json_payload(max_output_tokens: object) -> dict[str, object]:
    return {
        "schema_version": 2,
        "task_id": "task-1",
        "task_kind": "generate_json",
        "operation": "core_owned_operation",
        "profile_slot": "operational",
        "memory_space_id": "space-1",
        "expires_at": "2026-08-08T12:00:00Z",
        "lease": None,
        "model_request": {
            "messages": [{"role": "user", "content": "opaque input"}],
            "max_output_tokens": max_output_tokens,
            "response_format": "json_object",
        },
        "embedding_request": None,
        "operation_input": None,
    }


def test_output_budget_ceiling_is_one_shared_value() -> None:
    assert MAX_OUTPUT_TOKENS == 50_000
    assert KEY == "LEDGERMIND_ROUND_SEMANTIC_OUTPUT_BUDGET"


@pytest.mark.parametrize("raw", MALFORMED_OR_OUT_OF_RANGE)
def test_parse_output_budget_rejects_malformed_and_out_of_range(raw: str) -> None:
    assert parse_output_budget(raw) is None


def test_parse_output_budget_rejects_unset_value() -> None:
    assert parse_output_budget(None) is None


def test_parse_output_budget_trims_whitespace_and_accepts_bounds() -> None:
    assert str(parse_output_budget(" 7 ")) == "7"
    assert parse_output_budget("1") == 1
    assert parse_output_budget("50000") == 50_000


def test_model_request_accepts_ceiling_and_rejects_above_it() -> None:
    task = CoreExecutionTask.from_payload(_generate_json_payload(MAX_OUTPUT_TOKENS))
    assert task.model_request is not None
    assert task.model_request["max_output_tokens"] == MAX_OUTPUT_TOKENS

    with pytest.raises(TypeError, match="max_output_tokens"):
        CoreExecutionTask.from_payload(_generate_json_payload(MAX_OUTPUT_TOKENS + 1))


@pytest.mark.parametrize("raw", MALFORMED_OR_OUT_OF_RANGE)
def test_sandbox_does_not_forward_malformed_output_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv(KEY, raw)

    assert KEY not in _sanitized_environment(tmp_path)
    assert KEY not in _sandbox_environment(tmp_path, BWRAP_COMMAND)


def test_sandbox_forwards_only_normalized_output_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(KEY, " 7 ")

    assert _sanitized_environment(tmp_path)[KEY] == "7"
    assert _sandbox_environment(tmp_path, BWRAP_COMMAND)[KEY] == "7"


def test_sandbox_forwards_output_budget_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(KEY, "50000")

    assert _sanitized_environment(tmp_path)[KEY] == "50000"


@pytest.mark.parametrize("raw", MALFORMED_OR_OUT_OF_RANGE)
def test_core_spawn_environment_does_not_forward_malformed_output_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv(KEY, raw)
    supervisor = CoreSupervisor(
        [sys.executable, "-c", "pass"],
        core_data_dir=tmp_path,
        semantic_language="ru",
    )

    assert KEY not in supervisor._build_environment()


def test_core_spawn_environment_forwards_only_normalized_output_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(KEY, " 7 ")
    supervisor = CoreSupervisor(
        [sys.executable, "-c", "pass"],
        core_data_dir=tmp_path,
        semantic_language="ru",
    )

    assert supervisor._build_environment()[KEY] == "7"
