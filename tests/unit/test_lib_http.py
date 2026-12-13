import email.message
import io
from contextlib import contextmanager
from http.client import IncompleteRead
from pathlib import Path
from urllib.parse import parse_qs, quote

import pytest

from pkit.lib.http import HttpClient, HttpError, Response
from pkit.version import get_version


def write_config(tmp_path: Path, body: str, monkeypatch) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(body, encoding="utf-8")
    monkeypatch.setenv("PKIT_CONFIG", str(config_file))


@contextmanager
def _client(**kwargs):
    """HttpClient is stateless (nothing to close); this keeps multi-object
    with-blocks tidy in tests."""
    yield HttpClient(**kwargs)


def sent_headers(server) -> dict[str, str]:
    """The last request's headers, lower-cased: HTTP headers are case-insensitive."""
    return {key.lower(): value for key, value in server.requests[-1]["headers"].items()}


def test_request_returns_json(http_server):
    http_server.route("GET", "/thing", json={"a": 1})

    with _client() as http:
        response = http.request("GET", f"{http_server.url}/thing")

    assert response.status_code == 200
    assert response.json() == {"a": 1}


def test_request_sends_headers_and_params(http_server):
    http_server.route("GET", "/thing", json={})

    with _client(headers={"Accept": "application/json"}) as http:
        http.request("GET", f"{http_server.url}/thing", params={"q": "x"})

    sent = http_server.requests[-1]
    assert sent["path"] == "/thing?q=x"
    assert sent_headers(http_server)["accept"] == "application/json"


def test_request_sends_default_user_agent(http_server):
    http_server.route("GET", "/thing", json={})

    with _client() as http:
        http.request("GET", f"{http_server.url}/thing")

    assert sent_headers(http_server)["user-agent"] == f"pkit/{get_version()}"


def test_request_merges_per_call_headers(http_server):
    http_server.route("GET", "/thing", json={})

    with _client(headers={"Accept": "application/json"}) as http:
        http.request("GET", f"{http_server.url}/thing", headers={"X-Trace": "1"})

    headers = sent_headers(http_server)
    assert headers["accept"] == "application/json"
    assert headers["x-trace"] == "1"


def test_request_appends_params_to_existing_query(http_server):
    http_server.route("GET", "/thing", json={})

    with _client() as http:
        http.request("GET", f"{http_server.url}/thing?a=1", params={"b": "2"})

    assert http_server.requests[-1]["path"] == "/thing?a=1&b=2"


def test_request_posts_form_data(http_server):
    http_server.route("POST", "/submit", json={"ok": True})

    with _client() as http:
        response = http.request(
            "POST", f"{http_server.url}/submit", data={"url": "http://x", "flag": 1}
        )

    assert response.json() == {"ok": True}
    sent = http_server.requests[-1]
    assert parse_qs(sent["body"]) == {"url": ["http://x"], "flag": ["1"]}
    assert sent_headers(http_server)["content-type"] == "application/x-www-form-urlencoded"


def test_request_maps_http_error_with_body(http_server):
    http_server.route("GET", "/thing", status=404, text="nope")

    with _client() as http, pytest.raises(HttpError) as exc:
        http.request("GET", f"{http_server.url}/thing")

    assert exc.value.status_code == 404
    assert exc.value.body == "nope"
    assert f"HTTP 404: {http_server.url}/thing" in str(exc.value)


def test_unrouted_request_is_404(http_server):
    with _client() as http, pytest.raises(HttpError) as exc:
        http.request("GET", f"{http_server.url}/nowhere")

    assert exc.value.status_code == 404


def test_response_headers_get_is_case_insensitive(http_server):
    http_server.route("GET", "/thing", text="ok", headers={"X-Custom-Header": "yes"})

    with _client() as http:
        response = http.request("GET", f"{http_server.url}/thing")

    assert response.headers.get("x-custom-header") == "yes"


def test_response_json_raises_on_non_json_and_empty_bodies(http_server):
    http_server.route("GET", "/empty", text="")
    http_server.route("GET", "/plain", text="not json")

    with _client() as http:
        empty = http.request("GET", f"{http_server.url}/empty")
        plain = http.request("GET", f"{http_server.url}/plain")

    with pytest.raises(ValueError):
        empty.json()
    with pytest.raises(ValueError):
        plain.json()


