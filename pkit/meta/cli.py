"""meta CLI: fetch external metadata as Markdown + YAML frontmatter.

pkit meta fetch [SOURCE] [--lang LANG] [--json]

SOURCE is a Wikidata QID or URL, read from stdin when omitted or "-".
There is no database: the fetched note is the whole output.
"""

import argparse
from collections.abc import Sequence

from pkit.lib.cli import (
    EXIT_OK,
    exit_code_for,
    fail,
    read_stdin_line,
    run_tool,
)
from pkit.meta import markdown
from pkit.meta.fetch import VALID_LANGS, fetch
from pkit.version import get_version

__all__ = ["DESCRIPTION", "main"]

DESCRIPTION = "Fetch external metadata as Markdown with YAML frontmatter."

_SOURCE_HELP = "Wikidata QID or URL (default: read stdin; '-' also reads stdin)"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pkit meta", description=DESCRIPTION)
    parser.add_argument("--version", action="version", version=f"%(prog)s {get_version()}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    fetch_cmd = sub.add_parser("fetch", help="Fetch one source item and print it.")
    fetch_cmd.add_argument("source", nargs="?", default=None, help=_SOURCE_HELP)
    fetch_cmd.add_argument(
        "--lang",
        choices=VALID_LANGS,
        default=None,
        help="Main field language (default: [meta] lang or 'auto').",
    )
    fetch_cmd.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Print JSON instead of Markdown + YAML frontmatter.",
    )
    fetch_cmd.set_defaults(func=_fetch)
    return parser


def _fetch(args: argparse.Namespace) -> int:
    source = args.source
    if source is None or source == "-":
        source = read_stdin_line()
    try:
        if not source:
            raise ValueError("no source: pass a Wikidata QID/URL or pipe one on stdin")
        record = fetch(source, lang=args.lang)
    except Exception as exc:  # noqa: BLE001 - one diagnostic, one exit code
        return fail(str(exc), exit_code=exit_code_for(exc))
    output = markdown.render_json(record) if args.json_output else markdown.render_markdown(record)
    print(output, end="")
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    return run_tool(_build_parser(), argv)
