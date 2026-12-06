"""Shared, tool-agnostic helpers: cli, config, http, rclone, shell, sql, sqlite.

The only shared home in pkit: nothing here knows a tool, and tools map
these helpers onto their own types. Scripts can build on it directly —

    from pkit.lib import sql, sqlite

    with sqlite.Database("x.db", migrations_dir="migrations") as db:
        db.conn.execute(sql.upsert("t", ["id", "name"]), (1, "Jun"))
"""

__all__ = ["CHUNK_SIZE", "PkitError", "TransientError"]

CHUNK_SIZE = 1024 * 1024  # one streaming unit, shared by hashing and downloads


class PkitError(Exception):
    """Base operational error for pkit."""


class TransientError(PkitError):
    """Retry-safe temporary failure (maps to exit 75)."""
