"""The source contract: URLs in, Fetched records out.

A Source turns one URL into fetched items. fetch() does the whole decode
once and returns a Fetched — the record model, the canonical key, the
field values, and the child keys per link field — so load never has to
re-shape or re-extract anything. Link entries pair the child model with
its keys; the model may be None when the source leaves the choice to the
plan data.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from pkit.meta.models import Record

__all__ = ["Fetched", "Source"]


@dataclass(frozen=True)
class Fetched:
    """One source item decoded once: model, canonical key, values, links.

    model is None when no plan matched the item — load raises for a root
    item and skips it as a link child. key is the canonical source key
    (after redirect resolution); fields are the record's non-link field
    values; links maps each link field to (child model or None, child keys).
    """

    model: type[Record] | None = None
    key: str = ""
    fields: Mapping[str, Any] = field(default_factory=dict)
    links: Mapping[str, tuple[type[Record] | None, Sequence[str]]] = field(default_factory=dict)


class Source(Protocol):
    """Remote metadata source consumed by pkit.meta.load.

    Construction must be side-effect free (match() runs on a bare
    instance); fetch() opens whatever resources it needs per call and
    releases them with the response.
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
        """Fetch and decode one item by key, or return None if missing."""
        ...
