"""A small Server-Sent Events decoder (WHATWG rules, the subset Flow Music uses)."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SSEEvent:
    id: str | None
    event: str
    data: str

    def json(self) -> Any:
        """The data parsed as JSON, or None when it is empty or not JSON."""
        if not self.data:
            return None
        try:
            return json.loads(self.data)
        except ValueError:
            return None


def decode_sse(lines: Iterable[str]) -> Iterator[SSEEvent]:
    """Yield one event per blank-line-terminated block of *lines*.

    Handles CRLF, comment lines, multi-line ``data`` and an ``id`` that is opaque text.
    A block without ``data`` is not dispatched, as the specification says; a trailing block
    that the stream cut off before its blank line is dropped, so a resumed stream replays it.
    """
    event = ""
    data: list[str] = []
    last_id: str | None = None
    for raw in lines:
        line = raw.rstrip("\r\n")
        if line == "":
            if data:
                yield SSEEvent(id=last_id, event=event or "message", data="\n".join(data))
            event = ""
            data = []
            continue
        if line.startswith(":"):
            continue
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
        elif field == "id" and "\0" not in value:
            last_id = value
