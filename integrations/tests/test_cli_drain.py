"""The drain CLI's public, single-line delivery status."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest

from ledgermind_integrations.adapters.lifecycle import bridge as bridge_module
from ledgermind_integrations.cli import main
from ledgermind_integrations.runtime.spool import FileSpool


def _config_path(tmp_path: Path, **overrides: Any) -> Path:
    payload = {
        "target": "codex",
        "endpoint": "http://127.0.0.1:9",
        "token_file": "",
        "memory_space_id": "space-1",
        "source_instance_id": "source-1",
        "profile_id": "generation-operational",
        "spool_dir": str(tmp_path / "spool"),
        "runtime_command": "ledgermind",
    }
    payload.update(overrides)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _no_runtime_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty drain performs no HTTP; make that guarantee explicit and offline."""

    @contextmanager
    def fake_leased_client(
        _config: object, _session_id: str, **_kwargs: object
    ) -> Iterator[object]:
        yield object()

    monkeypatch.setattr(bridge_module, "_leased_client", fake_leased_client)


def _drain_status(capsys: pytest.CaptureFixture[str], config_path: Path) -> dict[str, int]:
    assert main(["drain", "--config", str(config_path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    return json.loads(lines[0])


def test_empty_spool_reports_zero_counters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = _config_path(tmp_path)

    assert _drain_status(capsys, config_path) == {
        "delivered": 0,
        "pending_capture": 0,
        "ready_delivery": 0,
        "inflight": 0,
        "failed": 0,
    }


def test_failed_rounds_are_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config_path = _config_path(tmp_path)
    spool = FileSpool(str(tmp_path / "spool"))
    spool.failed_dir.mkdir(parents=True, exist_ok=True)
    (spool.failed_dir / "bad-round.json").write_text("{}", encoding="utf-8")

    status = _drain_status(capsys, config_path)

    assert status["failed"] >= 1
    assert status["delivered"] == 0
