"""pkit meta gui: the argv it serves, the writes it grants, the failures it maps.

Datasette is a boundary pkit does not own, so the PATH lookup and process
spawn are faked the same way the rclone binary is: what is asserted is
pkit's side of the wire — the executable, the four write grants,
host/port/plugins/db, the migrate-first guarantee, and the diagnostics.
"""

import subprocess
from pathlib import Path

import pytest

from pkit.meta import config as meta_config
from pkit.meta import gui
from pkit.meta.db import MetaDB

DATASETTE = "/opt/datasette/bin/datasette"
CLI = [DATASETTE, "serve"]


@pytest.fixture
def installed(monkeypatch):
    """datasette found on PATH, whatever the host has installed."""
    monkeypatch.setattr(gui.shutil, "which", lambda name: DATASETTE)


@pytest.fixture
def serve(installed, monkeypatch):
    """Capture the argv subprocess.run would receive; the child exits 0."""
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = list(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(gui.subprocess, "run", fake_run)
    return seen


def test_write_actions_are_the_row_level_ones():
    """Row writes on every table — and nothing that could drift the schema."""
    assert gui.WRITE_ACTIONS == ("insert-row", "update-row", "delete-row", "execute-write-sql")
    assert not {"create-table", "alter-table", "drop-table"} & set(gui.WRITE_ACTIONS)


def test_gui_serves_the_db_with_every_write_granted(serve, db_path):
    code = gui.gui(host="127.0.0.2", port=9001, db_path=db_path)

    assert code == 0
    args = serve["args"]
    assert args[:2] == CLI
    grants = [args[i + 1] for i, arg in enumerate(args) if arg == "-s"]
    assert grants == [f"permissions.{action}.unauthenticated" for action in gui.WRITE_ACTIONS]
    for i, arg in enumerate(args):
        if arg == "-s":
            assert args[i + 2] == "true"
    assert args[args.index("--host") + 1] == "127.0.0.2"
    assert args[args.index("--port") + 1] == "9001"
    assert args[-1] == str(db_path)


def test_gui_uses_its_own_defaults(serve, db_path):
    gui.gui(db_path=db_path)

    args = serve["args"]
    assert args[args.index("--host") + 1] == "127.0.0.1"
    assert args[args.index("--port") + 1] == "8001"
    assert "--plugins-dir" not in args


def test_gui_creates_and_migrates_the_database_first(serve, tmp_path):
    db = tmp_path / "records.db"

    gui.gui(db_path=db)

    assert db.is_file()
    with MetaDB(db, readonly=True) as meta:
        tables = {
            row["name"]
            for row in meta.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert {"_migrations", "files", "texts", "persons"} <= tables


def test_gui_passes_an_explicit_plugins_dir(serve, db_path, tmp_path):
    plugins = tmp_path / "plugins"

    gui.gui(db_path=db_path, plugins_dir=plugins)

    args = serve["args"]
    assert args[args.index("--plugins-dir") + 1] == str(plugins)
    assert args[-1] == str(db_path)


def test_gui_reads_plugins_dir_from_meta_config(installed, monkeypatch, db_path, tmp_path):
    plugins = tmp_path / "configured-plugins"
    monkeypatch.setenv("PKIT_META_PLUGINS_DIR", str(plugins))
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = list(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(gui.subprocess, "run", fake_run)

    gui.gui(db_path=db_path)

    assert seen["args"][seen["args"].index("--plugins-dir") + 1] == str(plugins)


def test_meta_config_carries_plugins_dir_and_worker_proxy(tmp_path, monkeypatch):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        '[meta]\nplugins_dir = "~/plugins"\nworker_proxy = "https://worker/?url="\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("PKIT_CONFIG", str(config_file))
    monkeypatch.delenv("PKIT_META_PLUGINS_DIR", raising=False)
    monkeypatch.delenv("PKIT_META_WORKER_PROXY", raising=False)

    cfg = meta_config.load()

    assert cfg.plugins_dir == Path("~/plugins").expanduser()
    assert cfg.worker_proxy == "https://worker/?url="
    monkeypatch.setenv("PKIT_META_WORKER_PROXY", "https://env/?url=")
    assert meta_config.load().worker_proxy == "https://env/?url="
    monkeypatch.setenv("PKIT_META_WORKER_PROXY", "")  # empty counts as unset
    assert meta_config.load().worker_proxy == "https://worker/?url="


def test_gui_returns_zero_on_success(serve, db_path):
    assert gui.gui(db_path=db_path) == 0


def test_gui_nonzero_datasette_exit_is_a_clean_error(serve, monkeypatch, db_path):
    monkeypatch.setattr(
        gui.subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, 3)
    )

    with pytest.raises(ValueError, match="exited with status 3"):
        gui.gui(db_path=db_path)


def test_gui_interrupted_by_the_terminal_exits_130(serve, monkeypatch, db_path):
    def interrupted(args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(gui.subprocess, "run", interrupted)

    assert gui.gui(db_path=db_path) == 130


def test_gui_without_datasette_is_a_usage_error(monkeypatch):
    monkeypatch.setattr(gui.shutil, "which", lambda name: None)

    with pytest.raises(ValueError, match="not installed or not on PATH"):
        gui.gui(db_path="unused.db")
