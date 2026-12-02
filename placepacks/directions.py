"""Turn-by-turn walking and driving directions and address search, offline, from two kinds of per-state packs
published in this repository's release "directions" (README, "Directions and address search packs"):

  - routing packs (us-vermont-routing.tar): the region's street network from OpenStreetMap, made into the tiles of
    the Valhalla routing engine (github.com/valhalla/valhalla, MIT) by .github/workflows/directions-packs.yml. The
    program asks Valhalla, through its Python package pyvalhalla (MIT; Windows, Linux and macOS wheels), for the
    route: walking ("pedestrian": sidewalks, footpaths and crossings where they are mapped, never motorways) or
    driving ("auto": one-way streets and turn restrictions respected).
  - address books (us-vermont.addrbook): every street address of the state, searchable (placepacks/addressbook.py).

The list of published packs is directions.json in the same release:

    {"format": "place-packs-directions-list", "version": 1, "built": "20261209", "release": "directions",
     "packs": {"us-vermont-routing": {"region": "us-vermont", "kind": "routing", "file": "us-vermont-routing.tar",
                                      "size": 123, "sha256": "...", "compression": "gzip",
                                      "parts": [{"name": "us-vermont-routing-20261209.tar.gz", "size": 45,
                                                 "sha256": "..."}],
                                      "built": "20261209", "osm_date": "2026-12-08", "engine": "valhalla 3.9.3"},
               "us-vermont-addresses": {"region": "us-vermont", "kind": "addresses", "file": "us-vermont.addrbook",
                                        ...}},
     "attribution": {...}}

A pack is published gzip-compressed, in parts of at most PART_LIMIT bytes (GitHub's limit is 2 GiB a file); the
program downloads the parts one after another into one file, unpacking as it goes, and checks each part's size and
SHA-256 and then the whole file's.

    from placepacks.directions import Catalogue, download, Router
    cat = Catalogue(cache_path="folder/directions.json")
    download("us-rhode-island", "routing", folder, catalogue=cat, progress=lambda done, total: None)
    router = Router(folder)
    d = router.route((41.8240, -71.4128), (41.8268, -71.4025), mode="walk", to_name="Made-up Pharmacy",
                     nav=navigate.Navigator(packs=...))
    d["phrase"]     # every step in one text, with the total distance and time
    d["steps"]      # ["Walk east on Westminster Street for about 500 feet.", ...]

Walking directions add what the navigation part of the place packs says about each crossing on the way (its
signals, accessible pedestrian signal, push button, tactile paving, curb cuts), when that part is downloaded
(navigate.Navigator). Without pyvalhalla, walking directions come from placepacks.route's own search over the
navigation part (short walks only).

Only the Python standard library is needed to list and download packs; routing needs pyvalhalla. Nothing about the
person is sent anywhere: the packs are plain files from the public release.
"""

import hashlib
import json
import math
import os
import threading
import time
import urllib.request
import zlib

from placepacks import regions as regions_mod

RELEASE = "directions"
PUBLIC_RELEASE = f"https://github.com/mark-getbraille/place-packs/releases/download/{RELEASE}/"
LIST_NAME = "directions.json"
LIST_FORMAT = "place-packs-directions-list"
LIST_LIMIT = 4 * 1024 * 1024
INSTALLED = "directions-installed.json"
USER_AGENT = "place-packs-client/2 (+https://github.com/mark-getbraille/place-packs)"
KINDS = ("routing", "addresses")
SUFFIX = {"routing": "-routing.tar", "addresses": ".addrbook"}
PART_LIMIT = 1_900_000_000      # bytes of one published part (GitHub allows 2 GiB a file)
WEEK = 7 * 24 * 3600
WALK_MAX_KM = 120               # longer walks are refused (Valhalla's own limit for walking is 250 km)
DRIVE_MAX_KM = 2500
ATTRIBUTION = ("Directions from OpenStreetMap data (© OpenStreetMap contributors, ODbL) with the Valhalla routing "
               "engine.")
MODES = {"walk": "pedestrian", "drive": "auto"}
KIND_WORDS = {"routing": "walking and driving directions", "addresses": "address search"}


class DirectionsError(Exception):
    """A plain message for the person: no pack, no route, the engine missing."""


class NeedsPack(DirectionsError):
    """The pack of a region is not downloaded. region: its id; kind: "routing" or "addresses"."""

    def __init__(self, message, region="", kind="routing"):
        """Keep the region and the kind beside the message."""
        super().__init__(message)
        self.region, self.kind = region, kind


