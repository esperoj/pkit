"""Wayback SDK contracts through the public surface.

save_url() and cdx() are the only entry points exercised. The internals
they compose (submission lock, queue wait, job polling, error mapping)
are covered implicitly by driving the boundary fakes — the network
transport (FakeHttpClient / a real local server), the one boundary pkit
does not own. Configuration contracts (credentials, host, worker proxy)
are asserted on public attributes and, where the wire matters, through
the local server's request log.
"""

from urllib.parse import quote

import pytest

from pkit.lib.errors import TransientError
from pkit.lib.http import HttpError
from pkit.wayback.client import (
    BASE_URL,
    DEFAULT_HOST,
    DEFAULT_LOCK_FILE,
    ENV_ACCESS_KEY,
    ENV_SECRET_KEY,
    JOB_POLL_INTERVAL,
    QUEUE_POLL_INTERVAL,
    SUBMIT_SETTLE_TIME,
    CdxCapture,
    SaveOptions,
    SaveResult,
    WaybackClient,
    WaybackError,
    distinct_captures,
)


def _wb(**kwargs):
    """A client built from arguments alone; stateless, so no with-block."""
    return WaybackClient(**kwargs)


def write_config(tmp_path, body, monkeypatch) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(body, encoding="utf-8")
    monkeypatch.setenv("PKIT_CONFIG", str(config_file))


def save_flow(fake_http, *, job_id="job1", timestamp="123") -> None:
    """Program the fake transport for one successful save_url round-trip.

    The final poll response carries no original_url, so the archive URL
    is built from the submitted one (the fallback branch).
    """
    fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
    fake_http.on(f"{BASE_URL}/save", json={"job_id": job_id})
    fake_http.on(
        f"{BASE_URL}/save/status/{job_id}", json={"status": "success", "timestamp": timestamp}
    )


# --- credentials --------------------------------------------------------------


def test_env_credentials_reach_the_wire(http_server, monkeypatch):
    monkeypatch.setenv(ENV_ACCESS_KEY, "env-key")
    monkeypatch.setenv(ENV_SECRET_KEY, "env-secret")
    http_server.route("GET", "/cdx/search/cdx", json=[])

    client = _wb(lock_file="", host="mirror.example", worker_proxy=f"{http_server.url}/?url=")
    client.cdx("https://host/a")

    sent = http_server.requests[-1]
    assert sent["headers"]["Authorization"] == "LOW env-key:env-secret"
    assert sent["target"].startswith("https://mirror.example/cdx/search/cdx")


def test_credentials_fall_back_to_wayback_config(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_ACCESS_KEY, raising=False)
    monkeypatch.delenv(ENV_SECRET_KEY, raising=False)
    write_config(
        tmp_path, '[wayback]\naccess_key = "file-key"\nsecret_key = "file-secret"\n', monkeypatch
    )

    client = _wb(lock_file="")
    assert client.api_key == "file-key"
    assert client.api_secret == "file-secret"


def test_explicit_credentials_override_env_on_the_wire(http_server, monkeypatch):
    monkeypatch.setenv(ENV_ACCESS_KEY, "old-key")
    monkeypatch.setenv(ENV_SECRET_KEY, "old-secret")
    http_server.route("GET", "/cdx/search/cdx", json=[])

    client = _wb(
        api_key="new-key",
        api_secret="new-secret",
        lock_file="",
        host="mirror.example",
        worker_proxy=f"{http_server.url}/?url=",
    )
    client.cdx("https://host/a")

    assert http_server.requests[-1]["headers"]["Authorization"] == "LOW new-key:new-secret"


def test_missing_credentials_send_no_auth_header(http_server, monkeypatch):
    monkeypatch.delenv(ENV_ACCESS_KEY, raising=False)
    monkeypatch.delenv(ENV_SECRET_KEY, raising=False)
    http_server.route("GET", "/cdx/search/cdx", json=[])

    client = _wb(lock_file="", worker_proxy=f"{http_server.url}/?url=")
    client.cdx("https://host/a")

    sent = http_server.requests[-1]
    assert "Authorization" not in sent["headers"]
    assert sent["target"].startswith(f"{BASE_URL}/cdx/search/cdx")


