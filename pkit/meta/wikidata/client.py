"""Wikidata client: fetch entities via wbgetentities, batch-resolve labels.

One call decodes the entity once and returns the finished record shape:
no child records, no persistence. Referenced item labels are warmed in one
batched request, so extracted names are the same display language as the
title.
"""

import re
from collections.abc import Sequence
from contextlib import closing
from typing import Any
from urllib.parse import parse_qs, urlparse

from pkit.lib import config
from pkit.lib.http import HttpClient, global_worker_proxy
from pkit.meta import config as meta_config
from pkit.meta.models import Record
from pkit.meta.wikidata.extract import (
    EntityView,
    entity_lang_code,
    extract_item_ids,
    text_map,
)
from pkit.meta.wikidata.language import LANG_QIDS, choose_lang, detect_orig_lang
from pkit.meta.wikidata.plans import PLANS
from pkit.version import get_version

__all__ = ["API_URL", "WikidataClient", "parse_qid"]

API_URL = "https://www.wikidata.org/w/api.php"
_BATCH_SIZE = 50

_QID_RE = re.compile(r"^Q[1-9]\d*$")
_QID_PATH_RE = re.compile(r"(?:^|/)(Q[1-9]\d*)(?:\.json)?$", re.IGNORECASE)


def parse_qid(value: str) -> str | None:
    """The item id in ``wikidata:Q42`` or a Wikidata URL, else None."""
    if value.startswith("wikidata:"):
        qid = value.removeprefix("wikidata:").strip().upper()
        return qid if _QID_RE.match(qid) else None
    parsed = urlparse(value)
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


class WikidataClient:
    """Fetch Wikidata items via wbgetentities and batch-resolve referenced labels.

    Each request owns its connection; there is nothing to close. fetch()
    decodes the entity once and returns the matching record model.
    """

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

    def fetch(self, key: str, *, lang: str = "auto") -> Record:
        """Fetch one item by QID and return its record.

        ValueError covers the caller-fixable cases: a missing item or a
        shape no plan handles.
        """
        entity = self._get_entity(key)
        if entity is None:
            raise ValueError(f"wikidata item {key!r} not found")
        probe = EntityView(entity, self._labels)
        selected = next((plan for plan in PLANS if plan.when(probe)), None)
        if selected is None:
            raise ValueError(f"unsupported wikidata item {key!r}")

        rule = selected.language
        orig_lang = detect_orig_lang(rule, entity, resolve_codes=self._resolve_lang_codes)
        chosen_lang = choose_lang(lang, orig_lang)
        self._warm_labels(
            [qid for prop in rule.label_props for qid in extract_item_ids(entity, prop)]
        )
        view = EntityView(entity, self._labels, lang=chosen_lang, orig_lang=orig_lang)
        values = {name: extractor(view) for name, extractor in selected.fields.items()}
        canon_key = str(view.raw.get("id") or key)
        identifiers = [str(item) for item in values.get("identifiers") or () if item]
        values["identifiers"] = list(dict.fromkeys([f"wikidata:{canon_key}", *identifiers]))
        return selected.model(**values)
