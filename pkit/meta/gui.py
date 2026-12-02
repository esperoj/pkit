"""Open the record database in Datasette, with writes enabled.

Datasette is pkit's one optional dependency (the ~gui~ extra): the GUI is a
convenience for browsing and fixing rows, not part of the data path, so the
import lives behind find_spec and only this module knows about it.

Writes use Datasette 1.0's permission system: four ~-s~ flags grant the
unauthenticated actor (the local browser — the server binds 127.0.0.1) the
row-level write actions on every table, so the insert/edit/delete row tools
and write SQL queries work on all of them. Schema actions
(~create-table~, ~alter-table~, ~drop-table~) are deliberately NOT granted:
the schema belongs to pkit's migrations, and a GUI that can drift it would
break ~pkit meta load~ for everyone.
"""

import subprocess
import sys
from importlib.util import find_spec

from pkit.lib.config import as_path
from pkit.meta import config
from pkit.meta.db import MetaDB

__all__ = ["WRITE_ACTIONS", "gui"]

WRITE_ACTIONS = ("insert-row", "update-row", "delete-row", "execute-write-sql")
_DATASETTE = "datasette"
_INSTALL_HINT = "datasette is not installed; install the gui extra (pip install 'pkit[gui]') or pipx inject pkit datasette"


def gui(
    *,
    host: str = "127.0.0.1",
    port: int = 8001,
    db_path: str | None = None,
) -> int:
    """Serve the record database in Datasette until Ctrl-C; exit with its code.

    The database is created and migrated first, exactly like ~pkit meta load~
    would, so the GUI always sees the current schema. Datasette owns the
    terminal from there: it prints its own URLs and writes go straight to the
    file (run ~pkit meta dump~ after a fixing session to sync the JSON repo).
    """
    if find_spec(_DATASETTE) is None:
        raise ValueError(_INSTALL_HINT)
    target = as_path(db_path or config.load().db_path)
    with MetaDB(target):
        pass  # connecting creates and migrates; the context exit commits it
    args = [sys.executable, "-m", _DATASETTE, "serve"]
    for action in WRITE_ACTIONS:
        args += ["-s", f"permissions.{action}.unauthenticated", "true"]
    args += ["--host", host, "--port", str(port), str(target)]
    try:
        return subprocess.run(args, check=False).returncode
    except KeyboardInterrupt:
        # The child already got the terminal's SIGINT; report the standard
        # 128+signal exit so a calling shell sees "interrupted", not a crash.
        return 130
