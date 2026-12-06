"""The shared error model: one base, one transient marker.

Every operational failure in pkit is a PkitError subclass (ShellError,
HttpError, RcloneError, each tool's own) or a stdlib ValueError/OSError for
caller-fixable problems. TransientError marks the retry-safe subset: a
network hiccup, a rate limit, a queue timeout — exit code 75 territory.
CommandNotFound stays a plain FileNotFoundError (an OSError, NOT a
PkitError) so a missing binary is a usage error, not an operational one.
"""

__all__ = ["PkitError", "TransientError"]


class PkitError(Exception):
    """Base for operational errors: permanent unless proven retry-safe."""


class TransientError(PkitError):
    """A retry-safe temporary failure: retrying later is expected to work."""