def _open(url, timeout=60):
    """Open a URL with the project's User-Agent (GitHub's redirect to its download host is followed)."""
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=timeout)


def key_of(region, kind):
    """The list's key of a region's pack: "us-vermont-routing", "us-vermont-addresses"."""
    return f"{region}-{kind}"


def local_name(region, kind):
    """The pack's file name on this computer: "us-vermont-routing.tar", "us-vermont.addrbook"."""
    return region + SUFFIX[kind]


def parse_list(data):
    """{key: entry} of a directions.json (bytes or text). Raises ValueError when it is not one."""
    doc = json.loads(data if isinstance(data, str) else data.decode("utf-8"))
    if not isinstance(doc, dict) or doc.get("format") != LIST_FORMAT:
        raise ValueError("not a list of directions packs")
    packs = doc.get("packs") or {}
    out = {}
    for key, e in packs.items():
        if not isinstance(e, dict) or e.get("kind") not in KINDS or not e.get("parts"):
            continue
        out[key] = e
    return out


class Catalogue:
    """The published directions and address packs (directions.json), read at most once per max_age and kept in
    cache_path. opener(url) -> a response (the tests give their own)."""

    def __init__(self, base_url=PUBLIC_RELEASE, cache_path=None, opener=None, max_age=WEEK, now=time.time):
        """base_url: the release's download address (ending in "/"); cache_path: where the list is kept."""
        self.base_url, self.cache_path, self.max_age, self.now = base_url, cache_path, max_age, now
        self.open = opener or _open
        self._packs = None

    def cached(self):
        """The list from the cache file, whatever its age ({} when there is none)."""
        try:
            with open(self.cache_path, "rb") as f:
                return parse_list(f.read())
        except (OSError, TypeError, ValueError):
            return {}

    def packs(self, refresh=False):
        """{key: entry}: the cache when it is younger than max_age, else the list from the release. Raises
        DirectionsError when it cannot be read and nothing is cached."""
        if self._packs is not None and not refresh:
            return self._packs
        if not refresh and self.cache_path:
            try:
                if self.now() - os.path.getmtime(self.cache_path) < self.max_age:
                    self._packs = self.cached()
                    if self._packs:
                        return self._packs
            except OSError:
                pass
        try:
            with self.open(self.base_url + LIST_NAME) as r:
                data = r.read(LIST_LIMIT + 1)
            packs = parse_list(data)
        except (OSError, ValueError) as e:
            old = self.cached()
            if old:
                self._packs = old
                return old
            raise DirectionsError(f"The list of directions and address packs could not be read ({e}).") from None
        if self.cache_path:
            os.makedirs(os.path.dirname(os.path.abspath(self.cache_path)), exist_ok=True)
            with open(self.cache_path + ".partial", "wb") as f:
                f.write(data)
            os.replace(self.cache_path + ".partial", self.cache_path)
        self._packs = packs
        return packs

    def entry(self, region, kind):
        """The published entry of a region's pack, or None."""
        return self.packs().get(key_of(region, kind))

    def regions(self, kind=None):
        """The region ids with a published pack (of kind, when given), sorted."""
        return sorted({e["region"] for e in self.packs().values() if kind is None or e["kind"] == kind})

    def url_for(self, part_name):
        """The download address of one published part."""
        return self.base_url + part_name


