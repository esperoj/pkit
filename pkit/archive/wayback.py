"""Wayback backend: CDX listing, temporary staging, SPN2 capture.

Wayback stores snapshots, not paths. A location is a full capture URL with a
timestamp, so the same URL may hold several different contents over time.
Staging (rclone "pkit-archive:") is transport only and is never registered.
"""

import base64
import binascii
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from urllib.parse import quote

from pkit.archive.cas import Entry, Hashes
from pkit.archive.errors import ArchiveError, InputError, TransientError
from pkit.archive.rclone import RcloneBackend
from pkit.archive.remote import WAYBACK, RemoteFile, Status, split_wayback, wayback_location
from pkit.lib import Closeable, Progress
from pkit.lib.http import HttpClient, HttpError
from pkit.wayback import client as wayback_client

__all__ = ["STAGE_REMOTE", "WaybackBackend"]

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


class WaybackBackend(Closeable):
    """One staging URL prefix served by a public base URL."""

    def __init__(
        self,
        prefix: str,
        *,
        base_url: str = "",
        stage: str = STAGE_REMOTE,
        client: wayback_client.WaybackClient | None = None,
        http: HttpClient | None = None,
    ) -> None:
        self.prefix = prefix.strip("/")
        self.base_url = base_url.rstrip("/")
        self.stage = RcloneBackend(RcloneBackend(stage).location(self.prefix))
        # Ownership is captured before the fallback rebinding below: whatever
        # this backend constructs itself, it must also close itself.
        owned = (client is None, http is None)
        self._client = client if client is not None else wayback_client.WaybackClient()
        if http is None:
            # Downloads share the client's worker proxy but never its SPN2
            # Authorization headers; the host rewrite happens per fetch().
            http = HttpClient(worker_proxy=self._client.worker_proxy)
        self._http = http
        self._owned = owned

    def close(self) -> None:
        """Release only the clients this backend created."""
        if self._owned[0]:
            self._client.close()
        if self._owned[1]:
            self._http.close()
        self.stage.close()

    def url_for(self, relpath: str) -> str:
        if not self.base_url:
            raise InputError("wayback_url is not configured ([archive] wayback_url)")
        segments = [
            quote(part.strip("/"), safe="/") for part in (self.prefix, relpath) if part.strip("/")
        ]
        return "/".join([self.base_url, *segments])

    # Sequence, not list: the method named `list` below shadows the builtin
    # inside the class body, so `list[...]` would not resolve as a type here.
    def _captures(self, url: str, match_type: str) -> Sequence[wayback_client.CdxCapture]:
        try:
            return self._client.cdx(url, match_type=match_type)
        except (wayback_client.RateLimitError, wayback_client.JobTimeoutError) as exc:
            raise TransientError(str(exc)) from exc
        except wayback_client.WaybackError as exc:
            raise ArchiveError(str(exc)) from exc

    def list(self) -> Sequence[RemoteFile]:
        """One CDX prefix query: every 200 capture under the staging URL."""
        prefix_url = self.url_for("") + "/"
        oldest: dict[tuple[str, str], str] = {}
        for capture in self._captures(prefix_url, "prefix"):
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

    def copy(self, root: Path, entries: Sequence[Entry]) -> Iterator[RemoteFile]:
        """Stage and capture each missing file, yielding as each one lands."""
        for entry in entries:
            target_url = self.url_for(entry.relpath)
            self.stage.put(entry.path, entry.relpath)
            try:
                result = self._client.save_url(target_url, opts=SAVE_OPTIONS)
            except (wayback_client.RateLimitError, wayback_client.JobTimeoutError) as exc:
                raise TransientError(str(exc)) from exc
            except wayback_client.WaybackError as exc:
                raise ArchiveError(str(exc)) from exc
            yield RemoteFile(
                location=wayback_location(result.archive_url),
                hashes=entry.hashes.identifiers,
            )

    def verify(self, location: str, want: Hashes) -> Status:
        """Compare the CDX digest of one capture. Binary payloads are not rewritten."""
        timestamp, original = split_wayback(location)
        rows = [row for row in self._captures(original, "exact") if row.timestamp == timestamp]
        if not rows:
            return "unknown"
        for row in rows:
            if row.statuscode != "200":
                continue
            sha1 = _sha1(row.digest)
            if sha1 and f"sha1:{sha1}" in want.identifiers:
                return "ok"
        return "mismatch"

    def fetch(
        self, location: str, dest: Path, *, progress: Callable[[Progress], None] | None = None
    ) -> None:
        """Download the raw capture payload from the configured host.

        Locations stay canonical; a mirror host replaces the BASE_URL
        prefix for the transfer only (aria2c when available; see http).
        """
        url = location.removeprefix(WAYBACK)
        if self._client.host != wayback_client.DEFAULT_HOST:
            url = f"https://{self._client.host}{url.removeprefix(wayback_client.BASE_URL)}"
        try:
            self._http.download(url, dest, progress=progress)
        except HttpError as exc:
            if exc.status_code is None or exc.status_code == 429 or exc.status_code >= 500:
                raise TransientError(str(exc)) from exc
            raise ArchiveError(str(exc)) from exc
