"""Configuration: one TOML file, with a few environment-variable overrides.

The file never holds the app-specific password itself; see ``secrets.py``.
"""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, field
from email.headerregistry import Address
from email.utils import parseaddr
from pathlib import Path

APP_NAME = "icloud-domain-mail"

ICLOUD_IMAP_HOST = "imap.mail.me.com"
ICLOUD_SMTP_HOST = "smtp.mail.me.com"


class ConfigError(ValueError):
    """The configuration is missing, malformed or unsafe."""


def default_config_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP_NAME


def default_config_path() -> Path:
    env = os.environ.get("ICLOUD_DOMAIN_MAIL_CONFIG")
    return Path(env).expanduser() if env else default_config_dir() / "config.toml"


@dataclass(frozen=True)
class Sender:
    """One address the account may send as, with an optional display name."""

    name: str
    address: str

    @classmethod
    def parse(cls, text: str) -> Sender:
        if any(c in text for c in "\r\n\0"):
            raise ConfigError(f"sender {text!r} contains a line break")
        name, addr = parseaddr(text)
        addr = addr.strip()
        if "@" not in addr or not addr.isascii() or " " in addr:
            raise ConfigError(f"sender {text!r} is not a valid ASCII email address")
        return cls(name=name.strip(), address=addr)

    def header_value(self) -> str:
        local, _, domain = self.address.partition("@")
        return str(Address(display_name=self.name, username=local, domain=domain))

    def __str__(self) -> str:
        return self.header_value()


@dataclass(frozen=True)
class SendPolicy:
    enabled: bool = False
    allow_recipients: tuple[str, ...] = ()
    max_per_day: int = 20


@dataclass(frozen=True)
class Settings:
    login: str
    senders: tuple[Sender, ...]
    password_command: str | None = None
    password_env: str | None = None
    attachment_roots: tuple[Path, ...] = ()
    download_dir: Path | None = None
    send: SendPolicy = field(default_factory=SendPolicy)
    imap_host: str = ICLOUD_IMAP_HOST
    imap_port: int = 993
    smtp_host: str = ICLOUD_SMTP_HOST
    smtp_port: int = 587
    save_sent_copy: bool = True
    state_dir: Path = field(default_factory=default_config_dir)
    timeout: float = 30.0
    ca_file: Path | None = None  # only for testing against a private server
    fetch_urls: bool = True  # attach_from_url: download public https files
    github_token_command: str | None = None  # read token for private GitHub files (attach_from_url)
    github_token_env: str | None = None
    schedule_max_late_minutes: int = 180  # a scheduled send later than this (server was down) is held, not sent
    send_rules: bool = False  # [send_rules] enabled: enforce send_rules.py (window, holidays, :00/:30, attachments)

    @property
    def default_sender(self) -> Sender:
        return self.senders[0]

    def sender_for(self, address: str | None) -> Sender:
        """Return the configured sender for ``address``; refuse anything else."""
        if not address:
            return self.default_sender
        wanted = parseaddr(address)[1].strip().lower()
        for s in self.senders:
            if s.address.lower() == wanted:
                return s
        allowed = ", ".join(s.address for s in self.senders)
        raise ValueError(f"{address!r} is not a configured sender; allowed: {allowed}")

    def own_addresses(self) -> set[str]:
        return {self.login.lower(), *(s.address.lower() for s in self.senders)}


