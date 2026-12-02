"""Directions and address search packs (placepacks/directions.py, addressbook.py, directions_build.py and
.github/workflows/directions-packs.yml): address books built from made-up NAD and OpenStreetMap rows (duplicates
merged, places linked by key), searching them, packaging and downloading packs in parts, and turn-by-turn walking
and driving directions with Valhalla over a made-up street grid (tests/directions_samples.py). Nothing is
downloaded."""

import csv
import gzip
import io
import json
import os
import sys
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import directions_samples as ds  # noqa: E402
from placepacks import addressbook as ab  # noqa: E402
from placepacks import build, directions, directions_build  # noqa: E402
from placepacks.lookup import PackReader  # noqa: E402
from placepacks.navigate import Navigator  # noqa: E402

RI = "us-rhode-island"
osmium = pytest.importorskip("osmium")


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    """The made-up extract, NAD slice, core place pack and address book (built once for the module)."""
    d = tmp_path_factory.mktemp("directions")
    pbf = ds.write_pbf(str(d / "ri.osm.pbf"))
    ds.write_nad(str(d / "nad"))
    packs = d / "packs"
    packs.mkdir()
    build.build(RI, "core", {"osm": {"ok": True, "path": pbf, "version": "test"}}, str(packs / f"{RI}.osmpack"),
                removal_list=[])
    path, counts = directions_build.build_book(RI, str(d / "out"), pbf=pbf, nad=str(d / "nad"), packs=str(packs),
                                               built="20261202")
    return {"dir": d, "pbf": pbf, "packs": str(packs), "book": path, "counts": counts}


# ------------------------------------------------------------------------------------------- normalising

def test_street_names_and_units_are_compared_in_one_form():
    assert ab.norm_street("N Main St.") == "north main street"
    assert ab.norm_street("North Main Street") == "north main street"
    assert ab.norm_street("First Ave") == "1st avenue"
    assert ab.norm_street("St Paul St") == ab.norm_street("Saint Paul Street") == "st paul street"
    assert ab.norm_unit("Apt 4") == ab.norm_unit("Unit #4") == ab.norm_unit("4") == "4"
    assert ab.norm_number("012") == "12" and ab.norm_number("12 A") == ab.norm_number("12-a") == "12a"
    assert ab.zip5("02903-1234") == "02903"


def test_a_typed_address_is_split_into_its_parts():
    p = ab.parse("123 N Main St Apt 4, Springfield, RI 02903")
    assert (p["number"], p["street"], p["unit"], p["city"], p["state"], p["zip"]) == \
        ("123", "north main street", "4", "springfield", "RI", "02903")
    p = ab.parse("10 Oak Street, Unit 2, Madeup City, Rhode Island")
    assert (p["number"], p["street"], p["unit"], p["city"], p["state"]) == \
        ("10", "oak street", "2", "madeup city", "RI")


# ------------------------------------------------------------------------------------------- address books

def test_duplicates_between_and_within_sources_are_merged_and_the_agreeing_sources_named(made):
    c = made["counts"]
    # 10 Main Street numbers in both sources (+ the pharmacy's own 110 and the shops' 200s), the NAD's 108 twice
    assert c["source_rows"] == {"nad": 14, "osm": 14}
    assert c["merged"]["nad+osm"] == 12 and c["merged"]["same source"] == 2
    assert c["in_both_sources"] == 10
    books = ab.open_books(os.path.dirname(made["book"]))
    found = ab.search("110 Main Street", books)
    assert len(found) == 1 and found[0].sources == ["nad", "osm"]
    assert found[0].label() == "110 Main St, Madeup City, RI 02903"     # the NAD's capitals made readable
    assert found[0].agreed() == "listed by the National Address Database and OpenStreetMap"
    # nothing but addresses and positions: no names, phones or hours in the book
    import sqlite3
    con = sqlite3.connect(made["book"])
    columns = [r[1] for r in con.execute("PRAGMA table_info(addresses)")]
    assert columns == ["id", "number", "street", "unit", "city", "zip", "lat", "lon", "acell", "sources"]
    assert [r[1] for r in con.execute("PRAGMA table_info(place_links)")] == ["address", "place", "how"]
    meta = dict(con.execute("SELECT key, value FROM meta"))
    assert json.loads(meta["merged"])["rows_out"] == c["addresses"] == 14
    con.close()


