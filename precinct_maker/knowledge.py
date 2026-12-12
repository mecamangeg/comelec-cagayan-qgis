"""Map knowledge for the AI companion's chat (PES, 4 Dec 2026): answers about the map are measured, never guessed.
Read-only: nothing here changes a workspace or the knowledge file (build() writes a new file only).

Two sources, and every answer names the ones it used:
  * the workspace open in QGIS (live): the city/municipality, its barangays and their POP voters, the precincts as
    drawn now (unsaved drawing included), the voting centers, sitios/puroks;
  * the map knowledge file (Cagayan_Map_Knowledge.gpkg), built once on the PES office computer by build() from the
    four shapefiles of the COMELEC QGIS training data: Cagayan's towns and barangays (Cagayan_Mun.shp,
    Cagayan_Brgy.shp: HDX/PSA boundaries, not technical descriptions), OpenStreetMap roads with type, surface and
    bridges (Cagayan_Roads.shp), and DepEd's school list (phl_schp_deped.shp: elementary schools pinned by GPS in
    2009-2012; high schools, private schools and many others are absent); and, when the folder is given, the 2026
    BSKE Project of Precincts COMELEC published for each of Cagayan's 29 towns (cagayan-precinct/pop: counts and
    voting centers only, no names).

  build(out, sources, bbox=None) -> counts    sources: {"municipalities"|"barangays"|"roads"|"schools": .shp path,
                                              "pop": folder of the published POPs (optional)}
  find_shapefiles(*folders) -> sources        the training data folder (and cagayan-precinct), searched by file name
  path() / set_path(p) / status(p=None)       the file the setting names, and what is in it

Lookups. Each returns a JSON-ready dict with "sources" (what it read) and "notes" (the limits to say); areas and
distances are measured in the workspace's metric CRS, as straight lines, never by road:
  town()                                      the open city/municipality
  barangay(name)                              one barangay (of another town too, from the knowledge file)
  precinct(no)                                one precinct as drawn now (or the POP's, when not drawn yet)
  schools(near=None, brgy=None, within_m=2000, limit=10)
  roads(name=None, brgy=None, near=None, limit=15)
  where(lon, lat)                             what is at a point
  distance(a, b)                              straight line between two places
  find(text, limit=10)                        every kind of name
  pop_figures(town=None, brgy=None)           the published 2026 BSKE POP: Cagayan's towns, one town's barangays,
                                              or one barangay's precincts (any town)
  sources()                                   the data and its limits
  fact_sheet()                                a short text about the open town, for the chat's prompt
A place (near=, a, b) is a precinct number ("0213A"), a barangay, a voting center, a DepEd school (name or id), a
town, or a point [lon, lat].
"""
import csv
import datetime
import difflib
import math
import os
import re
import sqlite3
import unicodedata

from osgeo import ogr, osr
from qgis.core import (QgsCoordinateTransform, QgsFeatureRequest, QgsGeometry, QgsPointXY, QgsProject, QgsSettings,
                       QgsVectorLayer, QgsWkbTypes)

from . import finetune as F
from . import locks as L
from . import pop_table as POP
from . import precincts as P
from . import workspace as W

ogr.UseExceptions()
osr.UseExceptions()

SETTING = "precinct_maker/ai_companion/knowledge"
FILE_NAME = "Cagayan_Map_Knowledge.gpkg"
SHAPEFILES = {"municipalities": "Cagayan_Mun.shp", "barangays": "Cagayan_Brgy.shp", "roads": "Cagayan_Roads.shp",
              "schools": "phl_schp_deped.shp"}
PROVINCE = "Cagayan"
META = "knowledge_meta"
POP_INDEX = "_index.csv"      # the published POPs' list (cagayan-precinct/pop, made by scripts/pop_to_csv.py)
VERSION = "1"
MEASURE_EPSG = 32651          # UTM 51N: lengths stored in the file (Cagayan lies in zone 51)

SRC_WS = "the workspace (POP voters; precincts as drawn now)"
SRC_BOUNDS = "the barangay and town boundaries of the training data (HDX/PSA; not technical descriptions)"
SRC_ROADS = "OpenStreetMap roads (Cagayan_Roads.shp)"
SRC_DEPED = "DepEd's school list (phl_schp_deped.shp, GPS pinning 2009-2012)"
NOTE_DEPED = ("DepEd's list has elementary schools only, pinned in 2009-2012: high schools, private schools and "
              "many others are not in it, and a few pins are off.")
NOTE_ROADS = "OpenStreetMap roads are drawn by volunteers: most have no name, surface or width recorded."
NOTE_LINE = "Distances are straight lines, not by road."
NOTE_NO_FILE = ("The map knowledge file is not set on this computer (AI companion settings, Map knowledge): DepEd "
                "schools, road types and neighbouring towns are not available.")
NOTE_BOUNDS = "Barangay boundaries are the training data's (HDX/PSA), not the technical descriptions."
SRC_POP = "COMELEC's published 2026 BSKE Project of Precincts (POP) of each town"
NOTE_POP = ("The published POP is COMELEC's for the 2026 BSKE; the workspace's own POP is the one its EO imported, "
            "and its precincts may since have been split, merged or renumbered.")
NOTE_NO_POP = "The published POPs are not in the map knowledge file on this computer."
NOTE_SPINS = ("The workspace's POP keeps each spin-off (0215B) in its mother precinct's row (0215A, spin_offs) with "
              "their voters together: precincts_in_pop counts the mother precincts, all_precincts_in_pop adds the "
              "spin-offs, as the published POP lists them. Fewer rows than the published POP is not a missing "
              "precinct.")

# OpenStreetMap's road types, in words for an EO
TYPE_WORDS = {
    "trunk": "national highway", "trunk_link": "national highway", "primary": "primary road",
    "primary_link": "primary road", "secondary": "secondary road", "secondary_link": "secondary road",
    "tertiary": "tertiary road", "tertiary_link": "tertiary road", "unclassified": "minor road",
    "residential": "residential street", "living_street": "residential street", "pedestrian": "residential street",
    "service": "service road (driveway, compound)", "track": "farm or dirt track", "path": "path",
    "footway": "footway", "steps": "footway", "corridor": "footway", "construction": "road under construction",
    "proposed": "proposed road"}
TYPE_ORDER = ("national highway", "primary road", "secondary road", "tertiary road", "minor road",
              "residential street", "service road (driveway, compound)", "farm or dirt track", "path", "footway",
              "road under construction", "proposed road", "other")
PRECINCT_NO = re.compile(r"^\s*0*(\d{1,4})\s*([A-Za-z]?)\s*$")


# ------------------------------------------------------------------------------------------ building the file
def find_shapefiles(*folders):
    """{role: path} of the four shapefiles under `folders` (the COMELEC QGIS training data), found by file name;
    "pop": the folder of the published POPs (_index.csv and POP_<town>.csv, cagayan-precinct/pop) when one is there."""
    found = {}
    want = {name.lower(): role for role, name in SHAPEFILES.items()}
    for folder in folders:
        for root, dirs, files in os.walk(folder):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
            for name in files:
                role = want.get(name.lower())
                if role and role not in found:
                    found[role] = os.path.join(root, name)
            if "pop" not in found and POP_INDEX in files and any(n.startswith("POP_") for n in files):
                found["pop"] = root
    missing = [SHAPEFILES[r] for r in SHAPEFILES if r not in found]
    if missing:
        raise ValueError(f"Not found in {', '.join(folders)}: {', '.join(missing)}")
    return found


