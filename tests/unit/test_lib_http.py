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


# --- URL rewriting: url_prefix -------------------------------------------


def test_resolve_url_inserts_slash_after_bare_prefix():
    http = HttpClient(url_prefix="https://proxy.example.com")

    assert http.resolve_url("https://example.com/a") == (
        "https://proxy.example.com/https://example.com/a"
    )


@pytest.mark.parametrize("suffix", ["/", "?", "="])
def test_resolve_url_keeps_separator_prefixes(suffix):
    http = HttpClient(url_prefix=f"https://proxy.example.com{suffix}")

    assert http.resolve_url("https://example.com/a") == (
        f"https://proxy.example.com{suffix}https://example.com/a"
    )


def test_resolve_url_prefix_is_idempotent():
    http = HttpClient(url_prefix="https://proxy.example.com")

    once = http.resolve_url("https://example.com/a")

    assert http.resolve_url(once) == once


def test_request_routes_through_url_prefix(http_server):
    http_server.route("GET", "/https://example.com/thing", text="ok")

    with HttpClient(url_prefix=http_server.url) as http:
        response = http.request("GET", "https://example.com/thing")

    assert response.text == "ok"
    assert http_server.requests[-1]["path"] == "/https://example.com/thing"


def test_download_routes_through_url_prefix(http_server, tmp_path):
    http_server.route("GET", "/https://example.com/thing", text="bytes")
    dest = tmp_path / "obj.bin"

    with HttpClient(url_prefix=http_server.url) as http:
        assert http.download("https://example.com/thing", dest) == dest

    assert dest.read_bytes() == b"bytes"


# --- URL rewriting: host_map ------------------------------------------------


def test_resolve_url_host_map_rewrites_netloc():
    http = HttpClient(host_map={"Example.COM": "mirror.example:8443"})

    assert http.resolve_url("https://example.com/a?q=1#frag") == (
        "https://mirror.example:8443/a?q=1#frag"
    )


def test_resolve_url_host_map_leaves_other_hosts_alone():
    http = HttpClient(host_map={"example.com": "mirror.example"})

    assert http.resolve_url("https://other.com/a") == "https://other.com/a"


def test_resolve_url_prefix_carries_host_map_rewrite():
    """The prefix transport carries the mirrored URL — they compose."""
    http = HttpClient(
        url_prefix="https://proxy.example.com/", host_map={"example.com": "mirror.example"}
    )

    assert http.resolve_url("https://example.com/a") == (
        "https://proxy.example.com/https://mirror.example/a"
    )
    assert http.resolve_url("https://other.com/a") == (
        "https://proxy.example.com/https://other.com/a"
    )


def test_resolve_url_plain_client_is_identity():
    with HttpClient() as http:
        assert http.resolve_url("https://example.com/a") == "https://example.com/a"


def test_request_routes_through_host_map(http_server):
    http_server.route("GET", "/thing", text="ok")

    with HttpClient(host_map={"example.com": f"127.0.0.1:{http_server.port}"}) as http:
        response = http.request("GET", "http://example.com/thing")

    assert response.text == "ok"
    assert http_server.requests[-1]["path"] == "/thing"


# --- URL rewriting: worker_proxy --------------------------------------------


def test_resolve_url_worker_proxy_wraps_encoded():
    http = HttpClient(worker_proxy="https://worker.example/?url=")

    assert http.resolve_url("https://example.com/a b?q=1") == (
        "https://worker.example/?url=https%3A%2F%2Fexample.com%2Fa%20b%3Fq%3D1"
    )


def test_resolve_url_worker_proxy_is_idempotent():
    http = HttpClient(worker_proxy="https://worker.example/?url=")

    once = http.resolve_url("https://example.com/a")

    assert http.resolve_url(once) == once


def test_resolve_url_worker_wraps_host_map_rewrite():
    """The worker proxy wraps the mirrored URL — they compose."""
    http = HttpClient(
        worker_proxy="https://worker.example/?url=", host_map={"example.com": "mirror.example"}
    )

    assert http.resolve_url("https://example.com/a") == (
        "https://worker.example/?url=https%3A%2F%2Fmirror.example%2Fa"
    )
    assert http.resolve_url("https://other.com/a") == (
        "https://worker.example/?url=https%3A%2F%2Fother.com%2Fa"
    )


