"""Offline-friendly, atomic, resumable artifact downloads."""

from __future__ import annotations

import http.client
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from .errors import DownloadError
from .installer_types import DownloadedArtifact
from .verify import sha256_file

_CHUNK_BYTES = 1024 * 1024
_DEFAULT_ATTEMPTS = 6
_USER_AGENT = "ledgermind-installer"
# Transient transport failures worth retrying.  Anything else (HTTP 404/403,
# checksum mismatch) is a hard error: retrying cannot change the outcome.
_RETRYABLE_HTTP = {408, 425, 429, 500, 502, 503, 504}


def _source_path(url: str) -> Path | None:
    if url.startswith("file://"):
        from urllib.parse import unquote, urlparse

        return Path(unquote(urlparse(url).path)).expanduser()
    candidate = Path(url).expanduser()
    return candidate if candidate.exists() else None


def _partial_path(target: Path) -> Path:
    # A stable name lets an interrupted multi-GB transfer resume on the next
    # attempt (or the next installer run) instead of starting from zero.
    return target.with_name(f".{target.name}.part")


def _verified_cache_hit(
    target: Path, expected_size: int | None, expected_sha256: str | None
) -> bool:
    return (
        target.is_file()
        and expected_size is not None
        and expected_sha256 is not None
        and target.stat().st_size == expected_size
        and sha256_file(target).lower() == expected_sha256.lower()
    )


def _copy_local(
    source: Path,
    partial: Path,
    progress: Callable[[int, int | None], None] | None,
    total: int | None,
) -> None:
    transferred = 0
    if progress is not None:
        progress(0, total)
    with source.open("rb") as source_handle, partial.open("wb") as handle:
        while chunk := source_handle.read(_CHUNK_BYTES):
            handle.write(chunk)
            transferred += len(chunk)
            if progress is not None:
                progress(transferred, total)
        handle.flush()
        os.fsync(handle.fileno())


def _fetch_http(
    url: str,
    partial: Path,
    progress: Callable[[int, int | None], None] | None,
    expected_size: int | None,
) -> None:
    offset = partial.stat().st_size if partial.is_file() else 0
    if expected_size is not None and offset > expected_size:
        partial.unlink()
        offset = 0
    headers = {"User-Agent": _USER_AGENT}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=60) as response:
        status = getattr(response, "status", 200)
        if offset and status != 206:
            # The server ignored the range request; restart from scratch.
            offset = 0
        raw_length = response.headers.get("content-length")
        response_size = int(raw_length) + offset if raw_length else None
        total = expected_size if expected_size is not None else response_size
        transferred = offset
        if progress is not None:
            progress(transferred, total)
        with partial.open("ab" if offset else "wb") as handle:
            while chunk := response.read(_CHUNK_BYTES):
                handle.write(chunk)
                transferred += len(chunk)
                if progress is not None:
                    progress(transferred, total)
            handle.flush()
            os.fsync(handle.fileno())
    if expected_size is not None and partial.stat().st_size < expected_size:
        raise http.client.IncompleteRead(b"", expected_size - partial.stat().st_size)


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _RETRYABLE_HTTP
    # Disk errors (ENOSPC, EACCES) are plain OSError and are not retried.
    return isinstance(
        exc,
        (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            ConnectionError,
        ),
    )


def download_artifact(
    url: str,
    destination: str | Path,
    *,
    expected_size: int | None = None,
    expected_sha256: str | None = None,
    progress: Callable[[int, int | None], None] | None = None,
    attempts: int = _DEFAULT_ATTEMPTS,
    retry_delay_seconds: float = 2.0,
) -> DownloadedArtifact:
    """Download ``url`` into ``destination`` and verify size and SHA-256.

    HTTP transfers are retried with exponential backoff and resumed with a
    ``Range`` request from the partial file, so a dropped connection on a
    multi-gigabyte model or wheel does not restart the whole transfer.
    """

    target = Path(destination).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    if _verified_cache_hit(target, expected_size, expected_sha256):
        if progress is not None:
            progress(int(expected_size or 0), expected_size)
        return DownloadedArtifact(
            path=target, size=int(expected_size or 0), sha256=str(expected_sha256).lower()
        )
    partial = _partial_path(target)
    source = _source_path(url)
    last_error: BaseException | None = None
    for attempt in range(max(1, int(attempts))):
        try:
            if source is not None:
                _copy_local(source, partial, progress, expected_size)
            else:
                _fetch_http(url, partial, progress, expected_size)
            last_error = None
            break
        except urllib.error.HTTPError as exc:
            # 416: the partial file already holds every byte of the artifact.
            if (
                exc.code == 416
                and expected_size is not None
                and partial.is_file()
                and partial.stat().st_size == expected_size
            ):
                last_error = None
                break
            last_error = exc
            if not _retryable(exc):
                break
            time.sleep(min(30.0, retry_delay_seconds * (2**attempt)))
        except (OSError, ValueError, TimeoutError, http.client.HTTPException) as exc:
            last_error = exc
            if source is not None or not _retryable(exc):
                break
            time.sleep(min(30.0, retry_delay_seconds * (2**attempt)))
    try:
        if last_error is not None:
            raise DownloadError(f"failed to download artifact: {url}") from last_error
        size = partial.stat().st_size
        if expected_size is not None and size != expected_size:
            raise DownloadError("downloaded artifact size does not match manifest")
        digest = sha256_file(partial)
        if expected_sha256 is not None and digest.lower() != expected_sha256.lower():
            raise DownloadError("downloaded artifact SHA-256 does not match manifest")
        partial.replace(target)
        return DownloadedArtifact(path=target, size=size, sha256=digest)
    except DownloadError:
        # Keep a partial HTTP transfer for the next run only when it is a
        # clean prefix; a full-size file with a bad digest is discarded.
        if partial.is_file() and (
            last_error is None
            or source is not None
            or (expected_size is not None and partial.stat().st_size >= expected_size)
        ):
            partial.unlink(missing_ok=True)
        raise
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise DownloadError(f"failed to download artifact: {url}") from exc


__all__ = ["download_artifact"]