def _read_csv(p):
    with open(p, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _pop_tables(ds, folder):
    """The published POP of every town (cagayan-precinct/pop, made by pop_to_csv.py): tables pop_towns and pop."""
    index = _read_csv(os.path.join(folder, POP_INDEX))
    towns = ds.CreateLayer("pop_towns", None, ogr.wkbNone, options=["FID=fid"])
    cols = (("TOWN", "City/Municipality", ogr.OFTString), ("BARANGAYS", "Barangays", ogr.OFTInteger),
            ("PRECINCTS", "Established precincts", ogr.OFTInteger),
            ("CLUSTERS", "Clustered precincts", ogr.OFTInteger),
            ("VOTERS", "Registered voters (barangay)", ogr.OFTInteger),
            ("REPORT_DATE", "POP report date", ogr.OFTString),
            ("URL", "Published at", ogr.OFTString), ("FILE", "File", ogr.OFTString))
    for name, _src, typ in cols:
        towns.CreateField(ogr.FieldDefn(name, typ))
    rows = ds.CreateLayer("pop", None, ogr.wkbNone, options=["FID=fid"])
    pcols = (("TOWN", None, ogr.OFTString), ("BRGY", "Barangay", ogr.OFTString),
             ("BRGY_PSGC", "Barangay PSGC", ogr.OFTString), ("PRC_NO", "Established Precinct No.", ogr.OFTString),
             ("CP_NO", "Clustered Precinct No.", ogr.OFTString), ("VOTERS", "Registered Voters", ogr.OFTInteger),
             ("VC_NAME", "Voting Center", ogr.OFTString), ("SK_PRC_NO", "SK Precinct No.", ogr.OFTString),
             ("SK_VOTERS", "SK Registered Voters", ogr.OFTInteger))
    for name, _src, typ in pcols:
        rows.CreateField(ogr.FieldDefn(name, typ))
    n = 0
    ds.StartTransaction()                   # one transaction for the file (GeoPackage: per dataset)
    for t in index:
        f = ogr.Feature(towns.GetLayerDefn())
        for name, src, typ in cols:
            v = t.get(src)
            if v not in (None, ""):
                f.SetField(name, _int(v) if typ == ogr.OFTInteger else v.strip())
        towns.CreateFeature(f)
        p = os.path.join(folder, t.get("File") or "")
        if not os.path.isfile(p):
            continue
        for r in _read_csv(p):
            f = ogr.Feature(rows.GetLayerDefn())
            f.SetField("TOWN", t.get("City/Municipality", "").strip())
            for name, src, typ in pcols[1:]:
                v = r.get(src)
                if v not in (None, ""):
                    f.SetField(name, _int(v) if typ == ogr.OFTInteger else v.strip())
            rows.CreateFeature(f)
            n += 1
    ds.CommitTransaction()
    return n


def _srs(epsg):
    s = osr.SpatialReference()
    s.ImportFromEPSG(epsg)
    s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return s


def _val(f, name):
    i = f.GetFieldIndex(name)
    if i < 0 or not f.IsFieldSetAndNotNull(i):
        return None
    v = f.GetField(i)
    return v.strip() if isinstance(v, str) else v


def _int(v):
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


def _layer(ds, name, geom, fields):
    lyr = ds.CreateLayer(name, _srs(4326), geom, options=["FID=fid", "SPATIAL_INDEX=YES"])
    for fname, ftype in fields:
        lyr.CreateField(ogr.FieldDefn(fname, ftype))
    return lyr


def _copy(src, dst, fields, geom_fn, keep=None, more_fields=None):
    """Copy features from `src` to `dst`: fields {out: src field name, or callable(feature)}; geom_fn(g) -> the
    geometry to write; keep(f, g) -> bool; more_fields(f, g) -> {field: value}. Returns how many were written."""
    n = 0
    dst.StartTransaction()
    for f in src:
        g = f.GetGeometryRef()
        if g is None:
            continue
        g = geom_fn(g.Clone())
        if g is None or (keep is not None and not keep(f, g)):
            continue
        out = ogr.Feature(dst.GetLayerDefn())
        for name, how in fields.items():
            v = how(f) if callable(how) else _val(f, how)
            if v is not None:
                out.SetField(name, v)
        if more_fields is not None:
            for name, v in more_fields(f, g).items():
                if v is not None:
                    out.SetField(name, v)
        out.SetGeometry(g)
        dst.CreateFeature(out)
        n += 1
    dst.CommitTransaction()
    return n


def build(out, sources, bbox=None, progress=None):
    """Write the map knowledge file `out` (replacing it) from the four shapefiles: only what lies in Cagayan (and in
    `bbox`, lon/lat xmin, ymin, xmax, ymax, when given: the tests). Returns {"municipalities": n, "barangays": n,
    "roads": n, "schools": n}."""
    def say(text):
        if progress is not None:
            progress(text)
    for role in SHAPEFILES:
        if role not in sources or not os.path.exists(sources[role]):
            raise ValueError(f"The {SHAPEFILES[role]} file is missing")
    if sources.get("pop") and not os.path.isfile(os.path.join(sources["pop"], POP_INDEX)):
        raise ValueError(f"No {POP_INDEX} in {sources['pop']}: not a folder of published POPs")
    tmp = out + ".part.gpkg"      # a GeoPackage's name ends in .gpkg (GDAL warns otherwise)
    if os.path.exists(tmp):
        os.remove(tmp)
    to_m = osr.CoordinateTransformation(_srs(4326), _srs(MEASURE_EPSG))
    box = None
    if bbox:
        ring = ogr.Geometry(ogr.wkbLinearRing)
        x0, y0, x1, y1 = bbox
        for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)):
            ring.AddPoint_2D(x, y)
        box = ogr.Geometry(ogr.wkbPolygon)
        box.AddGeometry(ring)
    ds = ogr.GetDriverByName("GPKG").CreateDataSource(tmp)
    counts = {}
    S = ogr.OFTString

    def flat(fn):
        def go(g):
            g.FlattenTo2D()
            return fn(g)
        return go

    def inside_box(_f, g):
        return box is None or g.Intersects(box)

    # towns, and the province's outline (which schools stand in it)
    say("Towns ...")
    src = ogr.Open(sources["municipalities"])
    sl = src.GetLayer()
    mun = _layer(ds, "municipalities", ogr.wkbMultiPolygon,
                 [("NAME", S), ("PSGC", S), ("PROVINCE", S), ("AREA_KM2", ogr.OFTReal)])
    counts["municipalities"] = _copy(sl, mun, {"NAME": "adm3_name", "PSGC": "adm3_pcode", "PROVINCE": "adm2_name",
                                               "AREA_KM2": "area_sqkm"}, flat(ogr.ForceToMultiPolygon), inside_box)
    province = None
    sl.ResetReading()
    for f in sl:
        g = f.GetGeometryRef()
        if g is not None:
            province = g.Clone() if province is None else province.Union(g)
    src = sl = None
    # barangays (kept in memory too: where each school stands)
    say("Barangays ...")
    src = ogr.Open(sources["barangays"])
    sl = src.GetLayer()
    brg = _layer(ds, "barangays", ogr.wkbMultiPolygon, [("NAME", S), ("PSGC", S), ("TOWN", S), ("TOWN_PSGC", S)])
    counts["barangays"] = _copy(sl, brg, {"NAME": "adm4_name", "PSGC": "adm4_pcode", "TOWN": "adm3_name",
                                          "TOWN_PSGC": "adm3_pcode"}, flat(ogr.ForceToMultiPolygon), inside_box)
    shapes = []
    sl.ResetReading()
    for f in sl:
        g = f.GetGeometryRef()
        if g is not None:
            g = g.Clone()
            shapes.append((g, g.GetEnvelope(), _val(f, "adm4_name"), _val(f, "adm4_pcode"), _val(f, "adm3_name"),
                           _val(f, "adm3_pcode")))
    src = sl = None

    def stands_in(g):
        x, y = g.GetX(), g.GetY()
        for shape, (ex0, ex1, ey0, ey1), name, code, town, tcode in shapes:
            if ex0 <= x <= ex1 and ey0 <= y <= ey1 and shape.Contains(g):
                return name, code, town, tcode
        return None, None, None, None
    # roads: Cagayan's only (the file has its neighbours' too)
    say("Roads ...")
    src = ogr.Open(sources["roads"])
    sl = src.GetLayer()
    if sl.GetLayerDefn().GetFieldIndex("adm2_name") >= 0:
        sl.SetAttributeFilter(f"adm2_name = '{PROVINCE}'")
    if box is not None:
        sl.SetSpatialFilter(box)
    rd = _layer(ds, "roads", ogr.wkbMultiLineString,
                [("OSM_ID", S), ("NAME", S), ("TYPE", S), ("SURFACE", S), ("LANES", S), ("WIDTH", S), ("ONEWAY", S),
                 ("BRIDGE", S), ("TOWN", S), ("TOWN_PSGC", S), ("BRGY", S), ("BRGY_PSGC", S),
                 ("LENGTH_M", ogr.OFTReal)])

    def length(_f, g):
        m = g.Clone()
        m.Transform(to_m)
        return {"LENGTH_M": round(m.Length(), 1)}
    counts["roads"] = _copy(sl, rd, {"OSM_ID": "id", "NAME": "name", "TYPE": "highway", "SURFACE": "surface",
                                     "LANES": "lanes", "WIDTH": "width", "ONEWAY": "oneway", "BRIDGE": "bridge",
                                     "TOWN": "adm3_name", "TOWN_PSGC": "adm3_pcode", "BRGY": "adm4_name",
                                     "BRGY_PSGC": "adm4_pcode"}, flat(ogr.ForceToMultiLineString), None, length)
    src = sl = None
    # DepEd schools standing in Cagayan, with the barangay they stand in (DepEd's own barangay field may differ)
    say("DepEd schools ...")
    src = ogr.Open(sources["schools"])
    sl = src.GetLayer()
    sl.SetSpatialFilter(box if box is not None else province)
    sc = _layer(ds, "schools", ogr.wkbPoint,
                [("DEPED_ID", ogr.OFTInteger), ("NAME", S), ("KIND", S), ("ENROLMENT", ogr.OFTInteger),
                 ("INST", ogr.OFTInteger), ("COLOR", S), ("DEPED_TOWN", S), ("DEPED_BRGY", S), ("DISTRICT", S),
                 ("DIVISION", S), ("GPS_SOURCE", S), ("TOWN", S), ("TOWN_PSGC", S), ("BRGY", S), ("BRGY_PSGC", S)])

    def point(g):
        g.FlattenTo2D()
        return g

    def in_province(_f, g):
        return (province is None or province.Intersects(g)) and (box is None or g.Intersects(box))

    def where_it_stands(_f, g):
        name, code, town, tcode = stands_in(g)
        return {"BRGY": name, "BRGY_PSGC": code, "TOWN": town, "TOWN_PSGC": tcode}
    counts["schools"] = _copy(sl, sc, {"DEPED_ID": lambda f: _int(_val(f, "ID")), "NAME": "School",
                                       "KIND": "Type_of_Sc", "ENROLMENT": lambda f: _int(_val(f, "Total_Enro")),
                                       "INST": lambda f: _int(_val(f, "Total_Inst")), "COLOR": "Color_Code",
                                       "DEPED_TOWN": "Municipali", "DEPED_BRGY": "Barangay", "DISTRICT": "District",
                                       "DIVISION": "Division", "GPS_SOURCE": "GPS_Source"}, point, in_province,
                              where_it_stands)
    src = sl = None
    if sources.get("pop"):
        say("Published POPs ...")
        counts["pop"] = _pop_tables(ds, sources["pop"])
    # what the file is
    meta = ds.CreateLayer(META, None, ogr.wkbNone, options=["FID=fid"])
    for k in ("KEY", "VALUE"):
        meta.CreateField(ogr.FieldDefn(k, S))
    rows = {"VERSION": VERSION, "BUILT": f"{datetime.datetime.now():%Y-%m-%d %H:%M}", "PROVINCE": PROVINCE,
            "BBOX": ",".join(str(v) for v in bbox) if bbox else ""}
    for role, p in sources.items():
        rows[f"SOURCE_{role.upper()}"] = os.path.basename(os.path.normpath(p))
    for role, n in counts.items():
        rows[f"COUNT_{role.upper()}"] = str(n)
    for k, v in rows.items():
        f = ogr.Feature(meta.GetLayerDefn())
        f.SetField("KEY", k)
        f.SetField("VALUE", v)
        meta.CreateFeature(f)
    meta = mun = brg = rd = sc = None
    ds = None
    _CACHE.clear()
    os.replace(tmp, out)
    say("Done")
    return counts


