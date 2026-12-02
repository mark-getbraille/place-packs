"""Building the directions and address search packs (placepacks/directions.py, placepacks/addressbook.py), run by
.github/workflows/directions-packs.yml. Each step is a command:

    python -m placepacks.directions_build nad-split NAD_r20_TXT.zip --out nad-split
        Reads the National Address Database once (a zip of about 8.5 GB, Deflate64, streamed through unzip or 7z)
        and writes one small file per state: nad-split/<region id>/nad.csv.gz with only the columns the address
        books use (number, street, unit, city, zip, lat, lon).
    python -m placepacks.directions_build routing us-rhode-island --pbf ri.osm.pbf --out work
        Makes the Valhalla routing tiles of a state's OpenStreetMap extract (pyvalhalla's valhalla_build_tiles) and
        puts them in one file, work/us-rhode-island-routing.tar (valhalla_build_extract). The engine reads that
        file directly; nothing is unpacked on the person's computer.
    python -m placepacks.directions_build addresses us-rhode-island --pbf ri.osm.pbf --nad nad-split \\
            --packs packs --out work
        Makes the address book work/us-rhode-island.addrbook: the NAD's rows of the state and OpenStreetMap's
        addr:* tags, duplicates merged, and the named places of the state's place packs (in the folder packs, when
        they could be downloaded) linked to their addresses by key (addressbook.BookWriter).
    python -m placepacks.directions_build package us-rhode-island routing work/us-rhode-island-routing.tar \\
            --out dist --date 20261209
        Compresses a pack (gzip) into parts of at most directions.PART_LIMIT bytes, named
        us-rhode-island-routing-20261209.tar.gz (and .part2 ... when it needs several), with each part's size and
        SHA-256 and the whole file's, and writes the list entry dist/us-rhode-island-routing.json.
    python -m placepacks.directions_build list --entries dist --previous old/directions.json --out directions.json
        The new list: the previous list's entries, replaced by the new entries; the names of every published part
        are printed to keep.txt beside it, so the publish job can delete files no list names.

Every download is made by the workflow with this project's User-Agent, one Geofabrik extract per build job and at
most four jobs at once (Geofabrik's own guidance for its download server); nothing here fetches from the internet.
"""

import argparse
import csv
import datetime
import glob
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys

from placepacks import addressbook, directions, regions

NAD_COLUMNS = {"number": "AddNo_Full", "street": "StNam_Full", "unit": ("Unit", "SubAddress", "Room"),
               "city": ("Post_City", "Inc_Muni", "Uninc_Comm"), "zip": "Zip_Code", "lat": "Latitude",
               "lon": "Longitude", "state": "State"}
LINK_CLASSES = {"business", "public", "landmark", "building", "campus"}   # named places an address can belong to
MAX_LINK_AREA_M2 = 20_000          # a larger named area (a campus, a park) has no one address at its middle
SOURCES = {
    "nad": ("nad", "National Address Database (USDOT)", "US-Government-Work",
            "Contains address points from the U.S. Department of Transportation's National Address Database, "
            "compiled from state, county, city and tribal addressing authorities. Not for use as a mailing list.",
            "https://www.transportation.gov/gis/national-address-database"),
    "osm": ("osm", "OpenStreetMap", "ODbL-1.0", "© OpenStreetMap contributors (ODbL 1.0).",
            "https://www.openstreetmap.org/copyright"),
}


def state_regions():
    """{two-letter code: region id} of the US states, DC and Puerto Rico (never a sub-region)."""
    return {r["code"]: rid for rid, r in regions.REGIONS.items()
            if r.get("cc") == "US" and not r.get("parent") and r.get("code")}


def _first(row, spec):
    """The first non-empty value of a column or of a tuple of columns."""
    for col in (spec if isinstance(spec, tuple) else (spec,)):
        v = (row.get(col) or "").strip()
        if v:
            return v
    return ""


# ------------------------------------------------------------------------------------------- the NAD

