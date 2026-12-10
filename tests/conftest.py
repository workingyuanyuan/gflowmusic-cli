"""Offline test doubles. Nothing here opens a socket: every HTTP call hits a MockTransport."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from gflowmusic_cli import states
from gflowmusic_cli.auth import Session, SessionStore
from gflowmusic_cli.client import FlowMusicClient
from gflowmusic_cli.runs import Runner, RunStore

SAMPLE_SSE = (Path(__file__).parent.parent / "docs" / "reference" / "sse-sample.txt").read_text()

ACCESS = "access-token-SECRET-1"
REFRESH = "refresh-SECRET-1"
OP_A = "46ea4542-659a-50d0-9182-1b59cbd57463"
CLIP_A = "baba55e9-b9ea-4d40-959c-6719a457c63b"
OP_B = "f1f4a704-93a0-5f2d-a6ca-ede166b71d7b"
CLIP_B = "fd2d7222-c98e-4380-9aeb-cf5624a27dfd"
CONVERSATION = "81fb92a9-7a2b-4cde-9303-c4aea6f00a7e"


def jwt(payload: dict[str, Any]) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.{body}.c2lnbmF0dXJl"


ANON_KEY = jwt({"iss": "supabase", "role": "anon", "ref": "ednjccqcmbxeaxbidinr"})


def sse(*events: tuple[str, Any]) -> str:
    """Build an event stream; ids count up from 1."""
    return "".join(
        f"id: {index}-0\nevent: {name}\ndata: {json.dumps(data)}\n\n"
        for index, (name, data) in enumerate(events, start=1)
    )


def part(index: int, kind: str, **fields: Any) -> tuple[str, Any]:
    return ("part", {"index": index, "status": "final", "part": {"part_kind": kind, **fields}, "delta": ""})


def song_return(index: int, operation_id: str | None, clip_id: str | None, **extra: Any) -> tuple[str, Any]:
    content = {
        "status": "success",
        "operation_id": operation_id,
        "clip_id": clip_id,
        "title": "Test Song",
        "operation_id_b": None,
        "clip_id_b": None,
        "a_b_test_id": None,
        "estimated_time": 35.0,
        **extra,
    }
    return part(index, "tool-return", tool_name="audio__create_song", content=content)


class FakeFlowMusic:
    """A scriptable stand-in for flowmusic.app and its Supabase project."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict[str, Any]] = []
        self.submits = 0
        self.refreshes = 0
        self.credits: Any = 9000
        self.streams: list[str] = [SAMPLE_SSE]
        self.stream_cursors: list[str] = []
        self.op_clips = {OP_A: CLIP_A, OP_B: CLIP_B}
        self.op_status: dict[str, list[dict[str, Any]]] = {}
        self.download_statuses: dict[str, list[int]] = {}
        self.unknown_clips: set[str] = set()
        self.running_job: dict[str, Any] | None = None
        self.on_submit: Callable[[httpx.Request], httpx.Response] | None = None
        self.overrides: dict[tuple[str, str], Callable[[httpx.Request], httpx.Response]] = {}
        self.refresh_response: Callable[[httpx.Request], httpx.Response] | None = None
        self.anon_key = ANON_KEY

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def count(self, method: str, suffix: str) -> int:
        return sum(1 for r in self.requests if r.method == method and r.url.path.endswith(suffix))

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        override = self.overrides.get((request.method, path))
        if override is not None:
            return override(request)
        if request.url.host == "sb.flowmusic.app":
            return self._refresh(request)
        if path == "/":
            return httpx.Response(200, text='<script src="/_next/static/chunks/pages/_app-abc123.js">')
        if path.startswith("/_next/"):
            return httpx.Response(200, text=f'x="{jwt({"role": "service"})}";k="{self.anon_key}"')
        api = path.removeprefix("/__api")
        if api == "/billing/credits":
            return httpx.Response(
                200, json={"data": {"tokens_remaining": 0, "credits_remaining": self.credits}}
            )
        if api == "/conversation" and request.method == "POST":
            self.submits += 1
            self.bodies.append(json.loads(request.content))
            if self.on_submit is not None:
                return self.on_submit(request)
            return httpx.Response(200, json={"job_id": "job-1"})
        if api.startswith("/messages/") and api.endswith("/stream"):
            self.stream_cursors.append(request.url.params["last_id"])
            text = self.streams.pop(0) if len(self.streams) > 1 else self.streams[0]
            return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})
        if api.startswith("/audio-create-song-status/"):
            operation = api.rsplit("/", 1)[1]
            script = self.op_status.get(operation)
            if script:
                status = script.pop(0) if len(script) > 1 else script[0]
            else:
                status = {"status": "complete", "progress": 100}
            body = {
                "operation_id": operation,
                "clip_id": self.op_clips.get(operation),
                "error_type": None,
                "error_message": None,
                **status,
            }
            return httpx.Response(200, json=body)
        if api == "/clips":
            ids = json.loads(request.content)["clip_ids"]
            return httpx.Response(
                200,
                json={
                    "clips": {
                        i: {
                            "title": "Paper Boat",
                            "duration": {"value": "176.94"},
                            "lyrics": {"value": {"text": "[Verse 1]\nla la"}},
                            "operation": {"sound_prompt": "indie pop", "conversation_id": CONVERSATION},
                            "privacy": "unlisted",
                            "audio_url": f"https://storage.googleapis.com/producer-app-public/clips/{i}.m4a",
                            "wav_url": f"https://storage.googleapis.com/producer-app-public/clips/{i}.wav",
                            "created_at": "2026-11-30T01:44:00Z",
                        }
                        if i not in self.unknown_clips
                        else None
                        for i in ids
                    }
                },
            )
        if api.startswith("/download/audio/"):
            clip = api.rsplit("/", 1)[1]
            script = self.download_statuses.get(clip)
            code = (script.pop(0) if len(script) > 1 else script[0]) if script else 200
            if code != 200:
                return httpx.Response(code, text="nope")
            return httpx.Response(200, content=b"ID3" + clip.encode(), headers={"content-type": "audio/mpeg"})
        if api.endswith("/running-job"):
            if self.running_job is None:
                return httpx.Response(404, json={"detail": "no job"})
            return httpx.Response(200, json=self.running_job)
        if api == "/models":
            models = [
                {"public_name": "Lyria 3.5", "is_default": True},
                {"public_name": "Lyria 3 Pro", "is_default": False},
            ]
            return httpx.Response(200, json={"models": models})
        if api == "/conversations":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"detail": f"unhandled {request.method} {path}"})

    def _refresh(self, request: httpx.Request) -> httpx.Response:
        self.refreshes += 1
        if self.refresh_response is not None:
            return self.refresh_response(request)
        if request.headers.get("apikey") != self.anon_key:
            return httpx.Response(401, json={"message": "Invalid API key"})
        return httpx.Response(
            200,
            json={
                "access_token": f"access-token-SECRET-{self.refreshes + 1}",
                "refresh_token": f"refresh-SECRET-{self.refreshes + 1}",
                "expires_in": 3600,
                "expires_at": int(time.time()) + 3600,
                "user": {"id": "user-1", "email": "spare@example.com"},
                "provider_token": "ya29.GOOGLE-SECRET",
            },
        )


