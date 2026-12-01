"""query: selecting file records without doing anything to them.

query is the light wrapper over the records database: verify's path
resolution (tree, file, CAS path, id), location and capture-age filters,
and find()'s sort/limit/offset vocabulary. The verify-wayback re-check it
replaced is now query piped into verify through batch-run (docs/archive.org).
"""

import json

import pytest

from pkit import archive
from pkit.archive.cas import hash_file
from pkit.archive.cli import main
from pkit.archive.db import ArchiveDB
from pkit.archive.errors import InputError
from pkit.archive.remote import wayback_location
from pkit.lib.cli import EXIT_OK, EXIT_USAGE

OLD = "20200101000000"  # far older than any grace window
FRESH = "20991231235959"  # far newer: still inside the window


def location(timestamp: str, original: str = "https://files.example.com/manga/v1.cbz") -> str:
    return wayback_location(f"https://web.archive.org/web/{timestamp}id_/{original}")


def seeded(repo, db_path, *, locations: list[str]):
    """One ingested file record whose locations are exactly `locations`."""
    hashes = hash_file(repo / "manga" / "v1.cbz")
    archive.add(repo / "manga", db_path=db_path)
    with ArchiveDB(db_path) as db:
        db.register(f"sha256:{hashes.sha256}", locations)
    return hashes


class TestQuerySdk:
    def test_every_file_record_by_default(self, repo, db_path):
        hashes = seeded(repo, db_path, locations=["ia:item/v1.cbz"])

        records = archive.query(db_path=db_path)

        assert [record.id for record in records] == [f"sha256:{hashes.sha256}"]
        assert records[0].locations == ["ia:item/v1.cbz"]

    def test_path_resolves_like_verify(self, repo, db_path):
        hashes = seeded(repo, db_path, locations=[])

        by_tree = archive.query(repo / "manga", db_path=db_path)
        by_link = archive.query(repo / "manga" / "v1.cbz", db_path=db_path)
        by_id = archive.query(f"sha256:{hashes.sha256}", db_path=db_path)

        assert by_tree == by_link == by_id
        assert by_tree[0].id == f"sha256:{hashes.sha256}"

    def test_tree_dedupes_one_id_per_content(self, repo, db_path):
        seeded(repo, db_path, locations=[])
        twin = repo / "manga" / "twin.cbz"
        twin.symlink_to("v1.cbz")

        records = archive.query(repo / "manga", db_path=db_path)

        assert len(records) == 1

    def test_unresolvable_path_is_input_error(self, repo, db_path, tmp_path):
        seeded(repo, db_path, locations=[])
        with pytest.raises(InputError, match="cannot resolve a content hash"):
            archive.query(tmp_path / "plain.txt", db_path=db_path)

    def test_location_prefix_filter(self, repo, db_path):
        seeded(repo, db_path, locations=["ia:item/v1.cbz", location(OLD)])

        assert archive.query(location="ia:", db_path=db_path)
        assert not archive.query(location="s3:", db_path=db_path)
        assert len(archive.query(location="wayback:", db_path=db_path)) == 1

    def test_days_keeps_only_old_captures(self, repo, db_path):
        seeded(repo, db_path, locations=[location(FRESH), location(OLD), "ia:item/v1.cbz"])

        records = archive.query(days=32, db_path=db_path)

        assert len(records) == 1
        assert location(OLD) in records[0].locations

    def test_days_widens_the_window(self, repo, db_path):
        seeded(repo, db_path, locations=[location(OLD)])

        assert archive.query(days=10000, db_path=db_path) == ()
        assert len(archive.query(days=2000, db_path=db_path)) == 1

    def test_malformed_wayback_location_is_skipped(self, repo, db_path):
        seeded(repo, db_path, locations=["wayback:not-a-capture", location(OLD)])

        records = archive.query(days=32, db_path=db_path)

        assert len(records) == 1  # the good capture kept the record

    def test_only_a_malformed_capture_is_no_match(self, repo, db_path):
        seeded(repo, db_path, locations=["wayback:not-a-capture"])

        assert archive.query(days=32, db_path=db_path) == ()

    def test_days_with_a_non_wayback_location_matches_nothing(self, repo, db_path):
        seeded(repo, db_path, locations=["ia:item/v1.cbz"])

        assert archive.query(location="ia:", days=32, db_path=db_path) == ()

    def test_path_and_filters_compose(self, repo, db_path, tmp_path):
        seeded(repo, db_path, locations=[location(OLD)])
        # a matching record outside the tree's links is excluded by the path
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "w2.cbz").write_bytes(b"second")
        archive.add(elsewhere, db_path=db_path)
        with ArchiveDB(db_path) as db:
            db.register(f"sha256:{hash_file(elsewhere / 'w2.cbz').sha256}", [location(OLD)])

        records = archive.query(repo / "manga", location="wayback:", days=32, db_path=db_path)

        assert len(records) == 1
        assert len(archive.query(location="wayback:", days=32, db_path=db_path)) == 2

    def test_sort_limit_offset_borrow_find(self, repo, db_path):
        seeded(repo, db_path, locations=[])
        later = repo / "manga" / "later.cbz"
        later.write_bytes(b"later")  # smaller than the fixture's b"pandora"
        archive.add(repo / "manga", db_path=db_path)

        big = archive.query(sort="-size", db_path=db_path)
        small = archive.query(sort="size", db_path=db_path)
        assert [r.id for r in big] == list(reversed([r.id for r in small]))
        assert big[0].size == 7

        assert len(archive.query(limit=1, sort="-size", db_path=db_path)) == 1
        assert archive.query(limit=1, offset=1, sort="-size", db_path=db_path) == (small[0],)
        with pytest.raises(ValueError, match="unknown sort"):
            archive.query(sort="bogus", db_path=db_path)


