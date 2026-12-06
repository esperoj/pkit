import base64
import hashlib
import json
from pathlib import Path

import pytest

from pkit.archive import rclone as archive_rclone
from pkit.archive import wayback as archive_wayback
from pkit.archive.cas import Entry, Hashes
from pkit.archive.errors import ArchiveError, InputError, TransientError
from pkit.archive.remote import RemoteFile
from pkit.lib import rclone as lib_rclone
from pkit.lib.shell import CommandNotFound, ShellError
from pkit.wayback.client import BASE_URL, CdxCapture, WaybackClient, WaybackError

PAYLOAD = b"pandora"
SHA1 = hashlib.sha1(PAYLOAD).hexdigest()
WANT = Hashes(sha256="c" * 64, sha1=SHA1)


def _row(hashes: dict, path: str = "v1.cbz") -> dict:
    return {"Path": path, "Name": path, "Size": len(PAYLOAD), "IsDir": False, "Hashes": hashes}


class TestRcloneBackend:
    def test_requires_colon_prefix(self):
        with pytest.raises(InputError, match="not an rclone remote"):
            archive_rclone.list_remote("local-path")

    def test_location_forms(self):
        assert archive_rclone.location_for("ia:x", "a/b") == "ia:x/a/b"
        assert archive_rclone.location_for("ia:x", "/abs") == "ia:x/abs"
        assert archive_rclone.location_for("ia:x/dir/", "a") == "ia:x/dir/a"
        assert archive_rclone.location_for("ia:x", "") == "ia:x"

    def test_list_parses_rows_and_hashes(self, rclone):
        rclone.rows = [
            _row(
                {"SHA-1": SHA1.upper(), "MD5": "B" * 32, "bogus": "x", "SHA-256": "c" * 64},
                "manga/v1.cbz",
            )
        ]

        files = archive_rclone.list_remote("ia:x")

        assert files == [
            RemoteFile(
                location="ia:x/manga/v1.cbz",
                hashes=(f"md5:{'b' * 32}", f"sha1:{SHA1}", f"sha256:{'c' * 64}"),
            )
        ]

    def test_list_uses_name_when_path_missing(self, rclone):
        rclone.rows = [{"Name": "loose.bin", "IsDir": False, "Hashes": {"MD5": "b" * 32}}]

        files = archive_rclone.list_remote("ia:x")

        assert files[0].location == "ia:x/loose.bin"

    def test_list_rejects_invalid_json(self, rclone):
        rclone.enqueue("not-json{")
        with pytest.raises(lib_rclone.RcloneError, match="invalid JSON"):
            archive_rclone.list_remote("ia:x")

    def test_verify_missing_when_rclone_reports_not_found(self, rclone):
        rclone.enqueue(ShellError("rclone: not found", returncode=3))
        assert archive_rclone.verify_location("ia:x/gone", WANT) == "missing"

    def test_verify_maps_other_shell_failures_to_rclone_error(self, rclone):
        rclone.enqueue(ShellError("rclone exited 1", returncode=1))
        with pytest.raises(lib_rclone.RcloneError):
            archive_rclone.verify_location("ia:x/f", WANT)

    def test_list_accepts_single_object_answer(self, rclone):
        rclone.enqueue(json.dumps({"Name": "single.bin", "IsDir": False, "Hashes": {}}))
        assert archive_rclone.list_remote("ia:x")[0].location == "ia:x/single.bin"

    def test_list_ignores_non_row_json(self, rclone):
        rclone.enqueue("42")
        assert archive_rclone.list_remote("ia:x") == []

    def test_put_uploads_by_copyto(self, rclone, tmp_path):
        source = tmp_path / "f"
        source.write_bytes(PAYLOAD)
        archive_rclone.put_file(source, "ia:x/dir/f")
        assert rclone.calls[0][1:] == ["copyto", "--copy-links", str(source), "ia:x/dir/f"]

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
        assert archive_rclone.verify_location("ia:x/v1.cbz", WANT) == status

    def test_error_mapping(self, rclone):
        rclone.enqueue(CommandNotFound("command not found: rclone"))
        with pytest.raises(CommandNotFound):
            archive_rclone.list_remote("ia:x")

        rclone.enqueue(ShellError("rclone exited 5: busy", returncode=5))
        with pytest.raises(TransientError):
            archive_rclone.list_remote("ia:x")

        rclone.enqueue(ShellError("rclone exited 1: bad", returncode=1))
        with pytest.raises(lib_rclone.RcloneError):
            archive_rclone.list_remote("ia:x")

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

        files = archive_rclone.copy_to_remote("ia:x", root, [entry])

        assert manifests == ["v1.cbz\n"]
        copy_call = next(call for call in rclone.calls if call[1] == "copy")
        assert "--files-from-raw" in copy_call
        assert copy_call[-2:] == [str(root), "ia:x"]
        assert files[0].location == "ia:x/v1.cbz"

    def test_copy_with_no_entries_transfers_nothing(self, rclone, tmp_path):
        assert archive_rclone.copy_to_remote("ia:x", tmp_path, []) == []
        assert not any(call[1] == "copy" for call in rclone.calls)

    def test_fetch_runs_copyto(self, rclone, tmp_path):
        archive_rclone.fetch_location("ia:x/v1.cbz", tmp_path / "dest")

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


