"""Politeness to Geofabrik: each extract is downloaded once per run and shared through the release "osm-extracts"
(placepacks/osm_store.py), a busy server's Retry-After is obeyed, and failed extracts are tried again later, not at
once. Offline: a made-up GitHub and a made-up Geofabrik only."""

import datetime
import email.utils
import hashlib
import io
import json
import os
import sys
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from placepacks import fetch, osm_store  # noqa: E402

VT = "north-america/us/vermont"


def test_names_and_freshness():
    assert osm_store.slug(VT) == "north-america--us--vermont"
    for bad in ("../x", "a b", "", "north-america/us/vermont/../../x"):
        try:
            osm_store.slug(bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    today = datetime.date(2026, 12, 9)
    good = {"sha256": "a" * 64, "stored": "2026-12-02"}
    assert osm_store.fresh(good, today)                                  # the place packs' copy, a week later
    assert not osm_store.fresh(dict(good, stored="2026-11-02"), today)  # last month's
    assert not osm_store.fresh(dict(good, sha256="x"), today) and not osm_store.fresh({}, today)


class FakeGitHub:
    """A made-up GitHub release API: release "osm-extracts" with the given files {name: bytes}."""

    def __init__(self, files):
        self.files, self.asked = files, []
        self.ids = {name: 100 + i for i, name in enumerate(files)}

    def __call__(self, req, timeout=None):
        url = req.full_url
        self.asked.append(url)
        assert req.unredirected_hdrs.get("Authorization") == "Bearer t0k3n"   # never sent on to another host
        assert "Authorization" not in req.headers
        if url.endswith("/releases/tags/osm-extracts"):
            return io.BytesIO(json.dumps({"id": 7}).encode())
        if "/releases/7/assets" in url:
            return io.BytesIO(json.dumps([{"name": n, "id": i} for n, i in self.ids.items()]).encode())
        asset = int(url.rsplit("/", 1)[1])
        name = next(n for n, i in self.ids.items() if i == asset)
        return io.BytesIO(self.files[name])


def stored(data, when=None):
    """The release files of a stored Vermont extract with these bytes."""
    info = {"geofabrik": VT, "version": "etag-1", "date": "2026-12-01", "sha256": hashlib.sha256(data).hexdigest(),
            "stored": (when or datetime.date.today()).isoformat()}
    return {"north-america--us--vermont.osm.pbf": data,
            "north-america--us--vermont.json": json.dumps(info).encode()}


def test_a_job_takes_the_shared_copy_and_checks_it(tmp_path):
    hub = FakeGitHub(stored(b"made-up extract"))
    store = osm_store.Store("someone/place-packs", "t0k3n", hub)
    info = store.get(VT, str(tmp_path / "x.osm.pbf"))
    assert info["version"] == "etag-1" and (tmp_path / "x.osm.pbf").read_bytes() == b"made-up extract"
    # A copy that does not match its SHA-256 is not used (the job then asks Geofabrik).
    files = stored(b"made-up extract")
    files["north-america--us--vermont.osm.pbf"] = b"cut off"
    assert osm_store.Store("someone/place-packs", "t0k3n", FakeGitHub(files)).get(VT, str(tmp_path / "y")) is None
    assert not os.path.exists(tmp_path / "y")
    # Last month's copy is not used either.
    old = FakeGitHub(stored(b"made-up extract", datetime.date.today() - datetime.timedelta(days=40)))
    assert osm_store.Store("someone/place-packs", "t0k3n", old).get(VT, str(tmp_path / "z")) is None
    # Without a repository and a token (a test, someone's own computer) the release is not asked at all.
    assert osm_store.Store("", "", hub).get(VT, str(tmp_path / "w")) is None


def test_the_osm_source_reads_the_shared_copy_without_asking_geofabrik(tmp_path, monkeypatch):
    from placepacks import catalogue
    hub = FakeGitHub(stored(b"made-up extract"))
    monkeypatch.setenv("GITHUB_REPOSITORY", "someone/place-packs")
    monkeypatch.setenv("GH_TOKEN", "t0k3n")
    monkeypatch.setattr(osm_store.urllib.request, "urlopen", hub)
    monkeypatch.setattr(fetch, "download", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Geofabrik asked")))
    entry = next(e for e in catalogue.load()["accepted"] if e["id"] == "osm")
    region = dict(catalogue.regions()["us-vermont"])
    got = fetch.fetch_source(entry, region, catalogue.settings_for(catalogue.load(), region), str(tmp_path), None)
    assert got["ok"] and got["version"] == "etag-1" and open(got["path"], "rb").read() == b"made-up extract"


def test_fill_downloads_each_extract_once_and_tries_failures_later(tmp_path):
    asked, kept, slept = [], [], []
    tries = {"north-america/us/colorado": 0}

    def download(path, target):
        asked.append(path)
        if path == "north-america/us/colorado" and tries[path] < 1:
            tries[path] += 1
            raise urllib.error.URLError(OSError(101, "Network is unreachable"))
        open(target, "wb").write(b"pbf")
        return "etag", "2026-12-01"

    class NoStore:
        def usable(self):
            return False

    got = osm_store.fill([VT, "north-america/us/colorado", VT, "north-america/us/california"], str(tmp_path),
                         store=NoStore(), sleep=slept.append, download=download,
                         keep=lambda p, path, v, d: kept.append(p) or {"sha256": "a" * 64})
    assert got == {VT: "stored", "north-america/us/colorado": "stored", "north-america/us/california": "stored"}
    assert asked == [VT, "north-america/us/colorado", "north-america/us/california", "north-america/us/colorado"]
    # A pause between two downloads, and the failed one tried again only after a long wait.
    assert slept == [osm_store.FILL_PAUSE, osm_store.FILL_PAUSE, osm_store.FILL_RETRY_WAITS[0]]
    assert os.listdir(tmp_path) == []                                   # nothing left on the disk


def test_fill_skips_what_is_already_stored_this_month(tmp_path):
    class Fresh:
        def usable(self):
            return True

        def info(self, path):
            return {"sha256": "b" * 64, "stored": datetime.date.today().isoformat()} if path == VT else None
    got = osm_store.fill([VT, "north-america/us/maine"], str(tmp_path), store=Fresh(), sleep=lambda s: None,
                         download=lambda p, t: (open(t, "wb").write(b"x"), ("e", "d"))[1],
                         keep=lambda *a: {"sha256": "c" * 64})
    assert got == {VT: "fresh", "north-america/us/maine": "stored"}


def test_put_stores_the_file_then_its_checksum(tmp_path):
    calls = []

    class Done:
        returncode = 0

    def run(cmd, **k):
        calls.append(cmd)
        return Done()
    (tmp_path / "x.osm.pbf").write_bytes(b"pbf")
    info = osm_store.put(VT, str(tmp_path / "x.osm.pbf"), "etag", "2026-12-01", repo="someone/place-packs", run=run)
    assert info["sha256"] == hashlib.sha256(b"pbf").hexdigest() and info["stored"] == datetime.date.today().isoformat()
    uploads = [c[4] for c in calls if c[:3] == ["gh", "release", "upload"]]
    assert [os.path.basename(u) for u in uploads] == ["north-america--us--vermont.osm.pbf",
                                                      "north-america--us--vermont.json"]


def busy(code, retry_after=None):
    """A made-up refusal with a Retry-After header."""
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://download.example/x.osm.pbf", code, "Busy", headers, None)


def test_retry_after_is_obeyed(tmp_path, monkeypatch):
    now = datetime.datetime(2026, 12, 2, 12, 0, tzinfo=datetime.timezone.utc)
    assert fetch.retry_after(busy(429, "120")) == 120
    assert fetch.retry_after(busy(503, email.utils.format_datetime(now + datetime.timedelta(minutes=5))), now) == 300
    assert fetch.retry_after(busy(503)) == 0 and fetch.retry_after(ValueError("x")) == 0
    # The download waits as long as the server asks when that is longer than its own wait.
    answers = [busy(429, "200"), None]
    slept = []

    class Body(io.BytesIO):
        headers = {"ETag": "e1"}
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def request(url, **k):
        a = answers.pop(0)
        if a:
            raise a
        return Body(b"data")
    monkeypatch.setattr(fetch, "request", request)
    monkeypatch.setattr(fetch, "_GIVE_UP_AT", None)
    fetch.download("https://download.example/x.osm.pbf", str(tmp_path / "x"), sleep=slept.append)
    assert slept == [200]
    # A server that asks for more than an hour is not waited for: the source is left out this month.
    answers[:] = [busy(503, "86400")]
    try:
        fetch.download("https://download.example/x.osm.pbf", str(tmp_path / "y"), sleep=slept.append)
    except urllib.error.HTTPError as e:
        assert e.code == 503
    else:
        raise AssertionError("a day's Retry-After must not be waited for")