class TestQueryCli:
    def test_plain_prints_one_id_per_line(self, run_cli, repo, db_path):
        hashes = seeded(repo, db_path, locations=["ia:item/v1.cbz"])

        code, out, err = run_cli(main, ["query"])

        assert code == EXIT_OK, err
        assert out.splitlines() == [f"sha256:{hashes.sha256}"]

    def test_path_argument_resolves_a_tree(self, run_cli, repo, db_path):
        hashes = seeded(repo, db_path, locations=[])

        code, out, err = run_cli(main, ["query", str(repo / "manga")])

        assert code == EXIT_OK, err
        assert out.splitlines() == [f"sha256:{hashes.sha256}"]

    def test_empty_result_is_silent_success(self, run_cli, repo, db_path):
        seeded(repo, db_path, locations=[location(FRESH)])

        code, out, err = run_cli(main, ["query", "--days", "32"])

        assert code == EXIT_OK, err
        assert out == ""

    def test_json_prints_full_records(self, run_cli, repo, db_path):
        hashes = seeded(repo, db_path, locations=["ia:item/v1.cbz"])

        code, out, err = run_cli(main, ["query", "--json"])

        assert code == EXIT_OK, err
        records = json.loads(out)
        assert len(records) == 1
        assert records[0]["id"] == f"sha256:{hashes.sha256}"
        assert records[0]["locations"] == ["ia:item/v1.cbz"]

    def test_location_and_days_flags_reach_the_sdk(self, run_cli, repo, db_path):
        seeded(repo, db_path, locations=[location(OLD), "ia:item/v1.cbz"])

        code, out, err = run_cli(main, ["query", "--location", "ia:"])
        assert code == EXIT_OK, err
        assert len(out.splitlines()) == 1

        code, out, err = run_cli(main, ["query", "--days", "32"])
        assert code == EXIT_OK, err
        assert len(out.splitlines()) == 1

    def test_bad_sort_is_usage_error(self, run_cli, repo, db_path):
        seeded(repo, db_path, locations=[])

        code, out, err = run_cli(main, ["query", "--sort", "bogus"])

        assert code == EXIT_USAGE
        assert "unknown sort" in err
        assert out == ""

    def test_unresolvable_path_is_usage_error(self, run_cli, repo, db_path, tmp_path):
        seeded(repo, db_path, locations=[])

        code, out, err = run_cli(main, ["query", str(tmp_path / "plain.txt")])

        assert code == EXIT_USAGE
        assert "cannot resolve a content hash" in err
        assert out == ""
