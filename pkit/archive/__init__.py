"""Personal archive manager: CAS + symlinks locally, .pkit/manifest.json for locations.

Three layers, three truths:
  git              names, directory layout, history (symlinks are committed)
  filesystem       local content presence (.git/pkit-archive objects)
  .pkit/manifest   content identity (hashes, size) + remote locations

Every command takes a tree path and works on the CAS links under it; a
single file, a CAS path, a bare sha256 hex, or a "sha256:<hex>" id addresses
one record. Library only: results are dataclasses, failures raise typed
exceptions.
"""

import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from pkit.archive import rclone as rclone_backend
from pkit.archive import wayback as wayback_backend
from pkit.archive.cas import (
    Entry,
    Hashes,
    abs_path,
    cas_path,
    find_cas,
    hash_file,
    ingest,
    is_hash,
    link_hash,
    make_link,
    set_readonly,
    walk_files,
)
from pkit.archive.errors import ArchiveError, InputError, TransientError
from pkit.archive.manifest import (
    ManifestEntry,
    find_manifest,
    hashes_of,
    load_manifest,
    locked_manifest,
    save_manifest,
)
from pkit.archive.remote import WAYBACK, RemoteFile, Status, selects, split_wayback
from pkit.lib import config
from pkit.lib.http import HttpClient
from pkit.wayback.client import WaybackClient

__all__ = [
    "AddResult",
    "ArchiveError",
    "Check",
    "CopyResult",
    "DropResult",
    "FixResult",
    "ForgetResult",
    "GetResult",
    "InputError",
    "ManifestEntry",
    "MatchResult",
    "TransientError",
    "VerifyResult",
    "add",
    "copy",
    "drop",
    "find",
    "fix",
    "forget",
    "get",
    "match",
    "remove_location",
    "verify",
]

_VALID_SORTS = frozenset({"id", "-id", "size", "-size"})


@dataclass(frozen=True)
class AddResult:
    added: int
    relinked: int
    skipped: int


@dataclass(frozen=True)
class FixResult:
    relinked: int
    permissions: int
    missing: tuple[str, ...]


@dataclass(frozen=True)
class DropResult:
    record_id: str
    location: str


@dataclass(frozen=True)
class ForgetResult:
    forgotten: tuple[str, ...]
    kept: tuple[str, ...]


@dataclass(frozen=True)
class MatchResult:
    matched: int
    unknown: int
    no_hash: int


@dataclass(frozen=True)
class CopyResult:
    copied: int
    present: int
    locations: tuple[str, ...]


@dataclass(frozen=True)
class Check:
    location: str
    status: Status


@dataclass(frozen=True)
class VerifyResult:
    record_id: str
    checks: tuple[Check, ...]

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(check.status == "ok" for check in self.checks)


@dataclass(frozen=True)
class GetResult:
    record_id: str
    location: str
    path: str


def _wayback_url() -> str:
    """The configured public base URL for wayback capture links."""
    return config.resolve(config.load(), "archive", {"wayback_url": ""})["wayback_url"]


def _record_ids(value: str | Path) -> tuple[str, ...]:
    """Resolve an input to record ids ('sha256:<hex>'); a tree yields one per CAS link."""
    digest = str(value).removeprefix("sha256:")
    if is_hash(digest):
        return (f"sha256:{digest}",)
    path = abs_path(value)
    named = link_hash(path) or (path.name if is_hash(path.name) else None)
    if named:
        return (f"sha256:{named}",)
    if path.is_dir() and not path.is_symlink():
        found = {named for item in walk_files(path) if (named := link_hash(item)) is not None}
        return tuple(f"sha256:{item}" for item in sorted(found))
    raise InputError(f"cannot resolve a content hash from {value}")


def _has_location(entry: ManifestEntry, prefix: str, cutoff: str | None) -> bool:
    """True when the entry carries a location starting with prefix (and older than cutoff)."""
    for item in entry.locations:
        if not item.startswith(prefix):
            continue
        if cutoff is None:
            return True
        if not item.startswith(WAYBACK):
            continue
        try:
            timestamp, _ = split_wayback(item)
        except InputError:
            continue
        if timestamp < cutoff:
            return True
    return False


