import json
import os

import pytest

from pkit import archive
from pkit.archive.cas import Hashes, cas_path, hash_file
from pkit.archive.errors import ArchiveError, InputError
from pkit.archive.manifest import (
    Manifest,
    ManifestEntry,
    find_manifest,
    hashes_of,
    load_manifest,
    save_manifest,
)

PAYLOAD = b"pandora"


def test_add_moves_content_and_links(repo):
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

    mpath = find_manifest(repo)
    manifest = load_manifest(mpath)
    entry = manifest.get(hashes.record_id)
    assert entry is not None
    assert entry.size == 7
    assert entry.sha256 == hashes.sha256
    assert entry.sha1 == hashes.sha1
    assert entry.md5 == hashes.md5
    assert entry.locations == ()

    raw = json.loads(mpath.read_text(encoding="utf-8"))
    assert raw == {
        hashes.sha256: {
            "size": 7,
            "sha1": hashes.sha1,
            "md5": hashes.md5,
            "locations": [],
        }
    }


def test_hashes_of_rebuilds_hashes():
    sha256 = "a" * 64
    entry = ManifestEntry(sha256=sha256, size=3, sha1="b" * 40, md5="c" * 32)
    assert hashes_of(entry) == Hashes(sha256=sha256, sha1="b" * 40, md5="c" * 32)


def test_hash_index_maps_all_hash_fields(repo):
    tree = repo / "manga"
    archive.add(tree)
    hashes = hash_file(tree / "v1.cbz")

    manifest = load_manifest(find_manifest(repo))
    assert manifest.hash_index() == {
        f"sha256:{hashes.sha256}": hashes.record_id,
        f"sha1:{hashes.sha1}": hashes.record_id,
        f"md5:{hashes.md5}": hashes.record_id,
    }


def test_hash_index_skips_empty_hash_fields():
    manifest = Manifest({"a" * 64: ManifestEntry(sha256="a" * 64)})
    assert manifest.hash_index() == {f"sha256:{'a' * 64}": f"sha256:{'a' * 64}"}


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


def test_add_reregisters_missing_record(repo):
    tree = repo / "manga"
    hashes = hash_file(tree / "v1.cbz")
    archive.add(tree)
    mpath = find_manifest(repo)
    manifest = load_manifest(mpath)
    manifest.delete(hashes.record_id)
    save_manifest(mpath, manifest)

    result = archive.add(tree)

    assert result == archive.AddResult(added=0, relinked=0, skipped=0)
    assert load_manifest(mpath).get(hashes.record_id) is not None


def test_add_refuses_cas_and_pkit_directories(repo):
    with pytest.raises(InputError, match="inside the CAS directory"):
        archive.add(repo / ".git" / "pkit-archive")
    archive.add(repo / "manga")
    with pytest.raises(InputError, match=r"inside the \.pkit directory"):
        archive.add(repo / ".pkit")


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

    with pytest.raises(InputError):
        archive.add(lonely, manifest_path=tmp_path / "manifest.json")

    result = archive.add(
        lonely,
        manifest_path=tmp_path / "manifest.json",
        cas_dir=tmp_path / "cas",
    )
    assert result.added == 1
