"""HTTP client for the Flow Music ``/__api`` endpoints.

Rules that keep the account and its credits safe:

* a 403 is never retried, and it is recognized from the status line before the body is read,
  so a stalled body cannot turn it into a retryable timeout;
* only reads are retried, and only on transport failures or 502/503/504;
* the POST that starts a job is sent exactly once: a failure after it may have reached
  the server becomes :class:`AmbiguousSubmitError`, never a second attempt.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx

from gflowmusic_cli import AUDIO_FORMATS, USER_AGENT
from gflowmusic_cli import DEFAULT_MODEL as DEFAULT_MODEL
from gflowmusic_cli.auth import SITE_URL, SessionStore
from gflowmusic_cli.errors import (
    AmbiguousSubmitError,
    ApiError,
    AuthExpiredError,
    ConfigurationError,
    ForbiddenError,
    GFlowMusicError,
    InsufficientCreditsError,
    NetworkError,
    RateLimitError,
    TransportTimeoutError,
    WireFormatError,
    redact,
)
from gflowmusic_cli.sse import SSEEvent, decode_sse

API_BASE = f"{SITE_URL}/__api"

_RETRY_STATUSES = frozenset({502, 503, 504})
_RETRY_DELAYS = (1.0, 3.0)
#: The Producer can stay silent for a while between a tool call and its result.
_STREAM_READ_TIMEOUT = 180.0


class DownloadCancelled(Exception):
    """A download stopped because the run is being abandoned (Ctrl-C or a fatal error)."""


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def error_for_status(response: httpx.Response, what: str) -> GFlowMusicError:
    """Map a non-2xx *response* to the domain error for it.

    The body is quoted only if it was already read, redacted before it is cut to length so
    that half a credential can never survive the cut.
    """
    status = response.status_code
    body = ""
    with contextlib.suppress(Exception):
        body = redact(response.text)[:300]
    detail = f"{what}: HTTP {status}" + (f" {body}" if body else "")
    lowered = body.lower()
    if status == 403:
        return ForbiddenError(detail, status=status)
    if status == 401:
        return AuthExpiredError(detail, status=status)
    out_of_credits = "credit" in lowered and ("insufficient" in lowered or "not enough" in lowered)
    if status == 402 or (status in (400, 409, 422, 429) and out_of_credits):
        return InsufficientCreditsError(detail, status=status)
    if status == 404:
        return ConfigurationError(detail, status=status, hint="Check the id.")
    if status == 429:
        return RateLimitError(detail, status=status, retry_after=_retry_after(response))
    if status >= 500:
        return NetworkError(detail, status=status)
    return ApiError(detail, status=status)


def load_body(response: httpx.Response, what: str) -> None:
    """Read a streamed response's body, unless the status line already says 403."""
    if response.status_code == 403:
        raise ForbiddenError(f"{what}: HTTP 403", status=403)
    response.read()


def fail_streamed(response: httpx.Response, what: str) -> GFlowMusicError:
    """The error for a streamed non-2xx response; a body that will not arrive is not needed."""
    if response.status_code != 403:
        with contextlib.suppress(httpx.HTTPError):
            response.read()
    return error_for_status(response, what)


def token_is_accepted(access_token: str, *, transport: httpx.BaseTransport | None = None) -> bool:
    """Ask Flow Music whether it accepts *access_token* (a free read). False means 401."""
    what = "GET /billing/credits"
    try:
        with (
            httpx.Client(
                base_url=API_BASE, timeout=30.0, headers={"User-Agent": USER_AGENT}, transport=transport
            ) as http,
            http.stream(
                "GET", "/billing/credits", headers={"Authorization": f"Bearer {access_token}"}
            ) as response,
        ):
            if response.status_code == 200:
                return True
            if response.status_code == 401:
                return False
            raise fail_streamed(response, what)
    except httpx.TimeoutException as exc:
        raise TransportTimeoutError(f"{what} timed out.") from exc
    except httpx.HTTPError as exc:
        raise NetworkError(f"{what} failed: {type(exc).__name__}.") from exc


