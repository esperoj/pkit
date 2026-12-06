"""Archive SDK exceptions."""

from pkit.lib import PkitError, TransientError

__all__ = ["ArchiveError", "InputError", "TransientError"]


class ArchiveError(PkitError):
    """Base archive error."""


class InputError(ArchiveError, ValueError):
    """Invalid input or missing local prerequisite; the caller can fix it."""
