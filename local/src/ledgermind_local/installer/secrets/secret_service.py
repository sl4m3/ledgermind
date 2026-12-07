"""Best-effort OS secret store using Secret Service (Linux) or Keychain (macOS)."""

from __future__ import annotations

import os
import shutil
import subprocess

from ...platform import IS_MACOS

# Characters that cannot be carried inside a double-quoted `security -i` argument.
_KEYCHAIN_UNSAFE_CHARACTERS = frozenset('"\\\r\n\x00')


def _keychain_argument(value: str, label: str) -> str:
    """Quote *value* for a `security -i` command line without echoing it."""

    if any(char in _KEYCHAIN_UNSAFE_CHARACTERS for char in value):
        raise ValueError(
            f"{label} contains a double quote, backslash, line break, or NUL, "
            "which the macOS Keychain command line cannot carry"
        )
    return f'"{value}"'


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
            # The secret is sent on stdin to `security -i`, not as an argument,
            # so it never appears in the process list.
            command = " ".join(
                (
                    "add-generic-password",
                    "-U",
                    "-s",
                    _keychain_argument(self.application, "service name"),
                    "-a",
                    _keychain_argument(key, "account name"),
                    "-w",
                    _keychain_argument(value, "secret"),
                )
            )
            completed = subprocess.run(
                ["security", "-i"],
                input=f"{command}\n",
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=5,
            )
            if completed.returncode != 0:
                raise RuntimeError(
                    "macOS Keychain did not store the secret "
                    f"(security exited with status {completed.returncode})"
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
