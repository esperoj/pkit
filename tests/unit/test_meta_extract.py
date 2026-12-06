"""Extractor and language-rule contracts.

Plan authors compose claim/claims/kind_of/... and a LanguageRule — that
composition is the public surface under test. Cases are tables of (entity,
extractor, expected), so each branch (ranks, datavalue types, time
precisions, language fallbacks, malformed claims) is one table row, not
one test.
"""

import pytest

from pkit.meta.wikidata.extract import (
    EntityView,
    claim,
    claims,
    ext_ids,
    has_claim,
    has_class,
    item_ids,
    kind_of,
)
from pkit.meta.wikidata.language import (
    LanguageRule,
    description,
    matches_lang,
    normalize_lang,
    pick_text,
)

PERSON_LANGUAGE = LanguageRule(code_prop="P103", text_prop="P1559", text_key="name")
WORK_LANGUAGE = LanguageRule(
    code_prop="P407",
    text_prop="P1476",
    text_key="title",
    monolingual_first=True,
)


def item_stmt(prop: str, qid: str, *, rank: str = "normal", entity_type: str = "item") -> dict:
    return {
        "mainsnak": {
            "snaktype": "value",
            "property": prop,
            "datavalue": {
                "type": "wikibase-entityid",
                "value": {"entity-type": entity_type, "id": qid},
            },
        },
        "rank": rank,
    }


def str_stmt(prop: str, value: str, *, rank: str = "normal") -> dict:
    return {
        "mainsnak": {
            "snaktype": "value",
            "property": prop,
            "datavalue": {"type": "string", "value": value},
        },
        "rank": rank,
    }


def mono_stmt(prop: str, lang: str, text: str) -> dict:
    return {
        "mainsnak": {
            "snaktype": "value",
            "property": prop,
            "datavalue": {"type": "monolingualtext", "value": {"language": lang, "text": text}},
        },
        "rank": "normal",
    }


def time_stmt(prop: str, iso: str, precision: int = 11) -> dict:
    return {
        "mainsnak": {
            "snaktype": "value",
            "property": prop,
            "datavalue": {"type": "time", "value": {"time": iso, "precision": precision}},
        },
        "rank": "normal",
    }


def view(raw: dict, labels: dict | None = None, **kwargs) -> EntityView:
    return EntityView(raw, labels or {}, **kwargs)


# --- claims: ranks and datavalue types ---------------------------------------


def test_claims_drop_deprecated_and_prefer_preferred():
    raw = {
        "claims": {
            "P50": [
                item_stmt("P50", "Q1", rank="deprecated"),
                item_stmt("P50", "Q2", rank="normal"),
            ]
        }
    }
    assert claims("P50")(view(raw, {"Q2": {"en": "Second"}})) == ["Second"]

    raw["claims"]["P50"].append(item_stmt("P50", "Q3", rank="preferred"))
    assert claims("P50")(view(raw, {"Q2": {"en": "Second"}, "Q3": {"en": "Third"}})) == ["Third"]


def test_claims_decode_every_datavalue_type():
    raw = {
        "claims": {
            "P999": [
                {"mainsnak": {"snaktype": "novalue"}},  # no datavalue: skipped
                {"mainsnak": {"snaktype": "value", "property": "P999"}},  # datavalue missing
                item_stmt("P999", "P31", entity_type="property"),  # non-item: no label
                str_stmt("P999", "plain"),
                time_stmt("P999", "+2001-02-03T00:00:00Z"),
                {
                    "mainsnak": {
                        "snaktype": "value",
                        "property": "P999",
                        "datavalue": {"type": "quantity", "value": {"amount": "+7"}},
                    },
                    "rank": "normal",
                },
                {
                    "mainsnak": {
                        "snaktype": "value",
                        "property": "P999",
                        "datavalue": {"type": "globecoordinate", "value": {"longitude": 1}},
                    },
                    "rank": "normal",
                },
                mono_stmt("P999", "en", "mono"),
            ]
        }
    }

    assert claims("P999")(view(raw)) == ["plain", "2001-02-03", "7", "mono"]


