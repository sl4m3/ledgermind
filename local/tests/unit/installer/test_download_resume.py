from __future__ import annotations

import hashlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from ledgermind_local.installer.download import download_artifact
from ledgermind_local.installer.errors import DownloadError

PAYLOAD = bytes(range(256)) * 4096  # 1 MiB


class _FlakyHandler(BaseHTTPRequestHandler):
    requests: ClassVar[list[str | None]] = []
    drop_first = True

    def log_message(self, *_args: object) -> None:
        return

    def do_GET(self) -> None:
        range_header = self.headers.get("Range")
        type(self).requests.append(range_header)
        if self.path == "/missing":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start = 0
        if range_header:
            start = int(range_header.removeprefix("bytes=").split("-", 1)[0])
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}")
        else:
            self.send_response(200)
        body = PAYLOAD[start:]
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if type(self).drop_first and not range_header:
            type(self).drop_first = False
            self.wfile.write(body[: len(body) // 3])
            self.wfile.flush()
            self.connection.shutdown(2)
            return
        self.wfile.write(body)


@pytest.fixture
def flaky_server():
    _FlakyHandler.requests = []
    _FlakyHandler.drop_first = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FlakyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_interrupted_transfer_resumes_with_range(tmp_path: Path, flaky_server: str) -> None:
    target = tmp_path / "model.safetensors"
    result = download_artifact(
        f"{flaky_server}/model.safetensors",
        target,
        expected_size=len(PAYLOAD),
        expected_sha256=hashlib.sha256(PAYLOAD).hexdigest(),
        retry_delay_seconds=0.01,
    )
    assert target.read_bytes() == PAYLOAD
    assert result.size == len(PAYLOAD)
    assert _FlakyHandler.requests[0] is None
    assert _FlakyHandler.requests[1] is not None
    assert _FlakyHandler.requests[1].startswith("bytes=")
    assert not list(tmp_path.glob(".*.part"))


def test_checksum_mismatch_is_not_retried_and_leaves_no_partial(
    tmp_path: Path, flaky_server: str
) -> None:
    _FlakyHandler.drop_first = False
    target = tmp_path / "model.safetensors"
    with pytest.raises(DownloadError, match="SHA-256"):
        download_artifact(
            f"{flaky_server}/model.safetensors",
            target,
            expected_size=len(PAYLOAD),
            expected_sha256="0" * 64,
            retry_delay_seconds=0.01,
        )
    assert not target.exists()
    assert not list(tmp_path.glob(".*.part"))
    assert len(_FlakyHandler.requests) == 1


def test_http_404_fails_without_retry(tmp_path: Path, flaky_server: str) -> None:
    with pytest.raises(DownloadError):
        download_artifact(
            f"{flaky_server}/missing",
            tmp_path / "missing.bin",
            expected_size=1,
            expected_sha256="0" * 64,
            retry_delay_seconds=0.01,
        )
    assert _FlakyHandler.requests == [None]
