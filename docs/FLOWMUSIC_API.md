# Google Flow Music: internal API notes for building `gflowmusic-cli`

Captured on 2026-11-30 from `https://www.flowmusic.app` (Google Flow Music, formerly ProducerAI/Riffusion). The account was the
spare Google AI Pro account `g1`. Every call below was **re-run from plain Python `urllib` outside the browser** and worked. That covers generating a song
end to end, polling, and downloading mp3/m4a/wav. **No reCAPTCHA, App Check, cookies or browser fingerprint are needed.**
The only requirements are a Supabase bearer token and a non-default User-Agent.

This is an unofficial, undocumented API. It can change without notice, and automated use is a ToS grey area with ban risk.
Use only the spare account g1 (Chrome profile `~/.local/share/agent-browser/g1`). Never use the user's main account, and
add no batch loops or account rotation.

## 1. Auth (Supabase)

- Supabase project URL: `https://sb.flowmusic.app`. The project ref is `ednjccqcmbxeaxbidinr`.
- The **anon key** is public. It is a JWT with `role: anon`, embedded in the site bundle
  `https://www.flowmusic.app/_next/static/chunks/pages/_app-<hash>.js`; find it as a quoted `eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...` string whose payload has
  `"role":"anon"`. Scrape it at runtime from the bundle; `probe_refresh.py` shows how. The bundle hash changes, so get the
  `_app-*.js` path from the homepage HTML. Caching it in config is fine.
- The **browser session** is stored in the non-httpOnly cookies `sb-sb-auth-token.0` and `sb-sb-auth-token.1` on `www.flowmusic.app`.
  To decode it, concatenate the chunks in order, strip the `base64-` prefix, base64url-decode, and parse the JSON. The fields are
  `access_token`, `token_type`, `expires_in` (3600), `expires_at`, `refresh_token` (short, 12 chars), `user`, `provider_token`, `provider_refresh_token`.
- **API calls** send only `Authorization: Bearer <access_token>`. No cookie and no apikey are needed for `/__api/*`.
- **Refresh**:
  `POST https://sb.flowmusic.app/auth/v1/token?grant_type=refresh_token`
  with headers `apikey: <anon>` and `content-type: application/json`, and body `{"refresh_token": "..."}`.
  It returns a new `access_token` (1 h) and a **rotated** `refresh_token`. Persist both atomically, mode 0600.
- **Rotation and sharing.** In one test the browser's old refresh token and the CLI's rotated one were both refreshed successfully about 3 minutes apart,
  and neither session was revoked. useapi.net's docs warn that continuing to use the browser rotates the token away from the API, and that **signing out
  revokes it**. Long-gap behaviour is unverified. Recommended design:
  - Bootstrap once from the g1 Chrome cookie (via CDP, see below). After that, own the token and refresh it yourself.
  - If refresh fails with 400/401, re-bootstrap from the browser cookie.
  - Never call `/auth/v1/logout`.
- **Bootstrapping the cookie.** Start Chrome with the debug port using `agent-chrome 1 serve https://www.flowmusic.app/`, which opens CDP on `127.0.0.1:9331`.
  Then connect with Playwright `connect_over_cdp` and read `context.cookies('https://www.flowmusic.app')`. See `reference/probe_getsess.py`.
  Alternatively, decrypt Chrome's `Cookies` sqlite, but that is harder on Linux because of keyring/v11 encryption. The CDP route is simpler.
  - Before launching, check `pgrep -f '[a]gent-browser/g1'`. Another session may own g1; if so, don't kill it.
  - Stop only what you launched: `pkill -f '^/opt/google/chrome/chrome --user-data-dir=.*agent-browser/g1'`.
  - The g1 profile is already signed in to Flow Music, with onboarding and the privacy notice accepted. If it is ever signed out, the **user** must sign in by hand.
    Never handle passwords.

