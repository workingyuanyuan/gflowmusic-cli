import json
import os
import subprocess
import sys
import time

import httpx
import pytest
from click.testing import CliRunner
from conftest import ACCESS, CLIP_A, CLIP_B, CONVERSATION, OP_A, REFRESH, part, sse

from gflowmusic_cli import cli as cli_module
from gflowmusic_cli.auth import SessionStore
from gflowmusic_cli.cli import cli, compose_prompt
from gflowmusic_cli.client import FlowMusicClient
from gflowmusic_cli.runs import Runner, RunStore


@pytest.fixture
def invoke(fake, store, monkeypatch, tmp_path):
    """Run the CLI against the fake service; returns (exit_code, stdout, stderr)."""

    def make_client():
        return FlowMusicClient(
            SessionStore(transport=fake.transport), transport=fake.transport, sleep=lambda _s: None
        )

    monkeypatch.setattr(cli_module, "make_store", lambda: SessionStore(transport=fake.transport))
    monkeypatch.setattr(cli_module, "make_client", make_client)
    monkeypatch.setattr(
        cli_module,
        "make_runner",
        lambda quiet: Runner(
            make_client(),
            RunStore(),
            sleep=lambda _s: None,
            progress=lambda message: cli_module.out.progress(message, quiet=quiet),
        ),
    )
    monkeypatch.setattr(cli_module.time, "sleep", lambda _s: None)
    monkeypatch.chdir(tmp_path)

    def run(*args, input=None):
        result = CliRunner().invoke(cli, list(args), input=input)
        for text in (result.stdout, result.stderr):
            assert ACCESS not in text and REFRESH not in text, "a token reached the output"
        return result.exit_code, result.stdout, result.stderr

    return run


def test_gen_prints_one_json_document(invoke, fake, tmp_path):
    code, stdout, _ = invoke("gen", "Upbeat indie pop song", "--out", "songs")
    payload = json.loads(stdout)
    assert code == 0 and payload["status"] == "ok" and payload["schema"] == 1
    assert len(payload["files"]) == 2
    assert all(path.startswith(str(tmp_path / "songs")) for path in payload["files"])
    assert fake.bodies[0]["parts"][0]["content"] == "Upbeat indie pop song"


def test_gen_instrumental_goes_into_the_prompt(invoke, fake):
    code, stdout, _ = invoke("gen", "lofi beat", "--instrumental", "--no-download")
    payload = json.loads(stdout)
    assert code == 0
    assert payload["effective_prompt"] == "lofi beat\n\nInstrumental only: no vocals, no lyrics."
    assert fake.bodies[0]["parts"][0]["content"] == payload["effective_prompt"]


def test_gen_lyrics_file_and_prompt_from_stdin(invoke, fake, tmp_path):
    (tmp_path / "lyrics.txt").write_text("[Verse]\nrow the boat\n")
    code, stdout, _ = invoke(
        "gen", "--prompt-file", "-", "--lyrics-file", "lyrics.txt", "--no-download", input="folk ballad\n"
    )
    assert code == 0
    sent = fake.bodies[0]["parts"][0]["content"]
    assert sent.startswith("folk ballad\n\nUse exactly these lyrics")
    assert sent.endswith("[Verse]\nrow the boat")


@pytest.mark.parametrize(
    "args",
    [
        ("gen", "x", "--instrumental", "--lyrics-file", "lyrics.txt"),
        ("gen", "x", "--no-download", "--download-limit", "1"),
        ("gen",),
        ("gen", "   "),
        ("gen", "x", "--audio-format", "flac"),
        ("gen", "x", "--download-limit", "0"),
    ],
)
def test_usage_errors_exit_2_and_submit_nothing(invoke, fake, tmp_path, args):
    (tmp_path / "lyrics.txt").write_text("la")
    code, _, _ = invoke(*args)
    assert code == 2 and fake.requests == []


@pytest.mark.parametrize("args", [("gen", "a song"), ("follow", "conv-1", "a variation")])
def test_empty_run_id_is_rejected_before_submission(invoke, fake, runs, args):
    code, stdout, _ = invoke(*args, "--run-id", "", "--no-download")
    assert code == 11
    error = json.loads(stdout)["error"]
    assert (error["charged"], error["next_action"]) == ("no", "fix_input")
    assert fake.requests == []
    assert not list(runs.directory.glob("*.json"))