@pytest.mark.parametrize(
    ("dtype", "value"),
    [
        ("wikibase-entityid", "not-a-map"),
        ("monolingualtext", "not-a-map"),
        ("time", "not-a-map"),
        ("quantity", "not-a-map"),
        ("string", None),
    ],
)
def test_claims_skip_wrongly_shaped_datavalues(dtype, value):
    raw = {
        "claims": {
            "P999": [
                {
                    "mainsnak": {
                        "snaktype": "value",
                        "datavalue": {"type": dtype, "value": value},
                    },
                    "rank": "normal",
                }
            ]
        }
    }

    assert claims("P999")(view(raw)) == []


@pytest.mark.parametrize("lang", ["en", "fr"])
def test_claims_lang_filter_keeps_only_that_language(lang):
    raw = {
        "claims": {
            "P1476": [
                mono_stmt("P1476", "en", "English"),
                mono_stmt("P1476", "fr", "Français"),
                mono_stmt("P1476", "", "no language"),  # empty language: dropped
            ]
        }
    }

    assert claims("P1476", lang=lang)(view(raw)) == ["English" if lang == "en" else "Français"]


def test_work_title_skips_malformed_monolinguals():
    raw = {
        "claims": {
            "P1476": [
                {"mainsnak": {"snaktype": "novalue"}},  # no datavalue
                str_stmt("P1476", "string, not monolingual"),
                mono_stmt("P1476", "", "empty language"),
                mono_stmt("P1476", "en", ""),  # empty text
                mono_stmt("P1476", "en", "Real Title"),
            ]
        },
        "labels": {"en": {"value": "Fallback"}},
    }

    assert WORK_LANGUAGE.title(view(raw)) == "Real Title"


@pytest.mark.parametrize("claims_map", ["junk", {"P31": "junk"}, {"P31": [42]}])
def test_malformed_claims_containers_are_skipped(claims_map):
    assert claims("P31")(view({"claims": claims_map})) == []


def test_claim_without_values_is_empty():
    assert claim("P569")(view({})) == ""


# --- time precisions ----------------------------------------------------------


@pytest.mark.parametrize(
    ("iso", "precision", "expected"),
    [
        ("+1952-03-11T00:00:00Z", 11, "1952-03-11"),
        ("+1952-03-11T00:00:00Z", 10, "1952-03"),  # month precision
        ("+1952-03-11T00:00:00Z", 9, "1952"),  # year precision
        ("+1952-03-00T00:00:00Z", 11, "1952-03"),  # day 00
        ("-0044-03-15T00:00:00Z", 11, "-0044-03-15"),  # BC year keeps its sign
        ("junk", 11, "junk"),  # no date parts: stays raw
    ],
)
def test_time_precision_formats(iso, precision, expected):
    raw = {"claims": {"P577": [time_stmt("P577", iso, precision)]}}

    assert claim("P577")(view(raw)) == expected


# --- item references: item_ids, has_class, has_claim, kind_of ------------------


def test_item_ids_skip_non_item_entities():
    raw = {
        "claims": {
            "P31": [
                {"mainsnak": {"snaktype": "novalue"}},  # no value at all
                item_stmt("P31", "Q5"),
                item_stmt("P31", "P31", entity_type="property"),
            ]
        }
    }

    assert item_ids("P31")(view(raw)) == ["Q5"]
    assert has_class("Q5")(view(raw))
    assert not has_class("P31")(view(raw))
    assert has_claim("P31")(view(raw))  # any concrete claim value
    assert not has_claim("P31")(view({"claims": {"P31": [{"mainsnak": {"snaktype": "novalue"}}]}}))


