from __future__ import annotations

import socket
import sys
import time

import pytest

from ledgermind_local.runtime.supervisor import RuntimeSupervisor

LOOPBACK = "127.0.0.1"


def _port_left_in_time_wait() -> int:
    """Close the server side of a loopback connection first; return its port."""

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((LOOPBACK, 0))
        server.listen(1)
        port = server.getsockname()[1]
        client = socket.create_connection((LOOPBACK, port), timeout=5)
        try:
            accepted, _ = server.accept()
            accepted.close()
            assert client.recv(1) == b""
        finally:
            client.close()
    finally:
        server.close()
    return port


@pytest.mark.skipif(
    sys.platform != "linux", reason="TIME_WAIT bind rules are checked on Linux"
)
def test_port_probe_ignores_time_wait_left_by_previous_listener() -> None:
    port = _port_left_in_time_wait()
    # The probe result means nothing unless a plain bind really conflicts.
    plain_error: OSError | None = None
    deadline = time.monotonic() + 1.0
    while plain_error is None and time.monotonic() < deadline:
        plain = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            plain.bind((LOOPBACK, port))
        except OSError as exc:
            plain_error = exc
        finally:
            plain.close()
        time.sleep(0.05)
    if plain_error is None:
        pytest.skip("kernel kept no TIME_WAIT socket on this port")

    assert RuntimeSupervisor._port_available(LOOPBACK, port) is True


@pytest.mark.parametrize("reuse_address", [False, True], ids=["plain", "reuse"])
def test_port_probe_treats_active_listener_as_busy(reuse_address: bool) -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if reuse_address:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((LOOPBACK, 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        assert RuntimeSupervisor._port_available(LOOPBACK, port) is False
    finally:
        listener.close()
