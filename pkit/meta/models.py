"""Record models: five ordinary frozen dataclasses, one shared shape.

Each model declares every field explicitly (id, slug, identifiers, extra
plus its own) with a Literal `type` default naming its JSON shape. The
column layout is computed from the fields by the helpers below — list and
dict defaults are JSON columns, link keys go to their own tables, the
rest are scalars — so there is no registration, no base class, and no
metaprogramming to reread.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any, ClassVar, Literal
from uuid import uuid4

__all__ = [
    "MODELS",
    "TYPE_BY_NAME",
    "UNIQUE_FIELDS",
    "Link",
    "Person",
    "Record",
    "Software",
    "Sound",
    "Text",
    "Video",
    "array_fields",
    "json_fields",
    "new_id",
    "scalar_fields",
    "stored_models",
]


def new_id() -> str:
    return str(uuid4())


@dataclass(frozen=True)
class Link:
    """A many-to-many link stored in its own SQL table."""

    key: str
    table: str
    parent_column: str
    child_column: str
    child_table: str


@dataclass(frozen=True, kw_only=True)
class Text:
    """One written work: book, novel, article, ... (kind picks)."""

    table: ClassVar[str] = "texts"
    links: ClassVar[tuple[Link, ...]] = (
        Link("author_ids", "text_authors", "text_id", "person_id", "persons"),
    )

    id: str = field(default_factory=new_id)
    type: Literal["text"] = "text"
    slug: str = ""
    identifiers: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    title: str = ""
    kind: str = ""
    publication_date: str = ""
    lang: str = ""
    description: str = ""
    series: list[str] = field(default_factory=list)
    author_ids: list[str] = field(default_factory=list)
    publishers: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class Video:
    """A moving-picture work: movie, series, episode, anime, ... (kind picks).

    duration is seconds. directors and publishers are plain strings, like
    Software's developers — deliberately no Person links: directors are
    taxonomy, not relationships worth their own link table.
    """

    table: ClassVar[str] = "videos"
    links: ClassVar[tuple[Link, ...]] = ()

    id: str = field(default_factory=new_id)
    type: Literal["video"] = "video"
    slug: str = ""
    identifiers: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    title: str = ""
    kind: str = ""
    publication_date: str = ""
    lang: str = ""
    description: str = ""
    duration: int = 0
    series: list[str] = field(default_factory=list)
    directors: list[str] = field(default_factory=list)
    publishers: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class Sound:
    """An audio work: song, album, single, podcast, ... (kind picks).

    duration is seconds. performers covers artists, narrators, and hosts;
    publishers covers record labels.
    """

    table: ClassVar[str] = "sounds"
    links: ClassVar[tuple[Link, ...]] = ()

    id: str = field(default_factory=new_id)
    type: Literal["sound"] = "sound"
    slug: str = ""
    identifiers: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    title: str = ""
    kind: str = ""
    publication_date: str = ""
    lang: str = ""
    description: str = ""
    duration: int = 0
    series: list[str] = field(default_factory=list)
    performers: list[str] = field(default_factory=list)
    publishers: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class Person:
    table: ClassVar[str] = "persons"
    links: ClassVar[tuple[Link, ...]] = ()

    id: str = field(default_factory=new_id)
    type: Literal["person"] = "person"
    slug: str = ""
    identifiers: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    name: str = ""
    gender: str = ""
    birth_date: str = ""
    death_date: str = ""
    country: str = ""
    occupations: list[str] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class Software:
    table: ClassVar[str] = "software"
    links: ClassVar[tuple[Link, ...]] = ()

    id: str = field(default_factory=new_id)
    type: Literal["software"] = "software"
    slug: str = ""
    identifiers: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    title: str = ""
    kind: str = ""
    publication_date: str = ""
    description: str = ""
    website: str = ""
    series: list[str] = field(default_factory=list)
    developers: list[str] = field(default_factory=list)
    publishers: list[str] = field(default_factory=list)
    platforms: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    licenses: list[str] = field(default_factory=list)


MODELS: tuple[type[Record], ...] = (Text, Video, Sound, Person, Software)
type Record = Text | Video | Sound | Person | Software
TYPE_BY_NAME: dict[str, type[Record]] = {cls.type: cls for cls in MODELS}
# The fields whose values identify a record for deduplication: shared by
# every model now that the file table is gone (id still checked per-table
# across tables by validate).
UNIQUE_FIELDS = ("id", "slug", "identifiers")


def stored_models() -> tuple[type[Record], ...]:
    """The record classes that own a SQL table, in MODELS order.

    Link tables are not listed: they are derived data, rebuilt by db.put
    from the parent rows' link keys.
    """
    return MODELS


def scalar_fields(cls: type[Record]) -> tuple[str, ...]:
    """Scalar column names: everything but id/slug/type, JSON and link fields."""
    skip = {"id", "slug", "type"} | {link.key for link in cls.links}
    return tuple(
        f.name for f in fields(cls) if f.name not in skip and f.default_factory not in (list, dict)
    )


def json_fields(cls: type[Record]) -> tuple[str, ...]:
    """JSON column names: list and dict defaults that are not link keys."""
    skip = {"id", "slug"} | {link.key for link in cls.links}
    return tuple(
        f.name for f in fields(cls) if f.name not in skip and f.default_factory in (list, dict)
    )


def array_fields(cls: type[Record]) -> tuple[str, ...]:
    """JSON list columns, queryable through json_each (identifiers, genres...)."""
    skip = {"id", "slug"} | {link.key for link in cls.links}
    return tuple(f.name for f in fields(cls) if f.name not in skip and f.default_factory is list)