def nad_split(path, out):
    """Write out/<region id>/nad.csv.gz for every state of the NAD file (see the module notes). Returns {region:
    rows}."""
    from placepacks.readers.tabular import open_texts
    codes = state_regions()
    writers, files, counts = {}, [], {}
    try:
        for text in open_texts(path, "*.txt"):
            for row in csv.DictReader(text):
                rid = codes.get((row.get(NAD_COLUMNS["state"]) or "").strip().upper())
                if not rid:
                    continue
                if rid not in writers:
                    os.makedirs(os.path.join(out, rid), exist_ok=True)
                    f = gzip.open(os.path.join(out, rid, "nad.csv.gz"), "wt", encoding="utf-8", newline="",
                                  compresslevel=5)
                    files.append(f)
                    writers[rid] = csv.writer(f)
                    writers[rid].writerow(["number", "street", "unit", "city", "zip", "lat", "lon"])
                writers[rid].writerow([_first(row, NAD_COLUMNS[k]) for k in
                                       ("number", "street", "unit", "city", "zip", "lat", "lon")])
                counts[rid] = counts.get(rid, 0) + 1
    finally:
        for f in files:
            f.close()
    return counts


# ------------------------------------------------------------------------------------------- OpenStreetMap

def osm_addresses(pbf):
    """(rows, named) of an OpenStreetMap extract, read with pyosmium: rows = [(number, street, unit, city, zip,
    lat, lon, place key)] of every node and way with addr:housenumber and addr:street (a way at the middle of its
    nodes); the place key ("n123", "w45") when the object is also a named place the place packs keep (its main tag,
    readers.osm.main_tag), else "". named = [(key, lat, lon, street)] of named places WITHOUT an own house number,
    for the likely links."""
    import osmium
    from placepacks.readers.osm import main_tag

    rows, named = [], []

    def handle(tags, key, lat, lon):
        """Keep one object's address, or note it as a named place without one."""
        number, street = tags.get("addr:housenumber", ""), tags.get("addr:street", "")
        is_place = bool(tags.get("name")) and main_tag(tags) is not None
        if number and street:
            rows.append((number, street, tags.get("addr:unit", "") or tags.get("addr:flats", ""),
                         tags.get("addr:city", ""), tags.get("addr:postcode", ""), lat, lon, key if is_place else ""))
        elif is_place:
            named.append((key, lat, lon, street))

    class Handler(osmium.SimpleHandler):
        """Nodes and ways with tags of interest (pyosmium)."""

        def node(self, n):
            """A node with an address or a name."""
            if "addr:housenumber" in n.tags or "name" in n.tags:
                handle({t.k: t.v for t in n.tags}, f"n{n.id}", n.location.lat, n.location.lon)

        def way(self, w):
            """A way with an address or a name: at the middle of its nodes."""
            if "addr:housenumber" not in w.tags and "name" not in w.tags:
                return
            tags = {t.k: t.v for t in w.tags}
            if "highway" in tags and "addr:housenumber" not in tags:
                return                                          # a street, not a place
            pts = [(nd.location.lat, nd.location.lon) for nd in w.nodes if nd.location.valid()]
            if not pts:
                return
            handle(tags, f"w{w.id}", sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))

    Handler().apply_file(pbf, locations=True, idx="flex_mem")
    return rows, named


# ------------------------------------------------------------------------------------------- the place packs