# ------------------------------------------------------------------------------------------ the file in QGIS
_CACHE = {}


def path():
    """The map knowledge file this computer uses ("" when none is set)."""
    v = QgsSettings().value(SETTING, "")
    return "" if v is None else str(v)


def set_path(p):
    QgsSettings().setValue(SETTING, p or "")
    _CACHE.clear()


def _read_meta(p):
    try:
        con = sqlite3.connect(W.ro_uri(p), uri=True)
        try:
            return dict(con.execute(f'SELECT "KEY", "VALUE" FROM "{META}"').fetchall())   # nosec B608 - a fixed name
        finally:
            con.close()
    except sqlite3.Error:
        return {}


def status(p=None):
    """{"path", "ok", "built", "counts", "message"}: what the knowledge file holds, in words for the settings."""
    p = path() if p is None else p
    if not p:
        return {"path": "", "ok": False, "built": "", "counts": {},
                "message": "Not set: the AI answers from the workspace only."}
    if not os.path.exists(p):
        return {"path": p, "ok": False, "built": "", "counts": {}, "message": f"Not found: {p}"}
    meta = _read_meta(p)
    if meta.get("VERSION") is None:
        return {"path": p, "ok": False, "built": "", "counts": {}, "message": "Not a map knowledge file."}
    counts = {r: _int(meta.get(f"COUNT_{r.upper()}")) or 0 for r in list(SHAPEFILES) + ["pop"]}
    pop = f", {counts['pop']:,} POP precincts" if counts["pop"] else ""
    return {"path": p, "ok": True, "built": meta.get("BUILT", ""), "counts": counts,
            "message": (f"{counts['municipalities']} towns, {counts['barangays']:,} barangays, {counts['roads']:,} "
                        f"road segments, {counts['schools']} DepEd schools{pop} (built {meta.get('BUILT', '?')})")}


def _ref(role):
    """The knowledge file's layer `role` (not added to the project), or None when there is no file."""
    p = path()
    if not p or not os.path.exists(p):
        return None
    key = (p, os.path.getmtime(p))
    if _CACHE.get("key") != key:
        _CACHE.clear()
        _CACHE["key"] = key
    if role not in _CACHE:
        lyr = QgsVectorLayer(f"{p}|layername={role}", f"knowledge {role}", "ogr")
        _CACHE[role] = lyr if lyr.isValid() else None
    return _CACHE[role]


def _sql(query, args=()):
    p = path()
    if not p or not os.path.exists(p):
        return []
    con = sqlite3.connect(W.ro_uri(p), uri=True)
    try:
        return con.execute(query, args).fetchall()
    finally:
        con.close()


# ------------------------------------------------------------------------------------------ helpers
_txt = P._txt


def _ws():
    ws = W.Workspace.from_project()
    if ws is None or not ws.gpkg:
        raise ValueError("No workspace is open in QGIS")
    if not ws.is_complete():
        raise ValueError("The workspace open in QGIS is missing some of its layers: open it again (1 Setup)")
    return ws


def _norm(s):
    s = unicodedata.normalize("NFKD", _txt(s)).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\b(brgy|bgy|barangay)\b\.?", " ", s)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def _n(v):
    try:
        return int(v) if _txt(v) != "" else None
    except (TypeError, ValueError):
        return None


def _pop_counts(pop, keys):
    """(mother precincts, spin-offs) in the workspace's POP for these barangay keys. A spin-off (0215B) stays in its
    mother's row (SPIN_OFFS); a number merged into another precinct is left out."""
    mothers = spins = 0
    for k in keys:
        for n in pop.active(k):
            mothers += 1
            spins += len(P.split_list((pop.rows.get(f"{n:04d}A") or {}).get("SPIN_OFFS")))
    return mothers, spins


def _new_number(ws, pop, key):
    """The number a new mother precinct of this barangay gets now (a new precinct or 3. Split it, precincts.py): its
    lowest POP number no precinct uses, else the town's next after the POP's highest and every number in use, never
    a number the POP gives another barangay (the AI once told an EO to take the next barangay's 0107A)."""
    if not pop:
        return None
    used = {P.mother_number(f["PRC_NO"]) for f in ws.precincts.getFeatures()} - {None}
    return pop.free(key, used) or f"{max(used | {pop.top()}) + 1:04d}A"


def _sexes(f):
    """(male, female) registered voters; (None, None) when the POP gave none (an import without them stores 0, 0)."""
    m, w = _n(f["MALE_REG"]), _n(f["FEMALE_REG"])
    return (None, None) if not m and not w else (m, w)


def _km(m):
    return round(m / 1000.0, 2)


class _Ruler:
    """Measures in the workspace's metric CRS (as the rest of the add-on does)."""

    def __init__(self, ws):
        self.dst = ws.measure_crs
        self._tr = {}

    def m(self, g, crs):
        key = crs.authid() or crs.toWkt()
        tr = self._tr.get(key)
        if tr is None:
            tr = self._tr[key] = QgsCoordinateTransform(crs, self.dst, QgsProject.instance())
        g = QgsGeometry(g)
        g.transform(tr)
        return g

    def area_km2(self, g, crs):
        return round(self.m(g, crs).area() / 1e6, 3)

    def dist(self, a, ca, b, cb):
        return self.m(a, ca).distance(self.m(b, cb))

    def shared(self, a, ca, b, cb):
        """Metres of outline two areas share (each outline inside a 1 m band of the other; the shorter)."""
        ga, gb = self.m(a, ca), self.m(b, cb)

        def along(x, y):
            return x.convertToType(QgsWkbTypes.GeometryType.LineGeometry, True).intersection(y.buffer(1.0, 4)).length()
        return min(along(ga, gb), along(gb, ga))


def _ll(g):
    p = g.pointOnSurface().asPoint() if g.type() == QgsWkbTypes.GeometryType.PolygonGeometry else g.centroid().asPoint()
    return [round(p.x(), 6), round(p.y(), 6)]


def _brgy_rows(ws):
    return sorted(ws.barangays.getFeatures(), key=lambda b: (_n(b["POP_ORDER"]) or 10 ** 6, _txt(b["BRGY"])))


def _choose(name, items, what, where=""):
    """The item named `name` among items [(display name, item)]: the same name (spelling, accents and "Brgy." aside),
    else the only one containing it, else the only close spelling. ValueError, with the candidates, otherwise."""
    n = _norm(name)
    if not n:
        raise ValueError(f"Give the {what}'s name")
    same = [it for d, it in items if _norm(d) == n]
    if same:
        return same[0]
    part = [(d, it) for d, it in items if n in _norm(d)]
    if len(part) == 1:
        return part[0][1]
    if part:
        names = sorted({d for d, _ in part})
        if len(names) == 1:
            return part[0][1]
        raise ValueError(f"{name!r} matches {len(names)} {what}s{where}: {', '.join(names[:10])}. Which one?")
    norms = {_norm(d): (d, it) for d, it in items}
    close = difflib.get_close_matches(n, list(norms), n=4, cutoff=0.78)
    if len(close) == 1:
        return norms[close[0]][1]
    hint = f" Close: {', '.join(norms[c][0] for c in close)}." if close else ""
    raise ValueError(f"No {what} {name!r}{where}.{hint}")