# --- host resolution ----------------------------------------------------------


@pytest.mark.parametrize(
    ("host_argument", "host"),
    [
        ({}, DEFAULT_HOST),
        ({"host": "mirror.example"}, "mirror.example"),
        ({"host": "web.archive.org"}, DEFAULT_HOST),
        ({"host": "WEB.ARCHIVE.ORG"}, DEFAULT_HOST),
        ({"host": ""}, DEFAULT_HOST),
    ],
    ids=["default", "explicit", "canonical-spelling", "case-insensitive", "empty"],
)
def test_host_resolution(fake_http, host_argument, host):
    """Every client request goes to https://{host}; the fake transport
    answers only that prefix, so a stray host fails loudly."""
    fake_http.on(f"https://{host}/cdx/search/cdx", json=[])

    client = _wb(lock_file="", http=fake_http, **host_argument)
    assert client.host == host
    client.cdx("https://host/a")

    assert fake_http.requests[0]["url"].startswith(f"https://{host}/cdx/search/cdx")


def test_host_from_env(monkeypatch, fake_http):
    monkeypatch.setenv("PKIT_WAYBACK_HOST", "env-mirror.example")
    fake_http.on("https://env-mirror.example/cdx/search/cdx", json=[])

    client = _wb(lock_file="", http=fake_http)
    client.cdx("https://host/a")

    assert client.host == "env-mirror.example"


def test_host_from_toml(tmp_path, monkeypatch, fake_http):
    write_config(tmp_path, '[wayback]\nhost = "toml-mirror.example"\n', monkeypatch)
    fake_http.on("https://toml-mirror.example/cdx/search/cdx", json=[])

    client = _wb(lock_file="", http=fake_http)
    assert client.worker_proxy == ""
    client.cdx("https://host/a")

    assert client.host == "toml-mirror.example"


# --- worker proxy ------------------------------------------------------------


def test_defaults_are_canonical_and_proxyless(fake_http):
    client = _wb(lock_file="", http=fake_http)
    assert client.host == DEFAULT_HOST
    assert client.worker_proxy == ""


def test_explicit_worker_proxy_wraps_the_mirror(http_server):
    """The worker proxy wraps the mirror's endpoints, not the canonical ones."""
    http_server.route("GET", "/cdx/search/cdx", json=[])

    client = _wb(lock_file="", host="mirror.example", worker_proxy=f"{http_server.url}/?url=")
    client.cdx("https://host/a")

    sent = http_server.requests[-1]
    assert sent["path"].startswith(
        f"/?url={quote('https://mirror.example/cdx/search/cdx', safe='')}"
    )
    assert sent["target"].startswith("https://mirror.example/cdx/search/cdx")


def test_worker_proxy_from_env(monkeypatch, http_server):
    monkeypatch.setenv("PKIT_WAYBACK_WORKER_PROXY", f"{http_server.url}/?url=")
    http_server.route("GET", "/cdx/search/cdx", json=[])

    client = _wb(lock_file="")
    client.cdx("https://host/a")

    assert client.worker_proxy == f"{http_server.url}/?url="
    assert http_server.requests[-1]["target"].startswith(f"{BASE_URL}/cdx/search/cdx")


def test_worker_proxy_from_toml(tmp_path, monkeypatch, http_server):
    write_config(
        tmp_path,
        f'[wayback]\nhost = "toml-mirror.example"\nworker_proxy = "{http_server.url}/?url="\n',
        monkeypatch,
    )
    http_server.route("GET", "/cdx/search/cdx", json=[])

    client = _wb(lock_file="")
    client.cdx("https://host/a")

    assert client.host == "toml-mirror.example"
    assert http_server.requests[-1]["target"].startswith(
        "https://toml-mirror.example/cdx/search/cdx"
    )


