"""`gflowmusic` — generate songs with Google Flow Music from the terminal.

stdout carries exactly one document per command (JSON by default); progress goes to stderr.
"""

from __future__ import annotations

import contextlib
import functools
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from gflowmusic_cli import AUDIO_FORMATS, DEFAULT_MODEL, POLL_INTERVAL, __version__
from gflowmusic_cli import output as out
from gflowmusic_cli.errors import AuthMissingError, ConfigurationError, TransportTimeoutError

if TYPE_CHECKING:
    from gflowmusic_cli.auth import SessionStore
    from gflowmusic_cli.client import FlowMusicClient
    from gflowmusic_cli.runs import Runner, RunRequest

INSTRUMENTAL_SUFFIX = "Instrumental only: no vocals, no lyrics."
LYRICS_PREFIX = "Use exactly these lyrics, word for word, and do not rewrite them:"


# -- factories (tests replace these) -------------------------------------------------------


def make_store() -> SessionStore:
    from gflowmusic_cli.auth import SessionStore

    return SessionStore()


def make_client() -> FlowMusicClient:
    from gflowmusic_cli.client import FlowMusicClient

    return FlowMusicClient(make_store())


def make_runner(quiet: bool) -> Runner:
    from gflowmusic_cli.runs import Runner, RunStore

    return Runner(make_client(), RunStore(), progress=lambda message: out.progress(message, quiet=quiet))


# -- shared options ------------------------------------------------------------------------