class TestWaybackBackend:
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

        files = archive_wayback.list_wayback(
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

        assert (
            archive_wayback.list_wayback(
                "manga", base_url="https://host", client=self.client(fake_http)
            )
            == []
        )

    def test_requires_base_url_to_build_urls(self):
        with pytest.raises(InputError, match="wayback_url"):
            archive_wayback.url_for("manga", "", "v1.cbz")

    def test_copy_stages_and_saves(self, fake_http, disable_sleep, monkeypatch, tmp_path):
        staged: list[str] = []
        monkeypatch.setattr(archive_rclone, "put_file", lambda src, dest: staged.append(dest))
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
            archive_wayback.copy_wayback(
                "manga",
                [entry],
                base_url="https://host",
                client=self.client(fake_http),
            )
        )

        assert staged == ["pkit-archive:manga/v1.cbz"]
        assert out[0].location == f"wayback:{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        assert out[0].hashes == WANT.identifiers

    def test_copy_maps_rate_limit_to_transient(
        self, fake_http, disable_sleep, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(archive_rclone, "put_file", lambda src, dest: None)
        entry = Entry(path=tmp_path / "v1.cbz", relpath="v1.cbz", size=7, hashes=WANT)
        fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
        fake_http.on(f"{BASE_URL}/save", status=429, text="rate limit")

        with pytest.raises(TransientError, match="429"):
            list(
                archive_wayback.copy_wayback(
                    "manga",
                    [entry],
                    base_url="https://host",
                    client=self.client(fake_http),
                )
            )

    def test_list_maps_rate_limit_and_5xx_to_transient(self, fake_http):
        fake_http.on(f"{BASE_URL}/cdx/search/cdx", status=429, text="slow down")
        with pytest.raises(TransientError, match="429"):
            archive_wayback.list_wayback(
                "manga", base_url="https://host", client=self.client(fake_http)
            )

        fake_http.on(f"{BASE_URL}/cdx/search/cdx", status=500, text="boom")
        with pytest.raises(TransientError, match="500"):
            archive_wayback.list_wayback(
                "manga", base_url="https://host", client=self.client(fake_http)
            )

    def test_list_keeps_oldest_when_a_newer_capture_came_first(self, fake_http):
        self.cdx(
            fake_http,
            [
                _capture(_digest(), "20260303000000"),
                _capture(_digest(), "20260101000000"),
                _capture(_digest(), "20260202000000"),
            ],
        )

        files = archive_wayback.list_wayback(
            "manga", base_url="https://host", client=self.client(fake_http)
        )

        assert "20260101000000" in files[0].location

    def test_copy_maps_4xx_to_wayback_error(
        self, fake_http, disable_sleep, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(archive_rclone, "put_file", lambda src, dest: None)
        entry = Entry(path=tmp_path / "v1.cbz", relpath="v1.cbz", size=7, hashes=WANT)
        fake_http.on(f"{BASE_URL}/save/status/user", json={"available": 1})
        fake_http.on(f"{BASE_URL}/save", status=400, text="bad request")

        with pytest.raises(WaybackError, match="400"):
            list(
                archive_wayback.copy_wayback(
                    "manga",
                    [entry],
                    base_url="https://host",
                    client=self.client(fake_http),
                )
            )

    def test_verify_ok_and_mismatch(self, fake_http):
        location = f"wayback:{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        client = self.client(fake_http)

        self.cdx(fake_http, [_capture(_digest(), "9")])
        assert archive_wayback.verify_wayback(location, WANT, client=client) == "ok"

        self.cdx(fake_http, [_capture(hashlib.sha1(b"other").digest(), "9")])
        assert archive_wayback.verify_wayback(location, WANT, client=client) == "mismatch"

    def test_verify_ignores_non_200_captures(self, fake_http):
        location = f"wayback:{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        self.cdx(fake_http, [_capture(_digest(), "9", code="404")])

        assert (
            archive_wayback.verify_wayback(location, WANT, client=self.client(fake_http))
            == "mismatch"
        )

    def test_verify_unknown_when_not_indexed(self, fake_http):
        self.cdx(fake_http, [])
        location = f"wayback:{BASE_URL}/web/9id_/https://host/manga/v1.cbz"

        assert (
            archive_wayback.verify_wayback(location, WANT, client=self.client(fake_http))
            == "unknown"
        )

    def test_fetch_downloads_payload(self, fake_http, tmp_path):
        url = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(url, content=PAYLOAD)
        dest = tmp_path / "obj"

        archive_wayback.fetch_wayback(
            f"wayback:{url}", dest, client=self.client(fake_http), http=fake_http
        )

        assert dest.read_bytes() == PAYLOAD

    def test_fetch_maps_server_errors_to_transient(self, fake_http, tmp_path):
        url = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(url, status=503, text="busy")

        with pytest.raises(TransientError):
            archive_wayback.fetch_wayback(
                f"wayback:{url}", tmp_path / "obj", client=self.client(fake_http), http=fake_http
            )

    def test_fetch_maps_client_errors_to_archive_error(self, fake_http, tmp_path):
        url = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(url, status=404, text="gone")

        with pytest.raises(ArchiveError):
            archive_wayback.fetch_wayback(
                f"wayback:{url}", tmp_path / "obj", client=self.client(fake_http), http=fake_http
            )

    def test_fetch_forwards_progress_and_resume_to_download(self, fake_http, tmp_path):
        url = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(url, content=PAYLOAD)
        seen: list[dict] = []
        real_download = fake_http.download

        def spy_download(url_arg, dest, *, resume=False, progress=None):
            seen.append({"url": url_arg, "resume": resume, "progress": progress})
            return real_download(url_arg, dest)

        fake_http.download = spy_download

        archive_wayback.fetch_wayback(
            f"wayback:{url}",
            tmp_path / "obj",
            client=self.client(fake_http),
            http=fake_http,
            progress=False,
        )

        assert seen == [{"url": url, "resume": True, "progress": False}]

    def test_fetch_rewrites_canonical_location_to_mirror_host(self, fake_http, tmp_path):
        canonical = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        mirrored = "https://mirror.example/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(mirrored, content=PAYLOAD)
        client = WaybackClient(http=fake_http, lock_file="", host="mirror.example")

        archive_wayback.fetch_wayback(
            f"wayback:{canonical}", tmp_path / "obj", client=client, http=fake_http
        )

        assert fake_http.requests[-1]["url"] == mirrored
        assert (tmp_path / "obj").read_bytes() == PAYLOAD

    def test_fetch_keeps_canonical_location_on_default_host(self, fake_http, tmp_path):
        url = f"{BASE_URL}/web/9id_/https://host/manga/v1.cbz"
        fake_http.on(url, content=PAYLOAD)

        archive_wayback.fetch_wayback(
            f"wayback:{url}", tmp_path / "obj", client=self.client(fake_http), http=fake_http
        )

        assert fake_http.requests[-1]["url"] == url
