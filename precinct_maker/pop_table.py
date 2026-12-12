"""The Project of Precincts kept inside a workspace: table `pop_precincts`, one row per mother precinct.

Import POP writes it. It is then used:
* when a precinct is added or split: the new piece gets the next unused POP number of its own
  barangay (0210A -> 0211A, 0212A ...) with that precinct's voters, spin-offs, cluster and voting center;
* by the checker: POP precincts not drawn yet, and drawn numbers that are not in the POP.

A merge keeps the merged-away precinct's row, marked MERGED_INTO = the precinct that took it in, with its voters
cleared (they are counted in that precinct). The number stays its barangay's: the next new precinct there takes it
(after any POP number that still has voters), and the Change number list offers it.

Counts only: no voter names (Data Privacy Act, RA 10173).
"""
import os
import re

from osgeo import gdal, ogr

TABLE = "pop_precincts"
TEXT_FIELDS = ("PRC_NO", "BRGY", "BRGY_CODE", "SPIN_OFFS", "CP_NO", "VC_NAME", "MERGED_INTO", "VC_SPINS")
# VC_SPINS: JSON {"0185C": {"vc": ..., "rv": n}} - established precincts of the row that vote at another school
# than the mother precinct (voting_centers.spins_of). Older tables have no such column: read as empty.
INT_FIELDS = ("POP_ORDER", "TOT_RV", "MALE_REG", "FEMALE_REG")
# POP_DATE (1.4.0, mixed POP): the report date (YYYY-MM-DD) of the POP the row comes from, "" when the file states none.
# Under a mixed POP a barangay that waits for a corrected POP keeps its rows from the earlier POP, with their own date.
# Not compared by the POP's digests (pop_import._row_set): the values are, not where they were read. Older tables have
# no such column: read as empty, and added by workspace.upgrade.
DATE_FIELDS = ("POP_DATE",)
FILL_FIELDS = ("SPIN_OFFS", "CP_NO", "TOT_RV", "MALE_REG", "FEMALE_REG", "VC_NAME")
MOTHER = re.compile(r"^(\d{4})A$")

ogr.UseExceptions()


def _key(code, name):
    """Same key as precincts.brgy_key: the PSGC code when there is one, else the barangay name."""
    code = "" if code is None else str(code).strip()
    return code if code and code != "NULL" else ("" if name is None else str(name).strip())


class Pop:
    def __init__(self, rows):
        self.rows = {r["PRC_NO"]: r for r in rows if r.get("PRC_NO")}
        self.by_brgy, self.names = {}, {}
        self.merged = {}   # mother number -> the precinct it was merged into (number kept for its barangay)
        for r in self.rows.values():
            m = MOTHER.match(r["PRC_NO"])
            if not m:
                continue
            k = _key(r.get("BRGY_CODE"), r.get("BRGY"))
            self.by_brgy.setdefault(k, []).append(int(m.group(1)))
            if r.get("MERGED_INTO"):
                self.merged[int(m.group(1))] = r["MERGED_INTO"]
            self.names[k] = r.get("BRGY") or k
        for nums in self.by_brgy.values():
            nums.sort()

    def __bool__(self):
        return bool(self.rows)

    def numbers(self, key):
        """Every POP mother number of this barangay, merged ones included (they stay the barangay's)."""
        return self.by_brgy.get(key, [])

    def active(self, key):
        """The barangay's POP numbers that still have their own voters (not merged into another precinct)."""
        return [n for n in self.numbers(key) if n not in self.merged]

    def free(self, key, used):
        """Lowest POP mother number of this barangay that no precinct uses yet, e.g. '0211A' (or None).
        A number that still has its POP voters comes first; then a number merged away earlier."""
        nums = self.active(key) + [n for n in self.numbers(key) if n in self.merged]
        return next((f"{n:04d}A" for n in nums if n not in used), None)

    def values(self, prc_no):
        """Field values to fill on a precinct with this number (only those the POP has). None for a merged
        number: its voters are counted in the precinct it was merged into."""
        r = self.rows.get(prc_no) or {}
        if r.get("MERGED_INTO"):
            return {}
        return {k: r[k] for k in FILL_FIELDS if r.get(k) not in (None, "")}

    def date_of(self, key):
        """The POP date of barangay `key`'s rows (YYYY-MM-DD, the one most of them have), "" when none is known."""
        dates = [r.get("POP_DATE") or "" for r in self.rows.values() if _key(r.get("BRGY_CODE"), r.get("BRGY")) == key]
        dates = [d for d in dates if d]
        return max(set(dates), key=dates.count) if dates else ""

    def top(self):
        """Highest mother number in the POP (0 when empty)."""
        return max((n for nums in self.by_brgy.values() for n in nums), default=0)

    def owner(self, n):
        """Barangay key that has mother number n in the POP (or None)."""
        return next((k for k, nums in self.by_brgy.items() if n in nums), None)


