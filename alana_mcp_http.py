"""Plain request and response values shared by the MCP endpoint and the sign-in proxy."""

from __future__ import annotations

import json
from dataclasses import dataclass

# Largest request body either surface accepts; larger declared bodies get 413.
MAX_BODY_BYTES = 65536


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: str
    headers: dict[str, str]
    body: bytes
    declared_length: int
    client: str


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    headers: tuple[tuple[str, str], ...] = ()


def json_response(status: int, payload: object, headers: tuple[tuple[str, str], ...] = ()) -> Response:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return Response(
        status,
        body,
        (("Content-Type", "application/json"), ("Cache-Control", "no-store"), *headers),
    )


def html_response(status: int, text: str, headers: tuple[tuple[str, str], ...] = ()) -> Response:
    return Response(
        status,
        text.encode(),
        (("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store"), *headers),
    )
