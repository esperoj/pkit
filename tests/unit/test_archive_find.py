"""find: selecting file records without doing anything to them.

find is the light wrapper over the records database: verify's path
resolution (tree, file, CAS path, id), location and capture-age filters,
and db.find()'s sort/limit/offset vocabulary. The verify-wayback re-check it
replaced is now find piped into verify through the system batch engine
(docs/archive.org).
"""

import json

import pytest

from pkit import archive
from pkit.archive.cas import hash_file
from pkit.archive.cli import main
from pkit.archive.manifest import find_manifest, load_manifest, save_manifest
from pkit.archive.errors import InputError
from pkit.archive.remote import wayback_location
from pkit.lib.cli import EXIT_OK, EXIT_USAGE

OLD = "20200101000000"  # far older than any grace window
FRESH = "20991231235959"  # far newer: still inside the window


def location(timestamp: str, original: str = "https://files.example.com/manga/v1.cbz") -> str:
    return wayback_location(f"https://web.archive.org/web/{timestamp}id_/{original}")


def seeded(repo, monkeypatch, *, locations: list[str]):
    """One ingested file record whose locations are exactly `locations`."""
    monkeypatch.chdir(repo)
    hashes = hash_file(repo / "manga" / "v1.cbz")
    archive.add(repo / "manga")
    mpath = find_manifest(repo)
    manifest = load_manifest(mpath)
    manifest.register(hashes.record_id, locations)
    save_manifest(mpath, manifest)
    return hashes


class TestFindSdk:
    def test_every_file_record_by_default(self, repo, monkeypatch):
        hashes = seeded(repo, monkeypatch, locations=["ia:item/v1.cbz"])

        records = archive.find()

        assert [record.id for record in records] == [f"sha256:{hashes.sha256}"]
        assert records[0].locations == ["ia:item/v1.cbz"]

    def test_path_resolves_like_verify(self, repo, monkeypatch):
        hashes = seeded(repo, monkeypatch, locations=[])

        by_tree = archive.find(repo / "manga")
        by_link = archive.find(repo / "manga" / "v1.cbz")
        by_id = archive.find(f"sha256:{hashes.sha256}")

        assert by_tree == by_link == by_id
        assert by_tree[0].id == f"sha256:{hashes.sha256}"

    def test_tree_dedupes_one_id_per_content(self, repo, monkeypatch):
        seeded(repo, monkeypatch, locations=[])
        twin = repo / "manga" / "twin.cbz"
        twin.symlink_to("v1.cbz")

        records = archive.find(repo / "manga")

        assert len(records) == 1

    def test_unresolvable_path_is_input_error(self, repo, monkeypatch, tmp_path):
        seeded(repo, monkeypatch, locations=[])
        with pytest.raises(InputError, match="cannot resolve a content hash"):
            archive.find(tmp_path / "plain.txt")

    def test_location_prefix_filter(self, repo, monkeypatch):
        seeded(repo, monkeypatch, locations=["ia:item/v1.cbz", location(OLD)])

        assert archive.find(location="ia:")
        assert not archive.find(location="s3:")
        assert len(archive.find(location="wayback:")) == 1

    def test_days_keeps_only_old_captures(self, repo, monkeypatch):
        seeded(repo, monkeypatch, locations=[location(FRESH), location(OLD), "ia:item/v1.cbz"])

        records = archive.find(days=32)

        assert len(records) == 1
        assert location(OLD) in records[0].locations

    def test_days_widens_the_window(self, repo, monkeypatch):
        seeded(repo, monkeypatch, locations=[location(OLD)])

        assert archive.find(days=10000) == ()
        assert len(archive.find(days=2000)) == 1

    def test_malformed_wayback_location_is_skipped(self, repo, monkeypatch):
        seeded(repo, monkeypatch, locations=["wayback:not-a-capture", location(OLD)])

        records = archive.find(days=32)

        assert len(records) == 1  # the good capture kept the record

    def test_only_a_malformed_capture_is_no_match(self, repo, monkeypatch):
        seeded(repo, monkeypatch, locations=["wayback:not-a-capture"])

        assert archive.find(days=32) == ()

    def test_days_with_a_non_wayback_location_matches_nothing(self, repo, monkeypatch):
        seeded(repo, monkeypatch, locations=["ia:item/v1.cbz"])

        assert archive.find(location="ia:", days=32) == ()

    def test_path_and_filters_compose(self, repo, monkeypatch, tmp_path):
        seeded(repo, monkeypatch, locations=[location(OLD)])
        # a matching record outside the tree's links is excluded by the path
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "w2.cbz").write_bytes(b"second")
        archive.add(elsewhere, manifest_path=find_manifest(repo))
        mpath = find_manifest(repo)
        manifest = load_manifest(mpath)
        manifest.register(f"sha256:{hash_file(elsewhere / 'w2.cbz').sha256}", [location(OLD)])
        save_manifest(mpath, manifest)

        records = archive.find(repo / "manga", location="wayback:", days=32)

        assert len(records) == 1
        assert len(archive.find(location="wayback:", days=32)) == 2

    def test_sort_limit_offset_borrow_db_find(self, repo, monkeypatch):
        seeded(repo, monkeypatch, locations=[])
        later = repo / "manga" / "later.cbz"
        later.write_bytes(b"later")  # smaller than the fixture's b"pandora"
        archive.add(repo / "manga")

        big = archive.find(sort="-size")
        small = archive.find(sort="size")
        assert [r.id for r in big] == list(reversed([r.id for r in small]))
        assert big[0].size == 7

        assert len(archive.find(limit=1, sort="-size")) == 1
        assert archive.find(limit=1, offset=1, sort="-size") == (small[0],)
        with pytest.raises(ValueError, match="unknown sort"):
            archive.find(sort="bogus")


