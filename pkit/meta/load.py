"""Load records into the database from a local JSON repo or a source URL.

Local paths read *.json files into sqlite. A repo directory load also
synchronizes deletions: records absent from <repo>/<table>.json are
deleted from that table, so a record removed on another machine does not
silently resurrect on the next dump (a single file stays additive — it
carries records, not a whole table). Source URLs dispatch to a matching
Source and import the Fetched item, recursively importing linked children
with cycle protection and identifier-based deduplication.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pkit.lib.config import as_path
from pkit.meta import config
from pkit.meta.db import MetaDB
from pkit.meta.models import MODELS, Record, json_fields, new_id, scalar_fields
from pkit.meta.serialize import from_dict
from pkit.meta.source import Source
from pkit.meta.wikidata import WikidataSource

__all__ = ["SOURCES", "VALID_LANGS", "load"]

SOURCES: tuple[Callable[[], Source], ...] = (WikidataSource,)
VALID_LANGS = ("auto", "en", "vi", "zh")
_TABLES = {cls.table: cls for cls in MODELS}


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


def _rows(file: Path) -> list[Any]:
    """One JSON file's records: an array, or a single object as one row."""
    rows = json.loads(file.read_text(encoding="utf-8"))
    if isinstance(rows, dict):
        rows = [rows]
    return rows


def _load_repo(path: Path, *, db_path) -> int:
    if not (path.is_file() or path.is_dir()):
        raise FileNotFoundError(f"no record repo at {path}")
    sync = path.is_dir()
    files = [path] if not sync else sorted(path.rglob("*.json"))
    count = 0
    with MetaDB(db_path) as db:
        keep: dict[str, set[str]] = {}
        for file in files:
            rows = _rows(file)
            for row in rows:
                db.put(row)
                count += 1
            if sync and file.stem in _TABLES:
                keep[file.stem] = {str(row.get("id")) for row in rows if isinstance(row, dict)}
        if sync:
            for table, ids in keep.items():
                db.delete_absent(_TABLES[table], ids)
    return count


