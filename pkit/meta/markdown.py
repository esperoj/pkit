"""Render records as Markdown with YAML frontmatter, or as JSON.

Emit-only: pkit never reads a .md file back, so the YAML writer is a few
stdlib functions, not a parser or a dependency. Strings that could be read
as another YAML scalar (numbers, dates, booleans, reserved words) are
double-quoted with JSON escaping, which is valid YAML.
"""

import json
import re
from collections.abc import Mapping
from dataclasses import fields
from typing import Any

from pkit.meta.models import Record

__all__ = ["as_mapping", "render_json", "render_markdown"]

_RESERVED = frozenset(
    {
        "",
        "~",
        "null",
        "true",
        "false",
        "yes",
        "no",
        "on",
        "off",
        "y",
        "n",
        ".nan",
        ".inf",
        "-.inf",
    }
)
# Plain when it starts with a letter (any script) and holds only characters
# that never need escaping inside a YAML plain scalar. Everything else —
# dates, numbers, URLs, reserved words — is quoted.
_PLAIN = re.compile(r"^[^\W\d_][\w .,'()\-]*$", re.UNICODE)
_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def _scalar(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if text == text.strip() and text.lower() not in _RESERVED and _PLAIN.match(text):
        return text
    return json.dumps(text, ensure_ascii=False)


def _key(value: str) -> str:
    if value.lower() in _RESERVED or not _KEY.match(value):
        return json.dumps(value, ensure_ascii=False)
    return value


def _is_empty(value: Any) -> bool:
    """Drop-empty test: '', 0, [], {} and None are empty — booleans are
    values, not numbers, so False survives."""
    return not isinstance(value, bool) and value in ("", 0, [], {}, None)


def _clean(value: Any) -> Any:
    """Drop empty fields and list entries; empty means '' / 0 / [] / {}."""
    if isinstance(value, Mapping):
        cleaned = {key: _clean(item) for key, item in value.items()}
        return {key: item for key, item in cleaned.items() if not _is_empty(item)}
    if isinstance(value, (list, tuple)):
        return [item for item in (_clean(entry) for entry in value) if not _is_empty(item)]
    return value


def as_mapping(record: Record) -> dict[str, Any]:
    """A record as an ordered plain dict, empty fields removed."""
    return _clean({item.name: getattr(record, item.name) for item in fields(record)})


def _yaml_lines(data: Mapping[str, Any], indent: int = 0) -> list[str]:
    pad = "  " * indent
    lines: list[str] = []
    for key, value in data.items():
        prefix = f"{pad}{_key(key)}:"
        if isinstance(value, Mapping):
            lines.append(prefix)
            lines.extend(_yaml_lines(value, indent + 1))
        elif isinstance(value, (list, tuple)):
            lines.append(prefix)
            for item in value:
                if isinstance(item, Mapping):
                    lines.append(f"{pad}  -")
                    lines.extend(_yaml_lines(item, indent + 2))
                else:
                    lines.append(f"{pad}  - {_scalar(item)}")
        else:
            lines.append(f"{prefix} {_scalar(value)}")
    return lines


def render_markdown(record: Record) -> str:
    """One frontmatter block plus the trailing newline; the body stays empty."""
    lines = ["---", *_yaml_lines(as_mapping(record)), "---"]
    return "\n".join(lines) + "\n"


def render_json(record: Record) -> str:
    """The same mapping as JSON, with a trailing newline."""
    return json.dumps(as_mapping(record), ensure_ascii=False, indent=2) + "\n"