def test_request_maps_transport_error():
    # Port 1 on localhost is never listening: connection refused, no response.
    with _client() as http, pytest.raises(HttpError) as exc:
        http.request("GET", "http://127.0.0.1:1/thing")

    assert exc.value.status_code is None


def test_request_default_timeout_applies(http_server):
    http_server.route("GET", "/slow", json={}, delay=1.0)

    with _client(timeout=0.2) as http, pytest.raises(HttpError) as exc:
        http.request("GET", f"{http_server.url}/slow")

    assert exc.value.status_code is None


def test_request_timeout_override_applies(http_server):
    """A per-call timeout wins over the (generous) client default."""
    http_server.route("GET", "/slow", json={}, delay=1.0)

    with _client(timeout=5.0) as http, pytest.raises(HttpError) as exc:
        http.request("GET", f"{http_server.url}/slow", timeout=0.2)

    assert exc.value.status_code is None


# --- download: streaming, Range resume, inline progress ----------------------


def test_download_writes_file(http_server, tmp_path):
    http_server.route("GET", "/thing", text="bytes")

    dest = tmp_path / "obj" / "file.bin"
    with _client() as http:
        assert http.download(f"{http_server.url}/thing", dest) == dest

    assert dest.read_bytes() == b"bytes"


def test_download_maps_http_error(http_server, tmp_path):
    http_server.route("GET", "/thing", status=500, text="exploded")

    with _client() as http, pytest.raises(HttpError) as exc:
        http.download(f"{http_server.url}/thing", tmp_path / "gone.bin")

    assert exc.value.status_code == 500
    assert not (tmp_path / "gone.bin").exists()


def test_request_percent_encodes_unicode_path(http_server):
    # The route key is the wire form: non-ASCII arrives percent-encoded.
    http_server.route("GET", "/caf%C3%A9/%E6%BC%A2", text="ok")

    with _client() as http:
        response = http.request("GET", f"{http_server.url}/café/漢")

    assert response.text == "ok"
    assert http_server.requests[-1]["path"] == "/caf%C3%A9/%E6%BC%A2"


@pytest.mark.parametrize("host", ["exämple", "EXÄMPLE"])
def test_request_idna_encodes_unicode_host(host):
    """A non-ASCII host is IDNA-encoded whatever its case, so the failure
    is the lookup (an HttpError), not an unencodable request line."""
    with _client(timeout=1.0) as http, pytest.raises(HttpError) as exc:
        http.request("GET", f"http://{host}.invalid/thing")

    assert exc.value.status_code is None


def test_encode_url_rebuilds_a_mixed_case_idna_netloc():
    """userinfo and port survive the rebuild around the IDNA host."""
    from pkit.lib.http import _encode_url

    assert _encode_url("http://user:pw@EXÄMPLE.invalid:8080/thing") == (
        "http://user:pw@xn--exmple-cua.invalid:8080/thing"
    )


# --- URL rewriting: worker proxy --------------------------------------------


def test_resolve_url_worker_proxy_wraps_encoded():
    http = HttpClient(worker_proxy="https://worker.example/?url=")

    assert http.resolve_url("https://example.com/a b?q=1") == (
        "https://worker.example/?url=https%3A%2F%2Fexample.com%2Fa%20b%3Fq%3D1"
    )


def test_resolve_url_worker_proxy_is_idempotent():
    http = HttpClient(worker_proxy="https://worker.example/?url=")

    once = http.resolve_url("https://example.com/a")

    assert http.resolve_url(once) == once


def test_resolve_url_plain_client_is_identity():
    with _client() as http:
        assert http.resolve_url("https://example.com/a") == "https://example.com/a"


def test_request_routes_through_worker_proxy(http_server):
    http_server.route("GET", "/thing", text="ok")

    with _client(worker_proxy=f"{http_server.url}/?url=") as http:
        response = http.request("GET", "https://example.com/thing")

    assert response.text == "ok"
    assert (
        http_server.requests[-1]["path"] == f"/?url={quote('https://example.com/thing', safe='')}"
    )


