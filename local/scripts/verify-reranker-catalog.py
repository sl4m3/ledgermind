#!/usr/bin/env python3
"""Generate or verify the signed local GPU reranker catalog.

``generate`` reads the pinned Hugging Face revision directly (the public tree
API, no credentials): Git-LFS files carry their SHA-256 and size in the API,
small regular files are downloaded and hashed.  Nothing is typed by hand and no
local/cloud model copy is trusted.

``check`` validates a catalog with the installer's own rules (GPU-only devices,
canonical ``https://huggingface.co/<repo>/resolve/<revision>/<file>`` URLs,
size + SHA-256 for every file, no ``.cache/**``, no runtime archives) and, with
``--remote``, re-verifies every record against Hugging Face.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ledgermind_local.installer.reranker.catalog import (
    canonical_file_url,
    validate_catalog_entry,
)

DEFAULT_REPO = "Qwen/Qwen3-Reranker-0.6B"
DEFAULT_REVISION = "e61197ed45024b0ed8a2d74b80b4d909f1255473"
DEFAULT_ID = "qwen3-reranker-0.6b"
DEFAULT_RUNTIME_ID = "torch-gpu"
_CHUNK = 1024 * 1024
_USER_AGENT = "ledgermind-release"


def _get(url: str) -> Any:
    request = Request(url, headers={"User-Agent": _USER_AGENT})
    return urlopen(request, timeout=120)


def _tree(repo: str, revision: str) -> list[dict[str, Any]]:
    url = (
        f"https://huggingface.co/api/models/{repo}/tree/{revision}"
        "?recursive=true&expand=false"
    )
    with _get(url) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return [item for item in payload if isinstance(item, dict) and item.get("type") == "file"]


def _download_digest(url: str) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with _get(url) as response:
        for chunk in iter(lambda: response.read(_CHUNK), b""):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def generate(args: argparse.Namespace) -> int:
    files: list[dict[str, Any]] = []
    for item in sorted(_tree(args.repo, args.revision), key=lambda value: value["path"]):
        name = str(item["path"])
        if name.startswith(".cache/"):
            continue
        url = canonical_file_url(args.repo, args.revision, quote(name))
        lfs = item.get("lfs") if isinstance(item.get("lfs"), dict) else None
        if lfs and isinstance(lfs.get("oid"), str) and isinstance(lfs.get("size"), int):
            size, sha256 = int(lfs["size"]), str(lfs["oid"]).lower()
        else:
            size, sha256 = _download_digest(url)
            if isinstance(item.get("size"), int) and item["size"] != size:
                raise SystemExit(f"size mismatch while hashing {name}")
        files.append(
            {
                "name": f"snapshots/{args.revision}/{name}",
                "url": url,
                "size": size,
                "sha256": sha256,
            }
        )
    entry = {
        "id": args.id,
        "upstream_model": args.repo,
        "upstream_revision": args.revision,
        "license": "Apache-2.0",
        "devices": ["cuda", "rocm"],
        "runtime_id": args.runtime_id,
        "snapshot_path": f"snapshots/{args.revision}",
        "files": files,
    }
    validate_catalog_entry(entry)
    payload = {"schema_version": 1, "models": [entry]}
    output = Path(args.output)
    output.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    total = sum(record["size"] for record in files)
    print(
        json.dumps(
            {"status": "generated", "files": len(files), "bytes": total, "output": str(output)}
        )
    )
    return 0


def check(args: argparse.Namespace) -> int:
    payload = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        raise SystemExit("invalid reranker catalog")
    if payload.get("_release_template"):
        raise SystemExit("reranker catalog is still a release template")
    problems: list[str] = []
    for raw in payload["models"]:
        entry = validate_catalog_entry(raw)
        if args.expected_files is not None and len(entry["files"]) != args.expected_files:
            problems.append(
                f"{entry['id']}: {len(entry['files'])} files, expected {args.expected_files}"
            )
        if args.expected_revision and entry["upstream_revision"] != args.expected_revision:
            problems.append(f"{entry['id']}: revision differs from {args.expected_revision}")
        if args.runtime_catalog:
            runtimes = json.loads(Path(args.runtime_catalog).read_text(encoding="utf-8"))
            ids = {
                (item.get("runtime_id"), item.get("device"))
                for item in runtimes.get("runtimes", [])
            }
            for device in entry["devices"]:
                if (entry["runtime_id"], device) not in ids:
                    problems.append(
                        f"{entry['id']}: no {device} GPU runtime named {entry['runtime_id']}"
                    )
        if args.remote:
            remote = {
                str(item["path"]): item
                for item in _tree(entry["upstream_model"], entry["upstream_revision"])
            }
            prefix = f"{entry['snapshot_path']}/"
            for record in entry["files"]:
                name = record["name"][len(prefix) :]
                item = remote.get(name)
                if item is None:
                    problems.append(f"{name}: not present upstream")
                    continue
                lfs = item.get("lfs") if isinstance(item.get("lfs"), dict) else None
                if lfs:
                    size, sha256 = int(lfs["size"]), str(lfs["oid"]).lower()
                else:
                    size, sha256 = _download_digest(record["url"])
                if size != record["size"] or sha256 != record["sha256"]:
                    problems.append(f"{name}: size/SHA-256 differ from upstream")
    if problems:
        print(json.dumps({"status": "failed", "problems": problems}, indent=2))
        return 1
    print(json.dumps({"status": "passed", "catalog": str(args.catalog)}))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    gen = commands.add_parser("generate", help="build the catalog from Hugging Face")
    gen.add_argument("--output", required=True)
    gen.add_argument("--repo", default=DEFAULT_REPO)
    gen.add_argument("--revision", default=DEFAULT_REVISION)
    gen.add_argument("--id", default=DEFAULT_ID)
    gen.add_argument("--runtime-id", default=DEFAULT_RUNTIME_ID)
    gen.set_defaults(func=generate)
    chk = commands.add_parser("check", help="validate (and optionally re-verify) a catalog")
    chk.add_argument("--catalog", required=True)
    chk.add_argument("--expected-files", type=int, default=None)
    chk.add_argument("--expected-revision", default=None)
    chk.add_argument("--runtime-catalog", default=None)
    chk.add_argument("--remote", action="store_true")
    chk.set_defaults(func=check)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