def _sources(*items):
    out = []
    for s in items:
        if s and s not in out:
            out.append(s)
    return out


def _file_note(notes):
    if _ref("roads") is None and NOTE_NO_FILE not in notes:
        notes.append(NOTE_NO_FILE)
    return notes


def _type_word(t):
    return TYPE_WORDS.get(_txt(t), "other") if _txt(t) else "other"


def _km_by_type(pairs):
    """[(type, metres)] -> {word: km}, in TYPE_ORDER, only the types there."""
    sums = {}
    for t, m in pairs:
        w = _type_word(t)
        sums[w] = sums.get(w, 0.0) + (m or 0.0)
    return {w: _km(sums[w]) for w in TYPE_ORDER if sums.get(w)}


def _school_row(f, ruler=None, crs=None, from_g=None):
    g = f.geometry()
    p = g.asPoint()
    row = {"deped_id": _n(f["DEPED_ID"]), "name": _txt(f["NAME"]), "enrolment": _n(f["ENROLMENT"]),
           "total_inst": _n(f["INST"]), "kind": _txt(f["KIND"]), "gps": _txt(f["GPS_SOURCE"]),
           "stands_in": ", ".join(x for x in (_txt(f["BRGY"]), _txt(f["TOWN"])) if x) or "outside Cagayan's barangays",
           "lon": round(p.x(), 6), "lat": round(p.y(), 6)}
    deped = _txt(f["DEPED_BRGY"])
    if deped and _norm(deped) != _norm(f["BRGY"]):
        row["deped_brgy"] = deped.title()    # DepEd's own record names another barangay
    if ruler is not None and from_g is not None:
        row["distance_m"] = round(ruler.dist(g, crs, from_g[0], from_g[1]))
    return row


# ------------------------------------------------------------------------------------------ places
class _Place:
    def __init__(self, kind, name, geom, crs, **extra):
        self.kind, self.name, self.geom, self.crs, self.extra = kind, name, geom, crs, extra

    def point(self):
        if self.geom.type() == QgsWkbTypes.GeometryType.PointGeometry:
            return self.geom
        return self.geom.pointOnSurface()

    def as_dict(self):
        lon, lat = _ll(self.geom)
        return {"kind": self.kind, "name": self.name, "lon": lon, "lat": lat}


def _lonlat(spec):
    """(lon, lat) from [lon, lat], "lon, lat" (or lat, lon: Cagayan's longitudes are about 121-122 and its
    latitudes 17-20, so the order is plain), else None."""
    vals = None
    if isinstance(spec, (list, tuple)) and len(spec) == 2:
        vals = spec
    elif isinstance(spec, str) and re.fullmatch(r"\s*-?\d+(\.\d+)?\s*[, ]\s*-?\d+(\.\d+)?\s*", spec):
        vals = re.split(r"[,\s]+", spec.strip())
    if vals is None:
        return None
    try:
        a, b = float(vals[0]), float(vals[1])
    except (TypeError, ValueError):
        return None
    return (b, a) if 4 < a < 22 and 114 < b < 128 else (a, b)


def _precinct_no(text):
    m = PRECINCT_NO.match(_txt(text))
    return f"{int(m.group(1)):04d}{(m.group(2) or 'A').upper()}" if m else None


def _place(ws, spec):
    """The place `spec` names (see the module's description)."""
    if isinstance(spec, _Place):
        return spec
    if isinstance(spec, bool):
        raise ValueError("Give a place: a precinct number, a barangay, a voting center, a school, or [lon, lat]")
    ll = _lonlat(spec)
    crs = ws.precincts.crs()
    if ll is not None:
        return _Place("point", f"{ll[0]:.6f}, {ll[1]:.6f}", QgsGeometry.fromPointXY(QgsPointXY(*ll)), crs)
    if isinstance(spec, int):
        spec = str(spec)
    text = _txt(spec)
    no = _precinct_no(text) if len(text) <= 6 else None
    schools_lyr = _ref("schools")
    if no and not (text.isdigit() and len(text) == 6):
        f = next((f for f in ws.precincts.getFeatures() if _txt(f["PRC_NO"]).upper() == no), None)
        if f is not None and f.hasGeometry():
            return _Place("precinct", no, f.geometry(), crs, brgy=_txt(f["BRGY"]))
        raise ValueError(f"Precinct {no} is not drawn on the map")
    if text.isdigit() and schools_lyr is not None:
        req = QgsFeatureRequest().setFilterExpression(f'"DEPED_ID" = {int(text)}')
        f = next(iter(schools_lyr.getFeatures(req)), None)
        if f is not None:
            return _Place("school", _txt(f["NAME"]), f.geometry(), schools_lyr.crs(), deped_id=int(text))
    items = []
    for v in ws.voting_centers.getFeatures():
        if v.hasGeometry() and _txt(v["VC_NAME"]):
            items.append((_txt(v["VC_NAME"]), ("voting center", v, ws.voting_centers.crs())))
    for b in ws.barangays.getFeatures():
        items.append((_txt(b["BRGY"]), ("barangay", b, ws.barangays.crs())))
    if schools_lyr is not None:
        for s in schools_lyr.getFeatures():
            items.append((_txt(s["NAME"]), ("school", s, schools_lyr.crs())))
    towns = _ref("municipalities")
    if towns is not None:
        for t in towns.getFeatures():
            items.append((_txt(t["NAME"]), ("town", t, towns.crs())))
    kind, f, fcrs = _choose(text, items, "place", f" in {ws.citymun or 'this workspace'}")
    name = {"voting center": "VC_NAME", "barangay": "BRGY", "school": "NAME", "town": "NAME"}[kind]
    extra = {"deped_id": _n(f["DEPED_ID"])} if kind == "school" else {}
    return _Place(kind, _txt(f[name]), f.geometry(), fcrs, **extra)


# ---------------------------------------------------------------------------------------- roads and schools in an area
def _roads_in(ruler, area, crs):
    """[(name, type, metres inside, surface, bridge)] of the knowledge file's roads crossing `area`."""
    lyr = _ref("roads")
    if lyr is None:
        return []
    area_r = QgsGeometry(area)
    if lyr.crs() != crs:
        area_r.transform(QgsCoordinateTransform(crs, lyr.crs(), QgsProject.instance()))
    eng = QgsGeometry.createGeometryEngine(area_r.constGet())
    eng.prepareGeometry()
    out = []
    for f in lyr.getFeatures(QgsFeatureRequest(area_r.boundingBox())):
        g = f.geometry()
        if g.isEmpty() or not eng.intersects(g.constGet()):
            continue
        part = g.intersection(area_r)
        out.append((_txt(f["NAME"]), _txt(f["TYPE"]), ruler.m(part, lyr.crs()).length(), _txt(f["SURFACE"]),
                    _txt(f["BRIDGE"])))
    return out


def _roads_summary(rows, limit=15):
    named = {}
    for name, t, m, surface, _b in rows:
        if not name:
            continue
        r = named.setdefault(name, {"m": 0.0, "types": set(), "surfaces": set()})
        r["m"] += m
        r["types"].add(_type_word(t))
        if surface:
            r["surfaces"].add(surface)
    top = sorted(named.items(), key=lambda kv: -kv[1]["m"])
    return {"total_km": _km(sum(r[2] for r in rows)), "km_by_type": _km_by_type((r[1], r[2]) for r in rows),
            "named": [{"name": n, "km": _km(r["m"]), "type": ", ".join(sorted(r["types"])),
                       "surface": ", ".join(sorted(r["surfaces"])) or "not recorded"} for n, r in top[:limit]],
            "named_count": len(named), "unnamed_km": _km(sum(r[2] for r in rows if not r[0])),
            "bridges": sum(1 for r in rows if r[4] and r[4].lower() not in ("no", "0"))}


def _schools_in(ruler, area, crs, near_m=0.0):
    """DepEd schools inside `area`, and those within `near_m` of it outside (inside first, then nearest)."""
    lyr = _ref("schools")
    if lyr is None:
        return []
    out = []
    for s in lyr.getFeatures():
        d = ruler.dist(s.geometry(), lyr.crs(), area, crs)
        if d <= near_m:
            row = _school_row(s)
            row["inside"] = d == 0
            if d > 0:
                row["distance_m"] = round(d)
            out.append(row)
    return sorted(out, key=lambda r: (not r["inside"], r.get("distance_m", 0), r["name"]))


