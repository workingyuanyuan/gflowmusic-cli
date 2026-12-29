import http.server
import json
import stat
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, Future
from pathlib import Path

import httpx
import pytest
from conftest import CLIP_A, CLIP_B, CONVERSATION, OP_A, OP_B, part, song_return, sse

from gflowmusic_cli.client import FlowMusicClient
from gflowmusic_cli.errors import (
    AmbiguousSubmitError,
    ConfigurationError,
    ForbiddenError,
    GenerationFailedError,
    InsufficientCreditsError,
    InterruptedRunError,
    JournalError,
    NetworkError,
    RateLimitError,
    RunBusyError,
    TransportTimeoutError,
    WireFormatError,
)
from gflowmusic_cli.runs import POLL_INTERVAL, Runner, RunRequest, clip_filename, conversation_body
from gflowmusic_cli.states import TakeDownload, TakeStatus

_REAL_HTTP_HANDLE_REQUEST = httpx.HTTPTransport.handle_request


def request(tmp_path: Path, **overrides) -> RunRequest:
    fields = dict(
        kind="gen",
        prompt="Upbeat indie pop song about a paper boat",
        model="Lyria 3.5",
        audio_format="mp3",
        out_dir=str(tmp_path / "out"),
    )
    fields.update(overrides)
    return RunRequest(**fields)


def test_two_takes_end_to_end(runner, fake, runs, tmp_path):
    summary = runner.start(request(tmp_path))

    assert summary["status"] == "ok"
    assert fake.submits == 1
    assert summary["job_id"] == "job-1"
    assert summary["conversation_id"] == CONVERSATION
    assert summary["conversation_title"] == "Paper Boat Indie Pop"
    assert summary["producer_text"].startswith("I cooked up two contrasting takes")
    assert [(t["operation_id"], t["clip_id"], t["status"]) for t in summary["takes"]] == [
        (OP_A, CLIP_A, "complete"),
        (OP_B, CLIP_B, "complete"),
    ]
    # both takes are titled "Paper Boat": the clip id keeps the files apart
    names = sorted(Path(p).name for p in summary["files"])
    assert names == ["Paper-Boat-baba55e9.mp3", "Paper-Boat-fd2d7222.mp3"]
    assert all(Path(p).read_bytes().startswith(b"ID3") for p in summary["files"])
    take = summary["takes"][0]
    assert (take["duration_s"], take["lyrics"], take["sound_prompt"]) == (
        176.94,
        "[Verse 1]\nla la",
        "indie pop",
    )
    assert summary["credits"]["before"]["credits_remaining"] == 9000
    assert summary["charged"] == "yes" and summary["next_action"] == "none"

    record = runs.load(summary["run_id"])
    assert record["state"] == "done" and record["last_event_id"] == "1796003058147-2"
    assert stat.S_IMODE(runs.path(summary["run_id"]).stat().st_mode) == 0o600
    assert runs.unfinished() == []


def test_request_body_matches_the_captured_shape(tmp_path):
    body = conversation_body(request(tmp_path, model="Lyria 3 Pro"))
    assert body["parts"] == [
        {"content": "Upbeat indie pop song about a paper boat", "part_kind": "user-prompt"}
    ]
    assert body["model_name"] == "producer:standard" and body["mode"] == "standard"
    context = body["client_context"]
    assert context["selected_model"] == "Lyria 3 Pro"
    assert context["current_song_id"] is None and context["song_queue"] == []
    assert context["clarifying_questions"] == {
        "supports_question_options": False,
        "supports_multi_question_options": False,
    }
    assert "conversation_id" not in body

    follow = conversation_body(
        request(tmp_path, kind="follow", conversation_id=CONVERSATION, current_clip_id=CLIP_A)
    )
    assert follow["conversation_id"] == CONVERSATION
    assert follow["client_context"]["current_song_id"] == CLIP_A
    assert follow["client_context"]["song_queue"] == [{"id": CLIP_A}]


def test_question_instead_of_a_song(runner, fake, runs, tmp_path):
    fake.streams = [
        sse(
            ("begin", {}),
            ("conversation_id", {"id": "conv-9"}),
            part(1, "text", content="Do you want vocals?"),
            ("complete", {}),
            ("final", {}),
        )
    ]
    summary = runner.start(request(tmp_path))
    assert summary["status"] == "needs_input"
    assert summary["question"] == "Do you want vocals?"
    assert summary["takes"] == [] and summary["files"] == []
    assert summary["next_action"] == "fix_input"
    assert "gflowmusic follow conv-9" in summary["remediation_hint"]
    assert runs.load(summary["run_id"])["state"] == "needs_input"
    assert fake.count("GET", "/download/audio") == 0
    # asking again does not submit again
    assert runner.resume(summary["run_id"])["status"] == "needs_input"
    assert fake.submits == 1


def test_one_failed_take_is_partial(runner, fake, tmp_path):
    fake.op_status[OP_B] = [{"status": "failed", "error_type": "safety", "error_message": "blocked"}]
    summary = runner.start(request(tmp_path))
    assert summary["status"] == "partial" and summary["next_action"] == "reconcile"
    assert [t["status"] for t in summary["takes"]] == ["complete", "failed"]
    assert summary["takes"][1]["error"] == {"type": "safety", "message": "blocked"}
    assert len(summary["files"]) == 1


def test_all_takes_failed_is_an_error_and_stays_failed(runner, fake, runs, tmp_path):
    fake.op_status[OP_A] = [{"status": "error", "error_type": "internal"}]
    fake.op_status[OP_B] = [{"status": "queued", "error_type": "quota", "error_message": "nope"}]
    with pytest.raises(GenerationFailedError) as info:
        runner.start(request(tmp_path))
    assert info.value.exit_code == 31 and info.value.run_id
    assert "take 2: nope" in info.value.detail
    assert runs.load(info.value.run_id)["state"] == "failed"
    with pytest.raises(GenerationFailedError):
        runner.resume(info.value.run_id)
    assert fake.submits == 1


def test_polls_until_complete(runner, fake, tmp_path):
    fake.op_status[OP_A] = [
        {"status": "queued", "progress": 0},
        {"status": "running", "progress": 50},
        {"status": "complete"},
    ]
    summary = runner.start(request(tmp_path))
    assert summary["status"] == "ok"
    assert fake.count("GET", OP_A) == 3


