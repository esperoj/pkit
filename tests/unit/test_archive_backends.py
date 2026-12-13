"""The stateless archive remote operations: rclone and wayback.

Everything except the actual remotes is real: entries, hashes, the FakeRclone
shell seam, the FakeHttpClient transport seam.
"""

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import FakeResponse

from pkit.archive import rclone as rclone_backend
from pkit.archive import wayback as wayback_backend
from pkit.archive.cas import Entry, Hashes
from pkit.archive.errors import ArchiveError
from pkit.archive.remote import RemoteFile
from pkit.lib import rclone as lib_rclone
from pkit.lib.errors import TransientError
from pkit.lib.http import HttpClient, Response
from pkit.lib.shell import CommandNotFound, ShellError
from pkit.wayback.client import BASE_URL, DEFAULT_HOST, CdxCapture, WaybackClient

PAYLOAD = b"pandora"
SHA1 = hashlib.sha1(PAYLOAD).hexdigest()
WANT = Hashes(sha256="c" * 64, sha1=SHA1)


def _row(hashes: dict, path: str = "v1.cbz") -> dict:
    return {"Path": path, "Name": path, "Size": len(PAYLOAD), "IsDir": False, "Hashes": hashes}


class TestRcloneOps:
    def test_requires_colon_prefix(self):
        with pytest.raises(ValueError, match="not an rclone remote"):
            rclone_backend.list_remote("local-path")

    def test_list_parses_rows_and_hashes(self, rclone):
        rclone.rows = [
            _row(
                {"SHA-1": SHA1.upper(), "MD5": "B" * 32, "bogus": "x", "SHA-256": "c" * 64},
                "manga/v1.cbz",
            )
        ]

        files = rclone_backend.list_remote("ia:x")

        assert files == (
            RemoteFile(
                location="ia:x/manga/v1.cbz",
                hashes=(f"md5:{'b' * 32}", f"sha1:{SHA1}", f"sha256:{'c' * 64}"),
            ),
        )

    def test_list_uses_name_when_path_missing(self, rclone):
        rclone.rows = [{"Name": "loose.bin", "IsDir": False, "Hashes": {"MD5": "b" * 32}}]

        assert rclone_backend.list_remote("ia:x")[0].location == "ia:x/loose.bin"

    def test_list_joins_trailing_slash_prefix_once(self, rclone):
        """/" prefixes join without a second slash: ia:x/ + manga/v1.cbz."""
        rclone.rows = [_row({"SHA-1": SHA1}, "manga/v1.cbz")]

        assert rclone_backend.list_remote("ia:x/")[0].location == "ia:x/manga/v1.cbz"

    def test_list_rejects_invalid_json(self, rclone):
        rclone.enqueue("not-json{")
        with pytest.raises(lib_rclone.RcloneError, match="invalid JSON"):
            rclone_backend.list_remote("ia:x")

    def test_verify_missing_when_rclone_reports_not_found(self, rclone):
        rclone.enqueue(ShellError("rclone: not found", returncode=3))
        assert rclone_backend.verify_location("ia:x/gone", WANT) == "missing"

    def test_verify_maps_other_shell_failures_to_rclone_error(self, rclone):
        rclone.enqueue(ShellError("rclone exited 1", returncode=1))
        with pytest.raises(lib_rclone.RcloneError):
            rclone_backend.verify_location("ia:x/f", WANT)

    def test_list_accepts_single_object_answer(self, rclone):
        rclone.enqueue(json.dumps({"Name": "single.bin", "IsDir": False, "Hashes": {}}))
        assert rclone_backend.list_remote("ia:x")[0].location == "ia:x/single.bin"

    def test_list_ignores_non_row_json(self, rclone):
        rclone.enqueue("42")
        assert rclone_backend.list_remote("ia:x") == ()

    @pytest.mark.parametrize(
        ("row", "status"),
        [
            (_row({"SHA-1": SHA1}), "ok"),
            (_row({"MD5": "c" * 32}), "mismatch"),
            (_row({}), "unknown"),
            ({"IsDir": True}, "missing"),
        ],
    )
    def test_verify_statuses(self, rclone, row, status):
        rclone.enqueue(json.dumps([row]))
        assert rclone_backend.verify_location("ia:x/v1.cbz", WANT) == status

    def test_lib_errors_flow_through_untouched(self, rclone):
        """The shared lib model: exit 5 is TransientError, a missing binary an OSError."""
        rclone.enqueue(CommandNotFound("command not found: rclone"))
        with pytest.raises(CommandNotFound):
            rclone_backend.list_remote("ia:x")

        rclone.enqueue(ShellError("rclone exited 5: busy", returncode=5))
        with pytest.raises(TransientError):
            rclone_backend.list_remote("ia:x")

        rclone.enqueue(ShellError("rclone exited 1: bad", returncode=1))
        with pytest.raises(lib_rclone.RcloneError):
            rclone_backend.list_remote("ia:x")

    def test_copy_writes_manifest_then_lists(self, rclone, tmp_path, monkeypatch):
        root = tmp_path
        (root / "v1.cbz").write_bytes(PAYLOAD)
        entry = Entry(path=root / "v1.cbz", relpath="v1.cbz", size=7, hashes=WANT)
        rclone.rows = [_row({"SHA-1": SHA1})]
        manifests: list[str] = []
        real_copy_files = lib_rclone.copy_files

        def spy_copy_files(root_arg, prefix, manifest, *, timeout=None):
            manifests.append(Path(manifest).read_text())
            return real_copy_files(root_arg, prefix, manifest, timeout=timeout)

        monkeypatch.setattr(lib_rclone, "copy_files", spy_copy_files)

        files = list(rclone_backend.copy_to_remote("ia:x", root, [entry]))

        assert manifests == ["v1.cbz\n"]
        copy_call = next(call for call in rclone.calls if call[1] == "copy")
        assert "--files-from-raw" in copy_call
        assert copy_call[-2:] == [str(root), "ia:x"]
        assert files[0].location == "ia:x/v1.cbz"

    def test_copy_with_no_entries_transfers_nothing(self, rclone, tmp_path):
        assert list(rclone_backend.copy_to_remote("ia:x", tmp_path, [])) == []
        assert not any(call[1] == "copy" for call in rclone.calls)

    def test_fetch_runs_copyto(self, rclone, tmp_path):
        rclone_backend.fetch_location("ia:x/v1.cbz", tmp_path / "dest")

        assert rclone.calls[0][:4] == ["rclone", "copyto", "--copy-links", "ia:x/v1.cbz"]


