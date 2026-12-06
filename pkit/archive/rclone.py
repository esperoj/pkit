"""rclone backend: stateless functions over pkit.lib.rclone.

rclone owns authentication, retries, and transfer decisions; this module
translates rows into RemoteFiles with hash tokens and copies Entry manifests
under meaningful names.
"""

import tempfile
from collections.abc import Sequence
from pathlib import Path

from pkit.archive.cas import Entry, Hashes
from pkit.archive.errors import InputError
from pkit.archive.remote import RemoteFile, Status
from pkit.lib import rclone

__all__ = [
    "copy_to_remote",
    "fetch_location",
    "list_remote",
    "location_for",
    "put_file",
    "verify_location",
]

_ALGOS = {"MD5": "md5", "SHA1": "sha1", "SHA256": "sha256"}


def _validate_prefix(prefix: str) -> str:
    if ":" not in prefix:
        raise InputError(f"not an rclone remote: {prefix!r}")
    return prefix.rstrip("/")


def location_for(prefix: str, relpath: str) -> str:
    """Build a remote location string from prefix and relative path."""
    base = _validate_prefix(prefix)
    rel = relpath.lstrip("/")
    if not rel:
        return base
    sep = "" if base.endswith(":") else "/"
    return f"{base}{sep}{rel}"


def _tokens(row: dict) -> tuple[str, ...]:
    hashes = row.get("Hashes") or {}
    out = []
    for key, value in hashes.items():
        algo = _ALGOS.get(str(key).upper().replace("-", ""))
        if algo and value:
            out.append(f"{algo}:{str(value).lower()}")
    return tuple(sorted(out))


def list_remote(prefix: str, *, timeout: float | None = None) -> list[RemoteFile]:
    """One recursive listing with hashes for the whole prefix."""
    base = _validate_prefix(prefix)
    out = []
    for row in rclone.lsjson(base, timeout=timeout):
        relpath = str(row.get("Path") or row.get("Name") or "")
        out.append(RemoteFile(location=location_for(base, relpath), hashes=_tokens(row)))
    return out


def put_file(source: Path, dest_location: str, *, timeout: float | None = None) -> None:
    """Upload one file under a meaningful name (follows symlinks)."""
    _validate_prefix(dest_location)
    rclone.copyto(source, dest_location, timeout=timeout)


def copy_to_remote(
    prefix: str,
    root: Path,
    entries: Sequence[Entry],
    *,
    timeout: float | None = None,
) -> list[RemoteFile]:
    """Transfer missing entries by relative path, then report what landed."""
    base_prefix = _validate_prefix(prefix)
    if not entries:
        return []
    base = root if root.is_dir() and not root.is_symlink() else root.parent
    with tempfile.TemporaryDirectory() as tmp:
        manifest = Path(tmp) / "files.txt"
        manifest.write_text(
            "\n".join(entry.relpath for entry in entries) + "\n",
            encoding="utf-8",
        )
        rclone.copy_files(base, base_prefix, manifest, timeout=timeout)
    return list_remote(base_prefix, timeout=timeout)


def verify_location(location: str, want: Hashes, *, timeout: float | None = None) -> Status:
    """Check one object's hashes. Never prunes; the caller decides."""
    _validate_prefix(location)
    row = rclone.statjson(location, timeout=timeout)
    if row is None or row.get("IsDir"):
        return "missing"
    tokens = _tokens(row)
    if not tokens:
        return "unknown"
    return "ok" if set(tokens) & set(want.identifiers) else "mismatch"


def fetch_location(location: str, dest: Path, *, timeout: float | None = None) -> None:
    """Download one object to a local path."""
    _validate_prefix(location)
    rclone.copyto(location, dest, timeout=timeout)