def test_download_limit_lists_every_billed_take(runner, fake, tmp_path):
    summary = runner.start(request(tmp_path, download_limit=1))
    assert summary["status"] == "ok"
    assert [t["download"] for t in summary["takes"]] == ["ok", "skipped"]
    assert len(summary["files"]) == 1 and len(summary["takes"]) == 2
    assert fake.count("GET", f"/download/audio/{CLIP_B}") == 0


def test_no_download(runner, fake, tmp_path):
    summary = runner.start(request(tmp_path, download=False))
    assert summary["status"] == "ok" and summary["files"] == []
    assert fake.count("GET", CLIP_A) == 0
    assert summary["takes"][0]["audio_url"].endswith(f"{CLIP_A}.m4a")


def test_insufficient_credits_submits_nothing(runner, fake, runs, tmp_path):
    fake.credits = 7
    with pytest.raises(InsufficientCreditsError) as info:
        runner.start(request(tmp_path))
    assert info.value.exit_code == 37 and info.value.charged == "no"
    assert fake.submits == 0 and runs.all() == []


def test_ambiguous_submit_is_journaled_and_never_resubmitted(runner, fake, runs, tmp_path):
    fake.on_submit = lambda _r: httpx.Response(500)
    with pytest.raises(AmbiguousSubmitError) as info:
        runner.start(request(tmp_path, run_id="night-song"))
    assert info.value.run_id == "night-song"
    assert runs.load("night-song")["state"] == "ambiguous"
    assert [r["run_id"] for r in runs.unfinished()] == ["night-song"]

    fake.on_submit = None
    with pytest.raises(AmbiguousSubmitError):  # same run id again: resumes, cannot recover, no POST
        runner.start(request(tmp_path, run_id="night-song"))
    with pytest.raises(AmbiguousSubmitError):
        runner.resume("night-song")
    assert fake.submits == 1


def test_ambiguous_follow_never_adopts_a_job_by_itself(runner, fake, runs, tmp_path):
    fake.on_submit = lambda _r: httpx.Response(504)
    with pytest.raises(AmbiguousSubmitError) as info:
        runner.start(request(tmp_path, kind="follow", conversation_id=CONVERSATION))
    run_id = info.value.run_id
    assert f"gflowmusic resume {run_id} --job-id <job_id>" in info.value.hint

    # Some job runs in that conversation now. It may be ours, or a later request's.
    fake.running_job = {"job_id": "job-found", "status": "running"}
    with pytest.raises(AmbiguousSubmitError) as info:
        runner.resume(run_id)
    assert info.value.run_id == run_id and info.value.charged == "maybe"
    assert f"gflowmusic resume {run_id} --job-id job-found" in info.value.hint
    assert runs.load(run_id)["state"] == "ambiguous" and fake.stream_cursors == []

    summary = runner.resume(run_id, job_id="job-found")  # the caller vouches for it
    assert summary["status"] == "ok" and summary["job_id"] == "job-found"
    assert fake.submits == 1 and fake.stream_cursors == ["0"]
    with pytest.raises(ConfigurationError):
        runner.resume(run_id, job_id="another-job")


def test_failed_lookup_on_an_ambiguous_run_keeps_the_run_context(runner, fake, tmp_path):
    fake.on_submit = lambda _r: httpx.Response(504)
    with pytest.raises(AmbiguousSubmitError) as info:
        runner.start(request(tmp_path, kind="follow", conversation_id=CONVERSATION))
    run_id = info.value.run_id
    fake.overrides[("GET", f"/__api/conversations/{CONVERSATION}/running-job")] = lambda _r: httpx.Response(
        503
    )
    with pytest.raises(AmbiguousSubmitError) as info:
        runner.resume(run_id)
    assert (info.value.run_id, info.value.charged, info.value.retryable) == (run_id, "maybe", False)
    fake.overrides[("GET", f"/__api/conversations/{CONVERSATION}/running-job")] = lambda _r: httpx.Response(
        403
    )
    with pytest.raises(ForbiddenError) as info:
        runner.resume(run_id)
    assert (info.value.run_id, info.value.charged) == (run_id, "maybe")


def test_rejected_submit_is_not_charged_and_cannot_resume(runner, fake, runs, tmp_path):
    fake.on_submit = lambda _r: httpx.Response(429)
    with pytest.raises(Exception) as info:
        runner.start(request(tmp_path))
    assert info.value.exit_code == 40 and info.value.charged == "no"
    assert runs.load(info.value.run_id)["state"] == "rejected"
    with pytest.raises(ConfigurationError):
        runner.resume(info.value.run_id)
    assert runs.unfinished() == []


def test_reusing_a_run_id_never_submits_twice(runner, fake, tmp_path):
    first = runner.start(request(tmp_path, run_id="demo"))
    second = runner.start(request(tmp_path, run_id="demo", prompt="something else entirely"))
    assert fake.submits == 1
    assert second["files"] == first["files"] and second["effective_prompt"] == first["effective_prompt"]


def test_invalid_run_id(runner, fake, tmp_path):
    with pytest.raises(ConfigurationError):
        runner.start(request(tmp_path, run_id="../escape"))
    assert fake.submits == 0


def test_dropped_stream_reconnects_from_the_last_event(runner, fake, tmp_path):
    head = sse(("begin", {}), ("conversation_id", {"id": "conv-1"}), song_return(1, OP_A, CLIP_A))
    tail = (
        # the server replays the take it already sent, then continues
        "id: 3-0\nevent: part\ndata: " + head.split("data: ")[3].split("\n")[0] + "\n\n"
        "id: 4-0\nevent: part\ndata: "
        + sse(song_return(1, OP_B, CLIP_B)).split("data: ")[1].split("\n")[0]
        + "\n\nid: 5-0\nevent: complete\ndata: {}\n\nid: 6-0\nevent: final\ndata: {}\n\n"
    )
    fake.streams = [head, tail]
    summary = runner.start(request(tmp_path))
    assert fake.stream_cursors == ["0", "3-0"]
    assert [t["clip_id"] for t in summary["takes"]] == [CLIP_A, CLIP_B]  # no duplicate
    assert fake.submits == 1


def test_stream_that_keeps_dying_is_resumable(runner, fake, runs, tmp_path):
    def drop(request):
        raise httpx.ReadError("reset", request=request)

    fake.overrides[("GET", "/__api/messages/job-1/stream")] = drop
    with pytest.raises(NetworkError) as info:
        runner.start(request(tmp_path))
    error = info.value
    # "retry" would invite a second paid submission; the caller must resume instead
    assert error.next_action == "reconcile" and error.retryable is False and error.charged == "maybe"
    assert f"gflowmusic resume {error.run_id}" in error.hint
    assert runs.load(error.run_id)["state"] == "submitted"
    assert fake.count("GET", "/stream") == 4

    del fake.overrides[("GET", "/__api/messages/job-1/stream")]
    summary = runner.resume(error.run_id)
    assert summary["status"] == "ok" and fake.submits == 1