def test_searching_finds_units_short_forms_and_only_the_nad_addresses(made):
    books = ab.open_books(os.path.dirname(made["book"]))
    unit = ab.search("104 main st apt 2, Madeup City, RI 02903", books)
    assert unit[0].label() == "104 Main St, Apt 2, Madeup City, RI 02903"
    assert ab.search("102 N Main", books)[0].street_line() == "102 Main St"
    oak = ab.search("300 Oak Street", books)[0]
    assert oak.sources == ["nad"] and oak.city == "Madeup City"
    assert ab.search("999 Nowhere Road", books) == []
    assert ab.search("110 Main Street, Vermont", books) == []           # another state's address
    near = ab.nearest(oak.lat + 0.00005, oak.lon, books)
    assert near.id == oak.id and near.d < 10


def test_places_are_linked_by_key_by_their_own_address_or_as_likely(made):
    books = ab.open_books(os.path.dirname(made["book"]))
    packs = [PackReader(os.path.join(made["packs"], f"{RI}.osmpack"))]
    pharmacy = ab.search("110 Main St", books)[0]
    assert pharmacy.places == [("n900", "address")]
    names = ab.place_names(pharmacy, packs)
    assert [n["name"] for n in names] == ["Made-up Pharmacy"]
    assert ab.names_phrase(pharmacy, names) == "110 Main St is Made-up Pharmacy."
    # several places at one address: the plaza and its two shops, all listed
    plaza = ab.search("200 Main Street", books)[0]
    assert sorted(k for k, _ in plaza.places) == ["n902", "n903", "w950"]
    phrase = ab.names_phrase(plaza, ab.place_names(plaza, packs))
    assert phrase.startswith("At 200 Main Street are ")  # OpenStreetMap's spelling (no NAD row)
    assert "Made-up Shoes" in phrase and "Made-up Books" in phrase
    # the bakery has no address tags: the nearest address on its way, said as likely
    found = ab.address_of_place("n901", books)
    assert found and found[1] == "likely"
    likely = ab.names_phrase(found[0], ab.place_names(found[0], packs))
    assert "probably Made-up Bakery" in likely
    # "the pharmacy on Main Street" -> its address
    hits = ab.find_place_address("Made-up Pharmacy on Main Street", packs, books)
    assert hits[0]["address"].street_line() == "110 Main St" and hits[0]["how"] == "address"
    assert ab.find_place_address("Made-up Pharmacy on Oak Street", packs, books) == []
    for p in packs:
        p.close()


