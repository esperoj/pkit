"""General rclone CLI wrapper: invocation, exit-code reading, listings.

rclone owns authentication, retries and transfer decisions; this module owns
what every caller would otherwise duplicate — list-args invocation with no
shell, the exit-code reading (3/4 nothing found, 5 retry later, anything
else failed), and lsjson parsing. Reusable by pkit.archive's location
operations, scripts and any other project:

    from pkit.lib import rclone

    rows = rclone.lsjson("ia:bucket/prefix")

Errors follow the shared model: exit 5 raises pkit.lib.TransientError, exit
3/4 raise NotFoundError, anything else raises RcloneError (both PkitError,
permanent). shell.CommandNotFound (rclone not installed) passes through
untouched, like any other missing binary.
"""

import json
from collections.abc import Sequence
from pathlib import Path

from pkit.lib import shell
from pkit.lib.errors import PkitError, TransientError

__all__ = [
    "RCLONE",
    "NotFoundError",
    "RcloneError",
    "copy_files",
    "copyto",
    "lsjson",
    "run",
    "statjson",
]

RCLONE = "rclone"
_NOT_FOUND = (3, 4)


class RcloneError(PkitError):
    """rclone exited non-zero, other than not-found or transient."""

    def __init__(self, message: str, *, returncode: int | None = None, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class NotFoundError(RcloneError):
    """rclone found no such file or directory (exit 3 or 4)."""


def _map(exc: shell.ShellError) -> PkitError:
    """One shell failure onto the rclone error it means."""
    if exc.returncode in _NOT_FOUND:
        return NotFoundError(str(exc), returncode=exc.returncode, stderr=exc.stderr)
    if exc.returncode == 5:
        # A retry-able failure (exit 5) is the shared TransientError, not a
        # rclone-specific one: every caller already maps it to exit 75.
        return TransientError(str(exc))
    return RcloneError(str(exc), returncode=exc.returncode, stderr=exc.stderr)


def run(args: Sequence[str], *, timeout: float | None = None) -> str:
    """Run one rclone command with list args; return stdout, raise on failure.

    shell.CommandNotFound (rclone not installed) passes through untouched,
    like any other missing binary; callers treat it as a user-fixable setup
    problem.
    """
    try:
        return shell.run([RCLONE, *args], timeout=timeout).stdout
    except shell.ShellError as exc:
        raise _map(exc) from exc


def try_run(args: Sequence[str], *, timeout: float | None = None) -> str | None:
    """Run one rclone command; None when rclone reports nothing found."""
    try:
        return run(args, timeout=timeout)
    except NotFoundError:
        return None


def _rows(raw: str) -> list[dict]:
    """Parse lsjson output: one row, a list of rows, or nothing useful."""
    try:
        data = json.loads(raw or "[]")
    except ValueError as exc:
        raise RcloneError("rclone lsjson returned invalid JSON") from exc
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    return []


def lsjson(prefix: str, *, timeout: float | None = None) -> list[dict]:
    """One recursive file listing with hashes for a whole prefix."""
    return _rows(run(["lsjson", "--recursive", "--files-only", "--hash", prefix], timeout=timeout))


def statjson(location: str, *, timeout: float | None = None) -> dict | None:
    """One object's stat row with hashes; None when nothing is there."""
    raw = try_run(["lsjson", "--stat", "--hash", location], timeout=timeout)
    if raw is None:
        return None
    rows = _rows(raw)
    return rows[0] if rows else None


def copyto(source: str | Path, dest: str | Path, *, timeout: float | None = None) -> None:
    """Copy one file (following symlinks, rclone --copy-links)."""
    run(["copyto", "--copy-links", str(source), str(dest)], timeout=timeout)


def copy_files(
    root: str | Path, prefix: str, manifest: str | Path, *, timeout: float | None = None
) -> None:
    """Copy a manifest of relative paths from root into prefix, checksummed."""
    run(
        [
            "copy",
            "--copy-links",
            "--checksum",
            "--files-from-raw",
            str(manifest),
            str(root),
            prefix,
        ],
        timeout=timeout,
    )