def _slow_runner(client, runs):
    """A runner whose clock only moves when it sleeps: 400 s per poll interval."""
    now = [0.0]
    return Runner(client, runs, sleep=lambda _s: now.__setitem__(0, now[0] + 400), clock=lambda: now[0])


def test_wait_deadline_then_resume(client, fake, runs, tmp_path):
    fake.op_status[OP_A] = [{"status": "running"}]
    with pytest.raises(TransportTimeoutError) as info:
        _slow_runner(client, runs).start(request(tmp_path, timeout=600))
    error = info.value
    assert (error.exit_code, error.next_action, error.charged) == (44, "wait", "yes")
    assert error.retryable is False and f"gflowmusic resume {error.run_id}" in error.hint
    record = runs.load(error.run_id)
    assert record["state"] == "streamed"
    assert [t["status"] for t in record["takes"]] == ["pending", "complete"]

    fake.op_status[OP_A] = [{"status": "complete"}]
    summary = Runner(client, runs, sleep=lambda _s: None).resume(error.run_id)
    assert summary["status"] == "ok" and len(summary["files"]) == 2
    assert fake.submits == 1


def test_timeout_bounds_a_stream_that_never_stops_talking(client, fake, runs, tmp_path):
    chatter = sse(("begin", {}), *[part(i, "text", content=f"thinking {i}") for i in range(1, 50)])
    fake.streams = [chatter]
    ticks = iter(range(0, 10_000, 100))  # every look at the clock costs 100 s
    busy = Runner(client, runs, sleep=lambda _s: None, clock=lambda: next(ticks))
    with pytest.raises(TransportTimeoutError) as info:
        busy.start(request(tmp_path, timeout=600))
    assert info.value.next_action == "wait" and info.value.charged == "maybe"
    assert fake.count("GET", "/stream") == 1  # it stopped reading; it did not reconnect
    assert runs.load(info.value.run_id)["state"] == "submitted"


def test_failed_download_is_partial_and_resume_retries_it(runner, fake, runs, tmp_path):
    fake.download_statuses[CLIP_B] = [500, 500, 500, 200]
    summary = runner.start(request(tmp_path))
    assert summary["status"] == "partial"
    assert [t["download"] for t in summary["takes"]] == ["ok", "failed"]
    assert summary["takes"][1]["download_error"]["exit_code"] == 42
    assert [r["run_id"] for r in runs.unfinished()] == [summary["run_id"]]

    again = runner.resume(summary["run_id"])
    assert again["status"] == "ok" and len(again["files"]) == 2
    assert fake.count("GET", CLIP_A) == 1  # the file that exists is not fetched again
    assert fake.submits == 1 and runs.unfinished() == []


def test_resume_fetches_a_deleted_file_again_and_reports_a_failure(runner, fake, runs, tmp_path):
    summary = runner.start(request(tmp_path))
    Path(summary["files"][0]).unlink()
    fake.download_statuses[CLIP_A] = [500]
    again = runner.resume(summary["run_id"])
    assert again["status"] == "partial"
    assert [t["download"] for t in again["takes"]] == ["failed", "ok"]
    assert fake.submits == 1


def test_a_take_without_an_operation_id_is_downloaded_as_unknown(runner, fake, tmp_path):
    fake.streams = [
        sse(("conversation_id", {"id": CONVERSATION}), song_return(1, None, CLIP_A), ("final", {}))
    ]
    summary = runner.start(request(tmp_path))
    assert summary["status"] == "ok"
    assert [(t["status"], t["download"]) for t in summary["takes"]] == [("unknown", "ok")]
    assert not any("song-status" in r.url.path for r in fake.requests)


def test_instrumental_warning_when_lyrics_are_attached(runner, fake, tmp_path):
    summary = runner.start(request(tmp_path, instrumental=True))
    assert summary["warnings"] == [
        "--instrumental was requested, but the Producer attached lyrics to a take."
    ]


def test_audio_request_without_ids_fails_the_run(runner, fake, tmp_path):
    failed = part(
        1, "tool-return", tool_name="audio__create_song", content={"status": "error", "detail": "x"}
    )
    fake.streams = [sse(("conversation_id", {"id": "c"}), failed, ("complete", {}), ("final", {}))]
    with pytest.raises(GenerationFailedError) as info:
        runner.start(request(tmp_path))
    assert "audio request failed" in info.value.detail


def test_stream_error_event_without_takes(runner, fake, tmp_path):
    fake.streams = [sse(("begin", {}), ("error", {"message": "boom"}))]
    with pytest.raises(GenerationFailedError) as info:
        runner.start(request(tmp_path))
    assert "boom" in info.value.detail


def test_interrupt_while_waiting_saves_the_run(client, fake, runs, tmp_path):
    def interrupt(_seconds):
        raise KeyboardInterrupt

    fake.op_status[OP_A] = [{"status": "running"}]
    with pytest.raises(InterruptedRunError) as info:
        Runner(client, runs, sleep=interrupt).start(request(tmp_path))
    assert info.value.exit_code == 130 and info.value.charged == "yes"
    assert runs.load(info.value.run_id)["state"] == "streamed"


def test_latest_clip_for_conversation(runner, runs, tmp_path):
    runner.start(request(tmp_path))
    assert runs.latest_clip_for_conversation(CONVERSATION) == CLIP_A
    assert runs.latest_clip_for_conversation("other") is None


def test_clip_filename():
    assert clip_filename("Paper Boat!", CLIP_A, "wav") == "Paper-Boat-baba55e9.wav"
    assert clip_filename("紙船 之歌", CLIP_A, "mp3") == "紙船-之歌-baba55e9.mp3"
    assert clip_filename("../../etc/passwd", CLIP_A, "mp3") == "etc-passwd-baba55e9.mp3"
    assert clip_filename(None, CLIP_A, "m4a") == "clip-baba55e9.m4a"


# -- regressions from the code review ------------------------------------------------------


