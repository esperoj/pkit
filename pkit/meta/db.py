"""Record storage: one class over one sqlite connection.

MetaDB layers typed record methods on pkit.lib.sqlite.Database, which owns
connect + migrate + commit/rollback + close, so no caller threads a raw
connection through its code. It is a context manager:

    with MetaDB(path) as db:
        db.put(Text(id="t1", title="..."))
        record = db.get("t1")

Input rule: lenient at the edge (Record or mapping in, str | Path | None for
paths), strict inside, one output type. Here `str` always means a record id —
never a JSON payload. SQL fragments come from pkit.lib.sql, so quoting,
placeholders and sorts behave like every other pkit database.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from pkit.lib import sql
from pkit.lib.sqlite import Database
from pkit.meta import config as meta_config
from pkit.meta.models import (
    MODELS,
    TYPE_BY_NAME,
    UNIQUE_FIELDS,
    Person,
    Record,
    Software,
    Sound,
    Text,
    Video,
    array_fields,
    json_fields,
    new_id,
    scalar_fields,
    stored_models,
)
from pkit.meta.serialize import from_dict, from_json

__all__ = ["MetaDB"]

TIMESTAMP_COLUMNS = ("created_at", "updated_at")


def _resolve_type(record_type: str | type[Record]) -> type[Record]:
    """A type name or Record class to its model, validated."""
    if isinstance(record_type, str):
        if record_type not in TYPE_BY_NAME:
            known = ", ".join(sorted(TYPE_BY_NAME)) or "(none)"
            raise ValueError(f"unknown record type {record_type!r}; known types: {known}")
        return TYPE_BY_NAME[record_type]
    if record_type not in MODELS:
        raise TypeError(f"not a Record class: {record_type!r}")
    return record_type


def _sortable(cls: type[Record]) -> tuple[str, ...]:
    """Every column find() may sort by: id, slug, timestamps, scalar fields."""
    return ("id", "slug", *TIMESTAMP_COLUMNS, *scalar_fields(cls))


def _field_kind(cls: type[Record], name: str) -> str | None:
    """How one field is queried: "scalar", "array" (JSON list), "link", or None.

    id and slug are plain columns; dict JSON fields (extra) and unknown
    names are not queryable.
    """
    if name in ("id", "slug") or name in scalar_fields(cls):
        return "scalar"
    if name in array_fields(cls):
        return "array"
    if name in {link.key for link in cls.links}:
        return "link"
    return None


def _condition(cls: type[Record], name: str, items: list[Any]) -> str:
    """SQL condition matching one field against materialized items."""
    kind = _field_kind(cls, name)
    if kind == "scalar":
        return sql.equals(name, items)
    if kind == "array":
        return sql.json_contains(cls.table, name, items)
    link = next(link for link in cls.links if link.key == name)
    return (
        f"EXISTS (SELECT 1 FROM {sql.quote(link.table)} "
        f"WHERE {sql.quote(link.parent_column)} = {sql.quote(cls.table)}.id "
        f"AND {sql.quote(link.child_column)} IN ({sql.placeholders(items)}))"
    )


def _items(value: Any) -> list[Any] | None:
    """Materialized filter values, or None when the value is empty.

    A single value stays a one-item list; a collection keeps its order minus
    duplicates. None means "no match"; a mapping is never a filter value and
    always raises (find rejects None before reaching here).
    """
    if isinstance(value, Mapping):
        # a mapping is a wrong filter value shape, not a wrong argument type
        raise ValueError(f"not a filter value: {value!r}")  # noqa: TRY004 - tested contract
    if isinstance(value, (str, bytes)):
        return [value] if value else None
    if isinstance(value, Iterable):
        return list(dict.fromkeys(value)) or None
    return [value]


def _prepare(record: Record | Mapping[str, Any]) -> Record:
    """Coerce a mapping or Record and ensure non-empty id and slug."""
    parsed = (
        record
        if isinstance(record, (Text, Video, Sound, Person, Software))
        else from_dict(dict(record))
    )
    if not parsed.id:
        parsed = replace(parsed, id=new_id())
    if not parsed.slug:
        parsed = replace(parsed, slug=parsed.id)
    return parsed


def _filters(cls: type[Record], where: Mapping[str, Any] | None) -> dict[str, list[Any]] | None:
    """Validate and materialize where filters; None means nothing can match."""
    if not where:
        return {}
    for key in where:
        if _field_kind(cls, key) is None:
            raise ValueError(f"not a queryable field on {cls.type}: {key!r}")
    filters: dict[str, list[Any]] = {}
    for key, value in where.items():
        if value is None:
            raise ValueError(f"not a filter value: {value!r}")
        items = _items(value)
        if items is None:
            return None
        filters[key] = items
    return filters


def _payload_sql(cls: type[Record]) -> str:
    """SQL expression returning one row as a JSON payload, links included."""
    table = sql.quote(cls.table)
    parts = ["'id'", "id", "'type'", f"'{cls.type}'", "'slug'", "slug"]
    parts += [x for n in scalar_fields(cls) for x in (f"'{n}'", sql.quote(n))]
    parts += [x for n in json_fields(cls) for x in (f"'{n}'", f"json({sql.quote(n)})")]
    for link in cls.links:
        sub = (
            f"SELECT json_group_array({sql.quote(link.child_column)}) FROM {sql.quote(link.table)} "
            f"WHERE {sql.quote(link.parent_column)} = {table}.id"
        )
        parts += [f"'{link.key}'", f"json(COALESCE(({sub}), '[]'))"]
    return "json_object(" + ", ".join(parts) + ")"


def _values(record: Record, cls: type[Record]) -> list[Any]:
    values: list[Any] = [record.id, record.slug]
    for name in scalar_fields(cls):
        v = getattr(record, name)
        values.append("" if v is None else v)
    for name in json_fields(cls):
        v = getattr(record, name)
        if v is None:
            v = {} if name == "extra" else []
        values.append(json.dumps(v, ensure_ascii=False, default=str))
    return values


class MetaDB(Database):
    """The record database: sqlite tables behind typed record methods.

    The database path and migrations dir default to [meta] db_path /
    migrations_dir (and their $PKIT_META_* overrides); everything else —
    connect, migrations, commit/rollback, close — is the shared
    pkit.lib.sqlite.Database contract.
    """

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        migrations_dir: str | Path | None = None,
        readonly: bool = False,
    ) -> None:
        cfg = meta_config.load()
        super().__init__(
            path if path is not None else cfg.db_path,
            migrations_dir=migrations_dir if migrations_dir is not None else cfg.migrations_dir,
            readonly=readonly,
        )

    def put(self, record: Record | Mapping[str, Any]) -> Record:
        """Insert or update by id, then re-sync link rows.

        Accepts a Record or a mapping (parsed via from_dict); always returns Record.
        """
        record = _prepare(record)
        cls = type(record)
        cols = ["id", "slug", *scalar_fields(cls), *json_fields(cls)]
        self.conn.execute(sql.upsert(cls.table, cols), _values(record, cls))
        for link in cls.links:
            self.conn.execute(
                f"DELETE FROM {sql.quote(link.table)} WHERE {sql.quote(link.parent_column)} = ?",
                (record.id,),
            )
            self.conn.executemany(
                f"INSERT OR IGNORE INTO {sql.quote(link.table)} "
                f"({sql.quote(link.parent_column)}, {sql.quote(link.child_column)}) VALUES (?, ?)",
                [
                    (record.id, c)
                    for c in (getattr(record, link.key) or [])
                    if isinstance(c, str) and c
                ],
            )
        return record

    def get(self, record_id: str) -> Record | None:
        """Fetch one record by id, searching every stored table. None when absent."""
        if not record_id:
            return None
        for cls in stored_models():
            row = self.conn.execute(
                f"SELECT {_payload_sql(cls)} AS payload FROM {sql.quote(cls.table)} "
                f"WHERE id = ? LIMIT 1",
                (record_id,),
            ).fetchone()
            if row is not None:
                return from_json(row["payload"])
        return None

    def find(
        self,
        record_type: str | type[Record],
        *,
        where: Mapping[str, Any] | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort: str = "-updated_at",
    ) -> list[Record]:
        """All records of one type, newest first by default.

        record_type accepts a type name ("text") or the class (Text).
        where ANDs field filters: scalar fields compare by equality (a
        collection becomes IN), array fields (identifiers, genres, ...)
        match by membership, and link fields (author_ids) match through the
        link table; an empty collection matches nothing. sort names any
        sortable column — "id", "slug", "created_at", "updated_at" or any
        scalar field — with a "-" prefix for descending order (default
        "-updated_at"); every sort but id tie-breaks on id. Unknown types,
        sorts and where fields raise ValueError listing known values.
        """
        cls = _resolve_type(record_type)
        if not cls.table:
            return []
        column, descending = sql.parse_sort(sort, _sortable(cls))
        order_columns = ("id",) if column == "id" else (column, "id")
        direction = "DESC" if descending else "ASC"

        filters = _filters(cls, where)
        if filters is None:
            return []

        table = sql.quote(cls.table)
        clauses = [_condition(cls, key, items) for key, items in filters.items()]
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params: list[Any] = [item for items in filters.values() for item in items]
        sql_text = (
            f"SELECT {_payload_sql(cls)} AS payload FROM {table}{where_sql} "
            f"ORDER BY {', '.join(f'{sql.quote(c)} {direction}' for c in order_columns)}"
        )
        if limit is not None or offset:
            sql_text += " LIMIT ? OFFSET ?"
            params.extend([limit if limit is not None else -1, offset])
        return [from_json(row["payload"]) for row in self.conn.execute(sql_text, params)]

    def find_one(
        self,
        record_type: str | type[Record] | None = None,
        *,
        where: Mapping[str, Any],
    ) -> Record | None:
        """First record matching where on one model — or every stored model.

        With record_type set, only that table is searched. Without it, every
        stored model carrying all where keys is probed in registration
        order; the first hit wins. This is the deduplication lookup:
        find_one(where={"identifiers": "wikidata:Q42"}) answers "is this
        item already imported, whatever its type".
        """
        if record_type is not None:
            models = (_resolve_type(record_type),)
            models = tuple(model for model in models if model.table)
        else:
            models = tuple(
                model
                for model in stored_models()
                if all(_field_kind(model, key) is not None for key in where)
            )
        if not models and record_type is not None:
            return None
        if not models:
            raise ValueError(f"no stored record type has a queryable field {next(iter(where))!r}")
        for model in models:
            records = self.find(model, where=where, limit=1)
            if records:
                return records[0]
        return None

    def delete(self, record_id: str) -> bool:
        """Hard-delete, plus every link row referencing the id."""
        found = False
        for cls in stored_models():
            cur = self.conn.execute(
                f"DELETE FROM {sql.quote(cls.table)} WHERE id = ?", (record_id,)
            )
            found |= bool(cur.rowcount)
            for link in cls.links:
                self.conn.execute(
                    f"DELETE FROM {sql.quote(link.table)} "
                    f"WHERE {sql.quote(link.parent_column)} = ? OR {sql.quote(link.child_column)} = ?",
                    (record_id, record_id),
                )
        return found

    def delete_absent(self, cls: type[Record], keep: Iterable[str]) -> int:
        """Delete rows of one table whose id is not in keep, plus link rows.

        The repo-sync counterpart of delete(): a whole repo directory load
        names the survivors, everything else in the table goes. Link rows
        ride along through delete() so orphans never linger.
        """
        keep_set = set(keep)
        doomed = [
            row["id"]
            for row in self.conn.execute(f"SELECT id FROM {sql.quote(cls.table)}")
            if row["id"] not in keep_set
        ]
        for record_id in doomed:
            self.delete(record_id)
        return len(doomed)

    def _duplicates(self, cls: type[Record], name: str) -> list[str]:
        """Values of one unique field carried by more than one row in cls."""
        table = sql.quote(cls.table)
        column = sql.quote(name)
        if name in array_fields(cls):
            query = (
                f"SELECT _u.value FROM {table}, json_each({table}.{column}) AS _u "
                "WHERE _u.value <> '' "
                f"GROUP BY _u.value HAVING count(DISTINCT {table}.id) > 1"
            )
        else:
            query = (
                f"SELECT {column} FROM {table} WHERE {column} <> '' "
                f"GROUP BY {column} HAVING count(*) > 1"
            )
        return [
            f"duplicate {'identifier' if name == 'identifiers' else name} {row[0]!r} "
            f"in {cls.table!r}"
            for row in self.conn.execute(query)
        ]

    def validate(self) -> list[str]:
        """Orphan links, duplicate ids across tables, and duplicate unique
        fields per table (identifiers, ... from UNIQUE_FIELDS)."""
        issues: list[str] = []
        models = stored_models()
        for cls in models:
            for link in cls.links:
                for col, ref in (
                    (link.parent_column, cls.table),
                    (link.child_column, link.child_table),
                ):
                    rows = self.conn.execute(
                        f"SELECT {sql.quote(col)} FROM {sql.quote(link.table)} "
                        f"WHERE NOT EXISTS (SELECT 1 FROM {sql.quote(ref)} "
                        f"WHERE id = {sql.quote(link.table)}.{sql.quote(col)})"
                    )
                    issues.extend(f"{link.table}.{col} {row[0]!r} does not exist" for row in rows)
        seen: dict[str, str] = {}
        for cls in models:
            for row in self.conn.execute(f"SELECT id FROM {sql.quote(cls.table)}"):
                rid = row["id"]
                if rid in seen:
                    issues.append(f"duplicate record id {rid!r} in {seen[rid]!r} and {cls.table!r}")
                else:
                    seen[rid] = cls.table
        for cls in models:
            for name in UNIQUE_FIELDS:
                if name != "id":
                    issues.extend(self._duplicates(cls, name))
        return issues
