"""Per-system settings kept next to each system's database: <[database] folder>/<system>/system.toml

    name = "Site name"
    switch_logs = true    # this system has Juniper switch logs (network layer)
    be_logs = true        # this system has BE Kubernetes logs (backend layer)

A flag that is left out (or commented out) is automatic: it follows the loaded logs, so a system's
switch or BE logs show up as soon as they are loaded. Once a flag is set (by hand or by saving the Data
tab's System settings), that choice wins.

The file is created the first time the system is listed, with an empty name and both flags automatic.
Loads never touch it, so it survives rebuilds. Edge logs (Ana / Int) are always part of a system.
"""
from __future__ import annotations

import json
import threading
import tomllib
from pathlib import Path

FILE_NAME = "system.toml"
NAME_MAX = 80
FLAGS = ("switch_logs", "be_logs")
_lock = threading.Lock()


def path(folder: Path, system: str) -> Path:
    return Path(folder) / str(system) / FILE_NAME


def inferred(info: dict | None) -> dict:
    """Automatic values from the logs: a layer is on when the system has hosts in it."""
    info = info or {}
    return {"switch_logs": bool(info.get("switches")), "be_logs": bool(info.get("backend_hosts"))}


def read(folder: Path, system: str, info: dict | None = None) -> dict:
    """The settings. Flags not set in the file come from `info` (the system's row in its database) and are
    listed in `auto`. A broken file is reported, not fatal."""
    p = path(folder, system)
    out = {"name": "", **inferred(info), "auto": list(FLAGS), "saved": False, "error": None, "file": str(p)}
    if not p.is_file():
        return out
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as e:
        out["error"] = f"{FILE_NAME} can't be read ({e}); using automatic settings"
        return out
    out["saved"] = True
    if isinstance(raw.get("name"), str):
        out["name"] = raw["name"].strip()[:NAME_MAX]
    for k in FLAGS:
        if isinstance(raw.get(k), bool):
            out[k] = raw[k]
            out["auto"].remove(k)
    return out


def clean_name(name) -> str:
    name = " ".join(str(name or "").split())          # no newlines / tabs / runs of spaces
    if len(name) > NAME_MAX:
        raise ValueError(f"the name is longer than {NAME_MAX} characters")
    return name


def write(folder: Path, system: str, name: str, switch_logs: bool | None = None, be_logs: bool | None = None) -> None:
    """Write the file. A flag given as None is written commented out, i.e. automatic."""
    p = path(folder, system)
    if not p.parent.is_dir():
        raise ValueError(f"system {system} has no folder")

    def flag(key, val, note):
        line = f"{key} = {'true' if val else 'false'}"
        return (f"{line:<22}# {note}\n" if val is not None
                else f"# {key} = true{'':<{max(0, 13 - len(key))}}# {note}: automatic, follows the loaded logs\n")

    text = (
        f"# Catalogger settings for system {system}. Edit here or in the Data tab (a hand edit shows after a page refresh).\n"
        f"name = {json.dumps(clean_name(name), ensure_ascii=False)}\n"
        f"\n"
        f"# Which kinds of logs this system has. Left commented out = automatic (on when such logs are loaded).\n"
        f"# false = hidden in the app; true with no logs loaded = reported as missing.\n"
        + flag("switch_logs", switch_logs, "Juniper switches (network layer)")
        + flag("be_logs", be_logs, "BE Kubernetes cluster (backend layer)")
    )
    with _lock:
        tmp = p.with_suffix(".toml.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(p)


def ensure(folder: Path, system: str) -> None:
    """Create the file (empty name, automatic flags) if it doesn't exist yet."""
    if not path(folder, system).exists():
        write(folder, system, "")


def layers(settings: dict) -> list[str]:
    """The layers this system has, in signal order."""
    return [l for l, on in (("network", settings.get("switch_logs")), ("edge", True),
                            ("backend", settings.get("be_logs"))) if on]
