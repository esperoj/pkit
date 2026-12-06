"""One HTTP transport, one timeout, one error type.

Callers map HttpError onto their own taxonomy or use http_is_transient /
http_is_auth; this module stays generic. The one URL rewrite here is the
worker proxy: every caller (wayback, archive, meta imports) shares that
transport, while tool-specific host handling stays in the tool (see
pkit.wayback.client).

The transport is the standard library (urllib.request): pkit has zero
runtime dependencies. Two simplifications follow from that choice: bodies
are identity-encoded only (no gzip — a few more bytes on the wire, no
decompression layer to own), and connections are not pooled (request
volume makes reuse irrelevant). Redirects are always followed by the loop
in request(), rewritten or not, so one code path replays 301/302/303 as
GET, keeps method and body on 307/308, and applies one Authorization
policy on every hop.

worker_proxy defaults to the [http] config section: worker_proxy /
PKIT_HTTP_WORKER_PROXY. None inherits that global value; a non-empty
string overrides it; "" explicitly disables it for that client. Its value
is the full prefix up to and including the query assignment
("https://worker.example/?url="); the URL follows percent-encoded.
"""

import email.message
import http.client
import json
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, OpenerDirector, Request, build_opener

from pkit.lib import CHUNK_SIZE, PkitError, config
from pkit.version import get_version

__all__ = [
    "HttpClient",
    "HttpError",
    "Response",
    "http_is_auth",
    "http_is_transient",
]

MAX_REDIRECTS = 10
_REDIRECT_STATUSES = frozenset((301, 302, 303, 307, 308))
_PROGRESS_INTERVAL = 0.25
# Characters quote() may leave alone: the RFC 3986 reserved set plus "%"
# (so existing escapes are never doubled). Everything non-ASCII — and the
# few ASCII characters that are genuinely illegal in a URL — gets escaped.
_WIRE_SAFE = "!#$%&'()*+,/:;=?@[%]"


