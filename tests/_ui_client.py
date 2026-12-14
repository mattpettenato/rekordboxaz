"""Start one of the local UI servers on an ephemeral port and talk to it.

`http.client` rather than `urllib` because these tests need to send a `Host`
header the library would otherwise fill in, and to send a body with no
`Content-Type` at all.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection
from typing import Any

from rekordboxaz import local_server


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")


@contextmanager
def running(handler: type, state: Any) -> Iterator[local_server.LocalServer]:
    server = local_server.make_server(handler, 0, state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def call(
    server: local_server.LocalServer,
    path: str = "/",
    *,
    method: str = "GET",
    body: bytes | str | None = None,
    headers: dict[str, str] | None = None,
    host: str | None = None,
    origin: str | None = None,
    json_body: Any = None,
) -> Response:
    """One request. Defaults to what the server's own page would send."""
    port = server.server_address[1]
    sent = {"Host": host or f"127.0.0.1:{port}"}
    if origin is not None:
        sent["Origin"] = origin
    if json_body is not None:
        body = json.dumps(json_body)
        sent["Content-Type"] = "application/json"
    sent.update(headers or {})
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=sent)
        response = conn.getresponse()
        return Response(response.status, {k.lower(): v for k, v in response.getheaders()}, response.read())
    finally:
        conn.close()


def same_origin(server: local_server.LocalServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"
