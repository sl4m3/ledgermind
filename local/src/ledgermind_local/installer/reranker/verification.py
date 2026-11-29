"""Checksum and GPU inference smoke checks for the local reranker."""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..embeddings.verification import verify_model_files

_SMOKE_RESULT = {"status": "passed", "scores": 2}


def verify_reranker_model_files(
    model_dir: str | Path, entry: dict[str, Any]
) -> dict[str, Any]:
    return verify_model_files(model_dir, entry, label="reranker")


def verify_local_reranker_inference(
    *,
    python_executable: str | Path,
    code_paths: Sequence[str | Path],
    runtime_path: str | Path,
    model_path: str | Path,
    device: str,
    startup_timeout_seconds: float = 300.0,
    score_timeout_seconds: float = 120.0,
) -> dict[str, Any]:
    """Score two documents through the production worker on the GPU.

    The smoke runs exactly what the local model service runs: the bundled
    interpreter, the bundled Local/inference code and ``LocalGpuReranker`` with
    the provisioned GPU runtime.  The parent never imports torch.
    """

    script = textwrap.dedent(
        """
        import json
        import math
        import sys


        def main():
            from ledgermind_local.inference.reranker_worker import LocalGpuReranker

            scorer = LocalGpuReranker(
                sys.argv[1],
                sys.argv[2],
                runtime_path=sys.argv[3],
                startup_timeout=float(sys.argv[4]),
                score_timeout=float(sys.argv[5]),
            )
            try:
                scores = scorer.score(
                    "How should a release be validated?",
                    [
                        "content: Run the signed release checks before publishing.",
                        "content: Bananas are a good source of potassium.",
                    ],
                )
            finally:
                scorer.close()
            if len(scores) != 2 or not all(math.isfinite(float(v)) for v in scores):
                raise RuntimeError("invalid reranker smoke scores")
            if "torch" in sys.modules:
                raise RuntimeError("reranker parent process imported torch")
            print(json.dumps({"status": "passed", "scores": len(scores)}))


        main()
        """
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTHON") and key != "VIRTUAL_ENV"
    }
    environment["PYTHONPATH"] = os.pathsep.join(str(Path(path)) for path in code_paths)
    environment["PYTHONNOUSERSITE"] = "1"
    timeout = startup_timeout_seconds + score_timeout_seconds + 60.0
    try:
        completed = subprocess.run(
            (
                str(python_executable),
                "-s",
                "-c",
                script,
                str(Path(model_path).expanduser()),
                device,
                str(Path(runtime_path).expanduser()),
                str(startup_timeout_seconds),
                str(score_timeout_seconds),
            ),
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=environment,
        )
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
    except subprocess.CalledProcessError as exc:
        detail = [
            line for line in (exc.stderr or exc.stdout or "").strip().splitlines() if line
        ]
        suffix = f": {detail[-1][:300]}" if detail else ""
        raise ValueError(f"local GPU reranker inference smoke failed{suffix}") from exc
    except (
        OSError,
        subprocess.SubprocessError,
        json.JSONDecodeError,
        IndexError,
    ) as exc:
        raise ValueError("local GPU reranker inference smoke failed") from exc
    if payload != _SMOKE_RESULT:
        raise ValueError("local GPU reranker returned invalid smoke metadata")
    return {**_SMOKE_RESULT, "device": device}


__all__ = ["verify_local_reranker_inference", "verify_reranker_model_files"]
