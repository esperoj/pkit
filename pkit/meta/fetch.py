"""Fetch external metadata into a record: the stateless pkit.meta entry point.

A source is a Wikidata QID or URL. There is no local database: the record
is returned to the caller (the CLI renders Markdown or JSON) and forgotten.
"""

from pkit.meta import config
from pkit.meta.models import Record
from pkit.meta.wikidata.client import WikidataClient, parse_qid

__all__ = ["VALID_LANGS", "fetch"]

VALID_LANGS = ("auto", "en", "vi", "zh")


def _client() -> WikidataClient:
    return WikidataClient()


def _resolve_lang(lang: str | None, default: str) -> str:
    # str() keeps a non-string TOML value (lang = 1) a usage error, not a crash.
    value = str(default if lang is None else lang).strip().lower()
    if value not in VALID_LANGS:
        choices = ", ".join(VALID_LANGS)
        raise ValueError(f"unsupported language {value!r}; choose from {choices}")
    return value


def fetch(source: str, *, lang: str | None = None) -> Record:
    """Fetch one source item as a record.

    source is a Wikidata QID (wikidata:Q42) or URL; lang selects the main
    display language (auto|en|vi|zh), defaulting to [meta] lang /
    $PKIT_META_LANG. ValueError covers unsupported sources, missing items,
    and item shapes no plan handles.
    """
    qid = parse_qid(source)
    if qid is None:
        raise ValueError(f"unsupported source: {source!r}")
    target_lang = _resolve_lang(lang, config.load().lang)
    return _client().fetch(qid, lang=target_lang)