def _dedupe(items: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


def _merge_extra(existing: Mapping[str, Any], incoming: Mapping[str, Any]) -> dict[str, Any]:
    merged = {**existing, **incoming}
    prev_i18n = existing.get("i18n")
    curr_i18n = incoming.get("i18n")
    if isinstance(prev_i18n, dict) and isinstance(curr_i18n, dict):
        i18n: dict[str, Any] = {}
        for lang_code in sorted({*prev_i18n, *curr_i18n}):
            prev_entry = prev_i18n.get(lang_code)
            curr_entry = curr_i18n.get(lang_code)
            if isinstance(prev_entry, dict) and isinstance(curr_entry, dict):
                i18n[lang_code] = {**prev_entry, **curr_entry}
            elif curr_entry is not None:
                i18n[lang_code] = curr_entry
            elif prev_entry is not None:
                i18n[lang_code] = prev_entry
        merged["i18n"] = i18n
    return merged


def _merge_lists(
    existing: Record | None, values: Mapping[str, Any], names: Sequence[str]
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
    existing: Record | None, values: Mapping[str, Any], names: Sequence[str]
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
    values: Mapping[str, Any],
) -> Record:
    payload: dict[str, Any] = {
        "id": record_id,
        "type": model.type,
        "slug": existing.slug if existing is not None else record_id,
    }
    existing_ids = existing.identifiers if existing is not None else ()
    incoming_ids = values.get("identifiers") or ()
    payload["identifiers"] = sorted({*existing_ids, canonical_id, *incoming_ids} - {""})

    existing_extra = existing.extra if existing is not None else {}
    incoming_extra = values.get("extra") or {}
    payload["extra"] = _merge_extra(existing_extra, incoming_extra)

    link_keys = {link.key for link in model.links}
    payload.update(_merge_lists(existing, values, (*json_fields(model), *link_keys)))
    payload.update(_merge_scalars(existing, values, scalar_fields(model)))
    return from_dict(payload)


@dataclass
class _ImportState:
    """The mutable import state of one source load.

    resolved maps every seen key (raw or canonical) to its record id;
    provisional holds ids of records still being built (used when a cycle
    revisits them); visiting is the in-flight set that detects the cycles;
    imported counts the records written.
    """

    resolved: dict[str, str] = field(default_factory=dict)
    provisional: dict[str, str] = field(default_factory=dict)
    visiting: set[str] = field(default_factory=set)
    imported: int = 0


def _existing(
    db: MetaDB, src: Source, key: str, model: type[Record] | None, refresh: bool
) -> Record | None:
    """The stored record for a source key, unless refreshing."""
    if refresh:
        return None
    return db.find_one(model, where={"identifiers": f"{src.name}:{key}"})


def _resolve_alias(
    state: _ImportState,
    db: MetaDB,
    src: Source,
    key: str,
    canon_key: str,
    model: type[Record],
    *,
    refresh: bool,
) -> str | None:
    """A record id when this key redirects to one already known, else None."""
    if canon_key in state.resolved:
        state.visiting.discard(key)
        state.resolved[key] = state.resolved[canon_key]
        return state.resolved[canon_key]
    if canon_key != key and canon_key in state.visiting:
        state.visiting.discard(key)
        return state.provisional.get(canon_key)
    existing = _existing(db, src, canon_key, model, refresh) if canon_key != key else None
    if existing is None:
        return None
    state.visiting.discard(key)
    state.resolved[key] = existing.id
    state.resolved[canon_key] = existing.id
    return existing.id


def _import_key(
    state: _ImportState,
    db: MetaDB,
    src: Source,
    key: str,
    *,
    refresh: bool,
    lang: str,
    expected: type[Record] | None = None,
) -> str | None:
    """Import one source key; its record id, or None when the shape is unwanted."""
    if key in state.resolved:
        return state.resolved[key]
    if key in state.visiting:
        return state.provisional.get(key)
    existing = _existing(db, src, key, expected, refresh)
    if existing is not None:
        state.resolved[key] = existing.id
        return existing.id
    state.visiting.add(key)

    fetched = src.fetch(key, expected=expected, lang=lang)
    if fetched is None:
        state.visiting.discard(key)
        if expected is None:
            raise ValueError(f"{src.name} item {key!r} not found")
        return None
    if fetched.model is None:
        state.visiting.discard(key)
        if expected is None:
            raise ValueError(f"unsupported {src.name} item {key!r}")
        return None
    model, canon_key = fetched.model, fetched.key or key

    record_id = _resolve_alias(state, db, src, key, canon_key, model, refresh=refresh)
    if record_id is not None:
        return record_id
    state.visiting.add(canon_key)

    values = dict(fetched.fields)
    canonical_id = f"{src.name}:{canon_key}"
    # Deduplication keys on the model's identifiers: the canonical id
    # plus every external identifier the plan extracted.
    tokens = [canonical_id, *(values.get("identifiers") or ())]
    existing = db.find_one(model, where={"identifiers": tokens})
    record_id = existing.id if existing is not None else new_id()
    state.provisional[key] = record_id
    state.provisional[canon_key] = record_id

    for link_field, (child_model, child_keys) in fetched.links.items():
        child_ids: list[str] = []
        for child_key in child_keys or ():
            if not child_key:
                continue
            child_id = _import_key(
                state,
                db,
                src,
                str(child_key),
                refresh=refresh,
                lang=lang,
                expected=child_model,
            )
            if child_id and child_id not in child_ids:
                child_ids.append(child_id)
        values[link_field] = child_ids

    saved = db.put(_merge_record(model, record_id, canonical_id, existing, values))

    state.visiting.discard(key)
    state.visiting.discard(canon_key)
    state.resolved[key] = saved.id
    state.resolved[canon_key] = saved.id
    state.imported += 1
    return saved.id


def _load_source(
    factory: Callable[[], Source],
    root_key: str,
    *,
    db_path,
    refresh: bool = False,
    lang: str = "auto",
) -> int:
    state = _ImportState()
    src = factory()
    with MetaDB(db_path) as db:
        _import_key(state, db, src, root_key, refresh=refresh, lang=lang)
    return state.imported


def load(
    source: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
    refresh: bool = False,
    lang: str | None = None,
) -> int:
    """Load records from a local JSON repo or a supported source URL.

    When source is omitted, loads from [meta] repo_path. A repo directory
    load deletes records absent from it (deletion sync); a single file is
    additive. Existing records from source URLs are skipped unless
    refresh=True. lang selects the main display language (auto|en|vi|zh),
    defaulting to [meta] lang / $PKIT_META_LANG. Returns the number of
    records written to the database.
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
