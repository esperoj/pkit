"""Wayback backend: CDX listing, temporary staging, SPN2 capture, and Range fetch.

Wayback stores snapshots, not paths. A location is a full capture URL with a
timestamp, so the same URL may hold several different contents over time.
Staging (rclone "pkit-archive:") is transport only and is never registered.
"""

import base64
import binascii
from collections.abc import Iterator, Sequence
from pathlib import Path
from urllib.parse import quote

from pkit.archive import rclone as archive_rclone
from pkit.archive.cas import Entry, Hashes
from pkit.archive.errors import ArchiveError, InputError, TransientError
from pkit.archive.remote import WAYBACK, RemoteFile, Status, split_wayback, wayback_location
from pkit.lib.http import HttpClient, HttpError, http_is_transient
from pkit.wayback import client as wayback_client

__all__ = [
    "SAVE_OPTIONS",
    "STAGE_REMOTE",
    "copy_wayback",
    "fetch_wayback",
    "list_wayback",
    "url_for",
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


def url_for(prefix: str, base_url: str, relpath: str) -> str:
    """Public staging URL for a relative tree path."""
    cleaned_base = base_url.rstrip("/")
    if not cleaned_base:
        raise InputError("wayback_url is not configured ([archive] wayback_url)")
    segments = [
        quote(part.strip("/"), safe="/")
        for part in (prefix.strip("/"), relpath)
        if part.strip("/")
    ]
    return "/".join([cleaned_base, *segments])


def _captures(
    client: wayback_client.WaybackClient, url: str, match_type: str
) -> Sequence[wayback_client.CdxCapture]:
    return client.cdx(url, match_type=match_type)


def list_wayback(
    prefix: str,
    *,
    base_url: str = "",
    client: wayback_client.WaybackClient | None = None,
) -> list[RemoteFile]:
    """One CDX prefix query: every 200 capture under the staging URL."""
    wb = client if client is not None else wayback_client.WaybackClient()
    prefix_url = url_for(prefix, base_url, "") + "/"
    oldest: dict[tuple[str, str], str] = {}
    for capture in _captures(wb, prefix_url, "prefix"):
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
    return out


def copy_wayback(
    prefix: str,
    entries: Sequence[Entry],
    *,
    base_url: str = "",
    stage: str = STAGE_REMOTE,
    client: wayback_client.WaybackClient | None = None,
) -> Iterator[RemoteFile]:
    """Stage and capture each missing file, yielding as each one lands."""
    wb = client if client is not None else wayback_client.WaybackClient()
    cleaned_prefix = prefix.strip("/")
    stage_prefix = archive_rclone.location_for(stage, cleaned_prefix)
    for entry in entries:
        target_url = url_for(cleaned_prefix, base_url, entry.relpath)
        archive_rclone.put_file(entry.path, archive_rclone.location_for(stage_prefix, entry.relpath))
        result = wb.save_url(target_url, opts=SAVE_OPTIONS)
        yield RemoteFile(
            location=wayback_location(result.archive_url),
            hashes=entry.hashes.identifiers,
        )


def verify_wayback(
    location: str,
    want: Hashes,
    *,
    client: wayback_client.WaybackClient | None = None,
) -> Status:
    """Compare the CDX digest of one capture. Binary payloads are not rewritten."""
    wb = client if client is not None else wayback_client.WaybackClient()
    timestamp, original = split_wayback(location)
    rows = [row for row in _captures(wb, original, "exact") if row.timestamp == timestamp]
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
    location: str,
    dest: Path,
    *,
    client: wayback_client.WaybackClient | None = None,
    http: HttpClient | None = None,
    progress: bool | None = None,
    resume: bool = True,
) -> None:
    """Download the raw capture payload from the configured host."""
    wb = client if client is not None else wayback_client.WaybackClient()
    downloader = http if http is not None else HttpClient(worker_proxy=wb.worker_proxy)
    url = location.removeprefix(WAYBACK)
    if wb.host != wayback_client.DEFAULT_HOST:
        url = f"https://{wb.host}{url.removeprefix(wayback_client.BASE_URL)}"
    try:
        downloader.download(url, dest, resume=resume, progress=progress)
    except HttpError as exc:
        if http_is_transient(exc):
            raise TransientError(str(exc)) from exc
        raise ArchiveError(str(exc)) from exc
