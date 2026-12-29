import http.server
import threading
import time

import httpx
import pytest
from conftest import ACCESS, CLIP_A, OP_A, jwt

from gflowmusic_cli.client import _STREAM_READ_TIMEOUT, DownloadCancelled, FlowMusicClient, token_is_accepted
from gflowmusic_cli.errors import (
    AmbiguousSubmitError,
    ConfigurationError,
    ForbiddenError,
    InsufficientCreditsError,
    NetworkError,
    RateLimitError,
    TransportTimeoutError,
    WireFormatError,
)

_REAL_HTTP_HANDLE_REQUEST = httpx.HTTPTransport.handle_request


def test_requests_carry_bearer_and_a_named_user_agent(client, fake):
    assert client.credits() == {"credits_remaining": 9000, "tokens_remaining": 0}
    request = fake.requests[-1]
    assert request.headers["authorization"] == f"Bearer {ACCESS}"
    assert request.headers["user-agent"].startswith("gflowmusic-cli/")
    assert str(request.url) == "https://www.flowmusic.app/__api/billing/credits"


def test_403_is_never_retried(client, fake):
    fake.overrides[("GET", "/__api/billing/credits")] = lambda _r: httpx.Response(403, text="forbidden")
    with pytest.raises(ForbiddenError) as info:
        client.credits()
    assert fake.count("GET", "/billing/credits") == 1
    assert info.value.exit_code == 10 and info.value.retryable is False
    assert info.value.next_action == "none"


def test_reads_retry_on_503_then_succeed(client, fake):
    answers = [httpx.Response(503), httpx.Response(200, json={"status": "complete"})]
    fake.overrides[("GET", f"/__api/audio-create-song-status/{OP_A}")] = lambda _r: answers.pop(0)
    assert client.song_status(OP_A) == {"status": "complete"}
    assert fake.count("GET", OP_A) == 2


def test_reads_give_up_after_three_transport_failures(client, fake):
    def boom(request):
        raise httpx.ReadTimeout("slow", request=request)

    fake.overrides[("GET", "/__api/models")] = boom
    with pytest.raises(TransportTimeoutError):
        client.models()
    assert fake.count("GET", "/models") == 3


def test_401_on_a_read_refreshes_once(client, fake):
    seen = []

    def credits(request):
        seen.append(request.headers["authorization"])
        if len(seen) == 1:
            return httpx.Response(401, text="jwt expired")
        return httpx.Response(200, json={"data": {"credits_remaining": 5, "tokens_remaining": 0}})

    fake.overrides[("GET", "/__api/billing/credits")] = credits
    assert client.credits()["credits_remaining"] == 5
    assert fake.refreshes == 1
    assert seen == [f"Bearer {ACCESS}", "Bearer access-token-SECRET-2"]


def test_429_and_402_map_to_quota_errors(client, fake):
    fake.overrides[("GET", "/__api/models")] = lambda _r: httpx.Response(429, headers={"retry-after": "30"})
    with pytest.raises(RateLimitError) as info:
        client.models()
    assert (info.value.exit_code, info.value.retry_after, info.value.next_action) == (40, 30.0, "retry_after")
    fake.overrides[("GET", "/__api/models")] = lambda _r: httpx.Response(402, text="pay")
    with pytest.raises(InsufficientCreditsError) as info:
        client.models()
    assert info.value.exit_code == 37


def test_non_json_is_a_wire_format_error(client, fake):
    fake.overrides[("GET", "/__api/models")] = lambda _r: httpx.Response(200, text="<html>")
    with pytest.raises(WireFormatError):
        client.models()


def test_submit_returns_the_job_id(client, fake):
    assert client.submit({"parts": []}) == "job-1"
    assert fake.submits == 1


@pytest.mark.parametrize(
    "answer",
    [
        lambda _r: httpx.Response(500, text="oops"),
        lambda _r: httpx.Response(502),
        lambda _r: httpx.Response(200, json={"unexpected": True}),
        lambda _r: httpx.Response(200, text="not json"),
    ],
)
def test_submit_with_unknown_outcome_is_ambiguous_and_sent_once(client, fake, answer):
    fake.on_submit = answer
    with pytest.raises(AmbiguousSubmitError) as info:
        client.submit({"parts": []})
    assert fake.submits == 1
    assert (info.value.exit_code, info.value.charged, info.value.next_action) == (47, "maybe", "reconcile")
    assert info.value.retryable is False


def test_submit_read_timeout_is_ambiguous_and_sent_once(client, fake):
    def timeout(request):
        raise httpx.ReadTimeout("no answer", request=request)

    fake.on_submit = timeout
    with pytest.raises(AmbiguousSubmitError):
        client.submit({"parts": []})
    assert fake.submits == 1


def test_submit_connect_failure_was_never_sent(client, fake):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    fake.on_submit = refuse
    with pytest.raises(NetworkError) as info:
        client.submit({"parts": []})
    assert info.value.charged == "no" and info.value.retryable is True
    assert fake.submits == 1


