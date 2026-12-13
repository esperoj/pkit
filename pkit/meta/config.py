"""Meta settings: PKIT_META_* env > TOML [meta] > defaults."""

from dataclasses import dataclass
from pathlib import Path

from pkit.lib import config

__all__ = ["MetaConfig", "load"]


@dataclass(frozen=True)
class MetaConfig:
    lang: str = "auto"
    worker_proxy: str = ""


def load(path: str | Path | None = None) -> MetaConfig:
    data = config.load(path)
    values = config.resolve(data, "meta", {"lang": "auto", "worker_proxy": ""})
    return MetaConfig(**values)
