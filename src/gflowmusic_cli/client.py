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
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx

from gflowmusic_cli import USER_AGENT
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
AUDIO_FORMATS = ("mp3", "m4a", "wav")
DEFAULT_MODEL = "Lyria 3.5"

_RETRY_STATUSES = frozenset({502, 503, 504})
_RETRY_DELAYS = (1.0, 3.0)
#: The Producer can stay silent for a while between a tool call and its result.
_STREAM_READ_TIMEOUT = 180.0
_DOWNLOAD_TOKEN_EXT = "_gflowmusic_download_token"


class DownloadCancelled(Exception):
    """A download stopped because the run is being abandoned (Ctrl-C or a fatal error)."""


class _ActiveDownload:
    __slots__ = ("token", "cancel", "aborted", "stream")

    def __init__(self, token: object, cancel: threading.Event | None) -> None:
        self.token = token
        self.cancel = cancel
        self.aborted = False
        self.stream: Any = None


def _shutdown_stream(stream: Any) -> None:
    """Shut down a network stream's socket so any thread blocked in recv() wakes immediately."""
    sock = stream.get_extra_info("socket") if hasattr(stream, "get_extra_info") else None
    if sock is None:
        return
    with contextlib.suppress(OSError, ValueError):
        if isinstance(sock, socket.socket):
            # Call the base socket shutdown directly so ssl.SSLSocket._sslobj is not mutated cross-thread.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        else:
            sock.shutdown(socket.SHUT_RDWR)