def test_kind_of_skips_unmapped_qids():
    raw = {"claims": {"P31": [item_stmt("P31", "Q999"), item_stmt("P31", "Q11424")]}}

    assert kind_of({"Q11424": "movie"}, default="video")(view(raw)) == "movie"
    assert kind_of({})(view(raw)) == ""  # nothing maps: default stays ""


# --- external identifiers ------------------------------------------------------


def test_ext_ids_skip_non_strings_and_duplicates():
    raw = {
        "claims": {
            "P345": [
                {"mainsnak": {"snaktype": "novalue"}},
                str_stmt("P345", "tt1"),
                str_stmt("P345", "tt1"),
                item_stmt("P345", "Q1"),
            ]
        }
    }

    assert ext_ids(P345="imdb")(view(raw)) == ["imdb:tt1"]


# --- label layers and language fallbacks ---------------------------------------


def test_name_layers_skip_malformed_entries():
    raw = {"labels": {"en": "raw-string", "fr": {"value": ""}, "de": {"value": "ok"}}}

    assert PERSON_LANGUAGE.title(EntityView(raw, {}, lang="de")) == "ok"


def test_name_falls_back_to_any_available_language():
    raw = {"labels": {"fr": {"value": "Seulement français"}}}

    assert PERSON_LANGUAGE.title(view(raw)) == "Seulement français"


def test_name_matches_regional_language_tags():
    # language codes are lowercase on the wire (client normalizes requests)
    both = {"labels": {"fr": {"value": "français"}, "fr-ca": {"value": "canadien"}}}
    base_only = {"labels": {"fr": {"value": "français"}}}

    assert PERSON_LANGUAGE.title(view(both, lang="fr-ca")) == "canadien"
    assert PERSON_LANGUAGE.title(view(base_only, lang="fr-ca")) == "français"  # base tag fallback


def test_label_of_uncached_qid_is_empty():
    assert EntityView({}, {}).label("Q1") == ""


def test_label_with_cached_empty_value_falls_through():
    assert EntityView({}, {"Q1": {"en": ""}}).label("Q1") == ""


# --- language helpers ----------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("", ""),
        (" EN_gb ", "en"),
        ("vi-VN", "vi"),
        ("zh-Hant", "zh"),
        ("cmn", "zh"),
        ("fr-CA", "fr-ca"),
    ],
)
def test_normalize_lang(code, expected):
    assert normalize_lang(code) == expected


@pytest.mark.parametrize(
    ("code", "wanted", "expected"),
    [
        ("", "en", False),
        ("en-gb", "en", True),
        ("zh-hans", "zh", True),
        ("fr-ca", "fr", True),
        ("fr-ca", "en", False),
        ("de-de", "de-DE", True),
    ],
)
def test_matches_lang(code, wanted, expected):
    assert matches_lang(code, wanted) is expected


def test_pick_text_falls_back_through_primary_then_any_layer():
    layers = ({"fr": "français"}, {"de": "deutsch"})

    assert pick_text(layers, lang="en") == "français"
    assert pick_text(({"en": "english"},), lang="en") == "english"
    assert pick_text(({},), lang="en") == ""


def test_description_uses_the_view_language():
    raw = {"descriptions": {"en": {"value": "writer"}}}

    assert description()(view(raw)) == "writer"
    assert description()(view({"descriptions": {"fr": {"value": "écrivain"}}}, lang="fr")) == (
        "écrivain"
    )


def test_language_rule_i18n_tracks_primary_and_original_languages():
    raw = {
        "labels": {"en": {"value": "Name"}, "ja": {"value": "名前"}},
        "descriptions": {"en": {"value": "desc"}},
    }

    assert PERSON_LANGUAGE.i18n(view(raw, orig_lang="ja")) == {
        "i18n": {
            "en": {"name": "Name", "description": "desc"},
            "ja": {"name": "名前"},
        }
    }
    assert PERSON_LANGUAGE.i18n(view({})) == {}
