"""Load records into the database from a local JSON repo or a source URL.

Single-file loads (``load("one.json")``) are additive. Directory loads
(``load("repo/")``) synchronize the corresponding tables transactionally so
records deleted from the JSON repo are also deleted from SQLite. Source URLs
dispatch to a matching Source and import Fetched records recursively with cycle
protection and identifier-based deduplication.
"""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pkit.lib import sql
from pkit.lib.config import as_path
from pkit.meta import config
from pkit.meta.db import MetaDB
from pkit.meta.models import MODELS, Record, new_id, spec_for
from pkit.meta.serialize import from_dict
from pkit.meta.source import Fetched, Source
from pkit.meta.wikidata import WikidataSource

__all__ = ["SOURCES", "VALID_LANGS", "load"]

SOURCES: tuple[Callable[[], Source], ...] = (WikidataSource,)
VALID_LANGS = ("auto", "en", "vi", "zh")


def _looks_like_url(value: str) -> bool:
    return value.startswith(("http://", "https://"))


def _resolve_lang(lang: str | None, default: str) -> str:
    # str() keeps a non-string TOML value (lang = 1) a usage error, not a crash.
    value = str(default if lang is None else lang).strip().lower()
    if value not in VALID_LANGS:
        choices = ", ".join(VALID_LANGS)
        raise ValueError(f"unsupported language {value!r}; choose from {choices}")
    return value


def _match_source(value: str) -> tuple[Callable[[], Source], str] | None:
    for factory in SOURCES:
        key = factory().match(value)
        if key is not None:
            return factory, key
    return None


def _load_repo(path: Path, *, db_path: str | Path | None) -> int:
    if path.is_file():
        files = [path]
        sync_dir = False
    elif path.is_dir():
        files = sorted(path.rglob("*.json"))
        sync_dir = True
    else:
        raise FileNotFoundError(f"no record repo at {path}")

    count = 0
    seen_ids: dict[type[Record], set[str]] = {cls: set() for cls in MODELS}
    with MetaDB(db_path) as db:
        for file in files:
            rows = json.loads(file.read_text(encoding="utf-8"))
            if isinstance(rows, dict):
                rows = [rows]
            for row in rows:
                saved = db.put(row)
                seen_ids[type(saved)].add(saved.id)
                count += 1
        if sync_dir:
            for cls in MODELS:
                spec = spec_for(cls)
                if not (path / f"{spec.table}.json").is_file() and not seen_ids[cls]:
                    continue
                existing_ids = {
                    row["id"]
                    for row in db.conn.execute(f"SELECT id FROM {sql.quote(spec.table)}")
                }
                for stale_id in existing_ids - seen_ids[cls]:
                    db.delete(stale_id)
    return count


