"""One HTTP transport, one timeout, one error type.

Callers map HttpError onto their own behavior through the shared helpers
(http_is_transient, http_is_auth); this module stays generic. The one URL
rewrite here is the worker proxy: every caller (wayback, archive, meta
imports) shares that transport, while tool-specific host handling stays in
the tool (see pkit.wayback.client).

The transport is the standard library (urllib.request): pkit has zero
runtime dependencies. Two simplifications follow from that choice: bodies
are identity-encoded only (no gzip — a few more bytes on the wire, no
decompression layer to own), and connections are not pooled (request
volume makes reuse irrelevant). Redirects are always followed by the loop
in request(), rewritten or not, so one code path replays 301/302/303 as
GET, keeps method and body on 307/308, and applies one Authorization
policy on every hop. Each request owns its connection, released with its
response body — there is nothing to close on the client itself.

worker_proxy defaults to the [http] config section: worker_proxy /
PKIT_HTTP_WORKER_PROXY. None inherits that global value; a non-empty
string overrides it; "" explicitly disables it for that client. Its value
is the full prefix up to and including the query assignment
("https://worker.example/?url="); the URL follows percent-encoded.

Downloads are this client's own streaming loop with stdlib Range resume:
resume=True continues an existing partial dest from its byte offset
(206 appended after a verified Content-Range, 200 restarting from zero,
416 treated as "already complete" for the caller's hash check), and
progress draws one compact carriage-returned line on a TTY stderr,
throttled, when progress is True or None with a TTY attached.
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

from pkit.lib import CHUNK_SIZE, config
from pkit.lib.errors import PkitError
from pkit.version import get_version

__all__ = ["HttpClient", "HttpError", "Response", "http_is_auth", "http_is_transient"]

MAX_REDIRECTS = 10
_REDIRECT_STATUSES = frozenset((301, 302, 303, 307, 308))
# Characters quote() may leave alone: the RFC 3986 reserved set plus "%"
# (so existing escapes are never doubled). Everything non-ASCII — and the
# few ASCII characters that are genuinely illegal in a URL — gets escaped.
_WIRE_SAFE = "!#$%&'()*+,/:;=?@[%]"
_PROGRESS_INTERVAL = 0.25  # seconds between inline progress lines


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
    """True when retrying later is expected to work: no response, 429, or 5xx."""
    return exc.status_code is None or exc.status_code == 429 or exc.status_code >= 500


def http_is_auth(exc: HttpError) -> bool:
    """True when the failure is an authentication/authorization one (401/403)."""
    return exc.status_code in (401, 403)


def _http_config() -> dict[str, str]:
    """Load the [http] section: the global worker proxy."""
    return config.resolve(config.load(), "http", {"worker_proxy": ""})


def global_worker_proxy() -> str:
    """The resolved global [http] worker proxy (PKIT_HTTP_WORKER_PROXY > config > "")."""
    return _http_config()["worker_proxy"]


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
    bodies; a body that ends before Content-Length, or a transport error
    while reading, raises HttpError (status_code=None, so truncated
    responses map to the transient exit code) instead of a silent short
    read or a raw http.client exception.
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
        try:
            data = self._body.read() if size < 0 else self._body.read(size)
            self._received += len(data)
            if not data and self._length is not None and self._received < self._length:
                # http.client returns a short read silently when the connection
                # dies mid-body; a download must not finish quietly truncated.
                raise http.client.IncompleteRead(data, self._length - self._received)
        except (OSError, http.client.HTTPException) as exc:
            raise HttpError(str(exc)) from exc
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
        # parts.hostname is lowercased, so a plain replace() misses a
        # mixed-case netloc ("EXÄMPLE.com"): rebuild it, keeping any
        # userinfo and port around the IDNA form of the host.
        userinfo, _, hostport = netloc.rpartition("@")
        port = hostport.rsplit(":", 1)[-1] if ":" in hostport else ""
        idna = host.encode("idna").decode("ascii")
        netloc = f"{userinfo}@{idna}" if userinfo else idna
        if port:
            netloc = f"{netloc}:{port}"
    path = quote(parts.path, safe=_WIRE_SAFE)
    query = quote(parts.query, safe=_WIRE_SAFE)
    return urlunsplit((parts.scheme, netloc, path, query, parts.fragment))


def _size(value: float) -> str:
    """Bytes in the KiB/MiB family: "512B", "1.5KiB", "20MiB"."""
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.1f}".rstrip("0").rstrip(".") + unit
        value /= 1024
    return f"{value:.1f}".rstrip("0").rstrip(".") + "TiB"


def _progress_line(received: int, total: int | None, rate: float) -> str:
    """One compact inline progress line: "12.3MiB/20MiB 61% 2.5MiB/s"."""
    total_text = _size(total) if total is not None else "?"
    percent = f"{100 * received / total:.0f}%" if total else "?"
    return f"{_size(received)}/{total_text} {percent} {_size(rate)}/s"


class HttpClient:
    """The stdlib transport with a default timeout and typed errors.

    resolve_url rewrites every outgoing URL through the worker proxy:
    the whole URL percent-encoded after the configured prefix. Redirects
    are always followed manually so each hop is rewritten and one auth
    policy applies everywhere. State is configuration, not resources:
    each request owns its connection, so there is no close().
    """

    def __init__(
        self,
        *,
        timeout: float | None = 120.0,
        headers: dict[str, str] | None = None,
        worker_proxy: str | None = None,
    ) -> None:
        self.timeout = timeout
        self.worker_proxy = config.resolve_worker_proxy(worker_proxy, None, global_worker_proxy())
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
    ) -> Response:
        """Perform one request and raise HttpError on transport/HTTP failure.

        A `timeout` overrides the client default for this call. The URL is
        rewritten through resolve_url and redirects are followed manually:
        301/302/303 become GET without a body, 307/308 keep the method and
        body, and Authorization is dropped when a redirect leaves the
        trusted hosts — decided on the unwrapped hop URLs, so a hop to
        another origin drops it even when both wire URLs sit on the
        worker proxy's host.
        """
        request_timeout = self.timeout if timeout is None else timeout
        origin = _with_params(url, params)  # the hop URL before any rewriting
        current = self.resolve_url(origin)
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
                if response.status_code >= 400:
                    # Read and close before raising: the exception (and any
                    # chain it travels in) must not pin the socket open.
                    try:
                        text = response.text
                    finally:
                        response.close()
                    raise HttpError(
                        f"HTTP {response.status_code}: {url}",
                        status_code=response.status_code,
                        body=text,
                    )
                return response
            # Intermediate bodies are never read; only the final one is.
            response.close()
            hop = urljoin(origin, location)  # the next hop, still unwrapped
            target = self.resolve_url(urljoin(current, location))
            if response.status_code in (301, 302, 303):
                hop_method, hop_body = "GET", None
            hop_headers = self._hop_headers(hop_headers, origin, hop)
            origin, current = hop, target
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

    def _hop_headers(self, headers: dict[str, str], origin: str, target: str) -> dict[str, str]:
        """Headers for the next hop: Authorization survives only same-host hops.

        The hosts compared are the unwrapped hop URLs, so a redirect to
        another origin host drops the header even when both wire requests
        route through the worker proxy's own host; anything staying on
        the current origin (or a relative hop) keeps it.
        """
        origin_host = urlsplit(origin).hostname
        target_host = urlsplit(target).hostname
        if not target_host or target_host == origin_host:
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
        """Stream a URL to a file, optionally resuming, with inline TTY progress.

        The caller owns the destination. resume=True continues an existing
        partial dest from its byte offset: the Range request is verified
        against Content-Range before appending (206), a server that ignored
        the Range restarts from zero (200), and 416 means the dest is
        already complete — returned as-is for the caller's hash check. On a
        mid-stream failure a resume keeps the partial dest on disk for the
        next retry; without resume the half-written dest is removed.

        progress draws one compact carriage-returned line on stderr —
        "12.3MiB/20MiB 61% 2.5MiB/s" — when True (or None with a TTY),
        throttled to one line every 0.25s and closed with a newline; a
        non-TTY stderr (pipes, logs, batch runs) stays silent.
        """
        path = Path(dest)
        path.parent.mkdir(parents=True, exist_ok=True)
        offset = path.stat().st_size if resume and path.exists() else 0
        headers = {"Range": f"bytes={offset}-"} if offset > 0 else None
        try:
            response = self.request("GET", url, headers=headers)
        except HttpError as exc:
            if offset > 0 and exc.status_code == 416:
                # The range starts past the end: dest is already complete.
                # The caller hash-verifies it and may delete and retry.
                return path
            raise
        try:
            if response.status_code == 206:
                offset = self._verify_range(response, offset)
                mode = "ab" if offset > 0 else "wb"
            else:
                # 200 (Range ignored) or a spontaneous 206 with no offset:
                # stream the whole body from byte zero.
                offset = 0
                mode = "wb"
            self._stream(response, path, offset, mode, progress=progress)
        except OSError as exc:
            # Response reads already raise HttpError; this is the local
            # write side of the stream.
            if not resume:
                path.unlink(missing_ok=True)
            raise HttpError(str(exc)) from exc
        except BaseException:
            if not resume:
                path.unlink(missing_ok=True)
            raise
        finally:
            response.close()
        return path

    def _verify_range(self, response: Response, offset: int) -> int:
        """Validate a 206 against the offset we asked for.

        A matching Content-Range ("bytes {offset}-...") keeps the offset
        (append mode); a malformed or mismatched one falls back to a
        full truncating download from zero.
        """
        content_range = response.headers.get("Content-Range") or ""
        prefix = f"bytes {offset}-"
        if content_range.startswith(prefix):
            return offset
        return 0

    def _stream(
        self,
        response: Response,
        path: Path,
        offset: int,
        mode: str,
        *,
        progress: bool | None,
    ) -> None:
        """Stream the body into path; compute total, rate and progress."""
        length = response.headers.get("Content-Length") or ""
        body = int(length) if length.isdigit() else None
        if mode == "ab":
            # A 206's Content-Length is the remaining tail, not the whole.
            total = offset + body if body is not None else None
        else:
            total = body
        show = progress if progress is not None else sys.stderr.isatty()
        reporter = _Reporter(sys.stderr) if show else None
        received = offset
        start = time.monotonic()
        try:
            with path.open(mode) as handle:
                # Empty chunks are a no-op write; no guard needed.
                while chunk := response.read(CHUNK_SIZE):
                    handle.write(chunk)
                    received += len(chunk)
                    if reporter is not None:
                        elapsed = max(time.monotonic() - start, 1e-9)
                        reporter.update(received, total, received - offset, elapsed)
        finally:
            if reporter is not None:
                reporter.finish()


class _Reporter:
    """One carriage-returned progress line on stderr, throttled.

    Diagnostics only, never correctness: the caller still verifies bytes.
    """

    def __init__(self, stream) -> None:
        self._stream = stream
        self._last = 0.0

    def update(self, received: int, total: int | None, delta: int, elapsed: float) -> None:
        now = time.monotonic()
        if now - self._last < _PROGRESS_INTERVAL:
            return
        self._last = now
        rate = delta / elapsed if elapsed > 0 else 0.0
        self._stream.write(_progress_line(received, total, rate) + "\r")
        self._stream.flush()

    def finish(self) -> None:
        self._stream.write("\n")
        self._stream.flush()