def test_interrupt_inside_an_ab_event_replays_the_whole_event(client, fake, runs, tmp_path):
    """Ctrl-C after take A of an A/B pair must not move the cursor past take B."""
    fake.op_clips["op-b2"] = "clipb2000-b"
    fake.streams = [
        sse(
            ("conversation_id", {"id": "conv-1"}),
            song_return(1, OP_A, CLIP_A, operation_id_b="op-b2", clip_id_b="clipb2000-b"),
            ("complete", {}),
            ("final", {}),
        )
    ]

    def interrupt_after_first_take(message):
        if message.startswith("take 1 queued"):
            raise KeyboardInterrupt

    with pytest.raises(InterruptedRunError) as info:
        Runner(client, runs, progress=interrupt_after_first_take, sleep=lambda _s: None).start(
            request(tmp_path)
        )
    record = runs.load(info.value.run_id)
    assert [t["clip_id"] for t in record["takes"]] == [CLIP_A]
    assert record["last_event_id"] == "1-0"  # the event before the half-applied one

    summary = Runner(client, runs, sleep=lambda _s: None).resume(info.value.run_id)
    assert fake.stream_cursors == ["0", "1-0"]
    assert [t["clip_id"] for t in summary["takes"]] == [CLIP_A, "clipb2000-b"]
    assert fake.submits == 1


def test_a_run_is_worked_on_by_one_process_at_a_time(runner, fake, runs, tmp_path):
    with runs.lock("demo"):  # another process holds the run (flock is per open file)
        with pytest.raises(RunBusyError) as info:
            runner.start(request(tmp_path, run_id="demo"))
        assert info.value.next_action == "wait" and info.value.retryable is False
        with pytest.raises(RunBusyError):
            runner.resume("demo")
    assert fake.submits == 0 and fake.requests == []
    assert runner.start(request(tmp_path, run_id="demo"))["status"] == "ok"


def test_rate_limit_after_acceptance_never_says_retry(runner, fake, tmp_path):
    fake.overrides[("GET", f"/__api/audio-create-song-status/{OP_A}")] = lambda _r: httpx.Response(
        429, headers={"retry-after": "20"}
    )
    with pytest.raises(RateLimitError) as info:
        runner.start(request(tmp_path))
    error = info.value
    assert (error.exit_code, error.next_action, error.retryable) == (40, "reconcile", False)
    assert error.retry_after == 20.0 and error.charged == "yes"
    assert f"gflowmusic resume {error.run_id}" in error.hint


def test_journal_failure_after_acceptance_reports_the_job_id(runner, fake, runs, tmp_path, monkeypatch):
    real_save = runs.save

    def failing_save(record):
        if record["state"] == "submitted":
            raise OSError(28, "No space left on device")
        real_save(record)

    monkeypatch.setattr(runs, "save", failing_save)
    with pytest.raises(JournalError) as info:
        runner.start(request(tmp_path, run_id="full-disk"))
    error = info.value
    assert "job job-1" in error.detail and error.run_id == "full-disk"
    assert (error.charged, error.next_action, error.retryable) == ("maybe", "reconcile", False)
    assert "gflowmusic resume full-disk --job-id job-1" in error.hint

    monkeypatch.setattr(runs, "save", real_save)
    summary = runner.resume("full-disk", job_id="job-1")  # the journal still says "submitting"
    assert summary["status"] == "ok" and fake.submits == 1


def test_nothing_is_sent_when_the_journal_cannot_be_written(runner, fake, runs, tmp_path, monkeypatch):
    def no_disk(_record):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(runs, "create", no_disk)
    with pytest.raises(JournalError) as info:
        runner.start(request(tmp_path))
    assert fake.submits == 0
    assert info.value.charged == "no" and "Nothing was submitted" in info.value.hint


def test_malformed_take_event_is_a_wire_error_not_a_question(runner, fake, runs, tmp_path):
    fake.streams = [
        sse(("conversation_id", {"id": "c"}))
        + 'id: 2-0\nevent: part\ndata: {"index": 1, "status": "final", "part": {"tool_na\n\n'
        + "id: 3-0\nevent: part\ndata: "
        + sse(part(2, "text", content="Enjoy!")).split("data: ")[1].split("\n")[0]
        + "\n\nid: 4-0\nevent: final\ndata: {}\n\n"
    ]
    with pytest.raises(WireFormatError) as info:
        runner.start(request(tmp_path))
    assert (info.value.exit_code, info.value.charged) == (43, "maybe")
    record = runs.load(info.value.run_id)
    assert record["state"] == "submitted" and record["last_event_id"] == "1-0"


def test_take_followed_by_a_producer_error_is_partial(runner, fake, tmp_path):
    fake.streams = [
        sse(
            ("conversation_id", {"id": "c"}),
            song_return(1, OP_A, CLIP_A),
            ("error", {"message": "tool crashed"}),
        )
    ]
    summary = runner.start(request(tmp_path))
    assert summary["status"] == "partial" and len(summary["files"]) == 1
    assert any("tool crashed" in warning for warning in summary["warnings"])


@pytest.mark.parametrize(
    "data", [{}] + [{"credits_remaining": b} for b in (None, "lots", "NaN", "Infinity", "-inf")]
)
def test_unreadable_balance_submits_nothing(runner, fake, runs, tmp_path, data):
    fake.overrides[("GET", "/__api/billing/credits")] = lambda _r: httpx.Response(200, json={"data": data})
    with pytest.raises(WireFormatError) as info:
        runner.start(request(tmp_path))
    assert info.value.exit_code == 43 and fake.submits == 0 and runs.all() == []


def test_403_on_the_final_balance_is_reported_with_the_finished_run(runner, fake, runs, tmp_path):
    answers = [httpx.Response(200, json={"data": {"credits_remaining": 9000}}), httpx.Response(403)]
    fake.overrides[("GET", "/__api/billing/credits")] = lambda _r: answers.pop(0)
    with pytest.raises(ForbiddenError) as info:
        runner.start(request(tmp_path))
    error = info.value
    assert (error.exit_code, error.next_action, error.charged) == (10, "none", "yes")
    record = runs.load(error.run_id)
    assert record["state"] == "done" and all(t["download"] == "ok" for t in record["takes"])
    assert f"saved as {error.run_id}" in error.hint


def test_stream_gone_on_resume_but_takes_are_known(client, fake, runs, tmp_path):
    head = sse(("conversation_id", {"id": "c"}), song_return(1, OP_A, CLIP_A))
    fake.streams = [head]
    with pytest.raises(NetworkError) as info:  # the stream keeps ending early
        Runner(client, runs, sleep=lambda _s: None).start(request(tmp_path))
    fake.overrides[("GET", "/__api/messages/job-1/stream")] = lambda _r: httpx.Response(404)
    summary = Runner(client, runs, sleep=lambda _s: None).resume(info.value.run_id)
    # The audio is fetched, but a take announced after the cursor could be missing: not "ok".
    assert summary["status"] == "partial" and len(summary["files"]) == 1
    assert "no longer available" in summary["warnings"][0]
    assert "could not be confirmed" in summary["remediation_hint"]


