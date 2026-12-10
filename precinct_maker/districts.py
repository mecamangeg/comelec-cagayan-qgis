"""Legislative districts (Question 14, the PES, 10 Dec 2026): each city/municipality's district, and for a city split
between districts (Manila, Quezon City, Davao City and 10 more) each barangay's.

From Wikipedia's articles on the legislative districts of the Philippines, read on 10 Dec 2026; the articles are under
CC BY-SA 4.0, and data/legislative_districts_sources.csv lists each one read. Codes are those of the barangay maps
(OCHA COD-AB, PSGC-style: PH + 7 digits for a town, 10 for a barangay). It is not an official list: the EO checks
it, and a district the EO types always wins. docs/districts/ says how the table was made.
"""
import csv
import os

from .inputs import parse_code, town_code

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "legislative_districts.csv")
AS_OF = "10 December 2026"
ATTRIBUTION = (f"Legislative districts from Wikipedia's articles on the legislative districts of the Philippines, "
               f"read {AS_OF} (CC BY-SA 4.0)")
SPLIT, NONE = "split", "none"

_TABLE = None


def _table():
    """({town code: row}, {barangay code: row}), read once."""
    global _TABLE
    if _TABLE is None:
        towns, brgys = {}, {}
        with open(PATH, encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                (towns if row["level"] == "town" else brgys)[row["psgc"]] = row
        _TABLE = towns, brgys
    return _TABLE


def town(code):
    """The town's row ({"district", "note", "name", "province", "source"}), or None when the code is not in the
    table. district is "" when note is SPLIT (each barangay has its own) or NONE (the Special Geographic Area)."""
    key = town_code(code)
    return _table()[0].get(key) if key else None


def town_district(code):
    """The district of a whole town ("3rd Legislative District"), or "" (not in the table, split, or none)."""
    row = town(code)
    return row["district"] if row else ""


def is_split(code):
    row = town(code)
    return bool(row) and row["note"] == SPLIT


def split_count(code):
    """How many districts a split town's barangays are in (Manila: 6); 0 when the town is not split."""
    key = town_code(code)
    if not key or not is_split(key):
        return 0
    return len({r["district"] for c, r in _table()[1].items() if c.startswith(key)})


def barangay_district(code, town_code_=None):
    """A barangay's district: its own when its town is split, else its town's; "" when unknown."""
    key, level = parse_code(code)
    if key and level == 10:
        row = _table()[1].get(key)
        if row:
            return row["district"]
        return town_district(key[:9])
    return town_district(town_code_) if town_code_ else ""