def output_option(*, allow_id: bool = False) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Add ``-o/--output`` and ``--json``; the command receives ``output_format``."""
    choices = ["json", "text", "id"] if allow_id else ["json", "text"]

    def decorator(function: Callable[..., Any]) -> Callable[..., Any]:
        @click.option(
            "-o",
            "--output",
            "output_format",
            type=click.Choice(choices),
            default="json",
            show_default=True,
            help="Output format on stdout.",
        )
        @click.option("--json", "as_json", is_flag=True, help="Same as -o json.")
        @functools.wraps(function)
        def wrapper(*args: Any, as_json: bool, output_format: str, **kwargs: Any) -> Any:
            return function(*args, output_format="json" if as_json else output_format, **kwargs)

        return wrapper

    return decorator


def generation_options(function: Callable[..., Any]) -> Callable[..., Any]:
    options = [
        click.option(
            "--instrumental",
            is_flag=True,
            help="Ask the Producer for no vocals. A request written into the prompt, not a switch.",
        ),
        click.option(
            "--lyrics-file",
            type=click.Path(exists=True, dir_okay=False, path_type=Path),
            help="Ask the Producer to use these lyrics verbatim (written into the prompt).",
        ),
        click.option("--model", default=DEFAULT_MODEL, show_default=True, help="See `gflowmusic models`."),
        click.option("--audio-format", type=click.Choice(AUDIO_FORMATS), default="mp3", show_default=True),
        click.option(
            "--out",
            "out_dir",
            type=click.Path(file_okay=False, path_type=Path),
            default=Path("."),
            show_default=True,
            help="Directory for the audio files.",
        ),
        click.option(
            "--download-limit",
            type=click.IntRange(min=1),
            help="Download only the first N takes. Every generated take is still billed and listed.",
        ),
        click.option("--no-download", is_flag=True, help="Generate, but download nothing."),
        click.option(
            "--timeout",
            type=click.FloatRange(min=30),
            default=600.0,
            show_default=True,
            help="Seconds to wait for the job. A run that times out can be resumed.",
        ),
        click.option(
            "--run-id",
            help="Name this run. Using an existing name resumes that run instead of submitting again.",
        ),
    ]
    for option in reversed(options):
        function = option(function)
    return function


def compose_prompt(prompt: str, *, instrumental: bool, lyrics: str | None) -> str:
    """The text actually sent. The API has no structured flags, so intent goes in the words."""
    text = prompt.strip()
    if instrumental:
        text = f"{text}\n\n{INSTRUMENTAL_SUFFIX}"
    if lyrics is not None:
        text = f"{text}\n\n{LYRICS_PREFIX}\n\n{lyrics.strip()}"
    return text


def _build_request(
    *,
    kind: str,
    prompt: str,
    instrumental: bool,
    lyrics_file: Path | None,
    model: str,
    audio_format: str,
    out_dir: Path,
    download_limit: int | None,
    no_download: bool,
    timeout: float,
    run_id: str | None,
    conversation_id: str | None = None,
    current_clip_id: str | None = None,
) -> RunRequest:
    if instrumental and lyrics_file is not None:
        raise click.UsageError("--instrumental and --lyrics-file cannot be used together.")
    if no_download and download_limit is not None:
        raise click.UsageError("--no-download and --download-limit cannot be used together.")
    if not prompt.strip():
        raise click.UsageError("The prompt is empty.")
    try:
        lyrics = lyrics_file.read_text(encoding="utf-8") if lyrics_file is not None else None
    except (OSError, UnicodeDecodeError) as exc:
        raise click.UsageError(f"--lyrics-file could not be read as UTF-8 text: {exc}") from exc
    if lyrics is not None and not lyrics.strip():
        raise click.UsageError("--lyrics-file is empty.")
    from gflowmusic_cli.runs import RunRequest

    return RunRequest(
        kind=kind,
        prompt=compose_prompt(prompt, instrumental=instrumental, lyrics=lyrics),
        model=model,
        audio_format=audio_format,
        out_dir=str(out_dir.expanduser().resolve()),
        download=not no_download,
        download_limit=download_limit,
        timeout=timeout,
        conversation_id=conversation_id,
        current_clip_id=current_clip_id,
        instrumental=instrumental,
        run_id=run_id,
    )


# -- text renderers ------------------------------------------------------------------------


def _run_text(payload: dict[str, Any]) -> str:
    lines = [f"status: {payload['status']}   run: {payload['run_id']}"]
    if payload.get("conversation_id"):
        lines.append(f"conversation: {payload['conversation_id']}")
    if payload["status"] == "needs_input":
        lines += ["the Producer asks:", str(payload.get("question") or "")]
    for take in payload.get("takes", []):
        duration = f"{take['duration_s']:.0f}s" if isinstance(take.get("duration_s"), int | float) else "?"
        where = take.get("path") or f"(download: {take.get('download')})"
        lines.append(
            f"take {take.get('index')}: {take.get('title') or '-'} [{take.get('status')}, {duration}] "
            f"{take.get('clip_id')} {where}"
        )
    for warning in payload.get("warnings", []):
        lines.append(f"warning: {warning}")
    if payload.get("remediation_hint"):
        lines.append(f"hint: {payload['remediation_hint']}")
    after = (payload.get("credits") or {}).get("after") or {}
    if after.get("credits_remaining") is not None:
        lines.append(f"credits (may lag): {after['credits_remaining']}")
    return "\n".join(lines)


def _run_ids(payload: dict[str, Any]) -> list[str]:
    return [take["clip_id"] for take in payload.get("takes", []) if take.get("clip_id")]


def _kv_text(payload: dict[str, Any]) -> str:
    return "\n".join(f"{key}: {value}" for key, value in payload.items() if key != "schema")


# -- commands ------------------------------------------------------------------------------


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "-V", "--version", prog_name="gflowmusic")
@click.option("-q", "--quiet", is_flag=True, help="No progress messages on stderr.")
@click.pass_context
def cli(ctx: click.Context, quiet: bool) -> None:
    """gflowmusic — generate songs with Google Flow Music (unofficial API).

    stdout carries one JSON document per command; progress goes to stderr. `gen` and
    `follow` spend credits (about 5 per generated clip, usually two clips per request).
    Meant for one spare account and one song at a time: do not loop it.
    """
    ctx.obj = {"quiet": quiet}


@cli.group()
def auth() -> None:
    """Manage the saved Flow Music session."""


@auth.command("bootstrap")
@click.option("--profile", default="g1", show_default=True, help="agent-chrome profile (g1, g2 or g3).")
@click.option("--cdp-port", type=int, help="Attach to a Chrome already serving this debug port.")
@click.option("--switch-account", is_flag=True, help="Allow replacing the saved account with another.")
@output_option()
@click.pass_obj
def auth_bootstrap(
    obj: dict[str, Any],
    profile: str,
    cdp_port: int | None,
    switch_account: bool,
    output_format: str,
) -> None:
    """Copy the session from a signed-in Chrome profile (run once, or after it expires).

    Reads the Flow Music cookie over the Chrome debug port and saves it to a 0600 file.
    Starts the profile's Chrome itself (with no window or tab) when it is not running, and
    closes only that one. Never signs in for you and never touches passwords.

    From then on the CLI owns the session. Do not open flowmusic.app in that Chrome
    profile afterwards: the page would present a rotated token and sign both out.
    """

    def action() -> dict[str, Any]:
        from gflowmusic_cli.bootstrap import bootstrap
        from gflowmusic_cli.client import token_is_accepted

        store = make_store()
        result = bootstrap(
            store,
            profile=profile,
            cdp_port=cdp_port,
            switch_account=switch_account,
            validate=lambda s: token_is_accepted(s.access_token),
            progress=lambda message: out.progress(message, quiet=obj["quiet"]),
        )
        session = result.session
        return {
            "schema": 1,
            "status": "ok",
            "profile": profile,
            "email": session.email,
            "user_id": session.user_id,
            "expires_in_s": session.seconds_left(),
            "launched_chrome": result.launched_chrome,
            "refreshed": result.refreshed,
            "source": result.source,
            "session_path": str(store.session_path),
        }

    out.run_command(output_format, action, text=_kv_text)


@auth.command("status")
@click.option("--offline", is_flag=True, help="Only inspect the saved file; no network.")
@output_option()
def auth_status(offline: bool, output_format: str) -> None:
    """Show whether a session is saved and (unless --offline) that Flow Music accepts it."""

    def action() -> dict[str, Any]:
        store = make_store()
        session = store.load()
        if session is None:
            raise AuthMissingError()
        payload: dict[str, Any] = {
            "schema": 1,
            "status": "ok",
            "email": session.email,
            "user_id": session.user_id,
            "verified": False,
        }
        if not offline:
            from gflowmusic_cli.runs import now_iso

            with make_client() as client:
                payload["credits"] = {**client.credits(), "fetched_at": now_iso()}
            payload["verified"] = True
            session = store.load() or session
        payload["expires_in_s"] = session.seconds_left()
        return payload

    out.run_command(output_format, action, text=_kv_text)


@auth.command("refresh")
@output_option()
def auth_refresh(output_format: str) -> None:
    """Rotate the token now (it is refreshed automatically when needed)."""

    def action() -> dict[str, Any]:
        store = make_store()
        store.access_token(force=True)
        session = store.load()
        return {"schema": 1, "status": "ok", "expires_in_s": session.seconds_left() if session else None}

    out.run_command(output_format, action, text=_kv_text)


@cli.command()
@click.argument("prompt", required=False)
@click.option(
    "--prompt-file",
    type=click.File("r", encoding="utf-8"),
    help="Read the prompt from a file ('-' for stdin) instead of the argument.",
)
@generation_options
@output_option(allow_id=True)
@click.pass_obj
def gen(
    obj: dict[str, Any],
    prompt: str | None,
    prompt_file: Any,
    output_format: str,
    **options: Any,
) -> None:
    """Generate a song from PROMPT. [spends credits]

    The Producer agent reads the prompt and usually makes two takes (about 5 credits
    each). Exit 0 with files, 21 when some takes or downloads failed, 46 when the
    Producer asked a question instead of generating (answer it with `follow`).
    """
    if (prompt is None) == (prompt_file is None):
        raise click.UsageError("Give the prompt as an argument or with --prompt-file, not both.")
    try:
        text = prompt if prompt is not None else prompt_file.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise click.UsageError(f"--prompt-file could not be read as UTF-8 text: {exc}") from exc
    request = _build_request(kind="gen", prompt=text, **options)
    out.run_command(
        output_format, lambda: make_runner(obj["quiet"]).start(request), text=_run_text, ids=_run_ids
    )


@cli.command()
@click.argument("conversation_id")
@click.argument("message")
@click.option("--clip", "clip_id", help="The clip the message is about (default: the newest local one).")
@generation_options
@output_option(allow_id=True)
@click.pass_obj
def follow(
    obj: dict[str, Any],
    conversation_id: str,
    message: str,
    clip_id: str | None,
    output_format: str,
    **options: Any,
) -> None:
    """Send MESSAGE in an existing conversation. [spends credits]

    Use it to answer the Producer's question or to ask for a variation ("make an
    instrumental version of the first take").
    """
    from gflowmusic_cli.runs import RunStore

    current = clip_id or RunStore().latest_clip_for_conversation(conversation_id)
    request = _build_request(
        kind="follow", prompt=message, conversation_id=conversation_id, current_clip_id=current, **options
    )
    out.run_command(
        output_format, lambda: make_runner(obj["quiet"]).start(request), text=_run_text, ids=_run_ids
    )


@cli.command()
@click.argument("run_id", required=False)
@click.option("--timeout", type=click.FloatRange(min=30), default=600.0, show_default=True)
@click.option(
    "--job-id",
    help="For a run whose submission outcome is unknown (exit 47): the job it started, once you know it.",
)
@output_option(allow_id=True)
@click.pass_obj
def resume(
    obj: dict[str, Any], run_id: str | None, timeout: float, job_id: str | None, output_format: str
) -> None:
    """Continue an interrupted run, or list unfinished runs when no RUN_ID is given.

    Never submits anything: it picks up the journal of a run that was already sent and
    finishes streaming, waiting and downloading.
    """
    if run_id is None:
        if job_id is not None:
            raise click.UsageError("--job-id needs a RUN_ID.")

        def listing() -> dict[str, Any]:
            from gflowmusic_cli.runs import RunStore, run_brief

            return {"schema": 1, "status": "ok", "runs": [run_brief(r) for r in RunStore().unfinished()]}

        out.run_command(
            output_format,
            listing,
            text=lambda p: (
                "\n".join(f"{r['run_id']}  {r['state']}  {r['created_at']}  {r['prompt']}" for r in p["runs"])
                or "no unfinished runs"
            ),
            ids=lambda p: [r["run_id"] for r in p["runs"]],
        )
        return
    out.run_command(
        output_format,
        lambda: make_runner(obj["quiet"]).resume(run_id, timeout=timeout, job_id=job_id),
        text=_run_text,
        ids=_run_ids,
    )


@cli.command()
@click.argument("operation_id")
@click.option("--wait", is_flag=True, help="Poll until the operation finishes.")
@click.option("--timeout", type=click.FloatRange(min=5), default=300.0, show_default=True)
@output_option()
def status(operation_id: str, wait: bool, timeout: float, output_format: str) -> None:
    """Show the state of one audio operation."""

    def action() -> dict[str, Any]:
        from gflowmusic_cli.states import operation_outcome

        deadline = time.monotonic() + timeout
        with make_client() as client:
            while True:
                operation = client.song_status(operation_id)
                if operation_outcome(operation) is not None or not wait:
                    return {"schema": 1, "status": "ok", "operation": operation}
                if time.monotonic() + POLL_INTERVAL > deadline:
                    state = str(operation.get("status") or "").lower() or "running"
                    raise TransportTimeoutError(
                        f"Operation {operation_id} was still {state}.", next_action="wait"
                    )
                time.sleep(POLL_INTERVAL)

    out.run_command(output_format, action, text=lambda p: _kv_text(p["operation"]))


@cli.command()
@click.argument("clip_ids", nargs=-1, required=True)
@click.option("--raw", is_flag=True, help="Print the API objects unchanged.")
@output_option()
def clip(clip_ids: tuple[str, ...], raw: bool, output_format: str) -> None:
    """Show metadata (title, duration, lyrics, URLs) for one or more clips."""

    def action() -> dict[str, Any]:
        from gflowmusic_cli.runs import clip_fields

        with make_client() as client:
            found = client.clips(list(clip_ids))
        # The API answers an unknown id with `null`, not by leaving the key out.
        known = [i for i in clip_ids if isinstance(found.get(i), dict)]
        missing = [i for i in clip_ids if i not in known]
        if not known:
            raise ConfigurationError(f"No such clip: {', '.join(missing)}.")
        clips: list[Any] = [found[i] if raw else clip_fields(i, found[i]) for i in known]
        return {"schema": 1, "status": "ok", "clips": clips, "missing": missing}

    def text(payload: dict[str, Any]) -> str:
        blocks = [_kv_text(c) for c in payload["clips"]]
        if payload["missing"]:
            blocks.append("missing: " + ", ".join(payload["missing"]))
        return "\n\n".join(blocks)

    out.run_command(output_format, action, text=text)


@cli.command()
@click.argument("clip_id")
@click.option("--audio-format", type=click.Choice(AUDIO_FORMATS), default="mp3", show_default=True)
@click.option(
    "--out",
    "out_dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=Path("."),
    show_default=True,
)
@output_option()
@click.pass_obj
def download(obj: dict[str, Any], clip_id: str, audio_format: str, out_dir: Path, output_format: str) -> None:
    """Download one clip as mp3, m4a or wav. Costs nothing."""

    def action() -> dict[str, Any]:
        from gflowmusic_cli.runs import clip_filename, spawn

        directory = out_dir.expanduser().resolve()
        # The title (for the file name) and the audio are fetched at the same time; the file
        # lands under a clip-only name and is renamed once the title is known.
        staging = directory / f".{clip_filename(None, clip_id, audio_format)}.{os.getpid()}.download"
        with make_client() as client:
            lookup = spawn(client.clips, [clip_id])
            try:
                size = client.download(clip_id, audio_format, staging)
            except BaseException:
                lookup.cancel()
                raise
            title = None
            try:
                entry = lookup.result().get(clip_id)
                title = entry.get("title") if isinstance(entry, dict) else None
            except ConfigurationError:
                pass
            except BaseException:
                with contextlib.suppress(OSError):
                    staging.unlink()
                raise
        destination = directory / clip_filename(title, clip_id, audio_format)
        os.replace(staging, destination)
        out.progress(f"saved {destination}", quiet=obj["quiet"])
        return {
            "schema": 1,
            "status": "ok",
            "clip_id": clip_id,
            "title": title,
            "format": audio_format,
            "path": str(destination),
            "bytes": size,
        }

    out.run_command(output_format, action, text=lambda p: p["path"])


@cli.command()
@click.option("--subscription", is_flag=True, help="Also show the subscription document.")
@output_option()
def credits(subscription: bool, output_format: str) -> None:  # noqa: A001 - the command name
    """Show the credit balance. Deductions lag by about a minute."""

    def action() -> dict[str, Any]:
        from gflowmusic_cli.runs import now_iso

        with make_client() as client:
            payload: dict[str, Any] = {"schema": 1, "status": "ok", **client.credits()}
            payload["fetched_at"] = now_iso()
            if subscription:
                payload["subscription"] = client.subscription()
        return payload

    out.run_command(output_format, action, text=_kv_text)


@cli.command()
@output_option()
def models(output_format: str) -> None:
    """List the music models the account can select."""

    def action() -> dict[str, Any]:
        with make_client() as client:
            return {"schema": 1, "status": "ok", "models": client.models()}

    out.run_command(output_format, action, text=lambda p: out.dumps(p["models"]))


@cli.command()
@click.option("--limit", type=click.IntRange(1, 100), default=30, show_default=True)
@click.option("--offset", type=click.IntRange(min=0), default=0, show_default=True)
@output_option()
def conversations(limit: int, offset: int, output_format: str) -> None:
    """List recent conversations (to find a job after an ambiguous submission)."""

    def action() -> dict[str, Any]:
        with make_client() as client:
            return {
                "schema": 1,
                "status": "ok",
                "conversations": client.conversations(limit=limit, offset=offset),
            }

    def text(payload: dict[str, Any]) -> str:
        rows = [c for c in payload["conversations"] if isinstance(c, dict)]
        lines = [f"{c.get('id')}  {c.get('created_at')}  {c.get('title') or ''}" for c in rows]
        return "\n".join(lines) or "no conversations"

    out.run_command(output_format, action, text=text)


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