def _gone(_request):
    return httpx.Response(404)


def test_stream_gone_before_any_take_leaves_submitted_for_good(client, fake, runs, tmp_path):
    fake.streams = [sse(("conversation_id", {"id": "c"}))]  # ends early, every time
    with pytest.raises(NetworkError) as info:
        Runner(client, runs, sleep=lambda _s: None).start(request(tmp_path))
    run_id = info.value.run_id
    fake.overrides[("GET", "/__api/messages/job-1/stream")] = _gone

    summary = Runner(client, runs, sleep=lambda _s: None).resume(run_id)
    # Not "failed": the job may have made songs that were announced after the cursor.
    assert (summary["status"], summary["charged"], summary["next_action"]) == (
        "partial",
        "maybe",
        "reconcile",
    )
    assert summary["takes"] == [] and "conversation c" in summary["remediation_hint"]
    assert runs.load(run_id)["state"] == "unconfirmed" and runs.unfinished() == []

    streams = fake.count("GET", "/stream")
    again = Runner(client, runs, sleep=lambda _s: None).resume(run_id)
    assert again["status"] == "partial" and fake.count("GET", "/stream") == streams  # settled, no loop
    assert fake.submits == 1


def test_stream_gone_after_complete_keeps_the_question(client, fake, runs, tmp_path):
    fake.streams = [sse(("conversation_id", {"id": "c"}))]
    with pytest.raises(NetworkError) as info:
        Runner(client, runs, sleep=lambda _s: None).start(request(tmp_path))
    run_id = info.value.run_id
    record = runs.load(run_id)  # as an interrupt just after `complete` leaves it
    record.update(producer_complete=True, producer_text="Shall I record it?")
    runs.save(record)
    fake.overrides[("GET", "/__api/messages/job-1/stream")] = _gone

    summary = Runner(client, runs, sleep=lambda _s: None).resume(run_id)
    assert summary["status"] == "needs_input" and summary["question"] == "Shall I record it?"


def test_a_given_job_id_with_no_stream_settles_but_can_be_corrected(runner, fake, runs, tmp_path):
    fake.on_submit = lambda _r: httpx.Response(504)
    with pytest.raises(AmbiguousSubmitError) as info:
        runner.start(request(tmp_path))
    run_id = info.value.run_id
    fake.overrides[("GET", "/__api/messages/job-typo/stream")] = _gone

    # A wrong id and a right one whose stream expired look alike: settle, but allow another id.
    summary = runner.resume(run_id, job_id="job-typo")
    assert (summary["status"], summary["charged"], summary["job_id"]) == ("partial", "maybe", "job-typo")
    assert f"gflowmusic resume {run_id} --job-id <job_id>" in summary["remediation_hint"]
    assert runs.load(run_id)["state"] == "unconfirmed" and runs.unfinished() == []

    summary = runner.resume(run_id, job_id="job-1")
    assert summary["status"] == "ok" and summary["job_id"] == "job-1" and fake.submits == 1
    assert summary["warnings"] == [] and "takes_unconfirmed" not in runs.load(run_id)
    with pytest.raises(ConfigurationError):  # proven by its events: no longer replaceable
        runner.resume(run_id, job_id="job-typo")


def test_a_server_job_id_cannot_be_replaced_after_its_stream_expired(client, fake, runs, tmp_path):
    fake.streams = [sse(("conversation_id", {"id": "c"}))]
    with pytest.raises(NetworkError) as info:
        Runner(client, runs, sleep=lambda _s: None).start(request(tmp_path))
    run_id = info.value.run_id
    fake.overrides[("GET", "/__api/messages/job-1/stream")] = _gone
    summary = Runner(client, runs, sleep=lambda _s: None).resume(run_id)
    assert "--job-id" not in summary["remediation_hint"]
    with pytest.raises(ConfigurationError):
        Runner(client, runs, sleep=lambda _s: None).resume(run_id, job_id="job-other")


def test_a_404_right_after_submitting_is_left_for_resume(runner, fake, runs, tmp_path):
    fake.overrides[("GET", "/__api/messages/job-1/stream")] = _gone
    with pytest.raises(ConfigurationError) as info:
        runner.start(request(tmp_path))
    error = info.value
    assert error.charged == "maybe" and f"gflowmusic resume {error.run_id}" in error.hint
    assert runs.load(error.run_id)["state"] == "submitted"  # may be a passing glitch: not settled

    del fake.overrides[("GET", "/__api/messages/job-1/stream")]
    summary = runner.resume(error.run_id)
    assert summary["status"] == "ok" and fake.submits == 1


def test_text_parts_are_joined_in_order(runner, fake, tmp_path):
    fake.streams = [
        sse(
            ("conversation_id", {"id": "c"}),
            part(1, "text", content="Here are the lyrics."),
            part(2, "text", content="Shall I record it?"),
            ("complete", {}),
            ("final", {}),
        )
    ]
    summary = runner.start(request(tmp_path))
    assert summary["question"] == "Here are the lyrics.\n\nShall I record it?"


def test_download_error_on_a_take_carries_no_run_level_advice(runner, fake, tmp_path):
    fake.download_statuses[CLIP_B] = [500]
    summary = runner.start(request(tmp_path))
    assert set(summary["takes"][1]["download_error"]) == {"title", "detail", "status", "exit_code"}
    assert summary["charged"] == "yes" and summary["next_action"] == "reconcile"


def test_a_run_id_that_was_never_sent_can_be_used_again(runner, fake, runs, tmp_path):
    fake.on_submit = lambda _r: httpx.Response(429)
    with pytest.raises(RateLimitError):
        runner.start(request(tmp_path, run_id="again"))
    assert runs.load("again")["state"] == "rejected"
    fake.on_submit = None
    summary = runner.start(request(tmp_path, run_id="again"))
    assert summary["status"] == "ok" and fake.submits == 2  # the first was refused outright


