"""The run and take state machines, written down as transition tables.

A run's ``state`` and a take's ``status`` and ``download`` are plain strings in the journal.
Every change after creation goes through :func:`set_run_state`, :func:`set_take_status` or
:func:`set_take_download`, which check the edge against the tables below. Assigning the same
value again is always allowed.

An undeclared edge is a bug in this program, not in the job: it is reported through
:data:`on_invalid` (a warning by default) and applied anyway, because the journal must keep
following what actually happened to a paid-for job. The test suite turns it into a failure.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable, Mapping
from enum import StrEnum
from typing import Any


class RunState(StrEnum):
    RESERVED = "reserved"  # written, nothing sent
    SUBMITTING = "submitting"  # the POST is in flight (found after a crash: outcome unknown)
    AMBIGUOUS = "ambiguous"  # the POST was sent, its outcome is unknown
    REJECTED = "rejected"  # refused, or stopped before anything was sent: nothing was charged
    SUBMITTED = "submitted"  # a job id is known; the progress stream is not finished
    STREAMED = "streamed"  # the Producer finished and takes are known
    NEEDS_INPUT = "needs_input"  # the Producer replied with text only (a question)
    UNCONFIRMED = "unconfirmed"  # the stream expired before any take was announced
    DONE = "done"  # takes were polled and the requested downloads attempted
    FAILED = "failed"  # the job produced no usable take


class TakeStatus(StrEnum):
    PENDING = "pending"  # announced, still generating
    COMPLETE = "complete"  # the operation finished with a clip id
    FAILED = "failed"  # the operation failed, or finished without a clip id
    UNKNOWN = "unknown"  # no operation id to ask about: the download decides


class TakeDownload(StrEnum):
    NONE = "none"  # not attempted yet
    OK = "ok"  # the file is on disk
    FAILED = "failed"  # the last attempt failed; resume tries again
    SKIPPED = "skipped"  # not wanted (--no-download or beyond --download-limit)


R, T, D = RunState, TakeStatus, TakeDownload

RUN_TRANSITIONS: Mapping[RunState, frozenset[RunState]] = {
    R.RESERVED: frozenset({R.SUBMITTING}),
    R.SUBMITTING: frozenset({R.AMBIGUOUS, R.REJECTED, R.SUBMITTED}),  # → submitted also via --job-id
    R.AMBIGUOUS: frozenset({R.SUBMITTED}),  # resume --job-id
    # `start` reuses a rejected run id by writing a fresh record: a creation, not an edge.
    R.REJECTED: frozenset(),
    R.SUBMITTED: frozenset({R.STREAMED, R.UNCONFIRMED, R.NEEDS_INPUT, R.FAILED}),
    R.STREAMED: frozenset({R.DONE, R.FAILED}),
    R.NEEDS_INPUT: frozenset(),
    # Only while the job id is unproven (see runs.job_id_unproven): resume --job-id.
    R.UNCONFIRMED: frozenset({R.SUBMITTED}),
    R.DONE: frozenset(),  # resume retries downloads and assigns `done` again
    R.FAILED: frozenset(),
}

TAKE_STATUS_TRANSITIONS: Mapping[TakeStatus, frozenset[TakeStatus]] = {
    T.PENDING: frozenset({T.COMPLETE, T.FAILED, T.UNKNOWN}),
    T.COMPLETE: frozenset(),
    T.FAILED: frozenset(),
    T.UNKNOWN: frozenset(),
}

TAKE_DOWNLOAD_TRANSITIONS: Mapping[TakeDownload, frozenset[TakeDownload]] = {
    D.NONE: frozenset({D.OK, D.FAILED, D.SKIPPED}),
    D.FAILED: frozenset({D.OK}),  # resume retries it
    D.OK: frozenset({D.FAILED}),  # resume downloads again when the saved file was deleted
    D.SKIPPED: frozenset(),
}

#: Run states in which the submit request never left this machine.
NEVER_SENT = frozenset({R.RESERVED, R.REJECTED})
#: Run states `resume` lists and continues (a `done` run with a failed download is listed too).
UNFINISHED_STATES = frozenset({R.SUBMITTING, R.AMBIGUOUS, R.SUBMITTED, R.STREAMED})
#: Take statuses whose clip is worth downloading.
USABLE = frozenset({T.COMPLETE, T.UNKNOWN})


def is_run_state(value: Any) -> bool:
    return value in {state.value for state in RunState}


class InvalidTransitionWarning(RuntimeWarning):
    """An assignment took an edge the tables do not declare."""


def _warn(message: str) -> None:
    warnings.warn(message, InvalidTransitionWarning, stacklevel=4)


#: Called with a description of every undeclared edge. Tests replace it to fail.
on_invalid: Callable[[str], None] = _warn


def _move(
    holder: dict[str, Any],
    field: str,
    new: StrEnum,
    table: Mapping[Any, frozenset[Any]],
) -> None:
    old = holder.get(field)
    if old != new:
        kind = type(new)
        try:
            allowed = new in table[kind(old)]
        except ValueError:  # not a known value (a hand-edited journal)
            allowed = False
        if not allowed:
            on_invalid(f"undeclared {field} transition {old!r} → {new.value!r}")
    holder[field] = new.value  # the journal holds plain strings


def set_run_state(record: dict[str, Any], new: RunState) -> None:
    _move(record, "state", new, RUN_TRANSITIONS)


def set_take_status(take: dict[str, Any], new: TakeStatus) -> None:
    _move(take, "status", new, TAKE_STATUS_TRANSITIONS)


def set_take_download(take: dict[str, Any], new: TakeDownload) -> None:
    _move(take, "download", new, TAKE_DOWNLOAD_TRANSITIONS)


FAILED_OPERATION_STATUSES = frozenset(
    {"failed", "failure", "error", "errored", "cancelled", "canceled", "rejected", "timeout", "timed_out"}
)


def operation_outcome(status: Mapping[str, Any]) -> str | None:
    """Classify one ``/song/status`` answer: ``"complete"``, ``"failed"``, or None while it runs."""
    state = str(status.get("status") or "").lower()
    if state == "complete":
        return "complete"
    if state in FAILED_OPERATION_STATUSES or status.get("error_type"):
        return "failed"
    return None