def _dedupe(items: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


def _merge_extra(existing: Mapping[str, Any], incoming: Mapping[str, Any]) -> dict[str, Any]:
    merged = {**existing, **incoming}
    prev_i18n = existing.get("i18n")
    curr_i18n = incoming.get("i18n")
    if isinstance(prev_i18n, Mapping) and isinstance(curr_i18n, Mapping):
        i18n: dict[str, Any] = {}
        for lang_code in sorted({*prev_i18n, *curr_i18n}):
            prev_entry = prev_i18n.get(lang_code)
            curr_entry = curr_i18n.get(lang_code)
            if isinstance(prev_entry, Mapping) and isinstance(curr_entry, Mapping):
                i18n[lang_code] = {**prev_entry, **curr_entry}
            elif curr_entry is not None:
                i18n[lang_code] = curr_entry
            elif prev_entry is not None:
                i18n[lang_code] = prev_entry
        merged["i18n"] = i18n
    return merged


def _merge_lists(
    existing: Record | None,
    values: Mapping[str, Any],
    names: Sequence[str],
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for name in names:
        if name in {"identifiers", "extra"}:
            continue
        prev = getattr(existing, name) if existing is not None else None
        curr = values.get(name)
        merged[name] = _dedupe([*(prev or ()), *(curr or ())])
    return merged


def _merge_scalars(
    existing: Record | None,
    values: Mapping[str, Any],
    names: Sequence[str],
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for name in names:
        prev = getattr(existing, name) if existing is not None else None
        curr = values.get(name)
        # 0 is the empty value of int scalars (duration), like "" for str.
        if curr not in (None, "", 0):
            merged[name] = curr
        elif prev is not None:
            merged[name] = prev
    return merged


def _merge_record(
    model: type[Record],
    record_id: str,
    canonical_id: str,
    existing: Record | None,
    values: dict[str, Any],
) -> Record:
    spec = spec_for(model)
    payload: dict[str, Any] = {
        "id": record_id,
        "type": spec.name,
        "slug": existing.slug if existing is not None else record_id,
    }
    existing_ids = existing.identifiers if existing is not None else ()
    incoming_ids = values.get("identifiers") or ()
    payload["identifiers"] = sorted({*existing_ids, canonical_id, *incoming_ids} - {""})

    existing_extra = existing.extra if existing is not None else {}
    incoming_extra = values.get("extra") or {}
    payload["extra"] = _merge_extra(existing_extra, incoming_extra)

    link_keys = {link.key for link in spec.links}
    payload.update(_merge_lists(existing, values, (*spec.json_fields, *link_keys)))
    payload.update(_merge_scalars(existing, values, spec.scalar_fields))
    return from_dict(payload)


@dataclass
class _ImportState:
    db: MetaDB
    src: Source
    refresh: bool = False
    lang: str = "auto"
    resolved: dict[str, str] = field(default_factory=dict)
    provisional: dict[str, str] = field(default_factory=dict)
    visiting: set[str] = field(default_factory=set)
    imported: int = 0

    def existing(self, key: str, model: type[Record] | None) -> Record | None:
        if self.refresh:
            return None
        return self.db.find_one(model, where={"identifiers": f"{self.src.name}:{key}"})

    def resolve_alias(
        self, key: str, canon_key: str, model: type[Record]
    ) -> tuple[bool, str | None]:
        if canon_key in self.resolved:
            self.visiting.discard(key)
            self.resolved[key] = self.resolved[canon_key]
            return True, self.resolved[canon_key]
        if canon_key != key and canon_key in self.visiting:
            self.visiting.discard(key)
            return True, self.provisional.get(canon_key)
        existing = self.existing(canon_key, model) if canon_key != key else None
        if existing is None:
            return False, None
        self.visiting.discard(key)
        self.resolved[key] = existing.id
        self.resolved[canon_key] = existing.id
        return True, existing.id


def _import_fetched(
    state: _ImportState, key: str, fetched: Fetched
) -> str | None:
    canon_key = str(fetched.key or key) or key
    handled, record_id = state.resolve_alias(key, canon_key, fetched.model)
    if handled:
        return record_id
    state.visiting.add(canon_key)

    values = dict(fetched.fields)
    canonical_id = f"{state.src.name}:{canon_key}"
    tokens = [canonical_id, *(values.get("identifiers") or ())]
    existing = state.db.find_one(fetched.model, where={"identifiers": tokens})
    record_id = existing.id if existing is not None else new_id()
    state.provisional[key] = record_id
    state.provisional[canon_key] = record_id

    for link_field, (child_model, child_keys) in fetched.links.items():
        child_ids: list[str] = []
        for child_key in child_keys:
            if not child_key:
                continue
            child_id = _import_key(state, str(child_key), expected=child_model)
            if child_id and child_id not in child_ids:
                child_ids.append(child_id)
        values[link_field] = child_ids

    saved = state.db.put(
        _merge_record(fetched.model, record_id, canonical_id, existing, values)
    )
    state.visiting.discard(key)
    state.visiting.discard(canon_key)
    state.resolved[key] = saved.id
    state.resolved[canon_key] = saved.id
    state.imported += 1
    return saved.id


def _import_key(
    state: _ImportState,
    key: str,
    *,
    expected: type[Record] | None = None,
) -> str | None:
    if key in state.resolved:
        return state.resolved[key]
    if key in state.visiting:
        return state.provisional.get(key)
    existing = state.existing(key, expected)
    if existing is not None:
        state.resolved[key] = existing.id
        return existing.id

    state.visiting.add(key)
    fetched = state.src.fetch(key, expected=expected, lang=state.lang)
    if fetched is None:
        state.visiting.discard(key)
        if expected is None:
            raise ValueError(f"{state.src.name} item {key!r} not found")
        return None
    return _import_fetched(state, key, fetched)


def _load_source(
    factory: Callable[[], Source],
    root_key: str,
    *,
    db_path: str | Path | None,
    refresh: bool = False,
    lang: str = "auto",
) -> int:
    src = factory()
    with MetaDB(db_path) as db:
        state = _ImportState(db=db, src=src, refresh=refresh, lang=lang)
        _import_key(state, root_key)
        return state.imported


def load(
    source: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
    refresh: bool = False,
    lang: str | None = None,
) -> int:
    """Load records from a local JSON repo or a supported source URL.

    When source is omitted, loads from [meta] repo_path. Directory loads sync
    deletions transactionally; single-file loads are additive. Existing records
    from source URLs are skipped unless refresh=True. lang selects the main
    display language (auto|en|vi|zh), defaulting to [meta] lang /
    $PKIT_META_LANG. Returns the number of records written to the database.
    """
    cfg = config.load()
    target_lang = _resolve_lang(lang, cfg.lang)
    target_db = db_path or cfg.db_path
    if source is None:
        return _load_repo(as_path(cfg.repo_path), db_path=target_db)
    if isinstance(source, str):
        matched = _match_source(source)
        if matched is not None:
            factory, key = matched
            return _load_source(factory, key, db_path=target_db, refresh=refresh, lang=target_lang)
        if _looks_like_url(source):
            raise ValueError(f"unsupported source URL: {source}")
    return _load_repo(as_path(source), db_path=target_db)
