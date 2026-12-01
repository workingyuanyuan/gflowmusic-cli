import base64
import json
import time

import httpx
import pytest

from gflowmusic_cli import bootstrap as bootstrap_module
from gflowmusic_cli.auth import Session, SessionStore
from gflowmusic_cli.bootstrap import _chrome_arguments, _close_chrome, bootstrap, profile_number
from gflowmusic_cli.errors import AuthExpiredError, AuthMissingError, BrowserError, ConfigurationError

WS = "ws://127.0.0.1:9331/devtools/browser/ours"


def cookie_for(user_id="user-1", expires_in=3600, access="browser-access"):
    payload = {
        "access_token": access,
        "refresh_token": "browser-refresh",
        "expires_at": int(time.time()) + expires_in,
        "user": {"id": user_id, "email": f"{user_id}@example.com"},
        "provider_token": "ya29.GOOGLE",
    }
    value = "base64-" + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    half = len(value) // 2
    return [
        {"name": "sb-sb-auth-token.1", "value": value[half:], "domain": "www.flowmusic.app"},
        {"name": "sb-sb-auth-token.0", "value": value[:half], "domain": "www.flowmusic.app"},
        {"name": "sb-sb-auth-token-code-verifier", "value": "x", "domain": "www.flowmusic.app"},
    ]


def _fast_clock(monkeypatch):
    """Make waiting instant: sleeping advances the clock the code under test reads."""
    now = [1000.0]
    monkeypatch.setattr(bootstrap_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(bootstrap_module.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))


@pytest.fixture
def chrome(monkeypatch):
    """A Chrome of the right profile that already serves the debug port."""
    state = {"cookies": cookie_for(), "ports": [], "read_from": [], "right_profile": True}

    def version(port):
        state["ports"].append(port)
        return {"webSocketDebuggerUrl": WS}

    def read(ws_url):
        state["read_from"].append(ws_url)
        return state["cookies"]

    def launch(*_args):
        raise AssertionError("must not launch Chrome when a debug port answers")

    monkeypatch.setattr(bootstrap_module, "cdp_version", version)
    monkeypatch.setattr(bootstrap_module, "read_cookies", read)
    monkeypatch.setattr(bootstrap_module, "profile_serves_port", lambda _dir, _port: state["right_profile"])
    monkeypatch.setattr(bootstrap_module, "_launch_chrome", launch)
    _fast_clock(monkeypatch)
    return state


def test_attaches_and_saves_only_the_needed_fields(chrome, home):
    store = SessionStore()
    result = bootstrap(store, profile="g1")
    assert chrome["ports"][0] == 9331 and chrome["read_from"] == [WS]
    assert (result.launched_chrome, result.refreshed, result.source) == (False, False, "browser")
    saved = store.load()
    assert (saved.access_token, saved.refresh_token, saved.user_id) == (
        "browser-access",
        "browser-refresh",
        "user-1",
    )
    assert "GOOGLE" not in store.session_path.read_text()


def test_profile_maps_to_its_port(chrome, home):
    bootstrap(SessionStore(), profile="g2")
    assert chrome["ports"][0] == 9332
    with pytest.raises(ConfigurationError):
        profile_number("main")


def test_a_listener_of_another_profile_is_not_read(chrome, home):
    chrome["right_profile"] = False
    with pytest.raises(BrowserError) as info:
        bootstrap(SessionStore())
    assert "not served by Chrome profile g1" in info.value.detail
    assert chrome["read_from"] == [] and SessionStore().load() is None
    # an explicit port is the caller's own choice of browser
    bootstrap(SessionStore(), cdp_port=9444)
    assert chrome["read_from"] == [WS]


def test_refuses_a_different_account_unless_told(chrome, home):
    store = SessionStore()
    store.save(Session("old", "old-refresh", int(time.time()) + 3600, "user-1"))
    chrome["cookies"] = cookie_for(user_id="someone-else")
    with pytest.raises(ConfigurationError) as info:
        bootstrap(store)
    assert "--switch-account" in info.value.hint
    assert store.load().access_token == "old"
    bootstrap(store, switch_account=True)
    assert store.load().user_id == "someone-else"


def test_signed_out_profile_asks_the_human_to_sign_in(chrome, home):
    chrome["cookies"] = [
        {"name": "sb-sb-auth-token-code-verifier", "value": "x", "domain": "www.flowmusic.app"}
    ]
    with pytest.raises(AuthMissingError) as info:
        bootstrap(SessionStore())
    assert "agent-chrome 1 login" in info.value.hint
    assert SessionStore().load() is None


