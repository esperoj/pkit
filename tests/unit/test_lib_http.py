import email.message
import io
from pathlib import Path
from urllib.parse import parse_qs, quote

import pytest

import sys
from pkit.lib.http import HttpClient, HttpError, Response, http_is_auth, http_is_transient
from pkit.version import get_version


def write_config(tmp_path: Path, body: str, monkeypatch) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(body, encoding="utf-8")
    monkeypatch.setenv("PKIT_CONFIG", str(config_file))


def sent_headers(server) -> dict[str, str]:
    """The last request's headers, lower-cased: HTTP headers are case-insensitive."""
    return {key.lower(): value for key, value in server.requests[-1]["headers"].items()}


def test_request_returns_json(http_server):
    http_server.route("GET", "/thing", json={"a": 1})

    http = HttpClient()
    response = http.request("GET", f"{http_server.url}/thing")

    assert response.status_code == 200
    assert response.json() == {"a": 1}


def test_request_sends_headers_and_params(http_server):
    http_server.route("GET", "/thing", json={})

    http = HttpClient(headers={"Accept": "application/json"})
    http.request("GET", f"{http_server.url}/thing", params={"q": "x"})

    sent = http_server.requests[-1]
    assert sent["path"] == "/thing?q=x"
    assert sent_headers(http_server)["accept"] == "application/json"


def test_request_sends_default_user_agent(http_server):
    http_server.route("GET", "/thing", json={})

    http = HttpClient()
    http.request("GET", f"{http_server.url}/thing")

    assert sent_headers(http_server)["user-agent"] == f"pkit/{get_version()}"


def test_request_merges_per_call_headers(http_server):
    http_server.route("GET", "/thing", json={})

    http = HttpClient(headers={"Accept": "application/json"})
    http.request("GET", f"{http_server.url}/thing", headers={"X-Trace": "1"})

    headers = sent_headers(http_server)
    assert headers["accept"] == "application/json"
    assert headers["x-trace"] == "1"


def test_request_appends_params_to_existing_query(http_server):
    http_server.route("GET", "/thing", json={})

    http = HttpClient()
    http.request("GET", f"{http_server.url}/thing?a=1", params={"b": "2"})

    assert http_server.requests[-1]["path"] == "/thing?a=1&b=2"


def test_request_posts_form_data(http_server):
    http_server.route("POST", "/submit", json={"ok": True})

    http = HttpClient()
    response = http.request(
        "POST", f"{http_server.url}/submit", data={"url": "http://x", "flag": 1}
    )

    assert response.json() == {"ok": True}
    sent = http_server.requests[-1]
    assert parse_qs(sent["body"]) == {"url": ["http://x"], "flag": ["1"]}
    assert sent_headers(http_server)["content-type"] == "application/x-www-form-urlencoded"


def test_request_maps_http_error_with_body(http_server):
    http_server.route("GET", "/thing", status=404, text="nope")

    with HttpClient() as http, pytest.raises(HttpError) as exc:
        http.request("GET", f"{http_server.url}/thing")

    assert exc.value.status_code == 404
    assert exc.value.body == "nope"
    assert f"HTTP 404: {http_server.url}/thing" in str(exc.value)


def test_unrouted_request_is_404(http_server):
    with HttpClient() as http, pytest.raises(HttpError) as exc:
        http.request("GET", f"{http_server.url}/nowhere")

    assert exc.value.status_code == 404


def test_response_headers_get_is_case_insensitive(http_server):
    http_server.route("GET", "/thing", text="ok", headers={"X-Custom-Header": "yes"})

    http = HttpClient()
    response = http.request("GET", f"{http_server.url}/thing")

    assert response.headers.get("x-custom-header") == "yes"


def test_response_json_raises_on_non_json_and_empty_bodies(http_server):
    http_server.route("GET", "/empty", text="")
    http_server.route("GET", "/plain", text="not json")

    http = HttpClient()
    empty = http.request("GET", f"{http_server.url}/empty")
    plain = http.request("GET", f"{http_server.url}/plain")

    with pytest.raises(ValueError):
        empty.json()
    with pytest.raises(ValueError):
        plain.json()


def test_request_maps_transport_error():
    # Port 1 on localhost is never listening: connection refused, no response.
    with HttpClient() as http, pytest.raises(HttpError) as exc:
        http.request("GET", "http://127.0.0.1:1/thing")

    assert exc.value.status_code is None


def test_request_default_timeout_applies(http_server):
    http_server.route("GET", "/slow", json={}, delay=1.0)

    with HttpClient(timeout=0.2) as http, pytest.raises(HttpError) as exc:
        http.request("GET", f"{http_server.url}/slow")

    assert exc.value.status_code is None


