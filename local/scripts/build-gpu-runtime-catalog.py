#!/usr/bin/env python3
"""Build the signed GPU runtime catalog (exact wheels with SHA-256 and size).

Release-time only.  For each device a fully pinned lock (``name==version`` per
line, e.g. produced by ``uv pip compile --python-version 3.12
--python-platform x86_64-manylinux_2_28 --index-strategy unsafe-best-match``)
is mapped to one exact wheel file per package:

* packages with a local version (``torch==2.13.0+cu130``) or that exist only
  on the PyTorch index (``triton-rocm``) come from ``--cuda-index`` or
  ``--rocm-index``, per device;
* everything else comes from PyPI's JSON API.

Every record carries the absolute URL, SHA-256 and byte size, so the installer
downloads exact files and installs them with ``pip --no-index --no-deps
--require-hashes``: no index is consulted on user machines.
"""

from __future__ import annotations

import argparse
import hashlib
import html.parser
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import Request, urlopen

from packaging.tags import Tag, compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

_USER_AGENT = "ledgermind-release"
PYTHON = (3, 12)
# The release floor is glibc 2.34; any older manylinux wheel also runs there.
PLATFORMS = [f"manylinux_2_{minor}_x86_64" for minor in range(34, 4, -1)] + [
    "manylinux2014_x86_64",
    "manylinux2010_x86_64",
    "manylinux1_x86_64",
    # Some PyTorch-index wheels (triton_rocm) carry the plain Linux tag.
    "linux_x86_64",
]


def _target_tags() -> list[Tag]:
    tags = list(
        cpython_tags(
            python_version=PYTHON, abis=["cp312", "abi3", "none"], platforms=PLATFORMS
        )
    )
    tags += list(
        compatible_tags(python_version=PYTHON, interpreter="cp312", platforms=PLATFORMS)
    )
    return tags


TAG_PRIORITY = {tag: index for index, tag in enumerate(_target_tags())}


def _open(url: str, *, accept: str | None = None) -> Any:
    headers = {"User-Agent": _USER_AGENT}
    if accept:
        headers["Accept"] = accept
    return urlopen(Request(url, headers=headers), timeout=120)


def _best(candidates: list[dict[str, Any]], name: str, version: str) -> dict[str, Any]:
    best: tuple[int, dict[str, Any]] | None = None
    for candidate in candidates:
        try:
            _name, _version, _build, tags = parse_wheel_filename(candidate["filename"])
        except ValueError:
            continue
        rank = min((TAG_PRIORITY[tag] for tag in tags if tag in TAG_PRIORITY), default=None)
        if rank is not None and (best is None or rank < best[0]):
            best = (rank, candidate)
    if best is None:
        raise SystemExit(f"no cp312 manylinux x86_64 wheel for {name}=={version}")
    return best[1]


def _pypi_wheel(name: str, version: str) -> dict[str, Any]:
    with _open(f"https://pypi.org/pypi/{name}/{version}/json") as response:
        payload = json.loads(response.read().decode("utf-8"))
    candidates = [
        {
            "filename": item["filename"],
            "url": item["url"],
            "sha256": item["digests"]["sha256"],
            "size": int(item["size"]),
        }
        for item in payload.get("urls", [])
        if item.get("packagetype") == "bdist_wheel" and not item.get("yanked")
    ]
    return _best(candidates, name, version)


class _Links(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)


def _index_wheel(index: str, name: str, version: str) -> dict[str, Any]:
    page = urljoin(index.rstrip("/") + "/", f"{canonicalize_name(name)}/")
    with _open(page) as response:
        parser = _Links()
        parser.feed(response.read().decode("utf-8"))
    candidates: list[dict[str, Any]] = []
    for href in parser.links:
        absolute = urljoin(page, href)
        url, _, fragment = absolute.partition("#")
        filename = unquote(Path(urlparse(url).path).name)
        if not filename.endswith(".whl"):
            continue
        try:
            _name, wheel_version, _build, _tags = parse_wheel_filename(filename)
        except ValueError:
            continue
        if str(wheel_version) != version:
            continue
        candidates.append(
            {
                "filename": filename,
                "url": url,
                "sha256": (
                    fragment.removeprefix("sha256=")
                    if fragment.startswith("sha256=")
                    else None
                ),
            }
        )
    chosen = _best(candidates, name, version)
    if chosen["sha256"] is None:
        # The index publishes no digest for this file: hash the exact bytes
        # once, at release time.  Users always verify against this value.
        print(f"hashing {chosen['filename']} (index has no digest)", file=sys.stderr)
        digest = hashlib.sha256()
        size = 0
        with _open(chosen["url"]) as response:
            for chunk in iter(lambda: response.read(1024 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
        chosen["sha256"] = digest.hexdigest()
        chosen["size"] = size
        return chosen
    request = Request(chosen["url"], method="HEAD", headers={"User-Agent": _USER_AGENT})
    with urlopen(request, timeout=120) as response:
        chosen["size"] = int(response.headers["Content-Length"])
    return chosen


def _lock(path: Path) -> list[tuple[str, str]]:
    pins: list[tuple[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name, separator, version = line.partition("==")
        if not separator:
            raise SystemExit(f"lock entry is not pinned: {line}")
        pins.append((name.strip(), version.strip()))
    return pins


def build_entry(
    *, device: str, lock: Path, torch_index: str, runtime_id: str
) -> dict[str, Any]:
    wheels: list[dict[str, Any]] = []
    packages: dict[str, str] = {}
    for name, version in _lock(lock):
        from_torch_index = "+" in version or name in {"triton-rocm", "pytorch-triton-rocm"}
        record = (
            _index_wheel(torch_index, name, version)
            if from_torch_index
            else _pypi_wheel(name, version)
        )
        wheels.append({"name": name, "version": version, **record})
        if name in {"torch", "transformers", "sentence-transformers"}:
            packages[name] = version
        print(f"{device}: {record['filename']} ({record['size']} bytes)", file=sys.stderr)
    if "torch" not in packages:
        raise SystemExit(f"{device} lock does not pin torch")
    return {
        "runtime_id": runtime_id,
        "device": device,
        "python_tag": "cp312",
        "platform_tag": "manylinux_2_28_x86_64",
        "torch_index": torch_index,
        "packages": packages,
        "wheels": wheels,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--runtime-id", default="torch-gpu")
    parser.add_argument("--cuda-lock", type=Path, required=True)
    parser.add_argument("--cuda-index", default="https://download.pytorch.org/whl/cu130")
    parser.add_argument("--rocm-lock", type=Path, required=True)
    parser.add_argument("--rocm-index", default="https://download.pytorch.org/whl/rocm7.2")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from ledgermind_local.installer.gpu_runtime import validate_runtime_entry

    runtimes = [
        build_entry(
            device="cuda", lock=args.cuda_lock, torch_index=args.cuda_index,
            runtime_id=args.runtime_id,
        ),
        build_entry(
            device="rocm", lock=args.rocm_lock, torch_index=args.rocm_index,
            runtime_id=args.runtime_id,
        ),
    ]
    for runtime in runtimes:
        validate_runtime_entry(runtime, device=runtime["device"])
    args.output.write_text(
        json.dumps({"schema_version": 1, "runtimes": runtimes}, indent=2) + "\n",
        encoding="utf-8",
    )
    summary = {
        runtime["device"]: {
            "wheels": len(runtime["wheels"]),
            "bytes": sum(wheel["size"] for wheel in runtime["wheels"]),
            "torch": runtime["packages"]["torch"],
        }
        for runtime in runtimes
    }
    print(json.dumps({"status": "generated", "output": str(args.output), **summary}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