def test_stale_browser_token_is_refreshed_by_the_cli(chrome, home, fake):
    chrome["cookies"] = cookie_for(expires_in=30)
    store = SessionStore(transport=fake.transport)
    result = bootstrap(store)
    assert (result.refreshed, result.source) == (True, "browser") and fake.refreshes == 1
    assert store.load().access_token == "access-token-SECRET-2"


def test_newer_saved_session_wins_over_an_older_browser_cookie(chrome, home, fake):
    store = SessionStore(transport=fake.transport)
    store.save(Session("cli-access", "cli-refresh", int(time.time()) + 3000, "user-1"))
    chrome["cookies"] = cookie_for(expires_in=-7200)  # the cookie the CLI rotated away long ago
    result = bootstrap(store, validate=lambda _session: True)
    assert (result.source, result.refreshed) == ("saved", False)
    assert store.load().access_token == "cli-access" and fake.refreshes == 0


def test_unexpired_but_revoked_session_is_not_saved_again(chrome, home, fake):
    """The API refuses the saved token although its clock time is fine: it must be replaced."""
    store = SessionStore(transport=fake.transport)
    store.save(Session("revoked-access", "revoked-refresh", int(time.time()) + 3000, "user-1"))
    chrome["cookies"] = cookie_for(expires_in=1800)
    asked = []

    def validate(session):
        asked.append(session.access_token)
        return session.access_token != "revoked-access"

    def refresh(request):
        if json.loads(request.content)["refresh_token"] == "revoked-refresh":
            return httpx.Response(400, json={"error_code": "session_not_found"})
        raise AssertionError("the accepted browser token needs no refresh")

    fake.refresh_response = refresh
    result = bootstrap(store, validate=validate)
    assert asked == ["revoked-access", "browser-access"]
    assert (result.source, result.refreshed) == ("browser", False)
    assert store.load().access_token == "browser-access"


def test_dead_browser_token_falls_back_to_the_saved_session(chrome, home, fake):
    store = SessionStore(transport=fake.transport)
    store.save(Session("cli-access", "cli-refresh", int(time.time()) - 60, "user-1"))
    chrome["cookies"] = cookie_for(expires_in=-30)  # newer than saved, but its refresh token is dead

    def refresh(request):
        if json.loads(request.content)["refresh_token"] == "browser-refresh":
            return httpx.Response(400, json={"error_code": "refresh_token_not_found"})
        return httpx.Response(200, json={"access_token": "new", "refresh_token": "new-r", "expires_in": 3600})

    fake.refresh_response = refresh
    result = bootstrap(store)
    assert (result.source, result.refreshed) == ("saved", True)
    assert store.load().access_token == "new" and store.load().user_id == "user-1"


def test_everything_rejected_asks_for_a_manual_sign_in(chrome, home, fake):
    store = SessionStore(transport=fake.transport)
    chrome["cookies"] = cookie_for(expires_in=-30)
    fake.refresh_response = lambda _r: httpx.Response(400, json={"error_code": "refresh_token_not_found"})
    with pytest.raises(AuthExpiredError) as info:
        bootstrap(store)
    assert "agent-chrome 1 login" in info.value.hint and store.load() is None


def test_profile_running_without_a_debug_port_is_left_alone(monkeypatch, home):
    launched = []
    monkeypatch.setattr(bootstrap_module, "cdp_version", lambda _port: None)
    monkeypatch.setattr(bootstrap_module, "profile_is_running", lambda _dir: True)
    monkeypatch.setattr(bootstrap_module, "_launch_chrome", lambda *a: launched.append(a))
    with pytest.raises(BrowserError) as info:
        bootstrap(SessionStore())
    assert launched == [] and info.value.exit_code == 15
    with pytest.raises(BrowserError):  # an explicit port that does not answer never launches either
        bootstrap(SessionStore(), cdp_port=9555)
    assert launched == []


class Process:
    def poll(self):
        return None