def test_worker_proxy_none_inherits_http_config(tmp_path, monkeypatch, http_server):
    write_config(tmp_path, f'[http]\nworker_proxy = "{http_server.url}/?url="\n', monkeypatch)
    http_server.route("GET", "/cdx/search/cdx", json=[])

    client = _wb(lock_file="")
    client.cdx("https://host/a")

    assert http_server.requests[-1]["target"].startswith(f"{BASE_URL}/cdx/search/cdx")


def test_explicit_empty_worker_proxy_opts_out(tmp_path, monkeypatch):
    write_config(tmp_path, '[http]\nworker_proxy = "https://global.example/?url="\n', monkeypatch)

    client = _wb(lock_file="", worker_proxy="")
    assert client.worker_proxy == ""


def test_explicit_worker_proxy_overrides_config(tmp_path, monkeypatch, http_server):
    write_config(tmp_path, '[wayback]\nworker_proxy = "https://toml.example/?url="\n', monkeypatch)
    http_server.route("GET", "/cdx/search/cdx", json=[])

    client = _wb(lock_file="", worker_proxy=f"{http_server.url}/?url=")
    client.cdx("https://host/a")

    assert http_server.requests[-1]["target"].startswith(f"{BASE_URL}/cdx/search/cdx")


# --- submission lock ----------------------------------------------------------


def test_lock_file_none_uses_default(fake_http):
    client = WaybackClient(lock_file=None, http=fake_http)
    assert client.lock_file == DEFAULT_LOCK_FILE


def test_save_url_takes_the_submission_lock(tmp_path, fake_http, disable_sleep):
    """Submission creates and holds the lock file (the flock is exclusive)."""
    lock = tmp_path / "spn2.lock"
    save_flow(fake_http)

    client = _wb(api_key="k", api_secret="s", lock_file=str(lock), http=fake_http)
    client.save_url("http://example.com")

    assert lock.exists()


# --- save_url -----------------------------------------------------------------


def test_save_url_round_trips_over_the_fake_transport(fake_http, disable_sleep):
    save_flow(fake_http)

    client = _wb(api_key="k", api_secret="s", lock_file="", http=fake_http)
    result = client.save_url("http://example.com")

    assert result == SaveResult(
        url="http://example.com",
        archive_url=f"{BASE_URL}/web/123id_/http://example.com",
        job_id="job1",
    )
    post = next(request for request in fake_http.requests if request["method"] == "POST")
    assert post["url"] == f"{BASE_URL}/save"
    assert post["data"]["url"] == "http://example.com"


def test_save_url_posts_the_options_form(fake_http, disable_sleep):
    save_flow(fake_http)
    opts = SaveOptions(
        capture_all=True,
        capture_outlinks=True,
        email_result=False,
        force_get=False,
        skip_first_archive=False,
    )

    client = _wb(api_key="k", api_secret="s", lock_file="", http=fake_http)
    client.save_url("http://example.com", opts=opts)

    post = next(request for request in fake_http.requests if request["method"] == "POST")
    assert post["data"] == {
        "url": "http://example.com",
        "capture_all": 1,
        "capture_outlinks": 1,
        "email_result": 0,
        "force_get": 0,
        "skip_first_archive": 0,
    }


def test_save_url_requires_url(client):
    with pytest.raises(ValueError):
        client.save_url("")


def test_save_url_requires_a_job_id(fake_http, disable_sleep):
    fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
    fake_http.on(f"{BASE_URL}/save", json={})

    client = _wb(lock_file="", http=fake_http)
    with pytest.raises(WaybackError, match="Missing job_id"):
        client.save_url("http://x")


