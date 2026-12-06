"""WikidataSource: fetch entities via wbgetentities, batch-resolve labels."""

import re
from collections.abc import Sequence
from contextlib import closing
from typing import Any
from urllib.parse import parse_qs, urlparse

from pkit.lib import config
from pkit.lib.http import HttpClient, global_worker_proxy
from pkit.meta import config as meta_config
from pkit.meta.models import Record
from pkit.meta.source import Fetched
from pkit.meta.wikidata.extract import (
    EntityView,
    entity_lang_code,
    extract_item_ids,
    text_map,
)
from pkit.meta.wikidata.language import LANG_QIDS, choose_lang, detect_orig_lang
from pkit.meta.wikidata.plans import PLANS, WikidataPlan
from pkit.version import get_version

__all__ = ["API_URL", "WikidataSource"]

API_URL = "https://www.wikidata.org/w/api.php"
_BATCH_SIZE = 50

_QID_RE = re.compile(r"^Q[1-9]\d*$")
_QID_PATH_RE = re.compile(r"(?:^|/)(Q[1-9]\d*)(?:\.json)?$", re.IGNORECASE)


def _parse_qid(url: str) -> str | None:
    if url.startswith("wikidata:"):
        qid = url.removeprefix("wikidata:").strip().upper()
        return qid if _QID_RE.match(qid) else None
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower()
    if host != "wikidata.org" and not host.endswith(".wikidata.org"):
        return None
    ids = parse_qs(parsed.query).get("ids")
    if ids:
        qid = ids[0].strip().upper()
        return qid if _QID_RE.match(qid) else None
    match = _QID_PATH_RE.search(parsed.path.rstrip("/"))
    return match.group(1).upper() if match else None


def select_plan(
    plans: Sequence[WikidataPlan],
    item: EntityView,
    expected: type[Record] | None = None,
) -> WikidataPlan | None:
    """The plan for one item: first when() match, or the expected model's plan.

    With expected set, a matching plan of that model wins over other matches;
    when nothing matches at all the expected model's plan is still returned
    (the caller asked for that shape), else None.
    """
    matched = [plan for plan in plans if plan.when(item)]
    if expected is not None:
        for plan in (*matched, *plans):
            if plan.model is expected:
                return plan
    return matched[0] if matched else None


class WikidataSource:
    """Fetch Wikidata items via wbgetentities and batch-resolve referenced labels.

    Each request owns its connection; there is nothing to close. fetch()
    decodes the entity once and returns a Fetched — model, canonical key,
    field values and child keys — so pkit.meta.load never re-shapes it.
    """

    name: str = "wikidata"

    def __init__(
        self,
        *,
        http: HttpClient | None = None,
        timeout: float | None = 30.0,
        worker_proxy: str | None = None,
    ) -> None:
        self._http = http
        self._timeout = timeout
        self._worker_proxy = worker_proxy
        self._entities: dict[str, dict[str, Any]] = {}
        self._labels: dict[str, dict[str, str]] = {}
        self._lang_codes: dict[str, str] = {}

    def _client(self) -> HttpClient:
        if self._http is None:
            self._http = HttpClient(
                timeout=self._timeout,
                headers={
                    "Accept": "application/json",
                    "User-Agent": f"pkit/{get_version()} (https://github.com/esperoj/pkit)",
                },
                worker_proxy=config.resolve_worker_proxy(
                    self._worker_proxy, meta_config.load().worker_proxy, global_worker_proxy()
                ),
            )
        return self._http

    def match(self, url: str) -> str | None:
        return _parse_qid(url)

    def _wbgetentities(self, ids: Sequence[str], *, props: str) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        client = self._client()
        for start in range(0, len(ids), _BATCH_SIZE):
            batch = ids[start : start + _BATCH_SIZE]
            with closing(
                client.request(
                    "GET",
                    API_URL,
                    params={
                        "action": "wbgetentities",
                        "ids": "|".join(batch),
                        "props": props,
                        "redirects": "yes",
                        "format": "json",
                    },
                )
            ) as resp:
                data = resp.json()
            if not isinstance(data, dict):
                raise TypeError("Wikidata returned invalid JSON")
            if "error" in data:
                info = data["error"].get("info") or data["error"].get("code") or "API error"
                raise ValueError(f"Wikidata API error: {info}")
            entities = data.get("entities") or {}
            if isinstance(entities, dict):
                result.update(entities)
        return result

    def _get_entity(self, qid: str) -> dict[str, Any] | None:
        if qid in self._entities:
            entity = self._entities[qid]
            return None if "missing" in entity else entity
        entities = self._wbgetentities([qid], props="labels|descriptions|claims")
        entity = entities.get(qid)
        if entity is None and len(entities) == 1:
            entity = next(iter(entities.values()))
        if not isinstance(entity, dict) or "missing" in entity:
            self._entities[qid] = {"id": qid, "missing": ""}
            return None
        canon_id = str(entity.get("id") or qid)
        self._entities[qid] = entity
        self._entities[canon_id] = entity
        lbls = text_map(entity.get("labels"))
        if lbls:
            self._labels.setdefault(canon_id, lbls)
        return entity

    def _warm_labels(self, qids: Sequence[str]) -> None:
        needed = list(dict.fromkeys(qid for qid in qids if qid not in self._labels))
        if not needed:
            return
        entities = self._wbgetentities(needed, props="labels")
        for qid in needed:
            entity = entities.get(qid) or {}
            self._labels[qid] = text_map(entity.get("labels"))

    def _resolve_lang_codes(self, qids: Sequence[str]) -> list[str]:
        unknown = [qid for qid in qids if qid not in LANG_QIDS and qid not in self._lang_codes]
        if unknown:
            entities = self._wbgetentities(unknown, props="labels|claims")
            for qid in unknown:
                entity = entities.get(qid)
                if isinstance(entity, dict) and "missing" not in entity:
                    lbls = text_map(entity.get("labels"))
                    if lbls:
                        self._labels[qid] = lbls
                    self._lang_codes[qid] = entity_lang_code(entity)
                else:
                    self._lang_codes[qid] = ""
        codes: list[str] = []
        for qid in qids:
            code = LANG_QIDS.get(qid) or self._lang_codes.get(qid, "")
            if code and code not in codes:
                codes.append(code)
        return codes

    def fetch(
        self,
        key: str,
        *,
        expected: type[Record] | None = None,
        lang: str = "auto",
    ) -> Fetched | None:
        entity = self._get_entity(key)
        if entity is None:
            return None
        probe = EntityView(entity, self._labels)
        selected = select_plan(PLANS, probe, expected)
        if selected is None:
            return Fetched()

        rule = selected.language
        orig_lang = detect_orig_lang(rule, entity, resolve_codes=self._resolve_lang_codes)
        chosen_lang = choose_lang(lang, orig_lang)
        self._warm_labels(
            [qid for prop in rule.label_props for qid in extract_item_ids(entity, prop)]
        )
        view = EntityView(entity, self._labels, lang=chosen_lang, orig_lang=orig_lang)
        values = {name: extractor(view) for name, extractor in selected.fields.items()}
        links = {
            name: (ref.model, list(ref.extract(view) or ())) for name, ref in selected.links.items()
        }
        canon_key = str(selected.key(view) if selected.key is not None else key) or key
        return Fetched(model=selected.model, key=canon_key, fields=values, links=links)
