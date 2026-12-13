"""Load a BE Elasticsearch snapshot folder (Kubernetes + host syslog logs of the backend) into staging.

The BE ships its logs to its own Elasticsearch and backs them up every night as a snapshot repository
(index-N, index.latest, snap-*.dat, meta-*.dat, indices/). That is Lucene data, so it is read through a
private Elasticsearch on this PC, which is run by this module only:

  1. install Elasticsearch (same version as the BE) under es/ the first time (download, sha512 checked);
  2. start it on localhost with an empty data folder and the snapshot folder as its only repository;
  3. restore each logstash-logs-* index that is not in staging yet, or that a newer snapshot has more of
     (the index of the day the snapshot was taken is cut short; the next capture has all of it);
  4. export each restored index to <staging>/events/be_<system>_<index>.parquet (be_export.py);
  5. stop Elasticsearch and delete its data folder.

The snapshot folder is opened read-only. Settings ([be] in config.toml): es_home, port, heap_gb, download_url.

    python db/ingest/be_snapshot.py --repo "<BE LOGS folder>" --system 1064 [--force]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ingest  # noqa: E402
from be_export import export_index  # noqa: E402

ES_VERSION = "8.5.1"            # the BE's version (linux-infra logging-stack); a snapshot restores only into >= its version
PATTERN = re.compile(r"^logstash-logs-(\d{4})\.(\d\d)\.(\d\d)$")
MANIFEST = "be_manifest.json"   # in <staging>/events: which snapshot each exported index came from
REPO = "be"

_BE = ingest._CFG.get("be", {})
_home = Path(_BE.get("es_home") or f"es/elasticsearch-{ES_VERSION}")
ES_HOME = _home if _home.is_absolute() else ingest.PROJECT / _home
ES_DIR = ES_HOME.parent                     # downloads, data and logs of the private Elasticsearch go here
PORT = int(_BE.get("port") or 9250)         # not 9200: never talk to some other Elasticsearch by mistake
DOWNLOAD_URL = _BE.get("download_url") or \
    f"https://artifacts.elastic.co/downloads/elasticsearch/elasticsearch-{ES_VERSION}-windows-x86_64.zip"
CLUSTER = "catalogger-be"
WINDOWS = os.name == "nt"


def say(msg):
    print(msg, flush=True)


def step(pct, label):
    ingest.progress("be", pct, label)


# ------------------------------------------------------------------ install
def installed() -> bool:
    exe = ES_HOME / "bin" / ("elasticsearch.bat" if WINDOWS else "elasticsearch")
    return exe.is_file() and (ES_HOME / "jdk").is_dir() and (ES_HOME / "lib").is_dir()


def install():
    """Download and unpack Elasticsearch into ES_HOME (once). A half-unpacked folder is replaced."""
    if installed():
        return
    ES_DIR.mkdir(parents=True, exist_ok=True)
    zpath = ES_DIR / DOWNLOAD_URL.rsplit("/", 1)[-1]
    if not zpath.is_file():
        say(f"Elasticsearch {ES_VERSION} is not installed yet: downloading {DOWNLOAD_URL} (about 380 MB, once)")
        part = zpath.with_suffix(".part")
        try:
            with urllib.request.urlopen(DOWNLOAD_URL, timeout=60) as r, open(part, "wb") as fh:
                total, done, last = int(r.headers.get("Content-Length") or 0), 0, 0
                while chunk := r.read(1 << 20):
                    fh.write(chunk)
                    done += len(chunk)
                    if total and time.time() - last > 1:
                        last = time.time()
                        step(15 * done / total, f"Downloading Elasticsearch {ES_VERSION} (once): "
                                                f"{done / 1e6:.0f} of {total / 1e6:.0f} MB")
        except (urllib.error.URLError, OSError) as e:
            part.unlink(missing_ok=True)
            raise SystemExit(f"ERROR: could not download Elasticsearch ({e}). This PC needs internet access once, or "
                             f"unzip elasticsearch-{ES_VERSION}-windows-x86_64.zip into {ES_DIR} yourself "
                             f"(or set [be] es_home in config.toml to an existing install).")
        if DOWNLOAD_URL.startswith("https://artifacts.elastic.co/"):
            with urllib.request.urlopen(DOWNLOAD_URL + ".sha512", timeout=60) as r:
                want = r.read().decode().split()[0].lower()
            h = hashlib.sha512()
            with open(part, "rb") as fh:
                while chunk := fh.read(1 << 20):
                    h.update(chunk)
            if h.hexdigest() != want:
                part.unlink(missing_ok=True)
                raise SystemExit("ERROR: the Elasticsearch download is corrupt (sha512 mismatch); try again")
        part.replace(zpath)
    step(16, f"Unpacking Elasticsearch {ES_VERSION} (once)")
    tmp = ES_DIR / "_unpack"
    shutil.rmtree(tmp, ignore_errors=True)
    with zipfile.ZipFile(zpath) as zf:
        zf.extractall(tmp)
    top = tmp / f"elasticsearch-{ES_VERSION}"
    if not top.is_dir():
        raise SystemExit(f"ERROR: {zpath.name} does not hold elasticsearch-{ES_VERSION}/")
    if ES_HOME.exists():
        shutil.rmtree(ES_HOME)
    top.replace(ES_HOME)
    shutil.rmtree(tmp, ignore_errors=True)
    zpath.unlink(missing_ok=True)
    say(f"Elasticsearch installed in {ES_HOME}")


# ------------------------------------------------------------------ run
def _http(method, path, body=None, timeout=600):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


def _http_err(e: urllib.error.HTTPError) -> str:
    try:
        err = json.loads(e.read()).get("error")
        return err.get("reason") if isinstance(err, dict) else str(err)
    except Exception:  # noqa: BLE001
        return str(e)


def _answering() -> dict | None:
    try:
        return _http("GET", "/", timeout=3)
    except Exception:  # noqa: BLE001
        return None


def _heap_gb() -> int:
    if _BE.get("heap_gb"):
        return max(1, int(_BE["heap_gb"]))
    ram = ingest._total_ram_bytes() or 16 * 2**30
    return max(1, min(8, int(ram / 4 / 2**30)))


def _kill(pid: int):
    if WINDOWS:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.killpg(pid, 15)
        except OSError:
            pass


class LocalES:
    """The private Elasticsearch, started for one snapshot folder and stopped (data deleted) afterwards."""

    def __init__(self, repo: Path):
        self.repo = repo
        self.proc = None
        self.data = ES_DIR / "data"
        self.logs = ES_DIR / "logs"
        self.pidfile = ES_DIR / "es.pid"

    def __enter__(self):
        self._stop_leftover()
        if (who := _answering()) is not None:
            raise SystemExit(f"ERROR: something else answers on localhost:{PORT} ({who.get('cluster_name', '?')}); "
                             f"set [be] port in config.toml to a free port")
        shutil.rmtree(self.data, ignore_errors=True)
        self.logs.mkdir(parents=True, exist_ok=True)
        cfg = ES_HOME / "config"
        (cfg / "jvm.options.d").mkdir(parents=True, exist_ok=True)
        heap = _heap_gb()
        (cfg / "jvm.options.d" / "catalogger-heap.options").write_text(f"-Xms{heap}g\n-Xmx{heap}g\n", encoding="utf-8")
        # json strings are valid YAML: Windows paths, UNC paths and spaces need no further quoting
        yml = "\n".join([
            "# written by catalogger db/ingest/be_snapshot.py on every start: edits are lost",
            f"cluster.name: {CLUSTER}", "node.name: local",
            "network.host: 127.0.0.1", f"http.port: {PORT}", f"transport.port: {PORT + 100}",
            "discovery.type: single-node",
            "xpack.security.enabled: false", "xpack.ml.enabled: false", "xpack.watcher.enabled: false",
            "ingest.geoip.downloader.enabled: false",
            # a nearly full disk would otherwise make the restored indices read-only / unassigned
            "cluster.routing.allocation.disk.threshold_enabled: false",
            f"path.data: {json.dumps(str(self.data))}", f"path.logs: {json.dumps(str(self.logs))}",
            f"path.repo: [{json.dumps(str(self.repo))}]", ""])
        (cfg / "elasticsearch.yml").write_text(yml, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("ES_JAVA_HOME", "JAVA_HOME", "ES_PATH_CONF", "ES_JAVA_OPTS")}
        exe = ES_HOME / "bin" / ("elasticsearch.bat" if WINDOWS else "elasticsearch")
        self.console = open(ES_DIR / "es-console.log", "w", encoding="utf-8", errors="replace")
        say(f"starting Elasticsearch {ES_VERSION} on localhost:{PORT} (heap {heap} GB)")
        self.proc = subprocess.Popen(
            [str(exe)], cwd=str(ES_HOME), env=env, stdin=subprocess.DEVNULL, stdout=self.console,
            stderr=subprocess.STDOUT,
            **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if WINDOWS
               else {"start_new_session": True}))
        self.pidfile.write_text(str(self.proc.pid))
        t0 = time.time()
        while True:
            if self.proc.poll() is not None:
                self.__exit__()
                raise SystemExit(f"ERROR: Elasticsearch stopped while starting (exit code {self.proc.returncode}); "
                                 f"see {ES_DIR / 'es-console.log'}:\n{self._tail()}")
            if (who := _answering()) is not None:
                if who.get("cluster_name") != CLUSTER:
                    self.__exit__()
                    raise SystemExit(f"ERROR: another Elasticsearch answers on localhost:{PORT}")
                break
            if time.time() - t0 > 300:
                self.__exit__()
                raise SystemExit(f"ERROR: Elasticsearch did not start within 5 minutes; see {ES_DIR / 'es-console.log'}")
            time.sleep(2)
        _http("GET", "/_cluster/health?wait_for_status=yellow&timeout=60s")
        say(f"  up after {time.time() - t0:.0f} s")
        return self

    def __exit__(self, *exc):
        if self.proc is not None:
            _kill(self.proc.pid)
            try:
                self.proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pass
            self.proc = None
            self.console.close()
        self.pidfile.unlink(missing_ok=True)
        for _ in range(10):                   # Windows releases the Lucene files a moment after the process ends
            shutil.rmtree(self.data, ignore_errors=True)
            if not self.data.exists():
                break
            time.sleep(1)

    def _stop_leftover(self):
        """An earlier load that was killed may have left its Elasticsearch running."""
        try:
            pid = int(self.pidfile.read_text())
        except (OSError, ValueError):
            return
        if (_answering() or {}).get("cluster_name") == CLUSTER:
            say(f"stopping an Elasticsearch left running by an earlier load (pid {pid})")
            _kill(pid)
            for _ in range(30):
                if _answering() is None:
                    break
                time.sleep(1)
        self.pidfile.unlink(missing_ok=True)

    def _tail(self, n=15):
        try:
            return "\n".join((ES_DIR / "es-console.log").read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
        except OSError:
            return ""


# ------------------------------------------------------------------ what to restore
def _day(index: str) -> date | None:
    m = PATTERN.match(index)
    return date(int(m[1]), int(m[2]), int(m[3])) if m else None


def snapshot_indices(snaps: list[dict]) -> dict[str, dict]:
    """index -> the newest successful snapshot holding it: {"snapshot", "start" (UTC iso), "complete"}.
    An index is complete when its snapshot was taken after the index's (UTC) day ended."""
    out = {}
    for s in sorted(snaps, key=lambda s: s.get("start_time_in_millis") or 0):
        if s.get("state") not in ("SUCCESS", "PARTIAL"):
            continue
        start = datetime.fromtimestamp((s.get("start_time_in_millis") or 0) / 1000, timezone.utc)
        for i in s.get("indices") or []:
            if (d := _day(i)) is None:
                continue
            out[i] = {"snapshot": s["snapshot"], "start": start.isoformat(timespec="seconds"),
                      "complete": start.date() > d}
    return out