def test_request_timeout_override_applies(http_server):
    """A per-call timeout wins over the (generous) client default."""
    http_server.route("GET", "/slow", json={}, delay=1.0)

    with HttpClient(timeout=5.0) as http, pytest.raises(HttpError) as exc:
        http.request("GET", f"{http_server.url}/slow", timeout=0.2)

    assert exc.value.status_code is None


def test_download_writes_file(http_server, tmp_path):
    http_server.route("GET", "/thing", text="bytes")

    dest = tmp_path / "obj" / "file.bin"
    http = HttpClient()
    assert http.download(f"{http_server.url}/thing", dest) == dest

    assert dest.read_bytes() == b"bytes"


def test_download_maps_http_error(http_server, tmp_path):
    http_server.route("GET", "/thing", status=500, text="exploded")

    with HttpClient() as http, pytest.raises(HttpError) as exc:
        http.download(f"{http_server.url}/thing", tmp_path / "gone.bin")

    assert exc.value.status_code == 500
    assert not (tmp_path / "gone.bin").exists()


def test_context_manager_closes_client(monkeypatch):
    called = []
    http = HttpClient()
    monkeypatch.setattr(http, "close", lambda: called.append(True))
    assert called == [True]


# --- URL encoding -----------------------------------------------------------


def test_request_percent_encodes_unicode_path(http_server):
    # The route key is the wire form: non-ASCII arrives percent-encoded.
    http_server.route("GET", "/caf%C3%A9/%E6%BC%A2", text="ok")

    http = HttpClient()
    response = http.request("GET", f"{http_server.url}/café/漢")

    assert response.text == "ok"
    assert http_server.requests[-1]["path"] == "/caf%C3%A9/%E6%BC%A2"


def test_request_idna_encodes_unicode_host():
    """A non-ASCII host is IDNA-encoded, so the failure is the lookup (an
    HttpError), not an unencodable request line."""
    with HttpClient(timeout=1.0) as http, pytest.raises(HttpError) as exc:
        http.request("GET", "http://exämple.invalid/thing")

    assert exc.value.status_code is None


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
    http = HttpClient()
    assert http.resolve_url("https://example.com/a") == "https://example.com/a"


def test_request_routes_through_worker_proxy(http_server):
    http_server.route("GET", "/thing", text="ok")

    http = HttpClient(worker_proxy=f"{http_server.url}/?url=")
    response = http.request("GET", "https://example.com/thing")

    assert response.text == "ok"
    assert (
        http_server.requests[-1]["path"] == f"/?url={quote('https://example.com/thing', safe='')}"
    )


def test_download_routes_through_worker_proxy(http_server, tmp_path):
    http_server.route("GET", "/thing", text="bytes")
    dest = tmp_path / "obj.bin"

    http = HttpClient(worker_proxy=f"{http_server.url}/?url=")
    assert http.download("https://example.com/thing", dest) == dest

    assert dest.read_bytes() == b"bytes"


def test_request_redirect_keeps_authorization_on_worker_host(http_server):
    """A redirect the worker keeps on itself stays trusted ground."""
    http_server.route("GET", "/red", status=302, headers={"Location": "/next"})
    http_server.route("GET", "/next", text="ok")

    http = HttpClient(
        worker_proxy=f"{http_server.url}/?url=", headers={"Authorization": "LOW key:secret"}
    )
        response = http.request("GET", "https://example.com/red")

    assert response.text == "ok"
    assert http_server.requests[-1]["headers"]["Authorization"] == "LOW key:secret"


# --- URL rewriting: [http] config -------------------------------------------


def test_http_config_loads_worker_proxy(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)

    http = HttpClient()
    assert http.worker_proxy == "https://p.example/?url="
    assert http.resolve_url("https://example.com/a") == (
        "https://p.example/?url=https%3A%2F%2Fexample.com%2Fa"
    )


def test_http_config_env_overrides_toml(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)
    monkeypatch.setenv("PKIT_HTTP_WORKER_PROXY", "https://env.example/?url=")

    http = HttpClient()
    assert http.worker_proxy == "https://env.example/?url="


def test_explicit_worker_proxy_overrides_config(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)

    http = HttpClient(worker_proxy="https://caller.example/?url=")
    assert http.worker_proxy == "https://caller.example/?url="


def test_explicit_empty_worker_proxy_disables_config(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)

    http = HttpClient(worker_proxy="")
    assert http.worker_proxy == ""
    assert http.resolve_url("https://example.com/a") == "https://example.com/a"


