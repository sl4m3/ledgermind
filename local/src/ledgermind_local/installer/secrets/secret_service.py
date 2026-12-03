"""Best-effort OS secret store using Secret Service (Linux) or Keychain (macOS)."""

from __future__ import annotations

import os
import shutil
import subprocess

from ...platform import IS_MACOS


class SecretServiceStore:
    def __init__(self, *, application: str = "ledgermind") -> None:
        self.application = application

    def _macos_security(self) -> bool:
        return IS_MACOS and shutil.which("security") is not None

    def available(self) -> bool:
        if self._macos_security():
            return True
        return bool(
            os.environ.get("DBUS_SESSION_BUS_ADDRESS") and shutil.which("secret-tool")
        )

    def get(self, key: str) -> str | None:
        if not self.available():
            return None
        cmd = (
            [
                "security",
                "find-generic-password",
                "-s",
                self.application,
                "-a",
                key,
                "-w",
            ]
            if self._macos_security()
            else ["secret-tool", "lookup", "application", self.application, "key", key]
        )
        try:
            result = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout.strip() or None if result.returncode == 0 else None

    def put(self, key: str, value: str) -> None:
        if not self.available():
            raise RuntimeError("Secret Service is unavailable")
        if self._macos_security():
            subprocess.run(
                [
                    "security",
                    "add-generic-password",
                    "-U",
                    "-s",
                    self.application,
                    "-a",
                    key,
                    "-w",
                    value,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
            return
        subprocess.run(
            [
                "secret-tool",
                "store",
                "--label",
                f"LedgerMind {key}",
                "application",
                self.application,
                "key",
                key,
            ],
            input=value,
            text=True,
            check=True,
            timeout=5,
        )

    def delete(self, key: str) -> bool:
        if not self.available():
            return False
        cmd = (
            [
                "security",
                "delete-generic-password",
                "-s",
                self.application,
                "-a",
                key,
            ]
            if self._macos_security()
            else ["secret-tool", "clear", "application", self.application, "key", key]
        )
        result = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            timeout=5,
        )
        return result.returncode == 0


__all__ = ["SecretServiceStore"]
