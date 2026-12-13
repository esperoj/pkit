"""The meta fetch pipeline: source -> Wikidata client -> record, wire faked.

There is no database in the loop. The fixture replaces the transport, so
everything above it — URL/QID parsing, plan selection, label batching,
language rules, record construction — is the real code.
"""

import json

import pytest
from wikidata_entities import (
    _item_stmt,
    _mono_stmt,
    _str_stmt,
    entity,
    film_entity,
    film_labels,
    game_entity,
    song_entity,
    text_entity,
)

from pkit.meta.fetch import fetch
from pkit.meta.models import Person, Software, Sound, Text, Video
from pkit.meta.wikidata import API_URL, WikidataClient


def test_fetch_person_returns_record_and_identifiers(wikidata):
    wikidata.on(API_URL, json={"entities": {"Q42": entity()}})

    person = fetch("wikidata:Q42")

    assert isinstance(person, Person)
    assert person.name == "Douglas Adams"
    assert person.birth_date == "1952-03-11"
    assert person.identifiers == ["wikidata:Q42", "viaf:113230702"]
    assert person.i18n == {"en": {"name": "Douglas Adams", "description": "writer"}}
    request = wikidata.requests[0]
    assert request["method"] == "GET"
    assert request["url"] == API_URL
    assert request["params"]["ids"] == "Q42"
    assert request["params"]["format"] == "json"


def test_fetch_accepts_wikidata_urls(wikidata):
    wikidata.on(API_URL, json={"entities": {"Q42": entity()}})

    person = fetch("https://www.wikidata.org/wiki/Q42")

    assert isinstance(person, Person)
    assert person.name == "Douglas Adams"


def test_fetch_text_flattens_authors_to_names(wikidata):
    wikidata.enqueue(json={"entities": {"Q187655": text_entity()}})
    wikidata.enqueue(json={"entities": {"Q42": entity()}})

    text = fetch("wikidata:Q187655")

    assert isinstance(text, Text)
    assert text.kind == "novel"
    assert text.title == "The Hitchhiker's Guide to the Galaxy"
    assert text.authors == ["Douglas Adams"]
    assert "wikidata:Q187655" in text.identifiers
    assert not hasattr(text, "author_ids")
    assert len(wikidata.requests) == 2  # entity + one batched author-label warm


def test_fetch_imports_wikidata_game(wikidata):
    wikidata.enqueue(json={"entities": {"Q82050": game_entity()}})
    wikidata.enqueue(
        json={
            "entities": {
                "Q10680": {"id": "Q10680", "labels": {"en": {"value": "PlayStation 2"}}},
                "Q1193867": {"id": "Q1193867", "labels": {"en": {"value": "Tales"}}},
                "Q1781791": {"id": "Q1781791", "labels": {"en": {"value": "Namco Tales Studio"}}},
                "Q203597": {"id": "Q203597", "labels": {"en": {"value": "Nintendo 3DS"}}},
                "Q309996": {"id": "Q309996", "labels": {"en": {"value": "Namco"}}},
                "Q744038": {
                    "id": "Q744038",
                    "labels": {"en": {"value": "role-playing video game"}},
                },
            }
        }
    )

    game = fetch("wikidata:Q82050")

    assert isinstance(game, Software)
    assert len(wikidata.requests) == 2  # 1 entity fetch + 1 batched label warm
    assert game.title == "Tales of the Abyss"
    assert game.kind == "game"
    assert game.publication_date == "2005-12-15"
    assert game.description == "2005 video game"
    assert game.series == ["Tales"]
    assert game.developers == ["Namco Tales Studio"]
    assert game.publishers == ["Namco"]
    assert game.platforms == ["PlayStation 2", "Nintendo 3DS"]
    assert game.genres == ["role-playing video game"]
    assert game.identifiers[:4] == [
        "wikidata:Q82050",
        "igdb:tales-of-the-abyss",
        "mobygames:27617",
        "redump:25771",
    ]


def test_fetch_imports_wikidata_film(wikidata):
    wikidata.enqueue(json={"entities": {"Q900001": film_entity()}})
    wikidata.enqueue(text=film_labels())

    film = fetch("wikidata:Q900001")

    assert isinstance(film, Video)
    assert len(wikidata.requests) == 2  # 1 entity fetch + 1 batched label warm
    assert film.title == "Ghost in the Shell"
    assert film.kind == "movie"
    assert film.publication_date == "1995-11-18"
    assert film.lang == "Japanese"  # taxonomy fields stay English
    assert film.duration == 4800
    assert film.directors == ["Mamoru Oshii"]
    assert film.publishers == ["Production I.G"]
    assert film.genres == ["science fiction"]
    assert "imdb:tt0000001" in film.identifiers
    assert film.i18n == {"en": {"title": "Ghost in the Shell", "description": "1995 animated film"}}


