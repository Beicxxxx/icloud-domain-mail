"""Where the app-specific password comes from.

Order: ``password_command`` → ``password_env`` → ``ICLOUD_APP_PASSWORD`` →
the OS keyring (Windows Credential Manager, macOS Keychain, Secret Service).
The password is never logged and never returned by any tool.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import threading

from .config import APP_NAME, ConfigError, Settings

KEYRING_SERVICE = APP_NAME
COMMAND_TIMEOUT = 15

_cache: dict[str, str] = {}
_lock = threading.Lock()


def _keyring():
    try:
        import keyring  # noqa: PLC0415
    except ImportError as e:  # pragma: no cover - keyring is a dependency
        raise ConfigError("the `keyring` package is not installed") from e
    return keyring


def _run_command(command: str) -> str:
    if os.name == "nt":
        # Non-POSIX mode keeps backslashes in Windows paths but also keeps quotes.
        argv = [a[1:-1] if len(a) >= 2 and a[0] == a[-1] == '"' else a for a in shlex.split(command, posix=False)]
    else:
        argv = shlex.split(command)
    if not argv:
        raise ConfigError("password_command is empty")
    try:
        proc = subprocess.run(  # noqa: S603 - user-configured, no shell
            argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT, check=False
        )
    except FileNotFoundError as e:
        raise ConfigError(f"password_command not found: {argv[0]}") from e
    except subprocess.TimeoutExpired as e:
        raise ConfigError(f"password_command timed out after {COMMAND_TIMEOUT}s") from e
    if proc.returncode != 0:
        raise ConfigError(f"password_command exited with status {proc.returncode}")
    secret = proc.stdout.strip()
    if not secret:
        raise ConfigError("password_command printed nothing")
    return secret


def get_password(settings: Settings) -> str:
    key = f"{settings.login}|{settings.password_command}|{settings.password_env}"
    with _lock:
        if key in _cache:
            return _cache[key]
        secret: str | None = None
        if settings.password_command:
            secret = _run_command(settings.password_command)
        elif settings.password_env:
            secret = os.environ.get(settings.password_env)
            if not secret:
                raise ConfigError(f"environment variable {settings.password_env} is empty")
        elif os.environ.get("ICLOUD_APP_PASSWORD"):
            secret = os.environ["ICLOUD_APP_PASSWORD"]
        else:
            secret = _keyring().get_password(KEYRING_SERVICE, settings.login)
            if not secret:
                raise ConfigError(f"no password stored for {settings.login}; run `{APP_NAME} set-password`")
        secret = secret.strip()
        if any(c in secret for c in "\r\n\0"):
            raise ConfigError("the password contains a line break")
        _cache[key] = secret
        return secret


def get_github_token(settings: Settings) -> str | None:
    """The optional GitHub read token for attach_from_url, or None when none is configured."""
    if not (settings.github_token_command or settings.github_token_env):
        return None
    key = f"github|{settings.github_token_command}|{settings.github_token_env}"
    with _lock:
        if key in _cache:
            return _cache[key]
        if settings.github_token_command:
            token = _run_command(settings.github_token_command)
        else:
            token = os.environ.get(settings.github_token_env or "", "")
            if not token:
                raise ConfigError(f"environment variable {settings.github_token_env} is empty")
        token = token.strip()
        if not token or any(c in token for c in "\r\n\0 "):
            raise ConfigError("the GitHub token is empty or contains whitespace")
        _cache[key] = token
        return token


def store_password(login: str, secret: str) -> None:
    _keyring().set_password(KEYRING_SERVICE, login, secret.strip())


def forget_cached() -> None:
    with _lock:
        _cache.clear()
