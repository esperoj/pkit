"""Open the record database in Datasette, with writes enabled.

Datasette is an external command, not a pkit dependency: the GUI is a
convenience for browsing and fixing rows, not part of the data path, so
pkit never imports it. A separate install (pipx, a distro package, ...)
only has to put ~datasette~ on PATH.

Writes use Datasette 1.0's permission system: four ~-s~ flags grant the
unauthenticated actor (the local browser — the server binds 127.0.0.1) the
row-level write actions on every table, so the insert/edit/delete row tools
and write SQL queries work on all of them. Schema actions
(~create-table~, ~alter-table~, ~drop-table~) are deliberately NOT granted:
the schema belongs to pkit's migrations, and a GUI that could drift it would
break ~pkit meta load~ for everyone.

A plugins directory is passed through when configured (~--plugins-dir~,
~[meta] plugins_dir~ or ~$PKIT_META_PLUGINS_DIR~), so a separately
installed Datasette can load local plugins without pkit owning them.
"""

import shutil
import subprocess
from pathlib import Path

from pkit.lib.config import as_path
from pkit.meta import config
from pkit.meta.db import MetaDB

__all__ = ["WRITE_ACTIONS", "gui"]

WRITE_ACTIONS = ("insert-row", "update-row", "delete-row", "execute-write-sql")
_DATASETTE = "datasette"
_INSTALL_HINT = (
    "datasette is not installed or not on PATH; install it separately "
    "(pip install datasette, or pipx install datasette) and try again"
)


def _datasette() -> str:
    """The datasette executable on PATH, or a usage error naming the fix."""
    path = shutil.which(_DATASETTE)
    if path is None:
        raise ValueError(_INSTALL_HINT)
    return path


def gui(
    *,
    host: str = "127.0.0.1",
    port: int = 8001,
    db_path: str | Path | None = None,
    plugins_dir: str | Path | None = None,
) -> int:
    """Serve the record database in Datasette until Ctrl-C; exit with its code.

    The database is created and migrated first, exactly like ~pkit meta load~
    would, so the GUI always sees the current schema. Datasette owns the
    terminal from there: it prints its own URLs and writes go straight to the
    file (run ~pkit meta dump~ after a fixing session to sync the JSON repo).
    A missing datasette or a failed child raises ValueError with a short
    diagnostic; Ctrl-C returns 130 like a shell expects.
    """
    executable = _datasette()
    cfg = config.load()
    target = as_path(db_path or cfg.db_path)
    configured_plugins = plugins_dir if plugins_dir is not None else cfg.plugins_dir
    plugins = as_path(configured_plugins) if configured_plugins else None
    with MetaDB(target):
        pass  # connecting creates and migrates; the context exit commits it
    args = [executable, "serve"]
    for action in WRITE_ACTIONS:
        args += ["-s", f"permissions.{action}.unauthenticated", "true"]
    args += ["--host", host, "--port", str(port)]
    if plugins is not None:
        args += ["--plugins-dir", str(plugins)]
    args.append(str(target))
    try:
        completed = subprocess.run(args, check=False)
    except KeyboardInterrupt:
        # The child already got the terminal's SIGINT; report the standard
        # 128+signal exit so a calling shell sees "interrupted", not a crash.
        return 130
    if completed.returncode != 0:
        raise ValueError(f"datasette exited with status {completed.returncode}")
    return 0
