"""One download of each Geofabrik extract a month, shared by every job that needs it.

Why: the place pack build (build-packs.yml: one job per region, and a sub-region such as Southern California reads
its parent's whole extract) and the directions packs (directions-packs.yml, a week later) each downloaded the same
state extracts from download.geofabrik.de again and again. On 2 December 2026 Geofabrik's server stopped answering
some of GitHub's machines ("Network is unreachable"). Geofabrik asks automated users not to download the same file
repeatedly and blocks address ranges that do (blog.geofabrik.de, "Download responsibly", September 2025). So:

  - the "extracts" job of each workflow downloads each extract the run needs ONCE, one at a time, politely (the
    project's User-Agent, a pause between files, Retry-After obeyed, longer and longer waits before trying a failed
    file again), checks it against Geofabrik's own .md5 file, and keeps it in this repository's release
    "osm-extracts" with its SHA-256 in a small .json file beside it;
  - the jobs that read an extract (each region's build, each state's directions build) take it from that release
    and check its SHA-256; only when it is not there do they ask Geofabrik themselves (once, as before);
  - a stored extract is reused for MAX_AGE_DAYS: the directions packs (the 9th) use the extracts the place packs
    stored (the 2nd), and a rerun of either uses the same files.

No mirror or other service is used: only Geofabrik's own server, and GitHub for the shared copy. The extracts are
OpenStreetMap data (c) OpenStreetMap contributors under the ODbL 1.0, as the packs made from them.

    python -m placepacks.osm_store fill north-america/us/vermont north-america/us/colorado ...
        (the extracts job: each extract not stored, or stored more than MAX_AGE_DAYS ago, is downloaded and stored)
    python -m placepacks.osm_store get north-america/us/vermont --out work/vermont.osm.pbf
        (prints the extract's date; from the release, else from Geofabrik)

Talks to GitHub through its REST API with the job's GH_TOKEN (GITHUB_REPOSITORY names the repository); uploads
through the gh command. Without them (a test, a computer of one's own) the release is simply not used.
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

RELEASE = "osm-extracts"
MAX_AGE_DAYS = 12               # a stored extract this recent is used instead of a new download
MAX_ASSET = 1_990_000_000       # GitHub's release files are limited to 2 GB: a larger extract is not stored
FILL_PAUSE = 30                 # seconds between two downloads from Geofabrik (sources.json gives osm "pause": 30)
FILL_RETRY_WAITS = (600, 1800)  # seconds before the second and third pass over the extracts that failed
API = "https://api.github.com"


def slug(geofabrik):
    """The release file name of an extract: "north-america/us/vermont" -> "north-america--us--vermont"."""
    if not re.fullmatch(r"[a-z0-9-]+(/[a-z0-9-]+)*", geofabrik or ""):
        raise ValueError(f"not a Geofabrik region path: {geofabrik!r}")
    return geofabrik.replace("/", "--")


def url_of(geofabrik):
    """The extract's address on Geofabrik's server (fetch.geofabrik_candidates gives the folder address first)."""
    return f"https://download.geofabrik.de/{geofabrik}-latest.osm.pbf"


def sha256_of(path):
    """The SHA-256 of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fresh(info, today=None, max_age=MAX_AGE_DAYS):
    """True when a stored extract's .json (info) is complete and was stored at most max_age days ago."""
    today = today or datetime.date.today()
    try:
        stored = datetime.date.fromisoformat(str(info.get("stored", "")))
    except ValueError:
        return False
    return bool(re.fullmatch(r"[0-9a-f]{64}", str(info.get("sha256", "")))) and 0 <= (today - stored).days <= max_age


