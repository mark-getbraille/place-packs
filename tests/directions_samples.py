"""Made-up map data for the directions and address search tests (tests/test_directions.py): a small grid of
made-up streets in Rhode Island's box, with sidewalks, a crossing with an audible signal, house numbers and named
places, written as an OpenStreetMap .osm.pbf with pyosmium; and a made-up National Address Database slice. Every
name, number and position here is invented."""

import csv
import gzip
import os

LAT0, LON0 = 41.8200, -71.4200      # the south-west corner of the made-up grid (inside Rhode Island's box)
STEP = 0.0012                        # about 130 m between streets
EAST_WEST = ["Made-up Avenue", "Elm Street", "Oak Street", "Main Street", "Pine Street", "Cedar Street"]
NORTH_SOUTH = ["First Street", "Second Street", "Third Street", "Fourth Street", "Fifth Street", "Sixth Street"]


def corner(i, j):
    """(lat, lon) of the crossing of east-west street i and north-south street j."""
    return LAT0 + i * STEP, LON0 + j * STEP


def write_pbf(path):
    """Write the made-up extract. Main Street (i = 3) has addresses 100, 102 ... along its north side; node 900 is
    "Made-up Pharmacy" with its own address 110 Main Street; node 901 "Made-up Bakery" has no address (it takes the
    nearest one, as a likely match); way 950 "Made-up Plaza" is a building at 200 Main Street with two shops inside
    sharing that address (nodes 902, 903). Fourth Street is one-way northbound. The crossing of Main Street and
    Third Street (node 800 on Third Street) has signals that sound."""
    import osmium
    from osmium.osm.mutable import Node, Way
    meta = dict(version=1, timestamp="2026-11-01T00:00:00Z", changeset=1, uid=1, user="made-up")
    nodes, ways = [], []
    ids = {}
    nid = 1
    for i in range(6):
        for j in range(6):
            ids[(i, j)] = nid
            lat, lon = corner(i, j)
            tags = {}
            if (i, j) == (3, 2):
                tags = {"highway": "crossing", "crossing": "traffic_signals", "traffic_signals:sound": "yes",
                        "button_operated": "yes", "tactile_paving": "yes", "kerb": "lowered"}
            nodes.append(Node(id=nid, location=(lon, lat), tags=tags, **meta))
            nid += 1
    # addresses along Main Street's north side, 20 m north of the street
    addr_id = 500
    for k in range(10):
        lat, lon = corner(3, 0)
        nodes.append(Node(id=addr_id + k, location=(lon + 0.0002 + k * 0.0005, lat + 0.00018),
                        tags={"addr:housenumber": str(100 + 2 * k), "addr:street": "Main Street",
                              "addr:postcode": "02903", "addr:city": "Madeup City"}, **meta))
    lat, lon = corner(3, 0)
    nodes.append(Node(id=900, location=(lon + 0.0002 + 5 * 0.0005, lat + 0.00020),
                    tags={"name": "Made-up Pharmacy", "amenity": "pharmacy", "addr:housenumber": "110",
                          "addr:street": "Main St", "addr:postcode": "02903"}, **meta))
    nodes.append(Node(id=901, location=(lon + 0.0002 + 2 * 0.0005 + 0.00005, lat + 0.00022),
                    tags={"name": "Made-up Bakery", "shop": "bakery"}, **meta))
    # Made-up Plaza: a small building (way 950 over nodes 960-963) at 200 Main Street, with two shops
    bl = (lat + 0.0003, LON0 + 4 * STEP + 0.0002)
    square = [(bl[0], bl[1]), (bl[0], bl[1] + 0.0003), (bl[0] + 0.0002, bl[1] + 0.0003), (bl[0] + 0.0002, bl[1])]
    for k, (a, b) in enumerate(square):
        nodes.append(Node(id=960 + k, location=(b, a), tags={}, **meta))
    nodes.append(Node(id=902, location=(bl[1] + 0.0001, bl[0] + 0.0001),
                    tags={"name": "Made-up Shoes", "shop": "shoes", "addr:housenumber": "200",
                          "addr:street": "Main Street", "addr:postcode": "02903"}, **meta))
    nodes.append(Node(id=903, location=(bl[1] + 0.0002, bl[0] + 0.0001),
                    tags={"name": "Made-up Books", "shop": "books", "addr:housenumber": "200",
                          "addr:street": "Main Street", "addr:postcode": "02903"}, **meta))
    wid = 100
    for i in range(6):
        ways.append(Way(id=wid, nodes=[ids[(i, j)] for j in range(6)],
                      tags={"highway": "residential", "name": EAST_WEST[i], "sidewalk": "both"}, **meta))
        wid += 1
    for j in range(6):
        tags = {"highway": "tertiary", "name": NORTH_SOUTH[j], "sidewalk": "both"}
        if j == 3:
            tags["oneway"] = "yes"
        ways.append(Way(id=wid, nodes=[ids[(i, j)] for i in range(6)], tags=tags, **meta))
        wid += 1
    ways.append(Way(id=950, nodes=[960, 961, 962, 963, 960],
                  tags={"building": "retail", "name": "Made-up Plaza", "addr:housenumber": "200",
                        "addr:street": "Main Street", "addr:postcode": "02903"}, **meta))
    w = osmium.SimpleWriter(path)
    for n in sorted(nodes, key=lambda n: n.id):         # a .pbf must be sorted by type and id
        w.add_node(n)
    for x in sorted(ways, key=lambda x: x.id):
        w.add_way(x)
    w.close()
    return path


def write_nad(folder, region="us-rhode-island"):
    """Write the made-up NAD slice folder/<region>/nad.csv.gz: the same Main Street numbers as the extract (written
    "Main St", a few metres apart, so they merge with OpenStreetMap's), one twice (a duplicate within the NAD), unit
    rows at 104 Main St, and one address only the NAD has (300 Oak St)."""
    os.makedirs(os.path.join(folder, region), exist_ok=True)
    path = os.path.join(folder, region, "nad.csv.gz")
    lat, lon = corner(3, 0)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
        out = csv.writer(f)
        out.writerow(["number", "street", "unit", "city", "zip", "lat", "lon"])
        for k in range(10):
            out.writerow([str(100 + 2 * k), "MAIN ST", "", "MADEUP CITY", "02903",
                          f"{lat + 0.00020:.6f}", f"{lon + 0.0002 + k * 0.0005 + 0.00003:.6f}"])
        out.writerow(["108", "Main St", "", "Madeup City", "02903", f"{lat + 0.00021:.6f}",
                      f"{lon + 0.0002 + 4 * 0.0005 + 0.00004:.6f}"])
        for unit in ("Apt 1", "Apt 2"):
            out.writerow(["104", "Main St", unit, "Madeup City", "02903", f"{lat + 0.00020:.6f}",
                          f"{lon + 0.0002 + 2 * 0.0005:.6f}"])
        o = corner(2, 2)
        out.writerow(["300", "Oak St", "", "Madeup City", "02903", f"{o[0] + 0.0002:.6f}", f"{o[1] + 0.0003:.6f}"])
    return path
