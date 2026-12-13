"""The repo-local manifest: <repo>/.pkit/manifest.json.

One flat JSON object keyed by bare sha256 hex digest, keys sorted so git
diffs stay zero-noise:

    {"<sha256>": {"size": 0, "sha1": "", "md5": "", "locations": [...]}}

No tree paths, no names, no timestamps: git + symlinks own paths and
names, and a content-addressed store does not age.

Concurrency: read-only commands (find, verify, fix) read the file without
any lock — safe under GNU parallel / batch-run. Mutating operations take
an fcntl.flock on <cas>/.lock for the whole read-modify-write cycle and
flush atomically (temp file in .pkit/ + fsync + os.replace), so a crash
or Ctrl-C mid-write never leaves a torn manifest behind.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from pkit.archive.cas import Hashes
from pkit.archive.remote import merge_locations

__all__ = [
    "MANIFEST_DIRNAME",
    "ManifestEntry",
    "find_manifest",
    "flock",
    "flush",
    "load",
    "locked",
]

MANIFEST_DIRNAME = ".pkit"
MANIFEST_NAME = "manifest.json"


@dataclass(frozen=True)
class ManifestEntry:
    """One content record: hashes, size, and the remote copies."""

    sha256: str
    size: int = 0
    sha1: str = ""
    md5: str = ""
    locations: tuple[str, ...] = ()

    @property
    def record_id(self) -> str:
        return f"sha256:{self.sha256}"

    @property
    def hashes(self) -> Hashes:
        return Hashes(sha256=self.sha256, sha1=self.sha1, md5=self.md5)

    def to_json(self) -> dict:
        return {
            "size": self.size,
            "sha1": self.sha1,
            "md5": self.md5,
            "locations": list(self.locations),
        }

    @classmethod
    def of(cls, hashes: Hashes, size: int) -> ManifestEntry:
        """One entry from a freshly hashed object."""
        return cls(sha256=hashes.sha256, size=size, sha1=hashes.sha1, md5=hashes.md5)

    @classmethod
    def from_json(cls, sha256: str, data: Mapping[str, Any]) -> ManifestEntry:
        return cls(
            sha256=sha256,
            size=int(data.get("size") or 0),
            sha1=str(data.get("sha1") or ""),
            md5=str(data.get("md5") or ""),
            locations=tuple(str(item) for item in data.get("locations") or ()),
        )


def find_manifest(
    path: Path | None,
    *,
    cas_dir: str | Path | None = None,
    manifest_path: str | Path | None = None,
) -> Path:
    """Locate the manifest for one operation target.

    An explicit manifest_path always wins. Otherwise the repo is discovered
    by walking up to the nearest .git directory — from path (Path.cwd() when
    None), or from an explicit cas_dir (a standard-layout CAS sits inside
    <repo>/.git) — and the manifest is <repo>/.pkit/manifest.json. When a
    cas_dir is explicit and no repo is found above it, the manifest sits
    alongside the CAS directory.
    """
    if manifest_path is not None:
        return Path(manifest_path).expanduser().absolute()
    if cas_dir is not None:
        cas = Path(cas_dir).expanduser().absolute()
        probe = cas if cas.is_dir() and not cas.is_symlink() else cas.parent
        for parent in (probe, *probe.parents):
            if (parent / ".git").is_dir():
                return parent / MANIFEST_DIRNAME / MANIFEST_NAME
        return cas.parent / MANIFEST_NAME
    start = Path.cwd() if path is None else Path(path)
    start = start if start.is_dir() and not start.is_symlink() else start.parent
    for parent in (start, *start.parents):
        if (parent / ".git").is_dir():
            return parent / MANIFEST_DIRNAME / MANIFEST_NAME
    raise ValueError(f"no .git directory above {start}; pass manifest_path or cas_dir explicitly")


def load(path: Path) -> dict[str, ManifestEntry]:
    """Parse the manifest; a missing file is an empty manifest."""
    if not path.is_file():
        return {}
    data: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        # a corrupt manifest is a caller-fixable problem (exit 2), not a type error
        raise ValueError(f"manifest is not a JSON object: {path}")  # noqa: TRY004
    return {
        sha: ManifestEntry.from_json(sha, row) for sha, row in data.items() if isinstance(row, dict)
    }


def flush(path: Path, entries: Mapping[str, ManifestEntry]) -> None:
    """Write the manifest atomically: temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {sha: entries[sha].to_json() for sha in sorted(entries)}
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


@contextmanager
def flock(path: Path) -> Generator[None]:
    """Hold an exclusive flock on one lock file for the wrapped block.

    The lock file is created on first use and never removed: a stable
    inode means no create/unlink race can ever hand two callers the same
    lock at once.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def locked(cas: Path) -> Generator[None]:
    """Hold the manifest write lock (<cas>/.lock) for one read-modify-write.

    Mutating operations hold it for the read-modify-write only — never
    across transfers — so sweeps under GNU parallel never serialize;
    read-only ones never take it at all.
    """
    with flock(cas / ".lock"):
        yield


def register(entries: dict[str, ManifestEntry], sha256: str, locations) -> ManifestEntry:
    """Merge remote locations into one entry, in place (entries[sha256] updated).

    The merge keeps the oldest wayback capture per (content, URL), so
    re-matching stays idempotent and dumps stay byte-identical.
    """
    entry = entries.get(sha256)
    if entry is None:
        entry = ManifestEntry(sha256=sha256)
    merged = replace(entry, locations=tuple(merge_locations(entry.locations, locations)))
    entries[sha256] = merged
    return merged