class HttpError(PkitError):
    """HTTP failure. status_code is None when no response arrived.

    body carries the response text so callers can surface a useful
    diagnostic ("HTTP 401: Unauthorized") without re-fetching.
    """

    def __init__(self, message: str, *, status_code: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def http_is_transient(exc: HttpError) -> bool:
    """True when the HTTP failure is retry-safe (network drop, 429, or 5xx)."""
    return exc.status_code is None or exc.status_code == 429 or exc.status_code >= 500


def http_is_auth(exc: HttpError) -> bool:
    """True when the HTTP failure is an authentication/authorization error (401/403)."""
    return exc.status_code in (401, 403)


def _http_config() -> dict[str, str]:
    """Load the [http] section: the global worker proxy."""
    return config.resolve(config.load(), "http", {"worker_proxy": ""})


class _NoRedirect(HTTPRedirectHandler):
    """Keep 3xx out of urllib's own redirect machinery.

    Redirects are followed by HttpClient itself (rewriting each hop and
    applying its auth policy), so the handler declines them: the response
    then arrives as an HTTPError, which is response-like.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Response:
    """One HTTP response: status, headers, and a readable body.

    Wraps whatever urllib produced: an http.client.HTTPResponse for a 2xx,
    and a urllib.error.HTTPError for any other status (it is response-like:
    .code/.headers/.read()), so callers see one shape. headers.get is
    case-insensitive; json() raises ValueError on non-JSON and empty
    bodies; a body that ends before Content-Length raises IncompleteRead
    instead of passing as a silent short read.
    """

    def __init__(self, status_code: int, headers: email.message.Message, body: IO[bytes]) -> None:
        self.status_code = status_code
        self.headers = headers
        self._body = body
        length = headers.get("Content-Length") or ""
        self._length = int(length) if length.isdigit() else None
        self._received = 0
        self._content: bytes | None = None

    @property
    def content(self) -> bytes:
        """The full body, cached after the first read."""
        if self._content is None:
            self._content = self.read()
        return self._content

    @property
    def text(self) -> str:
        """The body decoded as the declared charset (utf-8 by default)."""
        charset = self.headers.get_content_charset() or "utf-8"
        return self.content.decode(charset, "replace")

    def json(self) -> Any:
        """Parse the body as JSON; ValueError when it is not JSON (or empty)."""
        return json.loads(self.text)

    def read(self, size: int = -1) -> bytes:
        """Read up to size bytes of the body (all of it when size is negative)."""
        data = self._body.read() if size < 0 else self._body.read(size)
        self._received += len(data)
        if not data and self._length is not None and self._received < self._length:
            # http.client returns a short read silently when the connection
            # dies mid-body; a download must not finish quietly truncated.
            raise http.client.IncompleteRead(data, self._length - self._received)
        return data

    def close(self) -> None:
        """Release the connection; the body is unusable afterwards."""
        self._body.close()


def _with_params(url: str, params: Mapping[str, Any] | None) -> str:
    """Append encoded params to a URL's query string (? or & as needed)."""
    if not params:
        return url
    return f"{url}{'&' if '?' in url else '?'}{urlencode(params)}"


def _encode_url(url: str) -> str:
    """Percent-encode one URL for the wire.

    urllib sends the request line as ASCII: non-ASCII bytes in the path
    or query are UTF-8 percent-escaped (existing % escapes are kept), and
    a non-ASCII host is IDNA-encoded. ASCII URLs pass through unchanged.
    """
    parts = urlsplit(url)
    netloc = parts.netloc
    host = parts.hostname
    if host and not host.isascii():
        netloc = netloc.replace(host, host.encode("idna").decode("ascii"))
    path = quote(parts.path, safe=_WIRE_SAFE)
    query = quote(parts.query, safe=_WIRE_SAFE)
    return urlunsplit((parts.scheme, netloc, path, query, parts.fragment))


def _format_size(value: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.1f}".rstrip("0").rstrip(".") + f" {unit}"
        value /= 1024
    return f"{value:.1f}".rstrip("0").rstrip(".") + " TiB"


def _format_progress(received: int, total: int | None, rate: float) -> str:
    if total is not None and total > 0:
        pct = 100 * received / total
        size = f"{_format_size(received)}/{_format_size(total)} ({pct:.0f}%)"
    else:
        size = _format_size(received)
    return f"{size} {_format_size(rate)}/s"


def _parse_content_range_total(header: str) -> int | None:
    """Extract total byte count from 'bytes start-end/total', or None."""
    total = header.partition("/")[2].strip()
    return int(total) if total.isdigit() else None


class HttpClient:
    """Stdlib HTTP transport with a default timeout, worker proxy, and Range resume.

    resolve_url rewrites every outgoing URL through the worker proxy:
    the whole URL percent-encoded after the configured prefix. Redirects
    are always followed manually so each hop is rewritten and one auth
    policy applies everywhere.
    """

    def __init__(
        self,
        *,
        timeout: float | None = 120.0,
        headers: dict[str, str] | None = None,
        worker_proxy: str | None = None,
    ) -> None:
        cfg = _http_config()
        self.timeout = timeout
        self.worker_proxy = config.resolve_worker_proxy(worker_proxy, None, cfg["worker_proxy"])
        self._headers: dict[str, str] = {"User-Agent": f"pkit/{get_version()}"}
        if headers:
            self._headers.update(headers)
        # Default handlers (env proxies, verified TLS) plus no-redirect.
        self._opener: OpenerDirector = build_opener(_NoRedirect())

    def resolve_url(self, url: str) -> str:
        """Wrap one URL in the worker proxy, or return it unchanged.

        The prefix is the full transport up to its query assignment; the
        URL follows percent-encoded as one value. A URL already on the
        worker (as after a redirect it kept on itself) passes through
        unchanged, so the rewrite stays idempotent.
        """
        if not self.worker_proxy:
            return url
        base = self.worker_proxy.partition("?")[0]
        if url.startswith(base):
            return url
        return f"{self.worker_proxy}{quote(url, safe='')}"

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        data: Mapping[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        ok_statuses: frozenset[int] = frozenset(),
    ) -> Response:
        """Perform one request and raise HttpError on transport/HTTP failure.

        A `timeout` overrides the client default for this call. The URL is
        rewritten through resolve_url and redirects are followed manually:
        301/302/303 become GET without a body, 307/308 keep the method and
        body, and Authorization is dropped when a redirect leaves the
        trusted hosts.
        """
        request_timeout = self.timeout if timeout is None else timeout
        current = self.resolve_url(_with_params(url, params))
        body = urlencode(data).encode() if data else None
        hop_headers = dict(self._headers)
        if headers:
            hop_headers.update(headers)
        hop_method, hop_body = method, body
        for _ in range(MAX_REDIRECTS + 1):
            response = self._send(
                hop_method, current, headers=hop_headers, body=hop_body, timeout=request_timeout
            )
            location = response.headers.get("Location")
            if response.status_code not in _REDIRECT_STATUSES or not location:
                if response.status_code >= 400 and response.status_code not in ok_statuses:
                    # Read and close before raising: the exception (and any
                    # chain it travels in) must not pin the socket open.
                    text = response.text
                    response.close()
                    raise HttpError(
                        f"HTTP {response.status_code}: {url}",
                        status_code=response.status_code,
                        body=text,
                    )
                return response
            # Intermediate bodies are never read; only the final one is.
            response.close()
            target = self.resolve_url(urljoin(current, location))
            if response.status_code in (301, 302, 303):
                hop_method, hop_body = "GET", None
            hop_headers = self._hop_headers(hop_headers, current, target)
            current = target
        raise HttpError(f"too many redirects (max {MAX_REDIRECTS}) following {url}")

    def _send(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float | None,
    ) -> Response:
        """One request, no redirects: the single line all network traffic crosses."""
        request = Request(_encode_url(url), data=body, headers=headers, method=method)
        try:
            raw = self._opener.open(request, timeout=timeout)
        except HTTPError as exc:
            # HTTPError is response-like: .code/.headers/.read() carry the
            # 3xx/4xx/5xx response that did arrive.
            raw = exc
        except (URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            raise HttpError(str(exc)) from exc
        return Response(raw.code, raw.headers, raw)

    def _hop_headers(self, headers: dict[str, str], current: str, target: str) -> dict[str, str]:
        """Headers for the next hop: Authorization survives only same-host hops.

        A worker-proxied hop stays on the proxy's own host after
        resolve_url, so it passes unchanged; anything that leaves the
        current host loses the header.
        """
        current_host = urlsplit(current).hostname
        target_host = urlsplit(target).hostname
        if not target_host or target_host == current_host:
            return headers
        hop = dict(headers)
        hop.pop("Authorization", None)
        return hop

    def download(
        self,
        url: str,
        dest: str | Path,
        *,
        resume: bool = False,
        progress: bool | None = None,
    ) -> Path:
        """Stream a URL to dest with optional HTTP Range resume and inline TTY progress.

        When resume=True and dest already has bytes, sends Range: bytes=<offset>-:
        - 206 with matching Content-Range appends from offset; malformed Content-Range
          falls back to truncating from byte 0.
        - 200 truncates and streams from byte 0.
        - 416 with offset > 0 returns dest cleanly (caller verifies integrity).

        On failure, partial dest is preserved when resume=True and unlinked when
        resume=False. When progress is True (or None on a stderr TTY), prints a
        throttled carriage-returned line to stderr.
        """
        path = Path(dest)
        path.parent.mkdir(parents=True, exist_ok=True)
        offset = path.stat().st_size if resume and path.is_file() else 0
        req_headers = {"Range": f"bytes={offset}-"} if offset > 0 else None
        response = self.request("GET", url, headers=req_headers, ok_statuses=frozenset({416}))

        if response.status_code == 416:
            response.close()
            if offset > 0:
                return path
            raise HttpError(f"HTTP 416: {url}", status_code=416)

        content_range = response.headers.get("Content-Range") or ""
        if response.status_code == 206 and offset > 0 and content_range.startswith(f"bytes {offset}-"):
            mode = "ab"
            received = offset
            total = _parse_content_range_total(content_range)
        else:
            mode = "wb"
            received = 0
            length = response.headers.get("Content-Length") or ""
            total = int(length) if length.isdigit() else None

        show_progress = sys.stderr.isatty() if progress is None else progress
        start = time.monotonic()
        session_bytes = 0
        last_print = start - _PROGRESS_INTERVAL
        printed = False

        try:
            with path.open(mode) as handle:
                while chunk := response.read(CHUNK_SIZE):
                    handle.write(chunk)
                    received += len(chunk)
                    session_bytes += len(chunk)
                    if show_progress:
                        now = time.monotonic()
                        if now - last_print >= _PROGRESS_INTERVAL:
                            elapsed = max(now - start, 1e-9)
                            line = _format_progress(received, total, session_bytes / elapsed)
                            sys.stderr.write(f"{line}\r")
                            sys.stderr.flush()
                            last_print = now
                            printed = True
            if show_progress and (printed or received > 0):
                elapsed = max(time.monotonic() - start, 1e-9)
                line = _format_progress(received, total, session_bytes / elapsed)
                sys.stderr.write(f"{line}\n")
                sys.stderr.flush()
        except (OSError, http.client.HTTPException) as exc:
            if printed:
                sys.stderr.write("\n")
                sys.stderr.flush()
            if not resume:
                path.unlink(missing_ok=True)
            raise HttpError(str(exc)) from exc
        except BaseException:
            if printed:
                sys.stderr.write("\n")
                sys.stderr.flush()
            if not resume:
                path.unlink(missing_ok=True)
            raise
        finally:
            response.close()
        return path
