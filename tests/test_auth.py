import base64
import contextlib
import json
import stat
import time

import httpx
import pytest
from conftest import ACCESS, ANON_KEY, REFRESH, jwt

from gflowmusic_cli.auth import (
    Session,
    SessionStore,
    decode_session_cookie,
    find_anon_key,
    session_from_payload,
)
from gflowmusic_cli.errors import (
    AuthExpiredError,
    AuthMissingError,
    ForbiddenError,
    NetworkError,
    RateLimitError,
    WireFormatError,
)


def _cookie_value(payload):
    return "base64-" + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


def _chunks(value, size, domain="www.flowmusic.app"):
    pieces = [value[i : i + size] for i in range(0, len(value), size)]
    return [
        {"name": f"sb-sb-auth-token.{n}", "value": piece, "domain": domain} for n, piece in enumerate(pieces)
    ]


SESSION_JSON = {
    "access_token": "a" * 40,
    "refresh_token": "r" * 12,
    "expires_at": 2_000_000_000,
    "expires_in": 3600,
    "user": {"id": "user-1", "email": "spare@example.com"},
    "provider_token": "ya29.GOOGLE",
    "provider_refresh_token": "1//GOOGLE-REFRESH",
}


def test_cookie_chunks_sort_numerically_and_ignore_code_verifier():
    value = _cookie_value(SESSION_JSON)
    cookies = _chunks(value, len(value) // 11)  # 12 chunks: .10 and .11 must follow .9
    assert len(cookies) >= 11
    cookies.reverse()
    cookies.append({"name": "sb-sb-auth-token-code-verifier", "value": "zzzz", "domain": "www.flowmusic.app"})
    cookies.append({"name": "sb-sb-auth-token.0", "value": "evil", "domain": "example.com"})
    assert decode_session_cookie(cookies) == SESSION_JSON


def test_cookie_absent_is_none_and_garbage_is_wire_error():
    assert decode_session_cookie([{"name": "other", "value": "1", "domain": "www.flowmusic.app"}]) is None
    with pytest.raises(WireFormatError):
        decode_session_cookie(
            [{"name": "sb-sb-auth-token", "value": "base64-!!!", "domain": ".flowmusic.app"}]
        )


def test_session_keeps_only_what_the_cli_needs(home):
    store = SessionStore()
    store.save(session_from_payload(SESSION_JSON))
    saved = store.session_path.read_text()
    assert "GOOGLE" not in saved and "provider" not in saved
    assert set(json.loads(saved)) == {"access_token", "refresh_token", "expires_at", "user_id", "email"}
    assert stat.S_IMODE(store.session_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.directory.stat().st_mode) == 0o700
    assert [p.name for p in store.directory.iterdir() if p.name.endswith(".tmp")] == []


def test_find_anon_key_picks_the_anon_role():
    text = f'a="{jwt({"role": "service_role"})}";b="{ANON_KEY}"'
    assert find_anon_key(text) == ANON_KEY
    assert find_anon_key("nothing here") is None


def test_missing_session_raises_auth_missing(home):
    with pytest.raises(AuthMissingError) as info:
        SessionStore().access_token()
    assert info.value.exit_code == 3


def test_fresh_token_needs_no_network(store, fake):
    assert store.access_token() == ACCESS
    assert fake.requests == []


def _expire(store):
    session = store.load()
    session.expires_at = int(time.time()) + 60  # inside the 120 s margin
    store.save(session)


def test_stale_token_is_refreshed_rotated_and_saved(store, fake):
    _expire(store)
    token = store.access_token()
    assert token == "access-token-SECRET-2"
    assert fake.refreshes == 1
    refresh = next(r for r in fake.requests if r.url.host == "sb.flowmusic.app")
    assert refresh.url.params["grant_type"] == "refresh_token"
    assert refresh.headers["apikey"] == ANON_KEY
    assert json.loads(refresh.content) == {"refresh_token": REFRESH}
    saved = store.load()
    assert (saved.access_token, saved.refresh_token) == ("access-token-SECRET-2", "refresh-SECRET-2")
    assert "GOOGLE" not in store.session_path.read_text()
    # the scraped key is cached: a second refresh does not load the site again
    _expire(store)
    store.access_token()
    assert fake.count("GET", "/") == 1


def test_rejected_refresh_token_means_reauth(store, fake):
    _expire(store)
    fake.refresh_response = lambda _r: httpx.Response(400, json={"error_code": "refresh_token_not_found"})
    with pytest.raises(AuthExpiredError) as info:
        store.access_token()
    assert info.value.exit_code == 3 and info.value.next_action == "reauth"
    assert fake.refreshes == 1  # no retry with a dead token
    assert store.load().refresh_token == REFRESH  # the old session is left in place


def test_refresh_403_is_forbidden_and_not_retried(store, fake):
    _expire(store)
    fake.refresh_response = lambda _r: httpx.Response(403, text="blocked")
    with pytest.raises(ForbiddenError):
        store.access_token()
    assert fake.refreshes == 1


def test_stale_cached_anon_key_is_rescraped_once(store, fake):
    _expire(store)
    store.config_path.write_text(json.dumps({"anon_key": jwt({"role": "anon", "old": True})}))
    assert store.access_token() == "access-token-SECRET-3"
    assert fake.refreshes == 2
    assert json.loads(store.config_path.read_text())["anon_key"] == ANON_KEY


def test_refresh_by_a_sibling_process_is_reused(store, fake, monkeypatch):
    _expire(store)
    real_locked = store.locked

    @contextlib.contextmanager
    def sibling_wins():
        with real_locked():
            # While this process waited for the lock, another one rotated the token.
            store.save(Session("sibling-access", "sibling-refresh", int(time.time()) + 3600, "user-1"))
            yield

    monkeypatch.setattr(store, "locked", sibling_wins)
    assert store.access_token() == "sibling-access"
    assert fake.refreshes == 0


def test_forced_refresh_rotates_even_when_fresh(store, fake):
    assert store.access_token(force=True) == "access-token-SECRET-2"
    assert fake.refreshes == 1


# -- regressions from the code review ------------------------------------------------------


def test_refresh_never_follows_a_redirect_with_the_token(store, fake):
    _expire(store)
    fake.refresh_response = lambda _r: httpx.Response(
        307, headers={"location": "https://elsewhere.example/auth/v1/token"}
    )
    with pytest.raises(NetworkError):
        store.access_token()
    assert {r.url.host for r in fake.requests if r.method == "POST"} == {"sb.flowmusic.app"}
    assert not any(r.url.host == "elsewhere.example" for r in fake.requests)


def test_refresh_429_is_a_rate_limit(store, fake):
    _expire(store)
    fake.refresh_response = lambda _r: httpx.Response(429)
    with pytest.raises(RateLimitError) as info:
        store.access_token()
    assert info.value.exit_code == 40 and fake.refreshes == 1


@pytest.mark.parametrize("blocked", ["/", "/_next/static/chunks/pages/_app-abc123.js"])
def test_403_while_looking_for_the_anon_key_is_forbidden(store, fake, blocked):
    _expire(store)
    fake.overrides[("GET", blocked)] = lambda _r: httpx.Response(403)
    with pytest.raises(ForbiddenError):
        store.access_token()
    assert fake.count("GET", blocked) == 1 and fake.refreshes == 0


def test_two_handlers_of_the_same_401_rotate_once(store, fake):
    first = store.access_token(rejected=ACCESS)
    second = store.access_token(rejected=ACCESS)  # arrives after the first already rotated
    assert first == second == "access-token-SECRET-2"
    assert fake.refreshes == 1


@pytest.mark.parametrize(
    "content", ["not json", "[]", "{}", '{"access_token": "a", "refresh_token": "r", "expires_at": null}']
)
def test_damaged_session_file_counts_as_no_session(home, content):
    store = SessionStore()
    store.directory.mkdir(parents=True)
    store.session_path.write_text(content)
    assert store.load() is None
    with pytest.raises(AuthMissingError):
        store.access_token()
