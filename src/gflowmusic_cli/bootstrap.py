"""One-time session bootstrap: read the Flow Music cookie from a signed-in Chrome over CDP.

The CLI never signs in and never handles passwords. It attaches to a Chrome that is already
serving a debug port, or starts the spare-account profile itself with ``agent-chrome`` and
closes only that process afterwards.

Chrome is started with ``--no-startup-window``: no tab at all, so the site is never loaded.
Loading flowmusic.app makes the page refresh its own token, and when that token has already
been rotated by the CLI the page signs the profile out (observed 2026-11-30). Reading the
cookie store needs no page.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from gflowmusic_cli.auth import (
    SITE_URL,
    Session,
    SessionStore,
    decode_session_cookie,
    session_from_payload,
)
from gflowmusic_cli.errors import (
    AuthExpiredError,
    AuthMissingError,
    BrowserError,
    ConfigurationError,
    GFlowMusicError,
)

_PROFILE = re.compile(r"^g([1-3])$")
_PORT_WAIT_S = 30.0


@dataclass
class BootstrapResult:
    session: Session
    launched_chrome: bool
    refreshed: bool
    source: str  # "browser" or "saved"


def profile_number(profile: str) -> int:
    match = _PROFILE.match(profile)
    if not match:
        raise ConfigurationError(f"Unknown profile {profile!r}; expected g1, g2 or g3.")
    return int(match.group(1))


def profile_dir(profile: str) -> Path:
    return Path.home() / ".local" / "share" / "agent-browser" / profile


def cdp_version(port: int) -> dict[str, Any] | None:
    """Return Chrome's ``/json/version`` document, or None when nothing listens on *port*."""
    try:
        response = httpx.get(f"http://127.0.0.1:{port}/json/version", timeout=2.0)
        data = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("webSocketDebuggerUrl") else None


