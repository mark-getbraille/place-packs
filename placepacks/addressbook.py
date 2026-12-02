"""Address search packs ("address books"): every street address of a US state, searchable by its words, with no
history, and nothing but the addresses and their positions (FORMAT.md, "Address search packs").

Why a separate pack: the addresses part (us-vermont-addresses.osmpack) keeps address points by map cell for naming
the place in a photo, with their history, but it cannot be searched by words and has no units or ZIP codes. An
address book answers "where is 123 Main Street, Apt 4, Springfield, RI 02903" and "what is the address here".

What a book holds (one SQLite file, us-vermont.addrbook):

  meta(key, value)          format, version, region_id, region_name, state (the two-letter code), built (YYYYMMDD),
                            counts (JSON), merged (JSON: duplicates merged), notice, attribution
  sources(id, name, licence, attribution, url)
  addresses(id, number, street, unit, city, zip, lat, lon, acell, sources)
                            one row per address; lat and lon in microdegrees; acell the 1/1000-degree cell
                            (acell()); sources "nad", "osm" or "nad osm" when both agree (they were merged)
  address_words             FTS5, contentless: the address's normalised words (norm_number, norm_street,
                            norm_unit, the city and the ZIP), rowid = addresses.id
  place_links(address, place, how)
                            which named places of the place packs are at an address: address = addresses.id, place =
                            the place's key in the core, extra or businesses part ("n123", "w45", an Overture or
                            other source's key), how = "address" (the place's own address tags say so) or "likely"
                            (the nearest address point to the place, within LIKELY_M, on its street when the street is
                            known). Only keys: the names, phones and hours stay in the place packs (no copies).

Reading (standard library only; the Digital Accessibility Toolkit carries a copy):

    from placepacks.addressbook import open_books, search, nearest
    books = open_books(folder)
    found = search("123 Main St, Springfield, RI", books)    # [Address], best first
    here = nearest(41.82, -71.41, books)                      # the Address nearest a position, or None
    names = place_names(found[0], packs)                      # the named places at that address ("CVS Pharmacy")

Writing (the build, placepacks/directions_build.py): BookWriter(path, region).add(...) for each source row, then
finish() merges duplicates (the same normalised number, street, unit and ZIP within MERGE_M; a row without a ZIP
within MERGE_NO_ZIP_M), links the places, and writes the words.
"""

import json
import math
import os
import re
import sqlite3
import urllib.parse

BOOK_FORMAT = "place-packs-address-book"
BOOK_VERSION = 1
BOOK_SUFFIX = ".addrbook"
SCALE = 1_000_000
ACELL = 1000                # address cells: 1/1000 degree (about 110 m north to south)
MERGE_M = 60                # two sources' rows with the same number, street, unit and ZIP within this are one address
MERGE_NO_ZIP_M = 30         # ... and within this when one of them has no ZIP
LIKELY_M = 40               # a place with no address of its own takes the nearest address point within this
EARTH_M = 6_371_008.8

# The words a street name is written with, made one way so "N Main St." finds "North Main Street".
SUFFIXES = {
    "st": "street", "str": "street", "ave": "avenue", "av": "avenue", "avn": "avenue", "rd": "road",
    "dr": "drive", "drv": "drive", "ln": "lane", "blvd": "boulevard", "boul": "boulevard", "ct": "court",
    "crt": "court", "pl": "place", "pkwy": "parkway", "pky": "parkway", "hwy": "highway", "hiway": "highway",
    "ter": "terrace", "terr": "terrace", "cir": "circle", "circ": "circle", "sq": "square", "trl": "trail",
    "tr": "trail", "wy": "way", "expy": "expressway", "expwy": "expressway", "fwy": "freeway", "tpke": "turnpike",
    "tpk": "turnpike", "rte": "route", "rt": "route", "aly": "alley", "byp": "bypass", "cswy": "causeway",
    "ctr": "center", "cv": "cove", "xing": "crossing", "ext": "extension", "hts": "heights", "jct": "junction",
    "lndg": "landing", "mnr": "manor", "mtn": "mountain", "mt": "mount", "pt": "point", "plz": "plaza",
    "rdg": "ridge", "run": "run", "sta": "station", "vly": "valley", "vw": "view", "vlg": "village", "loop": "loop",
    "row": "row", "pass": "pass", "path": "path", "walk": "walk", "grn": "green", "gdns": "gardens", "est": "estate",
    "frk": "fork", "fld": "field", "flds": "fields", "holw": "hollow", "is": "island", "knl": "knoll",
    "spg": "spring", "spgs": "springs", "smt": "summit", "tunl": "tunnel", "un": "union", "brg": "bridge",
    "br": "branch", "bch": "beach", "bnd": "bend", "blf": "bluff", "crk": "creek", "cres": "crescent",
    "crst": "crest", "dl": "dale", "est.": "estate", "frst": "forest", "gln": "glen", "hbr": "harbor", "hl": "hill",
    "hls": "hills", "hvn": "haven", "lk": "lake", "lks": "lakes", "mdw": "meadow", "mdws": "meadows", "ml": "mill",
    "orch": "orchard", "park": "park", "pnes": "pines", "prt": "port", "rnch": "ranch", "shr": "shore",
    "shrs": "shores", "trce": "trace", "vis": "vista", "wls": "wells", "wds": "woods",
}
DIRECTIONS = {"n": "north", "s": "south", "e": "east", "w": "west", "ne": "northeast", "nw": "northwest",
              "se": "southeast", "sw": "southwest"}