# ------------------------------------------------------------------------------------------ the lookups
def town():
    """The open city/municipality: its barangays (POP order), precincts drawn and in the POP, voters, voting centers,
    DepEd schools, roads by type, neighbouring towns."""
    ws = _ws()
    ruler = _Ruler(ws)
    meta = ws.meta
    code = meta.get("CM_CODE", "")
    aor = next(iter(ws.aor.getFeatures()), None)
    area = ruler.area_km2(aor.geometry(), ws.aor.crs()) if aor is not None and aor.hasGeometry() else None
    pop = POP.load(ws.gpkg)
    drawn = [f for f in ws.precincts.getFeatures() if _txt(f["PRC_NO"])]
    voters = [(_txt(f["PRC_NO"]), _n(f["TOT_RV"])) for f in drawn if _n(f["TOT_RV"]) is not None]
    rows = []
    for b in _brgy_rows(ws):
        key = P.brgy_key(b)
        mine = [f for f in drawn if P.brgy_key(f) == key]
        rows.append([_txt(b["BRGY"]), len(mine), len(pop.active(key)) if pop else _n(b["TOT_M_PRC"]),
                     _n(b["TOT_RV"])])
    mothers, spins = _pop_counts(pop, list(pop.by_brgy)) if pop else (None, None)
    notes, src = [NOTE_SPINS] if spins else [], [SRC_WS]
    out = {"town": ws.citymun, "psgc": code, "district": meta.get("DIST", ""), "province": meta.get("PROV", ""),
           "area_km2": area, "barangays": len(rows), "precincts_drawn": len(drawn),
           "precincts_in_pop": mothers, "spin_offs_in_pop": spins,
           "all_precincts_in_pop": None if mothers is None else mothers + spins,
           "voters": sum(r[3] or 0 for r in rows) or None,
           "largest_precinct": max(voters, key=lambda x: x[1]) if voters else None,
           "smallest_precinct": min(voters, key=lambda x: x[1]) if voters else None,
           "voting_centers": ws.voting_centers.featureCount(),
           "barangay_list": rows, "barangay_list_columns": ["barangay", "precincts drawn", "POP precincts", "voters"]}
    towns = _ref("municipalities")
    if towns is not None and aor is not None:
        g = QgsGeometry(aor.geometry())
        near = []
        for t in towns.getFeatures(QgsFeatureRequest(g.boundingBox().buffered(0.01))):
            if _txt(t["PSGC"]) == code:
                continue
            if ruler.dist(t.geometry(), towns.crs(), g, ws.aor.crs()) < 50:
                near.append(_txt(t["NAME"]))
        out["neighbouring_towns"] = sorted(near)
        src.append(SRC_BOUNDS)
    if _ref("schools") is not None:
        sc = _sql('SELECT "NAME", "BRGY" FROM schools WHERE "TOWN_PSGC" = ? ORDER BY "BRGY", "NAME"', (code,))
        out["deped_schools"] = len(sc)
        out["deped_school_list"] = [f"{n} ({b})" for n, b in sc[:40]]
        src.append(SRC_DEPED)
        notes.append(NOTE_DEPED)
    if _ref("roads") is not None:
        km = _sql('SELECT "TYPE", SUM("LENGTH_M") FROM roads WHERE "TOWN_PSGC" = ? GROUP BY "TYPE"', (code,))
        named = _sql('SELECT COUNT(DISTINCT "NAME") FROM roads WHERE "TOWN_PSGC" = ? AND "NAME" IS NOT NULL', (code,))
        bridges = _sql('SELECT COUNT(*) FROM roads WHERE "TOWN_PSGC" = ? AND "BRIDGE" IS NOT NULL AND "BRIDGE" '
                       '<> \'no\'', (code,))
        out["roads"] = {"total_km": _km(sum(m or 0 for _t, m in km)), "km_by_type": _km_by_type(km),
                        "named_roads": named[0][0] if named else 0, "bridge_segments": bridges[0][0] if bridges else 0}
        src.append(SRC_ROADS)
        notes.append(NOTE_ROADS)
    out["sources"] = _sources(*src)
    out["notes"] = _file_note(notes)
    return out


def _ws_barangay(ws, name):
    items = [(_txt(b["BRGY"]), b) for b in ws.barangays.getFeatures()]
    try:
        return _choose(name, items, "barangay", f" in {ws.citymun or 'this workspace'}")
    except ValueError as exc:
        if "Which one" in str(exc):
            raise
        return None


def barangay(name):
    """One barangay: PSGC, area, POP voters and precincts (drawn, and not drawn yet), voting centers, neighbouring
    barangays with the boundary they share, DepEd schools in it (and within 500 m), roads by type and by name,
    sitios/puroks. A barangay of another town: what the knowledge file has (boundary, neighbours, schools, roads)."""
    ws = _ws()
    ruler = _Ruler(ws)
    b = _ws_barangay(ws, name)
    if b is None:
        return _other_barangay(ws, ruler, name)
    crs = ws.barangays.crs()
    g = b.geometry()
    key = P.brgy_key(b)
    final = L.numbers(ws)
    pop = POP.load(ws.gpkg)
    prc = sorted((f for f in ws.precincts.getFeatures() if P.brgy_key(f) == key), key=lambda f: _txt(f["PRC_NO"]))
    drawn = {_txt(f["PRC_NO"]).upper() for f in prc}
    not_drawn = []
    for n in (pop.active(key) if pop else []):
        no = f"{n:04d}A"
        if no not in drawn:
            not_drawn.append([no, _n(pop.rows.get(no, {}).get("TOT_RV"))])
    vcs = []
    used = {_txt(f["VC_NAME"]).upper() for f in prc if _txt(f["VC_NAME"])}
    for v in ws.voting_centers.getFeatures():
        inside = v.hasGeometry() and g.contains(v.geometry())
        if v.hasGeometry() and (P.brgy_key(v) == key or inside or _txt(v["VC_NAME"]).upper() in used):
            name = _txt(v["VC_NAME"])
            vcs.append({"name": name, "precincts": _n(v["TOT_PRC"]) or None, "voters": _n(v["TOT_RV"]) or None,
                        "precincts_of_this_barangay": [_txt(f["PRC_NO"]) for f in prc
                                                       if _txt(f["VC_NAME"]).upper() == name.upper()],
                        "inside_barangay": bool(inside), "lon": _ll(v.geometry())[0], "lat": _ll(v.geometry())[1]})
    neighbours = []
    box = g.boundingBox().buffered(0.0005)
    for o in ws.barangays.getFeatures(QgsFeatureRequest(box)):
        if o.id() != b.id():
            m = ruler.shared(g, crs, o.geometry(), crs)
            if m >= 2:
                neighbours.append({"name": _txt(o["BRGY"]), "town": ws.citymun, "shared_m": round(m)})
    mothers, spins = _pop_counts(pop, [key]) if pop else (_n(b["TOT_M_PRC"]), None)
    src, notes = [SRC_WS, SRC_BOUNDS], [NOTE_BOUNDS] + ([NOTE_SPINS] if spins else [])
    others = _ref("barangays")
    if others is not None:
        code = ws.meta.get("CM_CODE", "")
        for o in others.getFeatures(QgsFeatureRequest(box)):
            if _txt(o["TOWN_PSGC"]) == code:
                continue
            m = ruler.shared(g, crs, o.geometry(), others.crs())
            if m >= 2:
                neighbours.append({"name": _txt(o["NAME"]), "town": _txt(o["TOWN"]), "shared_m": round(m)})
    out = {"barangay": _txt(b["BRGY"]), "town": ws.citymun, "psgc": _txt(b["BRGY_CODE"]),
           "area_km2": ruler.area_km2(g, crs), "centre": _ll(g), "voters": _n(b["TOT_RV"]),
           "male": _sexes(b)[0], "female": _sexes(b)[1],
           "precincts_in_pop": mothers, "spin_offs_in_pop": spins,
           "all_precincts_in_pop": None if mothers is None or spins is None else mothers + spins,
           "precincts": [{"no": _txt(f["PRC_NO"]), "voters": _n(f["TOT_RV"]), "voting_center": _txt(f["VC_NAME"]),
                          "area_km2": ruler.area_km2(f.geometry(), ws.precincts.crs()) if f.hasGeometry() else None,
                          "spin_offs": P.split_list(f["SPIN_OFFS"]),
                          "final": _txt(f["PRC_NO"]).upper() in final} for f in prc],
           "pop_not_drawn": not_drawn, "new_precinct_number": _new_number(ws, pop, key), "voting_centers": vcs,
           "neighbours": sorted(neighbours, key=lambda x: -x["shared_m"]),
           "places": sorted(_txt(p["NAME"]) for p in ws.places.getFeatures()
                            if P.brgy_key(p) == key and _txt(p["NAME"]))}
    if _ref("schools") is not None:
        out["deped_schools"] = _schools_in(ruler, g, crs, near_m=500)
        src.append(SRC_DEPED)
        notes.append(NOTE_DEPED)
    if _ref("roads") is not None:
        out["roads"] = _roads_summary(_roads_in(ruler, g, crs))
        src.append(SRC_ROADS)
        notes.append(NOTE_ROADS)
    out["sources"] = _sources(*src)
    out["notes"] = _file_note(notes)
    return out


