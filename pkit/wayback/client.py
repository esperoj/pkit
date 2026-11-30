"""Wayback Machine SDK client.

This module is library-only. It should not know stdout/stderr or exit codes.
Success returns structured dataclasses; failure raises typed exceptions.
All HTTP goes through pkit.lib.http so the whole toolkit shares one
session, timeout and error type. URL rewriting is delegated to the
HttpClient and composes: an opt-in mirror host ([wayback] host) rewrites
web.archive.org onto the chosen host, then one transport (worker proxy
or url prefix) carries the rewritten URL. Every URL this client builds
is canonical https://web.archive.org/..., and so are the results it
returns.
"""

import fcntl
import os
import time
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from pkit.lib import Closeable, config
from pkit.lib.http import HttpClient, HttpError

BASE_URL = "https://web.archive.org"
# The canonical host is the default: a mirror is opt-in per machine
# (--host / PKIT_WAYBACK_HOST / [wayback] host), never baked into the library.
DEFAULT_HOST = "web.archive.org"
DEFAULT_LOCK_FILE = "/tmp/spn2_submit.lock"
ENV_ACCESS_KEY = "INTERNET_ARCHIVE_ACCESS_KEY"
ENV_SECRET_KEY = "INTERNET_ARCHIVE_SECRET_KEY"

QUEUE_WAIT_TIMEOUT = 300.0
JOB_POLL_TIMEOUT = 180.0
QUEUE_MIN_AVAILABLE = 1
QUEUE_POLL_INTERVAL = 10.0
JOB_POLL_INTERVAL = 15.0
SUBMIT_SETTLE_TIME = 1.0

CDX_FIELDS = "original,timestamp,digest,statuscode,mimetype"


class WaybackError(Exception):
    """Base exception for Wayback Machine SDK errors."""


class InputError(WaybackError):
    """Raised when the caller provides invalid input."""


class AuthError(WaybackError):
    """Raised when authentication or authorization fails."""


class RateLimitError(WaybackError):
    """Raised when the remote service rate-limits the request."""


class JobTimeoutError(WaybackError):
    """Raised when job polling or queue waiting times out."""


class JobFailedError(WaybackError):
    """Raised when an SPN2 save job fails on the server."""


@dataclass(frozen=True)
class SaveOptions:
    """Configuration options for SPN2 save requests."""

    capture_all: bool = False
    capture_outlinks: bool = False
    email_result: bool = True
    force_get: bool = True
    skip_first_archive: bool = False

    def to_form_dict(self) -> dict[str, int]:
        """Convert boolean flags to SPN2's integer 0/1 form values."""
        return {key: int(value) for key, value in asdict(self).items()}


@dataclass(frozen=True)
class SaveResult:
    """Successful result of a single URL save operation."""

    url: str
    archive_url: str
    job_id: str


@dataclass(frozen=True)
class CdxCapture:
    """One CDX row. digest is base32 SHA1 of the captured payload."""

    original: str
    timestamp: str
    digest: str
    statuscode: str
    mimetype: str


def _wayback_error(exc: HttpError) -> WaybackError:
    """Map one transport failure onto the SDK's typed exceptions."""
    if exc.status_code is None:
        return WaybackError(str(exc))
    message = f"HTTP {exc.status_code}: {exc.body}"
    if exc.status_code in {401, 403}:
        return AuthError(message)
    if exc.status_code == 429:
        return RateLimitError(message)
    return WaybackError(message)


def distinct_captures(captures: Sequence[CdxCapture]) -> list[CdxCapture]:
    """The first capture per distinct payload: (original, digest) keys.

    CDX rows arrive oldest first, so the first row per key is the earliest
    capture of that payload — one row per version that actually exists in
    the archive, the way `pkit wayback cdx list` presents it.
    """
    seen: dict[tuple[str, str], CdxCapture] = {}
    for capture in captures:
        seen.setdefault((capture.original, capture.digest), capture)
    return list(seen.values())


