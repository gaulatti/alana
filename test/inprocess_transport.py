"""In-memory transport for driving control.Handler and outbound client code without sockets.

Unit tests use this instead of a network server: a request is serialized to bytes, fed to the real
handler class through a fake connection object, and the bytes it writes are parsed back into a
response. Nothing here opens a socket, a thread, or a file descriptor.
"""

import io
import itertools
from email.parser import BytesParser
from http.client import IncompleteRead
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

_PORTS = itertools.count(40000)
_SERVERS: dict[int, "InProcessServer"] = {}

__all__ = [
    "IncompleteRead",
    "HTTPError",
    "InProcessServer",
    "InProcessConnection",
    "Request",
    "open_url",
]


class _Connection:
    """The minimum a StreamRequestHandler needs from a socket."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.sent = bytearray()

    def makefile(self, _mode: str, _buffering: int = -1):
        return io.BytesIO(self.data)

    def sendall(self, data) -> None:
        self.sent.extend(data)


class _Response:
    def __init__(self, url: str, status: int, headers, body: bytes) -> None:
        self.url, self.status, self.headers, self._body = url, status, headers, body

    def read(self) -> bytes:
        body, self._body = self._body, b""
        return body

    def close(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None


class InProcessServer:
    """Stands in for a bound server: it only remembers the handler class under a fake port."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.server_port = next(_PORTS)
        _SERVERS[self.server_port] = self

    def shutdown(self) -> None:
        _SERVERS.pop(self.server_port, None)

    def server_close(self) -> None:
        _SERVERS.pop(self.server_port, None)

    def exchange(self, method: str, target: str, headers: list, body: bytes | None):
        lines = [f"{method} {target} HTTP/1.1", f"Host: 127.0.0.1:{self.server_port}"]
        lines += [f"{name}: {value}" for name, value in headers]
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + (body or b"")
        connection = _Connection(raw)
        self.handler(connection, ("127.0.0.1", 1), self)
        head, _, payload = bytes(connection.sent).partition(b"\r\n\r\n")
        status_line, _, header_block = head.partition(b"\r\n")
        parsed = BytesParser().parsebytes(header_block + b"\r\n\r\n")
        return int(status_line.split()[1]), parsed, payload


def _lookup(url: str) -> InProcessServer:
    return _SERVERS[urlsplit(url).port]


def open_url(request, timeout=None):
    """Same contract as the standard opener: a response, or HTTPError for status >= 400."""
    if isinstance(request, str):
        request = Request(request)
    parts = urlsplit(request.full_url)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    # Request.add_header stores "Idempotency-key"; restore the casing a real client sends.
    headers = [("-".join(w.capitalize() for w in n.split("-")), v) for n, v in request.header_items()]
    if request.data is not None and not any(name.lower() == "content-length" for name, _ in headers):
        headers.append(("Content-Length", str(len(request.data))))
    status, parsed, payload = _lookup(request.full_url).exchange(
        request.get_method(), target, headers, request.data
    )
    declared = parsed.get("Content-Length")
    if declared is not None and len(payload) < int(declared) and status < 400:
        raise IncompleteRead(payload, int(declared) - len(payload))
    if status >= 400:
        raise HTTPError(request.full_url, status, "error", parsed, io.BytesIO(payload))
    return _Response(request.full_url, status, parsed, payload)


class InProcessConnection:
    """putrequest/putheader/endheaders/getresponse, answered in memory."""

    def __init__(self, host: str, port: int) -> None:
        self.port = port
        self.method = self.target = ""
        self.headers: list = []

    def putrequest(self, method: str, target: str) -> None:
        self.method, self.target = method, target

    def putheader(self, name: str, value) -> None:
        self.headers.append((name, str(value)))

    def endheaders(self, body: bytes | None = None) -> None:
        self.status, self.parsed, self.payload = _SERVERS[self.port].exchange(
            self.method, self.target, self.headers, body
        )

    def getresponse(self):
        return _Response(self.target, self.status, self.parsed, self.payload)

    def close(self) -> None:
        return None
