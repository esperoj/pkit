# AGENTS.md — Design Gate for Coding Agents

Read this before designing, planning, or writing any code in `pkit`.

## Rule 0
Audit every user request against `README.org` BEFORE designing or writing code.
If a request adds bloat, duplicates a simple shell/CLI call, or introduces
speculative abstractions, **STOP**, push back, and propose the simpler
alternative—even when the user explicitly asked for the bloated version.

## Design Gate Checklist
1. Can this be a documented pipeline or 1-line external CLI call?
2. Does it introduce a speculative abstraction or protocol for a single implementation?
3. Can it be pure functions + plain data instead of class hierarchies, decorators, or new exception trees?
4. Will data stay readable in 20 years with plain POSIX, git, JSON, or SQLite tools?
5. Do tests prove real contracts and invariants rather than chasing artificial branch coverage?

## Hard Boundaries
- `pkit` is a prototype personal toolkit for digital preservation and personal automation workflows with **zero runtime dependencies**.
- **3-tier placement**: system `bin/` (generic wrappers outside `pkit`) -> `scripts/` (thin glue like `archive-pack`, `meta-gui`, `batch-run`) -> `pkit/<tool>/` (state invariants, protocols, complex parsing).
- **Layering** (enforced by `tests/unit/test_boundaries.py`):
  - `lib` imports stdlib + `pkit.version` only.
  - `wayback` imports `lib`.
  - `meta` imports `lib`.
  - `archive` owns `.pkit/manifest.json` and imports `lib` + `wayback` only (never `meta` or `sqlite3`).
- **Errors**: use stdlib `ValueError` / `OSError` and shared `PkitError` / `TransientError`; do not invent custom exception trees.
- **No `Closeable` on stateless wrappers**, no `aria2c` wrapper, and never import `datasette`.
