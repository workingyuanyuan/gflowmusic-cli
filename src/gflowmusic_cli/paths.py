"""Where gflowmusic keeps its files, and how it writes the private ones.

``GFLOWMUSIC_HOME`` puts everything under one directory (tests, sandboxes). Otherwise the
session lives in the XDG config dir and the run journals in the XDG state dir.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
from pathlib import Path
from typing import Any


def _home_override() -> Path | None:
    value = os.environ.get("GFLOWMUSIC_HOME")
    return Path(value).expanduser() if value else None


def config_dir() -> Path:
    home = _home_override()
    if home is not None:
        return home / "config"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "gflowmusic"


def state_dir() -> Path:
    home = _home_override()
    if home is not None:
        return home / "state"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "gflowmusic"


def ensure_private_dir(path: Path) -> Path:
    """Create *path* (and parents) and make it owner-only."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
    return path


def _fsync_dir(path: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_private_json(path: Path, payload: Any, *, exclusive: bool = False) -> None:
    """Write *payload* to *path* atomically with mode 0600.

    The data goes to a 0600 temporary file in the same directory, is fsynced, and then
    replaces *path*, so a reader never sees a half-written file and a crash leaves the old
    one. With ``exclusive`` the call fails with :class:`FileExistsError` when *path* already
    exists (used to reserve a run id).
    """
    ensure_private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        if exclusive:
            # link() fails if the target exists, which makes the reservation atomic.
            os.link(tmp, path)
            os.unlink(tmp)
        else:
            os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _fsync_dir(path.parent)


def read_json(path: Path) -> Any | None:
    """Return the parsed JSON at *path*, or None when the file does not exist."""
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return None
