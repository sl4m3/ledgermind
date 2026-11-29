"""Local-only GPU reranker worker built on the shared Qwen worker protocol.

The local model service never imports the Qwen model in its own process.  It
spawns one worker process per reranker; the worker puts the provisioned GPU
runtime (``<runtime>/site-packages``) at the front of ``sys.path`` *before*
anything can import torch, then hands over to the shared
``ledgermind_inference.retrieval_reranker._worker_main`` loop.

This module is intentionally independent from the cloud inference server: the
GPU-only rule and the import order are local product policy, so the shared
``ledgermind_inference`` package does not change.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, cast

GPU_DEVICES = ("cuda", "rocm")
DEFAULT_STARTUP_TIMEOUT_SECONDS = 300.0
DEFAULT_SCORE_TIMEOUT_SECONDS = 120.0


def gpu_worker_main(
    connection: Any,
    model_path: str,
    device: str,
    runtime_path: str | None = None,
) -> None:
    """Worker entry point executed in a fresh ``spawn`` process."""

    if device not in GPU_DEVICES:
        _send_error(connection, "UnsupportedDevice")
        return
    if runtime_path:
        packages = Path(runtime_path).expanduser() / "site-packages"
        if not packages.is_dir():
            _send_error(connection, "MissingGpuRuntime")
            return
        location = str(packages)
        if location in sys.path:
            sys.path.remove(location)
        sys.path.insert(0, location)
    # Imported only now, after the GPU runtime is first on sys.path.
    from ledgermind_inference.retrieval_reranker import _worker_main

    _worker_main(connection, model_path, device, None)


def _send_error(connection: Any, detail: str) -> None:
    try:
        connection.send(("error", detail))
    except (OSError, EOFError):
        pass
    finally:
        connection.close()


class LocalGpuReranker:
    """Qwen reranker in an isolated GPU worker with explicit timeouts."""

    def __init__(
        self,
        model_path: str | Path,
        device: str,
        *,
        runtime_path: str | Path | None,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
        score_timeout: float = DEFAULT_SCORE_TIMEOUT_SECONDS,
    ) -> None:
        if device not in GPU_DEVICES:
            raise ValueError("local reranker requires a cuda or rocm device")
        if startup_timeout <= 0 or score_timeout <= 0:
            raise ValueError("local reranker timeouts must be positive")
        from ledgermind_inference.retrieval_reranker import QwenWorkerReranker

        self.device = device
        self.model_path = str(Path(model_path).expanduser())
        self.runtime_path = (
            str(Path(runtime_path).expanduser()) if runtime_path is not None else None
        )
        self._worker = QwenWorkerReranker(
            self.model_path,
            device,
            startup_timeout=float(startup_timeout),
            score_timeout=float(score_timeout),
            worker_target=gpu_worker_main,
            runtime_path=self.runtime_path,
        )

    def score(self, query: str, documents: list[str]) -> list[float]:
        return cast(list[float], self._worker.score(query, list(documents)))

    def count_tokens(self, text: str) -> int:
        return cast(int, self._worker.count_tokens(text))

    def stats(self) -> dict[str, int]:
        return cast(dict[str, int], self._worker.stats())

    def close(self) -> None:
        self._worker.close()


__all__ = [
    "DEFAULT_SCORE_TIMEOUT_SECONDS",
    "DEFAULT_STARTUP_TIMEOUT_SECONDS",
    "GPU_DEVICES",
    "LocalGpuReranker",
    "gpu_worker_main",
]