def test_resolve_url_mirror_and_worker_is_idempotent():
    http = HttpClient(
        worker_proxy="https://worker.example/?url=", host_map={"example.com": "mirror.example"}
    )

    once = http.resolve_url("https://example.com/a")

    assert http.resolve_url(once) == once


def test_request_routes_through_host_map_then_worker(http_server):
    http_server.route("GET", "/", text="ok")

    with HttpClient(
        worker_proxy=f"{http_server.url}/?url=", host_map={"example.com": "mirror.example"}
    ) as http:
        response = http.request("GET", "https://example.com/thing")

    assert response.text == "ok"
    assert http_server.requests[-1]["path"] == (
        f"/?url={quote('https://mirror.example/thing', safe='')}"
    )


def test_resolve_url_worker_proxy_wins_over_url_prefix():
    http = HttpClient(worker_proxy="https://worker.example/?url=", url_prefix="https://p.example/")

    assert http.resolve_url("https://example.com/a") == (
        "https://worker.example/?url=https%3A%2F%2Fexample.com%2Fa"
    )


def test_request_routes_through_worker_proxy(http_server):
    http_server.route("GET", "/", text="ok")

    with HttpClient(worker_proxy=f"{http_server.url}/?url=") as http:
        response = http.request("GET", "https://example.com/thing")

    assert response.text == "ok"
    assert (
        http_server.requests[-1]["path"] == f"/?url={quote('https://example.com/thing', safe='')}"
    )


def test_download_routes_through_worker_proxy(http_server, tmp_path):
    http_server.route("GET", "/", text="bytes")
    dest = tmp_path / "obj.bin"

    with HttpClient(worker_proxy=f"{http_server.url}/?url=") as http:
        assert http.download("https://example.com/thing", dest) == dest

    assert dest.read_bytes() == b"bytes"


def test_request_redirect_keeps_authorization_on_worker_host(http_server):
    """A redirect the worker keeps on itself stays trusted ground."""
    http_server.route("GET", "/", status=302, headers={"Location": "/next"})
    http_server.route("GET", "/next", text="ok")

    with HttpClient(
        worker_proxy=f"{http_server.url}/?url=", headers={"Authorization": "LOW key:secret"}
    ) as http:
        response = http.request("GET", "https://example.com/thing")

    assert response.text == "ok"
    assert http_server.requests[-1]["headers"]["Authorization"] == "LOW key:secret"


def test_download_aria2c_resolves_the_url_through_the_worker_proxy(monkeypatch, tmp_path):
    monkeypatch.setattr(aria2c, "which", lambda name: "/usr/bin/aria2c")
    calls: list[str] = []

    def fake_download(url, dest, **kwargs):
        calls.append(url)
        Path(dest).write_bytes(b"x")
        return Path(dest)

    monkeypatch.setattr(aria2c, "download", fake_download)
    http = HttpClient(worker_proxy="https://worker.example/?url=")

    http.download("https://example.com/thing", tmp_path / "f")

    assert calls == ["https://worker.example/?url=https%3A%2F%2Fexample.com%2Fthing"]


# --- URL rewriting: [http] config -------------------------------------------


def test_http_config_loads_prefix_and_hosts(tmp_path, monkeypatch):
    write_config(
        tmp_path,
        '[http]\nurl_prefix = "https://p.example/"\n\n[http.hosts]\n'
        '"example.com" = "mirror.example"\n',
        monkeypatch,
    )

    with HttpClient() as http:
        assert http.url_prefix == "https://p.example/"
        assert http.host_map == {"example.com": "mirror.example"}
        assert http.resolve_url("https://example.com/a") == (
            "https://p.example/https://mirror.example/a"
        )
        assert http.resolve_url("https://other.com/a") == ("https://p.example/https://other.com/a")