ORDINALS = {"first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th", "fifth": "5th", "sixth": "6th",
            "seventh": "7th", "eighth": "8th", "ninth": "9th", "tenth": "10th", "eleventh": "11th",
            "twelfth": "12th"}
UNIT_WORDS = {"apt", "apartment", "unit", "ste", "suite", "fl", "floor", "rm", "room", "bldg", "building", "lot",
              "spc", "space", "trlr", "dept", "office", "ofc", "#", "no"}
STATES = {"AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS",
          "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND",
          "OH", "OK", "OR", "PA", "PR", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY"}
STATE_NAMES = {"alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
               "colorado": "CO", "connecticut": "CT", "delaware": "DE", "district of columbia": "DC",
               "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN",
               "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
               "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO",
               "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ",
               "new mexico": "NM", "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH",
               "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "puerto rico": "PR", "rhode island": "RI",
               "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
               "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI",
               "wyoming": "WY"}
SOURCE_NAMES = {"nad": "the National Address Database", "osm": "OpenStreetMap"}
ZIP = re.compile(r"\b(\d{5})(?:-\d{4})?\b")


class BookError(Exception):
    """A file that is not an address book of this version, with a plain message."""


# ------------------------------------------------------------------------------------------- normalising

def _tokens(text):
    """The lower-case words of a text, punctuation taken away ("#4" keeps its number; "12-A" is "12a")."""
    s = str(text or "").lower().replace("&", " and ")
    s = re.sub(r"(?<=\d)-(?=[a-z0-9])", "", s)            # 12-A -> 12a, 123-125 -> 123125 (as written)
    s = re.sub(r"[^\w#]+", " ", s)
    return [t for t in s.replace("#", " # ").split() if t]


def norm_number(text):
    """A house number made comparable: "12 A" and "12-a" are "12a"; leading zeros go ("012" is "12")."""
    s = re.sub(r"[^0-9a-z/]", "", str(text or "").lower())
    return s.lstrip("0") or s


def norm_street(text):
    """A street name made comparable: lower case, abbreviations written out ("N Main St." -> "north main
    street"), ordinals as numbers ("First Avenue" -> "1st avenue")."""
    words = _tokens(text)
    out = []
    for i, w in enumerate(words):
        if w in DIRECTIONS and len(words) > 1:
            w = DIRECTIONS[w]
        elif w in SUFFIXES and i > 0:
            w = SUFFIXES[w]
        elif w in ORDINALS:
            w = ORDINALS[w]
        elif w == "saint" and i + 1 < len(words):
            w = "st"                                     # "Saint Paul Street" and "St Paul St" are one street
        out.append(w)
    if out and out[0] == "street":
        out[0] = "st"                                    # "St Paul" at the start is Saint
    return " ".join(out)


def norm_unit(text):
    """A unit made comparable: only its identifier ("Apt 4", "Unit #4" and "4" are all "4")."""
    words = [w for w in _tokens(text) if w not in UNIT_WORDS]
    return " ".join(words)


def norm_city(text):
    """A city name made comparable (lower case, no punctuation)."""
    return " ".join(_tokens(text))


def zip5(text):
    """The five-digit ZIP of a text ("02903-1234" -> "02903"), "" when there is none."""
    m = ZIP.search(str(text or ""))
    return m.group(1) if m else ""


def acell(lat, lon):
    """The address cell of a position: 1/1000 degree squares."""
    return int(math.floor((lat + 90) * ACELL)) * 360 * ACELL + int(math.floor((lon + 180) * ACELL))


def cells_around(lat, lon, metres):
    """The address cells within metres of a position (a square of cells)."""
    dlat = metres / 111_000 + 1 / ACELL
    dlon = metres / (111_000 * max(0.2, math.cos(math.radians(lat)))) + 1 / ACELL
    out = []
    r0, r1 = int(math.floor((lat - dlat + 90) * ACELL)), int(math.floor((lat + dlat + 90) * ACELL))
    c0, c1 = int(math.floor((lon - dlon + 180) * ACELL)), int(math.floor((lon + dlon + 180) * ACELL))
    for r in range(r0, r1 + 1):
        for c in range(c0, c1 + 1):
            out.append(r * 360 * ACELL + c)
    return out


def metres(lat1, lon1, lat2, lon2):
    """The distance in metres between two positions (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_M * math.asin(min(1.0, math.sqrt(a)))


def words_of(number, street, unit, city, zip_code):
    """The words an address is found by (the address_words row): normalised number, street, unit, city and ZIP."""
    return " ".join(x for x in (norm_number(number), norm_street(street), norm_unit(unit), norm_city(city),
                                zip5(zip_code)) if x)


# ------------------------------------------------------------------------------------------- an address

class Address:
    """One address of a book: id, number, street, unit, city, state, zip, lat, lon (degrees), sources (["nad",
    "osm"]), region (the book's region id), places ([(place key, how)]) and d (metres from a position, when
    found near one)."""

    def __init__(self, row, state="", region="", places=(), d=None):
        """Make an Address from an addresses row (a dict)."""
        self.id = row["id"]
        self.number, self.street, self.unit = row["number"] or "", row["street"] or "", row["unit"] or ""
        self.city, self.zip = row["city"] or "", row["zip"] or ""
        self.lat, self.lon = row["lat"] / SCALE, row["lon"] / SCALE
        self.sources = (row["sources"] or "").split()
        self.state, self.region, self.places, self.d = state, region, list(places), d

    def street_line(self):
        """"123 Main St, Apt 4" (the unit with "Unit" before a bare number)."""
        line = " ".join(x for x in (self.number, self.street) if x)
        if self.unit:
            unit = self.unit if not re.fullmatch(r"[0-9a-zA-Z-]+", self.unit) else f"Unit {self.unit}"
            line += f", {unit}"
        return line

    def label(self):
        """"123 Main St, Apt 4, Springfield, RI 02903"."""
        tail = " ".join(x for x in (self.state, self.zip) if x)
        return ", ".join(x for x in (self.street_line(), self.city, tail) if x)

    def agreed(self):
        """"listed by the National Address Database and OpenStreetMap" (the sources that agree)."""
        names = [SOURCE_NAMES.get(s, s) for s in self.sources]
        return "listed by " + " and ".join(names) if names else ""

    def __repr__(self):
        """For test messages."""
        return f"Address({self.label()!r})"


# ------------------------------------------------------------------------------------------- reading

class AddressBook:
    """One address book, read-only. meta, region_id, region_name, state."""

    def __init__(self, path):
        """Open the book. Raises BookError when the file is not an address book of this version."""
        self.path = path
        try:
            self.con = sqlite3.connect(f"file:{urllib.parse.quote(os.path.abspath(path))}?mode=ro", uri=True,
                                       check_same_thread=False)
            self.con.row_factory = sqlite3.Row
            self.meta = {r["key"]: r["value"] for r in self.con.execute("SELECT key, value FROM meta")}
        except sqlite3.Error as e:
            raise BookError(f"{os.path.basename(path)} is not an address book ({e}).") from None
        if self.meta.get("format") != BOOK_FORMAT:
            self.close()
            raise BookError(f"{os.path.basename(path)} is not an address book.")
        if int(self.meta.get("version", "0") or 0) != BOOK_VERSION:
            self.close()
            raise BookError(f"{os.path.basename(path)} was made for another version; download it again.")
        self.region_id = self.meta.get("region_id", "")
        self.region_name = self.meta.get("region_name", "")
        self.state = self.meta.get("state", "")

    def close(self):
        """Close the file."""
        try:
            self.con.close()
        except sqlite3.Error:
            pass

    def _address(self, row, d=None):
        """An Address for a row, with its linked places."""
        links = [(r["place"], r["how"]) for r in
                 self.con.execute("SELECT place, how FROM place_links WHERE address = ? ORDER BY how, place",
                                  (row["id"],))]
        return Address(row, self.state, self.region_id, links, d)

    def get(self, address_id):
        """The Address with this id, or None."""
        row = self.con.execute("SELECT * FROM addresses WHERE id = ?", (address_id,)).fetchone()
        return self._address(row) if row else None

    def match(self, words, limit=50):
        """The rows whose words hold every word given (each as the start of a word), at most limit."""
        terms = [w for w in words if w]
        if not terms:
            return []
        query = " AND ".join('"' + w.replace('"', "") + '"*' for w in terms)
        try:
            ids = [r[0] for r in self.con.execute("SELECT rowid FROM address_words WHERE address_words MATCH ? "
                                                  "LIMIT ?", (query, limit))]
        except sqlite3.Error:
            return []
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        return [dict(r) for r in self.con.execute(f"SELECT * FROM addresses WHERE id IN ({marks})", ids)]

    def near(self, lat, lon, within=100, limit=5):
        """The addresses within metres of a position, nearest first: [Address with d]."""
        cells = cells_around(lat, lon, within)
        out = []
        for i in range(0, len(cells), 500):
            part = cells[i:i + 500]
            for r in self.con.execute(f"SELECT * FROM addresses WHERE acell IN ({','.join('?' * len(part))})",
                                      part):
                d = metres(lat, lon, r["lat"] / SCALE, r["lon"] / SCALE)
                if d <= within:
                    out.append((d, dict(r)))
        out.sort(key=lambda x: x[0])
        return [self._address(r, d) for d, r in out[:limit]]

    def of_place(self, key):
        """(Address, how) of the place with this key in the place packs, or None."""
        row = self.con.execute("SELECT address, how FROM place_links WHERE place = ? ORDER BY how LIMIT 1",
                               (key,)).fetchone()
        if not row:
            return None
        found = self.get(row["address"])
        return (found, row["how"]) if found else None

    def covers(self, lat, lon):
        """True when the position is inside the book's bounds (with a little margin)."""
        try:
            s, w, n, e = (float(v) for v in self.meta.get("bounds", "").split(","))
        except ValueError:
            return True
        return s - 0.05 <= lat <= n + 0.05 and w - 0.05 <= lon <= e + 0.05


def open_books(folder):
    """[AddressBook] of the books in a folder (a damaged or old one is left out)."""
    found = []
    if folder and os.path.isdir(folder):
        for name in sorted(os.listdir(folder)):
            if name.endswith(BOOK_SUFFIX):
                try:
                    found.append(AddressBook(os.path.join(folder, name)))
                except BookError:
                    continue
    return found


def parse(text):
    """The parts of a typed address: {"number", "street", "unit", "city", "state", "zip", "words"}. "123 N Main
    St Apt 4, Springfield, RI 02903" -> number "123", street "north main street", unit "4", city "springfield",
    state "RI", zip "02903"."""
    s = " ".join(str(text or "").split())
    out = {"number": "", "street": "", "unit": "", "city": "", "state": "", "zip": "", "words": []}
    m = ZIP.search(s)
    if m and m.start() > 0:
        out["zip"] = m.group(1)
        s = (s[:m.start()] + s[m.end():]).strip(" ,")
    parts = [p.strip() for p in s.split(",") if p.strip()]
    # A state at the end ("RI", "Rhode Island"), alone or after the city.
    if parts:
        last = parts[-1]
        low = last.lower()
        if low in STATE_NAMES or last.upper() in STATES:
            out["state"] = STATE_NAMES.get(low, last.upper())
            parts.pop()
        else:
            words = last.split()
            if len(words) > 1 and words[-1].upper() in STATES and len(parts) > 1:
                out["state"] = words[-1].upper()
                parts[-1] = " ".join(words[:-1])
            else:
                for name, code in STATE_NAMES.items():
                    if low.endswith(" " + name) and len(parts) > 1:
                        out["state"] = code
                        parts[-1] = last[:-len(name)].strip()
                        break
    first = parts[0] if parts else ""
    # The unit: "Apt 4", "Unit 4", "#4", "Suite 200" in the first part or a part of its own.
    unit_re = re.compile(r"(?:\b(?:apt|apartment|unit|ste|suite|fl|floor|rm|room|bldg|building|lot|space)\.?|#)\s*"
                         r"([0-9a-z-]+)\b", re.I)
    rest = parts[1:]
    m = unit_re.search(first)
    if m:
        out["unit"] = norm_unit(m.group(1))
        first = (first[:m.start()] + first[m.end():]).strip()
    elif rest and unit_re.fullmatch(rest[0].strip()):
        out["unit"] = norm_unit(unit_re.fullmatch(rest[0].strip()).group(1))
        rest = rest[1:]
    m = re.match(r"^\s*(\d+[a-z]?(?:[-/ ]\d/\d)?|\d+-\d+)\b\s*(.*)$", first, re.I)
    if m:
        out["number"], first = norm_number(m.group(1)), m.group(2)
    out["street"] = norm_street(first)
    if rest:
        out["city"] = norm_city(rest[0])
    out["words"] = [w for w in (out["number"], *out["street"].split(), out["unit"]) if w]
    return out


def search(text, books, limit=5):
    """The addresses that match a typed address, best first ([Address]): every word of the number, street and unit
    must be there; the city, the state and the ZIP, when given, put the matching ones first (an address book has
    the post office's city, which is not always the town a person says)."""
    want = parse(text)
    if not want["street"] and not want["number"]:
        return []
    scored = []
    for book in books:
        if want["state"] and book.state and want["state"] != book.state:
            continue
        rows = book.match(want["words"] + ([want["zip"]] if want["zip"] else []), limit=200)
        if not rows and want["zip"]:
            rows = book.match(want["words"], limit=200)
        if not rows:
            # "102 N Main" for "102 Main Street": the number and the street's own name, without the direction
            # and the street type, which people leave out or say differently.
            core = [w for w in want["street"].split() if w not in DIRECTIONS.values() and
                    w not in set(SUFFIXES.values())]
            if core:
                rows = book.match([w for w in (want["number"], *core, want["unit"]) if w], limit=200)
        for r in rows:
            score = 0
            if want["number"] and norm_number(r["number"]) == want["number"]:
                score += 8
            street = norm_street(r["street"])
            if street == want["street"]:
                score += 6
            elif want["street"] and street.startswith(want["street"]):
                score += 3
            unit = norm_unit(r["unit"])
            score += 4 if want["unit"] and unit == want["unit"] else (1 if not want["unit"] and not unit else 0)
            if want["zip"] and r["zip"] == want["zip"]:
                score += 5
            if want["city"] and norm_city(r["city"]) == want["city"]:
                score += 5
            elif want["city"] and want["city"] in norm_city(r["city"]):
                score += 2
            scored.append((score, -len(r["street"] or ""), r["id"], book, r))
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    out = []
    for _, _, _, book, r in scored[:limit]:
        out.append(book._address(r))
    return out


def nearest(lat, lon, books, within=100):
    """The Address nearest a position (within metres) in any book, or None."""
    best = None
    for book in books:
        if not book.covers(lat, lon):
            continue
        for a in book.near(lat, lon, within, limit=1):
            if best is None or a.d < best.d:
                best = a
    return best


def address_of_place(key, books):
    """(Address, how) of a place of the place packs, by its key, in any book; None when no book links it."""
    for book in books:
        found = book.of_place(key)
        if found:
            return found
    return None


def place_names(address, packs):
    """The named places at an address, from the place packs (PackReaders), by the keys of its links: [{"name",
    "key", "how", "cls"}], those whose own address says so first. A key no pack has any more (a closed shop) is
    left out; only the newest row of a key is used."""
    out, seen = [], set()
    for key, how in address.places:
        if key in seen:
            continue
        for pack in packs:
            row = None
            for table in ("points", "areas"):
                try:
                    rows = pack.con.execute(f"SELECT name, cls, last FROM {table} WHERE key = ? ORDER BY last DESC "
                                            "LIMIT 1", (key,)).fetchall()
                except sqlite3.Error:
                    rows = []
                if rows:
                    row = rows[0]
                    break
            if row is not None and row[1] not in ("note", "variant", "airspace"):
                latest = getattr(pack, "latest", 0) or 0
                if latest and row[2] and row[2] < latest:
                    break                               # closed or gone since: not said as being there now
                out.append({"name": row[0], "key": key, "how": how, "cls": row[1]})
                seen.add(key)
                break
    return out


def names_phrase(address, names):
    """"123 Main St is CVS Pharmacy." / "is probably" for a likely match; several places listed: "At 1 Mall Rd
    are Made-up Shoes, Made-up Books and Made-up Cafe."."""
    if not names:
        return ""
    sure = [n["name"] for n in names if n["how"] == "address"]
    likely = [n["name"] for n in names if n["how"] != "address"]
    line = address.street_line() or address.label()
    out = []
    if len(sure) == 1:
        out.append(f"{line} is {sure[0]}.")
    elif sure:
        out.append(f"At {line} are {join_words(sure)}.")
    if likely:
        lead = "probably" if not sure else "also probably"
        if len(likely) == 1:
            out.append(f"{line} is {lead} {likely[0]} (the nearest address to it).")
        else:
            out.append(f"At {line} are {lead} {join_words(likely)} (the nearest address to them).")
    return " ".join(out)


def join_words(names):
    """"A", "A and B", "A, B and C"."""
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def find_place_address(text, packs, books, limit=3):
    """The address of a named place: "CVS on Main Street", "Made-up Pharmacy". The places of the packs whose name
    holds the name part (PackReader.search), on the street named after " on " when one is (by their linked address
    or the address nearest them); [{"name", "key", "how", "address": Address, "lat", "lon"}]."""
    s = " ".join(str(text or "").split())
    m = re.match(r"^(.*?)\s+(?:on|at)\s+(.+)$", s, re.I)
    name, street = (m.group(1), norm_street(m.group(2).split(",")[0])) if m else (s, "")
    out, seen = [], set()
    for pack in packs:
        try:
            rows = pack.search(name, 20)
        except Exception:               # noqa: BLE001 - a pack without places
            continue
        for r in rows:
            if r.get("cls") in ("note", "variant", "airspace", "street") or r["key"] in seen:
                continue
            found = address_of_place(r["key"], books)
            address, how = found if found else (nearest(r["lat"], r["lon"], books, LIKELY_M), "likely")
            if street and (address is None or norm_street(address.street) != street):
                continue
            seen.add(r["key"])
            out.append({"name": r["name"], "key": r["key"], "how": how if address else "", "address": address,
                        "lat": r["lat"], "lon": r["lon"]})
            if len(out) >= limit:
                return out
    return out


# ------------------------------------------------------------------------------------------- writing

def _capitals(text):
    """A name written all in capitals made readable ("MAIN ST" -> "Main St", "MCDONALD RD" -> "Mcdonald Rd");
    "NE" and other direction letters, and ordinals ("1ST" -> "1st"), stay right. Mixed case is kept as it is."""
    if not text or not text.isupper():
        return text
    out = []
    for w in text.split():
        low = w.lower()
        out.append(w if low in DIRECTIONS and len(w) == 2 else (low if low[:1].isdigit() else w.capitalize()))
    return " ".join(out)


class BookWriter:
    """Writes one address book (see the module docstring). add() every source row, link() every named place, then
    finish(). A staging table on disk holds the rows until finish() merges them, so a state of 14 million rows
    does not need the memory for them."""

    def __init__(self, path, region_id, region_name, state, bounds=None):
        """Start a new book at path (an old file is replaced)."""
        for p in (path, path + "-journal", path + ".stage"):
            if os.path.exists(p):
                os.remove(p)
        self.path, self.region_id, self.region_name, self.state = path, region_id, region_name, state
        self.bounds = bounds
        self.stage = sqlite3.connect(path + ".stage")
        self.stage.execute("PRAGMA journal_mode = OFF")
        self.stage.execute("PRAGMA synchronous = OFF")
        self.stage.execute("CREATE TABLE raw (src TEXT, number TEXT, street TEXT, unit TEXT, city TEXT, zip TEXT, "
                           "lat INTEGER, lon INTEGER, nnum TEXT, nstreet TEXT, nunit TEXT, place TEXT)")
        self.stage.execute("CREATE TABLE places (key TEXT, lat INTEGER, lon INTEGER, nstreet TEXT)")
        self.sources = {}
        self.counts = {"rows": {}, "skipped": 0}

    def source(self, sid, name, licence, attribution, url):
        """Record a source of the book."""
        self.sources[sid] = (sid, name, licence, attribution, url)

    def add(self, src, number, street, unit, city, zip_code, lat, lon, place=""):
        """One address of a source ("nad" or "osm"). place: the key of the named place whose own address tags gave
        it ("n123"), else "". Rows without a number, a street or a position are skipped."""
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            self.counts["skipped"] += 1
            return
        number, street = " ".join(str(number or "").split()), " ".join(str(street or "").split())
        if not number or not street or not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
            self.counts["skipped"] += 1
            return
        if self.bounds:
            s, w, n, e = self.bounds
            if not (s - 0.1 <= lat <= n + 0.1 and w - 0.1 <= lon <= e + 0.1):
                self.counts["skipped"] += 1
                return
        unit = " ".join(str(unit or "").split())
        city = " ".join(str(city or "").split())
        street, city, unit = (_capitals(street), _capitals(city), unit.title() if unit.isupper() and
                              len(unit) > 3 else unit)
        self.stage.execute("INSERT INTO raw VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                           (src, number, street, unit, city, zip5(zip_code),
                            round(lat * SCALE), round(lon * SCALE), norm_number(number), norm_street(street),
                            norm_unit(unit), place or ""))
        self.counts["rows"][src] = self.counts["rows"].get(src, 0) + 1

    def place(self, key, lat, lon, street=""):
        """A named place of the place packs that has no address of its own (its key, position and, when known, its
        street): finish() links it to the nearest address within LIKELY_M (on that street when given)."""
        self.stage.execute("INSERT INTO places VALUES (?,?,?,?)", (key, round(float(lat) * SCALE),
                                                                   round(float(lon) * SCALE), norm_street(street)))

    def finish(self, built="", notice=""):
        """Merge the duplicates, link the places, write the words and the meta. Returns the counts."""
        self.stage.commit()
        self.stage.execute("CREATE INDEX raw_key ON raw (nnum, nstreet, nunit)")
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA journal_mode = OFF")
        db.execute("PRAGMA synchronous = OFF")
        db.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE sources (id TEXT PRIMARY KEY, name TEXT, licence TEXT, attribution TEXT, url TEXT);
            CREATE TABLE addresses (id INTEGER PRIMARY KEY, number TEXT, street TEXT, unit TEXT, city TEXT, zip TEXT,
                                    lat INTEGER, lon INTEGER, acell INTEGER, sources TEXT);
            CREATE VIRTUAL TABLE address_words USING fts5(words, content='', columnsize=0,
                                                          tokenize='unicode61 remove_diacritics 2');
            CREATE TABLE place_links (address INTEGER, place TEXT, how TEXT);
        """)
        merged = {"nad+osm": 0, "same source": 0}
        both, total, links = 0, 0, set()
        group_key, group = None, []

        def flush():
            """Write the addresses of one group (the same number, street and unit): rows close together with
            compatible ZIPs are one address; a National Address Database row is kept before an OSM one (its
            position is the addressing authority's)."""
            nonlocal both, total
            clusters = []
            for row in sorted(group, key=lambda r: (r[0] != "nad",)):
                for c in clusters:
                    head = c[0]
                    if head[5] and row[5] and head[5] != row[5]:
                        continue
                    limit = MERGE_M if (head[5] and row[5]) else MERGE_NO_ZIP_M
                    if metres(head[6] / SCALE, head[7] / SCALE, row[6] / SCALE, row[7] / SCALE) <= limit:
                        c.append(row)
                        break
                else:
                    clusters.append([row])
            for c in clusters:
                head = c[0]
                srcs = sorted({r[0] for r in c})
                if len(c) > 1:
                    if len(srcs) > 1:
                        merged["nad+osm"] += len(c) - 1
                    else:
                        merged["same source"] += len(c) - 1
                if len(srcs) > 1:
                    both += 1
                city = head[4] or next((r[4] for r in c if r[4]), "")
                zip_code = head[5] or next((r[5] for r in c if r[5]), "")
                cur = db.execute("INSERT INTO addresses (number, street, unit, city, zip, lat, lon, acell, sources) "
                                 "VALUES (?,?,?,?,?,?,?,?,?)",
                                 (head[1], head[2], head[3], city, zip_code, head[6], head[7],
                                  acell(head[6] / SCALE, head[7] / SCALE), " ".join(srcs)))
                aid = cur.lastrowid
                db.execute("INSERT INTO address_words (rowid, words) VALUES (?, ?)",
                           (aid, words_of(head[1], head[2], head[3], city, zip_code)))
                for r in c:
                    if r[11] and (aid, r[11]) not in links:
                        links.add((aid, r[11]))
                        db.execute("INSERT INTO place_links VALUES (?,?,?)", (aid, r[11], "address"))
                total += 1

        for row in self.stage.execute("SELECT src, number, street, unit, city, zip, lat, lon, nnum, nstreet, nunit, "
                                      "place FROM raw ORDER BY nnum, nstreet, nunit"):
            key = (row[8], row[9], row[10])
            if key != group_key and group:
                flush()
                group = []
            group_key = key
            group.append(row)
        if group:
            flush()
        db.execute("CREATE INDEX addresses_acell ON addresses (acell)")
        db.commit()
        # Places with no address of their own: the nearest address within LIKELY_M, on their street when known.
        linked_places = {p for _, p in links}
        likely = 0
        for key, lat, lon, nstreet in self.stage.execute("SELECT key, lat, lon, nstreet FROM places"):
            if key in linked_places:
                continue
            la, lo = lat / SCALE, lon / SCALE
            cells = cells_around(la, lo, LIKELY_M)
            best = None
            for r in db.execute(f"SELECT id, street, lat, lon FROM addresses WHERE acell IN "
                                f"({','.join('?' * len(cells))})", cells):
                if nstreet and norm_street(r[1]) != nstreet:
                    continue
                d = metres(la, lo, r[2] / SCALE, r[3] / SCALE)
                if d <= LIKELY_M and (best is None or d < best[0]):
                    best = (d, r[0])
            if best:
                db.execute("INSERT INTO place_links VALUES (?,?,?)", (best[1], key, "likely"))
                linked_places.add(key)
                likely += 1
        db.execute("CREATE INDEX place_links_address ON place_links (address)")
        db.execute("CREATE INDEX place_links_place ON place_links (place)")
        db.execute("INSERT INTO address_words (address_words) VALUES ('optimize')")
        bounds = db.execute("SELECT MIN(lat), MIN(lon), MAX(lat), MAX(lon) FROM addresses").fetchone()
        rows = sum(self.counts["rows"].values())
        counts = {"addresses": total, "source_rows": self.counts["rows"], "skipped": self.counts["skipped"],
                  "in_both_sources": both, "places_linked_by_address": len(links),
                  "places_linked_likely": likely}
        meta = {"format": BOOK_FORMAT, "version": str(BOOK_VERSION), "region_id": self.region_id,
                "region_name": self.region_name, "state": self.state, "built": built,
                "counts": json.dumps(counts, sort_keys=True),
                "merged": json.dumps({**merged, "rows_in": rows, "rows_out": total}, sort_keys=True),
                "bounds": ",".join(f"{v / SCALE:.6f}" for v in bounds) if bounds[0] is not None else "",
                "notice": notice or "Addresses and their positions only. Not for use as a mailing list.",
                "attribution": " ".join(s[3] for s in self.sources.values() if s[3])}
        db.executemany("INSERT INTO meta VALUES (?, ?)", sorted(meta.items()))
        db.executemany("INSERT INTO sources VALUES (?,?,?,?,?)", list(self.sources.values()))
        db.commit()
        db.execute("VACUUM")
        db.close()
        self.stage.close()
        os.remove(self.path + ".stage")
        return {**counts, "merged": merged}