def test_save_url_rejects_success_without_timestamp(fake_http, disable_sleep):
    fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
    fake_http.on(f"{BASE_URL}/save", json={"job_id": "job1"})
    fake_http.on(f"{BASE_URL}/save/status/job1", json={"status": "success", "timestamp": ""})

    client = _wb(lock_file="", http=fake_http)
    with pytest.raises(WaybackError, match="without timestamp"):
        client.save_url("http://x")


def test_save_url_polls_pending_jobs_until_success(fake_http, monkeypatch):
    """A pending first poll sleeps the poll interval; the archive URL
    follows the response's original_url, not the submitted one."""
    sleeps = []
    monkeypatch.setattr("pkit.wayback.client.time.sleep", lambda s: sleeps.append(s))
    # Enqueued responses answer the first three requests in order:
    # queue poll, POST, first (pending) status poll. The success route
    # then answers the second status poll.
    fake_http.enqueue(json={"available": 1})
    fake_http.enqueue(json={"job_id": "job1"})
    fake_http.enqueue(json={"status": "pending"})
    fake_http.on(
        f"{BASE_URL}/save/status/job1",
        json={"status": "success", "timestamp": "1", "original_url": "http://y"},
    )

    client = _wb(lock_file="", http=fake_http)
    result = client.save_url("http://x")

    assert result.archive_url == f"{BASE_URL}/web/1id_/http://y"
    assert sleeps == [SUBMIT_SETTLE_TIME, JOB_POLL_INTERVAL]


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ({"status": "error", "error": "bad"}, "bad"),
        ({"status": "error", "message": "worse"}, "worse"),
        ({"status": "weird"}, "weird"),
    ],
)
def test_save_url_reports_job_failures(fake_http, disable_sleep, payload, match):
    fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
    fake_http.on(f"{BASE_URL}/save", json={"job_id": "job1"})
    fake_http.on(f"{BASE_URL}/save/status/job1", json=payload)

    client = _wb(lock_file="", http=fake_http)
    with pytest.raises(WaybackError, match=match):
        client.save_url("http://x")


def test_save_url_maps_transport_failure_to_transient(fake_http, disable_sleep):
    fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
    fake_http.on(f"{BASE_URL}/save", error=HttpError("connection reset"))

    client = _wb(lock_file="", http=fake_http)
    with pytest.raises(TransientError, match="connection reset"):
        client.save_url("http://x")


def test_save_url_maps_a_failed_poll_to_wayback_error(fake_http, disable_sleep):
    fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
    fake_http.on(f"{BASE_URL}/save", json={"job_id": "job1"})
    fake_http.on(f"{BASE_URL}/save/status/job1", status=404, text="nope")

    client = _wb(lock_file="", http=fake_http)
    with pytest.raises(WaybackError):
        client.save_url("http://x")


def test_save_url_times_out_waiting_for_queue(fake_http, monkeypatch):
    values = iter([0.0, 301.0])
    monkeypatch.setattr("pkit.wayback.client.time.monotonic", lambda: next(values))

    client = _wb(lock_file="", http=fake_http)
    with pytest.raises(TransientError, match="queue"):
        client.save_url("http://x")


def test_save_url_times_out_polling_the_job(fake_http, monkeypatch):
    values = iter([0.0, 0.0, 0.0, 181.0])
    monkeypatch.setattr("pkit.wayback.client.time.monotonic", lambda: next(values))
    fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
    fake_http.on(f"{BASE_URL}/save", json={"job_id": "job1"})

    client = _wb(lock_file="", http=fake_http)
    with pytest.raises(TransientError):
        client.save_url("http://x")