def _list_remote(remote: str, *, client: WaybackClient | None = None) -> Sequence[RemoteFile]:
    if remote.startswith(WAYBACK):
        return wayback_backend.list_wayback(
            remote.removeprefix(WAYBACK), base_url=_wayback_url(), client=client
        )
    return rclone_backend.list_remote(remote)


def _verify_location(
    location: str, want: Hashes, *, client: WaybackClient | None = None
) -> Status:
    if location.startswith(WAYBACK):
        return wayback_backend.verify_wayback(location, want, client=client)
    return rclone_backend.verify_location(location, want)


def _fetch_location(
    location: str,
    dest: Path,
    *,
    client: WaybackClient | None = None,
    http: HttpClient | None = None,
    progress: bool | None = None,
) -> None:
    if location.startswith(WAYBACK):
        wayback_backend.fetch_wayback(
            location, dest, client=client, http=http, progress=progress, resume=True
        )
    else:
        rclone_backend.fetch_location(location, dest)


def add(
    path: str | Path,
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> AddResult:
    """Move content into the CAS, leave relative symlinks, register in manifest.json."""
    root = abs_path(path)
    cas = find_cas(root, cas_dir)
    mpath = find_manifest(root, cas_dir=cas, manifest_path=manifest_path)
    pkit_dir = mpath.parent
    if root == cas or cas in root.parents:
        raise InputError(f"cannot add files inside the CAS directory: {root}")
    if root == pkit_dir or pkit_dir in root.parents:
        raise InputError(f"cannot add files inside the .pkit directory: {root}")

    added = relinked = skipped = 0
    dirty = False
    with locked_manifest(mpath, cas_dir=cas) as manifest:
        try:
            for item in walk_files(root):
                named = link_hash(item)
                if item.is_symlink():
                    obj = cas_path(cas, named) if named else None
                    if obj is None or not obj.exists():
                        skipped += 1
                        continue
                    stored = manifest.get(named)
                    stale = stored is None or not (stored.sha256 and stored.sha1 and stored.md5)
                    if stale:
                        manifest.upsert(hash_file(obj), obj.stat().st_size)
                        dirty = True
                    if make_link(item, obj):
                        relinked += 1
                    continue
                size = item.stat().st_size
                hashes = hash_file(item)
                obj = ingest(item, cas, hashes)
                make_link(item, obj)
                manifest.upsert(hashes, size)
                dirty = True
                added += 1
        finally:
            if dirty:
                save_manifest(mpath, manifest)
    return AddResult(added=added, relinked=relinked, skipped=skipped)


def fix(path: str | Path, *, cas_dir: str | Path | None = None) -> FixResult:
    """Re-point CAS symlinks at the current root and re-assert object perms."""
    root = abs_path(path)
    cas = find_cas(root, cas_dir)
    relinked = permissions = 0
    missing: list[str] = []
    for item in walk_files(root):
        named = link_hash(item)
        if named is None:
            continue
        obj = cas_path(cas, named)
        if not obj.exists():
            missing.append(str(item))
            continue
        if make_link(item, obj):
            relinked += 1
        if set_readonly(obj):
            permissions += 1
    return FixResult(relinked=relinked, permissions=permissions, missing=tuple(missing))


def drop(
    path: str | Path,
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> tuple[DropResult, ...]:
    """Delete local objects after proving one remote copy still exists."""
    target = abs_path(path)
    cas = find_cas(target, cas_dir)
    mpath = find_manifest(target, cas_dir=cas, manifest_path=manifest_path)
    manifest = load_manifest(mpath)
    results: list[DropResult] = []
    wb_client: WaybackClient | None = None

    for record_id in _record_ids(path):
        obj = cas_path(cas, record_id.removeprefix("sha256:"))
        if not obj.exists():
            raise InputError(f"no local copy of {record_id}")
        entry = manifest.require(record_id)
        if not entry.locations:
            raise ArchiveError(f"{record_id} has no remote copy; refusing to drop")
        hashes = hashes_of(entry)
        transient: TransientError | None = None
        last_error: ArchiveError | None = None
        checked = False
        for location in entry.locations:
            if location.startswith(WAYBACK) and wb_client is None:
                wb_client = WaybackClient()
            try:
                status = _verify_location(location, hashes, client=wb_client)
            except TransientError as exc:
                transient = exc
                continue
            except ArchiveError as exc:
                last_error = exc
                continue
            checked = True
            if status == "ok":
                obj.unlink()
                results.append(DropResult(record_id=record_id, location=location))
                break
        else:
            if transient is not None:
                raise transient
            if not checked and last_error is not None:
                raise last_error
            raise ArchiveError(f"no remote copy of {record_id} verified; refusing to drop")
    return tuple(results)


def forget(
    path: str | Path,
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> ForgetResult:
    """Delete manifest entries for dangling links. Refuses while the object exists."""
    root = abs_path(path)
    cas = find_cas(root, cas_dir)
    mpath = find_manifest(root, cas_dir=cas, manifest_path=manifest_path)
    forgotten: set[str] = set()
    kept: list[str] = []
    with locked_manifest(mpath, cas_dir=cas) as manifest:
        for item in walk_files(root):
            named = link_hash(item)
            if named is None:
                continue
            if cas_path(cas, named).exists():
                kept.append(str(item))
                continue
            record_id = f"sha256:{named}"
            if manifest.delete(record_id):
                forgotten.add(record_id)
        if forgotten:
            save_manifest(mpath, manifest)
    return ForgetResult(forgotten=tuple(sorted(forgotten)), kept=tuple(kept))


def match(
    remote: str,
    *,
    manifest_path: str | Path | None = None,
) -> MatchResult:
    """Register remote copies of known content. One listing, no transfer."""
    mpath = find_manifest(manifest_path=manifest_path)
    wb_client = WaybackClient() if remote.startswith(WAYBACK) else None
    matched = unknown = no_hash = 0
    with locked_manifest(mpath) as manifest:
        index = manifest.hash_index()
        for item in _list_remote(remote, client=wb_client):
            if not item.hashes:
                no_hash += 1
                continue
            ids = {index[token] for token in item.hashes if token in index}
            if not ids:
                unknown += 1
                continue
            for record_id in sorted(ids):
                manifest.register(record_id, [item.location])
                matched += 1
        if matched:
            save_manifest(mpath, manifest)
    return MatchResult(matched=matched, unknown=unknown, no_hash=no_hash)


def _copy_entries(root: Path, cas: Path, manifest) -> list[Entry]:
    """Every present CAS link under root, named relative to the tree base."""
    base = root if root.is_dir() and not root.is_symlink() else root.parent
    entries: list[Entry] = []
    for item in walk_files(root):
        named = link_hash(item)
        if named is None or not cas_path(cas, named).exists():
            continue
        entry = manifest.require(named)
        entries.append(
            Entry(
                path=item,
                relpath=Path(os.path.relpath(item, base)).as_posix(),
                size=entry.size,
                hashes=hashes_of(entry),
            )
        )
    return entries


def copy(
    path: str | Path,
    remote: str,
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> CopyResult:
    """Check the destination, transfer only what is missing, register results."""
    root = abs_path(path)
    cas = find_cas(root, cas_dir)
    mpath = find_manifest(root, cas_dir=cas, manifest_path=manifest_path)
    wb_client = WaybackClient() if remote.startswith(WAYBACK) else None

    with locked_manifest(mpath, cas_dir=cas) as manifest:
        entries = _copy_entries(root, cas, manifest)
        present = {token for item in _list_remote(remote, client=wb_client) for token in item.hashes}
        missing = [entry for entry in entries if not set(entry.hashes.identifiers) & present]
        wanted = {
            token: entry.hashes.record_id
            for entry in missing
            for token in entry.hashes.identifiers
        }
        registered: set[str] = set()
        dirty = False
        try:
            if remote.startswith(WAYBACK):
                uploaded = wayback_backend.copy_wayback(
                    remote.removeprefix(WAYBACK),
                    missing,
                    base_url=_wayback_url(),
                    client=wb_client,
                )
            else:
                uploaded = iter(rclone_backend.copy_to_remote(remote, root, missing))
            for item in uploaded:
                ids = {wanted[token] for token in item.hashes if token in wanted}
                for record_id in sorted(ids):
                    manifest.register(record_id, [item.location])
                    registered.add(item.location)
                    dirty = True
        finally:
            if dirty:
                save_manifest(mpath, manifest)
    return CopyResult(
        copied=len(missing),
        present=len(entries) - len(missing),
        locations=tuple(sorted(registered)),
    )


def verify(
    path: str | Path,
    remotes: Sequence[str] = (),
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> tuple[VerifyResult, ...]:
    """Check content against local and remote copies without taking any lock."""
    record_ids = _record_ids(path)
    target = abs_path(path)
    try:
        cas = find_cas(target, cas_dir)
    except InputError:
        cas = None
    mpath = find_manifest(
        None if is_hash(str(path).removeprefix("sha256:")) else target,
        cas_dir=cas_dir,
        manifest_path=manifest_path,
    )
    manifest = load_manifest(mpath)
    url = _wayback_url()
    wb_client: WaybackClient | None = None
    results: list[VerifyResult] = []
    wanted = [item for item in remotes if item != "local"]

    for record_id in record_ids:
        entry = manifest.require(record_id)
        hashes = hashes_of(entry)
        checks: list[Check] = []
        if not remotes or "local" in remotes:
            if cas is None:
                local_status: Status = "unknown"
            else:
                obj = cas_path(cas, hashes.sha256)
                if not obj.exists():
                    local_status = "missing"
                else:
                    local_status = (
                        "ok" if hash_file(obj).sha256 == hashes.sha256 else "mismatch"
                    )
            checks.append(Check(location="local", status=local_status))
        for location in entry.locations:
            if remotes and not any(selects(location, item, url) for item in wanted):
                continue
            if location.startswith(WAYBACK) and wb_client is None:
                wb_client = WaybackClient()
            checks.append(
                Check(
                    location=location,
                    status=_verify_location(location, hashes, client=wb_client),
                )
            )
        results.append(VerifyResult(record_id=record_id, checks=tuple(checks)))
    return tuple(results)


def _get_wanted(path: str | Path, target: Path, *, is_tree: bool) -> list[tuple[Path, str]]:
    """The (tree item, record id) pairs one get call restores."""
    if not is_tree:
        return [(target, _record_ids(path)[0])]
    return [
        (item, f"sha256:{named}")
        for item in walk_files(target)
        if (named := link_hash(item)) is not None
    ]


def _get_linkable(path: str | Path, target: Path, cas: Path, *, is_tree: bool) -> bool:
    """Whether the target carries a tree link that get may repair."""
    return is_tree or (
        not is_hash(str(path).removeprefix("sha256:"))
        and cas not in target.parents
        and target != cas
    )


def _get_locations(
    entry: ManifestEntry,
    remote: str | None,
    url: str,
    hashes: Hashes,
    *,
    wb_client: WaybackClient | None = None,
) -> list[str]:
    """Recorded copies matching remote, or the remote's listing as fallback."""
    candidates = [
        location
        for location in entry.locations
        if remote is None or selects(location, remote, url)
    ]
    if candidates or remote is None:
        return candidates
    return [
        item.location
        for item in _list_remote(remote, client=wb_client)
        if set(item.hashes) & set(hashes.identifiers)
    ]


def _local_result(
    record_id: str, item: Path, obj: Path, *, linkable: bool, location: str = "local"
) -> GetResult:
    if linkable and (not item.exists() or item.is_symlink()):
        make_link(item, obj)
    return GetResult(record_id=record_id, location=location, path=str(obj))


def _fetch_candidate(
    location: str,
    hashes: Hashes,
    cas: Path,
    progress: bool | None,
    *,
    wb_client: WaybackClient | None = None,
    http: HttpClient | None = None,
) -> bool:
    """Download one location into <cas>/tmp/<sha256>.part and ingest on verified hash."""
    part = cas / "tmp" / f"{hashes.sha256}.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    try:
        _fetch_location(location, part, client=wb_client, http=http, progress=progress)
    except TransientError:
        raise
    except ArchiveError:
        part.unlink(missing_ok=True)
        return False
    if not part.exists() or hash_file(part).sha256 != hashes.sha256:
        part.unlink(missing_ok=True)
        return False
    ingest(part, cas, hashes)
    return True


def get(
    path: str | Path,
    remote: str | None = None,
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
    progress: bool | None = None,
) -> tuple[GetResult, ...]:
    """Restore local objects from remote copies, verifying the bytes."""
    target = abs_path(path)
    cas = find_cas(target, cas_dir)
    mpath = find_manifest(
        None if is_hash(str(path).removeprefix("sha256:")) else target,
        cas_dir=cas,
        manifest_path=manifest_path,
    )
    is_tree = target.is_dir() and not target.is_symlink()
    wanted = _get_wanted(path, target, is_tree=is_tree)
    linkable = _get_linkable(path, target, cas, is_tree=is_tree)
    url = _wayback_url()
    manifest = load_manifest(mpath)

    wb_client: WaybackClient | None = None
    http_client: HttpClient | None = None
    results: list[GetResult] = []
    discovered: list[tuple[str, str]] = []

    for item, record_id in wanted:
        entry = manifest.require(record_id)
        hashes = hashes_of(entry)
        obj = cas_path(cas, hashes.sha256)
        if obj.exists():
            results.append(_local_result(record_id, item, obj, linkable=linkable))
            continue

        if remote and remote.startswith(WAYBACK) and wb_client is None:
            wb_client = WaybackClient()
        transient: TransientError | None = None
        for location in _get_locations(entry, remote, url, hashes, wb_client=wb_client):
            if location.startswith(WAYBACK):
                if wb_client is None:
                    wb_client = WaybackClient()
                if http_client is None:
                    http_client = HttpClient(worker_proxy=wb_client.worker_proxy)
            try:
                fetched = _fetch_candidate(
                    location,
                    hashes,
                    cas,
                    progress,
                    wb_client=wb_client,
                    http=http_client,
                )
            except TransientError as exc:
                transient = exc
                continue
            if not fetched:
                continue
            if location not in entry.locations:
                discovered.append((record_id, location))
            results.append(
                _local_result(record_id, item, obj, linkable=linkable, location=location)
            )
            break
        else:
            if transient is not None:
                raise transient
            raise ArchiveError(f"no remote copy of {record_id} could be fetched and verified")

    if discovered:
        with locked_manifest(mpath, cas_dir=cas) as locked:
            for record_id, location in discovered:
                locked.register(record_id, [location])
            save_manifest(mpath, locked)

    return tuple(results)


def remove_location(
    path: str | Path,
    location: str,
    *,
    manifest_path: str | Path | None = None,
) -> tuple[ManifestEntry, ...]:
    """Drop one recorded remote copy after a verify report."""
    target = None if is_hash(str(path).removeprefix("sha256:")) else abs_path(path)
    mpath = find_manifest(target, manifest_path=manifest_path)
    updated: list[ManifestEntry] = []
    with locked_manifest(mpath) as manifest:
        for record_id in _record_ids(path):
            updated.append(manifest.remove_location(record_id, location))
        if updated:
            save_manifest(mpath, manifest)
    return tuple(updated)


def find(
    path: str | Path | None = None,
    *,
    location: str | None = None,
    days: float | None = None,
    sort: str = "id",
    limit: int | None = None,
    offset: int = 0,
    manifest_path: str | Path | None = None,
) -> tuple[ManifestEntry, ...]:
    """List manifest entries: a path's ids, or the whole manifest, filtered."""
    if sort not in _VALID_SORTS:
        raise ValueError(f"invalid sort {sort!r}; choose from id, -id, size, -size")
    if days is not None and location is None:
        location = WAYBACK
    cutoff = (
        None
        if days is None
        else time.strftime("%Y%m%d%H%M%S", time.gmtime(time.time() - days * 86400))
    )
    anchor = (
        None
        if path is None or is_hash(str(path).removeprefix("sha256:"))
        else abs_path(path)
    )
    mpath = find_manifest(anchor, manifest_path=manifest_path)
    manifest = load_manifest(mpath)
    wanted = set(_record_ids(path)) if path is not None else None

    found = [
        entry
        for entry in manifest
        if (wanted is None or entry.id in wanted)
        and (location is None or _has_location(entry, location, cutoff))
    ]
    descending = sort.startswith("-")
    key_name = sort.lstrip("-")
    if key_name == "size":
        found.sort(key=lambda e: (e.size, e.id), reverse=descending)
    else:
        found.sort(key=lambda e: e.id, reverse=descending)

    end = None if limit is None else offset + limit
    return tuple(found[offset:end])