# --- Manual redirect following (always; one auth policy) --------------------


def test_request_follows_relative_redirect_through_worker_proxy(http_server):
    http_server.route("GET", "/red", status=302, headers={"Location": "/thing"})
    http_server.route("GET", "/thing", json={"ok": True})

    http = HttpClient(worker_proxy=f"{http_server.url}/?url=")
    response = http.request("GET", "https://example.com/red")

    assert response.json() == {"ok": True}
    # The relative hop lands on the proxy host itself, so it passes through.
    assert http_server.requests[-1]["target"] == "/thing"


def test_request_follows_absolute_redirect_through_worker_proxy(http_server):
    http_server.route("GET", "/red", status=302, headers={"Location": "https://b.com/thing"})
    http_server.route("GET", "/thing", text="ok")

    http = HttpClient(worker_proxy=f"{http_server.url}/?url=")
    response = http.request("GET", "https://a.com/red")

    assert response.text == "ok"
    assert http_server.requests[-1]["target"] == "https://b.com/thing"


def test_request_redirect_303_switches_post_to_get(http_server):
    http_server.route("POST", "/red", status=303, headers={"Location": "/thing"})
    http_server.route("GET", "/thing", json={"ok": True})

    http = HttpClient(worker_proxy=f"{http_server.url}/?url=")
    response = http.request("POST", "https://example.com/red", data={"a": 1})

    assert response.json() == {"ok": True}
    final = http_server.requests[-1]
    assert final["method"] == "GET"
    assert final["body"] == ""


def test_request_redirect_307_keeps_post_method_and_body(http_server):
    http_server.route("POST", "/red", status=307, headers={"Location": "/thing"})
    http_server.route("POST", "/thing", json={"ok": True})

    http = HttpClient(worker_proxy=f"{http_server.url}/?url=")
    response = http.request("POST", "https://example.com/red", data={"a": "1"})

    assert response.json() == {"ok": True}
    final = http_server.requests[-1]
    assert final["method"] == "POST"
    assert parse_qs(final["body"]) == {"a": ["1"]}