def test_fetch_film_directors_and_publishers_follow_the_requested_lang(wikidata):
    """Proper-name fields (directors, publishers) honor the fetch language
    like Software's developers do; taxonomy fields stay English."""
    labels = json.dumps(
        {
            "entities": {
                "Q5287": {"id": "Q5287", "labels": {"en": {"value": "Japanese"}}},
                "Q900010": {
                    "id": "Q900010",
                    "labels": {"en": {"value": "Mamoru Oshii"}, "vi": {"value": "Oshii Mamoru"}},
                },
                "Q900011": {
                    "id": "Q900011",
                    "labels": {
                        "en": {"value": "Production I.G"},
                        "vi": {"value": "I.G Production"},
                    },
                },
                "Q900012": {"id": "Q900012", "labels": {"en": {"value": "science fiction"}}},
            }
        }
    )
    wikidata.enqueue(json={"entities": {"Q900001": film_entity()}})
    wikidata.enqueue(text=labels)

    film = fetch("wikidata:Q900001", lang="vi")

    assert isinstance(film, Video)
    assert film.directors == ["Oshii Mamoru"]
    assert film.publishers == ["I.G Production"]
    assert film.genres == ["science fiction"]  # taxonomy stays English


def test_fetch_imports_wikidata_song(wikidata):
    labels = json.dumps(
        {
            "entities": {
                "Q900020": {"id": "Q900020", "labels": {"en": {"value": "TK"}}},
                "Q900021": {"id": "Q900021", "labels": {"en": {"value": "Sony Music"}}},
                "Q900022": {"id": "Q900022", "labels": {"en": {"value": "rock"}}},
            }
        }
    )
    wikidata.enqueue(json={"entities": {"Q900002": song_entity()}})
    wikidata.enqueue(text=labels)

    song = fetch("wikidata:Q900002")

    assert isinstance(song, Sound)
    assert song.title == "Unravel"
    assert song.kind == "song"
    assert song.publication_date == "2014-07-23"
    assert song.duration == 240
    assert song.performers == ["TK"]
    assert song.publishers == ["Sony Music"]
    assert song.genres == ["rock"]
    assert "isrc:XX0000000000" in song.identifiers
    assert "musicbrainz:0b0c1b1a-2d3e-4f5a-6b7c-8d9e0f1a2b3c" in song.identifiers


def test_fetch_song_performers_and_publishers_follow_the_requested_lang(wikidata):
    """Like the film's directors: proper names follow the fetch language,
    genres stay the English taxonomy."""
    labels = json.dumps(
        {
            "entities": {
                "Q900020": {
                    "id": "Q900020",
                    "labels": {"en": {"value": "TK"}, "vi": {"value": "TK Việt"}},
                },
                "Q900021": {
                    "id": "Q900021",
                    "labels": {"en": {"value": "Sony Music"}, "vi": {"value": "Nhạc Sony"}},
                },
                "Q900022": {"id": "Q900022", "labels": {"en": {"value": "rock"}}},
            }
        }
    )
    wikidata.enqueue(json={"entities": {"Q900002": song_entity()}})
    wikidata.enqueue(text=labels)

    song = fetch("wikidata:Q900002", lang="vi")

    assert isinstance(song, Sound)
    assert song.performers == ["TK Việt"]
    assert song.publishers == ["Nhạc Sony"]
    assert song.genres == ["rock"]