def test_question_exits_46(invoke, fake):
    fake.streams = [
        sse(
            ("conversation_id", {"id": "conv-9"}),
            part(1, "text", content="Which genre?"),
            ("complete", {}),
            ("final", {}),
        )
    ]
    code, stdout, _ = invoke("gen", "a song")
    payload = json.loads(stdout)
    assert code == 46 and payload["status"] == "needs_input" and payload["question"] == "Which genre?"


def test_partial_exits_21(invoke, fake):
    fake.download_statuses[CLIP_B] = [404]
    code, stdout, _ = invoke("gen", "a song")
    assert code == 21 and json.loads(stdout)["status"] == "partial"


def test_output_id_and_text(invoke, fake):
    code, stdout, _ = invoke("gen", "a song", "-o", "id", "--run-id", "r1")
    assert code == 0 and stdout.split() == [CLIP_A, CLIP_B]
    code, stdout, _ = invoke("resume", "r1", "-o", "text")
    assert code == 0 and "take 1: Paper Boat [complete, 177s]" in stdout
    assert fake.submits == 1


def test_no_session_exits_3_with_a_json_error(invoke, fake, store):
    store.session_path.unlink()
    code, stdout, _ = invoke("credits")
    error = json.loads(stdout)["error"]
    assert code == 3 and error["next_action"] == "reauth" and error["exit_code"] == 3
    assert "auth bootstrap" in error["remediation_hint"]
    code, stdout, _ = invoke("gen", "a song")
    assert code == 3 and fake.submits == 0


def test_forbidden_exits_10_and_is_not_retryable(invoke, fake):
    fake.overrides[("GET", "/__api/billing/credits")] = lambda _r: httpx.Response(403, text="blocked")
    code, stdout, _ = invoke("gen", "a song")
    payload = json.loads(stdout)
    assert code == 10 and payload["status"] == "fail"
    assert payload["error"]["retryable"] is False and payload["error"]["charged"] == "no"
    assert fake.count("GET", "/billing/credits") == 1 and fake.submits == 0


def test_ambiguous_submit_exits_47_with_the_run_id(invoke, fake):
    fake.on_submit = lambda _r: httpx.Response(502)
    code, stdout, _ = invoke("gen", "a song", "--run-id", "r2")
    error = json.loads(stdout)["error"]
    assert code == 47 and error["run_id"] == "r2" and error["charged"] == "maybe"
    code, stdout, _ = invoke("resume")
    assert [r["run_id"] for r in json.loads(stdout)["runs"]] == ["r2"]


def test_text_errors_go_to_stderr(invoke, fake):
    fake.credits = 3
    code, stdout, stderr = invoke("gen", "a song", "-o", "text")
    assert code == 37 and stdout == ""
    assert "Not enough Flow Music credits" in stderr and "hint:" in stderr


def test_unexpected_errors_exit_1_without_a_traceback(invoke, fake, monkeypatch):
    def boom():
        raise RuntimeError("Bearer abc.def.ghi leaked?")

    monkeypatch.setattr(cli_module, "make_client", boom)
    code, stdout, stderr = invoke("credits")
    error = json.loads(stdout)["error"]
    assert code == 1 and error["class"] == "RuntimeError" and error["charged"] == "maybe"
    assert "abc.def.ghi" not in stdout and "Traceback" not in stderr


def test_follow_uses_the_newest_local_clip(invoke, fake):
    invoke("gen", "a song")
    code, stdout, _ = invoke("follow", CONVERSATION, "make it instrumental", "--no-download")
    assert code == 0
    body = fake.bodies[1]
    assert body["conversation_id"] == CONVERSATION
    assert body["client_context"]["current_song_id"] == CLIP_A
    assert body["client_context"]["song_queue"] == [{"id": CLIP_A}]
    code, _, _ = invoke("follow", CONVERSATION, "again", "--clip", "other-clip", "--no-download")
    assert fake.bodies[2]["client_context"]["current_song_id"] == "other-clip"