def _no_network(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"a test tried to reach the network: {request.method} {request.url.host}")


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Tests must never spend credits or touch the real service.
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _no_network)
    monkeypatch.setenv("GFLOWMUSIC_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GFLOWMUSIC_DEBUG", raising=False)
    return tmp_path / "home"


@pytest.fixture(autouse=True)
def transitions(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Fail any test whose run took a state transition the tables do not declare.

    Collected instead of raised: a raise inside a download worker would be swallowed.
    """
    seen: list[str] = []
    monkeypatch.setattr(states, "on_invalid", seen.append)
    yield seen
    assert not seen, f"undeclared state transitions: {seen}"


@pytest.fixture
def fake() -> FakeFlowMusic:
    return FakeFlowMusic()


@pytest.fixture
def store(fake: FakeFlowMusic) -> SessionStore:
    store = SessionStore(transport=fake.transport)
    store.save(
        Session(
            access_token=ACCESS,
            refresh_token=REFRESH,
            expires_at=int(time.time()) + 3600,
            user_id="user-1",
            email="spare@example.com",
        )
    )
    return store


@pytest.fixture
def client(fake: FakeFlowMusic, store: SessionStore) -> FlowMusicClient:
    return FlowMusicClient(store, transport=fake.transport, sleep=lambda _s: None)


@pytest.fixture
def runs() -> RunStore:
    return RunStore()


@pytest.fixture
def runner(client: FlowMusicClient, runs: RunStore) -> Runner:
    return Runner(client, runs, sleep=lambda _s: None)
