"""The archive public remote API against an in-memory backend.

Everything except the remote itself is real: sqlite records, the CAS, hashing.
"""

import os
import sqlite3
from dataclasses import replace

import pytest

from pkit import archive
from pkit.archive.cas import cas_path, hash_file
from pkit.archive.errors import ArchiveError, InputError, TransientError
from pkit.archive.rclone import RcloneBackend
from pkit.archive.remote import RemoteFile
from pkit.archive.wayback import WaybackBackend
from pkit.meta.db import MetaDB
from pkit.meta.models import File

PAYLOAD = b"pandora"
LOCATION = "ia:x/v1.cbz"


def _stored(db_path, record_id) -> File:
    with MetaDB(db_path) as meta:
        record = meta.get(record_id)
    assert isinstance(record, File)
    return record


def _record_locations(db_path, record_id, locations: list[str]) -> None:
    with MetaDB(db_path) as meta:
        meta.put(replace(_stored(db_path, record_id), locations=locations))


def test_merge_locations_treats_unparsable_wayback_as_raw():
    from pkit.archive.remote import merge_locations

    junk = "wayback:not-a-capture-url"
    assert merge_locations([], [junk]) == [junk]
    assert merge_locations([junk], [junk]) == [junk]  # raw keys dedupe


def test_selects_never_matches_unparsable_wayback_location():
    from pkit.archive.remote import selects

    assert not selects("wayback:junk", "wayback:https://host", wayback_url="https://host")


def test_backend_dispatches_wayback_locations(tmp_path, monkeypatch):
    """wayback: locations build a WaybackBackend; anything else an RcloneBackend."""
    config_file = tmp_path / "config.toml"
    config_file.write_text('[archive]\nwayback_url = "https://host"\n', encoding="utf-8")
    monkeypatch.setenv("PKIT_CONFIG", str(config_file))

    with archive._backend("wayback:manga") as backend:
        assert isinstance(backend, WaybackBackend)

    with archive._backend("ia:x") as backend:
        assert isinstance(backend, RcloneBackend)


class TestMatch:
    def test_registers_known_hash(self, repo, db_path, added, install_backend):
        install_backend(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])

        result = archive.match("ia:x", db_path=db_path)

        assert result.matched == 1
        assert _stored(db_path, added.record_id).locations == [LOCATION]

    def test_matches_by_alternate_hash(self, repo, db_path, added, install_backend):
        install_backend(files=[RemoteFile(LOCATION, (f"md5:{added.md5}",))])

        assert archive.match("ia:x", db_path=db_path).matched == 1

    def test_counts_unknown_and_unhashed(self, repo, db_path, added, install_backend):
        install_backend(
            files=[
                RemoteFile("ia:x/unknown", ("md5:" + "0" * 32,)),
                RemoteFile("ia:x/opaque", ()),
            ]
        )

        result = archive.match("ia:x", db_path=db_path)

        assert result == archive.MatchResult(matched=0, unknown=1, no_hash=1)
        assert _stored(db_path, added.record_id).locations == []

    def test_is_idempotent(self, repo, db_path, added, install_backend):
        install_backend(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])

        archive.match("ia:x", db_path=db_path)
        archive.match("ia:x", db_path=db_path)

        assert _stored(db_path, added.record_id).locations == [LOCATION]


class TestCopy:
    def test_uploads_missing_content(self, repo, db_path, added, install_backend):
        backend = install_backend(remote="ia:x")

        result = archive.copy(repo / "manga", "ia:x", db_path=db_path)

        assert result.copied == 1
        assert result.present == 0
        assert result.locations == (LOCATION,)
        assert backend.uploads == ["v1.cbz"]
        assert backend.store[LOCATION] == PAYLOAD
        assert _stored(db_path, added.record_id).locations == [LOCATION]

    def test_skips_present_content(self, repo, db_path, added, install_backend):
        backend = install_backend(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])

        result = archive.copy(repo / "manga", "ia:x", db_path=db_path)

        assert result.copied == 0
        assert result.present == 1
        assert backend.uploads == []
        assert result.locations == ()