def test_the_nad_is_split_per_state_with_the_address_columns_only(tmp_path):
    header = ["AddNo_Full", "StNam_Full", "Unit", "SubAddress", "Post_City", "Inc_Muni", "State", "Zip_Code",
              "Latitude", "Longitude", "LandmkName"]
    text = io.StringIO()
    w = csv.writer(text)
    w.writerow(header)
    w.writerow(["12", "Made-up Rd", "", "Ste 3", "", "Madeup Town", "VT", "05001", "44.1", "-72.5", "A Name"])
    w.writerow(["7", "Pretend Ln", "Apt 1", "", "Madeup City", "", "RI", "02903", "41.8", "-71.4", ""])
    w.writerow(["9", "Elsewhere St", "", "", "Nowhere", "", "ZZ", "00000", "1", "1", ""])
    z = tmp_path / "NAD_test_TXT.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("TXT/NAD_test.txt", text.getvalue())
    counts = directions_build.nad_split(str(z), str(tmp_path / "split"))
    assert counts == {"us-vermont": 1, RI: 1}
    with gzip.open(tmp_path / "split" / "us-vermont" / "nad.csv.gz", "rt", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows == [["number", "street", "unit", "city", "zip", "lat", "lon"],
                    ["12", "Made-up Rd", "Ste 3", "Madeup Town", "05001", "44.1", "-72.5"]]   # no landmark name


# ------------------------------------------------------------------------------------------- publishing

class LocalRelease:
    """A made-up release: opener(url) reads the file of that name from a folder (counts the requests)."""

    def __init__(self, folder):
        """folder: where the published files are."""
        self.folder, self.asked = folder, []

    def __call__(self, url, timeout=60):
        """The file named at the end of url."""
        name = url.rsplit("/", 1)[1]
        self.asked.append(name)
        path = os.path.join(self.folder, name)
        if not os.path.exists(path):
            raise OSError(f"404 {name}")
        return open(path, "rb")


def test_a_pack_is_published_in_parts_and_downloaded_whole_and_checked(tmp_path, made):
    dist = tmp_path / "dist"
    entry = directions_build.package(RI, "addresses", made["book"], str(dist), "20261202", limit=1000)
    assert len(entry["parts"]) >= 2 and entry["parts"][0]["name"] == f"{RI}-addresses-20261202.addrbook.gz"
    assert entry["parts"][1]["name"].endswith(".part2") and all(p["size"] <= 1000 for p in entry["parts"])
    doc = directions_build.make_list(str(dist), None, str(dist / "directions.json"), "20261202")
    assert doc["format"] == directions.LIST_FORMAT and list(doc["packs"]) == [f"{RI}-addresses"]
    keep = (dist / "keep.txt").read_text().split()
    assert keep == [p["name"] for p in entry["parts"]]
    folder = tmp_path / "mine"
    release = LocalRelease(str(dist))
    cat = directions.Catalogue(cache_path=str(folder / directions.LIST_NAME), opener=release)
    seen = []
    path = directions.download(RI, "addresses", str(folder), catalogue=cat, progress=lambda d, t: seen.append((d, t)))
    assert path == str(folder / f"{RI}.addrbook")
    assert open(path, "rb").read() == open(made["book"], "rb").read()
    assert seen[-1][0] == seen[-1][1] == directions.total_size(entry)
    assert directions.installed(str(folder))[f"{RI}-addresses"]["sha256"] == entry["sha256"]
    assert directions.has_pack(str(folder), RI, "addresses") and not directions.has_pack(str(folder), RI, "routing")
    assert directions.updates_available(str(folder), cat) == []
    # a damaged part: refused, and nothing is kept
    part = dist / entry["parts"][1]["name"]
    part.write_bytes(part.read_bytes()[:-1] + b"x")
    with pytest.raises(directions.DirectionsError, match="did not arrive whole"):
        directions.download(RI, "addresses", str(tmp_path / "other"), catalogue=cat)
    assert not os.path.exists(tmp_path / "other" / f"{RI}.addrbook")
    assert not os.path.exists(tmp_path / "other" / f"{RI}.addrbook.partial")
    with pytest.raises(directions.DirectionsError, match="No walking and driving directions pack is published"):
        directions.download(RI, "routing", str(folder), catalogue=cat)
    assert directions.remove(RI, "addresses", str(folder)) and not directions.installed(str(folder))


def test_the_list_keeps_the_states_not_rebuilt(tmp_path, made):
    old = tmp_path / "old"
    directions_build.package("us-vermont", "addresses", made["book"], str(old), "20261101")
    directions_build.make_list(str(old), None, str(old / "directions.json"), "20261101")
    new = tmp_path / "new"
    directions_build.package(RI, "addresses", made["book"], str(new), "20261202")
    doc = directions_build.make_list(str(new), str(old / "directions.json"), str(new / "directions.json"), "20261202")
    assert sorted(doc["packs"]) == [f"{RI}-addresses", "us-vermont-addresses"]
    assert doc["packs"]["us-vermont-addresses"]["built"] == "20261101"
    keep = (new / "keep.txt").read_text().split()
    assert "us-vermont-addresses-20261101.addrbook.gz" in keep and f"{RI}-addresses-20261202.addrbook.gz" in keep


def test_the_missing_pack_message_says_how_to_get_it():
    text = directions.missing_message(RI, "routing")
    assert text == ("The walking and driving directions pack for Rhode Island, United States is not downloaded. "
                    "Download it first.")
    assert directions.missing_message(RI, "addresses", how="Use the Places window.").endswith("Use the Places window.")
    assert "not published yet" in directions.missing_message(RI, "routing", published=False)
    assert directions.regions_at(41.82, -71.42)[0] == RI        # the smallest state box first


def test_words_for_lengths_and_times():
    assert directions.length_words(120, "miles") == "about 390 feet"
    assert directions.length_words(1609.344 * 2.34, "miles") == "about 2.3 miles"
    assert directions.length_words(450, "km") == "about 450 metres"
    assert directions.length_words(2500, "km") == "about 2.5 km"
    assert directions.time_words(30) == "about 1 minute" and directions.time_words(4200) == "about 1 hour 10 minutes"
    assert directions.decode_polyline("_izlhA~rlgdF_{geC~ywl@") == [(38.5, -120.2), (40.7, -120.95)]


# ------------------------------------------------------------------------------------------- routing

class StandInActor:
    """A routing engine stand-in: answers with a fixed trip (two steps), recording the request."""

    def __init__(self):
        """Nothing asked yet."""
        self.requests = []

    def route(self, request):
        """A made-up Valhalla answer."""
        self.requests.append(request)
        return {"trip": {"summary": {"length": 0.5, "time": 400},
                         "legs": [{"shape": "", "maneuvers": [
                             {"type": 2, "instruction": "Walk east on Made-up Avenue.", "length": 0.5,
                              "begin_shape_index": 0, "end_shape_index": 0},
                             {"type": 6, "instruction": "Your destination is on the left.", "length": 0}]}]}}


def test_the_router_asks_the_engine_and_says_each_step(tmp_path):
    (tmp_path / f"{RI}-routing.tar").write_bytes(b"made-up")
    actor = StandInActor()
    router = directions.Router(str(tmp_path), actor=lambda path: actor)
    d = router.route(ds.corner(0, 0), ds.corner(0, 3), mode="walk", to_name="Made-up Pharmacy")
    assert actor.requests[0]["costing"] == "pedestrian" and actor.requests[0]["units"] == "kilometers"
    assert d["steps"] == ["Walk east on Made-up Avenue for about 0.3 miles.",
                          "You arrive at Made-up Pharmacy, on your left."]
    assert d["phrase"].startswith("Walking directions to Made-up Pharmacy: about 0.3 miles, about 7 minutes")
    assert "check each crossing yourself" in d["phrase"] and "© OpenStreetMap contributors" in d["phrase"]
    router.route(ds.corner(0, 0), ds.corner(0, 3), mode="drive")
    assert actor.requests[-1]["costing"] == "auto"
    with pytest.raises(directions.DirectionsError, match="too far to walk"):
        router.route((41.82, -71.42), (41.5, -70.0), mode="walk")


def test_a_missing_pack_or_another_state_is_said_plainly(tmp_path):
    router = directions.Router(str(tmp_path), actor=lambda path: StandInActor())
    with pytest.raises(directions.NeedsPack) as e:
        router.route(ds.corner(0, 0), ds.corner(0, 3))
    assert e.value.region == RI and "not downloaded" in str(e.value)
    with pytest.raises(directions.DirectionsError, match="Directions work within one state"):
        router.route((44.26, -72.58), (41.82, -71.42), mode="drive")        # Vermont to Rhode Island
    with pytest.raises(directions.DirectionsError, match="only available in the United States"):
        router.route((48.85, 2.35), (48.86, 2.36))



@pytest.fixture(scope="module")
def routing(made):
    """The made-up grid's routing pack (needs pyvalhalla) and navigation part."""
    pytest.importorskip("valhalla")
    out = str(made["dir"] / "routing")
    tar, counts = directions_build.build_routing(RI, made["pbf"], out)
    nav = str(made["dir"] / f"{RI}-navigation.osmpack")
    build.build(RI, "navigation", {"osm-navigation": {"ok": True, "path": made["pbf"], "version": "test"}}, nav,
                removal_list=[])
    return {"folder": out, "tar": tar, "counts": counts, "nav": nav}


def test_valhalla_walks_and_drives_over_the_made_up_grid(routing):
    assert os.path.basename(routing["tar"]) == f"{RI}-routing.tar" and routing["counts"]["tiles"] >= 1
    router = directions.Router(routing["folder"])
    walk = router.route(ds.corner(0, 0), ds.corner(4, 5), mode="walk", to_name="Made-up Pharmacy")
    assert walk["steps"][0].startswith("Walk east on Made-up Avenue for about")
    assert walk["steps"][-1] == "You arrive at Made-up Pharmacy."
    assert 900 < walk["metres"] < 1200 and walk["region"] == RI
    drive = router.route(ds.corner(0, 0), ds.corner(4, 5), mode="drive")
    assert drive["steps"][0].startswith("Drive east on") and "without traffic" in drive["phrase"]
    # Fourth Street is one-way northbound: a walk south may use it, a drive south may not
    south_walk = router.route(ds.corner(5, 3), ds.corner(1, 3), mode="walk")
    south_drive = router.route(ds.corner(5, 3), ds.corner(1, 3), mode="drive")
    assert south_walk["steps"][0].startswith("Walk south on Fourth Street")
    assert south_drive["metres"] > south_walk["metres"] + 100


def test_a_walk_says_the_crossings_the_navigation_part_knows(routing):
    nav = Navigator(packs=[PackReader(routing["nav"])])
    router = directions.Router(routing["folder"])
    d = router.route(ds.corner(2, 2), ds.corner(4, 2), mode="walk", nav=nav, to_name="Pine Street")
    assert d["crossings"] == ["Crossing Main Street: a crossing with traffic signals, an audible pedestrian signal, "
                              "a push button, tactile paving and lowered curbs."]
    assert d["crossings"][0] in d["phrase"]
    # without a routing pack, a short walk comes from the navigation part's own search
    os.rename(routing["tar"], routing["tar"] + ".away")
    try:
        d = directions.Router(routing["folder"]).route(ds.corner(2, 2), ds.corner(4, 2), mode="walk", nav=nav)
        assert "From the navigation part's street network" in d["phrase"] and "Cross Main Street" in d["phrase"]
    finally:
        os.rename(routing["tar"] + ".away", routing["tar"])


# ------------------------------------------------------------------------------------------- the workflow

def test_the_workflow_is_monthly_read_only_and_publishes_in_one_job():
    import yaml
    path = os.path.join(ROOT, ".github", "workflows", "directions-packs.yml")
    flow = yaml.safe_load(open(path, encoding="utf-8"))
    on = flow[True] if True in flow else flow["on"]
    assert on["schedule"][0]["cron"].split()[2] == "9"           # a week after the place packs (the 2nd)
    assert set(on["workflow_dispatch"]["inputs"]) == {"regions", "kinds"}
    assert flow["permissions"] == {"contents": "read"}
    jobs = flow["jobs"]
    assert "permissions" not in jobs["plan"] and "permissions" not in jobs["build"]
    assert jobs["publish"]["permissions"] == jobs["nad"]["permissions"] == {"contents": "write"}
    # Each state's extract once, shared through the release "osm-extracts" (placepacks/osm_store.py).
    assert jobs["extracts"]["permissions"] == {"contents": "write"} and "extracts" in jobs["build"]["needs"]
    assert jobs["build"]["strategy"]["max-parallel"] <= 4 and jobs["build"]["strategy"]["fail-fast"] is False
    text = open(path, encoding="utf-8").read()
    for job in jobs.values():
        for step in job["steps"]:
            assert "${{" not in step.get("run", ""), step.get("name")
            if "checkout" in step.get("uses", ""):
                assert step["with"]["persist-credentials"] is False
    pins = set()
    for other in ("build-packs.yml", "ci.yml"):
        pins |= {line.split("uses:")[1].split("#")[0].strip()
                 for line in open(os.path.join(ROOT, ".github", "workflows", other), encoding="utf-8")
                 if "uses:" in line}
    used = {line.split("uses:")[1].split("#")[0].strip() for line in text.splitlines() if "uses:" in line}
    assert used and used <= pins
    assert "build-packs" not in text.replace("build-packs.yml's releases", "").replace("(build-packs.yml, the 2nd)",
                                                                                        "")
    # every state, DC and Puerto Rico; never a sub-region
    plan = directions_build.plan()
    assert len(plan) == 52 and {"region": RI} in plan and {"region": "us-texas-west"} not in plan
    with pytest.raises(SystemExit):
        directions_build.plan("us-texas-west")