def pack_places(folder):
    """[(key, lat, lon, street)] of the named places in the place packs of a folder (core, extra, businesses) that
    can have an address: points of the LINK_CLASSES and small named areas, current ones only; street from a note
    "Address: 68 Sewall St, ..." where the source gave one."""
    from placepacks import fmt
    from placepacks.lookup import PackReader
    out = []
    for path in sorted(glob.glob(os.path.join(folder, "*.osmpack"))):
        try:
            pack = PackReader(path)
        except ValueError:
            continue
        if pack.part not in ("core", "extra", "businesses"):
            pack.close()
            continue
        marks = ",".join(f"'{c}'" for c in sorted(LINK_CLASSES))
        streets = {}
        try:
            for key, text in pack.con.execute("SELECT p.key, n.text FROM points p JOIN point_notes pn ON pn.id = p.id "
                                              "JOIN notes n ON n.id = pn.note WHERE n.text LIKE 'Address: %'"):
                line = text[len("Address: "):].split(",")[0]
                parsed = addressbook.parse(line)
                if parsed["number"] and parsed["street"]:
                    streets[key] = parsed["street"]
        except Exception:           # noqa: BLE001 - an older pack without notes
            pass
        for key, lat, lon, last in pack.con.execute(f"SELECT key, lat, lon, last FROM points WHERE cls IN ({marks})"):
            if pack.latest and last and last < pack.latest:
                continue
            out.append((key, lat / fmt.SCALE, lon / fmt.SCALE, streets.get(key, "")))
        for key, s, w, n, e, size, last in pack.con.execute(
                f"SELECT key, minlat, minlon, maxlat, maxlon, size, last FROM areas WHERE cls IN ({marks})"):
            if (pack.latest and last and last < pack.latest) or (size or 0) > MAX_LINK_AREA_M2:
                continue
            out.append((key, (s + n) / 2 / fmt.SCALE, (w + e) / 2 / fmt.SCALE, ""))
        pack.close()
    return out