def test_auto_chinese_work_uses_simplified_main_and_english_taxonomy(wikidata):
    book = {
        "id": "Q1001",
        "labels": {
            "en": {"value": "The Three-Body Problem"},
            "vi": {"value": "Tam thể"},
            "zh-hant": {"value": "三體"},
            "zh-hans": {"value": "三体"},
        },
        "descriptions": {
            "en": {"value": "science fiction novel"},
            "vi": {"value": "tiểu thuyết khoa học viễn tưởng"},
            "zh-hans": {"value": "刘慈欣创作的长篇科幻小说"},
            "zh-hant": {"value": "劉慈欣創作的長篇科幻小說"},
        },
        "claims": {
            "P31": [_item_stmt("P31", "Q8261")],
            "P407": [_item_stmt("P407", "Q7850")],
            "P1476": [
                _mono_stmt("P1476", "zh-hant", "三體"),
                _mono_stmt("P1476", "zh-hans", "三体"),
            ],
            "P123": [_item_stmt("P123", "Q2001")],
            "P136": [_item_stmt("P136", "Q2002")],
            "P50": [_item_stmt("P50", "Q2003")],
        },
    }
    labels = {
        "entities": {
            "Q2001": {
                "id": "Q2001",
                "labels": {
                    "en": {"value": "Chongqing Press"},
                    "zh-hans": {"value": "重庆出版社"},
                    "zh-hant": {"value": "重慶出版社"},
                },
            },
            "Q2002": {
                "id": "Q2002",
                "labels": {
                    "en": {"value": "science fiction"},
                    "zh-hans": {"value": "科幻小说"},
                },
            },
            "Q2003": {
                "id": "Q2003",
                "labels": {
                    "en": {"value": "Liu Cixin"},
                    "vi": {"value": "Lưu Từ Hân"},
                    "zh-hant": {"value": "劉慈欣"},
                    "zh-hans": {"value": "刘慈欣"},
                },
            },
            "Q7850": {
                "id": "Q7850",
                "labels": {"en": {"value": "Chinese"}, "zh-hans": {"value": "汉语"}},
            },
        }
    }
    wikidata.enqueue(json={"entities": {"Q1001": book}})
    wikidata.enqueue(json=labels)

    text = fetch("wikidata:Q1001")

    assert isinstance(text, Text)
    assert text.title == "三体"
    assert text.description == "刘慈欣创作的长篇科幻小说"
    assert text.publishers == ["重庆出版社"]
    assert text.lang == "Chinese"
    assert text.genres == ["science fiction"]
    assert text.authors == ["刘慈欣"]
    assert text.i18n == {
        "en": {"title": "The Three-Body Problem", "description": "science fiction novel"},
        "vi": {"title": "Tam thể", "description": "tiểu thuyết khoa học viễn tưởng"},
        "zh": {"title": "三体", "description": "刘慈欣创作的长篇科幻小说"},
    }


def test_explicit_lang_overrides_auto(wikidata):
    sw = {
        "id": "Q5001",
        "labels": {
            "en": {"value": "Sample App"},
            "vi": {"value": "Ứng dụng mẫu"},
            "zh-hans": {"value": "示例软件"},
            "zh-hant": {"value": "示例軟體"},
        },
        "claims": {
            "P31": [_item_stmt("P31", "Q166142")],
            "P407": [_item_stmt("P407", "Q1860"), _item_stmt("P407", "Q7850")],
            "P178": [_item_stmt("P178", "Q5002")],
            "P306": [_item_stmt("P306", "Q5003")],
        },
    }
    wikidata.enqueue(json={"entities": {"Q5001": sw}})
    wikidata.enqueue(
        json={
            "entities": {
                "Q5002": {
                    "id": "Q5002",
                    "labels": {"en": {"value": "Acme"}, "zh-hans": {"value": "甲公司"}},
                },
                "Q5003": {
                    "id": "Q5003",
                    "labels": {"en": {"value": "Linux"}, "zh-hans": {"value": "Linux内核"}},
                },
            }
        }
    )

    software = fetch("wikidata:Q5001", lang="zh")

    assert isinstance(software, Software)
    assert software.title == "示例软件"
    assert software.developers == ["甲公司"]
    assert software.platforms == ["Linux"]
    assert set(software.i18n) == {"en", "vi", "zh"}


def test_fetch_missing_item_raises(wikidata):
    wikidata.on(API_URL, json={"entities": {}})

    with pytest.raises(ValueError, match="wikidata item 'Q42' not found"):
        fetch("wikidata:Q42")


def test_fetch_unsupported_item_raises(wikidata):
    wikidata.on(
        API_URL, json={"entities": {"Q1": {"id": "Q1", "labels": {"en": {"value": "thing"}}}}}
    )

    with pytest.raises(ValueError, match="unsupported wikidata item 'Q1'"):
        fetch("wikidata:Q1")


def test_fetch_rejects_unordered_url():
    with pytest.raises(ValueError, match="unsupported source"):
        fetch("https://example.com/x")


def test_wikidata_redirect_answer_uses_the_canonical_id(wikidata):
    book = {
        "id": "Q100",
        "labels": {"en": {"value": "Redirected"}},
        "claims": {"P31": [_item_stmt("P31", "Q571")]},
    }
    wikidata.on(API_URL, json={"entities": {"Q100": book}})  # asked Q99, answered Q100

    text = fetch("wikidata:Q99")

    assert isinstance(text, Text)
    assert text.title == "Redirected"
    assert text.identifiers == ["wikidata:Q100"]


