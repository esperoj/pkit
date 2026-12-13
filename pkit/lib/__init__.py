"""Shared, tool-agnostic helpers: cli, config, errors, http, rclone, shell.

The only shared home in pkit: nothing here knows a tool, and tools map
these helpers onto their own types. Scripts can build on it directly:

    from pkit.lib import shell

    shell.run(["true"])
"""

__all__ = ["CHUNK_SIZE"]

CHUNK_SIZE = 1024 * 1024  # one streaming unit, shared by hashing and downloads