@pytest.mark.parametrize(
    ("replies", "sleeps"),
    [
        ([{"available": 1}], []),
        ([{"available": 0}, {"available": 2}], [QUEUE_POLL_INTERVAL]),
        ([{"available": "bogus"}, {"available": 1}], [QUEUE_POLL_INTERVAL]),
    ],
    ids=["immediate", "polls-until-available", "bad-value"],
)
def test_save_url_polls_until_the_queue_has_room(fake_http, monkeypatch, replies, sleeps):
    """Each enqueued reply answers one availability poll in order; the
    settle sleep follows the successful submission."""
    recorded = []
    monkeypatch.setattr("pkit.wayback.client.time.sleep", lambda s: recorded.append(s))
    save_flow(fake_http)
    for reply in replies:
        fake_http.enqueue(json=reply)

    client = _wb(lock_file="", http=fake_http)
    client.save_url("http://example.com")

    assert recorded == [*sleeps, SUBMIT_SETTLE_TIME]
    availability = [r for r in fake_http.requests if "/save/status/user" in r["url"]]
    assert len(availability) == len(replies)


@pytest.mark.parametrize(
    "error", [TransientError, WaybackError, ValueError], ids=["transient", "permanent", "auth"]
)
def test_save_url_proceeds_when_availability_errors(fake_http, disable_sleep, error):
    """An unavailable/unauthorized availability check defers to the save
    endpoint, which reports the real error."""
    save_flow(fake_http)
    fake_http.enqueue(error=error("HTTP 401: Unauthorized"))

    client = _wb(lock_file="", http=fake_http)
    result = client.save_url("http://example.com")

    assert result.job_id == "job1"


# --- cdx ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "expected_exception"),
    [
        (401, ValueError),
        (403, ValueError),
        (429, TransientError),
        (500, TransientError),
        (404, WaybackError),
    ],
)
def test_cdx_maps_http_statuses(fake_http, status_code, expected_exception):
    fake_http.on(f"{BASE_URL}/cdx/search/cdx", status=status_code, text="nope")

    client = _wb(lock_file="", http=fake_http)
    with pytest.raises(expected_exception):
        client.cdx("https://host/a")


def test_cdx_parses_rows_and_skips_header(fake_http):
    fake_http.on(
        f"{BASE_URL}/cdx/search/cdx",
        json=[
            ["original", "timestamp", "digest", "statuscode", "mimetype"],
            ["https://host/a", "20260101000000", "ABC", "200", "application/pdf"],
        ],
    )
    client = _wb(lock_file="", http=fake_http)
    rows = client.cdx("https://host/", match_type="prefix")
    assert rows == [
        CdxCapture(
            original="https://host/a",
            timestamp="20260101000000",
            digest="ABC",
            statuscode="200",
            mimetype="application/pdf",
        )
    ]


def test_cdx_non_json_body_is_empty_list(fake_http):
    fake_http.on(f"{BASE_URL}/cdx/search/cdx", text="not json")
    client = _wb(lock_file="", http=fake_http)
    assert client.cdx("https://host/a") == []


def test_cdx_requires_url(fake_http):
    client = _wb(lock_file="", http=fake_http)
    with pytest.raises(ValueError):
        client.cdx("")


def test_cdx_sends_query(fake_http):
    fake_http.on(f"{BASE_URL}/cdx/search/cdx", json=[])
    client = _wb(lock_file="", http=fake_http)
    client.cdx("https://host/a", match_type="prefix", limit=5)
    url = fake_http.requests[0]["url"]
    assert "matchType=prefix" in url
    assert "limit=5" in url
    assert "url=https%3A%2F%2Fhost%2Fa" in url


# --- distinct captures --------------------------------------------------------


def test_distinct_captures_keeps_first_per_payload():
    captures = [
        CdxCapture("https://u", "20200101000000", "D1", "200", "text/plain"),
        CdxCapture("https://u", "20200202000000", "D1", "200", "text/plain"),
        CdxCapture("https://u", "20200303000000", "D2", "200", "text/plain"),
        CdxCapture("https://v", "20200404000000", "D1", "200", "text/html"),
    ]

    assert distinct_captures(captures) == [captures[0], captures[2], captures[3]]


def test_distinct_captures_empty():
    assert distinct_captures([]) == []
