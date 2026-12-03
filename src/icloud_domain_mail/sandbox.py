"""Keep local file access inside the folders the user configured."""

from __future__ import annotations

import os
import re
from pathlib import Path

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # iCloud rejects messages over ~20 MB


class SandboxError(PermissionError):
    pass


def _norm(p: Path) -> str:
    return os.path.normcase(os.path.realpath(p))


def _inside(path: Path, root: Path) -> bool:
    p, r = _norm(path), _norm(root)
    try:
        return os.path.commonpath([p, r]) == r
    except ValueError:  # different drives on Windows
        return False


def resolve_attachment(path: str, roots: tuple[Path, ...]) -> Path:
    """Return the real path of an attachment if it lies inside an allowed root."""
    if not roots:
        raise SandboxError("attachments from local files are disabled; set [attachments] roots in the config")
    candidate = Path(os.path.expandvars(path)).expanduser()
    if not candidate.is_absolute():
        candidate = roots[0] / candidate
    real = Path(os.path.realpath(candidate))
    if not any(_inside(real, r) for r in roots):
        allowed = "; ".join(str(r) for r in roots)
        raise SandboxError(f"{path!r} is outside the allowed attachment folders ({allowed})")
    if not real.is_file():
        raise FileNotFoundError(f"attachment not found: {path}")
    return real


_UNSAFE = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_filename(name: str | None, fallback: str = "attachment") -> str:
    """Reduce an attacker-controlled filename to a harmless bare name."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = _UNSAFE.sub("_", base).strip(" .")
    if not base or base.split(".")[0].upper() in _RESERVED:
        base = f"{fallback}_{base}" if base else fallback
    return base[:180]


def download_target(download_dir: Path | None, filename: str) -> Path:
    if download_dir is None:
        raise SandboxError("saving attachments is disabled; set [attachments] download_dir")
    download_dir.mkdir(parents=True, exist_ok=True)
    name = safe_filename(filename)
    target = download_dir / name
    stem, suffix = os.path.splitext(name)
    n = 1
    while target.exists():
        target = download_dir / f"{stem} ({n}){suffix}"
        n += 1
    if not _inside(target, download_dir):  # belt and braces
        raise SandboxError("refusing to write outside the download folder")
    return target