def load(gpkg):
    """The POP stored in this workspace, or an empty Pop when Import POP was never run."""
    if not gpkg or not os.path.exists(gpkg):
        return Pop([])
    ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR | gdal.OF_READONLY)
    lyr = ds.GetLayerByName(TABLE) if ds else None
    rows = []
    if lyr is not None:
        # The command box's live line reads the POP as the EO types, so this must stay fast: each field's position and
        # reader are looked up once (GetField by name was 5x slower). Same values as GetField: None when unset/null.
        defn = lyr.GetLayerDefn()
        cols = []
        for k in TEXT_FIELDS + INT_FIELDS + DATE_FIELDS:
            i = defn.GetFieldIndex(k)
            if i < 0:
                continue
            fd = defn.GetFieldDefn(i)
            if fd.GetType() == ogr.OFTString:
                cols.append((k, i, ogr.Feature.GetFieldAsString))
            elif fd.GetType() == ogr.OFTInteger and fd.GetSubType() == ogr.OFSTNone:
                cols.append((k, i, ogr.Feature.GetFieldAsInteger))
            else:
                cols.append((k, i, ogr.Feature.GetField))
        for f in lyr:
            row = dict.fromkeys(TEXT_FIELDS + INT_FIELDS + DATE_FIELDS)   # same keys whatever columns the table has
            row.update({k: get(f, i) if f.IsFieldSetAndNotNull(i) else None for k, i, get in cols})
            rows.append(row)
    ds = None
    return Pop(rows)


def store(gpkg, rows):
    """Replace the workspace's POP table with rows (dicts with TEXT_FIELDS / INT_FIELDS / DATE_FIELDS keys)."""
    ds = ogr.Open(gpkg, 1)
    try:
        if ds.GetLayerByName(TABLE) is not None:
            ds.DeleteLayer(TABLE)
        lyr = ds.CreateLayer(TABLE, None, ogr.wkbNone, options=["FID=fid"])
        for name in TEXT_FIELDS + DATE_FIELDS:
            lyr.CreateField(ogr.FieldDefn(name, ogr.OFTString))
        for name in INT_FIELDS:
            lyr.CreateField(ogr.FieldDefn(name, ogr.OFTInteger))
        lyr.StartTransaction()
        for r in rows:
            f = ogr.Feature(lyr.GetLayerDefn())
            for k in TEXT_FIELDS + INT_FIELDS + DATE_FIELDS:
                if r.get(k) not in (None, ""):
                    f.SetField(k, r[k])
            lyr.CreateFeature(f)
        lyr.CommitTransaction()
    finally:
        ds = None
    return len(rows)


def add_date_column(gpkg, date=""):
    """The map-file upgrade of 1.4.0 (workspace.upgrade): a POP table without POP_DATE gets the column, every row
    filled with `date` (the date the information table records for the stored POP, pop_date; "" when none). Returns
    True when the column was added. Nothing else changes; no table, nothing added."""
    ds = ogr.Open(gpkg, 1)
    try:
        lyr = ds.GetLayerByName(TABLE) if ds is not None else None
        if lyr is None or lyr.GetLayerDefn().GetFieldIndex("POP_DATE") >= 0:
            return False
        lyr.CreateField(ogr.FieldDefn("POP_DATE", ogr.OFTString))
        if date:
            lyr.StartTransaction()
            for f in lyr:
                f.SetField("POP_DATE", date)
                lyr.SetFeature(f)
            lyr.CommitTransaction()
        return True
    finally:
        lyr = ds = None


def set_dates(gpkg, rows):
    """The stored rows take the POP_DATE of `rows` (the same POP read from another file: only the date it states is
    new). Nothing else changes, and nothing is written when they have it already. Returns how many changed."""
    want = {r["PRC_NO"]: r.get("POP_DATE") or None for r in rows if r.get("PRC_NO")}
    have = {no: r.get("POP_DATE") or None for no, r in load(gpkg).rows.items()}
    diff = {no: d for no, d in want.items() if no in have and have[no] != d}
    if not diff:
        return 0
    ds = ogr.Open(gpkg, 1)
    try:
        lyr = ds.GetLayerByName(TABLE)
        if lyr.GetLayerDefn().GetFieldIndex("POP_DATE") < 0:
            lyr.CreateField(ogr.FieldDefn("POP_DATE", ogr.OFTString))
        lyr.StartTransaction()
        for f in lyr:
            no = f.GetField("PRC_NO")
            if no in diff:
                if diff[no]:
                    f.SetField("POP_DATE", diff[no])
                else:
                    f.SetFieldNull("POP_DATE")
                lyr.SetFeature(f)
        lyr.CommitTransaction()
    finally:
        lyr = ds = None
    return len(diff)


def ranges(nums):
    """[210, 211, 212, 215] -> '0210A-0212A, 0215A'."""
    out, start, prev = [], None, None
    for n in sorted(nums) + [None]:
        if start is None:
            start = prev = n
        elif n is not None and n == prev + 1:
            prev = n
        else:
            out.append(f"{start:04d}A" if start == prev else f"{start:04d}A–{prev:04d}A")
            start = prev = n
    return ", ".join(out)