@pytest.mark.parametrize("code,error", [(403, ForbiddenError), (429, RateLimitError)])
def test_submit_definite_rejections_are_not_retried(client, fake, code, error):
    fake.on_submit = lambda _r: httpx.Response(code, text="no")
    with pytest.raises(error) as info:
        client.submit({"parts": []})
    assert fake.submits == 1 and info.value.charged == "no"


def test_download_writes_the_file_and_leaves_no_partial(client, fake, tmp_path):
    destination = tmp_path / "out" / "song.mp3"
    size = client.download(CLIP_A, "mp3", destination)
    assert destination.read_bytes() == b"ID3" + CLIP_A.encode()
    assert size == destination.stat().st_size
    assert [p.name for p in destination.parent.iterdir()] == ["song.mp3"]
    request = fake.requests[-1]
    assert request.url.params["format"] == "mp3"


def test_download_failure_keeps_no_file(client, fake, tmp_path):
    fake.download_statuses[CLIP_A] = [404]
    with pytest.raises(ConfigurationError):
        client.download(CLIP_A, "wav", tmp_path / "dl" / "song.wav")
    assert list((tmp_path / "dl").iterdir()) == []
    with pytest.raises(ConfigurationError):
        client.download(CLIP_A, "flac", tmp_path / "dl" / "song.flac")


def test_stream_yields_events_and_passes_the_cursor(client, fake):
    events = list(client.stream_events("job-1", "17-0"))
    assert events[0].event == "begin" and events[-1].event == "final"
    assert fake.stream_cursors == ["17-0"]
    assert fake.requests[-1].url.params["tool_progress"] == "true"


# -- regressions from the code review ------------------------------------------------------


class StalledBody(httpx.SyncByteStream):
    """A response whose headers arrive but whose body never does."""

    def __iter__(self):
        raise httpx.ReadTimeout("body stalled")
        yield b""  # pragma: no cover


def stalled(status):
    return lambda _request: httpx.Response(status, stream=StalledBody())


def test_403_with_a_stalled_body_is_still_forbidden_and_sent_once(client, fake, tmp_path):
    fake.overrides[("GET", "/__api/billing/credits")] = stalled(403)
    with pytest.raises(ForbiddenError):
        client.credits()
    assert fake.count("GET", "/billing/credits") == 1

    fake.overrides[("GET", "/__api/messages/job-1/stream")] = stalled(403)
    with pytest.raises(ForbiddenError):
        list(client.stream_events("job-1"))
    assert fake.count("GET", "/stream") == 1

    fake.overrides[("GET", f"/__api/download/audio/{CLIP_A}")] = stalled(403)
    with pytest.raises(ForbiddenError):
        client.download(CLIP_A, "mp3", tmp_path / "dl" / "a.mp3")
    assert fake.count("GET", CLIP_A) == 1 and list((tmp_path / "dl").iterdir()) == []

    fake.on_submit = stalled(403)
    with pytest.raises(ForbiddenError) as info:
        client.submit({"parts": []})
    assert fake.submits == 1 and info.value.charged == "no"


def test_403_is_forbidden_whatever_its_body_says(client, fake):
    fake.overrides[("GET", "/__api/models")] = lambda _r: httpx.Response(403, text="insufficient credits")
    with pytest.raises(ForbiddenError) as info:
        client.models()
    assert info.value.exit_code == 10


def test_submit_whose_answer_never_completes_is_ambiguous(client, fake):
    fake.on_submit = stalled(200)
    with pytest.raises(AmbiguousSubmitError):
        client.submit({"parts": []})
    assert fake.submits == 1
    fake.on_submit = stalled(429)  # a refusal is definite even if its body is lost
    with pytest.raises(RateLimitError) as info:
        client.submit({"parts": []})
    assert info.value.charged == "no"


def test_error_bodies_are_redacted_before_they_are_cut(client, fake):
    secret = jwt({"sub": "user", "padding": "x" * 80})
    body = "e" * 250 + " token=" + secret  # the cut at 300 falls inside the token
    fake.overrides[("GET", "/__api/models")] = lambda _r: httpx.Response(400, text=body)
    with pytest.raises(Exception) as info:
        client.models()
    assert "eyJ" not in info.value.detail and "<JWT>" in info.value.detail
    assert secret[:30] not in str(info.value.to_problem())


def test_an_error_page_is_never_saved_as_audio(client, fake, tmp_path):
    destination = tmp_path / "dl" / "song.mp3"
    destination.parent.mkdir()
    destination.write_bytes(b"good audio")
    fake.overrides[("GET", f"/__api/download/audio/{CLIP_A}")] = lambda _r: httpx.Response(
        200, text="<html>Sign in</html>", headers={"content-type": "text/html; charset=utf-8"}
    )
    with pytest.raises(WireFormatError) as info:
        client.download(CLIP_A, "mp3", destination)
    assert info.value.exit_code == 43
    assert destination.read_bytes() == b"good audio"
    assert [p.name for p in destination.parent.iterdir()] == ["song.mp3"]


