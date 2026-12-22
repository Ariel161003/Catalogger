"""Lets several Catalogger servers share one database folder.

DuckDB needs a database file for itself while it writes, even against readers on other PCs. So a load announces
itself with a small file next to the database, <db folder>/<system>/loading.json:

  * the loader creates it, waits until it can open the database for writing, and deletes it when done;
  * every running server (any PC) looks for it every few seconds and lets go of that system's database while it
    is there. The system shows as "being loaded", and is opened again by the next request after the load;
  * a second load of the same system waits for the first one.

The loader rewrites the file every few seconds. One that stops changing (PC switched off, load killed) is ignored
after STALE_S. That is timed on the reader's own clock, so the PCs' clocks don't have to agree.
The file is only a request: DuckDB's own file lock still protects the database if it goes wrong.
"""
from __future__ import annotations

import atexit
import json
import os
import socket
import threading
import time
import uuid
from pathlib import Path

NAME = "loading.json"
BEAT_S = 5            # the loader rewrites the file this often
STALE_S = 60          # not rewritten for this long: the load is dead
WATCH_S = 2           # servers look for the file this often
RELEASE_WAIT_S = 180  # how long a load waits for the other servers to let go

_seen: dict[str, tuple[bytes, float]] = {}      # file -> (content, when this process first saw that content)
_claims: dict[str, "_Claim"] = {}
_lock = threading.Lock()


class Busy(RuntimeError):
    """The database can't be had for writing now."""


def _file(db_path) -> Path:
    return Path(db_path).parent / NAME


def _info(raw: bytes) -> dict:
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except ValueError:                 # caught half-written
        return {}


def loading(db_path) -> str | None:
    """The PC that is loading this database now, or None."""
    f = _file(db_path)
    key = str(f)
    try:
        raw = f.read_bytes()
    except PermissionError:            # Windows: being deleted or written this instant
        return "another PC"
    except OSError:                    # not there (or the share is down: opening the database will say so)
        with _lock:
            _seen.pop(key, None)
        return None
    now = time.monotonic()
    with _lock:
        old = _seen.get(key)
        if old is None or old[0] != raw:
            _seen[key] = (raw, now)
        elif now - old[1] > STALE_S:
            return None
    return _info(raw).get("pc") or "another PC"


class _Claim:
    def __init__(self, f: Path):
        self.file, self.token, self.n = f, uuid.uuid4().hex, 0
        self.stop = threading.Event()

    def content(self) -> bytes:
        self.n += 1
        return json.dumps({"pc": socket.gethostname(), "pid": os.getpid(), "token": self.token,
                           "beat": f"{self.n:09d}"}).encode()

    def mine(self) -> bool:
        return self.token.encode() in self.file.read_bytes()

    def beat(self):
        while not self.stop.wait(BEAT_S):
            try:
                if not self.mine():
                    return
                with open(self.file, "r+b") as fh:      # same length every time: never seen half-empty
                    fh.write(self.content())
            except OSError:
                pass                                    # network hiccup: try again at the next beat


def claim(db_path, wait: bool = True, say=print):
    """Announce a load of this database. Waits for another PC's load of it (wait=False: raises Busy)."""
    c = _Claim(_file(db_path))
    said = False
    while True:
        try:
            with open(c.file, "xb") as fh:
                fh.write(c.content())
            break
        except FileExistsError:
            who = loading(db_path)
            if who is None:                              # left behind by a dead load
                try:
                    c.file.unlink()
                except OSError:
                    time.sleep(1)
                continue
        except PermissionError:
            if not c.file.exists() and not os.access(c.file.parent, os.W_OK):
                raise
            who = "another PC"
        if not wait:
            raise Busy(f"{who} is loading this system now")
        if not said:
            say(f"{who} is loading this system now; waiting for it to finish ...")
            said = True
        time.sleep(1)
    with _lock:
        _claims[str(c.file)] = c
    threading.Thread(target=c.beat, daemon=True).start()


def release(db_path):
    """The load is over (call after closing the database). Harmless when nothing was claimed."""
    with _lock:
        c = _claims.pop(str(_file(db_path)), None)
    if c is None:
        return
    c.stop.set()
    for _ in range(20):
        try:
            if c.mine():
                c.file.unlink()
            return
        except FileNotFoundError:
            return
        except OSError:                                  # another PC is reading it this instant
            time.sleep(0.1)


@atexit.register
def _release_all():                                      # a load that failed half-way
    for f in list(_claims):
        release(f)                                       # same folder, so the same file


def connect(db_path, wait: bool = True, say=print):
    """Open the database for writing: announce it, then wait until every server has let go of it."""
    import duckdb
    claim(db_path, wait, say)
    end = time.monotonic() + RELEASE_WAIT_S
    said = False
    while True:
        try:
            return duckdb.connect(str(db_path))
        except duckdb.IOException as e:
            msg = str(e).lower()
            in_use = "being used by another process" in msg or "could not set lock" in msg
            if not in_use or time.monotonic() > end:
                release(db_path)
                if in_use:
                    raise Busy("the database is still open on another PC. Every PC that runs Catalogger needs the "
                               "version that shares the database (db/ingest/handover.py); update and restart the "
                               f"server there, or close it during the load. ({db_path})") from e
                raise
            if not said:
                say("waiting for the other Catalogger servers to let go of this system ...")
                said = True
            time.sleep(1)
        except BaseException:
            release(db_path)
            raise