def cdp_call(ws_url: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Send one CDP command on the browser websocket and return its result."""
    from websockets.sync.client import connect

    with connect(ws_url, max_size=None, open_timeout=10) as socket:
        socket.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            message = json.loads(socket.recv(timeout=15))
            if message.get("id") != 1:
                continue
            if "error" in message:
                raise BrowserError(f"CDP {method} failed: {message['error'].get('message', 'error')}")
            return message.get("result") or {}
    raise BrowserError(f"CDP {method} did not answer.")


def read_cookies(ws_url: str) -> list[dict[str, Any]]:
    """All cookies of the browser behind *ws_url* (its browser-level websocket)."""
    try:
        result = cdp_call(ws_url, "Storage.getCookies")
    except GFlowMusicError:
        raise
    except Exception as exc:  # websockets and OS errors
        raise BrowserError(f"Could not talk to Chrome over CDP: {type(exc).__name__}.") from exc
    cookies = result.get("cookies")
    return cookies if isinstance(cookies, list) else []


def _chrome_arguments(directory: Path, proc: Path = Path("/proc")) -> list[set[bytes]]:
    """The argument sets of every process started with ``--user-data-dir=<directory>``.

    Chrome rewrites its command line with spaces instead of NULs, so both are separators.
    """
    needle = f"--user-data-dir={directory}".encode()
    found = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            arguments = set((entry / "cmdline").read_bytes().replace(b"\0", b" ").split())
        except OSError:
            continue
        if needle in arguments:
            found.append(arguments)
    return found


def profile_is_running(directory: Path) -> bool:
    return bool(_chrome_arguments(directory))


def profile_serves_port(directory: Path, port: int) -> bool:
    """True when a Chrome of this profile was started with this debug port."""
    flag = f"--remote-debugging-port={port}".encode()
    return any(flag in arguments for arguments in _chrome_arguments(directory))


def _launch_chrome(number: int) -> subprocess.Popen[bytes]:
    launcher = shutil.which("agent-chrome")
    if launcher is None:
        raise ConfigurationError(
            "`agent-chrome` is not on PATH.",
            hint="Start the signed-in Chrome with --remote-debugging-port and pass --cdp-port.",
        )
    return subprocess.Popen(
        [launcher, str(number), "serve", "--no-startup-window"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _close_chrome(process: subprocess.Popen[bytes], ws_url: str | None) -> None:
    """Close the Chrome this module started: politely over its own websocket, then by signal.

    Only *ws_url* (pinned when our Chrome came up) and our own process are ever addressed,
    so whatever else listens on the port later is left alone.
    """
    if ws_url is not None and process.poll() is None:
        with contextlib.suppress(Exception):
            cdp_call(ws_url, "Browser.close")
    try:
        process.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()


def bootstrap(
    store: SessionStore,
    *,
    profile: str = "g1",
    cdp_port: int | None = None,
    switch_account: bool = False,
    validate: Callable[[Session], bool] | None = None,
    progress: Callable[[str], None] = lambda _message: None,
) -> BootstrapResult:
    """Save a working session, taken from the browser cookie or the file already saved.

    The newer of the two is tried first. One that is stale, or that *validate* says the API
    no longer accepts, is refreshed by the CLI itself; if its refresh token is dead the other
    one is tried. Only a human signing in can fix it when both are dead.
    """
    number = profile_number(profile)
    port = cdp_port or 9330 + number
    directory = profile_dir(profile)
    process: subprocess.Popen[bytes] | None = None
    ws_url: str | None = None

    try:
        version = cdp_version(port)
        if version is None:
            if cdp_port is not None:
                raise BrowserError(f"No Chrome debug port on 127.0.0.1:{port}.")
            if profile_is_running(directory):
                raise BrowserError(
                    f"Chrome profile {profile} is already running without a debug port.",
                    hint="Another session may be using it. Wait for it or close that window yourself, "
                    "then run `gflowmusic auth bootstrap` again.",
                )
            progress(f"starting Chrome profile {profile} without a window (debug port {port})")
            process = _launch_chrome(number)
            deadline = time.monotonic() + _PORT_WAIT_S
            while version is None:
                if process.poll() is not None or time.monotonic() > deadline:
                    raise BrowserError(f"Chrome did not open its debug port {port}.")
                time.sleep(0.5)
                version = cdp_version(port)
        else:
            progress(f"using the Chrome already serving debug port {port}")
        if cdp_port is None and not profile_serves_port(directory, port):
            # Something answers on the port, but it is not this profile's Chrome.
            raise BrowserError(
                f"Port {port} is not served by Chrome profile {profile}.",
                hint="Free the port, or pass --cdp-port if you mean to read that browser.",
            )
        ws_url = version["webSocketDebuggerUrl"]
        payload = decode_session_cookie(read_cookies(ws_url))
    finally:
        if process is not None:
            _close_chrome(process, ws_url)

    sign_in_hint = (
        f"Sign in by hand: `agent-chrome {number} login {SITE_URL}/`, close that window, "
        "then run `gflowmusic auth bootstrap` again."
    )
    browser = session_from_payload(payload) if payload is not None else None
    with store.locked():
        saved = store.load()
        if browser is not None and saved is not None and saved.user_id and browser.user_id:
            if saved.user_id != browser.user_id and not switch_account:
                raise ConfigurationError(
                    "The browser is signed in to a different account than the saved session.",
                    hint="Pass --switch-account if you really mean to replace the saved account.",
                )
            if saved.user_id != browser.user_id:
                saved = None
        candidates = [("browser", browser), ("saved", saved)]
        candidates = [(source, session) for source, session in candidates if session is not None]
        if not candidates:
            raise AuthMissingError(
                f"Chrome profile {profile} has no Flow Music session cookie.", hint=sign_in_hint
            )
        candidates.sort(key=lambda item: item[1].expires_at, reverse=True)
        for source, session in candidates:
            usable = session.is_fresh()
            if usable and validate is not None and not validate(session):
                progress(f"Flow Music no longer accepts the {source} token")
                usable = False
            refreshed = False
            if not usable:
                progress(f"refreshing the {source} session")
                try:
                    session = store.refresh_session(session)
                except AuthExpiredError:
                    progress(f"the {source} session was rejected")
                    continue
                refreshed = True
            store.save(session)
            return BootstrapResult(
                session=session, launched_chrome=process is not None, refreshed=refreshed, source=source
            )
    raise AuthExpiredError(
        "Flow Music rejected the session in the browser"
        + (" and the saved one." if len(candidates) > 1 else "."),
        hint=sign_in_hint,
    )