def installed(folder):
    """{key: {"sha256", "built", "file"}} of the packs downloaded into folder (directions-installed.json)."""
    try:
        with open(os.path.join(folder, INSTALLED), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_installed(folder, data):
    """Write directions-installed.json."""
    path = os.path.join(folder, INSTALLED)
    with open(path + ".partial", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(path + ".partial", path)


def has_pack(folder, region, kind):
    """True when the region's pack of this kind is on this computer."""
    return os.path.isfile(os.path.join(folder, local_name(region, kind)))


def total_size(entry):
    """The bytes to download for an entry (all its parts)."""
    return sum(int(p.get("size") or 0) for p in entry.get("parts") or [])


def download(region, kind, folder, catalogue=None, progress=None, stop=None):
    """Download a region's pack of a kind into folder and return its path. progress(done, total) in downloaded
    bytes; stop() -> True to stop (the partial file is deleted). Each part must have its published size and SHA-256,
    and the unpacked file its own; otherwise DirectionsError and nothing is kept. Free space is checked first."""
    import shutil
    catalogue = catalogue or Catalogue(cache_path=os.path.join(folder, LIST_NAME))
    entry = catalogue.entry(region, kind)
    if entry is None:
        raise DirectionsError(f"No {KIND_WORDS[kind]} pack is published for {regions_mod.region_label(region)} yet.")
    os.makedirs(folder, exist_ok=True)
    target = os.path.join(folder, local_name(region, kind))
    need = int(entry.get("size") or 0) + total_size(entry) // 4 + 50_000_000
    try:
        free = shutil.disk_usage(folder).free
    except OSError:
        free = need
    if free < need:
        raise DirectionsError(f"There is not enough free space for this pack: it needs about {need // 1_000_000:,} "
                              f"MB and the drive has {free // 1_000_000:,} MB free.")
    partial = target + ".partial"
    total, done = total_size(entry), 0
    whole = hashlib.sha256()
    unpack = zlib.decompressobj(16 + zlib.MAX_WBITS) if entry.get("compression") == "gzip" else None
    try:
        with open(partial, "wb") as out:
            for part in entry["parts"]:
                h, size = hashlib.sha256(), 0
                with catalogue.open(catalogue.url_for(part["name"])) as r:
                    while True:
                        if stop is not None and stop():
                            raise DirectionsError("The download was stopped.")
                        block = r.read(1 << 20)
                        if not block:
                            break
                        h.update(block)
                        size += len(block)
                        done += len(block)
                        data = unpack.decompress(block) if unpack is not None else block
                        whole.update(data)
                        out.write(data)
                        if progress is not None:
                            progress(done, total)
                if size != int(part["size"]) or h.hexdigest() != part["sha256"]:
                    raise DirectionsError(f"{part['name']} did not arrive whole (its size or checksum differs). "
                                          "Try again later.")
            if unpack is not None:
                data = unpack.flush()
                whole.update(data)
                out.write(data)
        if whole.hexdigest() != entry["sha256"]:
            raise DirectionsError("The downloaded pack does not match its published checksum. Try again later.")
    except DirectionsError:
        _remove(partial)
        raise
    except (OSError, zlib.error) as e:
        _remove(partial)
        raise DirectionsError(f"The pack could not be downloaded ({e}).") from None
    close_router_files(target)
    os.replace(partial, target)
    data = installed(folder)
    data[key_of(region, kind)] = {"sha256": entry["sha256"], "built": entry.get("built", ""),
                                  "file": local_name(region, kind)}
    _save_installed(folder, data)
    return target


def _remove(path):
    """Delete a file if it is there."""
    try:
        os.remove(path)
    except OSError:
        pass


def remove(region, kind, folder):
    """Delete a region's pack of a kind from folder. Returns True when it was there."""
    target = os.path.join(folder, local_name(region, kind))
    close_router_files(target)
    there = os.path.exists(target)
    _remove(target)
    data = installed(folder)
    if data.pop(key_of(region, kind), None) is not None:
        _save_installed(folder, data)
    return there


def updates_available(folder, catalogue):
    """[(region, kind)] of the installed packs that have a newer published version."""
    out = []
    published = catalogue.packs()
    for key, info in installed(folder).items():
        e = published.get(key)
        if e and e.get("sha256") != info.get("sha256"):
            out.append((e["region"], e["kind"]))
    return out


def regions_at(lat, lon):
    """The state-level region ids whose box holds a position, the smallest box first (directions packs are made for
    whole states, never for the sub-regions of the place packs)."""
    found = []
    for rid, r in regions_mod.REGIONS.items():
        if r.get("parent") or r.get("cc") != "US":
            continue
        w, s, e, n = r["bbox"]
        if s <= lat <= n and w <= lon <= e:
            found.append(((e - w) * (n - s), rid))
    return [rid for _, rid in sorted(found)]


def missing_message(region, kind, published=True, how=""):
    """The plain message for a pack that is not downloaded: what it is and how to get it. how: the program's own
    words for getting it (its window and check box); default: "Download it first"."""
    label = regions_mod.region_label(region)
    if not published:
        return (f"The {KIND_WORDS[kind]} pack for {label} is not published yet, so this cannot be answered offline "
                "for now.")
    return f"The {KIND_WORDS[kind]} pack for {label} is not downloaded. " + (how or "Download it first.")


# ------------------------------------------------------------------------------------------- words

def length_words(m, units="miles"):
    """A distance said simply: "about 400 feet", "about 0.6 miles", "about 120 metres", "about 2.5 km"."""
    if units == "km":
        if m < 1000:
            return f"about {max(5, int(round(m / 10) * 10))} metres"
        return f"about {m / 1000:.1f} km"
    miles = m / 1609.344
    if miles < 0.2:
        return f"about {max(10, int(round(m * 3.28084 / 10) * 10))} feet"
    return f"about {miles:.1f} miles" if miles < 10 else f"about {miles:.0f} miles"


def time_words(seconds):
    """"about 6 minutes", "about 1 hour 10 minutes"."""
    m = max(1, int(round(seconds / 60)))
    if m < 60:
        return f"about {m} minute{'s' if m != 1 else ''}"
    h, rest = divmod(m, 60)
    return f"about {h} hour{'s' if h != 1 else ''}" + (f" {rest} minute{'s' if rest != 1 else ''}" if rest else "")


def decode_polyline(text, precision=6):
    """[(lat, lon)] of an encoded polyline (Valhalla's shape, 6 decimals)."""
    out, index, lat, lon = [], 0, 0, 0
    factor = 10 ** precision
    while index < len(text):
        for which in (0, 1):
            shift = result = 0
            while True:
                b = ord(text[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else result >> 1
            if which == 0:
                lat += delta
            else:
                lon += delta
        out.append((lat / factor, lon / factor))
    return out


def straight_km(a, b):
    """The distance in km between two (lat, lon) positions."""
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0088 * math.asin(min(1.0, math.sqrt(h)))


ARRIVE_TYPES = {4: "", 5: "on your right", 6: "on your left"}       # Valhalla's destination maneuvers
START_TYPES = {1, 2, 3}


def maneuver_text(m, mode, units, to_name=""):
    """One step in plain words from a Valhalla maneuver: its own instruction ("Turn left onto Main Street."), then
    how far to go on it ("Go about 400 feet.") for every step but the last."""
    kind = m.get("type")
    text = (m.get("instruction") or "").strip()
    if kind in ARRIVE_TYPES:
        side = ARRIVE_TYPES[kind]
        where = to_name or "your destination"
        return f"You arrive at {where}{', ' + side if side else ''}."
    if mode == "walk":
        text = text.replace("Drive ", "Walk ")
    length = float(m.get("length") or 0) * 1000                      # km (the request asks for km)
    if length > 0:
        verb = "Walk" if mode == "walk" else "Drive"
        if kind in START_TYPES:
            text = text.rstrip(".") + f" for {length_words(length, units)}."
        else:
            text += f" {verb} {length_words(length, units)}."
    return text


# ------------------------------------------------------------------------------------------- the router

_actors = {}
_actors_lock = threading.Lock()


def close_router_files(path):
    """Forget the routing engine opened on a pack file (before it is replaced or deleted)."""
    with _actors_lock:
        _actors.pop(os.path.abspath(path), None)


def engine_available():
    """True when the routing engine (pyvalhalla) can be loaded."""
    try:
        import valhalla  # noqa: F401
        return True
    except Exception:           # noqa: BLE001 - not installed, or its libraries missing
        return False


def _actor(path):
    """The Valhalla engine opened on one routing pack (a .tar of tiles), kept for the next question."""
    path = os.path.abspath(path)
    with _actors_lock:
        if path in _actors:
            return _actors[path]
    try:
        import valhalla
    except Exception as e:      # noqa: BLE001 - no engine
        raise DirectionsError(f"The routing engine is not installed in this program ({e}).") from None
    config = valhalla.get_config(tile_extract=path, tile_dir=os.path.dirname(path), verbose=False)
    config["mjolnir"]["tile_dir"] = ""          # read only the pack's tiles, never a folder of loose tiles
    actor = valhalla.Actor(config)
    with _actors_lock:
        _actors[path] = actor
    return actor


class Router:
    """Directions over the routing packs in a folder. actor(path) -> an object with route(dict) -> dict (the tests
    give a stand-in; default: Valhalla)."""

    def __init__(self, folder, actor=None, catalogue=None, how=""):
        """folder: where the packs are; catalogue: for saying whether a missing pack is published; how: the
        program's words for getting a missing pack (missing_message)."""
        self.folder, self.make_actor, self.catalogue, self.how = folder, actor or _actor, catalogue, how
        self.lock = threading.Lock()

    def pack_for(self, a, b):
        """(region id, path) of the routing pack covering both positions; NeedsPack when none is downloaded."""
        regions_a, regions_b = regions_at(*a), regions_at(*b)
        common = [r for r in regions_a if r in regions_b]
        for rid in common:
            if has_pack(self.folder, rid, "routing"):
                return rid, os.path.join(self.folder, local_name(rid, "routing"))
        if not common:
            ra = regions_a[0] if regions_a else ""
            rb = regions_b[0] if regions_b else ""
            if not ra or not rb:
                raise DirectionsError("Directions are only available in the United States for now.")
            raise DirectionsError(
                f"The start is in {regions_mod.region_label(ra)} and the destination in "
                f"{regions_mod.region_label(rb)}. Directions work within one state at a time: ask for the way to a "
                "place at the state line, then from there.")
        region = common[0]
        raise NeedsPack(missing_message(region, "routing", self._published(region), self.how), region, "routing")

    def _published(self, region):
        """True when the region's routing pack is in the published list (True when the list cannot be read)."""
        if self.catalogue is None:
            return True
        try:
            return self.catalogue.entry(region, "routing") is not None
        except DirectionsError:
            return True

    def route(self, start, goal, mode="walk", units="miles", to_name="", from_name="", nav=None, avoid_steps=False):
        """Directions from start to goal ((lat, lon) each): {"steps": [text], "phrase": all of it, "metres",
        "seconds", "region", "mode", "crossings": [text]}. mode "walk" or "drive"; units "miles" or "km"; nav: a
        navigate.Navigator for the crossings on a walk (None: none said). Raises DirectionsError / NeedsPack."""
        if mode not in MODES:
            raise DirectionsError("Directions are for walking or driving.")
        km = straight_km(start, goal)
        if mode == "walk" and km > WALK_MAX_KM:
            raise DirectionsError(f"That is {length_words(km * 1000, units)} in a straight line, too far to walk. "
                                  "Ask for driving directions.")
        if km > DRIVE_MAX_KM:
            raise DirectionsError("That is too far for directions.")
        try:
            region, path = self.pack_for(start, goal)
        except NeedsPack:
            # No routing pack: a short walk can still be found over the navigation part (placepacks.route, our
            # own search), when that part is downloaded for the place.
            found = self.navigation_route(start, goal, mode, units, to_name, from_name, nav, avoid_steps, km)
            if found:
                return found
            raise
        if self.make_actor is _actor and not engine_available():
            found = self.navigation_route(start, goal, mode, units, to_name, from_name, nav, avoid_steps, km)
            if found:
                return found
            raise DirectionsError("The routing engine (Valhalla) is missing from this program, so directions "
                                  "cannot be worked out. Reinstalling the program puts it back.")
        actor = self.make_actor(path)
        request = {"locations": [{"lat": start[0], "lon": start[1]}, {"lat": goal[0], "lon": goal[1]}],
                   "costing": MODES[mode], "units": "kilometers",
                   "directions_options": {"units": "kilometers", "language": "en-US"}}
        if mode == "walk" and avoid_steps:
            request["costing_options"] = {"pedestrian": {"step_penalty": 600, "max_hiking_difficulty": 1}}
        try:
            with self.lock:
                answer = actor.route(request)
        except Exception as e:      # noqa: BLE001 - Valhalla says why ("No path could be found for input")
            message = str(e)
            if "No suitable edges" in message or "171" in message:
                raise DirectionsError("No street or path was found near the start or the destination in the "
                                      f"{regions_mod.region_label(region)} pack.") from None
            raise DirectionsError(f"No {'walking' if mode == 'walk' else 'driving'} route was found "
                                  f"({message[:120]}).") from None
        if isinstance(answer, str):
            answer = json.loads(answer)
        trip = answer.get("trip") or {}
        legs = trip.get("legs") or []
        if not legs:
            raise DirectionsError("No route was found.")
        summary = trip.get("summary") or {}
        metres_total = float(summary.get("length") or 0) * 1000
        seconds = float(summary.get("time") or 0)
        shape = decode_polyline(legs[0].get("shape", ""))
        steps, crossings = [], []
        said = set()
        for m in legs[0].get("maneuvers") or []:
            text = maneuver_text(m, mode, units, to_name)
            if mode == "walk" and nav is not None:
                notes = self.crossing_notes(nav, shape, m.get("begin_shape_index", 0), m.get("end_shape_index", 0),
                                            units, said, own=m.get("street_names") or ())
                if notes:
                    text += " " + " ".join(notes)
                    crossings += notes
            steps.append(text)
        verb = "Walking" if mode == "walk" else "Driving"
        head = (f"{verb} directions{' from ' + from_name if from_name else ''}{' to ' + to_name if to_name else ''}: "
                f"{length_words(metres_total, units)}, {time_words(seconds)}"
                f"{' at a walking pace' if mode == 'walk' else ' without traffic'}.")
        numbered = [f"{i}. {s}" for i, s in enumerate(steps, 1)]
        tail = ATTRIBUTION
        if mode == "walk":
            tail = ("The map may not show every sidewalk or crossing: check each crossing yourself. " + tail)
        return {"steps": steps, "phrase": " ".join([head] + numbered + [tail]), "metres": metres_total,
                "seconds": seconds, "region": region, "mode": mode, "crossings": crossings, "shape": shape}

    @staticmethod
    def navigation_route(start, goal, mode, units, to_name, from_name, nav, avoid_steps, km):
        """Directions from the navigation part alone (placepacks.route's search), for a walk or drive of up to 5 km
        when no routing pack or engine is there; None when that cannot answer."""
        if nav is None or km > 5:
            return None
        try:
            from placepacks import route
            found = route.directions(nav, start, goal, mode=mode, to_name=to_name, units=units,
                                     avoid_steps=avoid_steps)
        except Exception:           # noqa: BLE001 - no navigation part there
            return None
        if not found:
            return None
        verb = "Walking" if mode == "walk" else "Driving"
        head = (f"{verb} directions{' from ' + from_name if from_name else ''}{' to ' + to_name if to_name else ''}: "
                f"{length_words(found['distance_m'], units)}, {time_words(found['seconds'])}.")
        numbered = [f"{i}. {s}" for i, s in enumerate(found["steps"], 1)]
        tail = "From the navigation part's street network; check each crossing and sidewalk as you go. " \
               "© OpenStreetMap contributors."
        return {"steps": found["steps"], "phrase": " ".join([head] + numbered + [tail]),
                "metres": found["distance_m"], "seconds": found["seconds"], "region": "", "mode": mode,
                "crossings": [], "shape": []}

    @staticmethod
    def crossing_notes(nav, shape, first, last, units, said, within=10, own=()):
        """What the navigation part says about the crossings on one step's part of the route (shape points first
        to last): each crossing once in the whole route ("said" holds the ones said before). own: the names of the
        street the step walks along (the crossing is said as crossing the other street)."""
        notes = []
        for lat, lon in shape[first:last + 1]:
            try:
                found = nav.features_near(lat, lon, within, {"crossing"})
            except Exception:       # noqa: BLE001 - no navigation part there
                return notes
            for f in found:
                key = f.get("key") or (round(f["lat"], 5), round(f["lon"], 5))
                if key in said:
                    continue
                said.add(key)
                try:
                    c = nav.crossing_here(f["lat"], f["lon"], within=5,
                                          units="miles" if units == "miles" else "metres")
                except Exception:   # noqa: BLE001 - a damaged pack
                    c = None
                if c and c.get("phrase"):
                    from placepacks import navigate
                    other = [x for x in f.get("streets") or [] if x not in own and
                             x not in ("footway", "path", "crossing", "sidewalk")]
                    if other:
                        c = dict(c, street=navigate.join_names(other))
                    notes.append(_crossing_sentence(c))
            if len(said) > 40:
                break
        return notes


def _crossing_sentence(c):
    """The navigation part's sentence about a crossing, without its distance from a position (the walker is on it):
    "Crossing Main Street: a crossing with traffic signals, an accessible pedestrian signal that sounds, tactile
    paving."."""
    from placepacks import navigate
    facts = [navigate.CROSSING_WORDS.get(c.get("type") or "", "a crossing")]
    if c.get("sound"):
        facts.append("an audible pedestrian signal")
    if c.get("vibration"):
        facts.append("a vibrating push button")
    elif c.get("button"):
        facts.append("a push button")
    if c.get("tactile_paving") is not None:
        facts.append("tactile paving" if c["tactile_paving"] else "no tactile paving")
    kerb = c.get("kerb") or (c.get("kerbs") or [None])[0]
    if kerb:
        facts.append(f"{kerb} curbs")
    if c.get("island"):
        facts.append("a traffic island in the middle")
    street = c.get("street") or ""
    text = f"Crossing{' ' + street if street else ''}: {navigate.join_names(facts)}."
    extra = navigate.listed_phrase(c.get("listed_signal"), c.get("curb_ramps") or [])
    return text + (" " + extra if extra else "")
