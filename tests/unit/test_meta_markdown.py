"""Markdown/YAML and JSON emission: the stateless output contract.

The YAML writer is emit-only, so these tests pin the bytes a note starts
with: field order, omitted empties, block lists, nested i18n, and quoting
for scalars that another YAML reader would otherwise retype.
"""

import json

from pkit.meta.markdown import as_mapping, render_json, render_markdown
from pkit.meta.models import Person, Text


def test_markdown_is_frontmatter_only_and_omits_empty_fields():
    record = Text(
        title="Pandora Hearts",
        kind="manga",
        publication_date="2006-06-26",
        authors=["Jun Mochizuki"],
        identifiers=["wikidata:Q4001"],
    )

    assert render_markdown(record) == (
        "---\n"
        "type: text\n"
        "title: Pandora Hearts\n"
        "kind: manga\n"
        'publication_date: "2006-06-26"\n'
        "authors:\n"
        "  - Jun Mochizuki\n"
        "identifiers:\n"
        '  - "wikidata:Q4001"\n'
        "---\n"
    )


def test_markdown_nests_i18n_as_yaml_blocks():
    record = Person(
        name="劉慈欣",
        identifiers=["wikidata:Q2003"],
        i18n={
            "en": {"name": "Liu Cixin", "description": "Chinese writer"},
            "zh": {"name": "刘慈欣", "description": "中国科幻作家"},
        },
    )

    assert render_markdown(record) == (
        "---\n"
        "type: person\n"
        "name: 劉慈欣\n"
        "identifiers:\n"
        '  - "wikidata:Q2003"\n'
        "i18n:\n"
        "  en:\n"
        "    name: Liu Cixin\n"
        "    description: Chinese writer\n"
        "  zh:\n"
        "    name: 刘慈欣\n"
        "    description: 中国科幻作家\n"
        "---\n"
    )


def test_reserved_and_numeric_looking_strings_are_quoted():
    record = Text(title="true", series=["null", "1984", "a: b", "#tag", " padded "])

    assert render_markdown(record) == (
        "---\n"
        "type: text\n"
        'title: "true"\n'
        "series:\n"
        '  - "null"\n'
        '  - "1984"\n'
        '  - "a: b"\n'
        '  - "#tag"\n'
        '  - " padded "\n'
        "---\n"
    )


def test_reserved_language_keys_are_quoted():
    record = Person(name="Knut Hamsun", i18n={"no": {"name": "Knut Hamsun"}})

    assert render_markdown(record) == (
        '---\ntype: person\nname: Knut Hamsun\ni18n:\n  "no":\n    name: Knut Hamsun\n---\n'
    )


def test_json_is_the_same_mapping():
    record = Text(title="Pandora Hearts", authors=["Jun Mochizuki"], identifiers=["wikidata:Q1"])

    assert json.loads(render_json(record)) == as_mapping(record)
    assert render_json(record).endswith("\n")
    assert "Pandora Hearts" in render_json(record)  # UTF-8, not escaped
