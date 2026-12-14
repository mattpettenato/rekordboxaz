"""Shared HTTP plumbing for the two local UIs (`curate` and `review`).

Both servers are stdlib `ThreadingHTTPServer`s bound to loopback with no
authentication, which makes any page in the user's browser a potential client:
it cannot read the responses cross-origin, but a plain form or `fetch` POST
would still reach an endpoint that moves files. `LocalHandler` closes that off
for both servers in one place:

* the `Host` header must be the loopback host:port the server bound to, so a
  rebound DNS name pointing at 127.0.0.1 is refused;
* a state-changing request must be `Content-Type: application/json`, which
  forces a CORS preflight from a foreign origin — and `OPTIONS` is answered
  with 405, never with permissive CORS headers;
* a request that carries an `Origin` must carry this server's own.

Everything else here is the small amount of correctness the two UIs need from a
server: JSON errors instead of tracebacks, containment checks before a file is
read off disk, byte ranges so the player can seek, and request logging through
`logging` rather than the stdlib handler's writes to stderr.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .library import is_supported_audio

log = logging.getLogger("rekordboxaz.server")

#: No endpoint takes more than a handful of short fields.
MAX_BODY_BYTES = 64 * 1024

_READ_CHUNK = 256 * 1024
#: How much of an over-long body to read before giving up on a clean refusal.
_MAX_DRAIN = 1024 * 1024

_LOOPBACK_HOSTS = ("127.0.0.1", "localhost")

_AUDIO_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
    ".aif": "audio/aiff",
    ".aiff": "audio/aiff",
    ".flac": "audio/flac",
    ".fla": "audio/flac",
}

# Inline handlers and <style> blocks are how both pages are written, so script
# and style need 'unsafe-inline'; nothing else is allowed, and no host outside
# the two Google Fonts origins the pages load their typefaces from. Fonts are
# the only remote asset left: the UIs work without them, just in a system face.
_CSP = (
    "default-src 'none'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src https://fonts.gstatic.com; "
    "img-src 'self' data:; "
    "media-src 'self'; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


class HttpError(Exception):
    """An error with the status code and client-safe message to answer with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status} {message}")
        self.status = status
        self.message = message


class LocalServer(ThreadingHTTPServer):
    """Loopback server that knows the host and origin its handler must accept."""

    daemon_threads = True

    allowed_hosts: frozenset[str] = frozenset()
    allowed_origins: frozenset[str] = frozenset()
    #: Whatever the handler needs to answer a request (see each server's _State).
    state: Any = None


def make_server(handler: type[BaseHTTPRequestHandler], port: int, state: Any = None) -> LocalServer:
    """Bind `handler` to 127.0.0.1:`port`, or raise ValueError saying why not."""
    try:
        server = LocalServer(("127.0.0.1", port), handler)
    except OSError as exc:
        raise ValueError(f"cannot serve on port {port}: {exc.strerror or exc}. Pass --port to pick another.") from exc
    bound = server.server_address[1]
    server.allowed_hosts = frozenset(f"{host}:{bound}" for host in _LOOPBACK_HOSTS)
    server.allowed_origins = frozenset(f"http://{host}" for host in server.allowed_hosts)
    server.state = state
    return server


def run(server: LocalServer) -> None:
    """Serve until Ctrl-C, then close the socket."""
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")
    finally:
        server.server_close()


def asset(name: str) -> str:
    """Read a UI asset shipped as package data.

    One `joinpath` argument at a time: `Traversable.joinpath` only takes several
    from Python 3.11 on, and this package supports 3.10.
    """
    return resources.files(__package__).joinpath("static").joinpath(name).read_text(encoding="utf-8")


def contained(raw: str, roots: Sequence[Path]) -> Path:
    """Resolve `raw` and return it only if it sits inside one of `roots`.

    Paths reaching this point come from a user-local database, but a row can
    still be stale, hand-edited or point outside the library through a symlink,
    so containment is checked after resolution rather than trusted.
    """
    path = Path(raw).resolve()
    for root in roots:
        resolved_root = Path(root).resolve()
        if path == resolved_root or resolved_root in path.parents:
            return path
    log.warning("refused a file outside the library: %s", raw)
    raise HttpError(403, "file is outside the library")


