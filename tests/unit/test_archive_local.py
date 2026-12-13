import json
import os

import pytest

from pkit import archive
from pkit.archive.cas import cas_path, hash_file
from pkit.archive.errors import ArchiveError
from pkit.archive.manifest import ManifestEntry, flush
from pkit.archive.manifest import load as load_manifest

PAYLOAD = b"pandora"


def manifest_entry(repo, sha256: str):
    entries = load_manifest(repo / ".pkit" / "manifest.json")
    return entries[sha256]


def test_add_moves_content_links_and_registers(repo):
    tree = repo / "manga"
    item = tree / "v1.cbz"
    hashes = hash_file(item)

    result = archive.add(tree)

    obj = cas_path(repo / ".git" / "pkit-archive", hashes.sha256)
    assert result.added == 1
    assert obj.read_bytes() == PAYLOAD
    assert obj.stat().st_mode & 0o777 == 0o444
    assert item.is_symlink()
    assert not os.path.isabs(os.readlink(item))
    entry = manifest_entry(repo, hashes.sha256)
    assert entry.size == 7
    assert entry.sha256 == hashes.sha256
    assert entry.sha1 == hashes.sha1
    assert entry.md5 == hashes.md5
    assert entry.locations == ()


def test_manifest_schema_is_flat_and_keyed_by_sha256(repo):
    tree = repo / "manga"
    archive.add(tree)
    hashes = hash_file(tree / "v1.cbz")

    raw = json.loads((repo / ".pkit" / "manifest.json").read_text())

    assert list(raw) == [hashes.sha256]
    assert raw[hashes.sha256] == {
        "size": 7,
        "sha1": hashes.sha1,
        "md5": hashes.md5,
        "locations": [],
    }


def test_add_is_idempotent_and_dedupes(repo):
    tree = repo / "manga"
    archive.add(tree)
    (tree / "copy.cbz").write_bytes(PAYLOAD)

    result = archive.add(tree)

    assert result.added == 1
    assert archive.add(tree).added == 0
    cas = repo / ".git" / "pkit-archive"
    objects = [item for item in cas.rglob("*") if item.is_file() and item.name != ".lock"]
    assert objects == [cas_path(cas, hash_file(tree / "v1.cbz").sha256)]


def test_add_skips_rehash_of_registered_symlinks(repo, monkeypatch):
    tree = repo / "manga"
    archive.add(tree)
    calls: list[str] = []
    real_hash_file = hash_file

    def traced_hash_file(path):
        calls.append(str(path))
        return real_hash_file(path)

    monkeypatch.setattr("pkit.archive.hash_file", traced_hash_file)

    result = archive.add(tree)

    assert result == archive.AddResult(added=0, relinked=0, skipped=0)
    assert calls == []  # a fully recorded object is never re-hashed


def test_add_skips_foreign_symlinks(repo):
    tree = repo / "manga"
    outside = repo / "outside.bin"
    outside.write_bytes(b"elsewhere")
    (tree / "foreign").symlink_to(outside)

    result = archive.add(tree)

    assert result.skipped == 1
    assert outside.read_bytes() == b"elsewhere"


def test_add_relinks_stale_targets(repo):
    tree = repo / "manga"
    archive.add(tree)
    item = tree / "v1.cbz"
    named = os.path.basename(os.readlink(item))
    item.unlink()
    item.symlink_to(f"/old/machine/cas/{named[:2]}/{named}")

    result = archive.add(tree)

    assert result.relinked == 1
    assert not os.path.isabs(os.readlink(item))
    assert item.read_bytes() == PAYLOAD


def test_add_reregisters_missing_entry(repo):
    tree = repo / "manga"
    hashes = hash_file(tree / "v1.cbz")
    archive.add(tree)
    with open(repo / ".pkit" / "manifest.json", "w") as fh:
        fh.write("{}")  # the entry vanished (hand-edited or lost)

    result = archive.add(tree)

    assert result == archive.AddResult(added=0, relinked=0, skipped=0)
    assert manifest_entry(repo, hashes.sha256).sha256 == hashes.sha256


def test_add_reregistration_keeps_recorded_locations(repo):
    """A partial entry (hashes lost, locations kept) is rebuilt in place —
    the remote locations survive re-registration."""
    tree = repo / "manga"
    hashes = hash_file(tree / "v1.cbz")
    archive.add(tree)
    mpath = repo / ".pkit" / "manifest.json"
    entries = load_manifest(mpath)
    entries[hashes.sha256] = ManifestEntry(sha256=hashes.sha256, locations=("ia:x/v1.cbz",))
    flush(mpath, entries)

    result = archive.add(tree)

    assert result == archive.AddResult(added=0, relinked=0, skipped=0)
    entry = manifest_entry(repo, hashes.sha256)
    assert entry.sha1 == hashes.sha1
    assert entry.md5 == hashes.md5
    assert entry.locations == ("ia:x/v1.cbz",)