def _capture(
    digest: bytes, timestamp: str, original: str = "https://host/manga/v1.cbz", code: str = "200"
):
    return CdxCapture(
        original=original,
        timestamp=timestamp,
        digest=base64.b32encode(digest).decode(),
        statuscode=code,
        mimetype="application/octet-stream",
    )


def _digest() -> bytes:
    return hashlib.sha1(PAYLOAD).digest()


class TestWaybackOps:
    def client(self, fake_http) -> WaybackClient:
        return WaybackClient(http=fake_http, lock_file="", timeout=0.1)

    def cdx(self, fake_http, captures, *, header: bool = False) -> None:
        rows = [
            ["original", "timestamp", "digest", "statuscode", "mimetype"],
            *[[c.original, c.timestamp, c.digest, c.statuscode, c.mimetype] for c in captures],
        ]
        fake_http.on(f"{BASE_URL}/cdx/search/cdx", json=rows if header else rows[1:])

    def test_list_dedupes_oldest_200_capture(self, fake_http):
        self.cdx(
            fake_http,
            [
                _capture(_digest(), "20260202000000"),
                _capture(_digest(), "20260101000000"),
                _capture(_digest(), "20260303000000", code="404"),
                _capture(b"\x00" * 20, "20260404000000", original="https://host/other"),
            ],
            header=True,
        )

        files = wayback_backend.list_wayback(
            "manga", base_url="https://host", client=self.client(fake_http)
        )

        assert len(files) == 2
        ours = next(item for item in files if "manga" in item.location)
        assert "20260101000000" in ours.location
        assert ours.hashes == (f"sha1:{SHA1}",)

    def test_list_skips_unparsable_digests(self, fake_http):
        bad = CdxCapture(
            original="https://host/manga/v1.cbz",
            timestamp="20260101000000",
            digest="!!!not-base32!!!",
            statuscode="200",
            mimetype="application/octet-stream",
        )
        self.cdx(fake_http, [bad])

        files = wayback_backend.list_wayback(
            "manga", base_url="https://host", client=self.client(fake_http)
        )

        assert files == ()

    def test_list_requires_base_url_to_build_urls(self, fake_http):
        with pytest.raises(ValueError, match="wayback_url"):
            wayback_backend.list_wayback("manga", base_url="", client=self.client(fake_http))

    def test_list_5xx_is_transient(self, fake_http):
        """The shared error model: retry later (exit 75), not a hard failure."""
        fake_http.on(f"{BASE_URL}/cdx/search/cdx", status=500, text="boom")
        with pytest.raises(TransientError, match="500"):
            wayback_backend.list_wayback(
                "manga", base_url="https://host", client=self.client(fake_http)
            )

    def test_list_429_is_transient(self, fake_http):
        fake_http.on(f"{BASE_URL}/cdx/search/cdx", status=429, text="slow down")
        with pytest.raises(TransientError, match="429"):
            wayback_backend.list_wayback(
                "manga", base_url="https://host", client=self.client(fake_http)
            )

    def test_list_keeps_oldest_when_a_newer_capture_came_first(self, fake_http):
        self.cdx(
            fake_http,
            [
                _capture(_digest(), "20260303000000"),
                _capture(_digest(), "20260101000000"),
                _capture(_digest(), "20260202000000"),  # newer than the oldest: ignored
            ],
        )

        files = wayback_backend.list_wayback(
            "manga", base_url="https://host", client=self.client(fake_http)
        )

        assert "20260101000000" in files[0].location

    def test_copy_stages_and_saves(self, fake_http, disable_sleep, monkeypatch, tmp_path):
        staged: list[str] = []
        monkeypatch.setattr(lib_rclone, "copyto", lambda src, dest: staged.append(dest))
        source = tmp_path / "v1.cbz"
        source.write_bytes(PAYLOAD)
        entry = Entry(path=source, relpath="v1.cbz", size=7, hashes=WANT)
        fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
        fake_http.on(f"{BASE_URL}/save", json={"job_id": "j1"})
        fake_http.on(
            f"{BASE_URL}/save/status/j1",
            json={
                "status": "success",
                "timestamp": "9",
                "original_url": "https://host/manga/v1.cbz",
            },
        )

        out = list(
            wayback_backend.copy_wayback(
                "manga", tmp_path, [entry], base_url="https://host", client=self.client(fake_http)
            )
        )

        assert staged == ["pkit-archive:manga/v1.cbz"]
        assert out[0].location == f"wayback:{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        assert out[0].hashes == WANT.identifiers

    def test_copy_maps_rate_limit_to_transient(
        self, fake_http, disable_sleep, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(lib_rclone, "copyto", lambda src, dest: None)
        entry = Entry(path=tmp_path / "v1.cbz", relpath="v1.cbz", size=7, hashes=WANT)
        fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
        fake_http.on(f"{BASE_URL}/save", status=429, text="rate limit")

        with pytest.raises(TransientError, match="429"):
            list(
                wayback_backend.copy_wayback(
                    "manga",
                    tmp_path,
                    [entry],
                    base_url="https://host",
                    client=self.client(fake_http),
                )
            )

    def test_copy_5xx_is_transient(self, fake_http, disable_sleep, monkeypatch, tmp_path):
        monkeypatch.setattr(lib_rclone, "copyto", lambda src, dest: None)
        entry = Entry(path=tmp_path / "v1.cbz", relpath="v1.cbz", size=7, hashes=WANT)
        fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
        fake_http.on(f"{BASE_URL}/save", status=500, text="broken")

        with pytest.raises(TransientError, match="500"):
            list(
                wayback_backend.copy_wayback(
                    "manga",
                    tmp_path,
                    [entry],
                    base_url="https://host",
                    client=self.client(fake_http),
                )
            )

    def test_verify_ok_and_mismatch(self, fake_http):
        location = f"wayback:{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        client = self.client(fake_http)

        self.cdx(fake_http, [_capture(_digest(), "9")])
        assert wayback_backend.verify_wayback(client, location, WANT) == "ok"

        self.cdx(fake_http, [_capture(hashlib.sha1(b"other").digest(), "9")])
        assert wayback_backend.verify_wayback(client, location, WANT) == "mismatch"

    def test_verify_ignores_non_200_captures(self, fake_http):
        location = f"wayback:{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        self.cdx(fake_http, [_capture(_digest(), "9", code="404")])

        assert wayback_backend.verify_wayback(self.client(fake_http), location, WANT) == "mismatch"

    def test_verify_unknown_when_not_indexed(self, fake_http):
        self.cdx(fake_http, [])
        location = f"wayback:{BASE_URL}/web/9id_/https://host/manga/v1.cbz"

        assert wayback_backend.verify_wayback(self.client(fake_http), location, WANT) == "unknown"

    def test_verify_maps_transient_http_errors(self, fake_http):
        """A dropped connection is retry-safe: TransientError, not a report."""
        location = f"wayback:{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(f"{BASE_URL}/cdx/search/cdx", error=TransientError("connection reset"))

        with pytest.raises(TransientError, match="connection reset"):
            wayback_backend.verify_wayback(self.client(fake_http), location, WANT)


class TestWaybackFetch:
    def fetch(self, fake_http, location: str, dest: Path, *, client=None, http=None):
        client = client or WaybackClient(http=fake_http, lock_file="", timeout=0.1)
        http = http or fake_http
        wayback_backend.fetch_wayback(client, http, location, dest)

    def test_downloads_payload(self, fake_http, tmp_path):
        url = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(url, content=PAYLOAD)
        dest = tmp_path / "obj"

        self.fetch(fake_http, f"wayback:{url}", dest)

        assert dest.read_bytes() == PAYLOAD

    def test_maps_server_errors_to_transient(self, fake_http, tmp_path):
        url = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(url, status=503, text="busy")

        with pytest.raises(TransientError):
            self.fetch(fake_http, f"wayback:{url}", tmp_path / "obj")

    def test_maps_client_errors_to_archive_error(self, fake_http, tmp_path):
        url = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(url, status=404, text="gone")

        with pytest.raises(ArchiveError):
            self.fetch(fake_http, f"wayback:{url}", tmp_path / "obj")

    def test_passes_resume_to_the_download(self, fake_http, tmp_path):
        url = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(url, content=PAYLOAD)
        seen: list[dict] = []
        real_download = fake_http.download

        def spy_download(url_arg, dest, *, resume=False, progress=None):
            seen.append({"url": url_arg, "resume": resume, "progress": progress})
            return real_download(url_arg, dest, resume=resume, progress=progress)

        fake_http.download = spy_download

        self.fetch(fake_http, f"wayback:{url}", tmp_path / "obj")

        assert seen[0]["url"] == url
        assert seen[0]["resume"] is True
        assert seen[0]["progress"] is None


class TestWaybackFetchRewriting:
    def test_fetch_rewrites_canonical_location_to_mirror_host(self, fake_http, tmp_path):
        canonical = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        mirrored = "https://mirror.example/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(mirrored, content=PAYLOAD)
        client = WaybackClient(http=fake_http, lock_file="", host="mirror.example")

        wayback_backend.fetch_wayback(client, fake_http, f"wayback:{canonical}", tmp_path / "obj")

        assert fake_http.requests[-1]["url"] == mirrored
        assert (tmp_path / "obj").read_bytes() == PAYLOAD

    def test_fetch_keeps_canonical_location_on_default_host(self, fake_http, tmp_path):
        url = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(url, content=PAYLOAD)
        client = WaybackClient(http=fake_http, lock_file="")

        wayback_backend.fetch_wayback(client, fake_http, f"wayback:{url}", tmp_path / "obj")

        assert fake_http.requests[-1]["url"] == url

    def test_download_transport_shares_the_client_worker_proxy(self, fake_http):
        """Capture downloads reach the archive the same way the client does —
        one client pair per call, never one per location."""
        client = WaybackClient(
            http=fake_http,
            lock_file="",
            worker_proxy="https://worker.example/?url=",
        )
        http = HttpClient(worker_proxy=client.worker_proxy)
        assert http.worker_proxy == "https://worker.example/?url="

        client = WaybackClient(http=fake_http, lock_file="", worker_proxy="")
        http = HttpClient(worker_proxy=client.worker_proxy)
        assert http.worker_proxy == ""

    def test_download_transport_has_no_authorization_headers(self, fake_http, patch_transport):
        """The download transport never carries SPN2 credentials."""
        client = WaybackClient(http=fake_http, lock_file="")
        http = HttpClient(worker_proxy=client.worker_proxy)
        seen: list[dict[str, str]] = []

        def handler(method: str, url: str, **kwargs: Any) -> Response:
            seen.append(kwargs["headers"])
            return FakeResponse(json={})

        patch_transport(http, handler)
        http.request("GET", "https://web.archive.org/save/status/user")

        assert all("Authorization" not in headers for headers in seen)
        assert client.host == DEFAULT_HOST