class Store:
    """The release RELEASE of repo, read through the REST API with token (None: the store is not used)."""

    def __init__(self, repo=None, token=None, opener=None):
        """repo "owner/name" and token default to GITHUB_REPOSITORY and GH_TOKEN (or GITHUB_TOKEN)."""
        self.repo = repo if repo is not None else os.environ.get("GITHUB_REPOSITORY", "")
        self.token = token if token is not None else (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", ""))
        self.opener = opener or urllib.request.urlopen
        self._assets = None

    def usable(self):
        """True when there is a repository and a token to ask with."""
        return bool(re.fullmatch(r"[\w.-]+/[\w.-]+", self.repo or "") and self.token)

    def _get(self, url, accept="application/vnd.github+json", timeout=60):
        """One GET to GitHub (its response object)."""
        req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "place-packs-builder/1"})
        # Not sent on to another host: a release file is answered with a redirect to GitHub's file storage.
        req.add_unredirected_header("Authorization", f"Bearer {self.token}")
        return self.opener(req, timeout=timeout)

    def assets(self):
        """{file name: asset id} of the release ({} when it does not exist yet)."""
        if self._assets is None:
            self._assets = {}
            try:
                with self._get(f"{API}/repos/{self.repo}/releases/tags/{RELEASE}") as r:
                    rid = json.loads(r.read().decode("utf-8"))["id"]
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return self._assets
                raise
            page = 1
            while True:
                with self._get(f"{API}/repos/{self.repo}/releases/{rid}/assets?per_page=100&page={page}") as r:
                    got = json.loads(r.read().decode("utf-8"))
                self._assets.update({a["name"]: a["id"] for a in got})
                if len(got) < 100:
                    break
                page += 1
        return self._assets

    def _download(self, asset_id, target):
        """Download one asset of the release to target (through a .partial file)."""
        partial = target + ".partial"
        with self._get(f"{API}/repos/{self.repo}/releases/assets/{asset_id}", "application/octet-stream",
                       timeout=600) as r, open(partial, "wb") as f:
            while True:
                block = r.read(1 << 20)
                if not block:
                    break
                f.write(block)
        os.replace(partial, target)

    def info(self, geofabrik):
        """The stored .json of an extract, or None."""
        name = slug(geofabrik) + ".json"
        if name not in self.assets():
            return None
        tmp = os.path.join(os.environ.get("RUNNER_TEMP") or "/tmp", f"osm-store-{os.getpid()}-{name}")
        try:
            self._download(self.assets()[name], tmp)
            with open(tmp, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError, urllib.error.URLError):
            return None
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def get(self, geofabrik, target, today=None):
        """Put the stored extract at target when a fresh one is there and its SHA-256 matches. Returns its .json
        info ({"version", "date", "sha256", ...}) or None (not stored, too old, or not matching)."""
        if not self.usable():
            return None
        try:
            info = self.info(geofabrik)
            name = slug(geofabrik) + ".osm.pbf"
            if not info or not fresh(info, today) or name not in self.assets():
                return None
            os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
            self._download(self.assets()[name], target)
        except (OSError, urllib.error.URLError, ValueError) as e:
            print(f"  osm-extracts: {geofabrik} could not be taken from the release ({str(e)[:120]})", flush=True)
            return None
        if sha256_of(target) != info["sha256"]:
            os.remove(target)
            print(f"  osm-extracts: {geofabrik} does not match its SHA-256; not used", flush=True)
            return None
        return info


def put(geofabrik, path, version, date, repo=None, run=subprocess.run):
    """Store an extract in the release (the file, then its .json last, so a reader never finds a .json without its
    file). Returns the .json info, or None when it is too large for a release file."""
    size = os.path.getsize(path)
    if size > MAX_ASSET:
        print(f"  osm-extracts: {geofabrik} is {size / 1e9:.1f} GB, over a release file's limit; not stored", flush=True)
        return None
    repo = repo or os.environ.get("GITHUB_REPOSITORY", "")
    name = slug(geofabrik)
    info = {"geofabrik": geofabrik, "url": url_of(geofabrik), "version": version, "date": date, "size": size,
            "sha256": sha256_of(path), "stored": datetime.date.today().isoformat(),
            "licence": "OpenStreetMap data (c) OpenStreetMap contributors, ODbL 1.0; extract by Geofabrik GmbH"}
    folder = os.path.dirname(os.path.abspath(path))
    pbf, meta = os.path.join(folder, name + ".osm.pbf"), os.path.join(folder, name + ".json")
    if os.path.abspath(path) != pbf:
        os.replace(path, pbf)
    with open(meta, "w", encoding="utf-8") as f:
        json.dump(info, f, indent=1)
    if run(["gh", "release", "view", RELEASE, "--repo", repo], capture_output=True, check=False).returncode != 0:
        run(["gh", "release", "create", RELEASE, "--repo", repo, "--prerelease", "--latest=false", "--title",
             "OpenStreetMap extracts (for the builds, not for download)", "--notes",
             "Each Geofabrik extract the monthly builds need, downloaded once and shared by their jobs "
             "(placepacks/osm_store.py), with its SHA-256 in the .json beside it. OpenStreetMap data (c) "
             "OpenStreetMap contributors, ODbL 1.0; extracts by Geofabrik GmbH (download.geofabrik.de)."],
            check=False)
    for file in (pbf, meta):
        for attempt in range(3):
            if run(["gh", "release", "upload", RELEASE, file, "--repo", repo, "--clobber"], check=False).returncode == 0:
                break
            if attempt == 2:
                raise RuntimeError(f"{os.path.basename(file)} could not be stored in the release {RELEASE}")
            time.sleep(30)
    return info


