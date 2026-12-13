"""The modular layering as an executable contract.

One package, four liftable parts, one direction of dependencies:

    lib       kernel: imports stdlib and pkit.version only
    wayback   standalone SDK: lib (+ pkit.version)
    meta      stateless metadata fetcher: lib (+ pkit.version)
    archive   CAS + manifest: lib and wayback (+ pkit.version)

archive must NEVER import pkit.meta or sqlite3 — its location log is the
repo-local .pkit/manifest.json, not a database. meta owns no database at
all: it fetches external metadata and renders plain text. Nothing imports
upward, no tool imports a peer except archive reaching down to wayback
captures and CDX listings through its client — and nothing imports upward.
Keeping imports inside these rules is what makes each part independently
liftable out of pkit — the README's layering section is this test in prose.
"""

import ast
from pathlib import Path

PKIT = Path(__file__).resolve().parents[2] / "pkit"

# What each package may import from outside itself (own subpackages and a
# bare `pkit` are always fine; relative imports resolve inside the module's
# own package, so `from ..archive import x` cannot slip past as "relative").
ALLOWED = {
    "lib": frozenset({"pkit.version"}),
    "meta": frozenset({"pkit.version", "pkit.lib"}),
    "wayback": frozenset({"pkit.version", "pkit.lib"}),
    "archive": frozenset({"pkit.version", "pkit.lib", "pkit.wayback"}),
    "": frozenset({"pkit.version"}),  # pkit/ root modules other than the wiring
}
# The BusyBox dispatcher and module entry points wire everything together.
WIRING = {"cli.py", "__main__.py"}


def _prefix(name: str) -> str:
    """One import target as its pkit-namespace prefix ("pkit.lib")."""
    parts = name.split(".")
    return ".".join(parts[:2]) if parts[0] == "pkit" and len(parts) > 1 else parts[0]


def _is_pkit(name: str) -> bool:
    return name.split(".")[0] == "pkit"


def _import_names(node: ast.Import) -> set[str]:
    return {_prefix(alias.name) for alias in node.names if _is_pkit(alias.name)}


def _relative_target(node: ast.ImportFrom, package_parts: tuple[str, ...]) -> str | None:
    """The absolute module a relative import names."""
    base = ["pkit", *package_parts]
    if len(base) < node.level:
        return None  # climbs past pkit: broken at import time anyway
    for _ in range(node.level - 1):
        base.pop()
    if node.module:
        return ".".join([*base, node.module])
    return ".".join(base)


def _from_names(node: ast.ImportFrom, package_parts: tuple[str, ...]) -> set[str]:
    target = node.module if not node.level else _relative_target(node, package_parts)
    if target is None or not _is_pkit(target):
        return set()
    found = {_prefix(target)}
    if target == "pkit":
        found.update(_prefix(f"pkit.{alias.name}") for alias in node.names)
    return found


def _pkit_imports(module: ast.Module, package_parts: tuple[str, ...]) -> set[str]:
    """Every pkit import in one parsed module, as prefixes.

    package_parts is the module's package below pkit ("" for root modules,
    ("meta",) for pkit/meta/*, ("meta", "wikidata") for its subpackage), so
    relative imports resolve to the absolute modules they name.
    """
    found: set[str] = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            found |= _import_names(node)
        elif isinstance(node, ast.ImportFrom):
            found |= _from_names(node, package_parts)
    return found


def _violations() -> list[str]:
    issues: list[str] = []
    for path in sorted(PKIT.rglob("*.py")):
        rel = path.relative_to(PKIT)
        parts = rel.with_suffix("").parts
        package = "" if len(parts) == 1 else parts[0]
        if rel.name in WIRING and len(parts) == 1:
            continue
        allowed = ALLOWED.get(package, frozenset()) | {f"pkit.{package}"} | {"pkit"}
        parsed = ast.parse(path.read_text(encoding="utf-8"))
        illegal = sorted(_pkit_imports(parsed, parts[:-1]) - allowed)
        if illegal:
            issues.append(f"{rel}: imports {illegal}")
    return issues


def test_pkit_layering():
    """Every module imports only what its layer allows."""
    assert not _violations(), "layering violations:\n" + "\n".join(_violations())


def test_pkit_version_is_a_leaf():
    """pkit.version imports nothing from pkit — the kernel may lean on it."""
    assert _pkit_imports(ast.parse((PKIT / "version.py").read_text(encoding="utf-8")), ()) == set()


def test_archive_never_imports_meta_or_sqlite():
    """The archive tool owns a repo-local JSON manifest, not a database."""
    for path in sorted((PKIT / "archive").rglob("*.py")):
        parsed = ast.parse(path.read_text(encoding="utf-8"))
        targets: set[str] = set()
        for node in ast.walk(parsed):
            if isinstance(node, ast.Import):
                targets.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                targets.add(node.module)
        assert not any(t == "sqlite3" or t.startswith("pkit.meta") for t in targets), (
            f"{path} imports sqlite3 or pkit.meta"
        )


def test_meta_is_stateless():
    """The metadata tool emits text; it owns no database or SQL helpers."""
    for path in sorted((PKIT / "meta").rglob("*.py")):
        parsed = ast.parse(path.read_text(encoding="utf-8"))
        targets: set[str] = set()
        for node in ast.walk(parsed):
            if isinstance(node, ast.Import):
                targets.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                targets.add(node.module)
        assert "sqlite3" not in targets, f"{path} imports sqlite3"
        assert not any(t in {"pkit.lib.sql", "pkit.lib.sqlite"} for t in targets), (
            f"{path} imports a database helper"
        )