def test_download_routes_through_worker_proxy(http_server, tmp_path):
    http_server.route("GET", "/thing", text="bytes")
    dest = tmp_path / "obj.bin"

    with _client(worker_proxy=f"{http_server.url}/?url=") as http:
        assert http.download("https://example.com/thing", dest) == dest

    assert dest.read_bytes() == b"bytes"


def test_request_redirect_keeps_authorization_on_worker_host(http_server):
    """A redirect the worker keeps on itself stays trusted ground."""
    http_server.route("GET", "/red", status=302, headers={"Location": "/next"})
    http_server.route("GET", "/next", text="ok")

    with _client(
        worker_proxy=f"{http_server.url}/?url=", headers={"Authorization": "LOW key:secret"}
    ) as http:
        response = http.request("GET", "https://example.com/red")

    assert response.text == "ok"
    assert http_server.requests[-1]["headers"]["Authorization"] == "LOW key:secret"


def test_request_redirect_keeps_authorization_on_same_origin_hop(http_server):
    """A redirect staying on the origin host (even absolute) keeps the header."""
    http_server.route("GET", "/red", status=302, headers={"Location": "https://a.com/thing"})
    http_server.route("GET", "/thing", text="ok")

    with _client(
        worker_proxy=f"{http_server.url}/?url=", headers={"Authorization": "LOW key:secret"}
    ) as http:
        response = http.request("GET", "https://a.com/red")

    assert response.text == "ok"
    assert http_server.requests[-1]["headers"]["Authorization"] == "LOW key:secret"


def test_request_redirect_drops_authorization_on_cross_host_hop(http_server):
    """A redirect to another origin must lose the header even though both
    wire requests sit on the worker proxy's host — the leak the unwrapped
    hop comparison exists to close."""
    http_server.route("GET", "/red", status=302, headers={"Location": "https://b.com/thing"})
    http_server.route("GET", "/thing", text="ok")

    with _client(
        worker_proxy=f"{http_server.url}/?url=", headers={"Authorization": "LOW key:secret"}
    ) as http:
        response = http.request("GET", "https://a.com/red")

    assert response.text == "ok"
    assert http_server.requests[0]["headers"]["Authorization"] == "LOW key:secret"
    assert "Authorization" not in http_server.requests[-1]["headers"]


# --- URL rewriting: [http] config -------------------------------------------


def test_http_config_loads_worker_proxy(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)

    with _client() as http:
        assert http.worker_proxy == "https://p.example/?url="
        assert http.resolve_url("https://example.com/a") == (
            "https://p.example/?url=https%3A%2F%2Fexample.com%2Fa"
        )


def test_http_config_env_overrides_toml(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)
    monkeypatch.setenv("PKIT_HTTP_WORKER_PROXY", "https://env.example/?url=")

    with _client() as http:
        assert http.worker_proxy == "https://env.example/?url="


def test_explicit_worker_proxy_overrides_config(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)

    with _client(worker_proxy="https://caller.example/?url=") as http:
        assert http.worker_proxy == "https://caller.example/?url="


def test_explicit_empty_worker_proxy_disables_config(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)

    with _client(worker_proxy="") as http:
        assert http.worker_proxy == ""
        assert http.resolve_url("https://example.com/a") == "https://example.com/a"


# --- Manual redirect following (always; one auth policy) --------------------


def test_request_follows_relative_redirect_through_worker_proxy(http_server):
    http_server.route("GET", "/red", status=302, headers={"Location": "/thing"})
    http_server.route("GET", "/thing", json={"ok": True})

    with _client(worker_proxy=f"{http_server.url}/?url=") as http:
        response = http.request("GET", "https://example.com/red")

    assert response.json() == {"ok": True}
    # The relative hop lands on the proxy host itself, so it passes through.
    assert http_server.requests[-1]["target"] == "/thing"


