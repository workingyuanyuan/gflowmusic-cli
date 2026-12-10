import warnings

import pytest

from gflowmusic_cli import states
from gflowmusic_cli.errors import ConfigurationError
from gflowmusic_cli.runs import Runner, clip_fields
from gflowmusic_cli.states import (
    RUN_TRANSITIONS,
    TAKE_DOWNLOAD_TRANSITIONS,
    TAKE_STATUS_TRANSITIONS,
    InvalidTransitionWarning,
    RunState,
    TakeDownload,
    TakeStatus,
    operation_outcome,
    set_run_state,
    set_take_download,
    set_take_status,
)

TABLES = [
    (RunState, RUN_TRANSITIONS, RunState.RESERVED),
    (TakeStatus, TAKE_STATUS_TRANSITIONS, TakeStatus.PENDING),
    (TakeDownload, TAKE_DOWNLOAD_TRANSITIONS, TakeDownload.NONE),
]


@pytest.mark.parametrize(("kind", "table", "start"), TABLES)
def test_every_value_has_a_row_and_is_reachable(kind, table, start):
    assert set(table) == set(kind)
    assert all(target in kind for targets in table.values() for target in targets)
    reached, todo = {start}, [start]
    while todo:
        for target in table[todo.pop()] - reached:
            reached.add(target)
            todo.append(target)
    assert reached == set(kind)


def test_a_declared_edge_is_quiet_and_stores_a_plain_string(transitions):
    record = {"state": "submitted"}
    set_run_state(record, RunState.STREAMED)
    set_run_state(record, RunState.STREAMED)  # the same value again is always allowed
    assert record["state"] == "streamed" and type(record["state"]) is str
    assert transitions == []


def test_an_undeclared_edge_is_reported_and_still_applied(transitions):
    take = {"status": "complete", "download": "skipped"}
    set_take_status(take, TakeStatus.PENDING)
    set_take_download(take, TakeDownload.OK)
    record = {"state": "bogus"}
    set_run_state(record, RunState.DONE)
    assert (take["status"], take["download"], record["state"]) == ("pending", "ok", "done")
    assert transitions == [
        "undeclared status transition 'complete' → 'pending'",
        "undeclared download transition 'skipped' → 'ok'",
        "undeclared state transition 'bogus' → 'done'",
    ]
    transitions.clear()


def test_outside_the_tests_an_undeclared_edge_is_a_warning(monkeypatch):
    monkeypatch.setattr(states, "on_invalid", states._warn)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        set_run_state({"state": "done"}, RunState.SUBMITTED)
    assert [w.category for w in caught] == [InvalidTransitionWarning]


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        ({"status": "COMPLETE", "error_type": "late"}, "complete"),
        ({"status": "timed_out"}, "failed"),
        ({"status": "running", "error_type": "quota"}, "failed"),
        ({"status": "running"}, None),
        ({}, None),
    ],
)
def test_operation_outcome(status, outcome):
    assert operation_outcome(status) == outcome


def test_clip_metadata_never_overwrites_a_state_field():
    # `_metadata` folds these fields into a take with a plain update, past the tables.
    assert {"status", "download", "path"}.isdisjoint(clip_fields("clip", {}))


def test_resume_refuses_a_journal_with_an_unknown_state(runner: Runner, runs, fake):
    runs.create({"run_id": "odd", "state": "half-done", "job_id": "job-9", "takes": [{"clip_id": "c1"}]})
    with pytest.raises(ConfigurationError) as caught:
        runner.resume("odd")
    assert caught.value.charged == "maybe"
    assert "job job-9, clip c1" in caught.value.hint
    assert fake.requests == []
