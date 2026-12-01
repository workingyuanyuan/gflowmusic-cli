"""What the CLI prints: one JSON document on stdout, progress and human errors on stderr."""

from __future__ import annotations

import json
import os
import sys
import traceback
from collections.abc import Callable
from typing import Any

import click

from gflowmusic_cli.errors import EXIT_NEEDS_INPUT, EXIT_OK, EXIT_PARTIAL, GFlowMusicError, redact

STATUS_EXIT_CODES = {"ok": EXIT_OK, "partial": EXIT_PARTIAL, "needs_input": EXIT_NEEDS_INPUT}

TextRenderer = Callable[[dict[str, Any]], str]
IdLister = Callable[[dict[str, Any]], list[str]]


def dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False)


def progress(message: str, *, quiet: bool = False) -> None:
    if not quiet:
        click.echo(f"gflowmusic: {message}", err=True)


def error_payload(exc: GFlowMusicError) -> dict[str, Any]:
    return {"schema": 1, "status": "fail", "error": exc.to_problem()}


def unexpected_payload(exc: BaseException) -> dict[str, Any]:
    """An error the CLI did not classify: it proves nothing about billing."""
    return {
        "schema": 1,
        "status": "fail",
        "error": {
            "type": "urn:gflowmusic:error:unexpected",
            "title": "Unexpected error",
            "class": type(exc).__name__,
            "detail": redact(str(exc))[:500],
            "exit_code": 1,
            "charged": "maybe",
            "next_action": "none",
            "retryable": False,
        },
    }


def emit(
    payload: dict[str, Any],
    output_format: str,
    *,
    text: TextRenderer | None = None,
    ids: IdLister | None = None,
) -> None:
    if output_format == "id" and ids is not None:
        for value in ids(payload):
            click.echo(value)
    elif output_format == "text" and text is not None:
        click.echo(text(payload))
    else:
        click.echo(dumps(payload))


def emit_error(payload: dict[str, Any], output_format: str) -> None:
    """JSON errors go to stdout (one parseable document); other formats explain on stderr."""
    if output_format == "json":
        click.echo(dumps(payload))
        return
    error = payload["error"]
    line = f"error: {error.get('title')}"
    if error.get("detail"):
        line += f": {error['detail']}"
    click.echo(line, err=True)
    if error.get("remediation_hint"):
        click.echo(f"hint: {error['remediation_hint']}", err=True)
    if error.get("run_id"):
        click.echo(f"run: {error['run_id']}", err=True)


def run_command(
    output_format: str,
    action: Callable[[], dict[str, Any]],
    *,
    text: TextRenderer | None = None,
    ids: IdLister | None = None,
) -> None:
    """Run *action*, print its document, and exit with the code its status maps to."""
    try:
        payload = action()
    except GFlowMusicError as exc:
        emit_error(error_payload(exc), output_format)
        sys.exit(exc.exit_code)
    except KeyboardInterrupt:
        click.echo("interrupted", err=True)
        sys.exit(130)
    except click.ClickException:
        raise
    except Exception as exc:
        if os.environ.get("GFLOWMUSIC_DEBUG"):
            click.echo(redact(traceback.format_exc()), err=True)
        emit_error(unexpected_payload(exc), output_format)
        sys.exit(1)
    emit(payload, output_format, text=text, ids=ids)
    sys.exit(STATUS_EXIT_CODES.get(str(payload.get("status")), EXIT_OK))