def _other_barangay(ws, ruler, name):
    lyr = _ref("barangays")
    if lyr is None:
        raise ValueError(f"No barangay {name!r} in {ws.citymun or 'this workspace'}")
    feats = list(lyr.getFeatures())
    items = [(f"{_txt(f['NAME'])} ({_txt(f['TOWN'])})", f) for f in feats] + [(_txt(f["NAME"]), f) for f in feats]
    b = _choose(name, items, "barangay", " in Cagayan")
    crs, g = lyr.crs(), b.geometry()
    neighbours = []
    for o in lyr.getFeatures(QgsFeatureRequest(g.boundingBox().buffered(0.0005))):
        if o.id() != b.id():
            m = ruler.shared(g, crs, o.geometry(), crs)
            if m >= 2:
                neighbours.append({"name": _txt(o["NAME"]), "town": _txt(o["TOWN"]), "shared_m": round(m)})
    out = {"barangay": _txt(b["NAME"]), "town": _txt(b["TOWN"]), "psgc": _txt(b["PSGC"]),
           "area_km2": ruler.area_km2(g, crs), "centre": _ll(g),
           "neighbours": sorted(neighbours, key=lambda x: -x["shared_m"]),
           "deped_schools": _schools_in(ruler, g, crs, near_m=500),
           "roads": _roads_summary(_roads_in(ruler, g, crs)),
           "sources": [SRC_BOUNDS, SRC_DEPED, SRC_ROADS],
           "notes": [(f"{_txt(b['NAME'])} is in {_txt(b['TOWN'])}, not in {ws.citymun}: its precincts are drawn "
                      "in that town's workspace."), NOTE_BOUNDS, NOTE_DEPED, NOTE_ROADS]}
    if _has_pop():
        rows = _sql(f'SELECT {_POP_COLS} FROM pop WHERE "BRGY_PSGC" = ? ORDER BY "PRC_NO"', (_txt(b["PSGC"]),))   # nosec B608
        if rows:
            out["published_pop"] = _pop_brgy(rows)
            out["sources"].append(SRC_POP)
            out["notes"].append(NOTE_POP)
    return out


def precinct(no):
    """One precinct as drawn now: barangay, voters, voting center (and how far it is), area, territory description,
    neighbours with the boundary they share, roads crossing it, DepEd schools in it and the nearest ones, final or
    not. A POP number not drawn yet: what the POP says."""
    ws = _ws()
    num = _precinct_no(no)
    if not num:
        raise ValueError(f"{no!r} is not a precinct number: write it as 0213A")
    f = next((f for f in ws.precincts.getFeatures() if _txt(f["PRC_NO"]).upper() == num), None)
    pop = POP.load(ws.gpkg)
    if f is None:
        r = pop.rows.get(num) if pop else None
        if not r:
            raise ValueError(f"No precinct {num} in {ws.citymun or 'this workspace'}: not drawn and not in the POP")
        note = (f"{num} was merged into {r['MERGED_INTO']}: its voters are counted there." if r.get("MERGED_INTO")
                else f"{num} is in the POP but not drawn on the map yet.")
        return {"no": num, "drawn": False, "barangay": _txt(r.get("BRGY")), "voters": _n(r.get("TOT_RV")),
                "voting_center": _txt(r.get("VC_NAME")), "spin_offs": P.split_list(r.get("SPIN_OFFS")),
                "merged_into": _txt(r.get("MERGED_INTO")), "sources": [SRC_WS], "notes": [note]}
    ruler, crs = _Ruler(ws), ws.precincts.crs()
    g = f.geometry()
    remarks = _txt(f["REMARKS"])
    out = {"no": num, "drawn": True, "barangay": _txt(f["BRGY"]), "voters": _n(f["TOT_RV"]),
           "male": _sexes(f)[0], "female": _sexes(f)[1], "spin_offs": P.split_list(f["SPIN_OFFS"]),
           "clustered_precinct": _txt(f["CP_NO"]), "territory": _txt(f["COVERAGE"]),
           "area_km2": ruler.area_km2(g, crs), "centre": _ll(g),
           "final": num in L.numbers(ws), "checked_on_the_ground": remarks.startswith("Checked on the ground"),
           "neighbours": [{"no": n, "shared_m": m} for n, m in F.neighbours(ws, f)],
           "voting_center": {"name": _txt(f["VC_NAME"])}}
    pr = pop.rows.get(num) if pop else None
    if pr and _n(pr.get("TOT_RV")) is not None and _n(pr.get("TOT_RV")) != out["voters"]:
        out["pop_voters"] = _n(pr.get("TOT_RV"))
    vname = _txt(f["VC_NAME"]).upper()
    v = next((v for v in ws.voting_centers.getFeatures() if _txt(v["VC_NAME"]).upper() == vname and v.hasGeometry()),
             None) if vname else None
    if v is not None:
        vg = v.geometry()
        out["voting_center"].update({
            "inside_precinct": g.contains(vg), "from_centre_m": round(ruler.dist(vg, crs, g.pointOnSurface(), crs)),
            "from_edge_m": round(ruler.dist(vg, crs, g, crs)), "stands_in": _txt(v["BRGY"]),
            "lon": _ll(vg)[0], "lat": _ll(vg)[1]})
    elif vname:
        out["voting_center"]["on_map"] = False
    src, notes = [SRC_WS], [NOTE_LINE]
    if _ref("roads") is not None:
        out["roads"] = _roads_summary(_roads_in(ruler, g, crs), limit=10)
        src.append(SRC_ROADS)
        notes.append(NOTE_ROADS)
    lyr = _ref("schools")
    if lyr is not None:
        rows = sorted((_school_row(s, ruler, lyr.crs(), (g, crs)) for s in lyr.getFeatures()),
                      key=lambda r: r["distance_m"])
        out["deped_schools_inside"] = [r for r in rows if r["distance_m"] == 0]
        out["deped_schools_nearest"] = [r for r in rows if r["distance_m"] > 0][:3]
        src.append(SRC_DEPED)
        notes.append(NOTE_DEPED)
    out["sources"] = _sources(*src)
    out["notes"] = _file_note(notes)
    return out


def schools(near=None, brgy=None, within_m=2000, limit=10):
    """DepEd schools: in barangay `brgy` (and within 500 m of it); nearest to place `near` (within `within_m`, and at
    least the nearest one); neither: every school of the open town."""
    ws = _ws()
    lyr = _ref("schools")
    if lyr is None:
        return {"schools": [], "count": 0, "sources": [], "notes": [NOTE_NO_FILE]}
    ruler = _Ruler(ws)
    limit = max(1, min(int(limit or 10), 50))
    near_given = near is not None and _txt(near) != ""
    if brgy:
        b = _ws_barangay(ws, brgy)
        if b is not None:
            rows = _schools_in(ruler, b.geometry(), ws.barangays.crs(), near_m=500)
            about = _txt(b["BRGY"])
        else:
            other = _other_barangay(ws, ruler, brgy)
            rows, about = other["deped_schools"], f"{other['barangay']} ({other['town']})"
    elif near_given:
        p = _place(ws, near)
        rows = sorted((_school_row(s, ruler, lyr.crs(), (p.geom, p.crs)) for s in lyr.getFeatures()),
                      key=lambda r: r["distance_m"])
        rows = [r for i, r in enumerate(rows) if i == 0 or r["distance_m"] <= float(within_m or 2000)]
        about = f"near {p.name} ({p.kind})"
    else:
        code = ws.meta.get("CM_CODE", "")
        rows = sorted((_school_row(s) for s in lyr.getFeatures() if _txt(s["TOWN_PSGC"]) == code),
                      key=lambda r: (r["stands_in"], r["name"]))
        about = ws.citymun
    return {"about": about, "count": len(rows), "schools": rows[:limit], "sources": [SRC_DEPED],
            "notes": [NOTE_DEPED] + ([NOTE_LINE] if near_given else [])}