def host_map_for(host: str) -> dict[str, str]:
    """The Wayback host rewrite for one configured mirror host.

    An empty map — host "web.archive.org" or "" — means no rewrite:
    requests and downloads go to the canonical host as written.
    """
    if not host or host.lower() == "web.archive.org":
        return {}
    return {"web.archive.org": host}


def _wayback_settings() -> tuple[str, str]:
    """The [wayback] section: the mirror host and the worker proxy."""
    data = config.load()
    values = config.resolve(data, "wayback", {"host": DEFAULT_HOST, "worker_proxy": ""})
    return str(values["host"]), str(values["worker_proxy"])


class WaybackClient(Closeable):
    """Client for Wayback Machine APIs.

    This client is intentionally synchronous and simple. It can later grow
    additional methods such as latest_snapshot() or digest() while reusing
    authentication, transport configuration, timeout, and session.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        url_prefix: str | None = None,
        worker_proxy: str | None = None,
        host: str | None = None,
        lock_file: str | None = DEFAULT_LOCK_FILE,
        timeout: float | None = 120.0,
        http: HttpClient | None = None,
    ) -> None:
        self.api_key = os.getenv(ENV_ACCESS_KEY) if api_key is None else api_key
        self.api_secret = os.getenv(ENV_SECRET_KEY) if api_secret is None else api_secret
        self.url_prefix = url_prefix or ""
        cfg_host, cfg_worker_proxy = _wayback_settings()
        self.host = cfg_host if host is None else host
        if self.url_prefix:
            # An explicit url prefix is the ad-hoc transport choice and wins
            # over the configured worker proxy; the mirror host still applies.
            self.worker_proxy = ""
        elif worker_proxy is None:
            self.worker_proxy = cfg_worker_proxy
        else:
            self.worker_proxy = worker_proxy
        self.lock_file = DEFAULT_LOCK_FILE if lock_file is None else lock_file
        self.timeout = timeout
        self._owns_http = http is None
        if http is None:
            headers = {"Accept": "application/json"}
            if self.api_key and self.api_secret:
                headers["Authorization"] = f"LOW {self.api_key}:{self.api_secret}"
            # The mirror host and the transport compose: the map rewrites
            # web.archive.org onto the chosen host, the proxy carries the
            # rewritten URL. A canonical wayback host passes None so the
            # shared [http.hosts] table still applies — the [wayback] host
            # wins over it for web.archive.org when it names a mirror.
            http = HttpClient(
                timeout=timeout,
                headers=headers,
                url_prefix=self.url_prefix or None,
                worker_proxy=self.worker_proxy,
                host_map=self.host_map or None,
            )
        self._http = http

    @property
    def host_map(self) -> dict[str, str]:
        """The Wayback mirror rewrite, whatever transport carries the URLs.

        Empty when the host is canonical ("web.archive.org" or "") — the
        transport (worker proxy or url prefix) is then the only rewrite.
        """
        return host_map_for(self.host)

    def close(self) -> None:
        """Close the underlying HTTP session if owned by this client."""
        if self._owns_http:
            self._http.close()

    def _endpoint(self, path: str) -> str:
        """Canonical endpoint URL; the HttpClient applies any rewriting."""
        return f"{BASE_URL}{path}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        data: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Perform an HTTP request and parse JSON when possible."""
        url = self._endpoint(path)
        request_timeout = self.timeout if timeout is None else timeout
        try:
            response = self._http.request(method, url, data=data, timeout=request_timeout)
        except HttpError as exc:
            raise _wayback_error(exc) from exc

        try:
            payload = response.json()
        except ValueError:
            return {"raw_response": response.text}
        return payload if isinstance(payload, dict) else {"data": payload}

    @contextmanager
    def _locked(self):
        """Acquire an exclusive process-level lock for submission."""
        if not self.lock_file:
            yield
            return
        lock_path = Path(self.lock_file)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _wait_for_availability(self) -> None:
        """Wait until the SPN2 queue appears to have enough capacity."""
        deadline = time.monotonic() + QUEUE_WAIT_TIMEOUT
        while True:
            if time.monotonic() >= deadline:
                raise JobTimeoutError("Timeout waiting for SPN2 queue availability.")
            try:
                payload = self._request("GET", f"/save/status/user?_t={int(time.time())}")
                available = payload.get("available", 0)
                try:
                    available = int(available)
                except (TypeError, ValueError):
                    available = 0
                if available >= QUEUE_MIN_AVAILABLE:
                    return
            except WaybackError:
                # If the availability endpoint is unavailable or unauthorized,
                # proceed and let the actual save endpoint return the real error.
                return
            time.sleep(QUEUE_POLL_INTERVAL)

    def _submit_save_job(self, url: str, opts: SaveOptions) -> str:
        """Submit an SPN2 save job under the submission lock."""
        with self._locked():
            self._wait_for_availability()
            payload = {"url": url, **opts.to_form_dict()}
            response = self._request("POST", "/save", data=payload)
            job_id = response.get("job_id")
            if not job_id:
                raise WaybackError(f"Missing job_id in SPN2 response: {response}")
            time.sleep(SUBMIT_SETTLE_TIME)
            return str(job_id)

    def _poll_save_job(self, url: str, job_id: str) -> str:
        """Poll an SPN2 save job until success, failure, or timeout."""
        deadline = time.monotonic() + JOB_POLL_TIMEOUT
        while True:
            if time.monotonic() >= deadline:
                raise JobTimeoutError(f"Timeout polling job {job_id}.")
            response = self._request("GET", f"/save/status/{job_id}")
            status = response.get("status")
            if status == "success":
                timestamp = str(response.get("timestamp") or "")
                if not timestamp:
                    raise JobFailedError(f"SPN2 job {job_id} succeeded without timestamp")
                original_url = response.get("original_url", url)
                return f"{BASE_URL}/web/{timestamp}id_/{original_url}"
            if status == "pending":
                time.sleep(JOB_POLL_INTERVAL)
                continue
            detail = response.get("error") or response.get("message") or status or "unknown status"
            raise JobFailedError(f"SPN2 job {job_id} failed: {detail!r}")

    def save_url(
        self,
        url: str,
        *,
        opts: SaveOptions | None = None,
    ) -> SaveResult:
        """Save one URL using the Wayback Machine SPN2 API."""
        opts = opts or SaveOptions()
        if not url:
            raise InputError("No target URL provided.")
        job_id = self._submit_save_job(url, opts)
        archive_url = self._poll_save_job(url, job_id)
        return SaveResult(
            url=url,
            archive_url=archive_url,
            job_id=job_id,
        )

    def cdx(
        self,
        url: str,
        *,
        match_type: str = "exact",
        limit: int | None = None,
    ) -> list[CdxCapture]:
        """List captures from the CDX API, oldest first.

        match_type="prefix" lists every capture under a URL namespace, which
        is the closest thing Wayback has to a folder listing. No auth needed.
        """
        if not url:
            raise InputError("No target URL provided.")
        params = {"url": url, "matchType": match_type, "output": "json", "fl": CDX_FIELDS}
        if limit is not None:
            params["limit"] = str(limit)
        payload = self._request("GET", f"/cdx/search/cdx?{urlencode(params)}")
        captures: list[CdxCapture] = []
        for row in payload.get("data") or []:
            if not isinstance(row, list) or len(row) < 5 or row[0] == "original":
                continue
            captures.append(
                CdxCapture(
                    original=str(row[0]),
                    timestamp=str(row[1]),
                    digest=str(row[2]),
                    statuscode=str(row[3]),
                    mimetype=str(row[4]),
                )
            )
        return captures