def test_interrupt_while_saving_the_job_id_still_reports_it(client, fake, runs, tmp_path, monkeypatch):
    real_save, calls = runs.save, []

    def save(record):
        calls.append(record.get("state"))
        if record.get("state") == "submitted" and calls.count("submitted") == 1:
            raise KeyboardInterrupt
        real_save(record)

    monkeypatch.setattr(runs, "save", save)
    with pytest.raises(InterruptedRunError) as info:
        Runner(client, runs, sleep=lambda _s: None).start(request(tmp_path, run_id="held"))
    assert "--job-id job-1" in info.value.hint and "job-1" in info.value.detail
    record = runs.load("held")
    assert record["state"] == "submitted" and record["job_id"] == "job-1" and fake.submits == 1


def test_interrupt_during_the_token_refresh_sends_nothing(runner, client, fake, runs, tmp_path, monkeypatch):
    def interrupt():
        raise KeyboardInterrupt

    real = client.access_token
    monkeypatch.setattr(client, "access_token", interrupt)
    with pytest.raises(InterruptedRunError) as info:
        runner.start(request(tmp_path, run_id="early"))
    assert (info.value.charged, info.value.next_action) == ("no", "none")
    assert runs.load("early")["state"] == "rejected" and fake.submits == 0
    assert runs.unfinished() == []

    monkeypatch.setattr(client, "access_token", real)
    assert runner.start(request(tmp_path, run_id="early"))["status"] == "ok" and fake.submits == 1


def test_interrupt_while_the_submission_is_sent_is_ambiguous(runner, fake, runs, tmp_path):
    def interrupt(_request):
        raise KeyboardInterrupt

    fake.on_submit = interrupt
    with pytest.raises(InterruptedRunError) as info:
        runner.start(request(tmp_path, run_id="mid"))
    assert info.value.charged == "maybe" and "--job-id" in info.value.hint
    assert runs.load("mid")["state"] == "ambiguous" and fake.submits == 1


def test_a_finished_operation_without_a_clip_id_is_not_a_success(client, fake, runs, tmp_path):
    fake.streams = [sse(("conversation_id", {"id": "c"}), song_return(1, OP_A, None), ("final", {}))]
    fake.op_status[OP_A] = [{"status": "complete", "clip_id": None}]
    with pytest.raises(GenerationFailedError):
        Runner(client, runs, sleep=lambda _s: None).start(request(tmp_path))


def test_status_of_variant_b_reporting_clip_a_keeps_clip_b(runner, fake, tmp_path):
    # Seen live: the status of operation B answered with variant A's clip id.
    fake.op_clips["op-b2"] = CLIP_A
    fake.streams = [
        sse(
            ("conversation_id", {"id": "conv-1"}),
            song_return(1, OP_A, CLIP_A, operation_id_b="op-b2", clip_id_b="clipb2000-b"),
            ("complete", {}),
            ("final", {}),
        )
    ]
    summary = runner.start(request(tmp_path))
    assert [(t["variant"], t["clip_id"]) for t in summary["takes"]] == [("a", CLIP_A), ("b", "clipb2000-b")]
    assert len(set(summary["files"])) == 2
    assert fake.count("GET", "/download/audio/clipb2000-b") == 1


def _held_stream(first: str, rest: str, released: threading.Event) -> httpx.Response:
    """A stream that sends *first*, then waits (at most 5 s) for *released* before the rest."""

    def body():
        yield first.encode()
        released.wait(5)
        yield rest.encode()

    return httpx.Response(200, content=body(), headers={"content-type": "text/event-stream"})


def test_takes_download_while_the_stream_is_still_open(runner, fake, tmp_path):
    downloaded = threading.Event()
    first = sse(("conversation_id", {"id": "conv-1"}), song_return(1, OP_A, CLIP_A))
    rest = "id: 9-0\nevent: complete\ndata: {}\n\nid: 10-0\nevent: final\ndata: {}\n\n"
    fake.overrides[("GET", "/__api/messages/job-1/stream")] = lambda _r: _held_stream(first, rest, downloaded)

    def download(_request):
        downloaded.set()
        return httpx.Response(200, content=b"ID3", headers={"content-type": "audio/mpeg"})

    fake.overrides[("GET", f"/__api/download/audio/{CLIP_A}")] = download
    summary = runner.start(request(tmp_path))
    assert downloaded.is_set()
    assert summary["status"] == "ok" and len(summary["files"]) == 1
    assert fake.count("GET", f"/download/audio/{CLIP_A}") == 1  # not fetched a second time


def test_a_403_met_by_a_worker_stops_the_run(runner, fake, tmp_path):
    fake.download_statuses[CLIP_A] = [403]
    with pytest.raises(ForbiddenError) as info:
        runner.start(request(tmp_path))
    assert info.value.charged in ("yes", "maybe")
    assert fake.count("GET", f"/download/audio/{CLIP_A}") == 1  # never retried
    assert fake.submits == 1


def test_interrupt_does_not_wait_for_a_stuck_download(runner, fake, runs, tmp_path, monkeypatch):
    import time

    import gflowmusic_cli.runs as runs_module

    released = threading.Event()

    def stuck(_request):
        released.wait(10)
        return httpx.Response(200, content=b"ID3", headers={"content-type": "audio/mpeg"})

    fake.overrides[("GET", f"/__api/download/audio/{CLIP_A}")] = stuck
    real_wait = runs_module.wait

    def ctrl_c_while_waiting(futures, timeout=None, **kwargs):
        if timeout is None:
            raise KeyboardInterrupt
        return real_wait(futures, timeout)

    monkeypatch.setattr(runs_module, "wait", ctrl_c_while_waiting)
    monkeypatch.setattr(runs_module, "STOP_GRACE", 0.2)
    began = time.monotonic()
    try:
        with pytest.raises(InterruptedRunError) as info:
            runner.start(request(tmp_path))
        assert time.monotonic() - began < 3
        assert info.value.charged == "yes"
        assert runs.load(info.value.run_id)["state"] == "streamed"
    finally:
        released.set()


def test_interrupt_waits_once_for_stuck_workers(runner, runs, tmp_path, monkeypatch):
    import gflowmusic_cli.runs as runs_module

    grace_waits = []

    def stuck(*_args):
        future = Future()
        runner._workers.append(future)
        return future

    def ctrl_c_while_waiting(futures, timeout=None, **kwargs):
        if timeout is None:
            raise KeyboardInterrupt
        assert runner._cancel.is_set()
        assert futures and all(not future.done() for future in futures)
        grace_waits.append(timeout)

    monkeypatch.setattr(runner, "_spawn", stuck)
    monkeypatch.setattr(runs_module, "wait", ctrl_c_while_waiting)
    with pytest.raises(InterruptedRunError) as info:
        runner.start(request(tmp_path))
    assert grace_waits == [runs_module.STOP_GRACE]
    assert info.value.charged == "yes"
    assert runs.load(info.value.run_id)["state"] == "streamed"


