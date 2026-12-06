"""find: selecting manifest entries without doing anything to them.

find is the light wrapper over the repo-local manifest: verify's path
resolution (tree, file, CAS path, id), location and capture-age filters,
and in-memory sort/limit/offset. The verify-wayback re-check it replaced
is now find piped into verify through the system batch engine
(docs/archive.org).
"""

import json

import pytest

from pkit import archive
from pkit.archive.cas import hash_file
from pkit.archive.cli import main
from pkit.archive.manifest import flush, load, register
from pkit.archive.remote import wayback_location
from pkit.lib.cli import EXIT_OK, EXIT_USAGE

OLD = "20200101000000"  # far older than any grace window
FRESH = "20991231235959"  # far newer: still inside the window


def location(timestamp: str, original: str = "https://files.example.com/manga/v1.cbz") -> str:
    return wayback_location(f"https://web.archive.org/web/{timestamp}id_/{original}")


def seeded(repo, *, locations: list[str]):
    """One ingested record whose locations are exactly `locations`."""
    hashes = hash_file(repo / "manga" / "v1.cbz")
    archive.add(repo / "manga")
    mpath = repo / ".pkit" / "manifest.json"
    entries = load(mpath)
    register(entries, hashes.sha256, locations)
    flush(mpath, entries)
    return hashes


class TestFindSdk:
    def test_every_record_by_default(self, repo, monkeypatch):
        monkeypatch.chdir(repo)
        hashes = seeded(repo, locations=["ia:item/v1.cbz"])

        records = archive.find()

        assert [record.record_id for record in records] == [f"sha256:{hashes.sha256}"]
        assert list(records[0].locations) == ["ia:item/v1.cbz"]

    def test_path_resolves_like_verify(self, repo, monkeypatch):
        monkeypatch.chdir(repo)  # a bare id resolves its repo from cwd
        hashes = seeded(repo, locations=[])

        by_tree = archive.find(repo / "manga")
        by_link = archive.find(repo / "manga" / "v1.cbz")
        by_id = archive.find(f"sha256:{hashes.sha256}")

        assert by_tree == by_link == by_id
        assert by_tree[0].record_id == f"sha256:{hashes.sha256}"

    def test_tree_dedupes_one_id_per_content(self, repo):
        seeded(repo, locations=[])
        twin = repo / "manga" / "twin.cbz"
        twin.symlink_to("v1.cbz")

        assert len(archive.find(repo / "manga")) == 1

    def test_unresolvable_path_is_input_error(self, repo, tmp_path):
        seeded(repo, locations=[])
        with pytest.raises(ValueError, match="cannot resolve a content hash"):
            archive.find(tmp_path / "plain.txt")

    def test_location_prefix_filter(self, repo):
        seeded(repo, locations=["ia:item/v1.cbz", location(OLD)])

        assert archive.find(repo / "manga", location="ia:")
        assert not archive.find(repo / "manga", location="s3:")
        assert len(archive.find(repo / "manga", location="wayback:")) == 1

    def test_days_keeps_only_old_captures(self, repo):
        seeded(repo, locations=[location(FRESH), location(OLD), "ia:item/v1.cbz"])

        records = archive.find(repo / "manga", days=32)

        assert len(records) == 1
        assert location(OLD) in records[0].locations

    def test_days_widens_the_window(self, repo):
        seeded(repo, locations=[location(OLD)])

        assert archive.find(repo / "manga", days=10000) == ()
        assert len(archive.find(repo / "manga", days=2000)) == 1

    def test_malformed_wayback_location_is_skipped(self, repo):
        seeded(repo, locations=["wayback:not-a-capture", location(OLD)])

        records = archive.find(repo / "manga", days=32)

        assert len(records) == 1  # the good capture kept the record

    def test_only_a_malformed_capture_is_no_match(self, repo):
        seeded(repo, locations=["wayback:not-a-capture"])

        assert archive.find(repo / "manga", days=32) == ()

    def test_days_with_a_non_wayback_location_matches_nothing(self, repo):
        seeded(repo, locations=["ia:item/v1.cbz"])

        assert archive.find(repo / "manga", location="ia:", days=32) == ()

    def test_path_and_filters_compose(self, repo, tmp_path):
        hashes = seeded(repo, locations=[location(OLD)])
        # a matching record outside the tree's links is excluded by the path
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "w2.cbz").write_bytes(b"second")
        archive.add(elsewhere, cas_dir=tmp_path / "cas")
        mpath = tmp_path / "manifest.json"
        entries = load(mpath)  # the elsewhere add landed beside its CAS
        register(entries, hashes.sha256, [location(OLD)])  # the repo record, too
        register(entries, hash_file(elsewhere / "w2.cbz").sha256, [location(OLD)])
        flush(mpath, entries)

        records = archive.find(repo / "manga", location="wayback:", days=32)

        assert len(records) == 1
        assert len(archive.find(location="wayback:", days=32, manifest_path=mpath)) == 2

    def test_sort_limit_offset_over_the_manifest(self, repo):
        seeded(repo, locations=[])
        later = repo / "manga" / "later.cbz"
        later.write_bytes(b"later")  # smaller than the fixture's b"pandora"
        archive.add(repo / "manga")

        big = archive.find(repo / "manga", sort="-size")
        small = archive.find(repo / "manga", sort="size")
        assert [r.record_id for r in big] == list(reversed([r.record_id for r in small]))
        assert big[0].size == 7

        by_id = archive.find(repo / "manga", sort="id")
        assert [r.sha256 for r in by_id] == sorted(r.sha256 for r in by_id)
        assert archive.find(repo / "manga", sort="-id") == tuple(reversed(by_id))

        assert len(archive.find(repo / "manga", limit=1, sort="-size")) == 1
        assert archive.find(repo / "manga", limit=1, offset=1, sort="-size") == (small[0],)
        with pytest.raises(ValueError, match="unknown sort"):
            archive.find(repo / "manga", sort="bogus")


