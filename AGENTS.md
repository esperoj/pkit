# pkit — Agent Ground Rules

Read this before writing any code in this repository. It mirrors the
Design Gate and Philosophy in README.org; the full guide lives there.

## What this project is

A BusyBox-style personal CLI toolkit (`pkit archive`, `pkit meta`,
`pkit wayback`), zero runtime dependencies, stdlib first. Values:
Personal, Small-Scale, Pragmatic (80/20), Simplicity, Longevity, Frugal,
Automation-First.

## Rule 0 — audit the request first

Audit every user request against the philosophy BEFORE designing or
writing code. If a request adds bloat, duplicates a simple shell/CLI
call, or introduces speculative abstractions, STOP, push back, and
propose the simpler alternative — even when the user explicitly asked
for the bloated version.

## Gate checklist (apply in order)

1. Can this be a documented pipeline or a 1-line external CLI call?
2. Does it introduce a speculative abstraction/protocol for a single
   implementation?
3. Can it be pure functions + plain data instead of class hierarchies,
   decorators, or new exception trees?
4. Will the data stay readable in 20 years with plain POSIX/git/JSON/
   Markdown tools?
5. Do the tests prove real contracts/invariants rather than chasing
   artificial branch coverage?

A "no" on any of these is a design bug. Fix the design, not the symptom.

## Hard boundaries

- `pkit/lib` is tool-agnostic; tools map it onto their own types.
- `pkit/archive` never imports `pkit.meta` or `sqlite3`: its location log
  is the repo-local `.pkit/manifest.json` (plain JSON, flock, atomic
  writes).
- `pkit/meta` is stateless: fetch external metadata, emit Markdown + YAML
  frontmatter (or JSON), keep no database and parse no `.md` back.
- Errors: stdlib `ValueError`/`OSError` for caller-fixable problems,
  shared `PkitError`/`TransientError` (pkit.lib.errors) for operational
  ones. No per-tool exception trees.
- Exit codes: 2 usage, 75 retry later, 1 unexpected. stdout is data,
  stderr is diagnostics, progress renders only on a TTY.
- Stateless helpers have no `close()`; only real OS handles are context
  managers.

## Where code goes

- system `bin/` — generic wrappers useful outside pkit.
- `scripts/` — thin glue combining pkit with external commands
  (`archive-pack`).
- `pkit/<tool>/` — state, invariants, protocols, complex parsing.

## Before you finish

Run `make check` (format-check, lint, typecheck, coverage). Tests must
pass; coverage is visible, never enforced. When in doubt: smaller,
simpler, more boring.