def test_each_download_writes_its_own_temporary_file(client, fake, tmp_path, monkeypatch):
    seen = []
    real_open = open

    def spy(path, mode="r", *args, **kwargs):
        if "w" in mode and str(path).endswith(".part"):
            seen.append(str(path))
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", spy)
    client.download(CLIP_A, "mp3", tmp_path / "a.mp3")
    client.download(CLIP_A, "mp3", tmp_path / "a.mp3")
    assert len(set(seen)) == 2
    assert [p.name for p in tmp_path.iterdir() if p.name != "home"] == ["a.mp3"]


@pytest.mark.parametrize("error", [None, NetworkError, TransportTimeoutError])
def test_cancelled_download_does_not_retry_or_replace(client, tmp_path, monkeypatch, error):
    cancel = threading.Event()
    destination = tmp_path / "song.mp3"
    destination.write_bytes(b"existing")
    attempts = []
    delays = []

    def download_once(_clip, _format, partial, _what, event):
        attempts.append(partial)
        partial.write_bytes(b"new audio")
        event.set()
        if error:
            raise error("download failed")
        return 9

    monkeypatch.setattr(client, "_download_once", download_once)
    monkeypatch.setattr(client, "_sleep", delays.append)
    with pytest.raises(DownloadCancelled):
        client.download(CLIP_A, "mp3", destination, cancel=cancel)
    assert len(attempts) == 1 and delays == []
    assert not attempts[0].exists()
    assert destination.read_bytes() == b"existing"


def test_malformed_clips_response_is_a_wire_error(client, fake):
    fake.overrides[("POST", "/__api/clips")] = lambda _r: httpx.Response(200, json={"detail": "nope"})
    with pytest.raises(WireFormatError):
        client.clips([CLIP_A])


def test_token_is_accepted(fake):
    assert token_is_accepted("anything", transport=fake.transport) is True
    assert fake.requests[-1].headers["authorization"] == "Bearer anything"
    fake.overrides[("GET", "/__api/billing/credits")] = lambda _r: httpx.Response(401)
    assert token_is_accepted("anything", transport=fake.transport) is False
    fake.overrides[("GET", "/__api/billing/credits")] = stalled(403)
    with pytest.raises(ForbiddenError):
        token_is_accepted("anything", transport=fake.transport)


def test_stream_events_clamps_timeout_extension(client, fake, monkeypatch):
    # Inspect timeout configuration independently of scheduling delays on a busy host.
    monkeypatch.setattr(time, "monotonic", lambda: 0.0)
    list(client.stream_events("job-1"))
    assert fake.requests[-1].extensions["timeout"] == {
        "connect": 30.0,
        "read": _STREAM_READ_TIMEOUT,
        "write": 30.0,
        "pool": 30.0,
    }

    list(client.stream_events("job-1", read_timeout=5.0))
    assert fake.requests[-1].extensions["timeout"] == {
        "connect": 5.0,
        "read": 5.0,
        "write": 5.0,
        "pool": 5.0,
    }

    list(client.stream_events("job-1", read_timeout=0.01))
    assert fake.requests[-1].extensions["timeout"] == {
        "connect": 0.1,
        "read": 0.1,
        "write": 0.1,
        "pool": 0.1,
    }

    list(client.stream_events("job-1", read_timeout=500.0))
    assert fake.requests[-1].extensions["timeout"] == {
        "connect": 30.0,
        "read": _STREAM_READ_TIMEOUT,
        "write": 30.0,
        "pool": 30.0,
    }


def test_stream_events_respects_read_timeout_on_silent_server(store):
    stop = threading.Event()

    class SilentSSEHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.flush()
            stop.wait(10.0)

        def log_message(self, *_args):
            pass

    class LocalOnlyTransport(httpx.HTTPTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert request.url.host == "127.0.0.1"
            return _REAL_HTTP_HANDLE_REQUEST(self, request)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SilentSSEHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with FlowMusicClient(store, transport=LocalOnlyTransport(), sleep=lambda _s: None) as real_client:
            real_client._http.base_url = httpx.URL(f"http://127.0.0.1:{port}/__api")
            started = time.monotonic()
            with pytest.raises(TransportTimeoutError):
                list(real_client.stream_events("job-silent", read_timeout=0.35))
            elapsed = time.monotonic() - started
            assert elapsed < 1.0
    finally:
        stop.set()
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("chunk", [b": heartbeat\n\n", b"no newline"])
def test_stream_deadline_applies_to_heartbeats(client, fake, monkeypatch, chunk):
    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def heartbeat():
        for _ in range(10):
            now[0] += 0.25
            yield chunk

    fake.overrides[("GET", "/__api/messages/job-1/stream")] = lambda req: httpx.Response(
        200, content=heartbeat(), headers={"content-type": "text/event-stream"}
    )
    with pytest.raises(TransportTimeoutError) as info:
        list(client.stream_events("job-1", read_timeout=1))
    assert info.value.next_action == "wait"
    assert now[0] == 1
