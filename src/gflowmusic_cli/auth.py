"""The Supabase session: storage, refresh with rotation, and the public anon key.

Tokens never leave this module except as the bearer value handed to the HTTP client.
Nothing here prints or logs them.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import fcntl
import json
import re
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

from gflowmusic_cli import USER_AGENT
from gflowmusic_cli.errors import (
    AuthExpiredError,
    AuthMissingError,
    ForbiddenError,
    NetworkError,
    RateLimitError,
    WireFormatError,
)
from gflowmusic_cli.paths import config_dir, ensure_private_dir, read_json, write_private_json

SITE_URL = "https://www.flowmusic.app"
SUPABASE_URL = "https://sb.flowmusic.app"
#: Refresh when the access token has less than this many seconds left.
REFRESH_MARGIN = 120

_COOKIE_NAME = re.compile(r"^sb-sb-auth-token(?:\.(\d+))?$")
_ANON_JWT = re.compile(r"eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9\.[\w-]+\.[\w-]+")
_SCRIPT_SRC = re.compile(r"""["'](/_next/static/[^"']+\.js)["']""")
_MAX_BUNDLES = 12


@dataclass
class Session:
    access_token: str
    refresh_token: str
    expires_at: int
    user_id: str | None = None
    email: str | None = None

    def seconds_left(self, now: float | None = None) -> int:
        return int(self.expires_at - (time.time() if now is None else now))

    def is_fresh(self, now: float | None = None) -> bool:
        return self.seconds_left(now) > REFRESH_MARGIN


def _b64url_json(text: str) -> Any:
    padded = text + "=" * (-len(text) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def session_from_payload(payload: dict[str, Any], *, now: float | None = None) -> Session:
    """Build a :class:`Session` from a Supabase token response or decoded browser cookie.

    Only the fields the CLI needs are kept: Google's ``provider_token`` and
    ``provider_refresh_token`` are deliberately dropped.
    """
    try:
        access = payload["access_token"]
        refresh = payload["refresh_token"]
    except (KeyError, TypeError) as exc:
        raise WireFormatError("The session has no access_token/refresh_token.") from exc
    if not isinstance(access, str) or not isinstance(refresh, str) or not access or not refresh:
        raise WireFormatError("The session tokens are empty or not text.")
    expires_at = payload.get("expires_at")
    if not isinstance(expires_at, int | float):
        expires_in = payload.get("expires_in")
        base = time.time() if now is None else now
        expires_at = base + (expires_in if isinstance(expires_in, int | float) else 0)
    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    return Session(
        access_token=access,
        refresh_token=refresh,
        expires_at=int(expires_at),
        user_id=user.get("id"),
        email=user.get("email"),
    )


def decode_session_cookie(cookies: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Decode the ``sb-sb-auth-token[.N]`` cookie chunks into the session JSON.

    Returns None when the cookie is absent. Only the exact name and its numbered chunks
    match, so ``sb-sb-auth-token-code-verifier`` is ignored, and chunks sort numerically.
    """
    whole: str | None = None
    chunks: list[tuple[int, str]] = []
    for cookie in cookies:
        domain = str(cookie.get("domain", "")).lstrip(".")
        if domain != "flowmusic.app" and not domain.endswith(".flowmusic.app"):
            continue
        match = _COOKIE_NAME.match(str(cookie.get("name", "")))
        if not match:
            continue
        value = str(cookie.get("value", ""))
        if match.group(1) is None:
            whole = value
        else:
            chunks.append((int(match.group(1)), value))
    raw = "".join(value for _, value in sorted(chunks)) if chunks else whole
    if not raw:
        return None
    try:
        encoded = raw.startswith("base64-")
        decoded = _b64url_json(raw[len("base64-") :]) if encoded else json.loads(raw)
    except (ValueError, binascii.Error) as exc:
        raise WireFormatError("The Flow Music session cookie could not be decoded.") from exc
    if not isinstance(decoded, dict):
        raise WireFormatError("The Flow Music session cookie is not a JSON object.")
    return decoded


def find_anon_key(text: str) -> str | None:
    """Return the Supabase JWT in *text* whose payload says ``role: anon``."""
    for candidate in set(_ANON_JWT.findall(text)):
        try:
            payload = _b64url_json(candidate.split(".")[1])
        except (ValueError, binascii.Error):
            continue
        if isinstance(payload, dict) and payload.get("role") == "anon":
            return candidate
    return None


