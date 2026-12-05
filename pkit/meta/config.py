"""Meta settings: PKIT_META_* env > TOML [meta] > defaults under the core data dir."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pkit.lib import config

__all__ = ["MetaConfig", "load"]

DATA_DIR = Path.home() / ".local" / "share" / "pkit"
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


@dataclass(frozen=True)
class MetaConfig:
    db_path: Path
    repo_path: Path
    migrations_dir: Path
    lang: str = "auto"
    plugins_dir: Path | None = None
    worker_proxy: str = ""


def load(path: str | Path | None = None) -> MetaConfig:
    data = config.load(path)
    data_dir = config.resolve(data, "core", {"data_dir": DATA_DIR})["data_dir"]
    section = data.get("meta")
    section = section if isinstance(section, dict) else {}
    # one heterogeneous section (Path and str keys): resolve per key, Any on purpose
    defaults: dict[str, Any] = {
        "db_path": data_dir / "records.db",
        "repo_path": data_dir / "records",
        "migrations_dir": MIGRATIONS_DIR,
        "lang": "auto",
        "worker_proxy": "",
    }
    values = config.resolve(data, "meta", defaults)
    plugins = config.pick("PKIT_META_PLUGINS_DIR", section.get("plugins_dir"), "")
    values["plugins_dir"] = config.as_path(plugins) if plugins else None
    return MetaConfig(**values)