def test_http_config_env_overrides_toml(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nurl_prefix = "https://p.example/"\n', monkeypatch)
    monkeypatch.setenv("PKIT_HTTP_URL_PREFIX", "https://env.example/")

    with HttpClient() as http:
        assert http.url_prefix == "https://env.example/"


def test_explicit_host_map_merges_over_config(tmp_path, monkeypatch):
    write_config(
        tmp_path,
        '[http.hosts]\n"example.com" = "mirror.example"\n"other.com" = "other-mirror"\n',
        monkeypatch,
    )

    with HttpClient(host_map={"example.com": "caller.example"}) as http:
        assert http.host_map == {
            "example.com": "caller.example",
            "other.com": "other-mirror",
        }


def test_explicit_empty_host_map_disables_config_hosts(tmp_path, monkeypatch):
    write_config(tmp_path, '[http.hosts]\n"example.com" = "mirror.example"\n', monkeypatch)

    with HttpClient(host_map={}) as http:
        assert http.host_map == {}
        assert http.resolve_url("https://example.com/a") == "https://example.com/a"


def test_config_hosts_compose_with_worker_proxy(tmp_path, monkeypatch):
    """The [http.hosts] map is applied and the worker proxy wraps the
    rewritten URL — the rewrites compose, never exclude each other."""
    write_config(
        tmp_path,
        '[http.hosts]\n"example.com" = "mirror.example"\n"other.com" = "other-mirror"\n',
        monkeypatch,
    )

    with HttpClient(worker_proxy="https://worker.example/?url=") as http:
        assert http.resolve_url("https://example.com/a") == (
            "https://worker.example/?url=https%3A%2F%2Fmirror.example%2Fa"
        )
        assert http.resolve_url("https://other.com/a") == (
            "https://worker.example/?url=https%3A%2F%2Fother-mirror%2Fa"
        )
        assert http.resolve_url("https://third.com/a") == (
            "https://worker.example/?url=https%3A%2F%2Fthird.com%2Fa"
        )


def test_explicit_empty_prefix_disables_config_prefix(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nurl_prefix = "https://p.example/"\n', monkeypatch)

    with HttpClient(url_prefix="") as http:
        assert http.url_prefix == ""
        assert http.resolve_url("https://example.com/a") == "https://example.com/a"


# --- Manual redirect following (always; one auth policy) --------------------


def test_request_follows_relative_redirect_through_proxy(http_server):
    http_server.route("GET", "/https://example.com/red", status=302, headers={"Location": "/thing"})
    http_server.route("GET", "/thing", json={"ok": True})

    with HttpClient(url_prefix=f"{http_server.url}/") as http:
        response = http.request("GET", "https://example.com/red")

    assert response.json() == {"ok": True}
    assert http_server.requests[-1]["path"] == "/thing"


def test_request_follows_absolute_redirect_through_proxy(http_server):
    http_server.route(
        "GET", "/https://a.com/red", status=302, headers={"Location": "https://b.com/thing"}
    )
    http_server.route("GET", "/https://b.com/thing", text="ok")

    with HttpClient(url_prefix=http_server.url) as http:
        response = http.request("GET", "https://a.com/red")

    assert response.text == "ok"
    assert http_server.requests[-1]["path"] == "/https://b.com/thing"


def test_request_redirect_303_switches_post_to_get(http_server):
    http_server.route(
        "POST", "/https://example.com/red", status=303, headers={"Location": "/thing"}
    )
    http_server.route("GET", "/thing", json={"ok": True})

    with HttpClient(url_prefix=http_server.url) as http:
        response = http.request("POST", "https://example.com/red", data={"a": 1})

    assert response.json() == {"ok": True}
    final = http_server.requests[-1]
    assert final["method"] == "GET"
    assert final["body"] == ""


def test_request_redirect_307_keeps_post_method_and_body(http_server):
    http_server.route(
        "POST", "/https://example.com/red", status=307, headers={"Location": "/thing"}
    )
    http_server.route("POST", "/thing", json={"ok": True})

    with HttpClient(url_prefix=http_server.url) as http:
        response = http.request("POST", "https://example.com/red", data={"a": "1"})

    assert response.json() == {"ok": True}
    final = http_server.requests[-1]
    assert final["method"] == "POST"
    assert parse_qs(final["body"]) == {"a": ["1"]}


def test_request_redirect_too_many_hops_raises(http_server):
    http_server.route("GET", "/https://example.com/loop", status=302, headers={"Location": "/loop"})
    http_server.route("GET", "/loop", status=302, headers={"Location": "/loop"})

    with HttpClient(url_prefix=http_server.url) as http, pytest.raises(HttpError) as exc:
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


def test_request_redirect_keeps_authorization_on_mapped_host(http_server):
    http_server.route("GET", "/thing", status=302, headers={"Location": "http://example.com/other"})
    http_server.route("GET", "/other", text="ok")

    with HttpClient(
        host_map={"example.com": f"127.0.0.1:{http_server.port}"},
        headers={"Authorization": "LOW key:secret"},
    ) as http:
        http.request("GET", "http://example.com/thing")

    # The canonical Location maps back to the mirror: same host, auth kept.
    assert http_server.requests[-1]["headers"]["Authorization"] == "LOW key:secret"


def test_request_redirect_keeps_authorization_across_configured_mirrors(http_server):
    """Two host_map keys sharing one server: the second mirror is trusted."""
    http_server.route("GET", "/thing", status=302, headers={"Location": "/other"})
    http_server.route("GET", "/other", text="ok")

    with HttpClient(
        host_map={
            "example.com": f"127.0.0.1:{http_server.port}",
            "mirror.example.com": f"localhost:{http_server.port}",
        },
        headers={"Authorization": "LOW key:secret"},
    ) as http:
        response = http.request("GET", "http://example.com/thing")

    assert response.text == "ok"
    assert http_server.requests[-1]["headers"]["Authorization"] == "LOW key:secret"


def test_request_redirect_keeps_authorization_on_proxy_host(http_server):
    """A hop that stays on the proxy host stays on trusted ground.

    The first URL is host-mapped and then rides the prefix proxy; the
    redirect target resolves onto the same proxy host — trusted ground.
    """
    mapped = f"/http://127.0.0.1:{http_server.port}/thing"
    http_server.route("GET", mapped, status=302, headers={"Location": "/other"})
    http_server.route("GET", "/other", text="ok")

    with HttpClient(
        host_map={"example.com": f"127.0.0.1:{http_server.port}"},
        url_prefix=f"http://localhost:{http_server.port}",
        headers={"Authorization": "LOW key:secret"},
    ) as http:
        response = http.request("GET", "http://example.com/thing")

    assert response.text == "ok"
    assert http_server.requests[-1]["headers"]["Authorization"] == "LOW key:secret"


def test_request_redirect_keeps_authorization_onto_configured_mirror(http_server):
    """A hop onto another configured mirror's host is trusted ground.

    mirror.example.com maps to a second netloc on the same server; the
    canonical Location is itself a host_map key, so the target resolves
    onto a different mirror host — trusted like every configured mirror.
    """
    http_server.route(
        "GET", "/thing", status=302, headers={"Location": "http://mirror.example.com/other"}
    )
    http_server.route("GET", "/other", text="ok")

    with HttpClient(
        host_map={
            "example.com": f"127.0.0.1:{http_server.port}",
            "mirror.example.com": f"localhost:{http_server.port}",
        },
        headers={"Authorization": "LOW key:secret"},
    ) as http:
        response = http.request("GET", "http://example.com/thing")

    assert response.text == "ok"
    assert http_server.requests[-1]["headers"]["Authorization"] == "LOW key:secret"


def test_request_redirect_drops_authorization_cross_host(http_server):
    """A mapped host redirecting to an unrelated host: the hop loses the key."""
    http_server.route(
        "GET",
        "/thing",
        status=302,
        headers={"Location": f"http://localhost:{http_server.port}/other"},
    )
    http_server.route("GET", "/other", text="ok")

    with HttpClient(
        host_map={"example.com": f"127.0.0.1:{http_server.port}"},
        headers={"Authorization": "LOW key:secret"},
    ) as http:
        response = http.request("GET", "http://example.com/thing")

    assert response.text == "ok"
    assert "Authorization" not in http_server.requests[-1]["headers"]


def test_request_maps_transport_error_while_rewriting():
    # Port 1 on localhost is never listening: connection refused, no response.
    with HttpClient(url_prefix="http://127.0.0.1:1") as http, pytest.raises(HttpError) as exc:
        http.request("GET", "https://example.com/thing")

    assert exc.value.status_code is None


def test_request_maps_http_error_while_rewriting(http_server):
    http_server.route("GET", "/https://example.com/thing", status=500, text="exploded")

    with HttpClient(url_prefix=http_server.url) as http, pytest.raises(HttpError) as exc:
        http.request("GET", "https://example.com/thing")

    assert exc.value.status_code == 500
    assert exc.value.body == "exploded"


def test_request_redirect_without_location_returns_response(http_server):
    http_server.route("GET", "/https://example.com/thing", status=302, text="stuck")

    with HttpClient(url_prefix=http_server.url) as http:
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


def test_download_auto_uses_aria2c_when_available(monkeypatch, tmp_path):
    monkeypatch.setattr(aria2c, "which", lambda name: "/usr/bin/aria2c")
    calls: list[tuple[str, str, dict]] = []

    def fake_download(url, dest, **kwargs):
        calls.append((url, str(dest), kwargs))
        Path(dest).write_bytes(b"aria2c bytes")
        return Path(dest)

    monkeypatch.setattr(aria2c, "download", fake_download)

    with HttpClient() as http:
        assert http.download("https://example.com/thing", tmp_path / "f") == tmp_path / "f"

    assert calls[0][0] == "https://example.com/thing"
    assert calls[0][2]["user_agent"].startswith("pkit/")
    assert (tmp_path / "f").read_bytes() == b"aria2c bytes"


def test_download_auto_falls_back_to_http_without_aria2c(http_server, tmp_path):
    http_server.route("GET", "/thing", text="bytes")

    with HttpClient() as http:
        assert http.download(f"{http_server.url}/thing", tmp_path / "f") == tmp_path / "f"

    assert (tmp_path / "f").read_bytes() == b"bytes"


def test_download_http_pinned_ignores_available_aria2c(monkeypatch, http_server, tmp_path):
    monkeypatch.setattr(aria2c, "which", lambda name: "/usr/bin/aria2c")
    used_aria2c = []
    monkeypatch.setattr(aria2c, "download", lambda url, dest, **kwargs: used_aria2c.append(url))
    http_server.route("GET", "/thing", text="bytes")

    with HttpClient() as http:
        assert (
            http.download(f"{http_server.url}/thing", tmp_path / "f", downloader="http")
            == tmp_path / "f"
        )

    assert used_aria2c == []
    assert (tmp_path / "f").read_bytes() == b"bytes"


def test_download_aria2c_pinned_but_missing_raises(monkeypatch, tmp_path):
    with HttpClient() as http, pytest.raises(HttpError) as exc:
        http.download("https://example.com/thing", tmp_path / "f", downloader="aria2c")

    assert "aria2c is not installed" in str(exc.value)


def test_download_rejects_unknown_downloader(http_server, tmp_path):
    with HttpClient() as http, pytest.raises(ValueError):
        http.download(f"{http_server.url}/thing", tmp_path / "f", downloader="curl")


def test_download_downloader_env_config(monkeypatch, http_server, tmp_path):
    """PKIT_HTTP_DOWNLOADER pins the engine without touching the call."""
    monkeypatch.setattr(aria2c, "which", lambda name: "/usr/bin/aria2c")
    monkeypatch.setenv("PKIT_HTTP_DOWNLOADER", "http")
    used_aria2c = []
    monkeypatch.setattr(aria2c, "download", lambda url, dest, **kwargs: used_aria2c.append(url))
    http_server.route("GET", "/thing", text="bytes")

    with HttpClient() as http:
        http.download(f"{http_server.url}/thing", tmp_path / "f")

    assert used_aria2c == []
    assert (tmp_path / "f").read_bytes() == b"bytes"


def test_download_aria2c_resolves_the_url_through_the_host_map(monkeypatch, tmp_path):
    monkeypatch.setattr(aria2c, "which", lambda name: "/usr/bin/aria2c")
    calls: list[str] = []

    def fake_download(url, dest, **kwargs):
        calls.append(url)
        Path(dest).write_bytes(b"x")
        return Path(dest)

    monkeypatch.setattr(aria2c, "download", fake_download)
    http = HttpClient(host_map={"example.com": "mirror.example.com:8443"})

    http.download("https://example.com/thing", tmp_path / "f")

    assert calls == ["https://mirror.example.com:8443/thing"]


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


def test_download_forwards_progress_to_aria2c(monkeypatch, tmp_path):
    monkeypatch.setattr(aria2c, "which", lambda name: "/usr/bin/aria2c")
    seen: list[dict] = []

    def fake_download(url, dest, **kwargs):
        seen.append(kwargs)
        Path(dest).write_bytes(b"x")
        return Path(dest)

    monkeypatch.setattr(aria2c, "download", fake_download)
    report = print

    with HttpClient() as http:
        http.download("https://example.com/thing", tmp_path / "f", progress=report)

    assert seen[0]["progress"] is report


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