- **Update 2026-11-30 (observed while building the CLI).** A few hours after the probes rotated the token, loading
  `https://www.flowmusic.app/` in g1 Chrome removed the `sb-sb-auth-token.*` cookies within 20 s: the page tried to refresh
  with its rotated-away token, was refused, and signed itself out. The Google account stayed signed in. So:
  - `gflowmusic auth bootstrap` starts Chrome with `--no-startup-window` (CDP and the cookie store work with no tab at all)
    and never loads the site; the CLI refreshes a stale token itself.
  - After the CLI owns the session, do not open flowmusic.app in that profile. If the web UI is needed, bootstrap again afterwards.
  - Whether the refused refresh also revokes the CLI's token is unverified (Supabase documents that reuse of an old token
    outside the reuse interval revokes the whole session, except for the parent of the active token).

- **Update 2026-12-01 (CLI verified live on g1).** `auth bootstrap`, token refresh, every read endpoint, `gen` (two takes, 55 s,
  10 credits), `follow` (one instrumental take, 5 credits), Ctrl-C right after the job was accepted followed by `resume`
  (the stream replayed from the saved cursor; one job, one conversation, no second charge) all worked. A follow-up that asks
  for one version makes one take, so do not assume two. Later the same day: `--instrumental` (one take, `[Instrumental]`),
  `--lyrics-file` with `Lyria 3 Pro` (the supplied lines came back word for word), m4a download, and a 30 s `--timeout`
  followed by `resume` (two takes, one conversation) also worked.

## 2. HTTP rules

- Base: `https://www.flowmusic.app/__api`.
- **User-Agent matters.** The default `Python-urllib/3.x` gets **403** from the edge, even with a valid token. Any custom UA (for example
  `gflowmusic-cli/0.1`) works. With no token, the result is 401.
- Send headers `content-type: application/json` and `Authorization: Bearer …`. The browser also sends `traceparent`; it is not needed.

## 3. Generate a song

Flow Music is chat-first. You send a prompt to the "Producer" agent, and it decides which tools to call. Typical tools are `lyrics__create`
then `audio__create_song`, sometimes twice to make two takes. For an instrumental prompt it calls `audio__create_song` alone.

### 3.1 Start a job

`POST /__api/conversation`

```json
{
  "parts": [{"content": "<prompt>", "part_kind": "user-prompt"}],
  "client_context": {
    "current_song_id": null,
    "song_queue": [],
    "selected_model": "Lyria 3.5",
    "lyrics_id_map": {},
    "ghostwriter_version": "standard",
    "onboarding_variant": null,
    "client_platform": "web",
    "clarifying_questions": {"supports_question_options": false, "supports_multi_question_options": false}
  },
  "model_name": "producer:standard",
  "mode": "standard"
}
```

- If you omit `conversation_id`, a new conversation (a "session" in the UI) is created. To follow up in the same conversation, for example
  "make an instrumental version of the first take", add `"conversation_id": "<id>"` and set `current_song_id` and `song_queue: [{"id": ...}]`.
  The browser's follow-up body was exactly that.
- `selected_model`: `"Lyria 3.5"` (default) or `"Lyria 3 Pro"`. Get the list from `GET /__api/models`.
- `clarifying_questions`: the browser sends `true`, `true`. I sent `false` to discourage the Producer from asking questions instead of generating, and it generated directly.
  If it does ask anyway, the stream ends with only a text part and no `audio__create_song`. Surface the text and let the user reply with a follow-up.
- The response is `{"job_id": "<uuid>"}`.

### 3.2 Stream progress (SSE)

`GET /__api/messages/{job_id}/stream?last_id=0&tool_progress=true`

The response is `text/event-stream`. Each event has `id:`, `event:` and `data: <json>` lines. Events seen, in order:

| event | data |
|---|---|
| `begin` | `{}` |
| `conversation_id` | `{"id": "<conversation uuid>"}` |
| `part` | `{"index", "status": "start"/"delta"/"final", "part": {...}, "delta": "..."}` |
| `complete` | `{}`: the Producer is done |
| `generated-title` | `{"title": ...}`: conversation title |
| `suggestion` | follow-up suggestions (ignore) |
| `final` | `{}`: the stream ends after this |

