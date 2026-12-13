"""The archive public remote API against an in-memory remote.

Everything except the remote itself is real: the manifest, the CAS, hashing.
"""

import fcntl
import os
import threading

import pytest

from pkit import archive
from pkit.archive.cas import cas_path, hash_file
from pkit.archive.errors import ArchiveError
from pkit.archive.manifest import load as load_manifest
from pkit.archive.manifest import register
from pkit.archive.remote import RemoteFile
from pkit.lib.errors import TransientError

PAYLOAD = b"pandora"
LOCATION = "ia:x/v1.cbz"


def _entry(repo, record_id):
    entries = load_manifest(repo / ".pkit" / "manifest.json")
    sha = record_id.removeprefix("sha256:")
    return entries[sha]


def _record_locations(repo, record_id, locations: list[str]) -> None:
    mpath = repo / ".pkit" / "manifest.json"
    entries = load_manifest(mpath)
    register(entries, record_id.removeprefix("sha256:"), locations)
    from pkit.archive.manifest import flush

    flush(mpath, entries)


def test_merge_locations_treats_unparsable_wayback_as_raw():
    from pkit.archive.remote import merge_locations

    junk = "wayback:not-a-capture-url"
    assert merge_locations([], [junk]) == [junk]
    assert merge_locations([junk], [junk]) == [junk]  # raw keys dedupe


def test_selects_never_matches_unparsable_wayback_location():
    from pkit.archive.remote import selects

    assert not selects("wayback:junk", "wayback:https://host", wayback_url="https://host")


class TestMatch:
    def test_registers_known_hash(self, repo, added, install_remote, monkeypatch):
        monkeypatch.chdir(repo)
        install_remote(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])

        result = archive.match("ia:x")

        assert result.matched == 1
        assert list(_entry(repo, added.record_id).locations) == [LOCATION]

    def test_matches_by_alternate_hash(self, repo, added, install_remote, monkeypatch):
        monkeypatch.chdir(repo)
        install_remote(files=[RemoteFile(LOCATION, (f"md5:{added.md5}",))])

        assert archive.match("ia:x").matched == 1

    def test_counts_unknown_and_unhashed(self, repo, added, install_remote, monkeypatch):
        monkeypatch.chdir(repo)
        install_remote(
            files=[
                RemoteFile("ia:x/unknown", ("md5:" + "0" * 32,)),
                RemoteFile("ia:x/opaque", ()),
            ]
        )

        result = archive.match("ia:x")

        assert result == archive.MatchResult(matched=0, unknown=1, no_hash=1)
        assert _entry(repo, added.record_id).locations == ()

    def test_is_idempotent(self, repo, added, install_remote, monkeypatch):
        monkeypatch.chdir(repo)
        install_remote(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])

        archive.match("ia:x")
        archive.match("ia:x")

        assert list(_entry(repo, added.record_id).locations) == [LOCATION]


class TestCopy:
    def test_uploads_missing_content(self, repo, added, install_remote):
        remote = install_remote(remote="ia:x")

        result = archive.copy(repo / "manga", "ia:x")

        assert result.copied == 1
        assert result.present == 0
        assert result.locations == (LOCATION,)
        assert remote.uploads == ["v1.cbz"]
        assert remote.store[LOCATION] == PAYLOAD
        assert list(_entry(repo, added.record_id).locations) == [LOCATION]

    def test_skips_present_content(self, repo, added, install_remote):
        remote = install_remote(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])

        result = archive.copy(repo / "manga", "ia:x")

        assert result.copied == 0
        assert result.present == 1
        assert remote.uploads == []
        assert result.locations == ()


