"""End-to-end: the shipped entry points as real processes.

The integration suite drives ~main()~ in-process (~run_cli~ + ~capsys~), so the
process boundary is the one seam it cannot see — and it is a contract like any
other: ~sys.argv~ as a real interpreter parses it, exit codes as a shell
collects them, stdout piped between processes, stdin read through a real pipe,
and the three documented entry points (BusyBox subcommand, ~pkit-<tool>~
module, ~python -m pkit.<tool>~) staying in lockstep. Everything under the
processes is real: sqlite, the CAS, the filesystem, GNU parallel, a local
HTTP server. Nothing is imported in-process here; that depth stays in
~tests/integration~.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from pkit.wayback.client import BASE_URL, DEFAULT_HOST

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
BASH = shutil.which("bash") or "/bin/bash"
needs_parallel = pytest.mark.skipif(
    shutil.which("parallel") is None, reason="GNU parallel not installed"
)
WB = f"/https://{DEFAULT_HOST}"  # request path the local server sees behind --url-prefix


def run_pkit(
    *args: str, input: str | None = None, cwd: str | Path | None = None
) -> subprocess.CompletedProcess[str]:
    """One `python -m pkit ...` as a real process; cwd defaults to the repo root."""
    return subprocess.run(
        [sys.executable, "-m", "pkit", *args],
        input=input,
        capture_output=True,
        text=True,
        cwd=str(cwd or REPO_ROOT),
        timeout=120,
        check=False,
    )


def route_success(server) -> None:
    server.route("GET", f"{WB}/save/status/user", json={"available": 1})
    server.route("POST", f"{WB}/save", json={"job_id": "job1"})
    server.route(
        "GET",
        f"{WB}/save/status/job1",
        json={"status": "success", "timestamp": "123", "original_url": "http://example.com"},
    )


def test_no_arguments_prints_usage_and_exits_2():
    proc = run_pkit()

    assert proc.returncode == 2
    assert proc.stdout.startswith("usage: pkit")
    assert "archive" in proc.stdout and "meta" in proc.stdout and "wayback" in proc.stdout


def test_unknown_command_is_a_usage_error():
    proc = run_pkit("nonesuch")

    assert proc.returncode == 2
    assert "unknown command 'nonesuch'" in proc.stderr
    assert proc.stdout == ""


def test_version_flag_answers_from_the_dispatcher():
    proc = run_pkit("--version")

    assert proc.returncode == 0
    assert proc.stdout.strip() == "pkit 0.0.1"


@pytest.mark.parametrize("tool", ["archive", "meta", "wayback"])
def test_every_tool_entry_point_answers_help_and_version(tool):
    version = run_pkit(tool, "--version")
    assert version.returncode == 0
    assert version.stdout.strip() == f"pkit {tool} 0.0.1"

    help_text = run_pkit(tool, "--help")
    assert help_text.returncode == 0
    assert f"usage: pkit {tool}" in help_text.stdout


def test_busybox_and_module_entry_points_stay_in_lockstep(repo, db_path):
    """`python -m pkit meta ...` and `python -m pkit.meta ...` are one CLI."""
    module = subprocess.run(
        [sys.executable, "-m", "pkit.meta", "find", "person"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        check=False,
    )
    busybox = run_pkit("meta", "find", "person")

    assert module.returncode == busybox.returncode == 0
    assert module.stdout == busybox.stdout == ""  # no persons yet, silent success


def test_archive_lifecycle_as_processes(repo, db_path):
    """add -> find -> verify, one process per step, exit codes as the shell
    sees them. The verify-by-id form runs with the user standing in the tree,
    so the CAS discovery (which walks up from the path, or the cwd for ids)
    resolves the tree's own .git."""
    tree = repo / "manga"
    item = tree / "v1.cbz"

    added = run_pkit("archive", "add", str(tree))
    assert added.returncode == 0, added.stderr
    assert "1 added" in added.stdout

    listed = run_pkit("archive", "find", str(tree), "--json")
    assert listed.returncode == 0, listed.stderr
    (record,) = json.loads(listed.stdout)
    record_id = record["id"]
    assert record_id.startswith("sha256:")

    for verified in (
        run_pkit("archive", "verify", str(item)),
        run_pkit("archive", "verify", record_id, cwd=repo),
    ):
        assert verified.returncode == 0, verified.stderr
        assert "local\tok" in verified.stdout


@needs_parallel
def test_find_pipes_into_batch_run_verify(repo, db_path, tmp_path):
    """The documented sweep: find's stdout is batch-run's stdin; each id is
    verified in its own process; the joblog makes the rerun resume."""
    tree = repo / "manga"
    run_pkit("archive", "add", str(tree))

    found = run_pkit("archive", "find", str(tree))
    assert found.returncode == 0
    assert found.stdout.strip().startswith("sha256:")

    def sweep() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                BASH,
                str(SCRIPTS / "batch-run"),
                "--jobs",
                "1",
                "--log",
                str(tmp_path / "sweep.tsv"),
                "--",
                f"{sys.executable} -m pkit archive verify {{}}",
            ],
            input=found.stdout,
            capture_output=True,
            text=True,
            cwd=repo,  # the sweep stands in the tree; parallel's children inherit it
            timeout=120,
            check=False,
        )

    first = sweep()
    assert first.returncode == 0, first.stderr
    assert "1 items: 1 ok, 0 failed" in first.stderr
    assert "local\tok" in first.stdout

    rerun = sweep()  # the joblog remembers: the succeeded job never runs again
    assert rerun.returncode == 0, rerun.stderr
    assert "1 items: 0 ok, 0 failed, 1 skipped (already done)" in rerun.stderr


def test_meta_round_trip_as_processes(db_path, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "persons.json").write_text(
        json.dumps([{"id": "p1", "type": "person", "name": "Jun"}]) + "\n", encoding="utf-8"
    )

    loaded = run_pkit("meta", "load", str(source))
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.strip() == "1"

    found = run_pkit("meta", "find", "person", "--where", "name=Jun")
    assert found.returncode == 0, found.stderr
    (row,) = [json.loads(line) for line in found.stdout.splitlines()]
    assert row["name"] == "Jun"

    dumped = tmp_path / "dump"
    result = run_pkit("meta", "dump", str(dumped))
    assert result.returncode == 0, result.stderr
    assert json.loads((dumped / "persons.json").read_text(encoding="utf-8"))[0]["name"] == "Jun"


def test_wayback_save_reads_stdin_over_a_real_pipe(http_server):
    """The stdin contract: the URL arrives on a pipe, the archive URL leaves on stdout."""
    route_success(http_server)

    proc = run_pkit(
        "wayback",
        "--url-prefix",
        f"{http_server.url}/",
        "--lock-file",
        "",
        "save",
        input="http://example.com",
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == f"{BASE_URL}/web/123id_/http://example.com"