class TestVerify:
    def test_reports_local_and_remote(self, repo, db_path, added, install_backend):
        install_backend(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        _record_locations(db_path, added.record_id, [LOCATION])

        (result,) = archive.verify(repo / "manga" / "v1.cbz", db_path=db_path)

        assert result.ok
        assert [(check.location, check.status) for check in result.checks] == [
            ("local", "ok"),
            (LOCATION, "ok"),
        ]

    def test_a_tree_reports_one_result_per_link(self, repo, db_path, added):
        (repo / "manga" / "v2.cbz").write_bytes(b"pandora2")
        archive.add(repo / "manga", db_path=db_path)

        results = archive.verify(repo / "manga", db_path=db_path)

        assert [result.record_id for result in results] == sorted(
            [added.record_id, hash_file(repo / "manga" / "v2.cbz").record_id]
        )
        assert all(result.ok for result in results)

    def test_local_mismatch_when_object_is_tampered(self, repo, db_path, added):
        obj = cas_path(repo / ".git" / "pkit-archive", added.sha256)
        obj.chmod(0o644)
        obj.write_bytes(b"tampered")

        (result,) = archive.verify(repo / "manga" / "v1.cbz", db_path=db_path)

        assert not result.ok
        assert result.checks[0] == archive.Check(location="local", status="mismatch")

    def test_local_missing_after_drop(self, repo, db_path, added):
        cas_path(repo / ".git" / "pkit-archive", added.sha256).unlink()

        (result,) = archive.verify(repo / "manga" / "v1.cbz", db_path=db_path)

        assert result.checks == (archive.Check(location="local", status="missing"),)

    def test_remote_only_and_local_only(self, repo, db_path, added, install_backend):
        install_backend(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        _record_locations(db_path, added.record_id, [LOCATION])

        (remote_only,) = archive.verify(repo / "manga" / "v1.cbz", ["ia:x"], db_path=db_path)
        (local_only,) = archive.verify(repo / "manga" / "v1.cbz", ["local"], db_path=db_path)

        assert [check.location for check in remote_only.checks] == [LOCATION]
        assert [check.location for check in local_only.checks] == ["local"]

    def test_remote_mismatch(self, repo, db_path, added, install_backend):
        install_backend(files=[RemoteFile(LOCATION, ("sha1:" + "0" * 40,))])
        _record_locations(db_path, added.record_id, [LOCATION])

        (result,) = archive.verify(repo / "manga" / "v1.cbz", db_path=db_path)

        assert result.checks[-1].status == "mismatch"
        assert not result.ok

    def test_works_from_bare_hash_id(self, repo, db_path, added):
        (result,) = archive.verify(
            added.record_id,
            ["local"],
            db_path=db_path,
            cas_dir=repo / ".git" / "pkit-archive",
        )

        assert result.record_id == added.record_id
        assert result.checks == (archive.Check(location="local", status="ok"),)

    def test_unknown_record_is_input_error(self, repo, db_path):
        with pytest.raises(InputError, match="run add first"):
            archive.verify("sha256:" + "0" * 64, db_path=db_path)


class TestDrop:
    def test_deletes_local_copy_after_remote_proof(self, repo, db_path, added, install_backend):
        backend = install_backend(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        archive.match("ia:x", db_path=db_path)

        (result,) = archive.drop(repo / "manga" / "v1.cbz", db_path=db_path)

        assert result == archive.DropResult(record_id=added.record_id, location=LOCATION)
        assert not cas_path(repo / ".git" / "pkit-archive", added.sha256).exists()
        assert (repo / "manga" / "v1.cbz").is_symlink()  # the name survives, dangling
        assert backend.verify_calls == [LOCATION]

    def test_a_tree_drops_every_link(self, repo, db_path, install_backend):
        (repo / "manga" / "v2.cbz").write_bytes(b"pandora2")
        archive.add(repo / "manga", db_path=db_path)
        install_backend(remote="ia:x")
        archive.copy(repo / "manga", "ia:x", db_path=db_path)

        results = archive.drop(repo / "manga", db_path=db_path)

        assert [result.location for result in results] == ["ia:x/v1.cbz", "ia:x/v2.cbz"]
        cas = repo / ".git" / "pkit-archive"
        assert not any(obj.is_file() for obj in cas.rglob("*"))

    def test_tries_locations_until_one_verifies(self, repo, db_path, added, install_backend):
        install_backend(
            files=[
                RemoteFile("ia:a/v1.cbz", ("sha1:" + "0" * 40,)),
                RemoteFile("ia:b/v1.cbz", (f"sha1:{added.sha1}",)),
            ]
        )
        _record_locations(db_path, added.record_id, ["ia:a/v1.cbz", "ia:b/v1.cbz"])

        (result,) = archive.drop(repo / "manga" / "v1.cbz", db_path=db_path)

        assert result.location == "ia:b/v1.cbz"

    def test_refuses_when_nothing_verifies(self, repo, db_path, added, install_backend):
        install_backend(files=[RemoteFile(LOCATION, ("sha1:" + "0" * 40,))])
        _record_locations(db_path, added.record_id, [LOCATION])

        with pytest.raises(ArchiveError, match="refusing to drop"):
            archive.drop(repo / "manga" / "v1.cbz", db_path=db_path)
        assert cas_path(repo / ".git" / "pkit-archive", added.sha256).exists()

    def test_reraises_transient_after_trying_all(self, repo, db_path, added, install_backend):
        backend = install_backend(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        backend.error = TransientError("queue is full")
        _record_locations(db_path, added.record_id, [LOCATION])

        with pytest.raises(TransientError, match="queue is full"):
            archive.drop(repo / "manga" / "v1.cbz", db_path=db_path)
        assert cas_path(repo / ".git" / "pkit-archive", added.sha256).exists()

    def test_requires_local_copy(self, repo, db_path, added, install_backend):
        install_backend(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        archive.match("ia:x", db_path=db_path)
        cas_path(repo / ".git" / "pkit-archive", added.sha256).unlink()

        with pytest.raises(InputError, match="no local copy"):
            archive.drop(repo / "manga" / "v1.cbz", db_path=db_path)


class TestGet:
    def test_restores_verified_copy(self, repo, db_path, added, install_backend):
        install_backend(remote="ia:x")
        archive.copy(repo / "manga", "ia:x", db_path=db_path)
        obj = cas_path(repo / ".git" / "pkit-archive", added.sha256)
        obj.unlink()

        (result,) = archive.get(repo / "manga" / "v1.cbz", db_path=db_path)

        assert result == archive.GetResult(
            record_id=added.record_id, location=LOCATION, path=str(obj)
        )
        assert obj.read_bytes() == PAYLOAD
        assert obj.stat().st_mode & 0o777 == 0o444
        assert (repo / "manga" / "v1.cbz").read_bytes() == PAYLOAD

    def test_a_tree_restores_every_link(self, repo, db_path, install_backend):
        (repo / "manga" / "v2.cbz").write_bytes(b"pandora2")
        archive.add(repo / "manga", db_path=db_path)
        install_backend(remote="ia:x")
        archive.copy(repo / "manga", "ia:x", db_path=db_path)
        for item in (repo / "manga").iterdir():
            cas_path(repo / ".git" / "pkit-archive", os.path.basename(os.readlink(item))).unlink()

        results = archive.get(repo / "manga", db_path=db_path)

        assert [result.location for result in results] == ["ia:x/v1.cbz", "ia:x/v2.cbz"]
        assert (repo / "manga" / "v1.cbz").read_bytes() == PAYLOAD
        assert (repo / "manga" / "v2.cbz").read_bytes() == b"pandora2"

    def test_local_copy_short_circuits(self, repo, db_path, added, install_backend):
        backend = install_backend(remote="ia:x")

        (result,) = archive.get(repo / "manga" / "v1.cbz", db_path=db_path)

        assert result.location == "local"
        assert backend.uploads == []

    def test_rejects_corrupted_download(self, repo, db_path, added, install_backend):
        backend = install_backend(remote="ia:x")
        archive.copy(repo / "manga", "ia:x", db_path=db_path)
        obj = cas_path(repo / ".git" / "pkit-archive", added.sha256)
        obj.unlink()
        backend.store[LOCATION] = b"corrupted"

        with pytest.raises(ArchiveError, match="could be fetched and verified"):
            archive.get(repo / "manga" / "v1.cbz", db_path=db_path)
        assert not obj.exists()

    def test_prefers_the_requested_remote(self, repo, db_path, added, install_backend):
        install_backend(remote="ia:x")
        archive.copy(repo / "manga", "ia:x", db_path=db_path)
        _record_locations(db_path, added.record_id, ["ia:other/v1.cbz", LOCATION])
        obj = cas_path(repo / ".git" / "pkit-archive", added.sha256)
        obj.unlink()

        (result,) = archive.get(repo / "manga" / "v1.cbz", "ia:x", db_path=db_path)

        assert result.location == LOCATION

    def test_no_remote_copy_fails(self, repo, db_path, added, install_backend):
        install_backend()
        cas_path(repo / ".git" / "pkit-archive", added.sha256).unlink()

        with pytest.raises(ArchiveError, match="could be fetched and verified"):
            archive.get(repo / "manga" / "v1.cbz", db_path=db_path)


class TestRemoveLocation:
    def test_removes_one_location(self, repo, db_path, added, install_backend):
        install_backend(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        archive.match("ia:x", db_path=db_path)

        (record,) = archive.remove_location(repo / "manga" / "v1.cbz", LOCATION, db_path=db_path)

        assert record.locations == []
        assert _stored(db_path, added.record_id).locations == []

    def test_a_tree_removes_one_location_per_link(self, repo, db_path, added, install_backend):
        install_backend(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        archive.match("ia:x", db_path=db_path)

        records = archive.remove_location(repo / "manga", LOCATION, db_path=db_path)

        assert [record.id for record in records] == [added.record_id]
        assert _stored(db_path, added.record_id).locations == []


class TestVerifyConcurrency:
    def test_verify_reads_while_write_transaction_open(self, repo, db_path, added, install_backend):
        """Sweeps run verify under `parallel`; connect must not take a write lock."""
        install_backend(files=[RemoteFile(LOCATION, (f"sha1:{added.sha1}",))])
        _record_locations(db_path, added.record_id, [LOCATION])

        writer = sqlite3.connect(str(db_path))
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO persons(id, slug, name) VALUES ('p9', 'p9', 'Busy')")

        try:
            (result,) = archive.verify(repo / "manga" / "v1.cbz", db_path=db_path)
        finally:
            writer.rollback()
            writer.close()

        assert result.ok
        assert [(check.location, check.status) for check in result.checks] == [
            ("local", "ok"),
            (LOCATION, "ok"),
        ]
