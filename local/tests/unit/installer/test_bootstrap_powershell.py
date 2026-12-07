from __future__ import annotations

from pathlib import Path

BOOTSTRAP_PS1 = Path(__file__).resolve().parents[3] / "install.ps1"
PLATFORM_SUPPORT_URL = (
    "https://github.com/sl4m3/ledgermind/blob/main/local/docs/platform-support.md"
)


def test_windows_bootstrap_stops_before_any_download_with_exit_code_3() -> None:
    # PowerShell is not available in the test environment, so the early exit is
    # checked by position: it must come before the first download.
    script = BOOTSTRAP_PS1.read_text(encoding="utf-8")

    early_exit = script.index("exit 3")

    assert early_exit < script.index("Invoke-WebRequest")
    before_download = script[:early_exit]
    assert "not published for Windows" in before_download
    assert "Linux x86_64 only" in before_download
    assert PLATFORM_SUPPORT_URL in before_download
