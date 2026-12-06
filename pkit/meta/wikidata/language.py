"""Language policy for Wikidata plans: tags, fallbacks, titles, and i18n.

extract.py decodes claim values and owns the tag/text primitives; this
module decides which language tag matches which display language and how
labels, monolingual text, and descriptions fall back. Plans declare the
properties that carry an item's language (P103/P407) and its own text
(P1559/P1476), so the client stays free of per-model knowledge.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from pkit.meta.wikidata.extract import (
    PRIMARY_LANGS,
    EntityView,
    extract_item_ids,
    monolingual_map,
    normalize_lang,
    pick_text,
    text_map,
)

__all__ = [
    "LANG_QIDS",
    "LanguageRule",
    "choose_lang",
    "description",
    "detect_orig_lang",
]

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


def _tracked_langs(orig_lang: str) -> tuple[str, ...]:
    langs = list(PRIMARY_LANGS)
    if orig_lang and orig_lang not in PRIMARY_LANGS:
        langs.append(orig_lang)
    return tuple(sorted(langs))


def description() -> Callable[[EntityView], str]:
    """Extract an entity's description in the view language."""

    def _extract(view: EntityView) -> str:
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

    def _layers(self, view: EntityView) -> tuple[dict[str, str], ...]:
        labels = text_map(view.raw.get("labels"))
        monolingual = monolingual_map(view.raw, self.text_prop)
        if self.monolingual_first:
            return (monolingual, labels)
        return (labels, monolingual)

    def title(self, view: EntityView) -> str:
        """The item's main text: title for works, name for people."""
        return pick_text(self._layers(view), lang=view.lang, orig_lang=view.orig_lang)

    def i18n(self, view: EntityView) -> dict[str, Any]:
        """extra["i18n"] for en, vi, zh, plus orig_lang when outside those."""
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
    qids = extract_item_ids(entity, rule.code_prop)
    if qids:
        codes = resolve_codes(qids)
        return codes[0] if len(codes) == 1 else ""
    monolingual = monolingual_map(entity, rule.text_prop)
    codes = list(
        dict.fromkeys(normalized for tag in monolingual if (normalized := normalize_lang(tag)))
    )
    return codes[0] if len(codes) == 1 else ""
