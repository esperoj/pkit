"""meta CLI: dump, load, migrate, and check the record database.

pkit meta dump [REPO]                                # database -> <repo>/<table>.json
pkit meta load [--refresh] [--lang LANG] [SOURCE]    # JSON repo or source URL -> database
pkit meta migrate                                    # apply pending schema migrations
pkit meta validate                                   # orphan link rows, duplicate ids/identifiers
pkit meta find TYPE [--where KEY=VALUE] ...          # list records, one JSON per line
pkit meta gui [--host H] [--port P]                 # browse (and fix) it in Datasette
"""

import argparse
import json
from collections.abc import Sequence
from dataclasses import asdict

from pkit.lib.cli import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_TEMPFAIL,
    EXIT_USAGE,
    fail,
    run_tool,
)
from pkit.lib.http import HttpError
from pkit.meta import dump, gui, load
from pkit.meta.db import MetaDB
from pkit.meta.models import RECORD_TYPES
from pkit.version import get_version

__all__ = ["DESCRIPTION", "main"]

DESCRIPTION = "Record database: JSON repo dump/load, URL import, and integrity checks."

_REPO_HELP = "repo directory (default: [meta] repo_path)"
_SOURCE_HELP = "JSON repo path or source URL (default: [meta] repo_path)"
_SORT_HELP = (
    "id, slug, created_at, updated_at or any scalar field; "
    "a '-' prefix flips the order (default: -updated_at)"
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pkit meta", description=DESCRIPTION)
    parser.add_argument("--version", action="version", version=f"%(prog)s {get_version()}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    dump_cmd = sub.add_parser("dump", help="Write every record table to <repo>/<table>.json.")
    dump_cmd.add_argument("repo", nargs="?", default=None, help=_REPO_HELP)
    dump_cmd.set_defaults(func=_dump)

    load_cmd = sub.add_parser(
        "load", help="Load records from a JSON repo or source URL into the database."
    )
    load_cmd.add_argument("source", nargs="?", default=None, help=_SOURCE_HELP)
    load_cmd.add_argument(
        "--refresh",
        action="store_true",
        help="Re-fetch and update existing records (source URLs only).",
    )
    load_cmd.add_argument(
        "--lang",
        choices=load.VALID_LANGS,
        default=None,
        help="Main field language for source imports (default: [meta] lang or 'auto').",
    )
    load_cmd.set_defaults(func=_load)

    validate_cmd = sub.add_parser(
        "validate", help="Report orphan link rows and duplicate ids/identifiers."
    )
    validate_cmd.set_defaults(func=_validate)

    migrate_cmd = sub.add_parser(
        "migrate", help="Apply pending schema migrations; prints each applied name."
    )
    migrate_cmd.set_defaults(func=_migrate)

    find_cmd = sub.add_parser(
        "find",
        help="List records of one type, filtered; one JSON per line (--json: one array).",
    )
    find_cmd.add_argument(
        "record_type",
        choices=sorted(RECORD_TYPES),
        help="Record type: file, person, software, sound, text, video.",
    )
    find_cmd.add_argument(
        "--where",
        action="append",
        default=None,
        metavar="KEY=VALUE",
        help=(
            "Filter, repeatable and ANDed, like find()'s where: scalar fields "
            "compare by equality, array fields (identifiers, genres, ...) by "
            "membership; commas make a list (genres=dark,fantasy)."
        ),
    )
    find_cmd.add_argument("--sort", default="-updated_at", help=_SORT_HELP)
    find_cmd.add_argument("--limit", type=int, default=None, help="Stop after this many records.")
    find_cmd.add_argument(
        "--offset", type=int, default=0, help="Skip this many records first (default: 0)."
    )
    find_cmd.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Print one JSON array instead of one record per line.",
    )
    find_cmd.set_defaults(func=_find)

    gui_cmd = sub.add_parser(
        "gui",
        help="Browse the database in Datasette from PATH, writes enabled (Ctrl-C stops).",
    )
    gui_cmd.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    gui_cmd.add_argument("--port", type=int, default=8001, help="Port (default: 8001).")
    gui_cmd.add_argument(
        "--plugins-dir",
        default=None,
        help="Datasette plugins directory (default: [meta] plugins_dir or PKIT_META_PLUGINS_DIR).",
    )
    gui_cmd.set_defaults(func=_gui)
    return parser


def _dump(args: argparse.Namespace) -> int:
    try:
        count = dump.dump(repo_path=args.repo)
    except (OSError, ValueError) as exc:
        return fail(str(exc), exit_code=EXIT_USAGE)
    print(count)
    return EXIT_OK


def _load(args: argparse.Namespace) -> int:
    try:
        count = load.load(args.source, refresh=args.refresh, lang=args.lang)
    except (OSError, ValueError) as exc:
        return fail(str(exc), exit_code=EXIT_USAGE)
    except HttpError as exc:
        code = (
            EXIT_TEMPFAIL
            if exc.status_code is None or exc.status_code == 429 or exc.status_code >= 500
            else EXIT_ERROR
        )
        return fail(str(exc), exit_code=code)
    print(count)
    return EXIT_OK


def _validate(_: argparse.Namespace) -> int:
    try:
        with MetaDB(readonly=True) as db:
            issues = db.validate()
    except (OSError, ValueError) as exc:
        return fail(str(exc), exit_code=EXIT_USAGE)
    for issue in issues:
        print(issue)
    return EXIT_OK if not issues else EXIT_ERROR


def _migrate(_: argparse.Namespace) -> int:
    try:
        with MetaDB() as db:
            applied = db.applied_migrations
    except (OSError, ValueError) as exc:
        return fail(str(exc), exit_code=EXIT_USAGE)
    for name in applied:
        print(name)
    return EXIT_OK


def _where_filters(pairs: Sequence[str] | None) -> dict[str, object] | None:
    """--where KEY=VALUE arguments into find()'s where mapping.

    A comma-separated value becomes a list (find's IN / membership); a
    missing '=' or an empty value is a usage error, not a filter that
    quietly matches nothing.
    """
    if not pairs:
        return None
    where: dict[str, object] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not (sep and key and value):
            raise ValueError(f"not a KEY=VALUE filter: {pair!r}")
        where[key] = value.split(",") if "," in value else value
    return where


def _find(args: argparse.Namespace) -> int:
    try:
        where = _where_filters(args.where)
        with MetaDB(readonly=True) as db:
            records = db.find(
                args.record_type,
                where=where,
                limit=args.limit,
                offset=args.offset,
                sort=args.sort,
            )
    except (OSError, ValueError) as exc:
        return fail(str(exc), exit_code=EXIT_USAGE)
    rows = [asdict(record) for record in records]
    if args.json_output:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
    else:
        for row in rows:
            print(json.dumps(row, ensure_ascii=False, default=str))
    return EXIT_OK


def _gui(args: argparse.Namespace) -> int:
    try:
        return gui.gui(host=args.host, port=args.port, plugins_dir=args.plugins_dir)
    except (OSError, ValueError) as exc:
        return fail(str(exc), exit_code=EXIT_USAGE)


def main(argv: Sequence[str] | None = None) -> int:
    return run_tool(_build_parser(), argv)
