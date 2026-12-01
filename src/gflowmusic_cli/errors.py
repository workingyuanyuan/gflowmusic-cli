"""Domain errors, their exit codes, and the fields an agent branches on.

The shape follows gflow-cli: an RFC 9457 problem document plus ``charged`` (may Flow Music
have billed this?), ``next_action`` (what the caller should do) and ``retryable``. Exit
codes are gflow-cli's stable core ("v2"): 3 auth, 10 forbidden, 11 configuration, 21
partial, 37 credits, 40 rate limit, 42 network, 43 wire format, 44 timeout. Two codes are
specific to this tool: 46 (the Producer asked a question instead of generating) and 47
(a submission whose outcome is unknown).
"""

from __future__ import annotations

import re
from typing import Any, Literal

Charged = Literal["no", "maybe", "yes"]
NextAction = Literal["retry", "retry_after", "wait", "reauth", "fix_input", "reconcile", "none"]

RETRY_ACTIONS = frozenset({"retry", "retry_after"})

EXIT_OK = 0
EXIT_PARTIAL = 21
EXIT_NEEDS_INPUT = 46
EXIT_INTERRUPTED = 130

_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_GOOGLE_TOKEN = re.compile(r"ya29\.[\w.-]+")
_TOKEN_FIELD = re.compile(
    r'("(?:refresh_token|access_token|provider_token|provider_refresh_token|id_token|apikey)"\s*:\s*")[^"]+'
)
_BEARER = re.compile(r"(?i)(bearer\s+)[\w.~+/=-]+")


def redact(text: str) -> str:
    """Mask anything in *text* that looks like a credential."""
    text = _JWT.sub("<JWT>", text)
    text = _GOOGLE_TOKEN.sub("<GOOGLE_TOKEN>", text)
    text = _TOKEN_FIELD.sub(r"\1<REDACTED>", text)
    return _BEARER.sub(r"\1<REDACTED>", text)


class GFlowMusicError(Exception):
    """Base class. Subclasses set the stable identity; instances carry the occurrence."""

    slug = "error"
    title = "gflowmusic error"
    exit_code = 1
    charged: Charged = "no"
    next_action: NextAction = "none"
    default_hint: str | None = None

    def __init__(
        self,
        detail: str = "",
        *,
        status: int | None = None,
        hint: str | None = None,
        charged: Charged | None = None,
        next_action: NextAction | None = None,
        retry_after: float | None = None,
        run_id: str | None = None,
    ) -> None:
        super().__init__(detail or self.title)
        self.detail = redact(detail)
        self.status = status
        self.hint = hint or self.default_hint
        if charged is not None:
            self.charged = charged
        if next_action is not None:
            self.next_action = next_action
        self.retry_after = retry_after
        self.run_id = run_id

    @property
    def retryable(self) -> bool:
        return self.next_action in RETRY_ACTIONS

    def to_problem(self) -> dict[str, Any]:
        problem: dict[str, Any] = {
            "type": f"urn:gflowmusic:error:{self.slug}",
            "title": self.title,
            "class": type(self).__name__,
            "exit_code": self.exit_code,
            "charged": self.charged,
            "next_action": self.next_action,
            "retryable": self.retryable,
        }
        if self.detail:
            problem["detail"] = self.detail
        if self.status is not None:
            problem["status"] = self.status
        if self.hint:
            problem["remediation_hint"] = self.hint
        if self.retry_after is not None:
            problem["retry_after"] = self.retry_after
        if self.run_id:
            problem["run_id"] = self.run_id
        return problem


class AuthMissingError(GFlowMusicError):
    slug = "auth-missing"
    title = "No saved Flow Music session"
    exit_code = 3
    next_action = "reauth"
    default_hint = "Run `gflowmusic auth bootstrap`."


class AuthExpiredError(GFlowMusicError):
    slug = "auth-expired"
    title = "Flow Music session expired or was rejected"
    exit_code = 3
    next_action = "reauth"
    default_hint = (
        "Run `gflowmusic auth bootstrap`. If the Chrome profile is signed out, sign in by hand first."
    )


class ForbiddenError(GFlowMusicError):
    """HTTP 403. Never retried: it means a blocked client or a blocked account."""

    slug = "forbidden"
    title = "Flow Music refused the request (403)"
    exit_code = 10
    default_hint = "Stop. Do not retry in a loop: check the account in the browser before trying again."


class ConfigurationError(GFlowMusicError):
    slug = "configuration"
    title = "Invalid configuration or input"
    exit_code = 11
    next_action = "fix_input"


class RunBusyError(ConfigurationError):
    slug = "run-busy"
    title = "Another process is working on this run"
    next_action = "wait"


class JournalError(GFlowMusicError):
    """The run journal could not be written after the job was accepted."""

    slug = "journal"
    title = "Could not write the run journal"
    exit_code = 1
    charged = "maybe"
    next_action = "reconcile"


class BrowserError(GFlowMusicError):
    slug = "browser"
    title = "Could not read the session from Chrome"
    exit_code = 15


class PartialError(GFlowMusicError):
    slug = "partial"
    title = "Some takes or downloads failed"
    exit_code = EXIT_PARTIAL
    charged = "yes"
    next_action = "reconcile"


class GenerationFailedError(GFlowMusicError):
    slug = "generation-failed"
    title = "Flow Music did not produce audio"
    exit_code = 31
    charged = "maybe"


class InsufficientCreditsError(GFlowMusicError):
    slug = "insufficient-credits"
    title = "Not enough Flow Music credits"
    exit_code = 37
    next_action = "wait"
    default_hint = "Credits refill daily and monthly; check `gflowmusic credits`."


class RateLimitError(GFlowMusicError):
    slug = "rate-limit"
    title = "Flow Music rate limit reached (429)"
    exit_code = 40
    next_action = "retry_after"


class NetworkError(GFlowMusicError):
    slug = "network"
    title = "Network error talking to Flow Music"
    exit_code = 42
    next_action = "retry"


class WireFormatError(GFlowMusicError):
    slug = "wire-format"
    title = "Flow Music answered in an unexpected format"
    exit_code = 43
    default_hint = "The unofficial API may have changed; see docs/FLOWMUSIC_API.md."


class TransportTimeoutError(GFlowMusicError):
    slug = "timeout"
    title = "Timed out waiting for Flow Music"
    exit_code = 44
    next_action = "retry"


class AmbiguousSubmitError(GFlowMusicError):
    """The request that starts a job was sent but its outcome is unknown."""

    slug = "ambiguous-submit"
    title = "Submission outcome unknown"
    exit_code = 47
    charged = "maybe"
    next_action = "reconcile"
    default_hint = (
        "Do NOT submit again blindly. Check `gflowmusic conversations` or the web UI for a new song."
    )


class ApiError(GFlowMusicError):
    slug = "api"
    title = "Flow Music API error"
    exit_code = 1


class InterruptedRunError(GFlowMusicError):
    slug = "interrupted"
    title = "Interrupted"
    exit_code = EXIT_INTERRUPTED
    next_action = "reconcile"