def test_add_flushes_partial_batch_on_failure(repo, monkeypatch):
    """A file failing mid-batch still records everything ingested before it."""
    tree = repo / "manga"
    (tree / "v2.cbz").write_bytes(b"second")
    real_ingest = archive.ingest
    failed: list[str] = []

    def failing_ingest(source, cas_dir, hashes):
        if source.name == "v2.cbz" and not failed:
            failed.append(source.name)
            raise OSError("disk on fire")
        return real_ingest(source, cas_dir, hashes)

    monkeypatch.setattr(archive, "ingest", failing_ingest)

    with pytest.raises(OSError, match="disk on fire"):
        archive.add(tree)
    assert len(load_manifest(repo / ".pkit" / "manifest.json")) == 1  # v1 got recorded

    assert archive.add(tree).added == 1  # the retry completes the batch
    assert len(load_manifest(repo / ".pkit" / "manifest.json")) == 2


def test_find_accepts_explicit_cas_dir(repo, tmp_path, monkeypatch):
    """find() forwards cas_dir like every sibling SDK call: the whole
    manifest is readable from outside any repo."""
    archive.add(repo / "manga")
    monkeypatch.chdir(tmp_path.parent)  # outside every repo: no .git above

    with pytest.raises(ValueError, match="no .git directory above"):
        archive.find()
    assert len(archive.find(cas_dir=repo / ".git" / "pkit-archive")) == 1


def test_add_refuses_cas_directory(repo):
    with pytest.raises(ValueError, match="inside the CAS directory"):
        archive.add(repo / ".git" / "pkit-archive")


def test_add_refuses_pkit_directory(repo):
    with pytest.raises(ValueError, match="inside"):
        archive.add(repo / ".pkit")


def test_add_ignores_pkit_contents(repo):
    tree = repo / "manga"
    archive.add(tree)
    (repo / ".pkit" / "notes.txt").write_text("scratch")

    result = archive.add(repo)

    assert result.added == 0  # the manifest is never ingested as content


def test_fix_repoints_links(repo):
    tree = repo / "manga"
    archive.add(tree)
    item = tree / "v1.cbz"
    named = os.path.basename(os.readlink(item))
    item.unlink()
    item.symlink_to(f"/old/machine/cas/{named[:2]}/{named}")

    result = archive.fix(tree)

    assert result.relinked == 1
    assert not os.path.isabs(os.readlink(item))
    assert item.read_bytes() == PAYLOAD


def test_fix_reports_missing_and_repairs_permissions(repo):
    tree = repo / "manga"
    archive.add(tree)
    item = tree / "v1.cbz"
    named = os.path.basename(os.readlink(item))
    obj = cas_path(repo / ".git" / "pkit-archive", named)
    obj.chmod(0o644)
    (tree / "gone.cbz").symlink_to(f"../.git/pkit-archive/{'0' * 64}")

    result = archive.fix(tree)

    assert result.relinked == 0
    assert result.permissions == 1
    assert obj.stat().st_mode & 0o777 == 0o444
    assert result.missing == (str(tree / "gone.cbz"),)


def test_drop_refuses_without_remote(repo):
    tree = repo / "manga"
    archive.add(tree)

    with pytest.raises(ArchiveError, match="refusing to drop"):
        archive.drop(tree / "v1.cbz")


def test_forget_guards_present_objects(repo):
    tree = repo / "manga"
    archive.add(tree)
    item = tree / "v1.cbz"
    assert archive.forget(tree).kept == (str(item),)

    named = os.path.basename(os.readlink(item))
    cas_path(repo / ".git" / "pkit-archive", named).unlink()
    result = archive.forget(tree)
    assert result.forgotten == (f"sha256:{named}",)


def test_find_cas_requires_git_or_override(tmp_path):
    lonely = tmp_path / "lonely"
    lonely.mkdir()
    (lonely / "f").write_bytes(b"x")

    with pytest.raises(ValueError):
        archive.add(lonely)

    result = archive.add(lonely, cas_dir=tmp_path / "cas")
    assert result.added == 1
    # the manifest sits alongside the explicit CAS directory
    assert (tmp_path / "manifest.json").is_file()


def test_lock_file_lives_in_the_cas(repo):
    tree = repo / "manga"
    archive.add(tree)

    assert (repo / ".git" / "pkit-archive" / ".lock").is_file()