Parts, keyed on `part.part_kind`:
- `user-prompt`: an echo of the prompt.
- `tool-call` (`status: final`): `{"tool_name": "lyrics__create" | "audio__create_song", "args": {...}}`. The `audio__create_song` args are
  `{"lyrics_id"?, "sound_prompt", "title"}`.
- `tool-return` for `lyrics__create`: content is `{"title", "lyrics", "sound_prompt", "lyrics_id"}`.
- `tool-return` for `audio__create_song`: content is
  `{"status": "success", "operation_id", "clip_id", "title", "operation_id_b", "clip_id_b", "a_b_test_id", "estimated_time": 35.0}`.
  **Collect every one.** There can be two takes, as two separate tool-returns, and `clip_id_b` may be non-null for A/B tests.
- `text`: the Producer's chat reply, streamed as `delta`s. `status: final` carries the full content.

A full real sample is in `reference/sse-sample.txt`, with lyrics truncated.

- **Resume.** `last_id` is the last SSE `id` seen. Reconnect with it to continue a dropped stream; this is an inference from the parameter name.
  `GET /__api/conversations/{conversation_id}/running-job` returns `{"job_id", "status": "running"}` while a job runs.

### 3.3 Wait for audio

`GET /__api/audio-create-song-status/{operation_id}` returns
`{"operation_id", "status", "progress", "clip_id", "error_type", "error_message"}`.
- Poll every 3 to 5 s until `status == "complete"`. Treat any other terminal value as failure and show `error_type` and `error_message`.
  I only observed `complete`; I did not see the intermediate value names.
- Timing observed: a direct HTTP run of an instrumental was **complete 22 s** after the POST. In the browser, songs with lyrics took about 40 to 60 s.
- **Update 2026-12-10.** The `audio__create_song` tool-return arrives only once the audio is done (about 30 to 36 s after the
  tool-call); the status is already `complete` on the first poll. The stream then runs on for about 4 s (text, `complete`,
  `generated-title`, `suggestion`, `final`), so the CLI checks and downloads each take as soon as its tool-return arrives.
- **A/B quirk (live 2026-12-10).** For a tool-return with `operation_id_b`/`clip_id_b`, the status of operation B answered with
  variant **A's** `clip_id`. Trust the clip ids from the tool-return; use the status's `clip_id` only when the stream gave none.

### 3.4 Clip metadata

`POST /__api/clips` with body `{"clip_ids": ["<clip_id>", ...]}` returns `{"clips": {"<id>": {...}}}`. Useful fields:
`title`, `duration.value` (seconds as a string, e.g. "176.94"), `lyrics.value.text`, `operation.sound_prompt`, `privacy` (default
`"unlisted"`), `audio_url` and `wav_url`, `created_at`, `operation.conversation_id`.
An unknown id comes back as `null` under its key (`{"clips": {"<id>": null}}`), still with HTTP 200.

### 3.5 Download

- `GET /__api/download/audio/{clip_id}?format=mp3|m4a|wav` (authenticated) returns the file bytes directly. All three were verified: `audio/mpeg`,
  `audio/mp4` and `audio/wav`. Songs are about 1 to 3 min. In one test the mp3 was about 128 to 160 kbps and the wav was 12 MB.
- Speed (2.4 min clip, 2026-12-10): `mp3` is transcoded on request, about 3.2 s to the first byte and 4.4 s in all; `m4a` 1.8 s;
  `wav` (28 MB) 4.4 s. The API's m4a/wav are remuxed with title/artist tags and cover art; the CDN copies
  (`https://media.flowmusic.app/clips/{clip_id}.m4a|.wav`, no auth, no `.mp3`) are the bare files and come in 0.6 s / 2.2 s.
- The public files need **no auth**: `https://storage.googleapis.com/producer-app-public/clips/{clip_id}.m4a` and `.wav`. These are the
  `audio_url` and `wav_url` values. Anyone with the clip id can fetch them.