class TestVerify:
    def test_reports_local_and_remote(self, repo, added, install_remote):
        install_remote(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        _record_locations(repo, added.record_id, [LOCATION])

        (result,) = archive.verify(repo / "manga" / "v1.cbz")

        assert result.ok
        assert [(check.location, check.status) for check in result.checks] == [
            ("local", "ok"),
            (LOCATION, "ok"),
        ]

    def test_a_tree_reports_one_result_per_link(self, repo, added):
        (repo / "manga" / "v2.cbz").write_bytes(b"pandora2")
        archive.add(repo / "manga")

        results = archive.verify(repo / "manga")

        assert [result.record_id for result in results] == sorted(
            [added.record_id, hash_file(repo / "manga" / "v2.cbz").record_id]
        )
        assert all(result.ok for result in results)

    def test_local_mismatch_when_object_is_tampered(self, repo, added):
        obj = cas_path(repo / ".git" / "pkit-archive", added.sha256)
        obj.chmod(0o644)
        obj.write_bytes(b"tampered")

        (result,) = archive.verify(repo / "manga" / "v1.cbz")

        assert not result.ok
        assert result.checks[0] == archive.Check(location="local", status="mismatch")

    def test_local_missing_after_drop(self, repo, added):
        cas_path(repo / ".git" / "pkit-archive", added.sha256).unlink()

        (result,) = archive.verify(repo / "manga" / "v1.cbz")

        assert result.checks == (archive.Check(location="local", status="missing"),)

    def test_remote_only_and_local_only(self, repo, added, install_remote):
        install_remote(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        _record_locations(repo, added.record_id, [LOCATION])

        (remote_only,) = archive.verify(repo / "manga" / "v1.cbz", ["ia:x"])
        (local_only,) = archive.verify(repo / "manga" / "v1.cbz", ["local"])

        assert [check.location for check in remote_only.checks] == [LOCATION]
        assert [check.location for check in local_only.checks] == ["local"]

    def test_remote_mismatch(self, repo, added, install_remote):
        install_remote(files=[RemoteFile(LOCATION, ("sha1:" + "0" * 40,))])
        _record_locations(repo, added.record_id, [LOCATION])

        (result,) = archive.verify(repo / "manga" / "v1.cbz")

        assert result.checks[-1].status == "mismatch"
        assert not result.ok

    def test_works_from_bare_hash_id(self, repo, added, manifest_path):
        (result,) = archive.verify(
            added.record_id,
            ["local"],
            manifest_path=manifest_path,
            cas_dir=repo / ".git" / "pkit-archive",
        )

        assert result.record_id == added.record_id
        assert result.checks == (archive.Check(location="local", status="ok"),)

    def test_unknown_record_is_input_error(self, repo):
        with pytest.raises(ValueError, match="run add first"):
            archive.verify("sha256:" + "0" * 64)


class TestDrop:
    def test_deletes_local_copy_after_remote_proof(self, repo, added, install_remote, monkeypatch):
        monkeypatch.chdir(repo)
        remote = install_remote(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        archive.match("ia:x")

        (result,) = archive.drop(repo / "manga" / "v1.cbz")

        assert result == archive.DropResult(record_id=added.record_id, location=LOCATION)
        assert not cas_path(repo / ".git" / "pkit-archive", added.sha256).exists()
        assert (repo / "manga" / "v1.cbz").is_symlink()  # the name survives, dangling
        assert remote.verify_calls == [LOCATION]

    def test_a_tree_drops_every_link(self, repo, install_remote):
        (repo / "manga" / "v2.cbz").write_bytes(b"pandora2")
        archive.add(repo / "manga")
        install_remote(remote="ia:x")
        archive.copy(repo / "manga", "ia:x")

        results = archive.drop(repo / "manga")

        assert [result.location for result in results] == ["ia:x/v1.cbz", "ia:x/v2.cbz"]
        cas = repo / ".git" / "pkit-archive"
        assert not any(obj.is_file() for obj in cas.rglob("*") if obj.name != ".lock")

    def test_tries_locations_until_one_verifies(self, repo, added, install_remote):
        install_remote(
            files=[
                RemoteFile("ia:a/v1.cbz", ("sha1:" + "0" * 40,)),
                RemoteFile("ia:b/v1.cbz", (f"sha1:{added.sha1}",)),
            ]
        )
        _record_locations(repo, added.record_id, ["ia:a/v1.cbz", "ia:b/v1.cbz"])

        (result,) = archive.drop(repo / "manga" / "v1.cbz")

        assert result.location == "ia:b/v1.cbz"

    def test_refuses_when_nothing_verifies(self, repo, added, install_remote):
        install_remote(files=[RemoteFile(LOCATION, ("sha1:" + "0" * 40,))])
        _record_locations(repo, added.record_id, [LOCATION])

        with pytest.raises(ArchiveError, match="refusing to drop"):
            archive.drop(repo / "manga" / "v1.cbz")
        assert cas_path(repo / ".git" / "pkit-archive", added.sha256).exists()

    def test_reraises_transient_after_trying_all(self, repo, added, install_remote):
        remote = install_remote(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        remote.error = TransientError("queue is full")
        _record_locations(repo, added.record_id, [LOCATION])

        with pytest.raises(TransientError, match="queue is full"):
            archive.drop(repo / "manga" / "v1.cbz")
        assert cas_path(repo / ".git" / "pkit-archive", added.sha256).exists()

    def test_requires_local_copy(self, repo, added, install_remote, monkeypatch):
        monkeypatch.chdir(repo)
        install_remote(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        archive.match("ia:x")
        cas_path(repo / ".git" / "pkit-archive", added.sha256).unlink()

        with pytest.raises(ValueError, match="no local copy"):
            archive.drop(repo / "manga" / "v1.cbz")


class TestGet:
    def test_restores_verified_copy(self, repo, added, install_remote):
        install_remote(remote="ia:x")
        archive.copy(repo / "manga", "ia:x")
        obj = cas_path(repo / ".git" / "pkit-archive", added.sha256)
        obj.unlink()

        (result,) = archive.get(repo / "manga" / "v1.cbz")

        assert result == archive.GetResult(
            record_id=added.record_id, location=LOCATION, path=str(obj)
        )
        assert obj.read_bytes() == PAYLOAD
        assert obj.stat().st_mode & 0o777 == 0o444
        assert (repo / "manga" / "v1.cbz").read_bytes() == PAYLOAD
        # no .part is left behind by a completed restore (only the 0-byte
        # per-hash download lock may remain, so concurrent gets serialize)
        assert not list((repo / ".git" / "pkit-archive" / "tmp").glob("*.part"))

    def test_a_tree_restores_every_link(self, repo, install_remote):
        (repo / "manga" / "v2.cbz").write_bytes(b"pandora2")
        archive.add(repo / "manga")
        install_remote(remote="ia:x")
        archive.copy(repo / "manga", "ia:x")
        for item in (repo / "manga").iterdir():
            cas_path(repo / ".git" / "pkit-archive", os.path.basename(os.readlink(item))).unlink()

        results = archive.get(repo / "manga")

        assert [result.location for result in results] == ["ia:x/v1.cbz", "ia:x/v2.cbz"]
        assert (repo / "manga" / "v1.cbz").read_bytes() == PAYLOAD
        assert (repo / "manga" / "v2.cbz").read_bytes() == b"pandora2"

    def test_local_copy_short_circuits(self, repo, added, install_remote):
        remote = install_remote(remote="ia:x")

        (result,) = archive.get(repo / "manga" / "v1.cbz")

        assert result.location == "local"
        assert remote.uploads == []

    def test_rejects_corrupted_download(self, repo, added, install_remote):
        remote = install_remote(remote="ia:x")
        archive.copy(repo / "manga", "ia:x")
        obj = cas_path(repo / ".git" / "pkit-archive", added.sha256)
        obj.unlink()
        remote.store[LOCATION] = b"corrupted"

        with pytest.raises(ArchiveError, match="could be fetched and verified"):
            archive.get(repo / "manga" / "v1.cbz")
        assert not obj.exists()
        # the failed .part never reaches the CAS
        assert not list((repo / ".git" / "pkit-archive").rglob("*.part"))

    def test_prefers_the_requested_remote(self, repo, added, install_remote):
        install_remote(remote="ia:x")
        archive.copy(repo / "manga", "ia:x")
        _record_locations(repo, added.record_id, ["ia:other/v1.cbz", LOCATION])
        obj = cas_path(repo / ".git" / "pkit-archive", added.sha256)
        obj.unlink()

        (result,) = archive.get(repo / "manga" / "v1.cbz", "ia:x")

        assert result.location == LOCATION

    def test_no_remote_copy_fails(self, repo, added, install_remote):
        install_remote()
        cas_path(repo / ".git" / "pkit-archive", added.sha256).unlink()

        with pytest.raises(ArchiveError, match="could be fetched and verified"):
            archive.get(repo / "manga" / "v1.cbz")


class TestRemoveLocation:
    def test_removes_one_location(self, repo, added, install_remote, monkeypatch):
        monkeypatch.chdir(repo)
        install_remote(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        archive.match("ia:x")

        (entry,) = archive.remove_location(repo / "manga" / "v1.cbz", LOCATION)

        assert entry.locations == ()
        assert _entry(repo, added.record_id).locations == ()

    def test_a_tree_removes_one_location_per_link(self, repo, added, install_remote, monkeypatch):
        monkeypatch.chdir(repo)
        install_remote(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        archive.match("ia:x")

        entries = archive.remove_location(repo / "manga", LOCATION)

        assert [entry.record_id for entry in entries] == [added.record_id]
        assert _entry(repo, added.record_id).locations == ()


class TestVerifyConcurrency:
    def test_verify_reads_without_the_manifest_lock(self, repo, added, install_remote):
        """Sweeps run verify under GNU parallel: read-only commands never
        wait on a mutating flock — the manifest is read as plain JSON."""
        install_remote(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        _record_locations(repo, added.record_id, [LOCATION])
        lock = repo / ".git" / "pkit-archive" / ".lock"
        lock.open("a").close()

        held = threading.Event()
        release = threading.Event()

        def hold_lock():
            with lock.open("a") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                held.set()
                release.wait(timeout=5)
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

        keeper = threading.Thread(target=hold_lock, daemon=True)
        keeper.start()
        try:
            held.wait(timeout=5)
            (result,) = archive.verify(repo / "manga" / "v1.cbz")  # no lock needed
        finally:
            release.set()
            keeper.join(timeout=5)

        assert result.ok
        assert [(check.location, check.status) for check in result.checks] == [
            ("local", "ok"),
            (LOCATION, "ok"),
        ]

    def test_get_downloads_while_the_manifest_lock_is_held(
        self, repo, added, install_remote, monkeypatch
    ):
        """batch-run --jobs N: a get in flight never waits on another
        writer's .lock for its transfer — only the final flush does."""
        install_remote(remote="ia:x")
        archive.copy(repo / "manga", "ia:x")
        obj = cas_path(repo / ".git" / "pkit-archive", added.sha256)
        obj.unlink()
        lock = repo / ".git" / "pkit-archive" / ".lock"
        lock.open("a").close()

        held = threading.Event()
        downloaded = threading.Event()
        under_lock: list[bool] = []
        real_fetch = archive.rclone_backend.fetch_location

        def signalling_fetch(location, dest, *, timeout=None):
            out = real_fetch(location, dest, timeout=timeout)
            downloaded.set()  # the transfer finished, lock still held
            return out

        monkeypatch.setattr(archive.rclone_backend, "fetch_location", signalling_fetch)

        def hold_lock():
            with lock.open("a") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                held.set()
                under_lock.append(downloaded.wait(timeout=5))
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

        keeper = threading.Thread(target=hold_lock, daemon=True)
        keeper.start()
        try:
            held.wait(timeout=5)
            (result,) = archive.get(repo / "manga" / "v1.cbz")
        finally:
            keeper.join(timeout=5)

        assert under_lock == [True]  # the download ran while another writer held .lock
        assert result.location == LOCATION
        assert obj.read_bytes() == PAYLOAD

    def test_copy_keeps_locations_registered_by_concurrent_writers(
        self, repo, added, install_remote, monkeypatch
    ):
        """A writer landing mid-upload is not clobbered: registration
        re-reads the manifest under the lock before flushing."""
        monkeypatch.chdir(repo)
        install_remote(remote="ia:x")
        real_copy = archive.rclone_backend.copy_to_remote

        def copy_with_a_concurrent_writer(prefix, root, entries, *, timeout=None):
            landed = list(real_copy(prefix, root, entries, timeout=timeout))
            _record_locations(repo, added.record_id, ["s3:elsewhere/v1.cbz"])
            return iter(landed)

        monkeypatch.setattr(archive.rclone_backend, "copy_to_remote", copy_with_a_concurrent_writer)

        result = archive.copy(repo / "manga", "ia:x")

        assert result.locations == (LOCATION,)
        assert sorted(_entry(repo, added.record_id).locations) == [
            "ia:x/v1.cbz",
            "s3:elsewhere/v1.cbz",
        ]
