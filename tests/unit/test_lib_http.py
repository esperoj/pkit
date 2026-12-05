import email.message
import io
from pathlib import Path
from urllib.parse import parse_qs, quote

import pytest

from pkit.lib import Progress, aria2c
from pkit.lib.http import HttpClient, HttpError, Response
from pkit.lib.shell import ShellError
from pkit.version import get_version


def write_config(tmp_path: Path, body: str, monkeypatch) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(body, encoding="utf-8")
    monkeypatch.setenv("PKIT_CONFIG", str(config_file))


@pytest.fixture
def fake_aria2c(monkeypatch) -> list[dict]:
    """The aria2c engine enabled, its download faked in its place.

    Returns the recorded calls: each download's url plus its kwargs."""
    calls: list[dict] = []

    def fake_download(url, dest, **kwargs):
        calls.append({"url": url, **kwargs})
        Path(dest).write_bytes(b"x")
        return Path(dest)

    monkeypatch.setattr(aria2c, "which", lambda name: "/usr/bin/aria2c")
    monkeypatch.setattr(aria2c, "download", fake_download)
    return calls


def sent_headers(server) -> dict[str, str]:
    """The last request's headers, lower-cased: HTTP headers are case-insensitive."""
    return {key.lower(): value for key, value in server.requests[-1]["headers"].items()}


def test_request_returns_json(http_server):
    http_server.route("GET", "/thing", json={"a": 1})

    with HttpClient() as http:
        response = http.request("GET", f"{http_server.url}/thing")

    assert response.status_code == 200
    assert response.json() == {"a": 1}


def test_request_sends_headers_and_params(http_server):
    http_server.route("GET", "/thing", json={})

    with HttpClient(headers={"Accept": "application/json"}) as http:
        http.request("GET", f"{http_server.url}/thing", params={"q": "x"})

    sent = http_server.requests[-1]
    assert sent["path"] == "/thing?q=x"
    assert sent_headers(http_server)["accept"] == "application/json"


def test_request_sends_default_user_agent(http_server):
    http_server.route("GET", "/thing", json={})

    with HttpClient() as http:
        http.request("GET", f"{http_server.url}/thing")

    assert sent_headers(http_server)["user-agent"] == f"pkit/{get_version()}"


def test_request_merges_per_call_headers(http_server):
    http_server.route("GET", "/thing", json={})

    with HttpClient(headers={"Accept": "application/json"}) as http:
        http.request("GET", f"{http_server.url}/thing", headers={"X-Trace": "1"})

    headers = sent_headers(http_server)
    assert headers["accept"] == "application/json"
    assert headers["x-trace"] == "1"


def test_request_appends_params_to_existing_query(http_server):
    http_server.route("GET", "/thing", json={})

    with HttpClient() as http:
        http.request("GET", f"{http_server.url}/thing?a=1", params={"b": "2"})

    assert http_server.requests[-1]["path"] == "/thing?a=1&b=2"


def test_request_posts_form_data(http_server):
    http_server.route("POST", "/submit", json={"ok": True})

    with HttpClient() as http:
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

    with HttpClient() as http:
        response = http.request("GET", f"{http_server.url}/thing")

    assert response.headers.get("x-custom-header") == "yes"


def test_response_json_raises_on_non_json_and_empty_bodies(http_server):
    http_server.route("GET", "/empty", text="")
    http_server.route("GET", "/plain", text="not json")

    with HttpClient() as http:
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
    with HttpClient() as http:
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
    with HttpClient() as http:
        monkeypatch.setattr(http, "close", lambda: called.append(True))
    assert called == [True]


# --- URL encoding -----------------------------------------------------------


def test_request_percent_encodes_unicode_path(http_server):
    # The route key is the wire form: non-ASCII arrives percent-encoded.
    http_server.route("GET", "/caf%C3%A9/%E6%BC%A2", text="ok")

    with HttpClient() as http:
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
    with HttpClient() as http:
        assert http.resolve_url("https://example.com/a") == "https://example.com/a"


def test_request_routes_through_worker_proxy(http_server):
    http_server.route("GET", "/thing", text="ok")

    with HttpClient(worker_proxy=f"{http_server.url}/?url=") as http:
        response = http.request("GET", "https://example.com/thing")

    assert response.text == "ok"
    assert (
        http_server.requests[-1]["path"] == f"/?url={quote('https://example.com/thing', safe='')}"
    )