- Stems: the UI has "Get stems", which yields 4 m4a files or a `_stems.zip`. **The endpoint was not captured.** Record it with
  `reference/cdp_recorder.py` if it's needed.
- A video download ("Download video") exists in the UI but was not captured either.

## 4. Credits and account

- `GET /__api/billing/credits` returns `{"data": {"tokens_remaining", "credits_remaining"}, "add_token_transactions": [...]}`.
- `GET /__api/billing/subscription`: on g1 this showed `provider: g1_entitlement`, `subscription_tier: plus`. The Google AI Pro benefit
  gives about 10,000 credits a month (`subscription-refill`), plus `daily-free` 30 and a one-off 500 grant.
- **Cost: about 5 credits per generated clip.** It is deducted with a short delay; credits had not moved right after the job, but had a
  minute later. A two-take reply costs 10.
- Other endpoints seen:
  - `GET /__api/models` returns `{"models": [{"public_name", "description", "is_default", ...}]}`; `public_name` is the
    value for `selected_model`.
  - `GET /__api/conversations?limit=30&offset=0` returns a bare JSON array, newest first (`id`, `title`, `created_at`, ...).
  - `GET /__api/music-video/social-quota` returns `{"used":0,"limit":10}`
  - `GET /__api/producer/access-granted`
- Ignore the UI's telemetry: `/__api/personalize/*`, `/__api/events/log`, PostHog `ph.flowmusic.app`. Not needed.
- `POST /__api/auth/google/save` stores Google OAuth tokens for the optional Google One scope. Not needed.

## 5. Suggested CLI shape

```
gflowmusic auth bootstrap [--profile g1]          # CDP → cookie → ~/.config/gflowmusic/session.json (0600); never print tokens
gflowmusic gen "<prompt>" [--instrumental] [--lyrics-file f] [--model "Lyria 3.5"] [--format mp3|m4a|wav] [--out DIR] [--takes 1]
gflowmusic follow <conversation_id> "<message>" ...    # same flow with conversation_id
gflowmusic status <operation_id> | clip <clip_id> | download <clip_id> --format wav
gflowmusic credits
```

- To make the request deterministic, put the intent in the prompt text, for example "instrumental, no vocals", or "use exactly these lyrics: …".
  There is no structured instrumental flag in the API; the Producer interprets the text. With `--takes 1`, download only the first
  `audio__create_song` result. You can't prevent a second take, and it still costs credits.
- On each request, refresh the token when `expires_at - now < 120`.
- Exit codes like gflow-cli: 401 → re-auth needed; 403 → check the UA, or the account may be blocked (**stop, do not retry in a loop**);
  429 or insufficient credits → quota.
- Output a JSON summary on stdout so agents can parse it: clip ids, title, duration, file paths, `conversation_id`, credits left.
- Add no telemetry. Never log the Authorization header or the session JSON.
- Lyrics: Flow Music's own `lyrics__create` writes the lyrics. For user-supplied lyrics, include them in the prompt. The UI also has a
  lyrics editor (`user_edited_lyrics_id`), which was not captured.

## 6. Reference files (`docs/reference/`)

- `probe_direct.py`: a working end-to-end probe. `read` mode gets credits, a clip and an mp3; `gen` mode runs prompt → SSE → status → mp3.
- `probe_refresh.py`: scrapes the anon key from the bundle and does a Supabase refresh (rotation).
- `probe_getsess.py`: reads the `sb-sb-auth-token.*` cookie from g1 Chrome over CDP into a 0600 file.
- `cdp_recorder.py`: records `/__api` traffic over CDP, including request bodies and full SSE bodies, with secrets masked. Use it to capture
  stems, video or the lyrics editor. Run the scripts with the Python that has Playwright:
  `~/.local/share/uv/tools/gflow-cli/bin/python -I <script>`, or add `playwright` to the new project.
- `sse-sample.txt`: one real stream (two takes with lyrics), with lyrics truncated.

The probe scripts use paths from a temp scratchpad as arguments. Adapt them; don't import them as-is.
