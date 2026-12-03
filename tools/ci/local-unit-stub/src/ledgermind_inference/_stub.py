"""Shared placeholders for the CI-only inference import stub.

Nothing in this package performs inference.  These helpers exist solely to let
platform-path unit tests import `ledgermind_local` on Windows without the binary
inference wheel.
"""

from __future__ import annotations

from typing import Any


class Stub:
    """Placeholder for an inference class; ignores all constructor arguments."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._stub_args = args
        self._stub_kwargs = kwargs
        for key, value in kwargs.items():
            setattr(self, key, value)

    def model_dump(self) -> dict[str, Any]:
        """Placeholder for the pydantic-style serialisation used by Local."""
        return dict(self._stub_kwargs)


class StubError(Exception):
    """Placeholder exception base; never raised by this stub itself."""


def stub_callable(*args: Any, **kwargs: Any) -> None:
    """Placeholder for an inference function; performs no work."""


class StubContext:
    """Placeholder context manager (provider telemetry / cancellation hooks)."""

    # Self would require Python 3.11; this stub supports the product's 3.10 floor.
    def __enter__(self) -> StubContext:  # noqa: PYI034
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False
