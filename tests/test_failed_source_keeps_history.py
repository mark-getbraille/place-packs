"""A source that could not be downloaded this month keeps its places and their history as they were (the December
2026 build marked every OpenStreetMap place of Colorado and Hawaii as "ended last month" when Geofabrik did not
answer, and every national source of the regions whose national files did not arrive). A fetch failure must never
mean "everything closed": the source's rows that were current stay current, rows that had already ended keep their
own end, the status says "not refreshed this month", and the next month continues the same rows. The same for a
sub-region taken from the release when its parent is put together. Every place here is made up."""

import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from placepacks import build, combine, fetch  # noqa: E402
from placepacks.lookup import Finder, PackReader  # noqa: E402
from placepacks.writer import PackWriter  # noqa: E402

VT = "us-vermont"
SPOT = (44.0006, -71.9981)
META = {"region_id": VT, "state": "Vermont", "country": "United States", "part": "core"}
DOWN = "<urlopen error [Errno 101] Network is unreachable>"


def november(path):
    """The pack published before: two OpenStreetMap places current in November 2026, one that closed in August,
    and one current place of another source."""
    w = PackWriter(str(path), 202611)
    w.add_point("n1", "osm", "Made-up Diner", "business", "t", SPOT[0], SPOT[1], first=201901)
    w.add_point("n2", "osm", "Invented Hardware", "business", "t", SPOT[0] + 4e-4, SPOT[1], first=202001)
    w.add_point("n3", "osm", "Pretend Video Rental", "business", "t", SPOT[0] + 8e-4, SPOT[1], first=200501,
                last=202608)
    w.add_point("w1", "wikidata", "Fictional Monument", "landmark", "t", SPOT[0] + 1.2e-3, SPOT[1], first=201001)
    w.add_address("nad", "12 Made-up Street", "Made-up Street", "Pretendville", SPOT[0], SPOT[1] + 2e-4)
    w.finish(dict(META))
    return str(path)


def rows(path):
    """{name: (first, last)} of a pack's points."""
    con = sqlite3.connect(path)
    got = {n: (f, la) for n, f, la in con.execute("SELECT name, first, last FROM points")}
    con.close()
    return got


def status_of(path):
    """The source status a pack carries in its meta."""
    return json.loads(PackReader(path).meta["source_status"])


def test_a_failed_download_keeps_every_place_current(tmp_path):
    old = november(tmp_path / "nov.osmpack")
    out = str(tmp_path / "dec.osmpack")
    fetched = {"osm": {"ok": False, "status": "failed", "reason": DOWN, "error": DOWN, "version": ""}}
    build.build(VT, "core", fetched, out, previous=[old], month=202612, only={"osm"})
    got = rows(out)
    # Current in November, still current in December: never "ended last month".
    assert got["Made-up Diner"] == (201901, 202612)
    assert got["Invented Hardware"] == (202001, 202612)
    # A place that had already closed keeps its own end.
    assert got["Pretend Video Rental"] == (200501, 202608)
    st = status_of(out)["osm"]
    assert st["status"] == "not refreshed"
    assert st["reason"] == f"OpenStreetMap: not refreshed this month (could not download: {DOWN})"
    # A lookup today still names the diner, and the nearest-business search still lists it.
    reader = PackReader(out)
    assert Finder(packs=[reader], water=False).lookup(*SPOT).name.startswith("Made-up Diner")
    assert all(r["last"] >= reader.latest for r in reader.points_near(*SPOT, 60)
               if r["name"] != "Pretend Video Rental")


def test_the_next_month_continues_the_same_rows(tmp_path):
    """OpenStreetMap answers again in January: the diner continues its 2019 row (no gap, no second row); a place
    really gone by then closes at December, the last month its row counted."""
    old = november(tmp_path / "nov.osmpack")
    dec = str(tmp_path / "dec.osmpack")
    build.build(VT, "core", {"osm": {"ok": False, "status": "failed", "reason": DOWN}}, dec, previous=[old],
                month=202612, only={"osm"})
    w = PackWriter(str(tmp_path / "jan.osmpack"), 202701)
    w.add_point("n1", "osm", "Made-up Diner", "business", "t", SPOT[0], SPOT[1])
    w.finish(dict(META), previous=dec)
    got = sqlite3.connect(str(tmp_path / "jan.osmpack")).execute(
        "SELECT name, first, last FROM points ORDER BY name, first").fetchall()
    assert ("Made-up Diner", 201901, 202701) in got
    assert [r for r in got if r[0] == "Made-up Diner"] == [("Made-up Diner", 201901, 202701)]
    assert ("Invented Hardware", 202001, 202612) in got


def test_a_source_skipped_as_unreachable_is_kept_the_same_way(tmp_path):
    old = november(tmp_path / "nov.osmpack")
    out = str(tmp_path / "dec.osmpack")
    why = "not checked: its server (download.geofabrik.de) did not answer earlier in this run"
    build.build(VT, "core", {"osm": {"ok": False, "status": "skipped", "reason": why}}, out, previous=[old],
                month=202612, only={"osm"})
    assert rows(out)["Made-up Diner"] == (201901, 202612)
    assert status_of(out)["osm"]["reason"] == f"OpenStreetMap: not refreshed this month (skipped: {why})"