def test_request_follows_absolute_redirect_through_worker_proxy(http_server):
    http_server.route("GET", "/red", status=302, headers={"Location": "https://b.com/thing"})
    http_server.route("GET", "/thing", text="ok")

    with _client(worker_proxy=f"{http_server.url}/?url=") as http:
        response = http.request("GET", "https://a.com/red")

    assert response.text == "ok"
    assert http_server.requests[-1]["target"] == "https://b.com/thing"


def test_request_redirect_303_switches_post_to_get(http_server):
    http_server.route("POST", "/red", status=303, headers={"Location": "/thing"})
    http_server.route("GET", "/thing", json={"ok": True})

    with _client(worker_proxy=f"{http_server.url}/?url=") as http:
        response = http.request("POST", "https://example.com/red", data={"a": 1})

    assert response.json() == {"ok": True}
    final = http_server.requests[-1]
    assert final["method"] == "GET"
    assert final["body"] == ""


def test_request_redirect_307_keeps_post_method_and_body(http_server):
    http_server.route("POST", "/red", status=307, headers={"Location": "/thing"})
    http_server.route("POST", "/thing", json={"ok": True})

    with _client(worker_proxy=f"{http_server.url}/?url=") as http:
        response = http.request("POST", "https://example.com/red", data={"a": "1"})

    assert response.json() == {"ok": True}
    final = http_server.requests[-1]
    assert final["method"] == "POST"
    assert parse_qs(final["body"]) == {"a": ["1"]}


def test_request_redirect_too_many_hops_raises(http_server):
    http_server.route("GET", "/red", status=302, headers={"Location": "/loop"})
    http_server.route("GET", "/loop", status=302, headers={"Location": "/loop"})

    with (
        _client(worker_proxy=f"{http_server.url}/?url=") as http,
        pytest.raises(HttpError) as exc,
    ):
        http.request("GET", "https://example.com/loop")

    assert exc.value.status_code is None
    assert "too many redirects" in str(exc.value)


def test_request_plain_client_follows_redirects_and_drops_cross_host_auth(http_server):
    """Without any rewriting a plain client redirects manually too, with the
    same Authorization policy: localhost (a different host) never sees it."""
    http_server.route(
        "GET",
        "/thing",
        status=302,
        headers={"Location": f"http://localhost:{http_server.port}/other"},
    )
    http_server.route("GET", "/other", text="ok")

    with _client(headers={"Authorization": "LOW key:secret"}) as http:
        response = http.request("GET", f"{http_server.url}/thing")

    assert response.text == "ok"
    assert "Authorization" not in http_server.requests[-1]["headers"]


def test_request_maps_transport_error_while_rewriting():
    # Port 1 on localhost is never listening: connection refused, no response.
    with (
        _client(worker_proxy="http://127.0.0.1:1/?url=") as http,
        pytest.raises(HttpError) as exc,
    ):
        http.request("GET", "https://example.com/thing")

    assert exc.value.status_code is None


def test_request_maps_http_error_while_rewriting(http_server):
    http_server.route("GET", "/thing", status=500, text="exploded")

    with (
        _client(worker_proxy=f"{http_server.url}/?url=") as http,
        pytest.raises(HttpError) as exc,
    ):
        http.request("GET", "https://example.com/thing")

    assert exc.value.status_code == 500
    assert exc.value.body == "exploded"


def test_request_redirect_without_location_returns_response(http_server):
    http_server.route("GET", "/thing", status=302, text="stuck")

    with _client(worker_proxy=f"{http_server.url}/?url=") as http:
        response = http.request("GET", "https://example.com/thing")

    assert response.status_code == 302
    assert response.text == "stuck"


# --- download failure cleanup ------------------------------------------------