@pytest.mark.parametrize("early", [True, False])
def test_fatal_take_wakes_wait_with_a_pending_sibling(runner, monkeypatch, early):
    import gflowmusic_cli.runs as runs_module

    pending = Future()
    fatal = ForbiddenError("forbidden")
    status = TakeStatus.PENDING if early else TakeStatus.COMPLETE
    takes = [
        {"clip_id": clip, "operation_id": op, "status": status, "download": TakeDownload.NONE}
        for clip, op in [(CLIP_A, OP_A), (CLIP_B, OP_B)]
    ]
    record = {"takes": takes, "audio_format": "mp3", "out_dir": "."}

    def forbidden(*_args, **_kwargs):
        raise fatal

    def spawn_take(function, record, take, cancel):
        if take is takes[0]:
            return pending
        future = Future()
        try:
            result = function(record, take, cancel)
        except ForbiddenError as exc:
            future.set_exception(exc)
        else:
            future.set_result(result)
        return future

    real_wait = runs_module.wait

    def check_wait(futures, *, timeout=None, return_when):
        assert timeout is None
        assert return_when == FIRST_EXCEPTION
        assert len(futures) == 2 and pending in futures
        return real_wait(futures, timeout=0, return_when=return_when)

    monkeypatch.setattr(runner._client, "song_status", forbidden)
    monkeypatch.setattr(runner._client, "download", forbidden)
    monkeypatch.setattr(runner, "_spawn", spawn_take)
    monkeypatch.setattr(runs_module, "wait", check_wait)
    with pytest.raises(ForbiddenError) as info:
        if early:
            runner._launch(record)
            runner._drain()
        else:
            runner._download(record)
    assert info.value is fatal
    assert runner._cancel.is_set()
    assert not pending.done()


def test_lyria4_tool_names_are_collected(runner, fake, tmp_path):
    fake.streams = [
        sse(
            ("conversation_id", {"id": "conv-1"}),
            part(1, "tool-return", tool_name="lyria__write_song_plan",
                 content={"title": "Paper Boat", "lyrics": "[Verse]\nla la", "song_plan_id": "plan-1"}),
            part(2, "tool-return", tool_name="lyria__generate_song",
                 content={"status": "success", "operation_id": OP_A, "clip_id": CLIP_A, "title": "Paper Boat",
                          "operation_id_b": None, "clip_id_b": None, "song_plan_id": "plan-1"}),
            ("complete", {}),
            ("final", {}),
        )
    ]
    summary = runner.start(request(tmp_path, model="Lyria 4"))
    assert summary["status"] == "ok"
    assert [t["clip_id"] for t in summary["takes"]] == [CLIP_A]
    assert len(summary["files"]) == 1


def test_cancelled_status_cannot_update_a_resumed_run(runner, monkeypatch):
    cancelled = runner._cancel
    take = {"status": TakeStatus.PENDING, "operation_id": OP_A, "clip_id": CLIP_A, "index": 1}

    def late_status(_op):
        cancelled.set()
        runner._cancel = threading.Event()
        return {"status": "complete", "clip_id": CLIP_A}

    monkeypatch.setattr(runner._client, "song_status", late_status)
    monkeypatch.setattr(runner, "_save", lambda record: pytest.fail("stale save"))
    monkeypatch.setattr(runner, "_download_take", lambda *args: pytest.fail("stale download"))
    runner._early_take({"takes": [take]}, take, cancelled)
    assert take["status"] == TakeStatus.PENDING and not runner._cancel.is_set()