def test_read_only_commands(invoke, fake, tmp_path):
    code, stdout, _ = invoke("credits")
    assert code == 0 and json.loads(stdout)["credits_remaining"] == 9000

    code, stdout, _ = invoke("status", OP_A)
    assert code == 0 and json.loads(stdout)["operation"]["clip_id"] == CLIP_A

    fake.op_status[OP_A] = [{"status": "running"}, {"status": "complete"}]
    code, stdout, _ = invoke("status", OP_A, "--wait")
    assert code == 0 and json.loads(stdout)["operation"]["status"] == "complete"

    code, stdout, _ = invoke("clip", CLIP_A)
    clip = json.loads(stdout)["clips"][0]
    assert (clip["clip_id"], clip["duration_s"], clip["conversation_id"]) == (CLIP_A, 176.94, CONVERSATION)

    code, stdout, _ = invoke("download", CLIP_A, "--audio-format", "wav", "--out", "dl")
    payload = json.loads(stdout)
    assert code == 0 and payload["path"] == str(tmp_path / "dl" / "Paper-Boat-baba55e9.wav")
    fetched = [r for r in fake.requests if "/download/audio/" in r.url.path]
    assert [r.url.params["format"] for r in fetched] == ["wav"]
    assert sorted(p.name for p in (tmp_path / "dl").iterdir()) == ["Paper-Boat-baba55e9.wav"]

    code, stdout, _ = invoke("models")
    assert code == 0 and json.loads(stdout)["models"][0]["public_name"] == "Lyria 3.5"
    code, stdout, _ = invoke("conversations", "--limit", "5")
    assert code == 0 and fake.requests[-1].url.params["limit"] == "5"


def test_clip_reports_ids_the_api_answers_with_null(invoke, fake):
    fake.unknown_clips = {CLIP_B}
    code, stdout, _ = invoke("clip", CLIP_A, CLIP_B)
    payload = json.loads(stdout)
    assert code == 0 and payload["missing"] == [CLIP_B]
    assert [c["clip_id"] for c in payload["clips"]] == [CLIP_A]


def test_text_output_names_missing_clips_and_lists_conversations(invoke, fake):
    fake.unknown_clips = {CLIP_B}
    code, stdout, _ = invoke("clip", CLIP_A, CLIP_B, "-o", "text")
    assert code == 0 and f"missing: {CLIP_B}" in stdout
    row = {"id": "conv-1", "created_at": "2026-12-01T00:00:00Z", "title": "Paper Boat"}
    fake.overrides[("GET", "/__api/conversations")] = lambda _r: httpx.Response(200, json=[row])
    code, stdout, _ = invoke("conversations", "-o", "text")
    assert code == 0 and stdout.strip() == "conv-1  2026-12-01T00:00:00Z  Paper Boat"


def test_clip_fails_when_no_id_is_known(invoke, fake):
    fake.unknown_clips = {CLIP_A}
    code, stdout, _ = invoke("clip", CLIP_A)
    error = json.loads(stdout)["error"]
    assert code == 11 and error["next_action"] == "fix_input" and CLIP_A in error["detail"]
    assert fake.submits == 0


def test_auth_status_and_refresh(invoke, fake):
    code, stdout, _ = invoke("auth", "status", "--offline")
    payload = json.loads(stdout)
    assert code == 0 and payload["verified"] is False and payload["email"] == "spare@example.com"
    assert fake.requests == []
    code, stdout, _ = invoke("auth", "status")
    assert code == 0 and json.loads(stdout)["verified"] is True
    code, stdout, _ = invoke("auth", "refresh")
    assert code == 0 and fake.refreshes == 1 and json.loads(stdout)["expires_in_s"] > 3000


def test_progress_goes_to_stderr_and_quiet_silences_it(invoke, fake):
    _, stdout, stderr = invoke("gen", "a song", "--no-download")
    json.loads(stdout)
    assert "job job-1 accepted" in stderr and "take 1 is ready" in stderr
    _, stdout, stderr = invoke("-q", "gen", "another song", "--no-download")
    json.loads(stdout)
    assert stderr == ""
    assert compose_prompt("  hi  ", instrumental=False, lyrics=None) == "hi"


