"""Wayback Machine CLI (argparse, stdlib only).

    pkit wayback save URL          # save one URL via SPN2
    pkit-wayback save URL          # same tool, standalone entry
    python -m pkit.wayback save URL

    pkit wayback cdx [URL]         # every capture, tab-separated
        [--match-type exact|prefix|host|domain] [--limit N] [--distinct]
        [--format tsv|csv|json]

Tool options come before the command; command options after it:

    pkit wayback --key K --secret S save --json URL
    pkit wayback cdx --match-type prefix --distinct --format csv https://host/dir/
"""

import argparse
import csv
import dataclasses
import sys
from collections.abc import Sequence

from pkit.lib.cli import (
    EXIT_OK,
    EXIT_USAGE,
    emit,
    exit_code_for,
    fail,
    read_stdin_line,
    run_tool,
)
from pkit.version import get_version
from pkit.wayback.client import (
    CDX_FIELDS,
    DEFAULT_HOST,
    DEFAULT_LOCK_FILE,
    ENV_ACCESS_KEY,
    ENV_SECRET_KEY,
    CdxCapture,
    SaveOptions,
    WaybackClient,
    distinct_captures,
)

__all__ = ["DESCRIPTION", "main"]

DESCRIPTION = "Save URLs to the Wayback Machine (SPN2)."

_OPTION_FIELDS = {field.name for field in dataclasses.fields(SaveOptions)}
_DEFAULTS = SaveOptions()
_FORMATS = ("tsv", "csv", "json")


def _add_flag(parser: argparse.ArgumentParser, name: str, help_text: str) -> None:
    """Add one SaveOptions flag with its --no- counterpart (stdlib pattern)."""
    parser.add_argument(
        f"--{name.replace('_', '-')}",
        dest=name,
        action=argparse.BooleanOptionalAction,
        default=getattr(_DEFAULTS, name),
        help=help_text,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pkit wayback", description=DESCRIPTION)
    parser.add_argument("--version", action="version", version=f"%(prog)s {get_version()}")
    parser.add_argument(
        "--key",
        "--api-key",
        dest="api_key",
        default=None,
        help=f"Internet Archive access key (env {ENV_ACCESS_KEY}).",
    )
    parser.add_argument(
        "--secret",
        "--api-secret",
        dest="api_secret",
        default=None,
        help=f"Internet Archive secret key (env {ENV_SECRET_KEY}).",
    )
    parser.add_argument(
        "--worker-proxy",
        dest="worker_proxy",
        default=None,
        help=(
            "Worker proxy prefix wrapping Wayback URLs percent-encoded,"
            " ending with the query assignment, e.g. 'https://worker.example/?url='"
            " (env PKIT_WAYBACK_WORKER_PROXY, [wayback] worker_proxy; empty inherits"
            " [http] worker_proxy, '' opts out)."
        ),
    )
    parser.add_argument(
        "--host",
        dest="host",
        default=None,
        help=(
            "Wayback mirror host rewriting web.archive.org URLs "
            f"(env PKIT_WAYBACK_HOST, [wayback] host; default {DEFAULT_HOST} = no rewrite; "
            "'web.archive.org' or '' also disables it)."
        ),
    )
    parser.add_argument(
        "--lock-file",
        dest="lock_file",
        default=DEFAULT_LOCK_FILE,
        help=f"Lock file serializing SPN2 submissions; '' disables (default: {DEFAULT_LOCK_FILE}).",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout",
        type=float,
        default=120.0,
        help="HTTP timeout in seconds (default: 120).",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    save = sub.add_parser("save", help="Save one URL to the Wayback Machine using SPN2.")
    save.add_argument("url", nargs="?", default=None, help="Target URL; omit or '-' to read stdin.")
    save.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Output JSON.",
    )
    _add_flag(save, "capture_all", "Capture all embedded page resources.")
    _add_flag(save, "capture_outlinks", "Capture outgoing links.")
    _add_flag(save, "email_result", "Send an email notification when the job completes.")
    _add_flag(save, "force_get", "Force a GET request instead of HEAD.")
    _add_flag(save, "skip_first_archive", "Skip archiving if the URL was recently saved.")
    save.set_defaults(func=_save)

    cdx = sub.add_parser("cdx", help="Query the CDX index of captures for a URL.")
    cdx.add_argument("url", nargs="?", default=None, help="Target URL; omit or '-' to read stdin.")
    cdx.add_argument(
        "--match-type",
        default="exact",
        help="CDX match type: exact (default), prefix, host or domain.",
    )
    cdx.add_argument("--limit", type=int, default=None, help="Stop after N captures.")
    cdx.add_argument(
        "--distinct",
        action="store_true",
        help="One line per distinct payload: the oldest capture per (URL, digest).",
    )
    cdx.add_argument(
        "--format",
        dest="format",
        default="tsv",
        choices=_FORMATS,
        help="Output format (default: tsv).",
    )
    cdx.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Alias for --format json.",
    )
    cdx.set_defaults(func=_cdx)
    return parser


def _make_client(args: argparse.Namespace) -> WaybackClient:
    """One client from the parsed tool options — every command builds the same."""
    return WaybackClient(
        api_key=args.api_key,
        api_secret=args.api_secret,
        worker_proxy=args.worker_proxy,
        host=args.host,
        lock_file=args.lock_file,
        timeout=args.timeout,
    )


def _save(args: argparse.Namespace) -> int:
    url = None if args.url == "-" else args.url
    # If URL is provided, stdin is ignored; omitted or '-', read one line.
    if url is None:
        url = read_stdin_line()

    if not url:
        return fail("No target URL provided.", exit_code=EXIT_USAGE)

    opts = SaveOptions(**{name: getattr(args, name) for name in _OPTION_FIELDS})
    client = _make_client(args)
    try:
        result = client.save_url(url, opts=opts)
    except Exception as exc:  # noqa: BLE001 - one diagnostic, one exit code
        return fail(str(exc), exit_code=exit_code_for(exc))
    emit(result, result.archive_url, json_output=args.json_output)
    return EXIT_OK


def _target_url(args: argparse.Namespace) -> str | None:
    """The cdx target: the argument, or the first stdin line."""
    url = None if args.url in (None, "-") else args.url
    if url is None:
        url = read_stdin_line()
    return url or None


def _plain_captures(captures: Sequence[CdxCapture]) -> str | None:
    """One line per capture: timestamp, status, digest, URL."""
    return (
        "\n".join(
            f"{capture.timestamp}\t{capture.statuscode}\t{capture.digest}\t{capture.original}"
            for capture in captures
        )
        or None
    )


def _cdx(args: argparse.Namespace) -> int:
    """One cdx query as tsv, csv or json; --distinct keeps one row per payload."""
    url = _target_url(args)
    if url is None:
        return fail("No target URL provided.", exit_code=EXIT_USAGE)
    client = _make_client(args)
    try:
        captures = client.cdx(url, match_type=args.match_type, limit=args.limit)
    except Exception as exc:  # noqa: BLE001 - one diagnostic, one exit code
        return fail(str(exc), exit_code=exit_code_for(exc))
    if args.distinct:
        captures = distinct_captures(captures)
    fmt = "json" if args.json_output else args.format
    if fmt == "json":
        emit(captures, None, json_output=True)
    elif fmt == "csv":
        writer = csv.writer(sys.stdout)
        writer.writerow(CDX_FIELDS.split(","))
        for capture in captures:
            writer.writerow(dataclasses.astuple(capture))
    else:
        emit(captures, _plain_captures(captures), json_output=False)
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    return run_tool(_build_parser(), argv)