def test_a_source_that_was_read_still_closes_what_it_no_longer_lists(tmp_path):
    """Only a source NOT refreshed is carried: a source read this month without a place closes it, as before."""
    old = november(tmp_path / "nov.osmpack")
    w = PackWriter(str(tmp_path / "dec.osmpack"), 202612)
    w.add_point("n1", "osm", "Made-up Diner", "business", "t", SPOT[0], SPOT[1])
    w.finish(dict(META), previous=old, carry={"wikidata"})
    got = rows(str(tmp_path / "dec.osmpack"))
    assert got["Made-up Diner"] == (201901, 202612)
    assert got["Invented Hardware"] == (202001, 202611)            # osm was read: the hardware store closed
    assert got["Fictional Monument"] == (201001, 202612)          # wikidata was not refreshed: still current
    assert w.carried == {"wikidata": 1}


def test_other_sources_and_addresses_are_carried_too(tmp_path):
    """Every source, not only OpenStreetMap: the address points of a national file that did not arrive stay too."""
    old = november(tmp_path / "nov.osmpack")
    w = PackWriter(str(tmp_path / "dec.osmpack"), 202612)
    w.finish(dict(META), previous=old, carry={"nad", "osm", "wikidata"})
    reader = PackReader(str(tmp_path / "dec.osmpack"))
    con = sqlite3.connect(str(tmp_path / "dec.osmpack"))
    from placepacks import fmt
    lasts = [r[5] for (data,) in con.execute("SELECT data FROM address_cells") for r in fmt.decode_addresses(data)]
    assert lasts == [202612]
    assert w.carried == {"osm": 2, "wikidata": 1, "nad": 1}
    assert reader.latest == 202612


def test_without_an_older_pack_the_status_stays_failed(tmp_path):
    out = str(tmp_path / "first.osmpack")
    build.build(VT, "core", {"osm": {"ok": False, "status": "failed", "reason": DOWN}}, out, month=202612,
                only={"osm"})
    assert status_of(out)["osm"]["status"] == "failed"


def test_the_status_line_and_status_page_say_not_refreshed(tmp_path):
    from placepacks.status import status
    st = build.not_refreshed("OpenStreetMap", {"status": "failed", "reason": DOWN})
    assert fetch.status_line("osm", st) == f"osm: not refreshed (OpenStreetMap: not refreshed this month " \
                                           f"(could not download: {DOWN}))"
    page = status({"packs": {"us-colorado": {"size": 1, "status": {"osm": st}}}})
    assert "| us-colorado | osm | not refreshed | OpenStreetMap: not refreshed this month (could not download:" in page


def test_a_sub_region_from_the_release_stays_current_in_its_parents_pack(tmp_path):
    """Texas put together from a child built now (December) and a child taken from the release (November): the
    older child's current places are current in the parent's pack, not ended in November."""
    old_child = november(tmp_path / "old-child.osmpack")
    w = PackWriter(str(tmp_path / "new-child.osmpack"), 202612)
    w.add_point("n9", "osm", "Invented Bakery", "business", "t", SPOT[0] + 2e-3, SPOT[1], first=202612)
    w.finish(dict(META))
    out = str(tmp_path / "parent.osmpack")
    combine.combine("us-texas", "core", [str(tmp_path / "new-child.osmpack"), old_child], out)
    got = rows(out)
    assert got["Made-up Diner"] == (201901, 202612)
    assert got["Pretend Video Rental"] == (200501, 202608)
    assert got["Invented Bakery"] == (202612, 202612)


# ------------------------------------------------------------------------------------------- the run guard
# tools/guard_run.py keeps a run started before this fix from publishing its damaged packs.

def guard():
    """tools/guard_run.py as a module."""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import guard_run
    return guard_run


def test_the_guard_finds_the_damaged_builds():
    g = guard()
    fine = ("2026-12-02T17:00:19.4Z osm: ok (\"89b96cf-6619bd95de5e1\") [163 s]\n"
            "2026-12-02T17:00:20.1Z nad: ok (\"v1\", 12 rows)\n"
            "2026-12-02T17:00:20.2Z va-benefits-offices: failed (HTTP Error 401: Unauthorized)\n")
    assert g.judge(fine) == []
    osm = fine.replace('osm: ok ("89b96cf-6619bd95de5e1")', f"osm: failed ({DOWN})")
    assert g.judge(osm) == [f"OpenStreetMap was not downloaded ({DOWN})"]
    national = fine + "".join(f"2026-12-02T17:00:2{i}.0Z src-{i}: failed (the national file was not downloaded by "
                              f"the prepare job)\n" for i in range(3))
    assert g.judge(national)[0].startswith("its national files did not arrive (3 sources")
    assert g.region_of("build (us-colorado, north-america/us/colorado, us-colorado)") == "us-colorado"
    assert g.region_of("publish") == ""


def test_the_guard_knows_when_the_publish_has_taken_the_packs():
    g = guard()
    assert g.publish_state([{"name": "build (us-x, a, b)", "status": "completed"}]) == (None, False)
    queued = {"name": "publish", "status": "queued", "steps": []}
    assert g.publish_state([queued])[1] is False
    early = {"name": "publish", "status": "in_progress", "steps": [
        {"name": "Set up job", "status": "completed"},
        {"name": "Run actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093", "status": "queued"}]}
    assert g.publish_state([early])[1] is False
    early["steps"][1]["status"] = "in_progress"
    assert g.publish_state([early])[1] is True


def test_the_guard_workflow():
    import re
    import yaml
    doc = yaml.safe_load(open(os.path.join(ROOT, ".github", "workflows", "guard-run.yml"), encoding="utf-8"))
    on = doc.get("on", doc.get(True))
    assert set(on) == {"workflow_dispatch"} and doc["permissions"] == {"contents": "read"}
    for job in doc["jobs"].values():
        assert job["permissions"] == {"contents": "read", "actions": "write"} and job["timeout-minutes"] <= 360
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"actions/[\w/-]+@[0-9a-f]{40}", step["uses"])
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False
            assert "${{ inputs" not in step.get("run", "")