@pytest.fixture
def dying_body():
    """A body stream that fails on the first read, mid-transfer."""

    class DyingBody(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            raise IncompleteRead(b"", 64)

    return DyingBody()


def test_response_read_maps_http_exceptions_to_transient(patch_transport, dying_body):
    """A dying body raises HttpError with status_code=None: truncated
    responses map to the transient exit code (75) in every caller."""

    def handler(method, url, **kwargs):
        return Response(200, email.message.Message(), dying_body)

    with _client() as http, pytest.raises(HttpError) as exc:
        patch_transport(http, handler)
        http.request("GET", "https://example.com/thing").read()

    assert exc.value.status_code is None


def test_request_error_body_read_failure_is_transient_and_closed(patch_transport, dying_body):
    """Reading a >=400 error body that dies mid-read maps to the transport
    failure (status None -> exit 75), and the response is closed so the
    socket is never pinned open by the raised chain."""

    def handler(method, url, **kwargs):
        return Response(500, email.message.Message(), dying_body)

    with _client() as http, pytest.raises(HttpError) as exc:
        patch_transport(http, handler)
        http.request("GET", "https://example.com/thing")

    assert exc.value.status_code is None
    assert dying_body.closed


def test_download_cleans_up_when_the_stream_dies(http_server, tmp_path):
    """A body shorter than its Content-Length aborts and leaves no file."""
    http_server.route(
        "GET",
        "/truncated",
        text="only a bit",
        headers={"Content-Length": "4096", "Connection": "close"},
    )

    with _client(timeout=5) as http, pytest.raises(HttpError):
        http.download(f"{http_server.url}/truncated", tmp_path / "partial.bin")

    assert not (tmp_path / "partial.bin").exists()


def test_download_keeps_partial_file_when_resuming(patch_transport, tmp_path):
    """resume=True keeps the partial dest on disk for the next retry."""

    class DyingBody(io.BytesIO):
        """Serves one chunk, then the connection dies mid-body."""

        def read(self, size: int | None = -1) -> bytes:
            if self.tell():
                raise IncompleteRead(b"", 1)
            return super().read(size)

    dest = tmp_path / "partial.bin"
    dest.write_bytes(b"earlier ")

    def handler(method, url, **kwargs):
        return _range_response(206, {"Content-Range": "bytes 8-20/20"}, DyingBody(b"tail bytes"))

    with _client() as http, pytest.raises(HttpError):
        patch_transport(http, handler)
        http.download("https://example.com/obj.bin", dest, resume=True)

    assert dest.read_bytes() == b"earlier tail bytes"  # what arrived stays for the retry


def test_download_cleans_up_on_unexpected_errors(patch_transport, tmp_path):
    """Failures beyond HTTP (KeyboardInterrupt, bugs) still leave no partial file."""

    class ExplodingBody(io.BytesIO):
        """Serves one chunk, then dies like a bug mid-stream."""

        def read(self, size: int | None = -1) -> bytes:
            if self.tell():
                raise RuntimeError("boom")
            return super().read(size)

    def handler(method, url, **kwargs):
        return Response(200, email.message.Message(), ExplodingBody(b"bytes"))

    with _client() as http:
        patch_transport(http, handler)
        with pytest.raises(RuntimeError, match="boom"):
            http.download("https://example.com/thing", tmp_path / "partial.bin")

    assert not (tmp_path / "partial.bin").exists()


# --- Range resume: 206 append, 200 fallback, 416 completion ------------------


def _range_response(status: int, headers: dict[str, str], body) -> Response:
    message = email.message.Message()
    for key, value in headers.items():
        message[key] = value
    stream = body if hasattr(body, "read") else io.BytesIO(body)
    return Response(status, message, stream)


def test_download_resume_appends_on_verified_206(patch_transport, tmp_path):
    """A 206 whose Content-Range matches the offset appends the tail."""
    dest = tmp_path / "obj.bin"
    dest.write_bytes(b"first-")

    def handler(method, url, **kwargs):
        headers = kwargs["headers"] or {}
        assert headers["Range"] == "bytes=6-"
        return _range_response(206, {"Content-Range": "bytes 6-11/12"}, b"half!")

    with _client() as http:
        patch_transport(http, handler)
        assert http.download("https://example.com/obj.bin", dest, resume=True) == dest

    assert dest.read_bytes() == b"first-half!"


def test_download_resume_restarts_on_ignored_range(http_server, tmp_path):
    """A 200 (server ignored the Range) truncates and streams from zero."""
    http_server.route("GET", "/thing", text="whole new body")
    dest = tmp_path / "obj.bin"
    dest.write_bytes(b"stale partial")

    with _client() as http:
        http.download(f"{http_server.url}/thing", dest, resume=True)

    assert dest.read_bytes() == b"whole new body"
    # The Range request was sent for the stale offset (13 bytes).
    assert http_server.requests[-1]["headers"]["Range"] == "bytes=13-"


def test_download_resume_falls_back_on_mismatched_content_range(patch_transport, tmp_path):
    """A 206 whose Content-Range names another offset restarts from zero."""
    dest = tmp_path / "obj.bin"
    dest.write_bytes(b"partial")

    def handler(method, url, **kwargs):
        return _range_response(206, {"Content-Range": "bytes 99-119/120"}, b"other")

    with _client() as http:
        patch_transport(http, handler)
        http.download("https://example.com/obj.bin", dest, resume=True)

    assert dest.read_bytes() == b"other"


def test_download_resume_416_means_dest_complete(patch_transport, tmp_path):
    """A 416 for a past-the-end range returns the dest as-is (caller hash-checks)."""
    dest = tmp_path / "obj.bin"
    dest.write_bytes(b"already complete")

    def handler(method, url, **kwargs):
        return _range_response(416, {}, b"range not satisfiable")

    with _client() as http:
        patch_transport(http, handler)
        assert http.download("https://example.com/obj.bin", dest, resume=True) == dest

    assert dest.read_bytes() == b"already complete"


def test_download_without_partial_file_sends_no_range(http_server, tmp_path):
    """No existing dest: a plain GET, no Range header."""
    http_server.route("GET", "/thing", text="bytes")

    with _client() as http:
        http.download(f"{http_server.url}/thing", tmp_path / "fresh.bin", resume=True)

    assert "Range" not in http_server.requests[-1]["headers"]
    assert (tmp_path / "fresh.bin").read_bytes() == b"bytes"


# --- inline TTY progress -----------------------------------------------------


class FakeTTY(io.StringIO):
    """A stderr that claims to be a terminal."""

    def isatty(self) -> bool:
        return True


def test_download_progress_writes_tty_lines(monkeypatch, patch_transport, tmp_path):
    """A TTY stderr gets one carriage-returned line, closed with a newline."""
    tty = FakeTTY()
    monkeypatch.setattr("sys.stderr", tty)

    def handler(method, url, **kwargs):
        return _range_response(200, {"Content-Length": "10"}, b"0123456789")

    with _client() as http:
        patch_transport(http, handler)
        http.download("https://example.com/thing", tmp_path / "f.bin")

    text = tty.getvalue()
    assert "\r" in text
    assert "10B" in text
    assert text.endswith("\n")


def test_download_progress_true_writes_even_on_a_pipe(monkeypatch, patch_transport, tmp_path):
    pipe = io.StringIO()
    monkeypatch.setattr("sys.stderr", pipe)

    def handler(method, url, **kwargs):
        return _range_response(200, {"Content-Length": "6"}, b"abcdef")

    with _client() as http:
        patch_transport(http, handler)
        http.download("https://example.com/thing", tmp_path / "f.bin", progress=True)

    text = pipe.getvalue()
    assert "\r" in text and "6B" in text and text.endswith("\n")


def test_download_stays_silent_when_stderr_is_not_a_tty(
    monkeypatch, patch_transport, tmp_path, capsys
):
    """Piped stderr (logs, batch runs) gets no progress output."""
    pipe = io.StringIO()  # not a tty
    monkeypatch.setattr("sys.stderr", pipe)

    def handler(method, url, **kwargs):
        return _range_response(200, {"Content-Length": "6"}, b"abcdef")

    with _client() as http:
        patch_transport(http, handler)
        http.download("https://example.com/thing", tmp_path / "f.bin")

    assert pipe.getvalue() == ""


def test_download_progress_false_suppresses_tty(monkeypatch, patch_transport, tmp_path):
    tty = FakeTTY()
    monkeypatch.setattr("sys.stderr", tty)

    def handler(method, url, **kwargs):
        return _range_response(200, {"Content-Length": "6"}, b"abcdef")

    with _client() as http:
        patch_transport(http, handler)
        http.download("https://example.com/thing", tmp_path / "f.bin", progress=False)

    assert tty.getvalue() == ""
