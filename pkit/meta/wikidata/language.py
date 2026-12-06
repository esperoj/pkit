"""Language policy for Wikidata plans: tags, fallbacks, titles, and i18n.

extract.py decodes claim values; this module decides which language tag
matches which display language and how labels, monolingual text, and
descriptions fall back. Plans declare the properties that carry an item's
language (P103/P407) and its own text (P1559/P1476), so the client stays
free of per-model knowledge.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

__all__ = [
    "LANG_QIDS",
    "PRIMARY_LANGS",
    "LanguageRule",
    "choose_lang",
    "description",
    "detect_orig_lang",
    "matches_lang",
    "normalize_lang",
    "pick_text",
]

PRIMARY_LANGS = ("en", "vi", "zh")
_LANG_TAGS: dict[str, tuple[str, ...]] = {
    "zh": (
        "zh-hans",
        "zh-cn",
        "zh",
        "zh-sg",
        "zh-hant",
        "zh-tw",
        "zh-hk",
        "zh-mo",
        "zh-classical",
        "lzh",
        "yue",
        "zh-yue",
    ),
    "en": ("en", "en-gb", "en-us"),
    "vi": ("vi",),
}
_ZH_ALIASES = frozenset({*_LANG_TAGS["zh"], "cmn", "wuu"})
LANG_QIDS: dict[str, str] = {
    "Q1860": "en",  # English
    "Q9199": "vi",  # Vietnamese
    "Q7850": "zh",  # Chinese
    "Q9192": "zh",  # Mandarin Chinese
    "Q727694": "zh",  # Standard Chinese
    "Q37041": "zh",  # Classical Chinese
    "Q13414913": "zh",  # Simplified Chinese
    "Q18130932": "zh",  # Traditional Chinese
    "Q9186": "zh",  # Cantonese
    "Q5287": "ja",  # Japanese
    "Q9176": "ko",  # Korean
    "Q150": "fr",  # French
    "Q188": "de",  # German
    "Q1321": "es",  # Spanish
    "Q652": "it",  # Italian
    "Q5146": "pt",  # Portuguese
    "Q7737": "ru",  # Russian
    "Q13955": "ar",  # Arabic
    "Q397": "la",  # Latin
    "Q7411": "nl",  # Dutch
    "Q809": "pl",  # Polish
    "Q9217": "th",  # Thai
    "Q9240": "id",  # Indonesian
    "Q9027": "sv",  # Swedish
    "Q9043": "no",  # Norwegian
    "Q1568": "hi",  # Hindi
    "Q11059": "sa",  # Sanskrit
}


class _View(Protocol):
    """The slice of EntityView the language rules need.

    Members are read-only: EntityView is a frozen dataclass, and frozen
    attributes cannot satisfy read-write protocol members.
    """

    @property
    def raw(self) -> dict[str, Any]: ...

    @property
    def lang(self) -> str: ...

    @property
    def orig_lang(self) -> str: ...


def normalize_lang(code: str) -> str:
    tag = code.strip().lower().replace("_", "-")
    if not tag:
        return ""
    if tag in _ZH_ALIASES or tag.startswith("zh-"):
        return "zh"
    if tag == "en" or tag.startswith("en-"):
        return "en"
    if tag == "vi" or tag.startswith("vi-"):
        return "vi"
    return tag


def matches_lang(raw_code: str, wanted: str) -> bool:
    """True when a wire language tag belongs to the wanted display language."""
    code = raw_code.strip().lower().replace("_", "-")
    if not code:
        return False
    if wanted in _LANG_TAGS:
        return code in _LANG_TAGS[wanted] or code.startswith(f"{wanted}-")
    target = wanted.lower()
    return code == target or code.startswith(f"{target}-")


def _tags_for(lang: str, available: Iterable[str]) -> list[str]:
    if lang in _LANG_TAGS:
        return list(_LANG_TAGS[lang])
    tags = [lang]
    base, sep, _ = lang.partition("-")
    if sep and base:
        tags.append(base)
    prefix = f"{base or lang}-"
    tags.extend(sorted(key for key in available if key.startswith(prefix) and key not in tags))
    return tags


def _exact_from_layers(layers: Sequence[Mapping[str, str]], lang: str) -> str:
    available = {key for layer in layers for key in layer}
    for tag in _tags_for(lang, available):
        for layer in layers:
            value = layer.get(tag)
            if value:
                return value
    return ""


def pick_text(
    layers: Sequence[Mapping[str, str]],
    *,
    lang: str,
    fallback: bool = True,
    orig_lang: str = "",
) -> str:
    """Pick text from ordered label/text layers for lang.

    Without fallback only lang and its regional tags match. With fallback
    the order is lang, en, vi, zh, orig_lang, then any available value.
    """
    if not fallback:
        return _exact_from_layers(layers, lang)
    order: list[str] = []
    for cand in (lang, *PRIMARY_LANGS, orig_lang):
        if cand and cand not in order:
            order.append(cand)
    for cand in order:
        hit = _exact_from_layers(layers, cand)
        if hit:
            return hit
    for layer in layers:
        for value in layer.values():
            if value:
                return value
    return ""


def _tracked_langs(orig_lang: str) -> tuple[str, ...]:
    langs = list(PRIMARY_LANGS)
    if orig_lang and orig_lang not in PRIMARY_LANGS:
        langs.append(orig_lang)
    return tuple(sorted(langs))


def description() -> Callable[[_View], str]:
    """Extract an entity's description in the view language."""

    def _extract(view: _View) -> str:
        from pkit.meta.wikidata.extract import text_map

        return pick_text(
            (text_map(view.raw.get("descriptions")),),
            lang=view.lang,
            orig_lang=view.orig_lang,
        )

    return _extract