class LocalHandler(BaseHTTPRequestHandler):
    """Guards, error handling and response hygiene for a loopback-only UI.

    Subclasses implement `handle_get` / `handle_post` and may raise `HttpError`;
    anything else they raise becomes a logged 500 with no internals in the body.
    """

    server: LocalServer
    server_version = "rekordboxaz"
    sys_version = ""

    #: Package-data files this server serves, by request path.
    assets: Mapping[str, tuple[str, str]] = {}

    #: Set once this request's headers are out, so a late failure cannot write
    #: a second response over the first.
    _responded = False

    # ── subclass interface ──────────────────────────────────────────────────

    def handle_get(self, path: str, params: dict[str, list[str]]) -> None:
        raise HttpError(404, "no such endpoint")

    def handle_post(self, path: str, body: dict[str, Any]) -> None:
        raise HttpError(404, "no such endpoint")

    # ── logging ─────────────────────────────────────────────────────────────

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s %s", self.address_string(), fmt % args)

    def log_error(self, fmt: str, *args: Any) -> None:
        log.warning("%s %s", self.address_string(), fmt % args)

    # ── request dispatch ────────────────────────────────────────────────────

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's interface
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's interface
        self._dispatch("POST")

    def _unsupported(self) -> None:
        self.send_json(405, {"error": "method not allowed"})

    # OPTIONS included: a foreign origin's preflight gets a flat refusal, never
    # an Access-Control-Allow-* header.
    do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _unsupported  # noqa: N815

    def _dispatch(self, method: str) -> None:
        url = urlparse(self.path)
        self._responded = False
        try:
            self._check_caller(state_changing=method == "POST")
            if method == "GET":
                served = self._serve_asset(url.path)
                if not served:
                    self.handle_get(url.path, parse_qs(url.query))
            else:
                self.handle_post(url.path, self.read_json())
        except HttpError as exc:
            self._fail(exc.status, exc.message)
        except (BrokenPipeError, ConnectionResetError):
            # The media element aborts requests routinely; nothing to answer to.
            log.debug("client closed the connection for %s %s", method, self.path)
        # Boundary: a request handler. Whatever one route raises, the socket gets an
        # answer and the server keeps serving; the traceback goes to the log, never
        # to the client.
        except Exception:
            log.exception("%s %s failed", method, self.path)
            self._fail(500, "internal server error")

    def _fail(self, status: int, message: str) -> None:
        """Answer with a JSON error, unless the response is already on the wire."""
        if self._responded:
            log.warning("%s %s failed after the response started: %s", self.command, self.path, message)
            return
        self.send_json(status, {"error": message})

    def _check_caller(self, *, state_changing: bool) -> None:
        host = self.headers.get("Host", "")
        if host not in self.server.allowed_hosts:
            log.warning("refused a request for Host %r", host)
            raise HttpError(403, "unexpected Host header")
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.server.allowed_origins:
            log.warning("refused a request from Origin %r", origin)
            raise HttpError(403, "cross-origin request refused")
        if state_changing:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                raise HttpError(403, "expected Content-Type: application/json")

    def read_json(self) -> dict[str, Any]:
        """The request body as a JSON object. An empty body is an empty object."""
        if self.headers.get("Transfer-Encoding"):
            raise HttpError(411, "a Content-Length is required")
        raw_length = (self.headers.get("Content-Length") or "0").strip()
        if not raw_length.isdigit():
            raise HttpError(411, "a Content-Length is required")
        length = int(raw_length)
        if length > MAX_BODY_BYTES:
            self._drain(length)
            raise HttpError(413, f"request body over {MAX_BODY_BYTES} bytes")
        if not length:
            return {}
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise HttpError(400, "truncated request body")
        try:
            body = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HttpError(400, "body is not valid JSON") from None
        if not isinstance(body, dict):
            raise HttpError(400, "body must be a JSON object")
        return body

    def _drain(self, length: int) -> None:
        """Read a rejected body, so the client gets the 4xx and not a reset socket."""
        remaining = min(length, _MAX_DRAIN)
        while remaining > 0:
            chunk = self.rfile.read(min(_READ_CHUNK, remaining))
            if not chunk:
                return
            remaining -= len(chunk)

    # ── responses ───────────────────────────────────────────────────────────

    def _headers(self, code: int, ctype: str, length: int, extra: Iterable[tuple[str, str]] = ()) -> None:
        self._responded = True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CSP)
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()

    def send_json(self, code: int, payload: Any) -> None:
        self.send_bytes(code, json.dumps(payload).encode("utf-8"), "application/json")

    def send_bytes(self, code: int, body: bytes, ctype: str) -> None:
        self._headers(code, ctype, len(body))
        self.wfile.write(body)

    def _serve_asset(self, path: str) -> bool:
        entry = self.assets.get(path)
        if entry is None:
            return False
        name, ctype = entry
        self.send_bytes(200, asset(name).encode("utf-8"), ctype)
        return True

    def send_audio(self, raw_path: str, roots: Sequence[Path]) -> None:
        """Stream an audio file from inside `roots`, honouring a byte Range."""
        path = contained(raw_path, roots)
        if not is_supported_audio(path):
            raise HttpError(415, f"not a supported audio file: {path.suffix}")
        if not path.is_file():
            raise HttpError(404, "file is gone from the library")
        ctype = _AUDIO_TYPES.get(path.suffix.lower(), "application/octet-stream")
        try:
            size = path.stat().st_size
            span = self._range(size)
            if span is None:
                self._headers(416, "application/json", 0, [("Content-Range", f"bytes */{size}")])
                return
            start, end = span
            with path.open("rb") as handle:
                handle.seek(start)
                remaining = end - start + 1
                partial = (start, end) != (0, max(size - 1, 0))
                extra = [("Accept-Ranges", "bytes")]
                if partial:
                    extra.append(("Content-Range", f"bytes {start}-{end}/{size}"))
                self._headers(206 if partial else 200, ctype, remaining, extra)
                while remaining > 0:
                    chunk = handle.read(min(_READ_CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except OSError as exc:
            log.warning("cannot read %s: %s", path, exc)
            raise HttpError(404, "file cannot be read") from None

    def _range(self, size: int) -> tuple[int, int] | None:
        """The byte range to answer with: the whole file, a span, or None for 416.

        A `Range` header that cannot be parsed is ignored, as the spec allows.
        """
        header = (self.headers.get("Range") or "").strip()
        match = _RANGE_RE.fullmatch(header)
        whole = (0, max(size - 1, 0))
        if not match or not size:
            return whole
        first, last = match.group(1), match.group(2)
        if not first:  # "bytes=-500": the final 500 bytes
            return whole if not last else (max(size - int(last), 0), size - 1)
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
        if start > end or start >= size:
            return None
        return start, end


def require_index(value: object, count: int) -> int:
    """A queue index from a URL segment or a JSON field, else a 404.

    URL segments arrive as text, so a digit string counts as the number it spells.
    """
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < count:
        raise HttpError(404, "no such queue entry")
    return value


def require_str(body: Mapping[str, Any], field: str, *, max_length: int = 400, allow_empty: bool = False) -> str:
    value = body.get(field)
    if not isinstance(value, str):
        raise HttpError(400, f"{field} must be a string")
    value = value.strip()
    if not value and not allow_empty:
        raise HttpError(400, f"{field} must not be empty")
    if len(value) > max_length:
        raise HttpError(400, f"{field} is longer than {max_length} characters")
    return value


def require_choice(body: Mapping[str, Any], field: str, choices: Sequence[str]) -> str:
    value = require_str(body, field)
    if value not in choices:
        raise HttpError(400, f"{field} must be one of {', '.join(choices)}")
    return value


def require_int(body: Mapping[str, Any], field: str, low: int, high: int) -> int:
    value = body.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise HttpError(400, f"{field} must be an integer")
    if not low <= value <= high:
        raise HttpError(400, f"{field} must be between {low} and {high}")
    return value


def optional_choices(body: Mapping[str, Any], field: str, choices: Sequence[str]) -> list[str]:
    value = body.get(field) or []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise HttpError(400, f"{field} must be a list of strings")
    unknown = [item for item in value if item not in choices]
    if unknown:
        raise HttpError(400, f"unknown {field}: {', '.join(unknown[:5])}")
    return value