def test_silent_sse_stream_respects_short_timeout(store, runs, tmp_path):
    stop = threading.Event()
    stream_hits = 0

    class SilentFlowServer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            nonlocal stream_hits
            if self.path == "/__api/billing/credits":
                body = json.dumps({"data": {"credits_remaining": 9000, "tokens_remaining": 0}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/__api/messages/job-silent/stream"):
                stream_hits += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.flush()
                stop.wait(10.0)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            body = json.dumps({"job_id": "job-silent"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    class LocalOnlyTransport(httpx.HTTPTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert request.url.host == "127.0.0.1"
            return _REAL_HTTP_HANDLE_REQUEST(self, request)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SilentFlowServer)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with FlowMusicClient(store, transport=LocalOnlyTransport(), sleep=lambda _s: None) as real_client:
            real_client._http.base_url = httpx.URL(f"http://127.0.0.1:{port}/__api")
            started = time.monotonic()
            with pytest.raises(TransportTimeoutError) as info:
                Runner(real_client, runs).start(request(tmp_path, timeout=0.4))
            elapsed = time.monotonic() - started
            assert elapsed < 1.0
            assert info.value.next_action == "wait"
            assert info.value.charged == "maybe"
            assert info.value.retryable is False
            assert stream_hits == 1
    finally:
        stop.set()
        server.shutdown()
        server.server_close()


def test_poll_does_not_overshoot_deadline(client, fake, runs, tmp_path):
    fake.op_status[OP_A] = [{"status": "running"}]
    started = time.monotonic()
    with pytest.raises(TransportTimeoutError) as info:
        Runner(client, runs).start(request(tmp_path, timeout=0.5))
    elapsed = time.monotonic() - started
    assert elapsed <= 0.6
    assert (info.value.exit_code, info.value.next_action, info.value.charged) == (44, "wait", "yes")
    assert info.value.retryable is False
    # Checked once in _early_take; never polled again faster than POLL_INTERVAL.
    assert fake.count("GET", OP_A) == 1


def test_stream_reconnect_does_not_sleep_past_deadline(client, fake, runs, tmp_path):
    def drop(req):
        raise httpx.ReadError("reset", request=req)

    fake.overrides[("GET", "/__api/messages/job-1/stream")] = drop
    started = time.monotonic()
    with pytest.raises(NetworkError) as info:
        Runner(client, runs).start(request(tmp_path, timeout=0.5))
    assert time.monotonic() - started < 0.5
    assert info.value.next_action == "reconcile" and info.value.retryable is False
    assert fake.count("GET", "/stream") == 1

    # Premature EOF with a short deadline also raises immediately without sleeping past deadline.
    del fake.overrides[("GET", "/__api/messages/job-1/stream")]
    fake.streams = [sse(("conversation_id", {"id": "c"}))]
    started = time.monotonic()
    with pytest.raises(TransportTimeoutError) as info:
        Runner(client, runs).start(request(tmp_path, timeout=0.5))
    assert (info.value.exit_code, info.value.next_action, info.value.charged) == (44, "wait", "maybe")
    assert info.value.retryable is False
    assert time.monotonic() - started < 0.5
    assert fake.count("GET", "/stream") == 2


def test_early_take_to_poll_deduplicates_immediate_repoll(client, fake, runs, tmp_path):
    now = [0.0]
    sleeps: list[float] = []
    poll_times: dict[str, list[float]] = {OP_A: [], OP_B: []}

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    fake.op_status[OP_A] = [{"status": "running"}, {"status": "complete"}]
    fake.op_status[OP_B] = [{"status": "running"}, {"status": "complete"}]

    real_handle = fake.handle

    def recording_handle(req: httpx.Request) -> httpx.Response:
        for op in (OP_A, OP_B):
            if req.url.path.endswith(f"/audio-create-song-status/{op}"):
                poll_times[op].append(now[0])
        return real_handle(req)

    local_client = FlowMusicClient(
        client._store, transport=httpx.MockTransport(recording_handle), sleep=lambda _s: None
    )
    summary = Runner(local_client, runs, sleep=fake_sleep, clock=lambda: now[0]).start(request(tmp_path))
    assert summary["status"] == "ok"
    # Both takes were checked in _early_take; _poll waited POLL_INTERVAL once before polling them again.
    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(POLL_INTERVAL, abs=0.05)
    assert len(poll_times[OP_A]) == 2 and len(poll_times[OP_B]) == 2
    assert poll_times[OP_A][1] - poll_times[OP_A][0] >= POLL_INTERVAL - 0.05
    assert poll_times[OP_B][1] - poll_times[OP_B][0] >= POLL_INTERVAL - 0.05


def test_poll_does_not_sleep_when_early_take_was_older_than_poll_interval(client, fake, runs, tmp_path):
    now = [0.0]
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    checked = threading.Event()
    first = sse(("conversation_id", {"id": "conv-1"}), song_return(1, OP_A, CLIP_A))
    rest = "id: 9-0\nevent: complete\ndata: {}\n\nid: 10-0\nevent: final\ndata: {}\n\n"

    def delayed_stream(_req: httpx.Request) -> httpx.Response:
        def body():
            yield first.encode()
            assert checked.wait(5)
            now[0] += POLL_INTERVAL + 1.0  # stream stayed open longer than POLL_INTERVAL
            yield rest.encode()

        return httpx.Response(200, content=body(), headers={"content-type": "text/event-stream"})

    fake.overrides[("GET", "/__api/messages/job-1/stream")] = delayed_stream
    fake.op_status[OP_A] = [{"status": "running"}, {"status": "complete"}]
    main = threading.current_thread()

    def clock():
        current = now[0]
        if threading.current_thread() is not main:
            checked.set()  # advance simulated time only after the poll timestamp was sampled
        return current

    summary = Runner(client, runs, sleep=fake_sleep, clock=clock).start(request(tmp_path))
    assert summary["status"] == "ok"
    assert sleeps == []
    assert fake.count("GET", OP_A) == 2


@pytest.mark.parametrize("empty", [True, False])
def test_stream_failure_before_deadline_keeps_reconcile(client, fake, runs, tmp_path, empty):
    def fail(req):
        if empty:
            return httpx.Response(200, text="", headers={"content-type": "text/event-stream"})
        raise httpx.ReadTimeout("reset", request=req)

    fake.overrides[("GET", "/__api/messages/job-1/stream")] = fail
    with pytest.raises(NetworkError if empty else TransportTimeoutError) as info:
        Runner(client, runs, clock=lambda: 0).start(request(tmp_path, timeout=1))
    error = info.value
    assert error.exit_code == (42 if empty else 44)
    assert (error.next_action, error.retryable, error.charged) == ("reconcile", False, "maybe")
    assert fake.count("GET", "/stream") == fake.submits == 1


def test_poll_does_not_skip_ahead_of_a_fatal_reply(runner, fake, monkeypatch):
    monkeypatch.setattr(runner, "_clock", lambda: 5.0)
    takes = [{"operation_id": op, "status": "pending"} for op in (OP_A, OP_B)]
    runner._last_polled = {id(takes[0]): 3.0, id(takes[1]): 2.0}
    fake.overrides[("GET", f"/__api/audio-create-song-status/{OP_A}")] = lambda req: httpx.Response(403)
    fake.op_status[OP_B] = [{"status": "running"}]
    with pytest.raises(ForbiddenError):
        runner._poll({"takes": takes}, deadline=6.0)
    assert fake.count("GET", OP_A) == 1 and fake.count("GET", OP_B) == 0


def test_poll_bookkeeping_does_not_hash_wire_ids(runner, fake, tmp_path):
    # An unexpected JSON type must not turn an accepted run into an uncaught TypeError.
    fake.streams = [sse(song_return(1, OP_A, CLIP_A), ("final", {})).replace(f'"{OP_A}"', '["id"]')]
    summary = runner.start(request(tmp_path, download=False))
    assert summary["charged"] == "yes" and fake.submits == 1


def test_interrupt_keeps_status_received_during_grace(runner, fake, runs, tmp_path, monkeypatch):
    import gflowmusic_cli.runs as runs_module

    started = threading.Event()
    cancel = runner._cancel
    real_wait = runs_module.wait

    def complete_during_cleanup(_request):
        nonlocal cancel
        cancel = runner._cancel
        started.set()
        assert cancel.wait(5)
        return httpx.Response(200, json={"status": "complete", "clip_id": CLIP_A})

    def interrupt(futures, timeout=None, **kwargs):
        if timeout is None:
            assert started.wait(5)
            raise KeyboardInterrupt
        return real_wait(futures, timeout=timeout, **kwargs)

    fake.streams = [sse(song_return(1, OP_A, CLIP_A), ("final", {}))]
    fake.overrides[("GET", f"/__api/audio-create-song-status/{OP_A}")] = complete_during_cleanup
    with monkeypatch.context() as patch:
        patch.setattr(runs_module, "wait", interrupt)
        with pytest.raises(InterruptedRunError) as info:
            runner.start(request(tmp_path))
    assert runs.load(info.value.run_id)["takes"][0]["status"] == "complete"
    assert fake.count("GET", CLIP_A) == 0
    runner.resume(info.value.run_id)
    assert fake.count("GET", OP_A) == fake.submits == 1