def test_resume_with_a_job_id_settles_an_ambiguous_run(invoke, fake):
    fake.on_submit = lambda _r: httpx.Response(502)
    code, stdout, _ = invoke("gen", "a song", "--run-id", "r3", "--no-download")
    assert code == 47 and "--job-id <job_id>" in json.loads(stdout)["error"]["remediation_hint"]
    code, stdout, _ = invoke("resume", "r3")
    assert code == 47 and fake.submits == 1
    code, stdout, _ = invoke("resume", "r3", "--job-id", "job-77")
    payload = json.loads(stdout)
    assert code == 0 and payload["job_id"] == "job-77" and fake.submits == 1
    code, _, _ = invoke("resume", "--job-id", "job-77")
    assert code == 2


def test_unreadable_text_files_are_usage_errors(invoke, fake, tmp_path):
    (tmp_path / "lyrics.txt").write_bytes(b"\xff\xfe\x00bad")
    code, _, stderr = invoke("gen", "a song", "--lyrics-file", "lyrics.txt")
    assert code == 2 and "UTF-8" in stderr and fake.requests == []
    code, _, stderr = invoke("gen", "--prompt-file", "lyrics.txt")
    assert code == 2 and fake.requests == []


@pytest.mark.parametrize(
    ("args", "forbidden_modules"),
    [
        (
            ("--help",),
            (
                "httpx",
                "websockets",
                "gflowmusic_cli.auth",
                "gflowmusic_cli.client",
                "gflowmusic_cli.runs",
                "gflowmusic_cli.states",
            ),
        ),
        (
            ("auth", "status", "--offline"),
            ("httpx", "websockets", "gflowmusic_cli.client", "gflowmusic_cli.runs"),
        ),
        (
            ("resume",),
            ("httpx", "websockets", "gflowmusic_cli.client"),
        ),
    ],
)
def test_offline_and_help_commands_do_not_import_network_stack(tmp_path, args, forbidden_modules):
    home = tmp_path / "home"
    config = home / "config"
    runs_dir = home / "state" / "runs"
    config.mkdir(parents=True)
    runs_dir.mkdir(parents=True)
    (config / "session.json").write_text(
        json.dumps(
            {
                "access_token": "tok",
                "refresh_token": "ref",
                "expires_at": int(time.time()) + 3600,
                "user_id": "user-1",
                "email": "spare@example.com",
            }
        )
    )
    (runs_dir / "r1.json").write_text(
        json.dumps(
            {
                "run_id": "r1",
                "state": "submitted",
                "kind": "gen",
                "created_at": "2026-12-01T00:00:00+00:00",
                "prompt": "paper boat",
                "takes": [],
            }
        )
    )
    env = {**os.environ, "GFLOWMUSIC_HOME": str(home)}
    env.pop("GFLOWMUSIC_DEBUG", None)
    probe = (
        "import json, sys\n"
        "from gflowmusic_cli.cli import cli\n"
        "forbidden = json.loads(sys.argv[1])\n"
        "try:\n"
        "    cli.main(args=sys.argv[2:], prog_name='gflowmusic', standalone_mode=True)\n"
        "except SystemExit as exc:\n"
        "    exit_code = exc.code if isinstance(exc.code, int) else 1\n"
        "else:\n"
        "    exit_code = 0\n"
        "loaded = [name for name in forbidden if name in sys.modules]\n"
        "assert not loaded, f'unexpectedly imported: {loaded}'\n"
        "sys.exit(exit_code)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe, json.dumps(list(forbidden_modules)), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    if args == ("auth", "status", "--offline"):
        payload = json.loads(proc.stdout)
        assert payload["status"] == "ok" and payload["verified"] is False
    elif args == ("resume",):
        payload = json.loads(proc.stdout)
        assert payload["status"] == "ok" and [r["run_id"] for r in payload["runs"]] == ["r1"]



def test_status_wait_clamps_sleep_to_deadline(invoke, fake, monkeypatch):
    now = [0.0]
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(cli_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cli_module.time, "sleep", fake_sleep)
    fake.op_status[OP_A] = [{"status": "running"}]

    code, stdout, _ = invoke("status", OP_A, "--wait", "--timeout", "5")
    error = json.loads(stdout)["error"]
    assert code == 44 and error["next_action"] == "wait" and error["retryable"] is False
    # At t=0 and t=2 sleeping 2s stays <= 5s; at t=4 sleeping 2s would overshoot 5s.
    assert sleeps == [2.0, 2.0]
    assert now[0] == 4.0
    assert fake.count("GET", OP_A) == 3