class SessionStore:
    """Owns ``session.json`` (0600) and keeps its access token fresh."""

    def __init__(self, directory: Path | None = None, *, transport: httpx.BaseTransport | None = None):
        self.directory = directory or config_dir()
        self.session_path = self.directory / "session.json"
        self.lock_path = self.directory / "session.lock"
        self.config_path = self.directory / "config.json"
        self._transport = transport

    # -- storage -------------------------------------------------------------------------

    def load(self) -> Session | None:
        """The saved session, or None when the file is missing or not a usable session."""
        try:
            data = read_json(self.session_path)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        access, refresh, expires_at = (data.get(k) for k in ("access_token", "refresh_token", "expires_at"))
        usable = isinstance(access, str) and access and isinstance(refresh, str) and refresh
        if not usable or isinstance(expires_at, bool) or not isinstance(expires_at, int | float):
            return None
        return Session(access, refresh, int(expires_at), data.get("user_id"), data.get("email"))

    def save(self, session: Session) -> None:
        write_private_json(self.session_path, asdict(session))

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """Hold the cross-process lock that serializes bootstrap and refresh."""
        ensure_private_dir(self.directory)
        with open(self.lock_path, "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    # -- tokens --------------------------------------------------------------------------

    def access_token(self, *, force: bool = False, rejected: str | None = None) -> str:
        """Return a usable access token, refreshing (and rotating) it when needed.

        ``rejected`` is a token the API just refused with 401; ``force`` rotates regardless.
        Under the lock the session is read again: if another process already replaced the
        token in question, its result is used and no second rotation happens.
        """
        seen = self.load()
        if seen is None:
            raise AuthMissingError()
        must_rotate = force or rejected is not None
        if not must_rotate and seen.is_fresh():
            return seen.access_token
        baseline = rejected if rejected is not None else seen.access_token
        with self.locked():
            current = self.load()
            if current is None:
                raise AuthMissingError()
            if current.is_fresh() and (not must_rotate or current.access_token != baseline):
                return current.access_token
            renewed = self.refresh_session(current)
            self.save(renewed)
            return renewed.access_token

    def _http(self) -> httpx.Client:
        return httpx.Client(
            timeout=httpx.Timeout(30.0),
            headers={"User-Agent": USER_AGENT},
            transport=self._transport,
            # Never follow a redirect with the refresh token in the body.
            follow_redirects=False,
        )

    @staticmethod
    def _send(http: httpx.Client, request: httpx.Request, refused: str, *, redirects: bool) -> httpx.Response:
        """Send *request*; a 403 is raised from the status line, before any body is read."""
        response = http.send(request, stream=True, follow_redirects=redirects)
        try:
            if response.status_code == 403:
                raise ForbiddenError(refused, status=403)
            response.read()
        finally:
            response.close()
        return response

    def _post_refresh(self, http: httpx.Client, anon: str, refresh_token: str) -> httpx.Response:
        request = http.build_request(
            "POST",
            f"{SUPABASE_URL}/auth/v1/token",
            params={"grant_type": "refresh_token"},
            headers={"apikey": anon, "content-type": "application/json"},
            json={"refresh_token": refresh_token},
        )
        try:
            return self._send(http, request, "Supabase refused the token refresh.", redirects=False)
        except httpx.HTTPError as exc:
            raise NetworkError(
                f"Token refresh failed: {type(exc).__name__}.",
                hint="Try again; if it then says the session expired, run `gflowmusic auth bootstrap`.",
            ) from exc

    def refresh_session(self, session: Session) -> Session:
        """Exchange *session*'s refresh token for a new pair. The caller saves the result."""
        with self._http() as http:
            anon = self.anon_key(http)
            response = self._post_refresh(http, anon, session.refresh_token)
            if response.status_code == 401 and "api key" in response.text.lower():
                # The cached public key went stale. Rejected before the refresh token was
                # looked at, so sending the same refresh token again is safe.
                anon = self.anon_key(http, rescrape=True)
                response = self._post_refresh(http, anon, session.refresh_token)
        if response.status_code == 429:
            raise RateLimitError("Supabase rate-limited the token refresh.", status=429)
        if response.status_code in (400, 401):
            raise AuthExpiredError("The refresh token was rejected.", status=response.status_code)
        if response.status_code != 200:
            raise NetworkError(
                f"Token refresh returned HTTP {response.status_code}.", status=response.status_code
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise WireFormatError("Token refresh did not return JSON.") from exc
        renewed = session_from_payload(payload)
        renewed.user_id = renewed.user_id or session.user_id
        renewed.email = renewed.email or session.email
        return renewed

    # -- anon key ------------------------------------------------------------------------

    def anon_key(self, http: httpx.Client, *, rescrape: bool = False) -> str:
        """The public Supabase anon key: cached in ``config.json``, scraped when missing."""
        config = read_json(self.config_path)
        config = config if isinstance(config, dict) else {}
        cached = config.get("anon_key")
        if isinstance(cached, str) and cached and not rescrape:
            return cached
        key = self._scrape_anon_key(http)
        config["anon_key"] = key
        write_private_json(self.config_path, config)
        return key

    def _scrape_anon_key(self, http: httpx.Client) -> str:
        try:
            refused = "The Flow Music site refused the request."
            home = self._send(http, http.build_request("GET", f"{SITE_URL}/"), refused, redirects=True)
            home.raise_for_status()
            paths = list(dict.fromkeys(_SCRIPT_SRC.findall(home.text)))
            # The key lives in the _app bundle; look there first, then in the rest.
            paths.sort(key=lambda p: "/pages/_app-" not in p)
            for path in paths[:_MAX_BUNDLES]:
                request = http.build_request("GET", f"{SITE_URL}{path}")
                bundle = self._send(http, request, refused, redirects=True)
                if bundle.status_code != 200:
                    continue
                key = find_anon_key(bundle.text)
                if key:
                    return key
        except httpx.HTTPError as exc:
            raise NetworkError(f"Could not load the Flow Music site: {type(exc).__name__}.") from exc
        raise WireFormatError("The Supabase anon key was not found in the Flow Music site bundles.")