def from_geofabrik(geofabrik, target):
    """Download an extract from Geofabrik (its folder address first, then the older flat one), checked against its
    .md5 file. Returns (version, date). Busy answers are tried again (fetch.download: Retry-After obeyed)."""
    from placepacks import fetch
    last = None
    for candidate in fetch.geofabrik_candidates(url_of(geofabrik)):
        try:
            version, date = fetch.download(candidate, target, pause=2)
        except Exception as e:      # noqa: BLE001 - only "not found" moves on to the next address
            last = e
            if fetch.not_found(e):
                continue
            raise
        if not fetch.md5_ok(target, candidate):
            os.remove(target)
            raise ValueError(f"{candidate}: the download does not match Geofabrik's .md5 file")
        return version, date
    raise FileNotFoundError(f"{url_of(geofabrik)}: not found ({last})")


def get(geofabrik, target, store=None):
    """The extract at target: from the release when a fresh copy is there, else from Geofabrik. Returns (version,
    date, where) with where "release" or "geofabrik"."""
    store = store if store is not None else Store()
    info = store.get(geofabrik, target)
    if info:
        print(f"  {geofabrik}: the shared copy from the release {RELEASE} (stored {info.get('stored')})", flush=True)
        return info.get("version", ""), info.get("date", ""), "release"
    version, date = from_geofabrik(geofabrik, target)
    return version, date, "geofabrik"


def fill(paths, folder, store=None, sleep=time.sleep, download=None, keep=None, waits=FILL_RETRY_WAITS):
    """The extracts job: each extract of paths not stored fresh is downloaded from Geofabrik once and stored.
    Failed ones are tried again after each of waits (minutes apart, not at once). Returns {path: "stored",
    "fresh", "too large" or "failed: why"}."""
    store = store if store is not None else Store()
    download = download or from_geofabrik
    keep = keep or put
    result = {}
    todo = []
    for p in dict.fromkeys(paths):
        info = store.info(p) if store.usable() else None
        if info and fresh(info):
            result[p] = "fresh"
        else:
            todo.append(p)
    print(f"{len(result)} extracts already stored this month; {len(todo)} to download from Geofabrik", flush=True)
    for attempt in range(len(waits) + 1):
        if attempt:
            print(f"{len(todo)} extracts failed; trying them again in {waits[attempt - 1] // 60} min", flush=True)
            sleep(waits[attempt - 1])
        failed = []
        for n, p in enumerate(todo):
            if n:
                sleep(FILL_PAUSE)
            target = os.path.join(folder, slug(p) + ".osm.pbf")
            try:
                version, date = download(p, target)
                info = keep(p, target, version, date)
                result[p] = "stored" if info else "too large"
                print(f"{p}: {result[p]} ({version})", flush=True)
            except Exception as e:  # noqa: BLE001 - recorded; tried again later, else its jobs ask Geofabrik
                result[p] = f"failed: {str(e)[:200]}"
                failed.append(p)
                print(f"{p}: {result[p]}", flush=True)
            for f in os.listdir(folder):
                if f.startswith(slug(p) + "."):
                    os.remove(os.path.join(folder, f))
        todo = failed
        if not todo:
            break
    return result


def main(argv=None):
    """The command line (see the module docstring)."""
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fill")
    f.add_argument("paths", nargs="*")
    f.add_argument("--dir", default="extracts")
    g = sub.add_parser("get")
    g.add_argument("path")
    g.add_argument("--out", required=True)
    a = p.parse_args(argv)
    if a.cmd == "fill":
        os.makedirs(a.dir, exist_ok=True)
        result = fill([x for x in a.paths if x], a.dir)
        failed = {k: v for k, v in result.items() if v.startswith("failed")}
        print(f"{sum(v == 'stored' for v in result.values())} stored, {sum(v == 'fresh' for v in result.values())} "
              f"already there, {len(failed)} failed (their jobs ask Geofabrik themselves, once).")
        return 0
    _, date, _ = get(a.path, a.out)
    print(date)
    return 0


if __name__ == "__main__":
    sys.exit(main())