def build_book(region_id, out_folder, pbf=None, nad=None, packs=None, built=""):
    """Make the address book of a region (see the module notes). nad: the nad-split folder or a nad.csv.gz file;
    packs: the folder of the region's place packs (or None). Returns (path, counts)."""
    r = regions.REGIONS[region_id]
    w, s, e, n = r["bbox"]
    os.makedirs(out_folder, exist_ok=True)
    path = os.path.join(out_folder, directions.local_name(region_id, "addresses"))
    book = addressbook.BookWriter(path, region_id, r["name"], r.get("code", ""), bounds=(s, w, n, e))
    nad_file = nad
    if nad and os.path.isdir(nad):
        nad_file = os.path.join(nad, region_id, "nad.csv.gz")
    if nad_file and os.path.isfile(nad_file):
        book.source(*SOURCES["nad"])
        with gzip.open(nad_file, "rt", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                book.add("nad", row["number"], row["street"], row["unit"], row["city"], row["zip"], row["lat"],
                         row["lon"])
    named = []
    if pbf:
        book.source(*SOURCES["osm"])
        rows, named = osm_addresses(pbf)
        for number, street, unit, city, zip_code, lat, lon, key in rows:
            book.add("osm", number, street, unit, city, zip_code, lat, lon, place=key)
    for key, lat, lon, street in named:
        book.place(key, lat, lon, street)
    if packs and os.path.isdir(packs):
        for key, lat, lon, street in pack_places(packs):
            book.place(key, lat, lon, street)
    counts = book.finish(built=built)
    return path, counts


# ------------------------------------------------------------------------------------------- routing tiles

def valhalla_bin(name):
    """The path of one of pyvalhalla's programs (valhalla_build_tiles)."""
    import valhalla
    folder = os.path.join(os.path.dirname(valhalla.__file__), "bin")
    for candidate in (name, name + ".exe"):
        path = os.path.join(folder, candidate)
        if os.path.isfile(path):
            return path
    found = shutil.which(name)
    if found:
        return found
    raise SystemExit(f"{name} was not found (pip install pyvalhalla)")


def build_routing(region_id, pbf, out_folder, threads=None):
    """Make work/<region>-routing.tar from an OpenStreetMap extract: Valhalla's tiles (bicycle data left out),
    then one tar file of them with its index (valhalla_build_extract). Returns (path, counts)."""
    import valhalla
    os.makedirs(out_folder, exist_ok=True)
    tiles = os.path.join(out_folder, f"{region_id}-tiles")
    tar = os.path.join(out_folder, directions.local_name(region_id, "routing"))
    shutil.rmtree(tiles, ignore_errors=True)
    os.makedirs(tiles)
    open(tar, "wb").close()                         # get_config wants the file to be there
    config = valhalla.get_config(tile_extract=tar, tile_dir=tiles, verbose=False)
    config["mjolnir"]["concurrency"] = int(threads or os.cpu_count() or 2)
    config["mjolnir"]["include_bicycle"] = False
    config["mjolnir"]["data_processing"] = {**config["mjolnir"].get("data_processing", {}),
                                            "use_admin_db": False}
    path = os.path.join(out_folder, f"{region_id}-valhalla.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=1)
    os.remove(tar)
    subprocess.run([valhalla_bin("valhalla_build_tiles"), "-c", path, pbf], check=True)
    subprocess.run([sys.executable, "-m", "valhalla.valhalla_build_extract", "-c", path, "--overwrite"], check=True,
                   env=dict(os.environ, PATH=os.path.dirname(valhalla_bin("valhalla_build_tiles")) + os.pathsep +
                            os.environ.get("PATH", "")))
    count = sum(len(files) for _, _, files in os.walk(tiles))
    tiles_bytes = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(tiles) for f in fs)
    shutil.rmtree(tiles, ignore_errors=True)
    os.remove(path)
    return tar, {"tiles": count, "tiles_bytes": tiles_bytes, "tar_bytes": os.path.getsize(tar)}


# ------------------------------------------------------------------------------------------- packaging

class _Parts(io.RawIOBase):
    """A file that writes into parts of at most limit bytes: base, base.part2, base.part3 ... (the first part keeps
    the plain name), with each part's size and SHA-256."""

    def __init__(self, base, limit):
        """Start the first part."""
        super().__init__()
        self.base, self.limit, self.parts, self.f = base, limit, [], None
        self._next()

    def _next(self):
        """Close the part being written and start the next one."""
        self._close_part()
        n = len(self.parts) + 1
        name = self.base if n == 1 else f"{self.base}.part{n}"
        self.f, self.h, self.size = open(name, "wb"), hashlib.sha256(), 0
        self.parts.append({"path": name})

    def _close_part(self):
        """Record the part being written."""
        if self.f is not None:
            self.f.close()
            self.parts[-1].update(size=self.size, sha256=self.h.hexdigest())
            self.f = None

    def writable(self):
        """It is written to."""
        return True

    def write(self, data):
        """Write bytes, starting a new part at the limit."""
        data = memoryview(data)
        written = 0
        while written < len(data):
            if self.size >= self.limit:
                self._next()
            room = self.limit - self.size
            chunk = data[written:written + room]
            self.f.write(chunk)
            self.h.update(chunk)
            self.size += len(chunk)
            written += len(chunk)
        return written

    def close(self):
        """Finish the last part."""
        self._close_part()
        super().close()


def package(region_id, kind, path, out, date, limit=directions.PART_LIMIT, extra=None):
    """Compress a pack into published parts and write its list entry (see the module notes). Returns the entry."""
    os.makedirs(out, exist_ok=True)
    suffix = ".tar.gz" if kind == "routing" else ".addrbook.gz"
    stem = f"{region_id}-routing-{date}" if kind == "routing" else f"{region_id}-addresses-{date}"
    base = os.path.join(out, stem + suffix)
    whole, size = hashlib.sha256(), 0
    parts = _Parts(base, limit)
    with gzip.GzipFile(filename="", mode="wb", fileobj=parts, compresslevel=6, mtime=0) as gz, open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            whole.update(block)
            size += len(block)
            gz.write(block)
    parts.close()
    entry = {"region": region_id, "kind": kind, "file": directions.local_name(region_id, kind), "size": size,
             "sha256": whole.hexdigest(), "compression": "gzip", "built": date,
             "parts": [{"name": os.path.basename(p["path"]), "size": p["size"], "sha256": p["sha256"]}
                       for p in parts.parts]}
    entry.update(extra or {})
    with open(os.path.join(out, directions.key_of(region_id, kind) + ".json"), "w", encoding="utf-8") as f:
        json.dump(entry, f, indent=1, sort_keys=True)
    return entry


def make_list(entries_folder, previous=None, out="directions.json", built=""):
    """The new directions.json: the previous list's entries, replaced by the entries in entries_folder; keep.txt
    beside it names every part the list names. Returns the list."""
    packs = {}
    if previous and os.path.isfile(previous):
        try:
            with open(previous, "rb") as f:
                packs = directions.parse_list(f.read())
        except ValueError:
            packs = {}
    for path in sorted(glob.glob(os.path.join(entries_folder, "*.json"))):
        with open(path, encoding="utf-8") as f:
            entry = json.load(f)
        if isinstance(entry, dict) and entry.get("kind") in directions.KINDS and entry.get("parts"):
            packs[directions.key_of(entry["region"], entry["kind"])] = entry
    doc = {"format": directions.LIST_FORMAT, "version": 1, "built": built, "release": directions.RELEASE,
           "packs": dict(sorted(packs.items())),
           "attribution": {"routing": directions.ATTRIBUTION,
                           "addresses": " ".join(s[3] for s in SOURCES.values())},
           "licences": {"code": "MIT", "routing": "ODbL-1.0 (OpenStreetMap)",
                        "addresses": "ODbL-1.0 (OpenStreetMap rows) and US-Government-Work (NAD rows)",
                        "engine": "Valhalla, MIT"}}
    data = json.dumps(doc, separators=(",", ":"), sort_keys=False)
    if len(data) > directions.LIST_LIMIT:
        raise SystemExit("directions.json would be larger than the programs read")
    with open(out, "w", encoding="utf-8") as f:
        f.write(data)
    with open(os.path.join(os.path.dirname(os.path.abspath(out)), "keep.txt"), "w", encoding="utf-8") as f:
        for e in doc["packs"].values():
            for p in e["parts"]:
                f.write(p["name"] + "\n")
    return doc


# ------------------------------------------------------------------------------------------- the workflow's helpers

def plan(only=""):
    """The workflow's matrix: [{"region": id}] of the US states, DC and Puerto Rico, or of the ids in only (spaces
    or commas). An unknown id, or a sub-region, stops with the list of known ids."""
    known = sorted(state_regions().values())
    wanted = [w for w in only.replace(",", " ").split() if w]
    for w in wanted:
        if w not in known:
            raise SystemExit(f"Unknown region {w}. Directions packs are made for: {' '.join(known)}")
    return [{"region": r} for r in (wanted or known)]


def fetch_osm(region_id, target):
    """Download a state's OpenStreetMap extract from Geofabrik (its folder address first, then the older flat
    one), checked against Geofabrik's .md5 file. Returns the extract's date from its Last-Modified ("" if none)."""
    from placepacks import fetch
    url = f"https://download.geofabrik.de/{regions.REGIONS[region_id]['geofabrik']}-latest.osm.pbf"
    last = None
    for candidate in fetch.geofabrik_candidates(url):
        try:
            _, date = fetch.download(candidate, target, pause=2)
        except Exception as e:      # noqa: BLE001 - the next address
            last = e
            if fetch.not_found(e):
                continue
            raise
        if not fetch.md5_ok(target, candidate):
            raise SystemExit(f"{candidate}: the download does not match Geofabrik's checksum")
        return date
    raise SystemExit(f"{url}: not found ({last})")


def fetch_place_packs(region_id, folder):
    """Download the region's core, extra and businesses place packs (a parent: its sub-regions') into folder, for
    linking places to addresses. A part that cannot be had is left out (the book is made without its links)."""
    from placepacks import download
    got = []
    for part in ("core", "extra", "businesses"):
        try:
            download.ensure_pack(region_id, part=part, folder=folder)
            got.append(part)
        except Exception as e:      # noqa: BLE001 - not published yet, or a busy server
            print(f"  {region_id} {part}: not used ({str(e)[:120]})", flush=True)
    return got


def _values(cat):
    """The catalogue's settings as the values its addresses are filled with (nad_release ...)."""
    settings = cat.get("settings") or {}
    return {k: v for k, v in settings.items() if isinstance(v, (str, int))} if isinstance(settings, dict) else {}


def nad_version():
    """The version of the newest NAD release (its data.transportation.gov blobId and rowsUpdatedAt), or "" when
    the publisher's metadata cannot be read."""
    from placepacks import catalogue, fetch
    cat = catalogue.load()
    entry = next(e for e in cat["accepted"] if e["id"] == "nad")
    try:
        files = fetch.national_files(entry, _values(cat))
    except Exception:               # noqa: BLE001 - the metadata cannot be read
        return ""
    return files[0][2] or files[0][1] if files else ""


def fetch_nad(folder):
    """Download the newest NAD zip into folder (when no copy is there) and return its path."""
    from placepacks import catalogue, fetch
    found = sorted(glob.glob(os.path.join(folder, "*.zip")))
    if found:
        return found[-1]
    cat = catalogue.load()
    entry = next(e for e in cat["accepted"] if e["id"] == "nad")
    url, name, _ = fetch.national_files(entry, _values(cat))[0]
    target = os.path.join(folder, name)
    fetch.download(url, target, pause=2)
    return target


def main(argv=None):
    """The commands of the module notes."""
    p = argparse.ArgumentParser(prog="python -m placepacks.directions_build", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    a = sub.add_parser("nad-split")
    a.add_argument("zip")
    a.add_argument("--out", required=True)
    a = sub.add_parser("routing")
    a.add_argument("region")
    a.add_argument("--pbf", required=True)
    a.add_argument("--out", required=True)
    a = sub.add_parser("addresses")
    a.add_argument("region")
    a.add_argument("--pbf")
    a.add_argument("--nad")
    a.add_argument("--packs")
    a.add_argument("--out", required=True)
    a = sub.add_parser("package")
    a.add_argument("region")
    a.add_argument("kind", choices=directions.KINDS)
    a.add_argument("file")
    a.add_argument("--out", required=True)
    a.add_argument("--date", default=datetime.date.today().strftime("%Y%m%d"))
    a.add_argument("--extra", default="", help="a JSON file of more fields for the entry (counts, dates)")
    a = sub.add_parser("plan")
    a.add_argument("--only", default="")
    a = sub.add_parser("fetch-osm")
    a.add_argument("region")
    a.add_argument("--out", required=True)
    a = sub.add_parser("place-packs")
    a.add_argument("region")
    a.add_argument("--out", required=True)
    sub.add_parser("nad-version")
    a = sub.add_parser("fetch-nad")
    a.add_argument("--dir", required=True)
    a = sub.add_parser("list")
    a.add_argument("--entries", required=True)
    a.add_argument("--previous")
    a.add_argument("--out", required=True)
    a.add_argument("--date", default=datetime.date.today().strftime("%Y%m%d"))
    args = p.parse_args(argv)
    if args.command == "plan":
        print(json.dumps(plan(args.only), separators=(",", ":")))
    elif args.command == "fetch-osm":
        print(fetch_osm(args.region, args.out))
    elif args.command == "place-packs":
        print(" ".join(fetch_place_packs(args.region, args.out)))
    elif args.command == "nad-version":
        print(nad_version())
    elif args.command == "fetch-nad":
        print(fetch_nad(args.dir))
    elif args.command == "nad-split":
        counts = nad_split(args.zip, args.out)
        print(json.dumps(counts, indent=1, sort_keys=True))
    elif args.command == "routing":
        path, counts = build_routing(args.region, args.pbf, args.out)
        print(f"{path}: {json.dumps(counts)}")
        with open(os.path.join(args.out, f"{args.region}-routing-counts.json"), "w", encoding="utf-8") as f:
            json.dump(counts, f)
    elif args.command == "addresses":
        path, counts = build_book(args.region, args.out, pbf=args.pbf, nad=args.nad, packs=args.packs,
                                  built=datetime.date.today().strftime("%Y%m%d"))
        print(f"{path}: {json.dumps(counts, sort_keys=True)}")
        with open(os.path.join(args.out, f"{args.region}-addresses-counts.json"), "w", encoding="utf-8") as f:
            json.dump(counts, f, sort_keys=True)
    elif args.command == "package":
        extra = {}
        if args.extra and os.path.isfile(args.extra):
            with open(args.extra, encoding="utf-8") as f:
                extra = json.load(f)
        entry = package(args.region, args.kind, args.file, args.out, args.date, extra=extra)
        print(json.dumps(entry, indent=1))
    elif args.command == "list":
        doc = make_list(args.entries, args.previous, args.out, args.date)
        print(f"{len(doc['packs'])} packs in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
