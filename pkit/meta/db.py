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
from pkit.meta.models import MODELS, ModelSpec, Record, new_id, spec_for, stored_models
from pkit.meta.serialize import from_dict, from_json

__all__ = ["MetaDB"]

TIMESTAMP_COLUMNS = ("created_at", "updated_at")


def _sortable(spec: ModelSpec) -> tuple[str, ...]:
    """Every column find() may sort by: id, slug, timestamps, scalar fields."""
    return ("id", "slug", *TIMESTAMP_COLUMNS, *spec.scalar_fields)


def _field_kind(spec: ModelSpec, name: str) -> str | None:
    """How one field is queried: "scalar", "array" (JSON list), "link", or None.

    id and slug are plain columns; dict JSON fields (extra) and unknown
    names are not queryable.
    """
    if name in ("id", "slug") or name in spec.scalar_fields:
        return "scalar"
    if name in spec.array_fields:
        return "array"
    if name in {link.key for link in spec.links}:
        return "link"
    return None


def _condition(spec: ModelSpec, name: str, items: list[Any]) -> str:
    """SQL condition matching one field against materialized items."""
    kind = _field_kind(spec, name)
    if kind == "scalar":
        return sql.equals(name, items)
    if kind == "array":
        return sql.json_contains(spec.table, name, items)
    link = next(link for link in spec.links if link.key == name)
    return (
        f"EXISTS (SELECT 1 FROM {sql.quote(link.table)} "
        f"WHERE {sql.quote(link.parent_column)} = {sql.quote(spec.table)}.id "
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
    parsed = record if isinstance(record, MODELS) else from_dict(dict(record))
    if not parsed.id:
        parsed = replace(parsed, id=new_id())
    if not parsed.slug:
        parsed = replace(parsed, slug=parsed.id)
    return parsed


def _filters(spec: ModelSpec, where: Mapping[str, Any] | None) -> dict[str, list[Any]] | None:
    """Validate and materialize where filters; None means nothing can match."""
    if not where:
        return {}
    for key in where:
        if _field_kind(spec, key) is None:
            raise ValueError(f"not a queryable field on {spec.name}: {key!r}")
    filters: dict[str, list[Any]] = {}
    for key, value in where.items():
        if value is None:
            raise ValueError(f"not a filter value: {value!r}")
        items = _items(value)
        if items is None:
            return None
        filters[key] = items
    return filters


def _payload_sql(spec: ModelSpec) -> str:
    """SQL expression returning one row as a JSON payload, links included."""
    table = sql.quote(spec.table)
    parts = ["'id'", "id", "'type'", f"'{spec.name}'", "'slug'", "slug"]
    parts += [x for n in spec.scalar_fields for x in (f"'{n}'", sql.quote(n))]
    parts += [x for n in spec.json_fields for x in (f"'{n}'", f"json({sql.quote(n)})")]
    for link in spec.links:
        sub = (
            f"SELECT json_group_array({sql.quote(link.child_column)}) FROM {sql.quote(link.table)} "
            f"WHERE {sql.quote(link.parent_column)} = {table}.id"
        )
        parts += [f"'{link.key}'", f"json(COALESCE(({sub}), '[]'))"]
    return "json_object(" + ", ".join(parts) + ")"


def _values(record: Record, spec: ModelSpec) -> list[Any]:
    values: list[Any] = [record.id, record.slug]
    for name in spec.scalar_fields:
        v = getattr(record, name)
        values.append("" if v is None else v)
    for name in spec.json_fields:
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
        spec = spec_for(type(record))
        cols = ["id", "slug", *spec.scalar_fields, *spec.json_fields]
        self.conn.execute(sql.upsert(spec.table, cols), _values(record, spec))
        for link in spec.links:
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
            spec = spec_for(cls)
            row = self.conn.execute(
                f"SELECT {_payload_sql(spec)} AS payload FROM {sql.quote(spec.table)} "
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
        """All records of one type, newest first by default."""
        spec = spec_for(record_type)
        column, descending = sql.parse_sort(sort, _sortable(spec))
        order_columns = ("id",) if column == "id" else (column, "id")
        direction = "DESC" if descending else "ASC"

        filters = _filters(spec, where)
        if filters is None:
            return []

        table = sql.quote(spec.table)
        clauses = [_condition(spec, key, items) for key, items in filters.items()]
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params: list[Any] = [item for items in filters.values() for item in items]
        sql_text = (
            f"SELECT {_payload_sql(spec)} AS payload FROM {table}{where_sql} "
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
        """First record matching where on one model — or every stored model."""
        if record_type is not None:
            specs = (spec_for(record_type),)
        else:
            specs = tuple(
                spec_for(model)
                for model in stored_models()
                if all(_field_kind(spec_for(model), key) is not None for key in where)
            )
        if not specs:
            raise ValueError(f"no stored record type has a queryable field {next(iter(where))!r}")
        for spec in specs:
            records = self.find(spec.model, where=where, limit=1)
            if records:
                return records[0]
        return None

    def delete(self, record_id: str) -> bool:
        """Hard-delete, plus every link row referencing the id."""
        found = False
        for cls in stored_models():
            spec = spec_for(cls)
            cur = self.conn.execute(
                f"DELETE FROM {sql.quote(spec.table)} WHERE id = ?", (record_id,)
            )
            found |= bool(cur.rowcount)
            for link in spec.links:
                self.conn.execute(
                    f"DELETE FROM {sql.quote(link.table)} "
                    f"WHERE {sql.quote(link.parent_column)} = ? OR {sql.quote(link.child_column)} = ?",
                    (record_id, record_id),
                )
        return found

    def _duplicates(self, spec: ModelSpec, name: str) -> list[str]:
        """Values of one unique field carried by more than one row in spec."""
        table = sql.quote(spec.table)
        column = sql.quote(name)
        if name in spec.array_fields:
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
            f"in {spec.table!r}"
            for row in self.conn.execute(query)
        ]

    def validate(self) -> list[str]:
        """Orphan links, duplicate ids across tables, and duplicate unique fields per table."""
        issues: list[str] = []
        specs = tuple(spec_for(cls) for cls in stored_models())
        for spec in specs:
            for link in spec.links:
                for col, ref in (
                    (link.parent_column, spec.table),
                    (link.child_column, link.child_table),
                ):
                    rows = self.conn.execute(
                        f"SELECT {sql.quote(col)} FROM {sql.quote(link.table)} "
                        f"WHERE NOT EXISTS (SELECT 1 FROM {sql.quote(ref)} "
                        f"WHERE id = {sql.quote(link.table)}.{sql.quote(col)})"
                    )
                    issues.extend(f"{link.table}.{col} {row[0]!r} does not exist" for row in rows)
        seen: dict[str, str] = {}
        for spec in specs:
            for row in self.conn.execute(f"SELECT id FROM {sql.quote(spec.table)}"):
                rid = row["id"]
                if rid in seen:
                    issues.append(f"duplicate record id {rid!r} in {seen[rid]!r} and {spec.table!r}")
                else:
                    seen[rid] = spec.table
        for spec in specs:
            for name in spec.unique:
                if name != "id":
                    issues.extend(self._duplicates(spec, name))
        return issues