class FlowMusicClient:
    def __init__(
        self,
        store: SessionStore,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._store = store
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=API_BASE,
            timeout=httpx.Timeout(30.0, read=60.0),
            headers={"User-Agent": USER_AGENT},
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> FlowMusicClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}", "content-type": "application/json"}

    # -- reads ---------------------------------------------------------------------------

    def _read(self, method: str, path: str, *, json: Any = None, params: Any = None) -> httpx.Response:
        """Send a request that changes nothing on the server, with a few safe retries."""
        what = f"{method} {path}"
        attempt = 0
        reauthed = False
        while True:
            last = attempt == len(_RETRY_DELAYS)
            token = self._store.access_token()
            try:
                with self._http.stream(
                    method, path, json=json, params=params, headers=self._headers(token)
                ) as response:
                    load_body(response, what)
            except httpx.TimeoutException as exc:
                if last:
                    raise TransportTimeoutError(f"{what} timed out.") from exc
            except httpx.HTTPError as exc:
                if last:
                    raise NetworkError(f"{what} failed: {type(exc).__name__}.") from exc
            else:
                if response.status_code < 300:
                    return response
                if response.status_code == 401 and not reauthed:
                    # The server disagrees with our clock about expiry: refresh once, unless
                    # another process already replaced the token that was just refused.
                    reauthed = True
                    self._store.access_token(rejected=token)
                    continue
                if response.status_code not in _RETRY_STATUSES or last:
                    raise error_for_status(response, what)
            self._sleep(_RETRY_DELAYS[attempt])
            attempt += 1

    def _read_json(self, method: str, path: str, *, json: Any = None, params: Any = None) -> Any:
        response = self._read(method, path, json=json, params=params)
        try:
            return response.json()
        except ValueError as exc:
            raise WireFormatError(f"{method} {path} did not return JSON.") from exc

    def credits(self) -> dict[str, Any]:
        """Return ``{"credits_remaining", "tokens_remaining"}`` (values as the API gives them)."""
        payload = self._read_json("GET", "/billing/credits")
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise WireFormatError("The credits response has no `data` object.")
        return {
            "credits_remaining": data.get("credits_remaining"),
            "tokens_remaining": data.get("tokens_remaining"),
        }

    def subscription(self) -> Any:
        return self._read_json("GET", "/billing/subscription")

    def models(self) -> list[Any]:
        """The selectable models. The API wraps the list as ``{"models": [...]}``."""
        payload = self._read_json("GET", "/models")
        models = payload.get("models") if isinstance(payload, dict) else payload
        if not isinstance(models, list):
            raise WireFormatError("The models response has no list of models.")
        return models

    def conversations(self, *, limit: int = 30, offset: int = 0) -> Any:
        return self._read_json("GET", "/conversations", params={"limit": limit, "offset": offset})

    def running_job(self, conversation_id: str) -> dict[str, Any] | None:
        """The job running in a conversation, or None when there is none."""
        try:
            payload = self._read_json("GET", f"/conversations/{conversation_id}/running-job")
        except ConfigurationError:
            return None
        return payload if isinstance(payload, dict) and payload.get("job_id") else None

    def song_status(self, operation_id: str) -> dict[str, Any]:
        payload = self._read_json("GET", f"/audio-create-song-status/{operation_id}")
        if not isinstance(payload, dict):
            raise WireFormatError("The song status response is not an object.")
        return payload

    def clips(self, clip_ids: list[str]) -> dict[str, Any]:
        """Metadata for *clip_ids*, keyed by clip id. A POST on the wire, but a pure read."""
        payload = self._read_json("POST", "/clips", json={"clip_ids": clip_ids})
        clips = payload.get("clips") if isinstance(payload, dict) else None
        if not isinstance(clips, dict):
            raise WireFormatError("The clips response has no `clips` object.")
        return clips

    def download(
        self,
        clip_id: str,
        audio_format: str,
        destination: Path,
        *,
        cancel: threading.Event | None = None,
    ) -> int:
        """Save one clip to *destination* and return its size in bytes.

        Setting *cancel* stops the download at the next cancellation check with
        :class:`DownloadCancelled`; the partial file is removed.
        """
        if audio_format not in AUDIO_FORMATS:
            raise ConfigurationError(f"Unknown audio format {audio_format!r}.")
        what = f"download {clip_id}.{audio_format}"
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled(what)
        destination.parent.mkdir(parents=True, exist_ok=True)
        # A name of its own per call, so two downloads of one clip cannot share a file.
        partial = destination.with_name(f".{destination.name}.{secrets.token_hex(4)}.part")
        for attempt in range(len(_RETRY_DELAYS) + 1):
            if cancel is not None and cancel.is_set():
                raise DownloadCancelled(what)
            last = attempt == len(_RETRY_DELAYS)
            try:
                size = self._download_once(clip_id, audio_format, partial, what, cancel)
            except (NetworkError, TransportTimeoutError):
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled(what) from None
                if last:
                    raise
            else:
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled(what)
                os.replace(partial, destination)
                return size
            finally:
                with contextlib.suppress(OSError):
                    partial.unlink()
            self._sleep(_RETRY_DELAYS[attempt])
        raise AssertionError("unreachable")

    def _download_once(
        self, clip_id: str, audio_format: str, partial: Path, what: str, cancel: threading.Event | None
    ) -> int:
        size = 0
        try:
            with self._http.stream(
                "GET",
                f"/download/audio/{clip_id}",
                params={"format": audio_format},
                headers=self._headers(self._store.access_token()),
                timeout=httpx.Timeout(30.0, read=120.0),
                follow_redirects=True,
            ) as response:
                if response.status_code != 200:
                    raise fail_streamed(response, what)
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled(what)
                kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if kind.startswith("text/") or kind in ("application/json", "application/xml"):
                    raise WireFormatError(f"{what} returned {kind}, not audio.")
                with open(partial, "wb") as handle:
                    for chunk in response.iter_bytes(65536):
                        if cancel is not None and cancel.is_set():
                            raise DownloadCancelled(what)
                        handle.write(chunk)
                        size += len(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())
        except httpx.TimeoutException as exc:
            raise TransportTimeoutError(f"{what} timed out.") from exc
        except httpx.HTTPError as exc:
            raise NetworkError(f"{what} failed: {type(exc).__name__}.") from exc
        if size == 0:
            raise WireFormatError(f"{what} returned an empty file.")
        return size

    # -- the one write -------------------------------------------------------------------

    def access_token(self) -> str:
        """A usable access token, refreshed first when needed. Sends nothing to Flow Music."""
        return self._store.access_token()

    def submit(self, body: dict[str, Any], *, token: str | None = None) -> str:
        """Start a Producer job and return its ``job_id``. Sent once, never retried.

        Pass *token* (from :meth:`access_token`) so that the caller knows a Ctrl-C during the
        token refresh came before anything was sent.
        """
        headers = self._headers(token or self._store.access_token())
        what = "POST /conversation"
        try:
            with self._http.stream("POST", "/conversation", json=body, headers=headers) as response:
                status = response.status_code
                if 300 <= status < 500:
                    raise fail_streamed(response, what)  # a definite refusal: nothing started
                if status >= 500:
                    raise AmbiguousSubmitError(
                        f"Flow Music answered HTTP {status} to the submission.", status=status
                    )
                response.read()
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # No connection was made, so the server never saw the request.
            raise NetworkError(
                f"Could not connect to Flow Music: {type(exc).__name__}. Nothing was submitted."
            ) from exc
        except httpx.HTTPError as exc:
            raise AmbiguousSubmitError(
                f"The submission was sent but no complete answer arrived ({type(exc).__name__})."
            ) from exc
        try:
            job_id = response.json().get("job_id")
        except (ValueError, AttributeError):
            job_id = None
        if not isinstance(job_id, str) or not job_id:
            raise AmbiguousSubmitError("The submission was accepted but returned no job_id.")
        return job_id

    # -- progress stream -----------------------------------------------------------------

    def stream_events(
        self, job_id: str, last_id: str = "0", *, read_timeout: float | None = None
    ) -> Iterator[SSEEvent]:
        """Yield the job's server-sent events, starting after *last_id*."""
        what = f"stream {job_id}"
        read = (
            _STREAM_READ_TIMEOUT
            if read_timeout is None
            else min(_STREAM_READ_TIMEOUT, max(0.1, read_timeout))
        )
        timeout = httpx.Timeout(min(30.0, read), read=read)
        deadline = None if read_timeout is None else time.monotonic() + read_timeout

        def chunks(response: httpx.Response) -> Iterator[bytes]:
            # A stream can keep the read timeout alive without ever completing a line.
            for chunk in response.iter_bytes():
                yield chunk
                if deadline is not None and time.monotonic() >= deadline:
                    raise TransportTimeoutError(f"{what} reached the time limit.", next_action="wait")

        try:
            with self._http.stream(
                "GET",
                f"/messages/{job_id}/stream",
                params={"last_id": last_id, "tool_progress": "true"},
                headers={**self._headers(self._store.access_token()), "accept": "text/event-stream"},
                timeout=timeout,
            ) as response:
                if response.status_code != 200:
                    raise fail_streamed(response, what)
                # Use HTTPX's incremental decoder for split UTF-8 and CRLF boundaries.
                text = httpx.Response(
                    200, content=chunks(response), default_encoding=response.encoding or "utf-8"
                )
                yield from decode_sse(text.iter_lines())
        except httpx.TimeoutException as exc:
            raise TransportTimeoutError(f"{what} went silent.") from exc
        except httpx.HTTPError as exc:
            raise NetworkError(f"{what} dropped: {type(exc).__name__}.") from exc
