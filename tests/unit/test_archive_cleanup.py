"""cleanup: reclaiming the wayback stage after the safety window.

Wayback is unreliable for weeks after a capture, so files are staged on an
rclone remote and deleted once the window has passed. rclone owns the age
filtering; nothing younger is touched.
"""

import json

import pytest

from pkit import archive
from pkit.archive.cli import main
from pkit.lib import shell
from pkit.lib.cli import EXIT_OK, EXIT_TEMPFAIL, EXIT_USAGE


class TestCleanup:
    def test_cleanup_counts_and_deletes(self, rclone):
        rclone.rows = [{"Path": "a/v1.cbz"}, {"Path": "b/v2.cbz"}]

        result = archive.cleanup()

        assert result.eligible == 2
        assert rclone.calls[0] == [
            "rclone",
            "lsf",
            "--recursive",
            "--files-only",
            "--min-age=35d",
            "pkit-archive:",
        ]
        assert rclone.calls[1] == ["rclone", "delete", "--min-age=35d", "pkit-archive:"]

    def test_cleanup_dry_run_and_age(self, rclone):
        rclone.rows = []

        result = archive.cleanup(age="90d", dry_run=True)

        assert result.eligible == 0
        assert result.dry_run is True
        assert rclone.calls == [
            ["rclone", "lsf", "--recursive", "--files-only", "--min-age=90d", "pkit-archive:"],
            ["rclone", "delete", "--dry-run", "--min-age=90d", "pkit-archive:"],
        ]

    def test_cleanup_empty_stage_is_zero(self, rclone):
        assert archive.cleanup().eligible == 0
        assert rclone.calls[0][1] == "lsf"

    def test_cleanup_maps_transient(self, rclone):
        rclone.enqueue(shell.ShellError("rclone exited 5: busy", returncode=5))

        with pytest.raises(archive.TransientError, match="busy"):
            archive.cleanup()

    def test_cleanup_maps_missing_binary_to_input_error(self, rclone):
        rclone.enqueue(shell.CommandNotFound("command not found: rclone"))

        with pytest.raises(archive.InputError):
            archive.cleanup()


class TestCleanupCli:
    def test_plain_output(self, run_cli, rclone):
        rclone.rows = [{"Path": "a/v1.cbz"}, {"Path": "b/v2.cbz"}, {"Path": "c/v3.cbz"}]

        code, out, _err = run_cli(main, ["cleanup"])

        assert code == EXIT_OK
        assert out.strip() == "3 staged files older than 35d on pkit-archive — deleted"

    def test_dry_run_output(self, run_cli, rclone):
        rclone.rows = [{"Path": "a/v1.cbz"}]

        code, out, _err = run_cli(main, ["cleanup", "--dry-run", "--age", "90d"])

        assert code == EXIT_OK
        assert out.strip() == "1 staged files older than 90d on pkit-archive — would delete"

    def test_json_output(self, run_cli, rclone):
        rclone.rows = []

        code, out, err = run_cli(main, ["cleanup", "--json"])

        assert code == EXIT_OK, err
        assert json.loads(out) == {
            "remote": "pkit-archive:",
            "age": "35d",
            "eligible": 0,
            "dry_run": False,
        }

    def test_transient_maps_to_tempfail(self, run_cli, rclone):
        rclone.enqueue(shell.ShellError("rclone exited 5: busy", returncode=5))

        code, out, _err = run_cli(main, ["cleanup"])

        assert code == EXIT_TEMPFAIL
        assert out == ""

    def test_missing_binary_maps_to_usage(self, run_cli, rclone):
        rclone.enqueue(shell.CommandNotFound("command not found: rclone"))

        code, out, _err = run_cli(main, ["cleanup"])

        assert code == EXIT_USAGE
        assert out == ""
