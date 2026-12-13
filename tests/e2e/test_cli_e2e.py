"""End-to-end: the shipped entry points as real processes.

The integration suite drives ~main()~ in-process (~run_cli~ + ~capsys~), so the
process boundary is the one seam it cannot see — and it is a contract like any
other: ~sys.argv~ as a real interpreter parses it, exit codes as a shell
collects them, stdout piped between processes, stdin read through a real pipe,
and the three documented entry points (BusyBox subcommand, ~pkit-<tool>~
module, ~python -m pkit.<tool>~) staying in lockstep. Everything under the
processes is real: the CAS, the filesystem, a local HTTP server. Nothing is
imported in-process here; that depth stays in ~tests/integration~.
"""

import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

from pkit.wayback.client import BASE_URL

REPO_ROOT = Path(__file__).resolve().parents[2]
# The local server unwraps the worker proxy's ?url= value: routes are keyed
# by the target URL's path.
WB = ""
# The same distribution the child processes resolve (the editable install
# points at this repo), so `make bump` cannot leave the e2e suite behind.
PKIT_VERSION = version("pkit")


def run_pkit(
    *args: str,
    input: str | None = None,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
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
        env=None if env is None else {**os.environ, **env},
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
    assert proc.stdout.strip() == f"pkit {PKIT_VERSION}"


@pytest.mark.parametrize("tool", ["archive", "meta", "wayback"])
def test_every_tool_entry_point_answers_help_and_version(tool):
    version_proc = run_pkit(tool, "--version")
    assert version_proc.returncode == 0
    assert version_proc.stdout.strip() == f"pkit {tool} {PKIT_VERSION}"

    help_text = run_pkit(tool, "--help")
    assert help_text.returncode == 0
    assert f"usage: pkit {tool}" in help_text.stdout


def test_busybox_and_module_entry_points_stay_in_lockstep():
    """`python -m pkit meta ...` and `python -m pkit.meta ...` are one CLI."""
    module = subprocess.run(
        [sys.executable, "-m", "pkit.meta", "fetch"],
        input="",
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        check=False,
    )
    busybox = run_pkit("meta", "fetch", input="")

    assert module.returncode == busybox.returncode == 2
    assert module.stdout == busybox.stdout == ""  # no source: only a diagnostic
    assert "no source" in module.stderr == busybox.stderr


def test_meta_fetch_emits_markdown_over_a_real_pipe(http_server):
    """The stateless contract: source in, YAML frontmatter out, no database."""
    http_server.route(
        "GET",
        "/w/api.php",
        json={
            "entities": {
                "Q42": {
                    "id": "Q42",
                    "labels": {"en": {"value": "Douglas Adams"}},
                    "descriptions": {"en": {"value": "writer"}},
                    "claims": {
                        "P31": [
                            {
                                "mainsnak": {
                                    "snaktype": "value",
                                    "property": "P31",
                                    "datavalue": {
                                        "type": "wikibase-entityid",
                                        "value": {"entity-type": "item", "id": "Q5"},
                                    },
                                },
                                "rank": "normal",
                            }
                        ]
                    },
                }
            }
        },
    )

    proc = run_pkit(
        "meta",
        "fetch",
        "wikidata:Q42",
        env={"PKIT_HTTP_WORKER_PROXY": f"{http_server.url}/?url="},
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("---\n")
    assert "type: person\n" in proc.stdout
    assert "name: Douglas Adams\n" in proc.stdout
    assert '  - "wikidata:Q42"\n' in proc.stdout
    assert proc.stdout.endswith("---\n")
    assert http_server.requests[0]["target"].startswith("https://www.wikidata.org/")


def test_archive_lifecycle_as_processes(repo):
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
    record_id = f"sha256:{record['sha256']}"  # the manifest entry's key
    assert record_id.startswith("sha256:")

    for verified in (
        run_pkit("archive", "verify", str(item)),
        run_pkit("archive", "verify", record_id, cwd=repo),
    ):
        assert verified.returncode == 0, verified.stderr
        assert "local\tok" in verified.stdout


def test_wayback_save_reads_stdin_over_a_real_pipe(http_server):
    """The stdin contract: the URL arrives on a pipe, the archive URL leaves on stdout."""
    route_success(http_server)

    proc = run_pkit(
        "wayback",
        "--worker-proxy",
        f"{http_server.url}/?url=",
        "--lock-file",
        "",
        "save",
        input="http://example.com",
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == f"{BASE_URL}/web/123id_/http://example.com"
