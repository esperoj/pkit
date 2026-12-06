"""Archive SDK exceptions.

Permanent operational failures raise ArchiveError (a PkitError — exit 1).
Input problems raise stdlib ValueError (exit 2) and temporary failures
raise pkit.lib.TransientError (exit 75): the shared error model covers
everything else, so there is no local taxonomy beyond this one class.
"""

from pkit.lib.errors import PkitError

__all__ = ["ArchiveError"]


class ArchiveError(PkitError):
    """A permanent archive failure (refusals, non-transient remote errors)."""