@pytest.fixture
def launching(monkeypatch):
    """No Chrome is running; record what bootstrap launches and closes."""
    events = []
    answers = iter([None, None])
    monkeypatch.setattr(
        bootstrap_module, "cdp_version", lambda _port: next(answers, {"webSocketDebuggerUrl": WS})
    )
    monkeypatch.setattr(bootstrap_module, "profile_is_running", lambda _dir: False)
    monkeypatch.setattr(bootstrap_module, "profile_serves_port", lambda _dir, _port: True)
    monkeypatch.setattr(
        bootstrap_module, "_launch_chrome", lambda number: events.append(("launch", number)) or Process()
    )
    monkeypatch.setattr(bootstrap_module, "_close_chrome", lambda process, ws: events.append(("close", ws)))
    _fast_clock(monkeypatch)
    return events


def test_launched_chrome_is_closed_through_its_own_websocket(launching, monkeypatch, home):
    monkeypatch.setattr(bootstrap_module, "read_cookies", lambda _ws: cookie_for())
    result = bootstrap(SessionStore())
    assert result.launched_chrome is True
    assert launching == [("launch", 1), ("close", WS)]


def test_launched_chrome_is_closed_even_when_reading_fails(launching, monkeypatch, home):
    def read(_ws):
        raise BrowserError("cdp broke")

    monkeypatch.setattr(bootstrap_module, "read_cookies", read)
    with pytest.raises(BrowserError):
        bootstrap(SessionStore())
    assert launching == [("launch", 1), ("close", WS)]


def test_interrupt_during_startup_still_closes_our_chrome(launching, monkeypatch, home):
    def interrupted(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(bootstrap_module.time, "sleep", interrupted)
    with pytest.raises(KeyboardInterrupt):
        bootstrap(SessionStore())
    # nothing was pinned yet, so only our own process is addressed
    assert launching == [("launch", 1), ("close", None)]


def test_chrome_that_never_opens_its_port(monkeypatch, home):
    events = []
    monkeypatch.setattr(bootstrap_module, "cdp_version", lambda _port: None)
    monkeypatch.setattr(bootstrap_module, "profile_is_running", lambda _dir: False)
    monkeypatch.setattr(bootstrap_module, "_launch_chrome", lambda number: Process())
    monkeypatch.setattr(bootstrap_module, "_close_chrome", lambda process, ws: events.append(ws))
    _fast_clock(monkeypatch)
    with pytest.raises(BrowserError):
        bootstrap(SessionStore())
    assert events == [None]


def test_chrome_is_started_without_a_window_never_on_the_site(monkeypatch):
    seen = []

    def popen(command, **_kwargs):
        seen.append(command)
        return object()

    monkeypatch.setattr(bootstrap_module.shutil, "which", lambda _name: "/usr/bin/agent-chrome")
    monkeypatch.setattr(bootstrap_module.subprocess, "Popen", popen)
    bootstrap_module._launch_chrome(2)
    assert seen == [["/usr/bin/agent-chrome", "2", "serve", "--no-startup-window"]]
    assert not any("flowmusic" in argument for argument in seen[0])


def test_close_only_talks_to_the_pinned_websocket(monkeypatch):
    calls = []
    monkeypatch.setattr(bootstrap_module, "cdp_call", lambda ws, method: calls.append((ws, method)))

    class Running:
        def poll(self):
            return None

        def wait(self, timeout):
            return 0

    class Exited(Running):
        def poll(self):
            return 0

    _close_chrome(Running(), WS)
    _close_chrome(Running(), None)  # never pinned: no CDP call at all
    _close_chrome(Exited(), WS)  # our Chrome is gone: whoever owns the port now is not ours
    assert calls == [(WS, "Browser.close")]


def test_process_scan_reads_chrome_style_command_lines(tmp_path):
    profile = tmp_path / "agent-browser" / "g1"
    proc = tmp_path / "proc"
    chrome_line = (
        f"/opt/google/chrome/chrome --user-data-dir={profile} --remote-debugging-port=9331 about:blank"
    )
    lines = {
        "101": chrome_line.encode(),  # Chrome rewrites its title with spaces
        "102": f"/bin/bash\0agent-chrome\0--user-data-dir={profile}\0".encode(),  # NUL-separated
        "103": f"/opt/google/chrome/chrome --user-data-dir={profile}-other".encode(),
        "self": b"ignored",
    }
    for pid, line in lines.items():
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(line)
    found = _chrome_arguments(profile, proc)
    assert len(found) == 2
    assert sum(b"--remote-debugging-port=9331" in arguments for arguments in found) == 1