def _extract_connection_stream(connection: Any) -> Any:
    inner = getattr(connection, "_connection", None)
    if inner is not None:
        stream = getattr(inner, "_network_stream", None)
        if stream is not None:
            return stream
    return getattr(connection, "_network_stream", None)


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
        self._downloads_lock = threading.Lock()
        self._active_downloads: set[_ActiveDownload] = set()
        self._http = httpx.Client(
            base_url=API_BASE,
            timeout=httpx.Timeout(30.0, read=60.0),
            headers={"User-Agent": USER_AGENT},
            transport=transport,
        )

    def close(self) -> None:
        self.abort_downloads()
        self._http.close()

    def abort_downloads(self) -> None:
        """Abort all in-flight download streams so stalled sockets wake immediately."""
        streams: list[Any] = []
        tokens: set[object] = set()
        with self._downloads_lock:
            for active in self._active_downloads:
                active.aborted = True
                tokens.add(active.token)
                if active.stream is not None:
                    streams.append(active.stream)
        if tokens:
            streams.extend(self._pool_download_streams(tokens))
        seen: set[int] = set()
        for stream in streams:
            stream_id = id(stream)
            if stream_id not in seen:
                seen.add(stream_id)
                _shutdown_stream(stream)

    def _pool_download_streams(self, tokens: set[object]) -> list[Any]:
        """Find underlying network streams for in-flight downloads on reused pool connections."""
        streams: list[Any] = []
        transports: list[Any] = [getattr(self._http, "_transport", None)]
        mounts = getattr(self._http, "_mounts", None)
        if isinstance(mounts, dict):
            transports.extend(mounts.values())
        for transport in transports:
            pool = getattr(transport, "_pool", None)
            if pool is None:
                continue
            lock = getattr(pool, "_optional_thread_lock", None)
            requests = getattr(pool, "_requests", None)
            if lock is None or requests is None:
                continue
            with lock:
                for pool_request in list(requests):
                    extensions = getattr(pool_request.request, "extensions", None)
                    if not isinstance(extensions, dict):
                        continue
                    if extensions.get(_DOWNLOAD_TOKEN_EXT) not in tokens:
                        continue
                    stream = _extract_connection_stream(pool_request.connection)
                    if stream is not None:
                        streams.append(stream)
        return streams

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

        Setting *cancel* (from another thread) stops the download with
        :class:`DownloadCancelled`; calling :meth:`abort_downloads` also wakes any
        download currently blocked on a stalled socket. The partial file is removed.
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
                    raise DownloadCancelled(what) from None
                os.replace(partial, destination)
                return size
            finally:
                with contextlib.suppress(OSError):
                    partial.unlink()
            if cancel is not None and cancel.is_set():
                raise DownloadCancelled(what)
            self._sleep(_RETRY_DELAYS[attempt])
        raise AssertionError("unreachable")

    def _download_once(
        self, clip_id: str, audio_format: str, partial: Path, what: str, cancel: threading.Event | None
    ) -> int:
        token = object()
        active = _ActiveDownload(token, cancel)

        def is_cancelled() -> bool:
            if cancel is not None and cancel.is_set():
                return True
            with self._downloads_lock:
                return active.aborted

        def on_trace(event: str, info: dict[str, Any]) -> None:
            if event in ("connection.connect_tcp.complete", "connection.start_tls.complete"):
                stream = info.get("return_value")
                if stream is not None:
                    with self._downloads_lock:
                        active.stream = stream
                        should_abort = active.aborted or (cancel is not None and cancel.is_set())
                    if should_abort:
                        _shutdown_stream(stream)
                        with contextlib.suppress(OSError):
                            stream.close()
                        raise DownloadCancelled(what)
            elif event in ("http11.response_closed.started", "http11.response_closed.complete"):
                with self._downloads_lock:
                    active.stream = None
            elif event in (
                "connection.connect_tcp.started",
                "connection.start_tls.started",
                "http11.send_request_headers.started",
                "http11.send_request_body.started",
                "http11.receive_response_headers.started",
                "http11.receive_response_body.started",
            ) and is_cancelled():
                raise DownloadCancelled(what)

        size = 0
        access_token = self._store.access_token()
        with self._downloads_lock:
            if cancel is not None and cancel.is_set():
                raise DownloadCancelled(what)
            self._active_downloads.add(active)
        try:
            with self._http.stream(
                "GET",
                f"/download/audio/{clip_id}",
                params={"format": audio_format},
                headers=self._headers(access_token),
                timeout=httpx.Timeout(30.0, read=120.0),
                follow_redirects=True,
                extensions={"trace": on_trace, _DOWNLOAD_TOKEN_EXT: token},
            ) as response:
                stream = response.extensions.get("network_stream")
                with self._downloads_lock:
                    if stream is not None:
                        active.stream = stream
                    aborted = active.aborted or (cancel is not None and cancel.is_set())
                if aborted:
                    raise DownloadCancelled(what)
                if response.status_code != 200:
                    raise fail_streamed(response, what)
                kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if kind.startswith("text/") or kind in ("application/json", "application/xml"):
                    raise WireFormatError(f"{what} returned {kind}, not audio.")
                with open(partial, "wb") as handle:
                    for chunk in response.iter_bytes(65536):
                        if is_cancelled():
                            raise DownloadCancelled(what)
                        handle.write(chunk)
                        size += len(chunk)
                    if is_cancelled():
                        raise DownloadCancelled(what)
                    handle.flush()
                    os.fsync(handle.fileno())
        except httpx.TimeoutException as exc:
            if is_cancelled():
                raise DownloadCancelled(what) from None
            raise TransportTimeoutError(f"{what} timed out.") from exc
        except httpx.HTTPError as exc:
            if is_cancelled():
                raise DownloadCancelled(what) from None
            raise NetworkError(f"{what} failed: {type(exc).__name__}.") from exc
        except (OSError, ValueError):
            if is_cancelled():
                raise DownloadCancelled(what) from None
            raise
        finally:
            with self._downloads_lock:
                active.stream = None
                self._active_downloads.discard(active)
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

    def stream_events(self, job_id: str, last_id: str = "0") -> Iterator[SSEEvent]:
        """Yield the job's server-sent events, starting after *last_id*."""
        what = f"stream {job_id}"
        try:
            with self._http.stream(
                "GET",
                f"/messages/{job_id}/stream",
                params={"last_id": last_id, "tool_progress": "true"},
                headers={**self._headers(self._store.access_token()), "accept": "text/event-stream"},
                timeout=httpx.Timeout(30.0, read=_STREAM_READ_TIMEOUT),
            ) as response:
                if response.status_code != 200:
                    raise fail_streamed(response, what)
                yield from decode_sse(response.iter_lines())
        except httpx.TimeoutException as exc:
            raise TransportTimeoutError(f"{what} went silent.") from exc
        except httpx.HTTPError as exc:
            raise NetworkError(f"{what} dropped: {type(exc).__name__}.") from exc
