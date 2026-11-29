"""Post-download and runtime embedding verification."""

from __future__ import annotations

import json
import math
import os
import subprocess
import textwrap
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..verify import sha256_file


def _checked_model_path(root: Path, value: object) -> Path:
    relative = Path(str(value).replace("\\", "/"))
    if relative.is_absolute() or ".." in relative.parts or relative == Path("."):
        raise ValueError("model catalog contains an unsafe file path")
    return root / relative


def _expected_records(entry: dict[str, Any]) -> list[tuple[str, str, int | None]]:
    hashes = dict(entry.get("sha256", {}))
    if hashes:
        return [(str(name), str(digest), None) for name, digest in hashes.items()]
    records: list[tuple[str, str, int | None]] = []
    for record in entry.get("files") or []:
        if isinstance(record, dict) and record.get("name") and record.get("sha256"):
            size = record.get("size")
            records.append(
                (
                    str(record["name"]),
                    str(record["sha256"]),
                    size if isinstance(size, int) and not isinstance(size, bool) else None,
                )
            )
    return records


def verify_model_files(
    model_dir: str | Path,
    entry: dict[str, Any],
    *,
    label: str = "embedding",
) -> dict[str, Any]:
    """Verify every signed model file by size (when signed) and SHA-256."""

    root = Path(model_dir)
    expected = _expected_records(entry)
    if not expected:
        raise ValueError(f"signed {label} catalog has no checksums to verify")
    checked = 0
    for name, digest, size in expected:
        path = _checked_model_path(root, name)
        if not path.is_file():
            raise ValueError(f"{label} model file is missing: {name}")
        if size is not None and path.stat().st_size != size:
            raise ValueError(f"{label} model size mismatch: {name}")
        if sha256_file(path).lower() != digest.lower():
            raise ValueError(f"{label} model checksum mismatch: {name}")
        checked += 1
    return {
        "files_checked": checked,
        "license": entry.get("license"),
        "status": "passed",
    }


def run_embedding_smoke(
    embed: Callable[[Sequence[str]], Sequence[Sequence[float]]],
    *,
    dimensions: int,
) -> dict[str, Any]:
    one = [
        tuple(float(value) for value in vector)
        for vector in embed(("LedgerMind smoke",))
    ]
    batch = [
        tuple(float(value) for value in vector)
        for vector in embed(("LedgerMind smoke", "LedgerMind smoke 2"))
    ]
    if len(one) != 1 or len(batch) != 2:
        raise ValueError("embedding smoke returned an invalid batch")
    if any(
        len(vector) != dimensions or not all(math.isfinite(value) for value in vector)
        for vector in (*one, *batch)
    ):
        raise ValueError(
            "embedding smoke returned invalid dimensions or non-finite floats"
        )
    repeat = tuple(float(value) for value in embed(("LedgerMind smoke",))[0])
    deterministic = repeat == one[0]
    if not deterministic:
        raise ValueError("embedding runtime is not deterministic for identical input")
    return {
        "status": "passed",
        "dimensions": dimensions,
        "deterministic": deterministic,
    }


def verify_local_runtime_inference(
    *,
    python_executable: str | Path,
    code_paths: Sequence[str | Path],
    runtime_site_packages: str | Path,
    model_path: str | Path,
    device: str,
    dimensions: int,
    timeout_seconds: float = 900.0,
) -> dict[str, Any]:
    """Load the local embedding model and execute both retrieval roles once.

    The smoke uses the same interpreter and import path as the local model
    service: the bundled Python, the bundled Local code first, then the model
    runtime's site-packages.  It never relies on a virtualenv ``bin/python3``,
    whose ``pyvenv.cfg`` would point at the machine that built the runtime.
    """

    interpreter = Path(python_executable)
    if not interpreter.is_file():
        raise ValueError("local embedding runtime has no Python executable")
    packages = Path(runtime_site_packages)
    if not packages.is_dir():
        raise ValueError(f"local embedding runtime site-packages is missing: {packages}")
    script = textwrap.dedent(
        """
        import json
        import sys
        from ledgermind_local.inference.sentence_transformer_vectorizer import SentenceTransformerVectorizer

        vectorizer = SentenceTransformerVectorizer(
            model_path=sys.argv[1],
            device=sys.argv[2],
            expected_dimension=int(sys.argv[3]),
        )
        query = vectorizer.encode(["LedgerMind query smoke"], role="query")
        passage = vectorizer.encode(["LedgerMind passage smoke"], role="passage")
        if len(query) != 1 or len(passage) != 1:
            raise RuntimeError("local embedding runtime returned an invalid batch")
        print(json.dumps({"status": "passed", "dimensions": len(query[0])}))
        vectorizer.close()
        """
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTHON") and key != "VIRTUAL_ENV"
    }
    environment["PYTHONPATH"] = os.pathsep.join(
        [*(str(Path(path)) for path in code_paths), str(packages)]
    )
    environment["PYTHONNOUSERSITE"] = "1"
    try:
        completed = subprocess.run(
            (
                str(interpreter),
                "-s",
                "-c",
                script,
                str(Path(model_path).expanduser()),
                device,
                str(dimensions),
            ),
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=environment,
        )
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
    except subprocess.CalledProcessError as exc:
        detail = [
            line for line in (exc.stderr or exc.stdout or "").strip().splitlines() if line
        ]
        suffix = f": {detail[-1][:300]}" if detail else ""
        raise ValueError(
            f"local embedding runtime inference smoke failed{suffix}"
        ) from exc
    except (
        OSError,
        subprocess.SubprocessError,
        json.JSONDecodeError,
        IndexError,
    ) as exc:
        raise ValueError("local embedding runtime inference smoke failed") from exc
    if payload != {"status": "passed", "dimensions": dimensions}:
        raise ValueError("local embedding runtime returned invalid smoke metadata")
    return {**payload, "device": device}


__all__ = [
    "run_embedding_smoke",
    "verify_local_runtime_inference",
    "verify_model_files",
]