def test_download_routes_through_worker_proxy(http_server, tmp_path):
    http_server.route("GET", "/thing", text="bytes")
    dest = tmp_path / "obj.bin"

    with HttpClient(worker_proxy=f"{http_server.url}/?url=") as http:
        assert http.download("https://example.com/thing", dest) == dest

    assert dest.read_bytes() == b"bytes"


def test_download_aria2c_resolves_the_url_through_the_worker_proxy(fake_aria2c, tmp_path):
    http = HttpClient(worker_proxy="https://worker.example/?url=")

    http.download("https://example.com/thing", tmp_path / "f")

    assert [call["url"] for call in fake_aria2c] == [
        "https://worker.example/?url=https%3A%2F%2Fexample.com%2Fthing"
    ]


def test_request_redirect_keeps_authorization_on_worker_host(http_server):
    """A redirect the worker keeps on itself stays trusted ground."""
    http_server.route("GET", "/red", status=302, headers={"Location": "/next"})
    http_server.route("GET", "/next", text="ok")

    with HttpClient(
        worker_proxy=f"{http_server.url}/?url=", headers={"Authorization": "LOW key:secret"}
    ) as http:
        response = http.request("GET", "https://example.com/red")

    assert response.text == "ok"
    assert http_server.requests[-1]["headers"]["Authorization"] == "LOW key:secret"


# --- URL rewriting: [http] config -------------------------------------------


def test_http_config_loads_worker_proxy(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)

    with HttpClient() as http:
        assert http.worker_proxy == "https://p.example/?url="
        assert http.resolve_url("https://example.com/a") == (
            "https://p.example/?url=https%3A%2F%2Fexample.com%2Fa"
        )


def test_http_config_env_overrides_toml(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)
    monkeypatch.setenv("PKIT_HTTP_WORKER_PROXY", "https://env.example/?url=")

    with HttpClient() as http:
        assert http.worker_proxy == "https://env.example/?url="


def test_explicit_worker_proxy_overrides_config(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)

    with HttpClient(worker_proxy="https://caller.example/?url=") as http:
        assert http.worker_proxy == "https://caller.example/?url="