def test_request_redirect_too_many_hops_raises(http_server):
    http_server.route("GET", "/red", status=302, headers={"Location": "/loop"})
    http_server.route("GET", "/loop", status=302, headers={"Location": "/loop"})

    with (
        HttpClient(worker_proxy=f"{http_server.url}/?url=") as http,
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

    http = HttpClient(headers={"Authorization": "LOW key:secret"})
    response = http.request("GET", f"{http_server.url}/thing")

    assert response.text == "ok"
    assert "Authorization" not in http_server.requests[-1]["headers"]


def test_request_maps_transport_error_while_rewriting():
    # Port 1 on localhost is never listening: connection refused, no response.
    with (
        HttpClient(worker_proxy="http://127.0.0.1:1/?url=") as http,
        pytest.raises(HttpError) as exc,
    ):
        http.request("GET", "https://example.com/thing")

    assert exc.value.status_code is None


def test_request_maps_http_error_while_rewriting(http_server):
    http_server.route("GET", "/thing", status=500, text="exploded")

    with (
        HttpClient(worker_proxy=f"{http_server.url}/?url=") as http,
        pytest.raises(HttpError) as exc,
    ):
        http.request("GET", "https://example.com/thing")

    assert exc.value.status_code == 500
    assert exc.value.body == "exploded"


def test_request_redirect_without_location_returns_response(http_server):
    http_server.route("GET", "/thing", status=302, text="stuck")

    http = HttpClient(worker_proxy=f"{http_server.url}/?url=")
    response = http.request("GET", "https://example.com/thing")

    assert response.status_code == 302
    assert response.text == "stuck"


# --- download failure cleanup ------------------------------------------------


def test_download_cleans_up_when_the_stream_dies(http_server, tmp_path):
    """A body shorter than its Content-Length aborts and leaves no file."""
    http_server.route(
        "GET",
        "/truncated",
        text="only a bit",
        headers={"Content-Length": "4096", "Connection": "close"},
    )

    http = HttpClient(timeout=5)
    with pytest.raises(HttpError):
        http.download(f"{http_server.url}/truncated", tmp_path / "partial.bin")

    assert not (tmp_path / "partial.bin").exists()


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

    http = HttpClient()
    patch_transport(http, handler)
    with pytest.raises(RuntimeError, match="boom"):
        http.download("https://example.com/thing", tmp_path / "partial.bin")

    assert not (tmp_path / "partial.bin").exists()


# --- download: Range resume, fallback, 416, TTY progress ------------------


def test_download_streams_to_dest(http_server, tmp_path):
    http_server.route("GET", "/thing", text="bytes")
    http = HttpClient()

    assert http.download(f"{http_server.url}/thing", tmp_path / "f") == tmp_path / "f"
    assert (tmp_path / "f").read_bytes() == b"bytes"


def test_download_206_appends_when_content_range_matches(http_server, tmp_path):
    dest = tmp_path / "part.bin"
    dest.write_bytes(b"hello ")
    http_server.route(
        "GET",
        "/thing",
        status=206,
        text="world",
        headers={"Content-Range": "bytes 6-10/11"},
    )
    http = HttpClient()

    http.download(f"{http_server.url}/thing", dest, resume=True)

    assert dest.read_bytes() == b"hello world"
    assert sent_headers(http_server)["range"] == "bytes=6-"


def test_download_206_mismatched_content_range_restarts_from_zero(http_server, tmp_path):
    dest = tmp_path / "part.bin"
    dest.write_bytes(b"stale")
    http_server.route(
        "GET",
        "/thing",
        status=206,
        text="fresh",
        headers={"Content-Range": "bytes 0-4/5"},
    )
    http = HttpClient()

    http.download(f"{http_server.url}/thing", dest, resume=True)

    assert dest.read_bytes() == b"fresh"


def test_download_200_ignores_range_and_restarts_from_zero(http_server, tmp_path):
    dest = tmp_path / "part.bin"
    dest.write_bytes(b"partial")
    http_server.route("GET", "/thing", status=200, text="complete")
    http = HttpClient()

    http.download(f"{http_server.url}/thing", dest, resume=True)

    assert dest.read_bytes() == b"complete"
    assert sent_headers(http_server)["range"] == "bytes=7-"


def test_download_416_keeps_existing_file_when_resuming(http_server, tmp_path):
    dest = tmp_path / "part.bin"
    dest.write_bytes(b"already-done")
    http_server.route("GET", "/thing", status=416, text="Range Not Satisfiable")
    http = HttpClient()

    assert http.download(f"{http_server.url}/thing", dest, resume=True) == dest
    assert dest.read_bytes() == b"already-done"


def test_download_416_without_offset_raises(http_server, tmp_path):
    http_server.route("GET", "/thing", status=416, text="Range Not Satisfiable")
    http = HttpClient()

    with pytest.raises(HttpError) as exc:
        http.download(f"{http_server.url}/thing", tmp_path / "empty.bin", resume=True)

    assert exc.value.status_code == 416


def test_download_resume_true_preserves_partial_file_on_error(patch_transport, tmp_path):
    class FailingBody(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            if self.tell():
                raise OSError("network drop")
            return super().read(size)

    dest = tmp_path / "part.bin"
    http = HttpClient()
    patch_transport(http, lambda m, u, **kw: Response(200, email.message.Message(), FailingBody(b"abc")))

    with pytest.raises(HttpError, match="network drop"):
        http.download("https://example.com/thing", dest, resume=True)

    assert dest.read_bytes() == b"abc"


def test_download_tty_progress_writes_stderr_and_non_tty_is_silent(
    http_server, tmp_path, monkeypatch
):
    http_server.route("GET", "/thing", text="0123456789")
    tty = io.StringIO()
    tty.isatty = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(sys, "stderr", tty)
    http = HttpClient()

    http.download(f"{http_server.url}/thing", tmp_path / "tty.bin")
    assert "10 B/10 B (100%)" in tty.getvalue()
    assert tty.getvalue().endswith("\n")

    pipe = io.StringIO()
    monkeypatch.setattr(sys, "stderr", pipe)
    http.download(f"{http_server.url}/thing", tmp_path / "pipe.bin")
    assert pipe.getvalue() == ""


def test_download_http_error_leaves_no_dest(http_server, tmp_path):
    http_server.route("GET", "/thing", status=500, text="exploded")
    http = HttpClient()

    with pytest.raises(HttpError):
        http.download(f"{http_server.url}/thing", tmp_path / "gone.bin")

    assert not (tmp_path / "gone.bin").exists()


def test_http_is_transient_and_http_is_auth():
    assert http_is_transient(HttpError("drop"))
    assert http_is_transient(HttpError("429", status_code=429))
    assert http_is_transient(HttpError("503", status_code=503))
    assert not http_is_transient(HttpError("404", status_code=404))
    assert http_is_auth(HttpError("401", status_code=401))
    assert http_is_auth(HttpError("403", status_code=403))
    assert not http_is_auth(HttpError("404", status_code=404))
