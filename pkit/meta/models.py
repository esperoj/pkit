"""Record shapes: five ordinary frozen dataclasses, one flat vocabulary.

Absent values keep their empty defaults; the Markdown/JSON renderer omits
them, so a note only carries what the source actually provided. There is
no id, no table, and no link: the canonical source key lives in
``identifiers`` and relationships are plain names (a Text's ``authors``).
"""

from dataclasses import dataclass, field
from typing import Literal

__all__ = ["Person", "Record", "Software", "Sound", "Text", "Video"]


@dataclass(frozen=True, kw_only=True)
class Text:
    """One written work: book, novel, article, ... (kind picks)."""

    type: Literal["text"] = "text"
    title: str = ""
    kind: str = ""
    publication_date: str = ""
    lang: str = ""
    description: str = ""
    series: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    publishers: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    identifiers: list[str] = field(default_factory=list)
    i18n: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class Video:
    """A moving-picture work: movie, series, episode, anime, ... (kind picks).

    duration is seconds. directors and publishers are plain strings, like
    Software's developers.
    """

    type: Literal["video"] = "video"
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
    identifiers: list[str] = field(default_factory=list)
    i18n: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class Sound:
    """An audio work: song, album, single, podcast, ... (kind picks).

    duration is seconds. performers covers artists, narrators, and hosts;
    publishers covers record labels.
    """

    type: Literal["sound"] = "sound"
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
    identifiers: list[str] = field(default_factory=list)
    i18n: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class Person:
    """A human: author, creator, director, ... (one shape, no kinds)."""

    type: Literal["person"] = "person"
    name: str = ""
    gender: str = ""
    birth_date: str = ""
    death_date: str = ""
    country: str = ""
    occupations: list[str] = field(default_factory=list)
    identifiers: list[str] = field(default_factory=list)
    i18n: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class Software:
    """A program: application, library, OS, video game, ... (kind picks)."""

    type: Literal["software"] = "software"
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
    identifiers: list[str] = field(default_factory=list)
    i18n: dict[str, dict[str, str]] = field(default_factory=dict)


type Record = Text | Video | Sound | Person | Software
