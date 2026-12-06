"""Repo-local JSON manifest for pkit.archive: <repo>/.pkit/manifest.json.

Schema: flat JSON object keyed by bare sha256 hex digest (sorted keys):

    {
      "<sha256>": {
        "size": 123,
        "sha1": "...",
        "md5": "...",
        "locations": ["ia:...", "wayback:..."]
      }
    }

Read-only commands read manifest.json directly without taking any lock (safe
under GNU parallel / batch-run). Mutating commands take an fcntl.flock on
<cas>/.lock (or <manifest_dir>/.lock when no cas_dir is present) and flush
atomically via temp file in .pkit/ + fsync + os.replace().
"""

import fcntl
import json
import os
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from pkit.archive.cas import Hashes, abs_path, is_hash
from pkit.archive.errors import InputError
from pkit.archive.remote import merge_locations

__all__ = [
    "PKIT_DIRNAME",
    "MANIFEST_NAME",
    "Manifest",
    "ManifestEntry",
    "find_manifest",
    "hashes_of",
    "load_manifest",
    "locked_manifest",
    "save_manifest",
]

PKIT_DIRNAME = ".pkit"
MANIFEST_NAME = "manifest.json"


@dataclass(frozen=True)
class ManifestEntry:
    """One content-addressed entry in .pkit/manifest.json."""

    sha256: str
    size: int = 0
    sha1: str = ""
    md5: str = ""
    locations: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return f"sha256:{self.sha256}"

    @property
    def hashes(self) -> Hashes:
        return Hashes(sha256=self.sha256, sha1=self.sha1, md5=self.md5)


def hashes_of(entry: ManifestEntry) -> Hashes:
    """Rebuild Hashes from a ManifestEntry."""
    return entry.hashes


def _normalize_sha256(key: str) -> str:
    digest = key.removeprefix("sha256:")
    if not is_hash(digest):
        raise InputError(f"invalid sha256 id: {key!r}")
    return digest


def find_manifest(
    path: str | Path | None = None,
    *,
    cas_dir: str | Path | None = None,
    manifest_path: str | Path | None = None,
) -> Path:
    """Locate <repo>/.pkit/manifest.json by walking up to .git from path or cwd.

    When explicit cas_dir is given with no .git ancestor, derives
    <cas_dir>/../.pkit/manifest.json (or <repo>/.pkit/manifest.json if cas_dir
    lives inside .git).
    """
    if manifest_path is not None:
        return abs_path(manifest_path)

    anchor = abs_path(path) if path is not None else abs_path(Path.cwd())
    start = anchor if anchor.is_dir() and not anchor.is_symlink() else anchor.parent
    for parent in (start, *start.parents):
        git = parent / ".git"
        if git.is_dir():
            return parent / PKIT_DIRNAME / MANIFEST_NAME
        if (parent / PKIT_DIRNAME / MANIFEST_NAME).is_file():
            return parent / PKIT_DIRNAME / MANIFEST_NAME

    if cas_dir is not None:
        cas = abs_path(cas_dir)
        base = cas.parent.parent if cas.parent.name == ".git" else cas.parent
        return base / PKIT_DIRNAME / MANIFEST_NAME

    raise InputError(f"no .git directory above {anchor}; pass manifest_path explicitly")


class Manifest:
    """In-memory view of .pkit/manifest.json."""

    def __init__(self, entries: dict[str, ManifestEntry] | None = None) -> None:
        self._entries: dict[str, ManifestEntry] = dict(entries or {})

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[ManifestEntry]:
        return (self._entries[k] for k in sorted(self._entries))

    def get(self, key: str) -> ManifestEntry | None:
        digest = _normalize_sha256(key)
        return self._entries.get(digest)

    def require(self, key: str) -> ManifestEntry:
        entry = self.get(key)
        if entry is None:
            digest = _normalize_sha256(key)
            raise InputError(f"no file record for sha256:{digest}; run add first")
        return entry

    def upsert(self, hashes: Hashes, size: int) -> ManifestEntry:
        existing = self._entries.get(hashes.sha256)
        if existing is None:
            entry = ManifestEntry(
                sha256=hashes.sha256,
                size=size,
                sha1=hashes.sha1,
                md5=hashes.md5,
            )
            self._entries[hashes.sha256] = entry
            return entry
        merged = replace(
            existing,
            size=existing.size or size,
            sha1=hashes.sha1 or existing.sha1,
            md5=hashes.md5 or existing.md5,
        )
        self._entries[hashes.sha256] = merged
        return merged

    def register(self, key: str, locations: Iterable[str]) -> ManifestEntry:
        entry = self.require(key)
        updated = replace(
            entry,
            locations=tuple(merge_locations(entry.locations, locations)),
        )
        self._entries[entry.sha256] = updated
        return updated

    def remove_location(self, key: str, location: str) -> ManifestEntry:
        entry = self.require(key)
        kept = tuple(item for item in entry.locations if item != location)
        updated = replace(entry, locations=kept)
        self._entries[entry.sha256] = updated
        return updated

    def delete(self, key: str) -> bool:
        digest = _normalize_sha256(key)
        return self._entries.pop(digest, None) is not None

    def hash_index(self) -> dict[str, str]:
        """Map every known hash token ('sha256:...', 'sha1:...', 'md5:...') to 'sha256:...'."""
        index: dict[str, str] = {}
        for entry in self._entries.values():
            for token in entry.hashes.identifiers:
                index[token] = entry.id
        return index

    def to_dict(self) -> dict[str, dict[str, object]]:
        return {
            sha: {
                "size": entry.size,
                "sha1": entry.sha1,
                "md5": entry.md5,
                "locations": list(entry.locations),
            }
            for sha, entry in sorted(self._entries.items())
        }


def load_manifest(path: Path) -> Manifest:
    """Read manifest.json without locking. Returns an empty Manifest if absent."""
    if not path.is_file():
        return Manifest()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise InputError(f"invalid manifest format in {path}")
    entries: dict[str, ManifestEntry] = {}
    for sha, row in raw.items():
        if not isinstance(row, dict):
            continue
        digest = _normalize_sha256(str(sha))
        entries[digest] = ManifestEntry(
            sha256=digest,
            size=int(row.get("size") or 0),
            sha1=str(row.get("sha1") or ""),
            md5=str(row.get("md5") or ""),
            locations=tuple(str(loc) for loc in (row.get("locations") or ())),
        )
    return Manifest(entries)


def save_manifest(path: Path, manifest: Manifest) -> None:
    """Atomically write manifest.json via temp file in .pkit/ + fsync + os.replace()."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".manifest.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def locked_manifest(
    manifest_path: Path,
    *,
    cas_dir: Path | None = None,
) -> Iterator[Manifest]:
    """Load manifest under an exclusive fcntl.flock; caller saves or relies on yield."""
    lock_dir = cas_dir if cas_dir is not None else manifest_path.parent
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / ".lock"
    with lock_path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield load_manifest(manifest_path)
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
