"""Personal archive manager: CAS + symlinks locally, a repo-local manifest.

Three layers, three truths:
  git         names, directory layout, history (symlinks and .pkit are committed)
  filesystem  local content presence (.git/pkit-archive objects)
  manifest    content identity (hashes, sizes) + remote locations
              (.pkit/manifest.json — plain JSON, no database)

Every command takes a tree path and works on the CAS links under it; a
single file, a CAS path or a "sha256:<hex>" id addresses one record.
Library only: results are dataclasses, failures raise the shared error
types (ValueError, ArchiveError, pkit.lib.TransientError).
"""

import os
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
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
from pkit.archive.errors import ArchiveError
from pkit.archive.manifest import (
    MANIFEST_DIRNAME,
    ManifestEntry,
    find_manifest,
    flock,
    flush,
    load,
    locked,
    register,
)
from pkit.archive.remote import WAYBACK, RemoteFile, Status, selects, split_wayback
from pkit.lib import config
from pkit.lib.errors import PkitError, TransientError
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
    "ManifestEntry",
    "MatchResult",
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


class _Clients:
    """The wayback/http pair for one command call, built on first need.

    One WaybackClient and one HttpClient serve the whole call (never one
    per location); the HttpClient shares the wayback client's worker
    proxy but not its SPN2 Authorization headers — the host rewrite
    happens per fetch.
    """

    def __init__(self) -> None:
        self.wayback: WaybackClient | None = None
        self.http: HttpClient | None = None

    def pair(self) -> tuple[WaybackClient, HttpClient]:
        if self.wayback is None:
            self.wayback = WaybackClient()
        if self.http is None:
            self.http = HttpClient(worker_proxy=self.wayback.worker_proxy)
        return self.wayback, self.http


def _entry_for(entries: dict[str, ManifestEntry], record_id: str) -> ManifestEntry:
    """Fetch one manifest entry or raise ValueError pointing at the missing step."""
    entry = entries.get(record_id.removeprefix("sha256:"))
    if entry is None:
        raise ValueError(f"no file record for {record_id}; run add first")
    return entry


def _hashes_of(entry: ManifestEntry) -> Hashes:
    """The hash set of one entry (the key is the sha256 fallback)."""
    return Hashes(sha256=entry.sha256, sha1=entry.sha1, md5=entry.md5)


def _record_ids(value: str | Path) -> tuple[str, ...]:
    """Resolve an input to record ids; a tree yields one per CAS link.

    A hash id, a CAS object path or a single link is one id. A tree with
    no CAS links resolves to nothing; an unresolvable input raises.
    """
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
    raise ValueError(f"cannot resolve a content hash from {value}")


def _has_location(entry: ManifestEntry, prefix: str, cutoff: str | None) -> bool:
    """True when the entry carries a location starting with prefix — an
    old enough wayback capture when a cutoff is given (timestamps sort
    lexicographically; a malformed location is skipped, not fatal)."""
    for item in entry.locations:
        if not item.startswith(prefix):
            continue
        if cutoff is None:
            return True
        if not item.startswith(WAYBACK):
            continue
        try:
            timestamp, _ = split_wayback(item)
        except ValueError:
            continue
        if timestamp < cutoff:
            return True
    return False


def add(
    path: str | Path, *, manifest_path: str | Path | None = None, cas_dir: str | Path | None = None
) -> AddResult:
    """Move content into the CAS, leave relative symlinks, register content.

    Foreign symlinks are never followed. Already-linked content is only
    re-registered when missing from the manifest (and re-pointed if the
    CAS moved); re-registration keeps the recorded locations. The
    manifest updates in memory and writes once at the end — and even
    when a later file fails, so no ingested object is left unrecorded.
    """
    root = abs_path(path)
    cas = find_cas(root, cas_dir)
    mpath = find_manifest(root, cas_dir=cas_dir, manifest_path=manifest_path)
    if root == cas or cas in root.parents:
        raise ValueError(f"cannot add files inside the CAS directory: {root}")
    if mpath.parent.name == MANIFEST_DIRNAME:
        pkit_dir = mpath.parent
        if root == pkit_dir or pkit_dir in root.parents:
            raise ValueError(f"cannot add files inside {pkit_dir}")
    added = relinked = skipped = 0
    with locked(cas):
        entries = load(mpath)
        try:
            for item in walk_files(root):
                named = link_hash(item)
                if item.is_symlink():
                    if named is None or not cas_path(cas, named).exists():
                        skipped += 1
                        continue
                    obj = cas_path(cas, named)
                    stored = entries.get(named)
                    if stored is None or not (stored.sha256 and stored.sha1 and stored.md5):
                        hashes = hash_file(obj)
                        kept = stored.locations if stored else ()
                        entries[named] = replace(
                            ManifestEntry.of(hashes, obj.stat().st_size), locations=kept
                        )
                    if make_link(item, obj):
                        relinked += 1
                    continue
                size = item.stat().st_size
                hashes = hash_file(item)
                obj = ingest(item, cas, hashes)
                make_link(item, obj)
                entries[hashes.sha256] = ManifestEntry.of(hashes, size)
                added += 1
        finally:
            flush(mpath, entries)
    return AddResult(added=added, relinked=relinked, skipped=skipped)


