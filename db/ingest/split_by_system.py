"""One-off: move the single shared database + parse cache into one folder per system.

    python db/ingest/split_by_system.py            # show what would move
    python db/ingest/split_by_system.py --apply    # move it

Before:  db/data/logs.duckdb, db/data/staging/<table>/*.parquet   (all systems mixed)
After:   db/data/systems/<system>/logs.duckdb, db/data/systems/<system>/staging/<table>/*.parquet

Files are moved, never deleted. The old database holds only the default system (1064); any other system
already in the cache (e.g. 1115) gets its own database with a normal --build-only load afterwards.
Stop the web server first: it keeps the database file open.
"""
import argparse
import shutil
import sys
from pathlib import Path

import duckdb

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from ingest import DEFAULT_SYSTEM, SYSTEMS_DIR  # noqa: E402

DATA = HERE.parent / "data"


def system_of(parquet: Path) -> str:
    con = duckdb.connect()
    cols = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{parquet.as_posix()}')").fetchall()}
    if "system" not in cols:
        return DEFAULT_SYSTEM            # parsed before systems existed
    vals = [r[0] for r in con.execute(
        f"SELECT DISTINCT system FROM read_parquet('{parquet.as_posix()}') WHERE system IS NOT NULL").fetchall()]
    return vals[0] if len(vals) == 1 else DEFAULT_SYSTEM if not vals else "MIXED"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    moves = []
    old_db = DATA / "logs.duckdb"
    if old_db.exists():
        if (DATA / "logs.duckdb.wal").exists():
            sys.exit("logs.duckdb.wal exists: the database was not closed cleanly. Open it once (start the old "
                     "server, or python -c \"import duckdb; duckdb.connect('db/data/logs.duckdb').close()\") and retry.")
        con = duckdb.connect(str(old_db), read_only=True)
        systems = [r[0] for r in con.execute("SELECT DISTINCT system FROM events").fetchall()]
        con.close()
        print(f"database: systems {systems}")
        if systems != [DEFAULT_SYSTEM]:
            sys.exit(f"the old database holds {systems}, expected only {DEFAULT_SYSTEM}; not splitting it automatically")
        moves.append((old_db, SYSTEMS_DIR / DEFAULT_SYSTEM / "logs.duckdb"))
    counts = {}
    for f in sorted((DATA / "staging").glob("*/*.parquet")):
        s = system_of(f)
        if s == "MIXED":
            sys.exit(f"{f} holds rows of several systems; not moving it")
        counts[s] = counts.get(s, 0) + 1
        moves.append((f, SYSTEMS_DIR / s / "staging" / f.parent.name / f.name))
    print(f"parse cache files per system: {counts}")
    clash = [dst for _, dst in moves if dst.exists()]
    if clash:
        sys.exit(f"{len(clash)} targets already exist, e.g. {clash[0]}; nothing moved")
    if not a.apply:
        print(f"{len(moves)} files would move. Run again with --apply.")
        return
    for src, dst in moves:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
    print(f"moved {len(moves)} files into {SYSTEMS_DIR}")
    for s in sorted(set(counts) - {DEFAULT_SYSTEM}):
        print(f"system {s}: cache moved, no database yet -> load its folder again (files are not re-read), e.g.\n"
              f"  python db/ingest/ingest.py --root <its folder> --build-only")


if __name__ == "__main__":
    main()