class TestFindCli:
    def test_plain_prints_one_id_per_line(self, run_cli, repo, monkeypatch):
        hashes = seeded(repo, monkeypatch, locations=["ia:item/v1.cbz"])

        code, out, err = run_cli(main, ["find"])

        assert code == EXIT_OK, err
        assert out.splitlines() == [f"sha256:{hashes.sha256}"]

    def test_path_argument_resolves_a_tree(self, run_cli, repo, monkeypatch):
        hashes = seeded(repo, monkeypatch, locations=[])

        code, out, err = run_cli(main, ["find", str(repo / "manga")])

        assert code == EXIT_OK, err
        assert out.splitlines() == [f"sha256:{hashes.sha256}"]

    def test_empty_result_is_silent_success(self, run_cli, repo, monkeypatch):
        seeded(repo, monkeypatch, locations=[location(FRESH)])

        code, out, err = run_cli(main, ["find", "--days", "32"])

        assert code == EXIT_OK, err
        assert out == ""

    def test_json_prints_full_records(self, run_cli, repo, monkeypatch):
        hashes = seeded(repo, monkeypatch, locations=["ia:item/v1.cbz"])

        code, out, err = run_cli(main, ["find", "--json"])

        assert code == EXIT_OK, err
        records = json.loads(out)
        assert len(records) == 1
        assert records[0]["id"] == f"sha256:{hashes.sha256}"
        assert records[0]["locations"] == ["ia:item/v1.cbz"]

    def test_location_and_days_flags_reach_the_sdk(self, run_cli, repo, monkeypatch):
        seeded(repo, monkeypatch, locations=[location(OLD), "ia:item/v1.cbz"])

        code, out, err = run_cli(main, ["find", "--location", "ia:"])
        assert code == EXIT_OK, err
        assert len(out.splitlines()) == 1

        code, out, err = run_cli(main, ["find", "--days", "32"])
        assert code == EXIT_OK, err
        assert len(out.splitlines()) == 1

    def test_bad_sort_is_usage_error(self, run_cli, repo, monkeypatch):
        seeded(repo, monkeypatch, locations=[])

        code, out, err = run_cli(main, ["find", "--sort", "bogus"])

        assert code == EXIT_USAGE
        assert "unknown sort" in err
        assert out == ""

    def test_unresolvable_path_is_usage_error(self, run_cli, repo, monkeypatch, tmp_path):
        seeded(repo, monkeypatch, locations=[])

        code, out, err = run_cli(main, ["find", str(tmp_path / "plain.txt")])

        assert code == EXIT_USAGE
        assert "cannot resolve a content hash" in err
        assert out == ""