def fix(path: str | Path, *, cas_dir: str | Path | None = None) -> FixResult:
    """Re-point CAS symlinks at the current root and re-assert object perms.

    Pure filesystem: no manifest, no network. Dangling links are reported.
    """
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


def _verify_one(location: str, want: Hashes, clients: _Clients) -> Status:
    """Verify one recorded location through its backend (rclone or wayback)."""
    if location.startswith(WAYBACK):
        client, _ = clients.pair()
        return wayback_backend.verify_wayback(client, location, want)
    return rclone_backend.verify_location(location, want)


def drop(
    path: str | Path,
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> tuple[DropResult, ...]:
    """Delete local objects after proving one remote copy still exists.

    A tree path drops every CAS link under it; the first refusal wins and
    already-dropped objects stay dropped. The symlinks are left dangling:
    they remember the name and the hash.
    """
    cas = find_cas(abs_path(path), cas_dir)
    mpath = find_manifest(abs_path(path), cas_dir=cas_dir, manifest_path=manifest_path)
    entries = load(mpath)
    results: list[DropResult] = []
    clients = _Clients()
    for record_id in _record_ids(path):
        obj = cas_path(cas, record_id.removeprefix("sha256:"))
        if not obj.exists():
            raise ValueError(f"no local copy of {record_id}")
        entry = _entry_for(entries, record_id)
        if not entry.locations:
            raise ArchiveError(f"{record_id} has no remote copy; refusing to drop")
        hashes = _hashes_of(entry)
        transient: TransientError | None = None
        last_error: Exception | None = None
        checked = False
        for location in entry.locations:
            try:
                status = _verify_one(location, hashes, clients)
            except TransientError as exc:
                transient = exc
                continue
            except (ValueError, OSError, PkitError) as exc:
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
    mpath = find_manifest(root, cas_dir=cas_dir, manifest_path=manifest_path)
    forgotten: set[str] = set()
    kept: list[str] = []
    with locked(cas):
        entries = load(mpath)
        for item in walk_files(root):
            named = link_hash(item)
            if named is None:
                continue
            if cas_path(cas, named).exists():
                kept.append(str(item))
                continue
            if named in entries:
                del entries[named]
                forgotten.add(f"sha256:{named}")
        flush(mpath, entries)
    return ForgetResult(forgotten=tuple(sorted(forgotten)), kept=tuple(kept))


def _list_destination(
    remote: str, *, url: str, client: WaybackClient | None
) -> tuple[Sequence, WaybackClient | None]:
    """One listing of a destination remote; the wayback client comes back for reuse."""
    if remote.startswith(WAYBACK):
        if client is None:
            client = WaybackClient()
        return wayback_backend.list_wayback(
            remote.removeprefix(WAYBACK), base_url=url, client=client
        ), client
    return rclone_backend.list_remote(remote), client


def match(
    remote: str,
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> MatchResult:
    """Register remote copies of known content. One listing, no transfer.

    The manifest updates in memory and writes once at the end.
    """
    start = Path.cwd()
    mpath = find_manifest(start, cas_dir=cas_dir, manifest_path=manifest_path)
    cas = find_cas(start, cas_dir)
    url = _wayback_url()
    with locked(cas):
        entries = load(mpath)
        index = _hash_index(entries)
        matched = unknown = no_hash = 0
        items, _ = _list_destination(remote, url=url, client=None)
        for item in items:
            if not item.hashes:
                no_hash += 1
                continue
            ids = {index[token] for token in item.hashes if token in index}
            if not ids:
                unknown += 1
                continue
            for sha in sorted(ids):
                register(entries, sha, [item.location])
                matched += 1
        flush(mpath, entries)
    return MatchResult(matched=matched, unknown=unknown, no_hash=no_hash)


def _hash_index(entries: dict[str, ManifestEntry]) -> dict[str, str]:
    """Every known hash token mapped to its sha256 key (one pass, O(1) lookup)."""
    index: dict[str, str] = {}
    for sha, entry in entries.items():
        for algo, value in (("sha256", sha), ("sha1", entry.sha1), ("md5", entry.md5)):
            if value:
                index[f"{algo}:{value}"] = sha
    return index


def _copy_entries(root: Path, cas: Path, entries: dict[str, ManifestEntry]) -> list[Entry]:
    """Every present CAS link under root, named relative to the tree base."""
    base = root if root.is_dir() and not root.is_symlink() else root.parent
    out: list[Entry] = []
    for item in walk_files(root):
        named = link_hash(item)
        if named is None or not cas_path(cas, named).exists():
            continue
        entry = entries.get(named)
        if entry is None:
            continue
        out.append(
            Entry(
                path=item,
                relpath=Path(os.path.relpath(item, base)).as_posix(),
                size=entry.size,
                hashes=_hashes_of(entry),
            )
        )
    return out


def copy(
    path: str | Path,
    remote: str,
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> CopyResult:
    """Check the destination, transfer only what is missing, register results.

    Content is uploaded under its meaningful tree names, never hash names.
    Run add first: copy operates on CAS links whose object is present.
    Completed uploads are flushed even when the batch dies mid-way. The
    .lock is held only around the manifest update, so concurrent copies
    never serialize their transfers.
    """
    root = abs_path(path)
    cas = find_cas(root, cas_dir)
    mpath = find_manifest(root, cas_dir=cas_dir, manifest_path=manifest_path)
    url = _wayback_url()
    entries = load(mpath)
    wanted_entries = _copy_entries(root, cas, entries)
    items, client = _list_destination(remote, url=url, client=None)
    present = {token for item in items for token in item.hashes}
    missing = [entry for entry in wanted_entries if not set(entry.hashes.identifiers) & present]
    wanted = {token: entry.hashes.sha256 for entry in missing for token in entry.hashes.identifiers}
    landed: list[RemoteFile] = []
    try:
        transfers = (
            wayback_backend.copy_wayback(
                remote.removeprefix(WAYBACK),
                root,
                missing,
                base_url=url,
                client=client or WaybackClient(),
            )
            if remote.startswith(WAYBACK)
            else rclone_backend.copy_to_remote(remote, root, missing)
        )
        landed.extend(transfers)  # drives the uploads; each yield is one landed copy
    finally:
        _register_locations(mpath, cas, _copy_landings(landed, wanted))
    return CopyResult(
        copied=len(missing),
        present=len(wanted_entries) - len(missing),
        locations=tuple(sorted({location for _, location in _copy_landings(landed, wanted)})),
    )


def _copy_landings(
    landed: Sequence[RemoteFile], wanted: Mapping[str, str]
) -> list[tuple[str, str]]:
    """(sha256, location) pairs of landed copies that were wanted content."""
    return [
        (sha, item.location)
        for item in landed
        for sha in sorted({wanted[token] for token in item.hashes if token in wanted})
    ]


def verify(
    path: str | Path,
    remotes: Sequence[str] = (),
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> tuple[VerifyResult, ...]:
    """Check content against local and remote copies. Reports, never prunes.

    A tree path checks every CAS link under it, one result per record.
    Works with no local file: the hash comes from a dangling link, a CAS
    object name or the record id. "local" is a pseudo-location. The
    manifest is read without a lock, so sweeps run in parallel.
    """
    record_ids = _record_ids(path)
    try:
        cas = find_cas(abs_path(path), cas_dir)
    except ValueError:
        cas = None
    url = _wayback_url()
    mpath = find_manifest(abs_path(path), cas_dir=cas_dir, manifest_path=manifest_path)
    entries = load(mpath)
    results: list[VerifyResult] = []
    clients = _Clients()
    for record_id in record_ids:
        entry = _entry_for(entries, record_id)
        hashes = _hashes_of(entry)
        checks: list[Check] = []
        if not remotes or "local" in remotes:
            if cas is None:
                local_status: Status = "unknown"
            else:
                obj = cas_path(cas, entry.sha256)
                if not obj.exists():
                    local_status = "missing"
                else:
                    local_status = "ok" if hash_file(obj).sha256 == entry.sha256 else "mismatch"
            checks.append(Check(location="local", status=local_status))
        wanted = [item for item in remotes if item != "local"]
        for location in entry.locations:
            if remotes and not any(selects(location, item, url) for item in wanted):
                continue
            checks.append(Check(location=location, status=_verify_one(location, hashes, clients)))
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
    entry: ManifestEntry, remote: str | None, url: str, hashes: Hashes, clients: _Clients
) -> list[str]:
    """Recorded copies matching remote, or the remote's listing as fallback."""
    candidates = [
        location for location in entry.locations if remote is None or selects(location, remote, url)
    ]
    if candidates or remote is None:
        return candidates
    if remote.startswith(WAYBACK):
        client, _ = clients.pair()
        items = wayback_backend.list_wayback(
            remote.removeprefix(WAYBACK), base_url=url, client=client
        )
    else:
        items = rclone_backend.list_remote(remote)
    return [item.location for item in items if set(item.hashes) & set(hashes.identifiers)]


def _local_result(
    record_id: str, item: Path, obj: Path, *, linkable: bool, location: str = "local"
) -> GetResult:
    if linkable and (not item.exists() or item.is_symlink()):
        make_link(item, obj)
    return GetResult(record_id=record_id, location=location, path=str(obj))


def _fetch_candidate(location: str, hashes: Hashes, cas: Path, clients: _Clients) -> bool:
    """Download one location into the CAS; False when it does not verify.

    Downloads stage in <cas>/tmp/<sha256>.part and resume from there: a
    TransientError or interrupt keeps the .part for the retry; a
    finished-but-wrong hash deletes it before the next candidate. A
    per-hash lock file serializes jobs chasing the same content while
    the manifest .lock stays free for other hashes.
    """
    tmp = cas / "tmp"
    with flock(tmp / f"{hashes.sha256}.lock"):
        part = tmp / f"{hashes.sha256}.part"
        try:
            if location.startswith(WAYBACK):
                client, http = clients.pair()
                wayback_backend.fetch_wayback(client, http, location, part)
            else:
                rclone_backend.fetch_location(location, part)
        except TransientError:
            raise
        except (ValueError, OSError, PkitError):
            return False
        if not part.exists() or hash_file(part).sha256 != hashes.sha256:
            part.unlink(missing_ok=True)
            return False
        ingest(part, cas, hashes)
        return True


def _restore(
    record_id: str,
    item: Path,
    *,
    entries: dict[str, ManifestEntry],
    cas: Path,
    remote: str | None,
    url: str,
    linkable: bool,
    clients: _Clients,
    landings: list[tuple[str, str]],
) -> GetResult:
    """Restore one record: try each location, register the one that verified."""
    entry = _entry_for(entries, record_id)
    hashes = _hashes_of(entry)
    obj = cas_path(cas, entry.sha256)
    if obj.exists():
        return _local_result(record_id, item, obj, linkable=linkable)

    transient: TransientError | None = None
    for location in _get_locations(entry, remote, url, hashes, clients):
        try:
            fetched = _fetch_candidate(location, hashes, cas, clients)
        except TransientError as exc:
            transient = exc
            continue
        if not fetched:
            continue
        landings.append((entry.sha256, location))
        return _local_result(record_id, item, obj, linkable=linkable, location=location)
    if transient is not None:
        raise transient
    raise ArchiveError(f"no remote copy of {record_id} could be fetched and verified")


def _register_locations(mpath: Path, cas: Path, landings: Iterable[tuple[str, str]]) -> None:
    """Merge fetched locations into the manifest under the write lock.

    Transfers run without .lock; this fresh read-modify-write is the only
    part that holds it, so a concurrent writer's entries survive — and a
    mid-batch death still records what already landed.
    """
    pairs = list(landings)
    if not pairs:
        return
    with locked(cas):
        entries = load(mpath)
        for sha256, location in pairs:
            register(entries, sha256, [location])
        flush(mpath, entries)


def get(
    path: str | Path,
    remote: str | None = None,
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> tuple[GetResult, ...]:
    """Restore local objects from remote copies, verifying the bytes.

    A tree path restores every CAS link under it and re-points the links.
    The manifest resolves addresses; the download itself is the proof. A
    mismatch never reaches the CAS. One client pair serves the whole
    call; progress is the transport's own inline TTY line (silent when
    piped). The .lock is held only for the manifest update, so concurrent
    gets (batch-run --jobs N) never serialize their downloads; locations
    registered during the run are flushed even when a later item fails.
    """
    target = abs_path(path)
    cas = find_cas(target, cas_dir)
    mpath = find_manifest(target, cas_dir=cas_dir, manifest_path=manifest_path)
    is_tree = target.is_dir() and not target.is_symlink()
    wanted = _get_wanted(path, target, is_tree=is_tree)
    # ids and CAS paths have no tree link to repair; tree links and single
    # tree paths are re-pointed at the restored object
    linkable = _get_linkable(path, target, cas, is_tree=is_tree)
    url = _wayback_url()
    clients = _Clients()
    entries = load(mpath)
    results: list[GetResult] = []
    landings: list[tuple[str, str]] = []
    try:
        for item, record_id in wanted:
            results.append(
                _restore(
                    record_id,
                    item,
                    entries=entries,
                    cas=cas,
                    remote=remote,
                    url=url,
                    linkable=linkable,
                    clients=clients,
                    landings=landings,
                )
            )
    finally:
        _register_locations(mpath, cas, landings)
    return tuple(results)


def remove_location(
    path: str | Path,
    location: str,
    *,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> tuple[ManifestEntry, ...]:
    """Drop one recorded remote copy after a verify report."""
    start = abs_path(path)
    mpath = find_manifest(start, cas_dir=cas_dir, manifest_path=manifest_path)
    cas = find_cas(start, cas_dir)
    results: list[ManifestEntry] = []
    with locked(cas):
        entries = load(mpath)
        for record_id in _record_ids(path):
            entry = _entry_for(entries, record_id)
            kept = tuple(item for item in entry.locations if item != location)
            updated = ManifestEntry(
                sha256=entry.sha256,
                size=entry.size,
                sha1=entry.sha1,
                md5=entry.md5,
                locations=kept,
            )
            entries[entry.sha256] = updated
            results.append(updated)
        flush(mpath, entries)
    return tuple(results)


_SORTS = ("id", "-id", "size", "-size")


def find(
    path: str | Path | None = None,
    *,
    location: str | None = None,
    days: float | None = None,
    sort: str = "id",
    limit: int | None = None,
    offset: int = 0,
    manifest_path: str | Path | None = None,
    cas_dir: str | Path | None = None,
) -> tuple[ManifestEntry, ...]:
    """List manifest entries: a path's ids, or the whole manifest, filtered.

    path borrows verify's resolution — a tree (one id per CAS link under
    it), a file, a CAS path or a "sha256:<hex>" id; None means every
    record. location keeps entries carrying one that starts with it (e.g.
    "wayback:", "ia:"); days, with it, keeps only wayback captures older
    than that many days (the CDX index lags; after about a month, look
    again) and implies location="wayback:". sort is id, -id, size or
    -size (default: id); limit and offset page through the results. A
    read-only pass over the manifest — reports, never prunes.
    """
    if sort not in _SORTS:
        raise ValueError(f"unknown sort {sort!r}; use one of {', '.join(_SORTS)}")
    if days is not None and location is None:
        location = WAYBACK
    cutoff = (
        None
        if days is None
        else time.strftime("%Y%m%d%H%M%S", time.gmtime(time.time() - days * 86400))
    )
    wanted = set(_record_ids(path)) if path is not None else None
    start = Path.cwd() if path is None else abs_path(path)
    mpath = find_manifest(start, cas_dir=cas_dir, manifest_path=manifest_path)
    entries = load(mpath)
    found = [
        entry
        for sha, entry in entries.items()
        if wanted is None or f"sha256:{sha}" in wanted
        if location is None or _has_location(entry, location, cutoff)
    ]
    if sort in ("id", "-id"):
        found.sort(key=lambda entry: entry.sha256)
    else:
        found.sort(key=lambda entry: entry.size)
    if sort.startswith("-"):
        found.reverse()
    end = None if limit is None else offset + limit
    return tuple(found[offset:end])