def copied_indices(repo: Path) -> set[str] | None:
    """Names of the indices whose data folder (indices/<id>) is in this copy of the repository, read from the
    repository's own index file (index-<index.latest>). Copies are often partial: the BE keeps ~100 days in
    its snapshots but only the last days get copied, and asking Elasticsearch to restore a day that isn't
    there costs ~20 s each over a share. None if the index file can't be read (then every day is tried)."""
    try:
        gen = int.from_bytes((repo / "index.latest").read_bytes()[:8], "big")
        f = repo / f"index-{gen}"
        if not f.is_file():
            f = max(repo.glob("index-*"), key=lambda p: int(p.name[6:]) if p.name[6:].isdigit() else -1)
        data = json.loads(f.read_text(encoding="utf-8"))
        present = {p.name for p in (repo / "indices").iterdir() if p.is_dir()}
        return {name for name, v in data["indices"].items() if v.get("id") in present}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def load_manifest(events_dir: Path) -> dict:
    try:
        return json.loads((events_dir / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_manifest(events_dir: Path, man: dict):
    tmp = events_dir / (MANIFEST + ".tmp")
    tmp.write_text(json.dumps(man, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(events_dir / MANIFEST)


def to_load(avail: dict, events_dir: Path, system: str, force: bool) -> tuple[list[str], list[str]]:
    """(indices to restore and export, indices already in staging in full)."""
    man = load_manifest(events_dir)
    have = {p.stem[len(f"be_{system}_"):] for p in events_dir.glob(f"be_{system}_logstash-logs-*.parquet")}
    # exported before this manifest existed: the newest of those days was most likely cut short
    newest_unlisted = max((i for i in have if i not in man), default=None)
    todo, done = [], []
    for i, a in sorted(avail.items()):
        if force or i not in have:
            todo.append(i)
            continue
        prev = man.get(i)
        if prev is None:
            complete_before = i != newest_unlisted
        else:
            complete_before = prev.get("complete") or prev.get("start", "") >= a["start"]
        (done if complete_before else todo).append(i)
    return todo, done


# ------------------------------------------------------------------ main
def load(repo: Path, system: str, staging: Path, force: bool = False, workers: int = 8) -> int:
    """Restore + export one snapshot folder. Returns the number of indices exported."""
    events_dir = staging / "events"
    events_dir.mkdir(parents=True, exist_ok=True)
    step(0, "Preparing Elasticsearch to read the BE snapshot")
    install()
    t0 = time.time()
    with LocalES(repo):
        step(20, "Reading the snapshot list")
        _http("PUT", f"/_snapshot/{REPO}", {"type": "fs", "settings": {"location": str(repo), "readonly": True,
                                                                         "compress": True}})
        snaps = _http("GET", f"/_snapshot/{REPO}/_all?ignore_unavailable=true").get("snapshots") or []
        avail = snapshot_indices(snaps)
        if not avail:
            say(f"  no logstash-logs-* index in the {len(snaps)} snapshots of {repo}")
            return 0
        days = sorted(avail)
        say(f"  {len(snaps)} snapshots list {len(avail)} days ({days[0][14:]} .. {days[-1][14:]})")
        copied = copied_indices(repo)
        if copied is not None:
            avail = {i: a for i, a in avail.items() if i in copied}
            if not avail:
                raise SystemExit("ERROR: this copy of the BE snapshot folder holds none of the listed days' data "
                                 "(indices/ is empty or from another repository)")
            days = sorted(avail)
            say(f"  this copy holds the data of {len(avail)} of them ({days[0][14:]} .. {days[-1][14:]})")
        todo, done = to_load(avail, events_dir, system, force)
        if done:
            say(f"  {len(done)} days already loaded in full (use Re-parse everything to load them again)")
        if not todo:
            return 0
        # restore: one request per snapshot; if a request fails (a partial copy of the repository misses some
        # index files), its indices are tried one by one so the readable ones still load
        restored, skipped = [], {}
        groups: dict[str, list[str]] = {}
        for i in todo:
            groups.setdefault(avail[i]["snapshot"], []).append(i)
        n = 0
        for snap, idx in groups.items():
            step(20 + 40 * n / len(todo), f"Restoring {len(idx)} day(s) from snapshot {snap}")
            ok = _restore(snap, idx)
            if ok is True:
                restored += idx
            else:
                for i in idx:
                    r = _restore(snap, [i])
                    if r is True:
                        restored.append(i)
                    else:
                        skipped[i] = r
                        _delete(i)
            n += len(idx)
        for i, why in sorted(skipped.items()):
            say(f"  WARNING: {i} could not be restored from this copy, skipped: {why}")
        say(f"  restored {len(restored)} indices in {time.time() - t0:.0f} s")
        if not restored:
            raise SystemExit("ERROR: none of the BE indices could be restored from this snapshot folder "
                             "(is the copy complete? see the warnings above)")
        # export: index by index into staging
        man = load_manifest(events_dir)
        url = f"http://127.0.0.1:{PORT}"
        exported = 0
        with ProcessPoolExecutor(max_workers=max(1, min(workers, len(restored)))) as ex:
            futs = [ex.submit(export_index, url, i, events_dir, system) for i in sorted(restored)]
            for f in as_completed(futs):
                i, n_docs, n_rows, secs = f.result()
                exported += 1
                man[i] = {**avail[i], "docs": n_docs, "repo": str(repo), "loaded": datetime.now().isoformat(timespec="seconds")}
                save_manifest(events_dir, man)
                say(f"  {i}: {n_docs:,} log lines -> {n_rows:,} events ({secs} s)")
                step(60 + 38 * exported / len(restored), f"Exporting BE logs: {exported} of {len(restored)} days")
    step(100, f"BE logs read: {exported} day(s)")
    say(f"BE snapshot done in {time.time() - t0:.0f} s; Elasticsearch stopped")
    return exported


def _restore(snap: str, indices: list[str]):
    """True, or why the restore failed."""
    try:
        r = _http("POST", f"/_snapshot/{REPO}/{snap}/_restore?wait_for_completion=true",
                  {"indices": ",".join(indices), "include_global_state": False, "include_aliases": False,
                   "index_settings": {"index.number_of_replicas": 0}}, timeout=6 * 3600)
    except urllib.error.HTTPError as e:
        for i in indices:
            _delete(i)
        return _http_err(e)
    sh = (r.get("snapshot") or {}).get("shards") or {}
    if sh.get("failed"):
        for i in indices:
            _delete(i)
        return f"{sh['failed']} of {sh.get('total')} shards failed"
    return True


def _delete(index: str):
    try:
        _http("DELETE", f"/{index}?ignore_unavailable=true")
    except Exception:  # noqa: BLE001
        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True, help="the BE snapshot folder (holds index.latest, indices/, snap-*.dat)")
    ap.add_argument("--system", required=True, help="system number these BE logs belong to, e.g. 1064")
    ap.add_argument("--staging", default=None, help="default: <[database] folder>/<system>/staging")
    ap.add_argument("--force", action="store_true", help="export every day again, also the ones already loaded")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    staging = Path(a.staging) if a.staging else ingest.SYSTEMS_DIR / a.system / "staging"
    load(Path(a.repo), a.system, staging, a.force, a.workers)
    print("now add them to the database: python db/ingest/ingest.py --system "
          f"{a.system} --build-only", flush=True)


if __name__ == "__main__":
    main()
