"""Dump the record database to a JSON repo (one array file per table).

Rows are sorted by id, so unchanged data produces byte-identical files
(clean git diffs). Link tables are not dumped separately — links live
inside their parent rows.
"""

import json
from dataclasses import asdict
from pathlib import Path

from pkit.lib.config import as_path
from pkit.meta import config
from pkit.meta.db import MetaDB
from pkit.meta.models import spec_for, stored_models

__all__ = ["dump"]


def dump(
    repo_path: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
) -> int:
    """Write every record table to <repo>/<table>.json as a JSON array.

    Returns the number of records written. Empty tables are written as [].
    The database is opened read-only; a missing file is created once with
    an empty schema.
    """
    cfg = config.load()
    repo = as_path(repo_path or cfg.repo_path)
    target_db = db_path or cfg.db_path
    count = 0
    repo.mkdir(parents=True, exist_ok=True)
    with MetaDB(target_db, readonly=True) as db:
        for cls in stored_models():
            spec = spec_for(cls)
            # SQLite-side id order keeps dumps byte-identical across machines.
            rows = [asdict(record) for record in db.find(cls, sort="id")]
            file = repo / f"{spec.table}.json"
            tmp = file.with_name(file.name + ".tmp")
            tmp.write_text(
                json.dumps(rows, ensure_ascii=False, indent=2, default=str) + "\n",
                encoding="utf-8",
            )
            tmp.replace(file)
            count += len(rows)
    return count
