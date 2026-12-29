"""The run journal and the workflow: submit once → stream → poll → download.

Every run has a small JSON journal (0600) that is written *before* the job is submitted and
after each step that learns something (job id, conversation id, stream cursor, operation and
clip ids). A crash, a dropped stream or Ctrl-C therefore never loses a paid-for clip, and
``resume`` continues from the journal without ever submitting a second time.

The journal states of a run and of its takes, and the transitions allowed between them, are
in :mod:`gflowmusic_cli.states`.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, wait
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gflowmusic_cli.client import DownloadCancelled, FlowMusicClient
from gflowmusic_cli.errors import (
    AmbiguousSubmitError,
    AuthExpiredError,
    AuthMissingError,
    ConfigurationError,
    ForbiddenError,
    GenerationFailedError,
    GFlowMusicError,
    InsufficientCreditsError,
    InterruptedRunError,
    JournalError,
    NetworkError,
    RateLimitError,
    RunBusyError,
    TransportTimeoutError,
    WireFormatError,
    redact,
)
from gflowmusic_cli.paths import ensure_private_dir, read_json, state_dir, write_private_json
from gflowmusic_cli.sse import SSEEvent
from gflowmusic_cli.states import (
    NEVER_SENT,
    UNFINISHED_STATES,
    USABLE,
    RunState,
    TakeDownload,
    TakeStatus,
    is_run_state,
    operation_outcome,
    set_run_state,
    set_take_download,
    set_take_status,
)

SCHEMA = 1
POLL_INTERVAL = 2.0
#: After Ctrl-C or a fatal error, how long to let running downloads notice before leaving them.
STOP_GRACE = 3.0
#: Errors that end the run however many takes are left: the account or session is the problem.
FATAL_ERRORS = (AuthExpiredError, AuthMissingError, ForbiddenError, RateLimitError)
MAX_STREAM_RECONNECTS = 3
#: A reply can hold two takes at about 5 credits each.
MIN_CREDITS = 10

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SLUG = re.compile(r"[^\w]+", re.UNICODE)

_PATHS_READ_JSON = read_json
_INDEX_NAME = ".runs-index"
_INDEX_VERSION = 1
_IFMT_MASK = 0o170000
_IFREG = stat.S_IFREG
_DONE_STATE = RunState.DONE.value
_UNFINISHED_STATE_VALUES = frozenset(state.value for state in UNFINISHED_STATES)
_USABLE_STATUS_VALUES = frozenset(status.value for status in USABLE)
_FAILED_DOWNLOAD = TakeDownload.FAILED.value

# Cached per-file metadata tuple stored in `.runs-index`:
# [mtime_ns, size, ino, run_id, state, created_at, conversation_id, first_usable_clip_id, has_failed_download]
_IDX_LEN = 9


def _read_run_json(directory: Path, name: str, dir_fd: int | None = None) -> Any | None:
    """Read and parse a run journal directly from bytes; honors monkeypatched ``read_json``."""
    if read_json is not _PATHS_READ_JSON:
        return read_json(directory / name)
    try:
        if dir_fd is not None:
            fd = os.open(name, os.O_RDONLY, dir_fd=dir_fd)
            with os.fdopen(fd, "rb") as handle:
                return json.loads(handle.read())
        with open(directory / name, "rb") as handle:
            return json.loads(handle.read())
    except FileNotFoundError:
        return None


def _index_entry(st: os.stat_result, record: dict[str, Any]) -> list[Any]:
    takes = record.get("takes")
    first_usable_clip_id: str | None = None
    has_failed_download = False
    if type(takes) is list:
        for take in takes:
            if type(take) is not dict:
                continue
            if first_usable_clip_id is None and take.get("status") in _USABLE_STATUS_VALUES:
                clip_id = take.get("clip_id")
                if clip_id:
                    first_usable_clip_id = clip_id
            if take.get("download") == _FAILED_DOWNLOAD:
                has_failed_download = True
    return [
        st.st_mtime_ns,
        st.st_size,
        st.st_ino,
        record["run_id"],
        record.get("state"),
        str(record.get("created_at", "")),
        record.get("conversation_id"),
        first_usable_clip_id,
        has_failed_download,
    ]

Progress = Callable[[str], None]


def spawn(function: Callable[..., Any], *args: Any) -> Future[Any]:
    """Run ``function(*args)`` in a daemon thread and return its future.

    Not a ThreadPoolExecutor: its threads are joined at exit, so a download blocked on a
    silent server would hold Ctrl-C hostage for up to the read timeout. A daemon thread is
    simply dropped (its ``.part`` file and the atomic journal writes stay consistent).
    """
    future: Future[Any] = Future()

    def run() -> None:
        if not future.set_running_or_notify_cancel():
            return
        try:
            future.set_result(function(*args))
        except BaseException as exc:  # handed to whoever reads the future
            future.set_exception(exc)

    threading.Thread(target=run, name="gflowmusic-worker", daemon=True).start()
    return future


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_run_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


def clip_filename(title: str | None, clip_id: str, audio_format: str) -> str:
    """``<title-slug>-<first 8 of clip id>.<format>``: two takes with one title never collide."""
    slug = _SLUG.sub("-", title or "").strip("-_")[:60].rstrip("-_") or "clip"
    return f"{slug}-{clip_id[:8]}.{audio_format}"


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        with contextlib.suppress(ValueError):
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
    return {}


STREAM_GONE_WARNING = (
    "The progress stream was no longer available on resume, so a take announced "
    "after the interruption may be missing from this list."
)


def job_id_unproven(record: dict[str, Any]) -> bool:
    """An ``unconfirmed`` run whose job id came from `resume --job-id` and never sent an event.

    The id may simply be wrong, so another one may still be given for the run.
    """
    return (
        record.get("state") == RunState.UNCONFIRMED
        and bool(record.get("job_id_from_user"))
        and record.get("last_event_id") is None
    )


def _unwrap(value: Any) -> Any:
    """Flow Music wraps some fields as ``{"value": ...}``."""
    return value.get("value") if isinstance(value, dict) and "value" in value else value


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def clip_fields(clip_id: str, clip: dict[str, Any]) -> dict[str, Any]:
    """The useful, stable subset of one ``/clips`` entry."""
    lyrics = _unwrap(clip.get("lyrics"))
    operation = clip.get("operation") if isinstance(clip.get("operation"), dict) else {}
    return {
        "clip_id": clip_id,
        "title": clip.get("title"),
        "duration_s": _number(_unwrap(clip.get("duration"))),
        "sound_prompt": operation.get("sound_prompt"),
        "lyrics": lyrics.get("text") if isinstance(lyrics, dict) else lyrics,
        "audio_url": clip.get("audio_url"),
        "wav_url": clip.get("wav_url"),
        "privacy": clip.get("privacy"),
        "created_at": clip.get("created_at"),
        "conversation_id": operation.get("conversation_id"),
    }


@dataclass
class RunRequest:
    kind: str  # "gen" or "follow"
    prompt: str  # the effective prompt, exactly as sent
    model: str
    audio_format: str
    out_dir: str
    download: bool = True
    download_limit: int | None = None
    timeout: float = 600.0
    conversation_id: str | None = None
    current_clip_id: str | None = None
    instrumental: bool = False
    run_id: str | None = None


def conversation_body(request: RunRequest) -> dict[str, Any]:
    """The JSON body of ``POST /__api/conversation`` (see docs/FLOWMUSIC_API.md §3.1)."""
    clip = request.current_clip_id
    body: dict[str, Any] = {
        "parts": [{"content": request.prompt, "part_kind": "user-prompt"}],
        "client_context": {
            "current_song_id": clip,
            "song_queue": [{"id": clip}] if clip else [],
            "selected_model": request.model,
            "lyrics_id_map": {},
            "ghostwriter_version": "standard",
            "onboarding_variant": None,
            "client_platform": "web",
            # False discourages the Producer from asking instead of generating.
            "clarifying_questions": {
                "supports_question_options": False,
                "supports_multi_question_options": False,
            },
        },
        "model_name": "producer:standard",
        "mode": "standard",
    }
    if request.conversation_id:
        body["conversation_id"] = request.conversation_id
    return body


class RunStore:
    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory or state_dir() / "runs"

    def path(self, run_id: str) -> Path:
        if not _RUN_ID.match(run_id):
            raise ConfigurationError(f"Invalid run id {run_id!r}: use 1-64 letters, digits, '.', '_' or '-'.")
        return self.directory / f"{run_id}.json"

    @contextlib.contextmanager
    def lock(self, run_id: str) -> Iterator[None]:
        """Hold the run for this process. One run is never worked on by two processes."""
        path = self.path(run_id).with_suffix(".lock")
        ensure_private_dir(self.directory)
        with open(path, "a+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RunBusyError(
                    f"Run {run_id} is being worked on by another process.",
                    hint=f"Wait for it to finish, then `gflowmusic resume {run_id}`. Do not submit again.",
                    run_id=run_id,
                ) from None
            yield

    def exists(self, run_id: str) -> bool:
        return self.path(run_id).is_file()

    def create(self, record: dict[str, Any]) -> None:
        """Reserve the run id; raises :class:`FileExistsError` when it is taken."""
        write_private_json(self.path(record["run_id"]), record, exclusive=True)

    def save(self, record: dict[str, Any]) -> None:
        record["updated_at"] = now_iso()
        write_private_json(self.path(record["run_id"]), record)

    def load(self, run_id: str) -> dict[str, Any]:
        record = read_json(self.path(run_id))
        if not isinstance(record, dict):
            raise ConfigurationError(f"No run named {run_id!r}.", hint="List runs with `gflowmusic resume`.")
        return record

    def all(self) -> list[dict[str, Any]]:
        records = []
        if self.directory.is_dir():
            for path in self.directory.glob("*.json"):
                with contextlib.suppress(ValueError, OSError):
                    record = read_json(path)
                    if isinstance(record, dict) and "run_id" in record:
                        records.append(record)
        return sorted(records, key=lambda r: str(r.get("created_at", "")))

    def _load_index(self, dir_fd: int) -> tuple[dict[str, list[Any]], bool]:
        """Load the rebuildable ``.runs-index`` cache.

        Returns ``(entries, needs_rewrite)``. Missing cache is clean; corrupt or outdated
        cache is ignored and flagged for rewrite.
        """
        try:
            fd = os.open(_INDEX_NAME, os.O_RDONLY, dir_fd=dir_fd)
            with os.fdopen(fd, "rb") as handle:
                raw = json.loads(handle.read())
        except FileNotFoundError:
            return {}, False
        except (ValueError, OSError):
            return {}, True
        if type(raw) is not dict or raw.get("v") != _INDEX_VERSION:
            return {}, True
        entries = raw.get("entries")
        if type(entries) is not dict:
            return {}, True
        return entries, False

    def _write_index(self, entries: dict[str, list[Any]], dir_fd: int) -> None:
        """Atomically persist the rebuildable ``.runs-index`` cache (0600, no fsync)."""
        tmp_name = f"{_INDEX_NAME}.{secrets.token_hex(6)}.tmp"
        payload = json.dumps(
            {"v": _INDEX_VERSION, "entries": entries},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                os.replace(tmp_name, _INDEX_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=dir_fd)
                raise
        except OSError:
            return

    def _scan_runs(
        self,
        *,
        find_unfinished: bool = False,
        conversation_id: str | None = None,
    ) -> tuple[list[tuple[str, str]], dict[str, dict[str, Any]], str | None]:
        """Single-pass stat-validated scan over ``self.directory`` backed by ``.runs-index``.

        Per-run ``*.json`` files remain the sole source of truth: any file whose
        ``(mtime_ns, size, ino)`` changed since the last scan (or that is missing from
        ``.runs-index``) is re-read from disk, and deleted files are dropped.
        """
        try:
            dir_fd = os.open(self.directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError:
            return [], {}, None
        try:
            cached, needs_rewrite = self._load_index(dir_fd)
            dirty = needs_rewrite
            hits = 0
            missed: set[str] | None = None
            updated: dict[str, list[Any]] = {}
            matched_unfinished: list[tuple[str, str]] = []
            add_unfinished = matched_unfinished.append
            loaded: dict[str, dict[str, Any]] = {}
            best_created_at: str | None = None
            best_clip: str | None = None

            cached_get = cached.get
            ostat = os.stat
            unfinished_states = _UNFINISHED_STATE_VALUES
            done_state = _DONE_STATE
            ifmt_mask = _IFMT_MASK
            ifreg = _IFREG
            idx_len = _IDX_LEN
            _len = len
            directory = self.directory
            check_conv = conversation_id is not None

            with os.scandir(dir_fd) as it:
                for dir_entry in it:
                    name = dir_entry.name
                    if name[-5:] != ".json":
                        continue
                    try:
                        st = ostat(name, dir_fd=dir_fd)
                    except OSError:
                        continue
                    entry = cached_get(name)
                    if entry is not None:
                        try:
                            if (
                                entry[0] == st.st_mtime_ns
                                and entry[1] == st.st_size
                                and entry[2] == st.st_ino
                                and _len(entry) == idx_len
                            ):
                                if find_unfinished:
                                    state = entry[4]
                                    if state in unfinished_states:
                                        created_at = entry[5]
                                        if type(created_at) is not str:
                                            raise TypeError
                                        add_unfinished((created_at, name))
                                    elif state == done_state:
                                        failed_dl = entry[8]
                                        if type(failed_dl) is not bool:
                                            raise TypeError
                                        if failed_dl:
                                            created_at = entry[5]
                                            if type(created_at) is not str:
                                                raise TypeError
                                            add_unfinished((created_at, name))
                                elif check_conv and entry[6] == conversation_id:
                                    clip_id = entry[7]
                                    if clip_id:
                                        created_at = entry[5]
                                        if type(created_at) is not str:
                                            raise TypeError
                                        if best_created_at is None or created_at >= best_created_at:
                                            best_created_at = created_at
                                            best_clip = clip_id
                                hits += 1
                                continue
                        except (TypeError, IndexError, KeyError):
                            pass
                        if missed is None:
                            missed = {name}
                        else:
                            missed.add(name)

                    if (st.st_mode & ifmt_mask) != ifreg:
                        continue
                    try:
                        record = _read_run_json(directory, name, dir_fd)
                    except (ValueError, OSError):
                        continue
                    if type(record) is not dict or "run_id" not in record:
                        continue
                    entry = _index_entry(st, record)
                    updated[name] = entry
                    dirty = True
                    if find_unfinished:
                        state = entry[4]
                        if state in unfinished_states or (state == done_state and entry[8]):
                            add_unfinished((entry[5], name))
                            loaded[name] = record
                    elif check_conv and entry[6] == conversation_id:
                        clip_id = entry[7]
                        if clip_id:
                            created_at = entry[5]
                            if best_created_at is None or created_at >= best_created_at:
                                best_created_at = created_at
                                best_clip = clip_id

            if dirty or hits != _len(cached):
                with contextlib.suppress(OSError):
                    if cached and hits:
                        new_entries: dict[str, list[Any]] = {}
                        with os.scandir(self.directory) as it:
                            for dir_entry in it:
                                name = dir_entry.name
                                if name in cached and (missed is None or name not in missed):
                                    new_entries[name] = cached[name]
                        if updated:
                            new_entries.update(updated)
                    else:
                        new_entries = updated
                    self._write_index(new_entries, dir_fd)

            return matched_unfinished, loaded, best_clip
        except OSError:
            return [], {}, None
        finally:
            os.close(dir_fd)

    def unfinished(self) -> list[dict[str, Any]]:
        matched, loaded, _ = self._scan_runs(find_unfinished=True)
        matched.sort(key=lambda item: item[0])
        records: list[dict[str, Any]] = []
        directory = self.directory
        for _created_at, name in matched:
            record = loaded.get(name)
            if record is not None:
                records.append(record)
                continue
            with contextlib.suppress(ValueError, OSError):
                record = _read_run_json(directory, name)
                if isinstance(record, dict) and "run_id" in record:
                    records.append(record)
        return records

    def latest_clip_for_conversation(self, conversation_id: str) -> str | None:
        """The first usable clip of the newest local run in *conversation_id*."""
        _, _, best_clip = self._scan_runs(conversation_id=conversation_id)
        return best_clip


def run_brief(record: dict[str, Any]) -> dict[str, Any]:
    """One line of ``resume`` with no id."""
    return {
        "run_id": record.get("run_id"),
        "state": record.get("state"),
        "kind": record.get("kind"),
        "created_at": record.get("created_at"),
        "conversation_id": record.get("conversation_id"),
        "job_id": record.get("job_id"),
        "prompt": (record.get("prompt") or "")[:80],
        "takes": len(record.get("takes", [])),
    }


def summarize(record: dict[str, Any]) -> dict[str, Any]:
    """The document a finished (or question-ending) run prints on stdout."""
    run_id = record["run_id"]
    takes = record.get("takes", [])
    warnings = list(record.get("warnings", []))
    failed_calls = record.get("failed_calls", [])
    if failed_calls:
        warnings.append(f"{len(failed_calls)} audio request(s) returned no clip.")
    summary: dict[str, Any] = {
        "schema": SCHEMA,
        "status": "ok",
        "run_id": run_id,
        "kind": record.get("kind"),
        "job_id": record.get("job_id"),
        "conversation_id": record.get("conversation_id"),
        "conversation_title": record.get("conversation_title"),
        "model": record.get("model"),
        "effective_prompt": record.get("prompt"),
        "producer_text": record.get("producer_text"),
        "lyrics": record.get("lyrics"),
    }
    if record.get("stream_error"):
        warnings.append(f"The Producer reported an error: {record['stream_error']}")
    if record.get("state") == RunState.UNCONFIRMED:
        conversation = record.get("conversation_id")
        where = f"conversation {conversation}" if conversation else "the newest conversation"
        recheck = (
            f" If job {record.get('job_id')} is not this run's, give the right one with "
            f"`gflowmusic resume {run_id} --job-id <job_id>`."
            if job_id_unproven(record)
            else ""
        )
        summary.update(
            status="partial",
            takes=[],
            files=[],
            charged="maybe",
            next_action="reconcile",
            remediation_hint=(
                f"The progress stream of job {record.get('job_id')} expired before any take was "
                f"announced, so what it made is unknown. Do not submit again: open {where} in the web "
                "UI (or `gflowmusic conversations`) and fetch any take with `gflowmusic download <clip_id>`."
                + recheck
            ),
        )
    elif record.get("state") == RunState.NEEDS_INPUT:
        conversation = record.get("conversation_id") or "<conversation_id>"
        summary.update(
            status="needs_input",
            question=record.get("producer_text"),
            takes=[],
            files=[],
            charged="no",
            next_action="fix_input",
            remediation_hint=f'Answer with `gflowmusic follow {conversation} "<your reply>"`.',
        )
    else:
        bad_generation = [t for t in takes if t.get("status") not in USABLE]
        bad_download = [t for t in takes if t.get("download") == TakeDownload.FAILED]
        summary.update(
            takes=takes,
            files=[t["path"] for t in takes if t.get("download") == TakeDownload.OK and t.get("path")],
            charged="yes",
            next_action="none",
        )
        if bad_generation or bad_download or failed_calls or record.get("stream_error"):
            summary["status"] = "partial"
            summary["next_action"] = "reconcile"
            summary["remediation_hint"] = (
                f"`gflowmusic resume {run_id}` retries failed downloads; failed takes cannot be recovered."
            )
        elif record.get("takes_unconfirmed"):
            summary["status"] = "partial"
            summary["next_action"] = "reconcile"
            summary["remediation_hint"] = (
                "The take list could not be confirmed. Open the conversation in the web UI (or "
                "`gflowmusic conversations`) and fetch any other take with `gflowmusic download <clip_id>`."
            )
    summary["warnings"] = warnings
    summary["credits"] = {
        "before": record.get("credits_before"),
        "after": record.get("credits_after"),
        "note": "About 5 credits per generated clip, downloaded or not; deductions lag by about a minute.",
    }
    return summary


# The Producer's tool names differ by model: Lyria 3.5 calls lyrics__create then audio__create_song;
# Lyria 4 calls lyria__write_song_plan then lyria__generate_song. The tool-returns have the same shape.
SONG_TOOLS = frozenset({"audio__create_song", "lyria__generate_song"})
LYRICS_TOOLS = frozenset({"lyrics__create", "lyria__write_song_plan"})


class Runner:
    def __init__(
        self,
        client: FlowMusicClient,
        runs: RunStore,
        *,
        progress: Progress = lambda _message: None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._runs = runs
        self._progress = progress
        self._sleep = sleep
        self._clock = clock
        # Workers touch take dicts and save the journal; the main thread folds stream events.
        # Every mutation of a run record and every save happen under this lock.
        self._lock = threading.RLock()
        self._workers: list[Future[Any]] = []
        self._early: dict[int, Future[None]] = {}
        self._cancel = threading.Event()
        self._fatal: GFlowMusicError | None = None
        self._tried_downloads: set[str] = set()

    def _spawn(self, function: Callable[..., Any], *args: Any) -> Future[Any]:
        future = spawn(function, *args)
        self._workers.append(future)
        return future

    def _save(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._runs.save(record)

    # -- entry points --------------------------------------------------------------------

    def start(self, request: RunRequest) -> dict[str, Any]:
        """Submit *request* once and see it through. Reusing a run id resumes that run."""
        run_id = new_run_id() if request.run_id is None else request.run_id
        with self._runs.lock(run_id):
            if not self._runs.exists(run_id):
                return self._start_locked(run_id, request)
            if self._runs.load(run_id).get("state") in NEVER_SENT:
                # Nothing left the machine under this id, so the id is free to use again.
                self._progress(f"run {run_id} was never submitted: starting it again")
                return self._start_locked(run_id, request, replace=True)
            self._progress(f"run {run_id} already exists: resuming it, nothing new is submitted")
            return self._resume_locked(run_id, timeout=request.timeout, job_id=None)

    def resume(self, run_id: str, *, timeout: float = 600.0, job_id: str | None = None) -> dict[str, Any]:
        """Continue a journaled run. Never submits.

        ``job_id`` settles a run whose submission outcome is unknown, once a human or agent
        has identified the job it started.
        """
        with self._runs.lock(run_id):
            return self._resume_locked(run_id, timeout=timeout, job_id=job_id)

    def _start_locked(self, run_id: str, request: RunRequest, *, replace: bool = False) -> dict[str, Any]:
        credits_before = self._credit_check()
        record: dict[str, Any] = {
            "schema": SCHEMA,
            "run_id": run_id,
            "kind": request.kind,
            "state": RunState.RESERVED.value,
            "created_at": now_iso(),
            "prompt": request.prompt,
            "model": request.model,
            "instrumental": request.instrumental,
            "audio_format": request.audio_format,
            "out_dir": request.out_dir,
            "download": request.download,
            "download_limit": request.download_limit,
            "conversation_id": request.conversation_id,
            "current_clip_id": request.current_clip_id,
            "job_id": None,
            "last_event_id": None,
            "takes": [],
            "warnings": [],
            "credits_before": credits_before,
        }
        # Both writes must succeed before anything is sent: no journal, no submission.
        try:
            if replace:
                self._runs.save(record)
            else:
                self._runs.create(record)
            set_run_state(record, RunState.SUBMITTING)
            self._runs.save(record)
        except OSError as exc:
            raise JournalError(
                f"{type(exc).__name__}: {exc}",
                charged="no",
                next_action="none",
                run_id=run_id,
                hint="Nothing was submitted. Fix the disk problem and run the command again.",
            ) from exc
        sending = False
        try:
            token = self._client.access_token()  # may refresh the session: nothing is sent yet
            sending = True
            job_id = self._client.submit(conversation_body(request), token=token)
        except AmbiguousSubmitError as exc:
            set_run_state(record, RunState.AMBIGUOUS)
            self._save_quietly(record)
            exc.run_id = run_id
            exc.hint = self._ambiguous_hint(run_id, None)
            raise
        except GFlowMusicError as exc:
            set_run_state(record, RunState.REJECTED)
            record["error"] = exc.to_problem()
            self._save_quietly(record)
            exc.run_id = run_id
            raise
        except KeyboardInterrupt:
            if not sending:
                interrupted = InterruptedRunError(
                    "Interrupted before the submission was sent; nothing was submitted.",
                    charged="no",
                    next_action="none",
                    run_id=run_id,
                    hint="Nothing was charged. Run the same command again.",
                )
                set_run_state(record, RunState.REJECTED)
                record["error"] = interrupted.to_problem()
                self._save_quietly(record)
                raise interrupted from None
            set_run_state(record, RunState.AMBIGUOUS)
            self._save_quietly(record)
            raise InterruptedRunError(
                "Interrupted while submitting; whether the job started is unknown.",
                charged="maybe",
                run_id=run_id,
                hint=self._ambiguous_hint(run_id, None),
            ) from None
        record["job_id"] = job_id
        set_run_state(record, RunState.SUBMITTED)
        try:
            self._runs.save(record)
        except OSError as exc:
            raise self._journal_error(record, exc) from exc
        except KeyboardInterrupt:
            # The job is paid for and its id is only in memory: write it, and say it out loud.
            self._save_quietly(record)
            raise InterruptedRunError(
                f"Interrupted just after job {job_id} was accepted.",
                charged="maybe",
                run_id=run_id,
                hint=f"Continue with `gflowmusic resume {run_id} --job-id {job_id}`. Do not submit again.",
            ) from None
        self._progress(f"run {run_id}: job {job_id} accepted")
        return self._advance(record, self._clock() + request.timeout, resumed=False)

    def _resume_locked(self, run_id: str, *, timeout: float, job_id: str | None) -> dict[str, Any]:
        record = self._runs.load(run_id)
        state = record.get("state")
        if state in NEVER_SENT:
            raise ConfigurationError(
                f"Run {run_id} was never submitted (state: {state}).",
                hint="Nothing to resume and nothing was charged. Start a new `gflowmusic gen`.",
                run_id=run_id,
            )
        if not is_run_state(state):
            # A hand-edited or damaged journal: no guess about what was sent or charged.
            known = [f"job {record['job_id']}"] if record.get("job_id") else []
            known += [f"clip {t['clip_id']}" for t in record.get("takes", []) if t.get("clip_id")]
            raise ConfigurationError(
                f"Run {run_id} has an unknown state {state!r} in {self._runs.path(run_id)}.",
                charged="maybe",
                run_id=run_id,
                hint=f"Known: {', '.join(known) or 'nothing'}. Fix the journal or check the web UI "
                "(`gflowmusic conversations`). Do not submit again.",
            )
        if state in (RunState.SUBMITTING, RunState.AMBIGUOUS) or (
            job_id is not None and job_id_unproven(record)
        ):
            if job_id is None:
                raise self._ambiguous_error(record)
            record.update(job_id=job_id, job_id_from_user=True, last_event_id=None)
            set_run_state(record, RunState.SUBMITTED)
            record.pop("takes_unconfirmed", None)
            record["warnings"] = [w for w in record.get("warnings", []) if w != STREAM_GONE_WARNING]
            self._runs.save(record)
            self._progress(f"run {run_id}: continuing with job {job_id}")
        elif job_id is not None and job_id != record.get("job_id"):
            raise ConfigurationError(
                f"Run {run_id} already belongs to job {record.get('job_id')}.", run_id=run_id
            )
        return self._advance(record, self._clock() + timeout, resumed=True)

    # -- errors with run context ---------------------------------------------------------

    @staticmethod
    def _ambiguous_hint(run_id: str, running_job_id: str | None) -> str:
        hint = (
            "Do NOT submit again blindly. Look for the new song with `gflowmusic conversations` "
            "or in the web UI. "
        )
        if running_job_id:
            hint += (
                f"A job is running in this conversation now: {running_job_id}. If it is this run's, "
                f"continue with `gflowmusic resume {run_id} --job-id {running_job_id}`."
            )
        else:
            hint += (
                f"If you find its job id, continue with `gflowmusic resume {run_id} --job-id <job_id>`; "
                "finished clips can be fetched with `gflowmusic download <clip_id>`."
            )
        return hint

    def _ambiguous_error(self, record: dict[str, Any]) -> AmbiguousSubmitError:
        """Report an unsettled submission; never guess which job it started."""
        run_id = record["run_id"]
        running: str | None = None
        conversation = record.get("conversation_id")
        if conversation:
            try:
                job = self._client.running_job(conversation)
            except ForbiddenError as exc:
                exc.run_id = run_id
                exc.charged = "maybe"
                raise
            except GFlowMusicError:
                job = None
            running = job["job_id"] if job else None
        return AmbiguousSubmitError(
            f"Run {run_id} was sent, but which job it started (if any) is unknown.",
            run_id=run_id,
            hint=self._ambiguous_hint(run_id, running),
        )

    @staticmethod
    def _journal_error(record: dict[str, Any], exc: OSError) -> JournalError:
        run_id, job_id = record["run_id"], record.get("job_id")
        known = [f"job {job_id}"] if job_id else []
        known += [f"conversation {record['conversation_id']}"] if record.get("conversation_id") else []
        known += [f"clip {t['clip_id']}" for t in record.get("takes", []) if t.get("clip_id")]
        return JournalError(
            f"{type(exc).__name__}: {exc}. Known so far: {', '.join(known) or 'nothing'}.",
            charged="yes" if record.get("takes") else "maybe",
            run_id=run_id,
            hint="Fix the disk problem, then continue with "
            f"`gflowmusic resume {run_id}"
            + (f" --job-id {job_id}`" if job_id else "`")
            + ". Do not submit again.",
        )

    def _save_quietly(self, record: dict[str, Any]) -> None:
        """Save on an error path, where a second failure must not hide the first."""
        with contextlib.suppress(OSError):
            self._save(record)

    @staticmethod
    def _accepted_error(exc: GFlowMusicError, record: dict[str, Any]) -> None:
        """Rewrite *exc* for a run whose job was accepted: running the command again pays twice."""
        run_id = record["run_id"]
        exc.run_id = run_id
        if record.get("state") == RunState.FAILED:
            return  # terminal: there is nothing to resume
        exc.charged = "yes" if record.get("takes") else "maybe"
        resume_hint = f"Continue with `gflowmusic resume {run_id}`. Do not submit again."
        if isinstance(exc, ForbiddenError):
            exc.hint = f"{exc.hint} The run is saved as {run_id}."
        elif isinstance(exc, AuthExpiredError | AuthMissingError):
            exc.hint = f"{exc.hint} Then: {resume_hint}"
        else:
            if exc.next_action in ("retry", "retry_after"):
                exc.next_action = "reconcile"
            exc.hint = resume_hint

    # -- workflow ------------------------------------------------------------------------

    def _advance(self, record: dict[str, Any], deadline: float, *, resumed: bool) -> dict[str, Any]:
        run_id = record["run_id"]
        self._cancel.clear()
        self._fatal = None
        self._early = {}
        self._tried_downloads = set()
        self._workers = []
        try:
            if record["state"] == RunState.SUBMITTED:
                self._stream(record, deadline, resumed=resumed)
            if record["state"] in (RunState.STREAMED, RunState.DONE):
                # Takes known from an earlier attempt (resume) start now, all in parallel.
                self._launch(record)
                self._drain()
                self._poll(record, deadline)
                credits = self._spawn(self._credit_snapshot)
                self._metadata(record)
                self._download(record)
                if any(t.get("status") in USABLE for t in record["takes"]):
                    set_run_state(record, RunState.DONE)
                    self._save(record)
                    try:
                        record["credits_after"] = credits.result()
                    except ForbiddenError:
                        raise  # the account may be blocked: the caller must hear about it
                    except GFlowMusicError:
                        pass
                else:
                    set_run_state(record, RunState.FAILED)
                self._save(record)
            if record["state"] == RunState.FAILED:
                raise GenerationFailedError(self._failure_detail(record))
        except KeyboardInterrupt:
            self._stop_workers()
            self._save_quietly(record)
            raise InterruptedRunError(
                "Interrupted; the run is saved.",
                charged="yes" if record.get("takes") else "maybe",
                run_id=run_id,
                hint=f"Continue with `gflowmusic resume {run_id}`. Do not submit again.",
            ) from None
        except OSError as exc:
            self._stop_workers()
            raise self._journal_error(record, exc) from exc
        except GFlowMusicError as exc:
            self._stop_workers()
            self._save_quietly(record)
            self._accepted_error(exc, record)
            raise
        finally:
            self._stop_workers()
        return summarize(record)

    # -- parallel takes ------------------------------------------------------------------

    def _stop_workers(self) -> None:
        """Abandon running downloads; give them a moment to clean up, then leave them."""
        if any(not f.done() for f in self._workers):
            self._cancel.set()
            wait(self._workers, timeout=STOP_GRACE)

    def _launch(self, record: dict[str, Any]) -> None:
        """Start the early worker of every take that has none yet."""
        for take in record["takes"]:
            key = id(take)
            if key not in self._early and take["status"] == TakeStatus.PENDING:
                self._early[key] = self._spawn(self._early_take, record, take)

    def _drain(self) -> None:
        """Wait for the early workers; an account-level error they met ends the run here."""
        wait(list(self._early.values()))
        self._raise_fatal()

    def _raise_fatal(self) -> None:
        if self._fatal is not None:
            raise self._fatal

    def _early_take(self, record: dict[str, Any], take: dict[str, Any]) -> None:
        """Check one take as soon as it is announced, and download it if it is ready.

        No sleeping and no deadline here: a take that is still generating is left to the
        main thread's polling pass. Errors other than account-level ones are left to that
        pass too, which reports them as it always has.
        """
        try:
            if self._cancel.is_set():
                return
            if take.get("operation_id"):
                status = self._client.song_status(take["operation_id"])
                with self._lock:
                    if take["status"] == TakeStatus.PENDING:
                        self._apply_status(record, take, status)
            elif take["status"] == TakeStatus.PENDING:
                with self._lock:
                    set_take_status(take, TakeStatus.UNKNOWN)
            if take["status"] in USABLE and take.get("clip_id") and self._wants_early_download(record, take):
                self._download_take(record, take)
        except FATAL_ERRORS as exc:
            with self._lock:
                if self._fatal is None:
                    self._fatal = exc
            self._cancel.set()

    @staticmethod
    def _wants_early_download(record: dict[str, Any], take: dict[str, Any]) -> bool:
        """Whether *take* is certain to be among the takes the run downloads.

        The first *limit* takes by index are always among the first *limit* usable ones, so
        downloading them early never fetches a file the final pass would have skipped.
        """
        if not record.get("download", True):
            return False
        limit = record.get("download_limit")
        return limit is None or int(take.get("index") or 0) <= limit

    def _failure_detail(self, record: dict[str, Any]) -> str:
        reasons = [
            f"take {t.get('index')}: {(t.get('error') or {}).get('message') or t.get('status')}"
            for t in record.get("takes", [])
        ]
        reasons += [f"audio request failed: {c}" for c in record.get("failed_calls", [])]
        if record.get("stream_error"):
            reasons.append(f"stream error: {record['stream_error']}")
        return "; ".join(reasons) or "The Producer finished without audio or a reply."

    def _credit_snapshot(self) -> dict[str, Any]:
        return {**self._client.credits(), "fetched_at": now_iso()}

    def _credit_check(self) -> dict[str, Any]:
        """Refuse to submit unless the balance is known and covers a two-take reply."""
        snapshot = self._credit_snapshot()
        remaining = _number(snapshot.get("credits_remaining"))
        if remaining is None:
            raise WireFormatError("The credit balance could not be read, so nothing was submitted.")
        if remaining < MIN_CREDITS:
            raise InsufficientCreditsError(
                f"{remaining:g} credits left; one request can cost up to {MIN_CREDITS}."
            )
        return snapshot

    # -- stream --------------------------------------------------------------------------

    def _stream(self, record: dict[str, Any], deadline: float, *, resumed: bool) -> None:
        failures = 0
        while True:
            finished = False
            try:
                cursor = record.get("last_event_id") or "0"
                for event in self._client.stream_events(record["job_id"], cursor):
                    with self._lock:
                        done = self._on_event(record, event)
                    self._launch(record)
                    self._raise_fatal()
                    if done:
                        finished = True
                        break
                    if self._clock() > deadline:
                        raise TransportTimeoutError(
                            "The Producer was still working when the time limit passed.", next_action="wait"
                        )
            except (NetworkError, TransportTimeoutError):
                self._save(record)
                failures += 1
                if failures > MAX_STREAM_RECONNECTS or self._clock() > deadline:
                    raise
                self._progress(f"progress stream dropped; reconnecting ({failures}/{MAX_STREAM_RECONNECTS})")
                self._sleep(2.0 * failures)
                continue
            except ConfigurationError as exc:
                if exc.status != 404 or not resumed:
                    raise  # a job submitted moments ago: leave it for `resume` to judge
                self._stream_gone(record)
                finished = True
            self._save(record)
            if finished or record.get("producer_complete"):
                break
            failures += 1
            if failures > MAX_STREAM_RECONNECTS or self._clock() > deadline:
                raise NetworkError("The progress stream ended before the Producer finished.")
            self._sleep(2.0 * failures)

        with self._lock:
            if record["takes"]:
                set_run_state(record, RunState.STREAMED)
            elif record.get("takes_unconfirmed"):
                set_run_state(record, RunState.UNCONFIRMED)
                self._progress("the progress stream expired before any take was announced")
            elif record.get("failed_calls") or record.get("stream_error"):
                set_run_state(record, RunState.FAILED)
            elif record.get("producer_text"):
                set_run_state(record, RunState.NEEDS_INPUT)
                self._progress("the Producer replied with text only (no song was generated)")
            else:
                set_run_state(record, RunState.FAILED)
            self._save(record)

    def _stream_gone(self, record: dict[str, Any]) -> None:
        """Settle a run whose progress stream the server no longer has (404 on resume).

        Every later attempt would meet the same 404, so the run must leave ``submitted`` here.
        Keep what the stream had announced, but do not call the take list complete: a take
        announced after the saved cursor would be missing.
        """
        if record.get("producer_complete"):
            return  # every part comes before `complete`: the journal already holds it all
        with self._lock:
            record["takes_unconfirmed"] = True
            if STREAM_GONE_WARNING not in record["warnings"]:
                record["warnings"].append(STREAM_GONE_WARNING)

    def _on_event(self, record: dict[str, Any], event: SSEEvent) -> bool:
        """Fold one stream event into the journal. True means the stream is over.

        The cursor moves only after the event is fully applied, so an interrupt in the middle
        makes the next attempt replay the event instead of skipping half of it.
        """
        done = self._apply_event(record, event)
        if event.id:
            record["last_event_id"] = event.id
        return done

    def _apply_event(self, record: dict[str, Any], event: SSEEvent) -> bool:
        data = event.json()
        if event.event == "part":
            if not isinstance(data, dict) or not isinstance(data.get("part"), dict):
                raise WireFormatError("The progress stream sent a `part` event that is not valid JSON.")
            self._on_part(record, data)
            return False
        data = data if isinstance(data, dict) else {}
        if event.event == "conversation_id":
            if data.get("id"):
                record["conversation_id"] = data["id"]
                self._save(record)
        elif event.event == "generated-title":
            record["conversation_title"] = data.get("title")
        elif event.event == "complete":
            record["producer_complete"] = True
        elif event.event == "error":
            record["stream_error"] = redact(event.data)[:500]
            record["producer_complete"] = True
            return True
        elif event.event == "final":
            record["producer_complete"] = True
            return True
        return False

    def _on_part(self, record: dict[str, Any], data: dict[str, Any]) -> None:
        if data.get("status") != "final":
            return
        part = data["part"]
        kind = part.get("part_kind")
        tool = part.get("tool_name")
        if kind == "tool-call" and tool in SONG_TOOLS:
            if record.get("instrumental") and _as_dict(part.get("args")).get("lyrics_id"):
                warning = "--instrumental was requested, but the Producer attached lyrics to a take."
                if warning not in record["warnings"]:
                    record["warnings"].append(warning)
            self._progress("the Producer requested a song")
        elif kind == "tool-call" and tool in LYRICS_TOOLS:
            self._progress("the Producer is writing lyrics")
            return
        elif kind == "tool-return" and tool in LYRICS_TOOLS:
            content = _as_dict(part.get("content"))
            record["lyrics"] = {k: content.get(k) for k in ("title", "lyrics", "sound_prompt", "lyrics_id")}
        elif kind == "tool-return" and tool in SONG_TOOLS:
            self._add_takes(record, _as_dict(part.get("content")), part.get("content"))
        elif kind == "text":
            texts = record.setdefault("texts", {})
            texts[str(data.get("index"))] = part.get("content")
            ordered = sorted(texts.items(), key=lambda item: _number(item[0]) or 0)
            record["producer_text"] = "\n\n".join(str(text) for _, text in ordered if text)
        else:
            return
        self._save(record)

    def _add_takes(self, record: dict[str, Any], content: dict[str, Any], raw: Any) -> None:
        takes: list[dict[str, Any]] = record["takes"]
        known = False
        pairs = (
            ("a", content.get("operation_id"), content.get("clip_id")),
            ("b", content.get("operation_id_b"), content.get("clip_id_b")),
        )
        for variant, operation_id, clip_id in pairs:
            if not operation_id and not clip_id:
                continue
            known = True
            if any(
                (operation_id and t.get("operation_id") == operation_id)
                or (clip_id and t.get("clip_id") == clip_id)
                for t in takes
            ):
                continue  # a replayed event after a reconnect
            takes.append(
                {
                    "index": len(takes) + 1,
                    "variant": variant,
                    "operation_id": operation_id,
                    "clip_id": clip_id,
                    "title": content.get("title"),
                    "status": TakeStatus.PENDING.value,
                    "download": TakeDownload.NONE.value,
                    "path": None,
                    "error": None,
                }
            )
            self._progress(f"take {len(takes)} queued (clip {clip_id})")
        if not known:
            failed = redact(json.dumps(raw, ensure_ascii=False, default=str))[:300]
            calls = record.setdefault("failed_calls", [])
            if failed not in calls:
                calls.append(failed)

    # -- poll, metadata, download ----------------------------------------------------------

    def _poll(self, record: dict[str, Any], deadline: float) -> None:
        for take in record["takes"]:
            if take["status"] == TakeStatus.PENDING and not take.get("operation_id"):
                set_take_status(take, TakeStatus.UNKNOWN)  # no operation to ask about; the download decides
        pending = [t for t in record["takes"] if t["status"] == TakeStatus.PENDING]
        while pending:
            for take in list(pending):
                if self._clock() > deadline:
                    raise TransportTimeoutError(
                        f"{len(pending)} take(s) were still generating when the time limit passed.",
                        next_action="wait",
                    )
                status = self._client.song_status(take["operation_id"])
                if not self._apply_status(record, take, status):
                    continue
                pending.remove(take)
            if pending:
                self._sleep(POLL_INTERVAL)

    def _apply_status(self, record: dict[str, Any], take: dict[str, Any], status: dict[str, Any]) -> bool:
        """Fold one status answer into *take*; True when the take is settled (and saved)."""
        outcome = operation_outcome(status)
        with self._lock:
            take["progress"] = status.get("progress")
            if outcome == "complete" and (take.get("clip_id") or status.get("clip_id")):
                # The clip id from the stream wins: for an A/B pair the status of operation B
                # has been seen to report variant A's clip id (live, 2026-12-10).
                take["clip_id"] = take.get("clip_id") or status.get("clip_id")
                set_take_status(take, TakeStatus.COMPLETE)
                self._progress(f"take {take['index']} is ready")
            elif outcome == "complete":
                # Finished, yet nothing to download: say so instead of reporting success.
                take["error"] = {
                    "type": "missing-clip-id",
                    "message": f"Operation {take['operation_id']} finished without a clip id.",
                }
                set_take_status(take, TakeStatus.FAILED)
                self._progress(f"take {take['index']} finished without a clip id")
            elif outcome == "failed":
                state = str(status.get("status") or "").lower()
                take["error"] = {
                    "type": status.get("error_type") or state,
                    "message": redact(str(status.get("error_message") or state)),
                }
                set_take_status(take, TakeStatus.FAILED)
                self._progress(f"take {take['index']} failed: {take['error']['type']}")
            else:
                return False
            self._save(record)
            return True

    def _metadata(self, record: dict[str, Any]) -> None:
        wanted = [
            t for t in record["takes"] if t["status"] in USABLE and t.get("clip_id") and "audio_url" not in t
        ]
        if not wanted:
            return
        try:
            clips = self._client.clips([t["clip_id"] for t in wanted])
        except (AuthExpiredError, AuthMissingError, ForbiddenError, RateLimitError):
            raise
        except GFlowMusicError as exc:
            warning = f"Clip metadata could not be read: {exc.detail or exc.title}"
            if warning not in record["warnings"]:
                record["warnings"].append(warning)
            return
        for take in wanted:
            clip = clips.get(take["clip_id"])
            if not isinstance(clip, dict):
                continue
            fields = clip_fields(take["clip_id"], clip)
            fields.pop("clip_id")
            fields.pop("conversation_id")
            fields["title"] = fields["title"] or take.get("title")
            with self._lock:
                take.update(fields)
        self._save(record)

    def _download(self, record: dict[str, Any]) -> None:
        candidates = [t for t in record["takes"] if t["status"] in USABLE and t.get("clip_id")]
        limit = record.get("download_limit")
        if not record.get("download", True):
            chosen = []
        else:
            chosen = candidates if limit is None else candidates[:limit]
        for take in candidates:
            if take not in chosen and take["download"] == TakeDownload.NONE:
                set_take_download(take, TakeDownload.SKIPPED)
        todo = [t for t in chosen if t["clip_id"] not in self._tried_downloads]
        futures = [self._spawn(self._download_take, record, take) for take in todo]
        wait(futures)
        for future in futures:
            future.result()  # an account-level error ends the run; the others are on the take

    def _download_take(self, record: dict[str, Any], take: dict[str, Any]) -> None:
        """Download one take and record the outcome on it. Safe to run in a worker thread."""
        with self._lock:
            if take["clip_id"] in self._tried_downloads:
                return
            self._tried_downloads.add(take["clip_id"])
        audio_format = record["audio_format"]
        existing = Path(take["path"]) if take.get("path") else None
        if existing is not None and existing.is_file() and existing.stat().st_size > 0:
            with self._lock:
                set_take_download(take, TakeDownload.OK)
            return
        name = clip_filename(take.get("title"), take["clip_id"], audio_format)
        destination = Path(record["out_dir"]) / name
        try:
            size = self._client.download(take["clip_id"], audio_format, destination, cancel=self._cancel)
        except FATAL_ERRORS:
            raise
        except DownloadCancelled:
            return  # the run is being abandoned; the take keeps its last journaled state
        except GFlowMusicError as exc:
            # Only what describes this file: the run-level fields come from the summary.
            with self._lock:
                set_take_download(take, TakeDownload.FAILED)
                take["download_error"] = {
                    "title": exc.title,
                    "detail": exc.detail,
                    "status": exc.status,
                    "exit_code": exc.exit_code,
                }
                self._progress(f"take {take['index']}: download failed ({exc.title})")
        except OSError as exc:
            with self._lock:
                set_take_download(take, TakeDownload.FAILED)
                take["download_error"] = {"title": "Could not write the file", "detail": str(exc)}
                self._progress(f"take {take['index']}: could not write {destination}")
        else:
            with self._lock:
                take.update(path=str(destination), bytes=size, format=audio_format)
                set_take_download(take, TakeDownload.OK)
                take.pop("download_error", None)
                self._progress(f"take {take['index']}: saved {destination}")
        self._save(record)
