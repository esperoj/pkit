from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any, Literal
from uuid import uuid4

__all__ = [
    "MODELS",
    "MODEL_BY_NAME",
    "SPECS",
    "Link",
    "ModelSpec",
    "Person",
    "Record",
    "Software",
    "Sound",
    "Text",
    "Video",
    "new_id",
    "spec_for",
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
    type: Literal["text"] = "text"
    id: str = field(default_factory=new_id)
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
    """A moving-picture work: movie, series, episode, anime, ... (kind picks)."""

    type: Literal["video"] = "video"
    id: str = field(default_factory=new_id)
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
    """An audio work: song, album, single, podcast, ... (kind picks)."""

    type: Literal["sound"] = "sound"
    id: str = field(default_factory=new_id)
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
    type: Literal["person"] = "person"
    id: str = field(default_factory=new_id)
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
    type: Literal["software"] = "software"
    id: str = field(default_factory=new_id)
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


type Record = Text | Video | Sound | Person | Software

MODELS: tuple[type[Record], ...] = (Text, Video, Sound, Person, Software)
MODEL_BY_NAME: dict[str, type[Record]] = {cls.type: cls for cls in MODELS}


@dataclass(frozen=True)
class ModelSpec:
    """Derived SQLite schema layout for a Record model."""

    model: type[Record]
    name: str
    table: str
    links: tuple[Link, ...]
    scalar_fields: tuple[str, ...]
    json_fields: tuple[str, ...]
    array_fields: tuple[str, ...]
    unique: tuple[str, ...]


def _build_spec(
    cls: type[Record],
    *,
    table: str,
    links: tuple[Link, ...] = (),
    unique: tuple[str, ...] = ("id", "slug", "identifiers"),
) -> ModelSpec:
    skip = {"id", "type", "slug"} | {link.key for link in links}
    fs = [f for f in fields(cls) if f.name not in skip]
    json_fields = tuple(f.name for f in fs if f.default_factory in (list, dict))
    array_fields = tuple(f.name for f in fs if f.default_factory is list)
    scalar_fields = tuple(f.name for f in fs if f.name not in json_fields)
    queryable = {"id", "slug", *scalar_fields, *array_fields}
    for name in unique:
        if name not in queryable:
            raise ValueError(f"unique field {name!r} on {cls.__name__} is not queryable")
    return ModelSpec(
        model=cls,
        name=cls.type,
        table=table,
        links=links,
        scalar_fields=scalar_fields,
        json_fields=json_fields,
        array_fields=array_fields,
        unique=unique,
    )


SPECS: dict[type[Record], ModelSpec] = {
    Text: _build_spec(
        Text,
        table="texts",
        links=(Link("author_ids", "text_authors", "text_id", "person_id", "persons"),),
    ),
    Video: _build_spec(Video, table="videos"),
    Sound: _build_spec(Sound, table="sounds"),
    Person: _build_spec(Person, table="persons"),
    Software: _build_spec(Software, table="software"),
}


def spec_for(record_type: str | type[Record]) -> ModelSpec:
    """Resolve a type name or model class to its ModelSpec."""
    if isinstance(record_type, str):
        cls = MODEL_BY_NAME.get(record_type)
        if cls is None:
            known = ", ".join(sorted(MODEL_BY_NAME)) or "(none)"
            raise ValueError(f"unknown record type {record_type!r}; known types: {known}")
        return SPECS[cls]
    if isinstance(record_type, type) and record_type in SPECS:
        return SPECS[record_type]
    raise TypeError(f"not a Record class: {record_type!r}")


def stored_models() -> tuple[type[Record], ...]:
    """Every stored Record model in registration order."""
    return MODELS
