"""pkit meta gui: the argv it serves, the writes it grants, the failures it maps.

Datasette is a boundary pkit does not own, so the process spawn is faked the
same way the rclone binary is: what is asserted is pkit's side of the wire —
module invocation, the four write grants, host/port/db, the migrate-first
guarantee, and the missing-dependency diagnostic.
"""

import subprocess
import sys

import pytest

from pkit.meta import gui
from pkit.meta.db import MetaDB

CLI = [sys.executable, "-m", "datasette", "serve"]


@pytest.fixture
def serve(monkeypatch):
    """Capture the argv subprocess.run would receive; the child exits 0."""
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = list(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(gui.subprocess, "run", fake_run)
    return seen


@pytest.fixture
def installed(monkeypatch):
    """datasette present at the minimum supported version, whatever the venv has."""
    monkeypatch.setattr(gui, "find_spec", lambda name: object())
    monkeypatch.setattr(gui.metadata, "version", lambda name: gui._MIN_DATASETTE)


def test_write_actions_are_the_row_level_ones():
    """Row writes on every table — and nothing that could drift the schema."""
    assert gui.WRITE_ACTIONS == ("insert-row", "update-row", "delete-row", "execute-write-sql")
    assert not {"create-table", "alter-table", "drop-table"} & set(gui.WRITE_ACTIONS)


def test_gui_serves_the_db_with_every_write_granted(installed, serve, db_path):
    code = gui.gui(host="127.0.0.2", port=9001, db_path=db_path)

    assert code == 0
    args = serve["args"]
    assert args[:4] == CLI
    grants = [args[i + 1] for i, arg in enumerate(args) if arg == "-s"]
    assert grants == [f"permissions.{action}.unauthenticated" for action in gui.WRITE_ACTIONS]
    for i, arg in enumerate(args):
        if arg == "-s":
            assert args[i + 2] == "true"
    assert args[args.index("--host") + 1] == "127.0.0.2"
    assert args[args.index("--port") + 1] == "9001"
    assert args[-1] == str(db_path)


def test_gui_uses_datasettes_own_defaults(installed, serve, db_path):
    gui.gui(db_path=db_path)

    args = serve["args"]
    assert args[args.index("--host") + 1] == "127.0.0.1"
    assert args[args.index("--port") + 1] == "8001"


def test_gui_creates_and_migrates_the_database_first(installed, serve, tmp_path):
    db = tmp_path / "records.db"

    gui.gui(db_path=db)

    assert db.is_file()
    with MetaDB(db, readonly=True) as meta:
        tables = {
            row["name"]
            for row in meta.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert {"_migrations", "files", "texts", "persons"} <= tables


def test_gui_returns_datasettes_exit_code(installed, monkeypatch, db_path):
    monkeypatch.setattr(
        gui.subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, 3)
    )

    assert gui.gui(db_path=db_path) == 3


def test_gui_interrupted_by_the_terminal_exits_130(installed, monkeypatch, db_path):
    def interrupted(args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(gui.subprocess, "run", interrupted)

    assert gui.gui(db_path=db_path) == 130


def test_gui_without_datasette_is_a_usage_error(monkeypatch):
    monkeypatch.setattr(gui, "find_spec", lambda name: None)

    with pytest.raises(ValueError, match=r"pkit\[gui\]"):
        gui.gui(db_path="unused.db")


def test_gui_with_old_datasette_names_the_required_version(monkeypatch):
    """0.65 is the stable release; the write permissions need 1.0."""
    monkeypatch.setattr(gui, "find_spec", lambda name: object())
    monkeypatch.setattr(gui.metadata, "version", lambda name: "0.65.6")

    with pytest.raises(ValueError, match=r"too old.*>=1\.0a46"):
        gui.gui(db_path="unused.db")


def test_gui_trusts_importable_datasette_without_distribution_metadata(
    installed, serve, monkeypatch, db_path
):
    def missing(name):
        raise gui.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(gui.metadata, "version", missing)

    assert gui.gui(db_path=db_path) == 0


@pytest.mark.parametrize(
    ("version", "supported"),
    [
        ("1.0a46", True),
        ("1.0a45", False),
        ("1.0b1", True),
        ("1.0", True),
        ("1", True),
        ("0.65.6", False),
        ("not-a-version", True),
    ],
)
def test_datasette_version_gate(version, supported):
    assert gui._at_least(version, gui._MIN_DATASETTE) is supported


def test_datasette_version_gate_trusts_an_unparseable_minimum():
    assert gui._at_least("1.0", "not-a-version") is True
