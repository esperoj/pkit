"""Open the record database in Datasette, with writes enabled.

Datasette is pkit's one optional dependency (the ~gui~ extra): the GUI is a
convenience for browsing and fixing rows, not part of the data path, so the
import lives behind find_spec and only this module knows about it.

Datasette 0.65 is the current stable release but lacks the 1.0 write
permissions, so the installed version is checked before spawning: a bare
~pipx inject pkit datasette~ would otherwise install 0.65 and fail with
"No such option '-s'".

Writes use Datasette 1.0's permission system: four ~-s~ flags grant the
unauthenticated actor (the local browser — the server binds 127.0.0.1) the
row-level write actions on every table, so the insert/edit/delete row tools
and write SQL queries work on all of them. Schema actions
(~create-table~, ~alter-table~, ~drop-table~) are deliberately NOT granted:
the schema belongs to pkit's migrations, and a GUI that can drift it would
break ~pkit meta load~ for everyone.
"""

import re
import subprocess
import sys
from importlib import metadata
from importlib.util import find_spec

from pkit.lib.config import as_path
from pkit.meta import config
from pkit.meta.db import MetaDB

__all__ = ["WRITE_ACTIONS", "gui"]

WRITE_ACTIONS = ("insert-row", "update-row", "delete-row", "execute-write-sql")
_DATASETTE = "datasette"
_MIN_DATASETTE = "1.0a46"
_INSTALL_HINT = (
    f"datasette is not installed (need >={_MIN_DATASETTE}); install the gui extra "
    f"(pip install 'pkit[gui]') or pipx inject pkit 'datasette>={_MIN_DATASETTE}'"
)
_OLD_HINT = (
    "datasette {version} is too old; pkit meta gui needs >={minimum} "
    "(pip install 'pkit[gui]' or pipx inject pkit 'datasette>={minimum}')"
)
_VERSION_RE = re.compile(r"^(\d+(?:\.\d+)*)(?:(a|b|rc)(\d+))?$", re.IGNORECASE)
_PRE_RANK = {"a": 1, "b": 2, "rc": 3, "": 4}


def _version_key(version: str) -> tuple[tuple[int, ...], int, int] | None:
    """Parse enough PEP 440 to compare release and a/b/rc pre-releases."""
    match = _VERSION_RE.match(version.strip())
    if match is None:
        return None
    release = tuple(int(part) for part in match.group(1).split("."))
    stage = (match.group(2) or "").lower()
    return release, _PRE_RANK[stage], int(match.group(3) or 0)


def _at_least(version: str, minimum: str) -> bool:
    """Whether version >= minimum; an unparseable version is left to datasette."""
    have, need = _version_key(version), _version_key(minimum)
    if have is None or need is None:
        return True
    width = max(len(have[0]), len(need[0]))
    have_release = have[0] + (0,) * (width - len(have[0]))
    need_release = need[0] + (0,) * (width - len(need[0]))
    return (have_release, have[1], have[2]) >= (need_release, need[1], need[2])


def _check_datasette() -> None:
    """Reject a missing or pre-1.0 datasette before spawning a doomed child."""
    if find_spec(_DATASETTE) is None:
        raise ValueError(_INSTALL_HINT)
    try:
        version = metadata.version(_DATASETTE)
    except metadata.PackageNotFoundError:
        return  # importable but not a distribution: let it try
    if not _at_least(version, _MIN_DATASETTE):
        raise ValueError(_OLD_HINT.format(version=version, minimum=_MIN_DATASETTE))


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
    _check_datasette()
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