class TestFindCli:
    def test_plain_prints_one_id_per_line(self, run_cli, repo, monkeypatch):
        monkeypatch.chdir(repo)
        hashes = seeded(repo, locations=["ia:item/v1.cbz"])

        code, out, err = run_cli(main, ["find"])

        assert code == EXIT_OK, err
        assert out.splitlines() == [f"sha256:{hashes.sha256}"]

    def test_path_argument_resolves_a_tree(self, run_cli, repo):
        hashes = seeded(repo, locations=[])

        code, out, err = run_cli(main, ["find", str(repo / "manga")])

        assert code == EXIT_OK, err
        assert out.splitlines() == [f"sha256:{hashes.sha256}"]

    def test_empty_result_is_silent_success(self, run_cli, repo):
        seeded(repo, locations=[location(FRESH)])

        code, out, err = run_cli(main, ["find", str(repo / "manga"), "--days", "32"])

        assert code == EXIT_OK, err
        assert out == ""

    def test_json_prints_full_records(self, run_cli, repo, monkeypatch):
        monkeypatch.chdir(repo)
        hashes = seeded(repo, locations=["ia:item/v1.cbz"])

        code, out, err = run_cli(main, ["find", "--json"])

        assert code == EXIT_OK, err
        records = json.loads(out)
        assert len(records) == 1
        assert records[0]["sha256"] == hashes.sha256
        assert records[0]["locations"] == ["ia:item/v1.cbz"]

    def test_location_and_days_flags_reach_the_sdk(self, run_cli, repo):
        seeded(repo, locations=[location(OLD), "ia:item/v1.cbz"])

        code, out, err = run_cli(main, ["find", str(repo / "manga"), "--location", "ia:"])
        assert code == EXIT_OK, err
        assert len(out.splitlines()) == 1

        code, out, err = run_cli(main, ["find", str(repo / "manga"), "--days", "32"])
        assert code == EXIT_OK, err
        assert len(out.splitlines()) == 1

    def test_bad_sort_is_usage_error(self, run_cli, repo):
        seeded(repo, locations=[])

        code, out, err = run_cli(main, ["find", str(repo / "manga"), "--sort", "bogus"])

        assert code == EXIT_USAGE
        assert "unknown sort" in err
        assert out == ""

    def test_unresolvable_path_is_usage_error(self, run_cli, repo, tmp_path):
        seeded(repo, locations=[])

        code, out, err = run_cli(main, ["find", str(tmp_path / "plain.txt")])

        assert code == EXIT_USAGE
        assert "cannot resolve a content hash" in err
        assert out == ""
