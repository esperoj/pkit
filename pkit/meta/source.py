"""Source contract for importing records from external URLs."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from pkit.meta.models import Record

__all__ = ["Fetched", "Source"]


@dataclass(frozen=True)
class Fetched:
    """One fetched item mapped to a Record model, field values, and child links."""

    model: type[Record]
    key: str
    fields: Mapping[str, Any] = field(default_factory=dict)
    links: Mapping[str, tuple[type[Record] | None, Sequence[str]]] = field(default_factory=dict)


class Source(Protocol):
    """Remote metadata source consumed by pkit.meta.load.

    Construction must be side-effect free (match() runs on a bare instance).
    """

    name: str

    def match(self, url: str) -> str | None:
        """Return the source-native key for url, or None if not handled."""
        ...

    def fetch(
        self,
        key: str,
        *,
        expected: type[Record] | None = None,
        lang: str = "auto",
    ) -> Fetched | None:
        """Fetch and extract one item by key, or return None if missing."""
        ...