def _as_str_list(value: object, key: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    raise ConfigError(f"{key} must be a string or a list of strings")


def _paths(values: list[str]) -> tuple[Path, ...]:
    return tuple(Path(os.path.expandvars(v)).expanduser() for v in values)


def load_settings(path: Path | None = None) -> Settings:
    """Load settings from ``path`` (or the default location) and the environment.

    Environment variables win over the file so that an MCP host's ``env``
    block can configure everything without a file:
    ``ICLOUD_LOGIN``, ``ICLOUD_FROM`` (default sender), ``ICLOUD_ATTACHMENT_ROOTS``
    (separated by ``os.pathsep``), ``ICLOUD_DOWNLOAD_DIR``.
    """
    cfg_path = path or default_config_path()
    data: dict = {}
    if cfg_path.exists():
        try:
            data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{cfg_path}: {e}") from e
    elif path is not None:
        raise ConfigError(f"config file not found: {cfg_path}")

    if "password" in data:
        raise ConfigError(
            "do not put the password in the config file; run "
            f"`{APP_NAME} set-password` or use password_command / password_env"
        )

    login = os.environ.get("ICLOUD_LOGIN") or data.get("login")
    if not login or "@" not in login:
        raise ConfigError("set `login` (your @icloud.com address) in the config file or ICLOUD_LOGIN")

    sender_texts = _as_str_list(data.get("senders"), "senders")
    if os.environ.get("ICLOUD_FROM"):
        env_from = os.environ["ICLOUD_FROM"]
        sender_texts = [env_from, *[s for s in sender_texts if s != env_from]]
    senders = tuple(Sender.parse(s) for s in sender_texts) or (Sender.parse(login),)

    att = data.get("attachments", {})
    roots = _as_str_list(att.get("roots"), "attachments.roots")
    if os.environ.get("ICLOUD_ATTACHMENT_ROOTS"):
        roots = os.environ["ICLOUD_ATTACHMENT_ROOTS"].split(os.pathsep)
    download = os.environ.get("ICLOUD_DOWNLOAD_DIR") or att.get("download_dir")
    fetch_urls = att.get("fetch_urls", True)
    if os.environ.get("ICLOUD_FETCH_URLS") is not None:
        fetch_urls = os.environ["ICLOUD_FETCH_URLS"].strip().lower() in {"1", "true", "yes"}
    if not isinstance(fetch_urls, bool):
        raise ConfigError("attachments.fetch_urls must be true or false")
    gh_cmd = att.get("github_token_command")
    gh_env = os.environ.get("ICLOUD_GITHUB_TOKEN_ENV") or att.get("github_token_env")

    send = data.get("send", {})
    allow = tuple(
        a.strip().lower() for a in _as_str_list(send.get("allow_recipients"), "send.allow_recipients") if a.strip()
    )
    max_per_day = send.get("max_per_day", 20)
    if not isinstance(max_per_day, int) or max_per_day < 0:
        raise ConfigError("send.max_per_day must be a non-negative integer")
    enabled = send.get("enabled", False)
    if os.environ.get("ICLOUD_ENABLE_SEND") is not None:
        enabled = os.environ["ICLOUD_ENABLE_SEND"].strip().lower() in {"1", "true", "yes"}
    if not isinstance(enabled, bool):
        raise ConfigError("send.enabled must be true or false")

    server = data.get("server", {})
    state_dir = data.get("state_dir")

    rules = data.get("send_rules", {})
    rules_on = rules.get("enabled", False)
    if os.environ.get("ICLOUD_SEND_RULES") is not None:
        rules_on = os.environ["ICLOUD_SEND_RULES"].strip().lower() in {"1", "true", "yes", "on"}
    if not isinstance(rules_on, bool):
        raise ConfigError("send_rules.enabled must be true or false")

    schedule = data.get("schedule", {})
    max_late = schedule.get("max_late_minutes", 180)
    if os.environ.get("ICLOUD_SCHEDULE_MAX_LATE_MINUTES"):
        try:
            max_late = int(os.environ["ICLOUD_SCHEDULE_MAX_LATE_MINUTES"])
        except ValueError as e:
            raise ConfigError("ICLOUD_SCHEDULE_MAX_LATE_MINUTES must be a whole number") from e
    if not isinstance(max_late, int) or isinstance(max_late, bool) or max_late < 1:
        raise ConfigError("schedule.max_late_minutes must be a whole number of minutes, at least 1")

    return Settings(
        login=login.strip(),
        senders=senders,
        password_command=data.get("password_command"),
        password_env=data.get("password_env"),
        attachment_roots=_paths([r for r in roots if r.strip()]),
        download_dir=_paths([download])[0] if download else None,
        send=SendPolicy(enabled=enabled, allow_recipients=allow, max_per_day=max_per_day),
        imap_host=server.get("imap_host", ICLOUD_IMAP_HOST),
        imap_port=int(server.get("imap_port", 993)),
        smtp_host=server.get("smtp_host", ICLOUD_SMTP_HOST),
        smtp_port=int(server.get("smtp_port", 587)),
        save_sent_copy=bool(server.get("save_sent_copy", True)),
        state_dir=_paths([state_dir])[0] if state_dir else default_config_dir(),
        timeout=float(server.get("timeout", 30)),
        ca_file=_paths([server["ca_file"]])[0] if server.get("ca_file") else None,
        fetch_urls=fetch_urls,
        github_token_command=str(gh_cmd) if gh_cmd else None,
        github_token_env=str(gh_env) if gh_env else None,
        schedule_max_late_minutes=max_late,
        send_rules=rules_on,
    )
