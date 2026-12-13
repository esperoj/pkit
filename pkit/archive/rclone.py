"""rclone remote operations: any rclone remote, addressed "name:path".

The adapter half of the rclone story: pkit.lib.rclone runs the binary and
reads its exit codes; this module turns rows into RemoteFiles with hash
tokens, verifies them against a Hashes set, and copies Entry manifests
under meaningful names. rclone itself owns authentication, retries and
transfer decisions; pkit only lists, copies and checks hashes. Stateless
functions throughout: each call crosses pkit.lib.rclone directly and
raises its shared errors (TransientError on exit 5, NotFoundError on 3/4,
RcloneError otherwise, ValueError for a bad prefix, CommandNotFound when
the binary is missing).
"""

import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path

from pkit.archive.cas import Entry, Hashes
from pkit.archive.remote import RemoteFile, Status
from pkit.lib import rclone

__all__ = ["copy_to_remote", "fetch_location", "list_remote", "verify_location"]

_ALGOS = {"MD5": "md5", "SHA1": "sha1", "SHA256": "sha256"}


def _tokens(row: dict) -> tuple[str, ...]:
    hashes = row.get("Hashes") or {}
    out = []
    for key, value in hashes.items():
        algo = _ALGOS.get(str(key).upper().replace("-", ""))
        if algo and value:
            out.append(f"{algo}:{str(value).lower()}")
    return tuple(sorted(out))


def _location(prefix: str, relpath: str) -> str:
    """One remote location: prefix joined with a relative path."""
    relpath = relpath.lstrip("/")
    if not relpath:
        return prefix
    sep = "" if prefix.endswith((":", "/")) else "/"
    return f"{prefix}{sep}{relpath}"


def list_remote(prefix: str, *, timeout: float | None = None) -> tuple[RemoteFile, ...]:
    """One recursive listing with hashes for the whole prefix."""
    if ":" not in prefix:
        raise ValueError(f"not an rclone remote: {prefix!r}")
    out = []
    for row in rclone.lsjson(prefix.rstrip("/"), timeout=timeout):
        relpath = str(row.get("Path") or row.get("Name") or "")
        out.append(RemoteFile(location=_location(prefix, relpath), hashes=_tokens(row)))
    return tuple(out)


def copy_to_remote(
    prefix: str,
    root: Path,
    entries: Sequence[Entry],
    *,
    timeout: float | None = None,
) -> Iterator[RemoteFile]:
    """Transfer missing entries by relative path, then report what landed."""
    if ":" not in prefix:
        raise ValueError(f"not an rclone remote: {prefix!r}")
    if not entries:
        return
    base = root if root.is_dir() and not root.is_symlink() else root.parent
    with tempfile.TemporaryDirectory() as tmp:
        manifest = Path(tmp) / "files.txt"
        manifest.write_text(
            "\n".join(entry.relpath for entry in entries) + "\n",
            encoding="utf-8",
        )
        rclone.copy_files(base, prefix.rstrip("/"), manifest, timeout=timeout)
    yield from list_remote(prefix, timeout=timeout)


def verify_location(location: str, want: Hashes, *, timeout: float | None = None) -> Status:
    """Check one object's hashes. Never prunes; the caller decides."""
    row = rclone.statjson(location, timeout=timeout)
    if row is None or row.get("IsDir"):
        return "missing"
    tokens = _tokens(row)
    if not tokens:
        return "unknown"
    return "ok" if set(tokens) & set(want.identifiers) else "mismatch"


def fetch_location(location: str, dest: Path, *, timeout: float | None = None) -> None:
    """Download one object to a local path (rclone owns the transfer)."""
    rclone.copyto(location, dest, timeout=timeout)
