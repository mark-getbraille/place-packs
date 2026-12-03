"""Checks on pack files given to a program (3 December 2026, a review of the Digital Accessibility Toolkit): a pack
whose own region is not a known region key (such as "../../outside") is refused by download.add_pack_file instead
of being written outside the pack folder; a file that is not a pack, or misses a table, is refused by PackReader
with ValueError and left closed; and packs in folders named with "#", "%" or "?" are opened as themselves
(fmt.file_uri / read_only_uri). Made-up data only; offline."""

import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from placepacks import download, fmt, lookup, regions  # noqa: E402
from placepacks.lookup import PackReader  # noqa: E402
from placepacks.writer import PackWriter  # noqa: E402

VT = "us-vermont"


def small_pack(path, region_id=VT, part="core", month=202611, previous=None, name="Maple Diner"):
    """A pack with one made-up point in Vermont; region_id is written into its meta as it is given."""
    w = PackWriter(str(path), month)
    w.add_point(f"n1-{month}", "osm", name, "food", "t", 44.26, -72.58)
    w.add_source(id="osm", name="OpenStreetMap", short="OpenStreetMap", part=part, licence="ODbL-1.0")
    r = regions.REGIONS.get(region_id) or {"name": "Test", "country": "Test"}
    w.finish({"region_id": region_id, "region_name": r["name"], "country": r["country"], "part": part},
             previous=previous)
    return str(path)


def test_a_pack_with_a_region_that_is_not_a_region_key_is_refused(tmp_path):
    """The pack's own region_id "../../outside" used to become the file name: the copy landed two folders above
    the pack folder. Now such a pack (or one with an unknown part) is refused and nothing is written anywhere."""
    folder = tmp_path / "a" / "b" / "packs"
    for region_id, part in (("../../outside", "core"), ("..\\..\\outside", "core"), ("not-a-region", "core"),
                            (VT, "../x")):
        src = small_pack(tmp_path / "given.osmpack", region_id, part)
        with pytest.raises(ValueError, match="not a place pack of a known region"):
            download.add_pack_file(src, str(folder))
        os.remove(src)
    assert not (tmp_path / "a" / "outside.osmpack").exists()
    assert not any(p.suffix == ".osmpack" for p in tmp_path.rglob("*"))
    # A pack of a known region is still added under its key's name.
    src = small_pack(tmp_path / "given.osmpack", VT)
    target = download.add_pack_file(src, str(folder))
    assert target == str(folder / "us-vermont.osmpack") and os.path.exists(target)
    extra = small_pack(tmp_path / "extra.osmpack", VT, "extra")
    assert download.add_pack_file(extra, str(folder)) == str(folder / "us-vermont-extra.osmpack")


def test_a_file_without_the_pack_tables_is_refused_and_closed(tmp_path, monkeypatch):
    """A SQLite file with a meta table that says it is a pack but no sources table used to raise
    sqlite3.OperationalError (which the Toolkit's window did not expect) and leave the file open (locked on
    Windows). Now it is ValueError and the connection is closed."""
    path = tmp_path / "broken.osmpack"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE meta (key TEXT, value TEXT)")
    con.executemany("INSERT INTO meta VALUES (?, ?)", [("format", fmt.PACK_FORMAT), ("version", str(fmt.PACK_VERSION))])
    con.commit()
    con.close()
    opened = []
    real_connect = sqlite3.connect

    def recording_connect(*args, **kwargs):
        con = real_connect(*args, **kwargs)
        opened.append(con)
        return con
    monkeypatch.setattr(lookup.sqlite3, "connect", recording_connect)
    for bad in (path, tmp_path / "not-sqlite.osmpack"):
        if bad.name == "not-sqlite.osmpack":
            bad.write_bytes(b"this is not a database at all " * 40)
        opened.clear()
        with pytest.raises(ValueError, match="not a place pack"):
            PackReader(str(bad))
        assert opened
        for con in opened:
            with pytest.raises(sqlite3.ProgrammingError):
                con.execute("SELECT 1")          # closed: the file is not left locked
    # add_pack_file says the same plainly (no sqlite3 error reaches the caller).
    with pytest.raises(ValueError):
        download.add_pack_file(str(path), str(tmp_path / "packs"))


def test_file_addresses_escape_what_means_something_in_an_address():
    """"#", "%", "?" and spaces are written as %XX; Windows drive paths and network paths get the forms SQLite
    accepts."""
    assert fmt.file_uri("D:\\Packs #2\\x.osmpack", windows=True) == "file:///D:/Packs%20%232/x.osmpack"
    assert fmt.file_uri("\\\\server\\share\\50% off?\\x.osmpack", windows=True) == \
        "file:////server/share/50%25%20off%3F/x.osmpack"
    assert fmt.file_uri("/home/u/Packs #2/a?b%c.osmpack", windows=False) == \
        "file:///home/u/Packs%20%232/a%3Fb%25c.osmpack"
    assert fmt.read_only_uri("/p/x.osmpack", windows=False) == "file:///p/x.osmpack?mode=ro"


def test_packs_in_folders_with_odd_names_are_read_and_merged(tmp_path):
    """A pack folder named "Packs #2 50% off?" (Windows refuses "?" in names; Linux allows it): the history of the
    previous pack is merged (writer.finish) and the pack is read back, never an empty file made beside it."""
    folder = tmp_path / ("Packs #2 50% off?" if os.name != "nt" else "Packs #2 50% off")
    folder.mkdir()
    old = small_pack(folder / "old.osmpack", month=202610, name="Old Mill")
    new = small_pack(folder / "new.osmpack", month=202611, previous=old, name="Maple Diner")
    reader = PackReader(new)
    try:
        assert reader.region_id == VT and reader.start == 202610
        names = {r[0] for r in reader.con.execute("SELECT name FROM points")}
        assert {"Old Mill", "Maple Diner"} <= names
    finally:
        reader.close()
    assert sorted(p.name for p in tmp_path.iterdir()) == [folder.name]
    assert sorted(p.name for p in folder.iterdir()) == ["new.osmpack", "old.osmpack"]