def test_explicit_empty_worker_proxy_disables_config(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://p.example/?url="\n', monkeypatch)

    with HttpClient(worker_proxy="") as http:
        assert http.worker_proxy == ""
        assert http.resolve_url("https://example.com/a") == "https://example.com/a"


# --- Manual redirect following (always; one auth policy) --------------------


def test_request_follows_relative_redirect_through_worker_proxy(http_server):
    http_server.route("GET", "/red", status=302, headers={"Location": "/thing"})
    http_server.route("GET", "/thing", json={"ok": True})

    with HttpClient(worker_proxy=f"{http_server.url}/?url=") as http:
        response = http.request("GET", "https://example.com/red")

    assert response.json() == {"ok": True}
    # The relative hop lands on the proxy host itself, so it passes through.
    assert http_server.requests[-1]["target"] == "/thing"


def test_request_follows_absolute_redirect_through_worker_proxy(http_server):
    http_server.route("GET", "/red", status=302, headers={"Location": "https://b.com/thing"})
    http_server.route("GET", "/thing", text="ok")

    with HttpClient(worker_proxy=f"{http_server.url}/?url=") as http:
        response = http.request("GET", "https://a.com/red")

    assert response.text == "ok"
    assert http_server.requests[-1]["target"] == "https://b.com/thing"


def test_request_redirect_303_switches_post_to_get(http_server):
    http_server.route("POST", "/red", status=303, headers={"Location": "/thing"})
    http_server.route("GET", "/thing", json={"ok": True})

    with HttpClient(worker_proxy=f"{http_server.url}/?url=") as http:
        response = http.request("POST", "https://example.com/red", data={"a": 1})

    assert response.json() == {"ok": True}
    final = http_server.requests[-1]
    assert final["method"] == "GET"
    assert final["body"] == ""


def test_request_redirect_307_keeps_post_method_and_body(http_server):
    http_server.route("POST", "/red", status=307, headers={"Location": "/thing"})
    http_server.route("POST", "/thing", json={"ok": True})

    with HttpClient(worker_proxy=f"{http_server.url}/?url=") as http:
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

    with HttpClient(headers={"Authorization": "LOW key:secret"}) as http:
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

    with HttpClient(worker_proxy=f"{http_server.url}/?url=") as http:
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

    with HttpClient(timeout=5) as http, pytest.raises(HttpError):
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

    with HttpClient() as http:
        patch_transport(http, handler)
        with pytest.raises(RuntimeError, match="boom"):
            http.download("https://example.com/thing", tmp_path / "partial.bin")

    assert not (tmp_path / "partial.bin").exists()


# --- downloader: engine choice, aria2c path, progress -------------------------


def test_download_auto_uses_aria2c_when_available(fake_aria2c, tmp_path):
    with HttpClient() as http:
        assert http.download("https://example.com/thing", tmp_path / "f") == tmp_path / "f"

    assert fake_aria2c[0]["url"] == "https://example.com/thing"
    assert fake_aria2c[0]["user_agent"].startswith("pkit/")
    assert (tmp_path / "f").read_bytes() == b"x"


def test_download_auto_falls_back_to_http_without_aria2c(http_server, tmp_path):
    http_server.route("GET", "/thing", text="bytes")

    with HttpClient() as http:
        assert http.download(f"{http_server.url}/thing", tmp_path / "f") == tmp_path / "f"

    assert (tmp_path / "f").read_bytes() == b"bytes"


def test_download_http_pinned_ignores_available_aria2c(fake_aria2c, http_server, tmp_path):
    http_server.route("GET", "/thing", text="bytes")

    with HttpClient() as http:
        assert (
            http.download(f"{http_server.url}/thing", tmp_path / "f", downloader="http")
            == tmp_path / "f"
        )

    assert fake_aria2c == []
    assert (tmp_path / "f").read_bytes() == b"bytes"


def test_download_aria2c_pinned_but_missing_raises(monkeypatch, tmp_path):
    with HttpClient() as http, pytest.raises(HttpError) as exc:
        http.download("https://example.com/thing", tmp_path / "f", downloader="aria2c")

    assert "aria2c is not installed" in str(exc.value)


def test_download_rejects_unknown_downloader(http_server, tmp_path):
    with HttpClient() as http, pytest.raises(ValueError):
        http.download(f"{http_server.url}/thing", tmp_path / "f", downloader="curl")


def test_download_downloader_env_config(fake_aria2c, http_server, tmp_path, monkeypatch):
    """PKIT_HTTP_DOWNLOADER pins the engine without touching the call."""
    monkeypatch.setenv("PKIT_HTTP_DOWNLOADER", "http")
    http_server.route("GET", "/thing", text="bytes")

    with HttpClient() as http:
        http.download(f"{http_server.url}/thing", tmp_path / "f")

    assert fake_aria2c == []
    assert (tmp_path / "f").read_bytes() == b"bytes"


def test_download_aria2c_failure_maps_to_http_error(monkeypatch, tmp_path):
    monkeypatch.setattr(aria2c, "which", lambda name: "/usr/bin/aria2c")
    monkeypatch.setattr(
        aria2c,
        "download",
        lambda url, dest, **kwargs: (_ for _ in ()).throw(
            ShellError("aria2c exited 1: boom", returncode=1)
        ),
    )

    with HttpClient() as http, pytest.raises(HttpError) as exc:
        http.download("https://example.com/thing", tmp_path / "f")

    assert "aria2c exited 1" in str(exc.value)


def test_download_forwards_progress_to_aria2c(fake_aria2c, tmp_path):
    report = print

    with HttpClient() as http:
        http.download("https://example.com/thing", tmp_path / "f", progress=report)

    assert fake_aria2c[0]["progress"] is report


def test_download_http_reports_progress_samples(http_server, tmp_path):
    http_server.route("GET", "/thing", text="0123456789")
    samples: list[Progress] = []

    with HttpClient() as http:
        http.download(f"{http_server.url}/thing", tmp_path / "f", progress=samples.append)

    assert samples[-1] == Progress(received=10, total=10, rate=samples[-1].rate, eta=None)
    assert samples[0].total == 10


def test_download_http_progress_without_total_is_unknown(http_server, tmp_path):
    # A lying Content-Length ("not-a-number") reads as unknown size.
    http_server.route("GET", "/thing", text="plain", headers={"Content-Length": "not-a-number"})
    samples: list[Progress] = []

    with HttpClient() as http:
        http.download(f"{http_server.url}/thing", tmp_path / "f", progress=samples.append)

    assert samples and all(sample.total is None for sample in samples)


def test_download_http_error_leaves_no_dest(http_server, tmp_path):
    http_server.route("GET", "/thing", status=500, text="exploded")

    with HttpClient() as http, pytest.raises(HttpError):
        http.download(f"{http_server.url}/thing", tmp_path / "gone.bin")

    assert not (tmp_path / "gone.bin").exists()


def test_downloader_from_constructor_argument():
    assert HttpClient(downloader="http").downloader == "http"
    assert HttpClient().downloader == "auto"
