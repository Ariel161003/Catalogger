"""Loads config.toml (project root) over built-in defaults. Missing keys keep their default."""
from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("PANDA_CONFIG", ROOT / "config.toml"))

DEFAULTS = {
    "network": {"host": "dhcp", "port": 8600, "interface": "", "also_localhost": False,
                "recheck_ip_seconds": 60, "allowed_clients": ["auto"]},
    "app": {"open_browser": True},
    "database": {"folder": "db/data/systems"},
    "ingest": {"default_root": ""},
}


def load(path: Path | str | None = None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    p = Path(path) if path else CONFIG_PATH
    if p.exists():
        with open(p, "rb") as fh:
            user = tomllib.load(fh)
        for section, values in user.items():
            if isinstance(values, dict):
                cfg.setdefault(section, {}).update(values)
    cfg["_path"] = str(p) if p.exists() else None
    return cfg


def resolve(p: str) -> Path:
    """Config paths are relative to the project folder."""
    q = Path(p)
    return q if q.is_absolute() else (ROOT / q).resolve()
