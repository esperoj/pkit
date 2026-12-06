"""Wayback remote operations: CDX listing, staging, SPN2 capture, fetch.

Wayback stores snapshots, not paths. A location is a full capture URL with
a timestamp, so the same URL may hold several different contents over time.
Staging (rclone "pkit-archive:") is transport only and is never registered.

Destination operations (list_wayback, copy_wayback) need the staging URL
prefix and the public base URL; location operations (verify_wayback,
fetch_wayback) address one recorded capture and need only the clients —
callers construct one WaybackClient / HttpClient per command call and
pass them in, never per location. Errors are the shared model: transient
HTTP failures raise pkit.lib.TransientError, permanent ones ArchiveError.
"""

import base64
import binascii
from collections.abc import Iterator, Sequence
from pathlib import Path
from urllib.parse import quote

from pkit.archive.cas import Entry, Hashes
from pkit.archive.errors import ArchiveError
from pkit.archive.remote import WAYBACK, RemoteFile, Status, split_wayback, wayback_location
from pkit.lib import rclone
from pkit.lib.errors import TransientError
from pkit.lib.http import HttpClient, HttpError, http_is_transient
from pkit.wayback import client as wayback_client

__all__ = [
    "STAGE_REMOTE",
    "copy_wayback",
    "fetch_wayback",
    "list_wayback",
    "verify_wayback",
]

STAGE_REMOTE = "pkit-archive:"
SAVE_OPTIONS = wayback_client.SaveOptions(
    capture_all=False,
    capture_outlinks=False,
    email_result=False,
    force_get=True,
    skip_first_archive=False,
)


def _sha1(digest: str) -> str:
    """CDX digests are base32 SHA1; convert to the hex form we store."""
    try:
        return base64.b32decode(digest.upper()).hex()
    except (binascii.Error, ValueError):
        return ""


def _url_for(prefix: str, relpath: str, base_url: str) -> str:
    """The public staging URL of one relative path under the prefix."""
    if not base_url:
        raise ValueError("wayback_url is not configured ([archive] wayback_url)")
    segments = [quote(part.strip("/"), safe="/") for part in (prefix, relpath) if part.strip("/")]
    return "/".join([base_url.rstrip("/"), *segments])


def list_wayback(
    prefix: str,
    *,
    base_url: str,
    client: wayback_client.WaybackClient,
) -> tuple[RemoteFile, ...]:
    """One CDX prefix query: every 200 capture under the staging URL."""
    prefix_url = _url_for(prefix, "", base_url) + "/"
    oldest: dict[tuple[str, str], str] = {}
    for capture in client.cdx(prefix_url, match_type="prefix"):
        if capture.statuscode != "200" or not capture.digest:
            continue
        sha1 = _sha1(capture.digest)
        if not sha1:
            continue
        key = (sha1, capture.original)
        current = oldest.get(key)
        if current is None or capture.timestamp < current:
            oldest[key] = capture.timestamp
    out = []
    for (sha1, original), timestamp in oldest.items():
        location = wayback_location(f"{wayback_client.BASE_URL}/web/{timestamp}id_/{original}")
        out.append(RemoteFile(location=location, hashes=(f"sha1:{sha1}",)))
    return tuple(out)


def copy_wayback(
    prefix: str,
    root: Path,
    entries: Sequence[Entry],
    *,
    base_url: str,
    client: wayback_client.WaybackClient,
    stage: str = STAGE_REMOTE,
) -> Iterator[RemoteFile]:
    """Stage and capture each missing file, yielding as each one lands."""
    if ":" not in stage:
        raise ValueError(f"not an rclone staging remote: {stage!r}")
    for entry in entries:
        target_url = _url_for(prefix, entry.relpath, base_url)
        rclone.copyto(entry.path, _stage_location(stage, prefix, entry.relpath))
        result = client.save_url(target_url, opts=SAVE_OPTIONS)
        yield RemoteFile(
            location=wayback_location(result.archive_url),
            hashes=entry.hashes.identifiers,
        )


def _stage_location(stage: str, prefix: str, relpath: str) -> str:
    """One staging location: stage remote joined with prefix/relpath."""
    joined = "/".join(part.strip("/") for part in (prefix, relpath) if part.strip("/"))
    sep = "" if stage.endswith(":") else "/"
    return f"{stage}{sep}{joined}"


def verify_wayback(
    client: wayback_client.WaybackClient,
    location: str,
    want: Hashes,
) -> Status:
    """Compare the CDX digest of one capture. Binary payloads are not rewritten."""
    timestamp, original = split_wayback(location)
    rows = [row for row in client.cdx(original, match_type="exact") if row.timestamp == timestamp]
    if not rows:
        return "unknown"
    for row in rows:
        if row.statuscode != "200":
            continue
        sha1 = _sha1(row.digest)
        if sha1 and f"sha1:{sha1}" in want.identifiers:
            return "ok"
    return "mismatch"


def fetch_wayback(
    client: wayback_client.WaybackClient,
    http: HttpClient,
    location: str,
    dest: Path,
    *,
    resume: bool = True,
    progress: bool | None = None,
) -> None:
    """Download the raw capture payload from the configured host.

    Locations stay canonical; a mirror host replaces the BASE_URL prefix
    for the transfer only. resume keeps a partial dest on disk for the
    next retry (Range resume through the shared HttpClient).
    """
    url = location.removeprefix(WAYBACK)
    if client.host != wayback_client.DEFAULT_HOST:
        url = f"https://{client.host}{url.removeprefix(wayback_client.BASE_URL)}"
    try:
        http.download(url, dest, resume=resume, progress=progress)
    except HttpError as exc:
        if http_is_transient(exc):
            raise TransientError(str(exc)) from exc
        raise ArchiveError(str(exc)) from exc