def roads(name=None, brgy=None, near=None, limit=15):
    """Roads (OpenStreetMap): named `name` (its length, types, surfaces, the barangays it passes, bridges); in
    barangay `brgy` (by type and by name); within 200 m of place `near` (nearest first)."""
    ws = _ws()
    lyr = _ref("roads")
    if lyr is None:
        return {"roads": [], "count": 0, "sources": [], "notes": [NOTE_NO_FILE]}
    ruler = _Ruler(ws)
    limit = max(1, min(int(limit or 15), 50))
    code = ws.meta.get("CM_CODE", "")
    if name:
        want = _norm(name)
        rows = _sql('SELECT "NAME", "TYPE", "LENGTH_M", "SURFACE", "BRIDGE", "BRGY", "TOWN", "TOWN_PSGC", "LANES" '
                    'FROM roads WHERE "NAME" IS NOT NULL')
        hits = [r for r in rows if want and want in _norm(r[0])]
        mine = [r for r in hits if r[7] == code]
        use = mine or hits
        groups = {}
        for nm, t, m, surface, bridge, b, tw, _c, lanes in use:
            g = groups.setdefault(nm, {"m": 0.0, "types": set(), "surfaces": set(), "brgys": set(), "bridges": 0,
                                       "lanes": set(), "towns": set()})
            g["m"] += m or 0
            g["types"].add(_type_word(t))
            if surface:
                g["surfaces"].add(surface)
            if lanes:
                g["lanes"].add(lanes)
            if b:
                g["brgys"].add(b)
            if tw:
                g["towns"].add(tw)
            if bridge and bridge.lower() not in ("no", "0"):
                g["bridges"] += 1
        out = [{"name": nm, "km": _km(g["m"]), "type": ", ".join(sorted(g["types"])),
                "surface": ", ".join(sorted(g["surfaces"])) or "not recorded",
                "lanes": ", ".join(sorted(g["lanes"])) or "not recorded",
                "barangays": sorted(g["brgys"]), "towns": sorted(g["towns"]), "bridge_segments": g["bridges"]}
               for nm, g in sorted(groups.items(), key=lambda kv: -kv[1]["m"])]
        notes = [NOTE_ROADS]
        if hits and not mine:
            notes.append(f"No road named so in {ws.citymun}; these are elsewhere in Cagayan.")
        if not hits:
            notes.append(f"No road named {name!r} in the OpenStreetMap roads of Cagayan.")
        return {"about": f"named {name!r}", "roads": out[:limit], "count": len(out), "sources": [SRC_ROADS],
                "notes": notes}
    if brgy:
        b = _ws_barangay(ws, brgy)
        if b is None:
            other = _other_barangay(ws, ruler, brgy)
            return {"about": f"{other['barangay']} ({other['town']})", **other["roads"], "sources": [SRC_ROADS],
                    "notes": [NOTE_ROADS]}
        return {"about": _txt(b["BRGY"]), **_roads_summary(_roads_in(ruler, b.geometry(), ws.barangays.crs()), limit),
                "sources": [SRC_ROADS], "notes": [NOTE_ROADS]}
    if near is not None and _txt(near) != "":
        p = _place(ws, near)
        mpt = ruler.m(p.point(), p.crs)
        zone = mpt.buffer(250, 4)
        zone.transform(QgsCoordinateTransform(ruler.dst, lyr.crs(), QgsProject.instance()))
        rows = []
        for f in lyr.getFeatures(QgsFeatureRequest(zone.boundingBox())):
            d = ruler.m(f.geometry(), lyr.crs()).distance(mpt)
            if d <= 200:
                rows.append({"name": _txt(f["NAME"]) or "(no name)", "type": _type_word(f["TYPE"]),
                             "surface": _txt(f["SURFACE"]) or "not recorded", "distance_m": round(d),
                             "brgy": _txt(f["BRGY"])})
        rows.sort(key=lambda r: r["distance_m"])
        seen, out = set(), []
        for r in rows:
            k = (r["name"], r["type"]) if r["name"] != "(no name)" else (r["name"], r["type"], r["distance_m"])
            if k not in seen:
                seen.add(k)
                out.append(r)
        return {"about": f"within 200 m of {p.name} ({p.kind})", "roads": out[:limit], "count": len(out),
                "sources": [SRC_ROADS], "notes": [NOTE_ROADS, NOTE_LINE]}
    raise ValueError("Say which roads: name=, brgy= or near=")


def where(lon, lat):
    """What is at a point: town, barangay, precinct(s) drawn there, the nearest roads, DepEd school and voting
    center (straight-line distances)."""
    ws = _ws()
    ll = _lonlat([lon, lat])
    if ll is None:
        raise ValueError("Give the point as longitude and latitude (EPSG:4326)")
    ruler = _Ruler(ws)
    crs = ws.precincts.crs()
    pt = QgsGeometry.fromPointXY(QgsPointXY(*ll))
    tiny = QgsFeatureRequest(pt.boundingBox().buffered(1e-6))
    out = {"point": [round(ll[0], 6), round(ll[1], 6)]}
    aor = next(iter(ws.aor.getFeatures()), None)
    out["town"] = ws.citymun if aor is not None and aor.geometry().contains(pt) else None
    towns = _ref("municipalities")
    if out["town"] is None and towns is not None:
        t = next((t for t in towns.getFeatures(tiny) if t.geometry().contains(pt)), None)
        out["town"] = _txt(t["NAME"]) if t is not None else "outside Cagayan's towns"
    b = next((b for b in ws.barangays.getFeatures(tiny) if b.geometry().contains(pt)), None)
    out["barangay"] = _txt(b["BRGY"]) if b is not None else None
    if b is None and _ref("barangays") is not None:
        o = next((o for o in _ref("barangays").getFeatures(tiny) if o.geometry().contains(pt)), None)
        out["barangay"] = f"{_txt(o['NAME'])} ({_txt(o['TOWN'])})" if o is not None else None
    out["precincts"] = [{"no": _txt(f["PRC_NO"]), "voters": _n(f["TOT_RV"]), "voting_center": _txt(f["VC_NAME"])}
                        for f in ws.precincts.getFeatures(tiny) if f.hasGeometry() and f.geometry().contains(pt)]
    vcs = sorted(((ruler.dist(v.geometry(), crs, pt, crs), v) for v in ws.voting_centers.getFeatures()
                  if v.hasGeometry()), key=lambda x: x[0])
    if vcs:
        out["nearest_voting_center"] = {"name": _txt(vcs[0][1]["VC_NAME"]), "distance_m": round(vcs[0][0])}
    src, notes = [SRC_WS], [NOTE_LINE]
    if _ref("roads") is not None:
        out["nearest_roads"] = roads(near=[ll[0], ll[1]], limit=3)["roads"]
        src.append(SRC_ROADS)
    lyr = _ref("schools")
    if lyr is not None:
        rows = sorted((_school_row(s, ruler, lyr.crs(), (pt, crs)) for s in lyr.getFeatures()),
                      key=lambda r: r["distance_m"])
        out["nearest_deped_school"] = rows[0] if rows else None
        src.append(SRC_DEPED)
        notes.append(NOTE_DEPED)
    out["sources"] = _sources(*src)
    out["notes"] = _file_note(notes)
    return out


DIRECTIONS = ("north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west")


def distance(a, b):
    """The straight-line distance between two places: between their centres (a point on each area) and, for an area,
    from edge to edge (0 when one lies inside the other)."""
    ws = _ws()
    ruler = _Ruler(ws)
    pa, pb = _place(ws, a), _place(ws, b)
    centre = ruler.dist(pa.point(), pa.crs, pb.point(), pb.crs)
    ma, mb = ruler.m(pa.point(), pa.crs).asPoint(), ruler.m(pb.point(), pb.crs).asPoint()
    bearing = (90 - math.degrees(math.atan2(mb.y() - ma.y(), mb.x() - ma.x()))) % 360
    out = {"from": pa.as_dict(), "to": pb.as_dict(), "centre_to_centre_m": round(centre),
           "direction": f"{pb.name} lies {DIRECTIONS[int((bearing + 22.5) // 45) % 8]} of {pa.name}"}
    points = ("point", "voting center", "school")
    if pa.kind not in points or pb.kind not in points:
        out["edge_to_edge_m"] = round(ruler.dist(pa.geom, pa.crs, pb.geom, pb.crs))
    srcs = [SRC_WS] + ([SRC_DEPED] if "school" in (pa.kind, pb.kind) else []) + \
        ([SRC_BOUNDS] if "town" in (pa.kind, pb.kind) else [])
    out["sources"] = _sources(*srcs)
    out["notes"] = [NOTE_LINE]
    return out


def find(text, limit=10):
    """Every name matching `text`: barangays, precincts, voting centers, sitios/puroks of the open town; DepEd
    schools, roads, towns and other towns' barangays from the knowledge file. [{kind, name, where, lon, lat}]."""
    ws = _ws()
    want = _norm(text)
    if not want:
        raise ValueError("Give a name to look for")
    limit = max(1, min(int(limit or 10), 50))
    hits = []

    def add(rank, kind, name, where_, g):
        lon, lat = _ll(g) if g is not None and not g.isEmpty() else (None, None)
        hits.append((rank, {"kind": kind, "name": name, "where": where_, "lon": lon, "lat": lat}))

    def score(name):
        n = _norm(name)
        if not n:
            return None
        if n == want:
            return 0
        if n.startswith(want):
            return 1
        if want in n:
            return 2
        return 3 if difflib.SequenceMatcher(None, want, n).ratio() >= 0.8 else None
    num = _precinct_no(text) if len(_txt(text)) <= 6 else None
    for f in ws.precincts.getFeatures():
        if num and _txt(f["PRC_NO"]).upper() == num:
            add(0, "precinct", num, _txt(f["BRGY"]), f.geometry())
    for b in ws.barangays.getFeatures():
        s = score(b["BRGY"])
        if s is not None:
            add(s, "barangay", _txt(b["BRGY"]), ws.citymun, b.geometry())
    for v in ws.voting_centers.getFeatures():
        s = score(v["VC_NAME"])
        if s is not None:
            add(s, "voting center", _txt(v["VC_NAME"]), _txt(v["BRGY"]), v.geometry())
    for p in ws.places.getFeatures():
        s = score(p["NAME"])
        if s is not None:
            add(s, "sitio/purok", _txt(p["NAME"]), _txt(p["BRGY"]), p.geometry())
    lyr = _ref("schools")
    for f in (lyr.getFeatures() if lyr is not None else []):
        s = score(f["NAME"])
        if s is not None:
            add(s, "DepEd school", _txt(f["NAME"]), ", ".join(x for x in (_txt(f["BRGY"]), _txt(f["TOWN"])) if x),
                f.geometry())
    lyr = _ref("municipalities")
    for f in (lyr.getFeatures() if lyr is not None else []):
        s = score(f["NAME"])
        if s is not None:
            add(s, "town", _txt(f["NAME"]), "Cagayan", f.geometry())
    lyr = _ref("barangays")
    code = ws.meta.get("CM_CODE", "")
    for f in (lyr.getFeatures() if lyr is not None else []):
        if _txt(f["TOWN_PSGC"]) == code:
            continue
        s = score(f["NAME"])
        if s is not None:
            add(s + 1, "barangay of another town", _txt(f["NAME"]), _txt(f["TOWN"]), f.geometry())
    if _ref("roads") is not None:
        rows = _sql('SELECT "NAME", "TOWN", "TOWN_PSGC", SUM("LENGTH_M") FROM roads WHERE "NAME" IS NOT NULL '
                    'GROUP BY "NAME", "TOWN"')
        for nm, tw, tc, m in rows:
            s = score(nm)
            if s is not None:
                hits.append((s + (0 if tc == code else 1), {"kind": "road", "name": nm, "where": tw or "",
                                                           "km": _km(m or 0), "lon": None, "lat": None}))
    hits.sort(key=lambda h: (h[0], h[1]["kind"], h[1]["name"]))
    extra = [SRC_DEPED, SRC_ROADS, SRC_BOUNDS] if _ref("roads") is not None else []
    return {"text": text, "count": len(hits), "found": [h[1] for h in hits[:limit]],
            "sources": _sources(SRC_WS, *extra), "notes": _file_note([])}