@dataclass(frozen=True)
class LanguageRule:
    """One plan's language detection and display-text policy.

    code_prop points at language items (their P424/P305/P218 code names the
    language). text_prop is the monolingual-text claim that names the item
    and tags its own language. text_key is the extra["i18n"] key ("name"
    for people, "title" for works). label_props lists claim properties whose
    item references are rendered as labels, so callers can warm them in one
    batch before extracting.
    """

    code_prop: str
    text_prop: str
    text_key: str
    label_props: tuple[str, ...] = ()
    monolingual_first: bool = False

    def _layers(self, view: _View) -> tuple[Mapping[str, str], ...]:
        from pkit.meta.wikidata.extract import monolingual_map, text_map

        labels = text_map(view.raw.get("labels"))
        monolingual = monolingual_map(view.raw, self.text_prop)
        if self.monolingual_first:
            return (monolingual, labels)
        return (labels, monolingual)

    def title(self, view: _View) -> str:
        """The item's main text: title for works, name for people."""
        return pick_text(self._layers(view), lang=view.lang, orig_lang=view.orig_lang)

    def i18n(self, view: _View) -> dict[str, Any]:
        """extra["i18n"] for en, vi, zh, plus orig_lang when outside those."""
        from pkit.meta.wikidata.extract import text_map

        layers = self._layers(view)
        descriptions = text_map(view.raw.get("descriptions"))
        i18n: dict[str, dict[str, str]] = {}
        for code in _tracked_langs(view.orig_lang):
            entry: dict[str, str] = {}
            text = pick_text(layers, lang=code, fallback=False)
            if text:
                entry[self.text_key] = text
            desc = pick_text((descriptions,), lang=code, fallback=False)
            if desc:
                entry["description"] = desc
            if entry:
                i18n[code] = entry
        return {"i18n": i18n} if i18n else {}


def choose_lang(pref: str, orig_lang: str) -> str:
    """Resolve a requested language; auto uses the original if it is primary."""
    preferred = pref.strip().lower() or "auto"
    if preferred != "auto":
        return preferred
    return orig_lang if orig_lang in PRIMARY_LANGS else "en"


def detect_orig_lang(
    rule: LanguageRule,
    entity: dict[str, Any],
    *,
    resolve_codes: Callable[[Sequence[str]], list[str]],
) -> str:
    """The item's original language when unambiguous, else ''.

    Language items come from rule.code_prop; their P424/P305/P218 codes are
    resolved by resolve_codes (the client batches that lookup). When no
    language item is linked, the monolingual text tags on rule.text_prop
    are used instead.
    """
    from pkit.meta.wikidata.extract import extract_item_ids, monolingual_map

    qids = extract_item_ids(entity, rule.code_prop)
    if qids:
        codes = resolve_codes(qids)
        return codes[0] if len(codes) == 1 else ""
    monolingual = monolingual_map(entity, rule.text_prop)
    codes = list(
        dict.fromkeys(normalized for tag in monolingual if (normalized := normalize_lang(tag)))
    )
    return codes[0] if len(codes) == 1 else ""