def test_wikidata_source_caches_fetches(wikidata):
    """A second fetch of the same key never hits the wire again."""
    wikidata.on(API_URL, json={"entities": {"Q42": entity()}})
    wikidata.enqueue(json={"entities": {"Q42": entity()}})
    wikidata.enqueue(json={"entities": {}})

    src = WikidataClient(http=wikidata)
    first = src.fetch("Q42")
    second = src.fetch("Q42")  # cache hit
    with pytest.raises(ValueError, match="not found"):
        src.fetch("Q99")  # answered once, marker cached
    with pytest.raises(ValueError, match="not found"):
        src.fetch("Q99")  # still cached

    assert first == second
    assert len(wikidata.requests) == 2  # Q42 once, Q99 once


@pytest.mark.parametrize(
    "entities",
    [{}, {"Q42": {"id": "Q42", "missing": ""}}, "junk"],
    ids=["empty-answer", "missing-marker", "junk-answer"],
)
def test_wikidata_missing_item_raises(wikidata, entities):
    wikidata.on(API_URL, json={"entities": entities})

    with pytest.raises(ValueError, match="wikidata item 'Q42' not found"):
        fetch("wikidata:Q42")


def test_wikidata_invalid_json_raises_type_error(wikidata):
    wikidata.on(API_URL, json=[1, 2])

    with pytest.raises(TypeError, match="invalid JSON"):
        fetch("wikidata:Q42")


def test_wikidata_api_error_raises_value_error(wikidata):
    wikidata.on(API_URL, json={"error": {"info": "unrecognized parameter"}})

    with pytest.raises(ValueError, match="Wikidata API error: unrecognized parameter"):
        fetch("wikidata:Q42")


def test_wikidata_labelless_entity_uses_empty_fields(wikidata):
    book = {"id": "Q300", "claims": {"P31": [_item_stmt("P31", "Q571")]}}
    wikidata.on(API_URL, json={"entities": {"Q300": book}})

    text = fetch("wikidata:Q300")

    assert isinstance(text, Text)
    assert text.title == ""
    assert text.i18n == {}
    assert text.identifiers == ["wikidata:Q300"]


@pytest.mark.parametrize(
    ("lang_claims", "expected_orig"),
    [
        ({"P305": [_str_stmt("P305", "es")]}, "es"),  # IETF tag via P305
        ({"P218": [_str_stmt("P218", "pt")]}, "pt"),  # ISO code via P218
        (
            {
                "P424": [
                    _item_stmt("P424", "Q1"),  # item-typed: not a language
                    {"mainsnak": {"snaktype": "novalue"}},  # no value
                    _str_stmt("P424", " "),  # blank: no language either
                ],
                "P305": [_str_stmt("P305", "")],  # empty: skipped
            },
            "",
        ),
        ({"P424": [_str_stmt("P424", "zh-Hant")]}, "zh"),  # folds into a primary lang
        ({"P424": [_str_stmt("P424", "vi-VN")]}, "vi"),  # regional variant
        ({"P424": [_str_stmt("P424", "fr-CA")]}, "fr-ca"),  # unknown regional stays
    ],
    ids=["p305", "p218", "junk", "zh-hant", "vi-regional", "fr-regional"],
)
def test_wikidata_unknown_lang_qid_resolution(wikidata, lang_claims, expected_orig):
    """P407 pointing at an unknown QID: the lang entity is fetched and decoded."""
    labels = {"en": {"value": "Book"}}
    if expected_orig:
        labels[expected_orig] = {"value": "Titre"}
    book = {
        "id": "Q500",
        "labels": labels,
        "claims": {"P31": [_item_stmt("P31", "Q571")], "P407": [_item_stmt("P407", "Q9001")]},
    }
    lang_entity = {"id": "Q9001", "labels": {"en": {"value": "Whatever"}}, "claims": lang_claims}
    wikidata.enqueue(json={"entities": {"Q500": book}})
    wikidata.enqueue(json={"entities": {"Q9001": lang_entity}})

    text = fetch("wikidata:Q500")

    assert isinstance(text, Text)
    if expected_orig:
        assert text.i18n[expected_orig] == {"title": "Titre"}
    else:
        assert list(text.i18n) == ["en"]


def test_wikidata_lang_entity_missing_leaves_orig_empty(wikidata):
    book = {
        "id": "Q501",
        "labels": {"en": {"value": "Book"}},
        "claims": {"P31": [_item_stmt("P31", "Q571")], "P407": [_item_stmt("P407", "Q9002")]},
    }
    wikidata.enqueue(json={"entities": {"Q501": book}})
    wikidata.enqueue(json={"entities": {"Q9002": {"id": "Q9002", "missing": ""}}})
    # the missing Q9002 is label-warmed once more (the lang field asks for it)
    wikidata.enqueue(json={"entities": {}})

    text = fetch("wikidata:Q501")

    assert isinstance(text, Text)
    assert list(text.i18n) == ["en"]