def _has_pop():
    return bool(_sql("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'pop'"))


def _pop_brgy(rows):
    clusters = {r[4] for r in rows if r[4]}
    vcs = {}
    for r in rows:
        if r[6]:
            vcs[r[6]] = vcs.get(r[6], 0) + 1
    return {"established_precincts": len(rows), "clustered_precincts": len(clusters),
            "voters": sum(r[5] or 0 for r in rows), "sk_voters": sum(r[8] or 0 for r in rows),
            "voting_centers": [{"name": k, "precincts": v} for k, v in sorted(vcs.items(), key=lambda kv: -kv[1])]}


_POP_COLS = '"TOWN", "BRGY", "BRGY_PSGC", "PRC_NO", "CP_NO", "VOTERS", "VC_NAME", "SK_PRC_NO", "SK_VOTERS"'


def pop_figures(town=None, brgy=None):
    """COMELEC's published 2026 BSKE POP, for any town of Cagayan: no argument, the province (every town's
    barangays, precincts, clustered precincts, voters); `town`, that town and its barangays; `brgy` (with `town`
    when the name is in more than one town), that barangay's precincts, voters and voting centers."""
    if not _has_pop():
        return {"sources": [], "notes": [NOTE_NO_POP]}
    towns = _sql('SELECT "TOWN", "BARANGAYS", "PRECINCTS", "CLUSTERS", "VOTERS", "REPORT_DATE", "URL" '
                 'FROM pop_towns ORDER BY "TOWN"')
    ws = W.Workspace.from_project()
    here = getattr(ws, "citymun", "") if ws is not None else ""
    t = _choose(town, [(r[0], r) for r in towns], "town", " in Cagayan") if town else None
    if brgy:
        pairs = _sql('SELECT DISTINCT "BRGY", "TOWN", "BRGY_PSGC" FROM pop')
        if t is not None:
            pairs = [p for p in pairs if p[1] == t[0]]
        else:
            mine = [p for p in pairs if here and _norm(p[1]) == _norm(here)]
            if mine and any(_norm(p[0]) == _norm(brgy) for p in mine):
                pairs = mine
        b, tw, code = _choose(brgy, [(f"{p[0]} ({p[1]})", p) for p in pairs] + [(p[0], p) for p in pairs],
                              "barangay", " in the published POPs")
        rows = _sql(f'SELECT {_POP_COLS} FROM pop WHERE "BRGY_PSGC" = ? AND "TOWN" = ? ORDER BY "PRC_NO"', (code, tw))   # nosec B608
        out = {"barangay": b, "town": tw, "psgc": code, **_pop_brgy(rows),
               "precincts": [{"no": r[3], "clustered": r[4], "voters": r[5], "voting_center": r[6]} for r in rows]}
    elif t is not None:
        rows = _sql(f'SELECT {_POP_COLS} FROM pop WHERE "TOWN" = ? ORDER BY "PRC_NO"', (t[0],))   # nosec B608
        per = {}
        for r in rows:
            per.setdefault(r[1], []).append(r)
        out = {"town": t[0], "barangays": t[1], "established_precincts": t[2], "clustered_precincts": t[3],
               "voters": t[4], "pop_report_date": t[5], "published_at": t[6],
               "voting_centers": len({r[6] for r in rows if r[6]}),
               "barangay_list": [[b, len(rs), len({r[4] for r in rs if r[4]}), sum(r[5] or 0 for r in rs)]
                                 for b, rs in sorted(per.items())],
               "barangay_list_columns": ["barangay", "established precincts", "clustered precincts", "voters"]}
    else:
        out = {"province": PROVINCE, "towns": len(towns), "barangays": sum(r[1] or 0 for r in towns),
               "established_precincts": sum(r[2] or 0 for r in towns),
               "clustered_precincts": sum(r[3] or 0 for r in towns), "voters": sum(r[4] or 0 for r in towns),
               "town_list": [[r[0], r[1], r[2], r[3], r[4]] for r in sorted(towns, key=lambda r: -(r[4] or 0))],
               "town_list_columns": ["town", "barangays", "established precincts", "clustered precincts", "voters"]}
    out["sources"] = [SRC_POP]
    out["notes"] = [NOTE_POP]
    return out


def sources():
    """The data the AI answers from, and what each one can and cannot tell."""
    st = status()
    ws = W.Workspace.from_project()
    return {"workspace": getattr(ws, "gpkg", "") if ws is not None else "",
            "town": getattr(ws, "citymun", "") if ws is not None else "", "map_knowledge": st,
            "sources": [
                {"name": SRC_WS, "gives": "the town, barangays, POP voters and precinct numbers, the precincts as "
                                          "drawn now, voting centers, sitios/puroks"},
                {"name": SRC_BOUNDS, "gives": "every town and barangay of Cagayan with its PSGC code and area"},
                {"name": SRC_ROADS, "gives": "roads with their type; some with name, surface, lanes, bridges"},
                {"name": SRC_DEPED, "gives": "schools with DepEd id, enrolment, a total (Total_Inst) and the GPS "
                                             "source"},
                {"name": SRC_POP, "gives": "every town's barangays, precincts, clustered precincts, voters and "
                                           "voting centers (counts only, no names)"}],
            "notes": [NOTE_BOUNDS, NOTE_ROADS, NOTE_DEPED, NOTE_LINE, NOTE_POP,
                      "Total_Inst in DepEd's list is not labelled (teachers or rooms): quote it as DepEd's figure."]
            + ([] if st["ok"] else [NOTE_NO_FILE])}


def fact_sheet(max_chars=3500):
    """A short text about the open town for the chat's prompt: so a simple question needs no lookup."""
    t = town()
    lines = [f"{t['town']} (PSGC {t['psgc']}), {t['district'] or 'district not recorded'}, {t['province']}."
             + (f" Area {t['area_km2']:.1f} km2." if t.get("area_km2") else ""),
             f"{t['barangays']} barangays; {t['precincts_drawn']} precincts drawn"
             + (f" of {t['precincts_in_pop']} mother precincts in the POP" if t.get("precincts_in_pop") is not None
                else "")
             + (f" ({t['all_precincts_in_pop']} precincts with their spin-offs)" if t.get("spin_offs_in_pop") else "")
             + (f"; {t['voters']:,} voters (POP)" if t.get("voters") else "")
             + f"; {t['voting_centers']} voting centers on the map."]
    if t.get("largest_precinct"):
        lines.append(f"Largest precinct drawn: {t['largest_precinct'][0]} ({t['largest_precinct'][1]} voters); "
                     f"smallest: {t['smallest_precinct'][0]} ({t['smallest_precinct'][1]} voters).")
    if t.get("neighbouring_towns"):
        lines.append("Neighbouring towns: " + ", ".join(t["neighbouring_towns"]) + ".")
    if "deped_schools" in t:
        lines.append(f"DepEd schools on DepEd's list (elementary, partial): {t['deped_schools']}.")
    if t.get("roads"):
        r = t["roads"]
        kinds = ", ".join(f"{k} {v} km" for k, v in r["km_by_type"].items())
        lines.append(f"Roads (OpenStreetMap): {r['total_km']} km ({kinds}); {r['named_roads']} named roads.")
    lines.append("Barangays in POP order (precincts drawn / in the POP, voters): " + "; ".join(
        f"{n} {d}/{p if p is not None else '?'}, {v if v is not None else '?'}" for n, d, p, v in t["barangay_list"]))
    if not status()["ok"]:
        lines.append(NOTE_NO_FILE)
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[:max_chars - 3] + "..."
