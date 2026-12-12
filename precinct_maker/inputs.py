"""Find a town's files by what is inside them, and check them before anything is made (1.3.0-beta8: the Start a town
wizard, screens 1 to 3, and Start all).

docs/start-a-town-wizard-2026-12-05.md: screen 1 (Your files), screen 2 (Your town), screen 3 (the dry run) and section
11 (the checks W-F1..W-F13, W-C1..W-C21 without W-C5, W-N1..W-N11). Build notes section 4: PROV-R1, R2, R3, R8, R14,
R15.

- scan_folder() finds the files and what each one holds. No file name matters (PROV-R1). It reads headers, a sample of
  rows, and the code and name columns of a barangay map; never the geometry of a whole national layer (PROV-R14).
- check_town() is the dry run of one town; check_province() runs it for every town of a province (Start all, D25).
- stamp() and is_stale(): a check goes stale when an input file changes (its size, date or content).
- match_names(): PROV-R3, the strict name steps for POP rows without a usable code.

No GUI, no QGIS (osgeo and the standard library only), no AI, no network. Nothing is written, except the scan cache in
the output folder when one is given, and the write test of W-F11 (a small file, made and deleted at once). No voter
name, address or coordinate of a person is kept (PROV-R8): a POP is read through pop_check, which never quotes a cell
of a name column; the scan keeps counts, PSGC codes and barangay and town names only.
"""
import csv
import datetime
import difflib
import hashlib
import io
import json
import os
import re
import shutil
import struct
import time
import unicodedata
import zipfile
from dataclasses import dataclass, field

from osgeo import gdal, ogr, osr

from . import pop_check as PC
from .pop_check import LEVEL_WORDS, Finding

ogr.UseExceptions()
osr.UseExceptions()

# ---------------------------------------------------------------------------------------------------- limits (PROV-R14)
MAX_DEPTH = 5               # folders below the one chosen
MAX_FILES = 20000
SAMPLE = 2000               # rows read to recognise a map or a table
BRGY_SHARE = 0.95           # PROV-R1: share of a field's values that are codes
ROAD_SHARE = 0.80
POP_SHARE = 0.60
PH_BOX = (116.0, 4.0, 128.0, 22.0)   # lon, lat (W-F5)
MIN_FREE = 100 * 1024 * 1024         # W-F11
MAX_PATH = 240                       # W-F12
OVERLAP_SHARE = 0.005                # W-C14: of the smaller barangay (guess, to be tuned)
GAP_M = 20.0                         # W-C14
PIECE_M2 = 1000.0                    # W-C15: smaller pieces are slivers, not islands
SMALL_HA = 0.5                       # W-C16: per mother precinct
BIG_BRGYS, BIG_PRECINCTS = 150, 3000  # W-C21
SEC_PER_BRGY = 0.4                   # section 10: measured on Tuguegarao (a guess for an EO laptop)
STRAY_SHARE = 0.05                   # a town with fewer of a POP's rows is a stray code, not a second town
FULL_HASH = 32 * 1024 * 1024         # bigger files are hashed by samples (stamp)
CACHE_NAME = "Start_scan_cache.json"
CACHE_VERSION = 2   # 2 (1.4.0): a date that could be read two ways is no longer guessed
META_TABLE = "precinct_maker_meta"   # workspace.META_TABLE: a workspace made by this add-on

ROLES = {"barangays": "Barangay map", "barangay_names": "Barangay map without codes", "towns": "Town map",
         "provinces": "Province map", "regions": "Region map", "roads": "Roads", "schools": "Schools",
         "pop": "POP file", "broken": "Map file with missing parts"}
LEVEL_ROLE = {10: "barangays", 7: "towns", 5: "provinces", 2: "regions"}

# The Setup tab's field guesses (dock.GUESS; build notes: it moves here). Keys are build_workspace's mapping keys.
GUESS = {
    "brgy": ["adm4_name", "BRGY", "BARANGAY", "BRGY_NAME", "BGY_NAME", "ADM4_EN", "NAME_3"],
    "brgy_code": ["adm4_pcode", "BRGY_CODE", "PSGC", "ADM4_PCODE", "BGY_CODE"],
    "citymun": ["adm3_name", "CITY_MUN", "CITYMUN", "MUN_NAME", "MUNICIPALI", "ADM3_EN", "NAME_2"],
    "citymun_code": ["adm3_pcode", "CM_CODE", "MUN_CODE", "ADM3_PCODE"],
    "prov": ["adm2_name", "PROV", "PROVINCE", "PROV_NAME", "ADM2_EN", "NAME_1"],
    "prov_code": ["adm2_pcode", "PROV_CODE", "ADM2_PCODE"],
    "reg": ["adm1_name", "REG", "REGION", "ADM1_EN"],
    "reg_code": ["adm1_pcode", "REG_CODE", "ADM1_PCODE"],
}
NAME_KEYS = {10: "brgy", 7: "citymun", 5: "prov", 2: "reg"}
CODE_KEYS = {10: "brgy_code", 7: "citymun_code", 5: "prov_code", 2: "reg_code"}
DATE_FIELDS = ("valid_on", "validon", "date", "date_", "valid_from", "src_date")

SHP_SIDE = (".shx", ".dbf", ".prj", ".cpg", ".qmd", ".qix", ".sbn", ".sbx", ".fix", ".qpj", ".atx", ".ixs", ".mxs",
            ".aih", ".ain", ".xml", ".cst", ".qml", ".sld", ".lyr", ".lyrx")
VECTOR_EXT = (".gpkg", ".geojson", ".json", ".kml", ".kmz", ".gml", ".tab", ".mif", ".fgb", ".sqlite")
TABLE_EXT = (".csv", ".txt", ".tsv") + PC.SHEETS
RASTER_EXT = (".tif", ".tiff", ".ecw", ".jp2", ".jpg", ".jpeg", ".png", ".img", ".vrt", ".sid", ".bmp", ".gif",
              ".webp", ".asc", ".hgt", ".mbtiles", ".svg")
RASTER_SIDE = (".ovr", ".tfw", ".tifw", ".jgw", ".jpgw", ".pgw", ".pngw", ".wld", ".ers", ".eww", ".prj", ".j2w",
               ".sdw", ".rrd", ".aux")
ARCHIVE_EXT = (".zip", ".7z", ".rar", ".tar", ".gz", ".tgz")
DATA_IN_ZIP = (".shp", ".gpkg", ".csv", ".xlsx", ".xls", ".ods", ".geojson", ".kml", ".kmz", ".dbf", ".tab",
               ".gdb", ".fgb")
OTHER_WORDS = {".pdf": "a PDF file", ".md": "a text document", ".doc": "a Word document", ".docx": "a Word document",
               ".qgz": "a QGIS project", ".qgs": "a QGIS project", ".msi": "an installer", ".exe": "a program",
               ".ppt": "a slide deck", ".pptx": "a slide deck", ".html": "a web page", ".htm": "a web page",
               ".py": "a program file", ".mp4": "a video", ".mov": "a video", ".lock": "a lock file"}
OLD_EPSG = {4253} | set(range(25391, 25396))   # Luzon 1911 and its Philippines zones (W-C13)
MOVED_REGIONS = {"PH06", "PH07", "PH15", "PH18", "PH19"}   # W-N10 (guess: NIR, BARMM and its SGA, old ARMM)

ROAD_TYPES = {
    "motorway", "trunk", "primary", "secondary", "tertiary", "unclassified", "residential", "service", "track",
    "path", "footway", "pedestrian", "living_street", "road", "steps", "cycleway", "bridleway", "construction",
    "busway", "corridor", "proposed", "motorway_link", "trunk_link", "primary_link", "secondary_link",
    "tertiary_link", "track_grade1", "track_grade2", "track_grade3", "track_grade4", "track_grade5", "unknown",
    "ap030", "ap050", "ap010", "aq040"}
ROAD_WORDS = re.compile(r"\b(ROAD|RD|STREET|ST|AVENUE|AVE|HIGHWAY|HWY|EXPRESSWAY|TRAIL|FOOTPATH|ALLEY|LANE|BOULEVARD|"
                        r"BLVD|DRIVE|BYPASS|DIVERSION|FARM.?TO.?MARKET|NATIONAL ROAD|PROVINCIAL ROAD|BARANGAY ROAD)\b")
NOT_ROADS = {"river", "stream", "canal", "drain", "ditch", "creek", "brook", "riverbank", "waterway", "rapids",
             "tidal_channel", "rail", "railway", "light_rail", "subway", "tram", "narrow_gauge", "monorail",
             "power", "line", "minor_line", "cable", "coastline", "contour"}
SCHOOL_FIELD = re.compile(r"(SCHOOL|SCH_?ID|SCH_?NAME|DEPED|VOTING|POLLING|VC_?NAME)")
SCHOOL_WORDS = re.compile(r"\b(SCHOOL|ES|ELEMENTARY|ELEM|NHS|HS|HIGH|ACADEMY|COLLEGE|UNIVERSITY|INSTITUTE|"
                          r"INTEGRATED|LEARNING CENTER)\b")
BRGY_FIELD = re.compile(r"(BRGY|BARANGAY|BGY|ADM4)")
TOWN_COL = re.compile(r"\b(MUNICIPALITY|MUNICIPAL|MUNICIPALI|CITY|TOWN|CITYMUN|LGU)\b")
_DAMAGED = re.compile(r"^\d(\.\d+)?E\+?\d{1,2}$", re.I)
_PREC = re.compile(r"^(\d{4}[A-Z]|\d{4}P\d+|IP\d+[A-Z]|SKI\d+[A-Z])$")
_EST = re.compile(r"^\d{4}[A-Z]$")
_APP = re.compile(r"^\d{4}P\d+$")
_ROMAN = re.compile(r"\b[IVX]{1,4}\b")
_CODE_RE = re.compile(r"^(PH)?(\d+?)(?:\.0+)?$")

# ---------------------------------------------------------------------------------------------------- findings
RULE_LEVEL = {**{f"W-F{i}": "fix" for i in range(1, 14)},
              **{f"W-C{i}": "check" for i in range(1, 22) if i != 5},
              **{f"W-N{i}": "note" for i in range(1, 12)}}
WAYS = {"streets": "along streets, by land area", "straight": "straight cuts, by land area",
        "islands": "one island or piece each", "whole": "whole barangay (one mother precinct)",
        "none": "not drawn: still to draw"}
_WAY_ALIASES = {1: "streets", 2: "straight", 3: "islands", 4: "whole", 5: "none", "street": "streets",
                "roads": "streets", "straight_cuts": "straight", "island": "islands", "pieces": "islands",
                "one": "whole", "not_drawn": "none", "still_to_draw": "none", None: "none"}


def _f(rule, text, fix="", level=None, brgy="", brgy_key="", rows=(), file=""):
    """A row of the dry run: a pop_check Finding with the wizard's id. `where['file']` names the file it is about."""
    where = {"brgy": brgy, "brgy_key": brgy_key, "rows": sorted(set(int(r) for r in rows if r is not None))}
    if file:
        where["file"] = file
    return Finding(rule, text, fix, where, "file_row" if rows else ("geometry" if brgy_key else "tab"),
                   level or RULE_LEVEL[rule])


def _n(n, one, many=None):
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def _list(names, k=5):
    names = [str(x) for x in names if x]
    if len(names) <= k:
        return ", ".join(names)
    return ", ".join(names[:k]) + f" and {len(names) - k:,} more"


# ---------------------------------------------------------------------------------------------------- PSGC codes
def parse_code(value):
    """A PSGC code in any of its forms, as (code, level digits): ('PH0201506019', 10), ('PH0201506', 7),
    ('PH02015', 5), ('PH02', 2); (None, 0) when it is not one. Without 'PH' only the 9- and 10-digit forms count (a
    short number could be anything); a 10-digit code ending in zeros is a town, province or region code (PROV-R2)."""
    m = _CODE_RE.match("".join(str(value if value is not None else "").split()).upper())
    if not m:
        return None, 0
    ph, body = bool(m.group(1)), m.group(2)
    if ph and len(body) in (2, 5, 7):
        return "PH" + body, len(body)
    if len(body) == 10 or (len(body) == 9 and not ph):
        d = body.zfill(10)
        if d[7:] != "000":
            return "PH" + d, 10
        if d[5:7] != "00":
            return "PH" + d[:7], 7
        if d[2:5] != "000":
            return "PH" + d[:5], 5
        return "PH" + d[:2], 2
    return None, 0


def town_code(value):
    """'PH0201506' from 'PH0201506', '0201506', '201506', 'PH0201506019' or '0201506000'; None otherwise."""
    t = re.sub(r"\s+", "", str(value if value is not None else "")).upper()
    body = re.sub(r"\.0+$", "", t[2:] if t.startswith("PH") else t)
    if body.isdigit() and len(body) in (6, 7):
        return "PH" + body.zfill(7)
    code, level = parse_code(value)
    return code[:9] if code and level >= 7 else None


def prov_code(value):
    """'PH02015' from 'PH02015', '02015', a town code or a barangay code; None otherwise."""
    t = re.sub(r"\s+", "", str(value if value is not None else "")).upper()
    body = re.sub(r"\.0+$", "", t[2:] if t.startswith("PH") else t)
    if body.isdigit() and len(body) in (4, 5):
        return "PH" + body.zfill(5)
    if body.isdigit() and len(body) in (6, 7):
        return "PH" + body.zfill(7)[:5]
    code, level = parse_code(value)
    return code[:7] if code and level >= 5 else None


def _prefix(value, digits):
    """The first `digits` digits of a PSGC code of any form, as 'PH' + digits ('PH0201506' for 7); None when the
    value is not a code or is shorter."""
    t = re.sub(r"\s+", "", str(value if value is not None else "")).upper()
    ph = t.startswith("PH")
    body = re.sub(r"\.0+$", "", t[2:] if ph else t)
    if not body.isdigit():
        return None
    if len(body) in (9, 10) and not (ph and len(body) == 9):
        body = body.zfill(10)
    elif not ph:
        return None
    return "PH" + body[:digits] if len(body) >= digits else None


def _old9(raw):
    """The older 9-digit PSGC (RR PP MM BBB) in today's 10 digits (RR PPP MM BBB), or None (W-C11)."""
    body = re.sub(r"\.0+$", "", re.sub(r"\s+", "", str(raw or "")))
    return "PH" + body[:2] + "0" + body[2:] if len(body) == 9 and body.isdigit() else None


def _pop_code(raw, old9=False, known=None):
    """A POP cell's barangay code as (code, how): how is 'code', 'converted' (the older 9-digit form, used only when
    the map proves it: W-C11), 'damaged' (Excel's 2.02E+08: W-C10), 'bad' (not a code) or '' (blank)."""
    t = re.sub(r"\s+", "", str(raw if raw is not None else "")).upper()
    if not t:
        return None, ""
    if _DAMAGED.match(t):
        return None, "damaged"
    code = PC.normalize_psgc(t)
    conv = _old9(t) if not t.startswith("PH") else None
    if conv and (old9 or (known is not None and conv in known and code not in known)):
        if known is None or conv in known or code not in known:
            return conv, "converted"
    return (code, "code") if code else (None, "bad")


class TownDict(dict):
    """towns keyed by 'PH0201506'; looked up by any form of the code ('0201506', 'PH0201506019', ...)."""

    def _k(self, key):
        return town_code(key) or key

    def __getitem__(self, key):
        return dict.__getitem__(self, self._k(key))

    def __contains__(self, key):
        return dict.__contains__(self, self._k(key))

    def get(self, key, default=None):
        return dict.get(self, self._k(key), default)


# ---------------------------------------------------------------------------------------------------- names (PROV-R3)
_ascii = PC._ascii
name_key = PC.name_key      # the name key of PROV-R3 lives with the one matching rule (pop_check.match_barangays)


def _fold(text):
    return re.sub(r"[^a-z0-9]+", "", _ascii(text).casefold())


def match_names(map_brgys, pop_names, manual=None):
    """PROV-R3, for the POP barangays of one town that have no usable code. map_brgys: [(code, name)] of the town on
    the map; pop_names: the POP's names. A name is matched only when exactly one barangay on each side has its key.
    manual: {POP name: map code} chosen in the Match the barangays box. Returns ({POP name: (code, how)}, [left
    over]), how = 'name' (step 1), 'tidied' (step 2) or 'manual'. The rule itself is pop_check.match_barangays, the
    one Import POP uses too."""
    hits = PC.match_barangays([(PC.normalize_psgc(c) or c, c, n) for c, n in map_brgys],
                              [("", n) for n in pop_names], manual)
    out, todo = {}, []
    for n in dict.fromkeys(pop_names):
        bid, how = hits[("", n)]
        if bid is None:
            todo.append(n)
        else:
            out[n] = (bid, how)
    return out, todo


def suggest(map_brgys, name):
    """The closest map barangay to a left-over POP name, for the Match box's first choice (never applied by itself)."""
    keys = {name_key(nm, 2): (c, nm) for c, nm in map_brgys}
    hit = difflib.get_close_matches(name_key(name, 2), list(keys), 1, 0.75)
    return keys[hit[0]] if hit else None


def display_name(name, others=()):
    """'Tuguegarao City (Capital)' -> 'Tuguegarao City': one trailing bracket goes, unless another town would then have
    the same name. others: the other towns' names."""
    short = re.sub(r"\s*\([^()]*\)\s*$", "", name or "").strip()
    if not short or short == name:
        return name
    taken = set()
    for o in others:
        taken.add(_fold(o))
        taken.add(_fold(re.sub(r"\s*\([^()]*\)\s*$", "", o or "")))
    return name if _fold(short) in taken else short


def safe_name(text):
    """workspace.safe_name (this module imports nothing that needs QGIS; a test keeps them equal)."""
    return re.sub(r"[^A-Za-z0-9]+", "_", text or "").strip("_") or "Workspace"


def utm_epsg(lon, lat):
    """workspace.utm_epsg (a test keeps them equal)."""
    zone = int((lon + 180) // 6) + 1
    return (32600 if lat >= 0 else 32700) + zone


# ---------------------------------------------------------------------------------------------------- the scan's data
@dataclass
class Item:
    """One input: a map (a shapefile with its parts, or one layer of a GeoPackage), a POP table, roads or schools.
    towns: what it holds per town, keyed 'PH0201506'. fields: the columns it is read by (for a barangay map, the
    mapping that workspace.build_workspace takes; for a POP, pop_check's mapping)."""
    role: str
    path: str
    layer: str = ""
    parts: list = field(default_factory=list)
    count: int = 0
    evidence: str = ""
    problems: list = field(default_factory=list)
    size: int = 0
    mtime: float = 0.0
    fields: dict = field(default_factory=dict)
    level: int = 0
    crs: dict = field(default_factory=dict)
    extent: list = None          # [lon min, lat min, lon max, lat max] in WGS 84
    date: str = ""
    towns: dict = field(default_factory=dict)
    info: dict = field(default_factory=dict)

    @property
    def name(self):
        base = os.path.basename(self.path)
        return f"{base} ({self.layer})" if self.layer and not base.lower().endswith(".shp") else base

    @property
    def source(self):
        """The OGR / QGIS data source: the path, with |layername= for a GeoPackage layer."""
        return f"{self.path}|layername={self.layer}" if self.layer and not self.path.lower().endswith(".shp") \
            else self.path

    def to_dict(self):
        d = {k: getattr(self, k) for k in self.__dataclass_fields__}
        d["problems"] = [[p.rule, p.level, p.text, p.fix, p.where.get("file", "")] for p in self.problems]
        return d

    @classmethod
    def from_dict(cls, d):
        d = dict(d)
        probs = d.pop("problems", [])
        it = cls(**d)
        it.problems = [_f(r, t, fx, level=lv, file=fl) for r, lv, t, fx, fl in probs]
        return it


@dataclass
class Town:
    """A town of the scan (screen 2). code 'PH0201506'; name: the display name; barangays [(code, name)] from its
    barangay map; maps, pops, roads, schools: the Items that hold it or reach it."""
    code: str
    name: str = ""
    full_name: str = ""
    prov_code: str = ""
    prov_name: str = ""
    reg_code: str = ""
    reg_name: str = ""
    barangays: list = field(default_factory=list)
    maps: list = field(default_factory=list)
    pops: list = field(default_factory=list)
    roads: list = field(default_factory=list)
    schools: list = field(default_factory=list)
    extent: list = None
    pop_stats: dict = field(default_factory=dict)

    @property
    def has_pop(self):
        return bool(self.pops)

    def label(self):
        """'Baggao - 48 barangays - POP found', the town list's line (grey 'no POP file yet' when there is none)."""
        b = _n(len(self.barangays), "barangay")
        return f"{self.name} - {b} - " + ("POP found" if self.pops else "no POP file yet")


@dataclass
class Scan:
    """What scan_folder found. items: the recognised inputs; unused: [(path, reason)]; conflicts: two files of one
    kind for the same town (PROV-R15, W-C18); towns: TownDict; problems: findings about the folder itself (a zip that
    holds data, the file limit). choices and matches are the EO's: "Use this one" and the Match the barangays box."""
    folder: str
    extra_paths: list = field(default_factory=list)
    out_dir: str = ""
    items: list = field(default_factory=list)
    unused: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    towns: TownDict = field(default_factory=TownDict)
    problems: list = field(default_factory=list)
    pdfs: list = field(default_factory=list)
    files_seen: int = 0
    seconds: float = 0.0
    stopped: bool = False
    choices: dict = field(default_factory=dict)
    matches: dict = field(default_factory=dict)
    _cache: dict = field(default_factory=dict, repr=False)

    def of_role(self, role):
        return [it for it in self.items if it.role == role]

    def provinces(self):
        """{'PH02015': 'Cagayan'} of the towns found."""
        out = {}
        for t in self.towns.values():
            out.setdefault(t.prov_code, t.prov_name or t.prov_code)
        return out

    def towns_of(self, province):
        p = prov_code(province) or province
        return sorted((t for t in self.towns.values() if t.prov_code == p), key=lambda t: t.code)

    def use(self, role, path, town=None):
        """'Use this one' (PROV-R15): this file for that role, for one town or (town None) for every town."""
        self.choices[(role, town_code(town) or "*")] = os.path.abspath(path)

    def match(self, town, pop_name, brgy_code):
        """The Match the barangays box: this POP name is this map barangay, in this town."""
        self.matches.setdefault(town_code(town) or town, {})[pop_name] = brgy_code

    def pick(self, role, town, candidates):
        """The file of a role for a town: the EO's choice, else the default of PROV-R15 (the first candidate, already
        ordered). None when there is none."""
        tc = town_code(town) or town
        for key in ((role, tc), (role, "*")):
            want = self.choices.get(key)
            if want:
                for it in candidates:
                    if os.path.abspath(it.path) == want:
                        return it
                for it in self.items:
                    if it.role == role and os.path.abspath(it.path) == want:
                        return it
        return candidates[0] if candidates else None

    def ready(self):
        """(True, '') when screen 1's Next can be on: a barangay map and at least one POP; else (False, the missing one
        in words)."""
        if not self.of_role("barangays"):
            if self.of_role("barangay_names"):
                return False, ("The map I found has outlines but no barangay codes. I use the barangay code, not the "
                               "name. Use the PSA/NAMRIA map that has a column like PH0201506019.")
            return False, ("I could not find the barangay map. It is a map file whose table has barangay codes such "
                           "as PH0201506019. Ask your provincial office for it.")
        if not self.of_role("pop"):
            return False, ("I could not find a POP file. It is a table (CSV or Excel) with one row per precinct, such "
                           "as 0001A, and its registered voters. Add it to the folder.")
        return True, ""


# ---------------------------------------------------------------------------------------------------- the walk
def _same(a, b):
    return bool(a and b) and os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _walk(roots, out_dir=None):
    """Every file under the roots (depth 5, hidden folders and the output folder skipped, a .gdb folder taken as one
    dataset). What this add-on made is skipped too: a kit folder (EO_Kit_<Town>, its POP is a copy) and a work folder
    (<name>.part), so a save folder inside the data folder never adds a second POP. Returns (paths, too_many)."""
    found, too_many = [], False
    for root in roots:
        if not root:
            continue
        if os.path.isfile(root):   # a file picked on its own brings its parts (a shapefile's .dbf, .shx, .prj...)
            root = os.path.abspath(root)
            stem = os.path.splitext(os.path.basename(root))[0].casefold() + "."
            here = os.path.dirname(root)
            found.append(root)
            found += [os.path.join(here, n) for n in sorted(os.listdir(here))
                      if n.casefold().startswith(stem) and os.path.isfile(os.path.join(here, n))]
            continue
        if not os.path.isdir(root):
            continue
        base = os.path.abspath(root).rstrip(os.sep).count(os.sep)
        for dirpath, dirnames, filenames in os.walk(os.path.abspath(root)):
            depth = dirpath.rstrip(os.sep).count(os.sep) - base
            keep = []
            for d in sorted(dirnames):
                full = os.path.join(dirpath, d)
                if d.startswith(".") or d == "__MACOSX" or _same(full, out_dir) or os.path.islink(full) or \
                        d.startswith("EO_Kit_") or d.endswith(".part"):
                    continue
                if d.lower().endswith(".gdb"):
                    found.append(full)
                    continue
                if depth + 1 <= MAX_DEPTH:
                    keep.append(d)
            dirnames[:] = keep
            for fn in sorted(filenames):
                if fn.startswith(".") or fn.startswith("~$"):
                    continue
                found.append(os.path.join(dirpath, fn))
                if len(found) >= MAX_FILES:
                    return found, True
    return list(dict.fromkeys(found)), too_many


def _groups(paths):
    """The files as datasets: [(kind, main path, parts)], kind 'shp', 'vector', 'table', 'image', 'archive', 'pdf',
    'orphan' (a .dbf or .shx whose .shp is missing) or 'other'. A shapefile is one dataset with all its parts."""
    by_dir = {}
    for p in paths:
        by_dir.setdefault(os.path.dirname(p), []).append(p)
    out = []
    for d in sorted(by_dir):
        names = {}
        for p in by_dir[d]:
            names.setdefault(os.path.basename(p).casefold(), p)
        taken = set()
        for low in sorted(names):
            if low.endswith(".shp") and not os.path.isdir(names[low]):
                stem = low[:-4]
                parts = [names[low]] + [names[n] for n in sorted(names) if n != low and (
                    n in {stem + e for e in SHP_SIDE} or n.startswith(stem + ".shp."))]
                taken.update(os.path.basename(p).casefold() for p in parts)
                out.append(("shp", names[low], parts))
        for low in sorted(names):
            ext = os.path.splitext(low)[1]
            if low in taken or ext not in RASTER_EXT:
                continue
            stem = low[:-len(ext)]
            parts = [names[low]] + [names[n] for n in sorted(names) if n != low and n not in taken and (
                n.startswith(low + ".") or (n.startswith(stem + ".") and os.path.splitext(n)[1] in RASTER_SIDE))]
            taken.update(os.path.basename(p).casefold() for p in parts)
            out.append(("image", names[low], parts))
        for low in sorted(names):
            if low in taken:
                continue
            p = names[low]
            ext = os.path.splitext(low)[1]
            if os.path.isdir(p) or ext in VECTOR_EXT:
                kind = "vector"
            elif ext in (".dbf", ".shx"):
                kind = "orphan"
            elif ext in TABLE_EXT:
                kind = "table"
            elif ext in ARCHIVE_EXT:
                kind = "archive"
            elif ext == ".pdf":
                kind = "pdf"
            else:
                kind = "other"
            out.append((kind, p, [p]))
    return out


def _stat(parts):
    size, mtime = 0, 0.0
    for p in parts:
        try:
            st = os.stat(p)
        except OSError:
            continue
        size += st.st_size
        mtime = max(mtime, st.st_mtime)
    return size, mtime


def _signature(parts):
    sig = []
    for p in sorted(parts):
        try:
            st = os.stat(p)
            sig.append([p, st.st_size, st.st_mtime_ns])
        except OSError:
            sig.append([p, -1, 0])
    return json.dumps(sig)


# ---------------------------------------------------------------------------------------------------- reading maps
def _wgs84():
    s = osr.SpatialReference()
    s.ImportFromEPSG(4326)
    s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return s


def _srs_of(item):
    """The item's CRS as an osr object (WGS 84 when the map has no position file)."""
    if item.crs.get("wkt"):
        s = osr.SpatialReference()
        s.ImportFromWkt(item.crs["wkt"])
        s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        return s
    return _wgs84()


def _crs_info(lay):
    srs = lay.GetSpatialRef()
    info = {"prj": srs is not None, "assumed": srs is None, "epsg": None, "name": "", "old": False, "wkt": ""}
    if srs is None:
        info.update(epsg=4326, name="WGS 84")
        return info
    try:
        srs.AutoIdentifyEPSG()
    except RuntimeError:
        pass
    code = srs.GetAuthorityCode(None)
    info["epsg"] = int(code) if code and str(code).isdigit() else None
    info["name"] = srs.GetName() or ""
    datum = ((srs.GetAttrValue("DATUM") or "") + " " + info["name"]).upper().replace("_", " ")
    info["old"] = ("LUZON" in datum and "1911" in datum) or info["epsg"] in OLD_EPSG
    info["wkt"] = srs.ExportToWkt()
    return info


def _transformer(src, dst):
    try:
        return osr.CoordinateTransformation(src, dst)
    except (RuntimeError, TypeError):
        return None


def _box_to(box, ct):
    """A (xmin, ymin, xmax, ymax) box through a transformation, densified along its edges; None when it fails."""
    if box is None:
        return None
    if ct is None:
        return list(box)
    x0, y0, x1, y1 = box
    xs, ys = [], []
    for i in range(6):
        for j in range(6):
            if 0 < i < 5 and 0 < j < 5:
                continue
            try:
                x, y = ct.TransformPoint(x0 + (x1 - x0) * i / 5, y0 + (y1 - y0) * j / 5)[:2]
            except RuntimeError:
                continue
            if x == x and y == y and abs(x) != float("inf"):
                xs.append(x)
                ys.append(y)
    return [min(xs), min(ys), max(xs), max(ys)] if xs else None


def _meets(a, b):
    return bool(a and b) and a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _union_box(boxes):
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _open(path, layer=""):
    ds = ogr.Open(path, 0)
    if ds is None:
        raise RuntimeError("cannot open")
    lay = ds.GetLayerByName(layer) if layer else ds.GetLayer(0)
    if lay is None:
        raise RuntimeError("no layer")
    return ds, lay


def _val(f, i):
    try:
        return f.GetFieldAsString(i).strip()
    except (RuntimeError, UnicodeDecodeError):
        try:
            return f.GetFieldAsBinary(i).decode("cp1252", "replace").strip()
        except Exception:  # noqa: BLE001 - a cell that cannot be read is blank
            return ""


def _field_names(lay):
    d = lay.GetLayerDefn()
    return [d.GetFieldDefn(i).GetName() for i in range(d.GetFieldCount())]


def _sample(lay, names, skip_names=True, limit=SAMPLE, text_only=False):
    """Up to `limit` rows as {field: text}, geometry not read. Columns that look like a person's name are not read
    unless skip_names is False (a barangay map's name columns are place names); text_only reads text columns only."""
    d = lay.GetLayerDefn()
    kinds = (ogr.OFTString,) if text_only else (ogr.OFTString, ogr.OFTInteger, ogr.OFTInteger64, ogr.OFTReal,
                                                 ogr.OFTDate, ogr.OFTDateTime)
    want = [i for i, n in enumerate(names) if not (skip_names and PC._namey(n))
            and d.GetFieldDefn(i).GetType() in kinds]
    try:
        lay.SetIgnoredFields(["OGR_GEOMETRY", "OGR_STYLE"] + [n for i, n in enumerate(names) if i not in want])
    except RuntimeError:
        pass
    lay.ResetReading()
    rows = []
    for f in lay:
        row = {}
        for i in want:
            try:
                row[names[i]] = f.GetFieldAsString(i).strip()
            except (RuntimeError, UnicodeDecodeError):
                row[names[i]] = _val(f, i)
        rows.append(row)
        if len(rows) >= limit:
            break
    try:
        lay.SetIgnoredFields([])
    except RuntimeError:
        pass
    lay.ResetReading()
    return rows


def _code_fields(names, rows):
    """{field: (level, share)} of the fields whose sampled values are PSGC codes (at least 95 percent): the level is
    the one most of its codes have."""
    out = {}
    if not rows:
        return out
    allowed = (1 - BRGY_SHARE) * len(rows)
    for n in names:
        levels = {}
        hits = misses = 0
        for r in rows:
            code, lv = parse_code(r.get(n, ""))
            if code:
                hits += 1
                levels[lv] = levels.get(lv, 0) + 1
            else:
                misses += 1
                if misses > allowed:
                    break
        share = hits / len(rows)
        if share >= BRGY_SHARE and levels:
            lv = max(levels, key=lambda k: (levels[k], k))
            hint = _level_hint(n)
            if hint and lv < hint < 10:   # NCR city codes end in 00000: the column's name says they are towns
                lv = hint
            out[n] = (lv, share)
    return out


def _level_hint(name):
    u = name.upper()
    if re.search(r"MUN|CITY|ADM3|LGU", u):
        return 7
    if re.search(r"PROV|ADM2", u):
        return 5
    if re.search(r"REG|ADM1", u):
        return 2
    return 0


def _pick_field(names, key, avoid=()):
    low = {n.lower(): n for n in names}
    for cand in GUESS[key]:
        if cand.lower() in low and low[cand.lower()] not in avoid:
            return low[cand.lower()]
    return ""


def _geom_kind(lay):
    t = ogr.GT_Flatten(lay.GetGeomType())
    kinds = {ogr.wkbPolygon: "polygons", ogr.wkbMultiPolygon: "polygons", ogr.wkbLineString: "lines",
             ogr.wkbMultiLineString: "lines", ogr.wkbPoint: "points", ogr.wkbMultiPoint: "points",
             ogr.wkbNone: "table"}
    if t in kinds:
        return kinds[t]
    lay.ResetReading()   # unknown or mixed: the first geometries decide
    seen = {}
    for i, f in enumerate(lay):
        g = f.GetGeometryRef()
        if g is not None:
            k = kinds.get(ogr.GT_Flatten(g.GetGeometryType()))
            if k:
                seen[k] = seen.get(k, 0) + 1
        if i >= 50:
            break
    lay.ResetReading()
    return max(seen, key=seen.get) if seen else "table"


def _count_extent(lay, size):
    try:
        n = lay.GetFeatureCount(0)
    except RuntimeError:
        n = -1
    if n < 0 and size < 200 * 1024 * 1024:
        n = lay.GetFeatureCount(1)
    try:
        e = lay.GetExtent(0)
    except RuntimeError:
        e = None
        if size < 200 * 1024 * 1024:
            try:
                e = lay.GetExtent(1)
            except RuntimeError:
                e = None
    return n, ((e[0], e[2], e[1], e[3]) if e else None)


def _shp_boxes(shp):
    """{fid: (xmin, ymin, xmax, ymax)} from the record headers of a .shp, through its .shx: the geometry itself is not
    read (PROV-R14)."""
    shx = None
    stem = shp[:-4]
    for ext in (".shx", ".SHX", ".Shx"):
        if os.path.exists(stem + ext):
            shx = stem + ext
            break
    if not shx:
        return {}
    with open(shx, "rb") as fh:
        data = fh.read()
    n = max(0, (len(data) - 100) // 8)
    offs = struct.unpack(">" + "ii" * n, data[100:100 + 8 * n])
    out = {}
    with open(shp, "rb") as fh:
        for i in range(n):
            fh.seek(offs[2 * i] * 2 + 8)
            rec = fh.read(36)
            if len(rec) < 4:
                continue
            st = struct.unpack("<i", rec[:4])[0]
            if st in (1, 11, 21) and len(rec) >= 20:
                x, y = struct.unpack("<2d", rec[4:20])
                out[i] = (x, y, x, y)
            elif st != 0 and len(rec) >= 36:
                out[i] = struct.unpack("<4d", rec[4:36])
    return out


def _date(text):
    """A map layer's date cell as YYYY-MM-DD; None when there is none or it could be read two ways (07/02/2026): never a
    guess (pop_check.parse_date, the POP's rule)."""
    t = str(text or "").strip()
    if not t:
        return None
    for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%d-%b-%y", "%d-%b-%Y",
                "%d %B %Y", "%B %d, %Y"):
        try:
            return datetime.datetime.strptime(t[:len(t)], fmt).date().isoformat()
        except ValueError:
            continue
    return PC.parse_date(t)


def _repair_text(text):
    """W-N6: names saved as UTF-8 but read with another code page ('PeÃ±ablanca'): repaired, or None."""
    if not PC._GARBLED.search(text or ""):
        return None
    for enc in ("cp1252", "latin-1"):
        try:
            fixed = text.encode(enc).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        if not PC._GARBLED.search(fixed):
            return fixed
    return None


def _classify_vector(path, layer, parts, size, mtime, cancelled=None):
    """One map layer: (Item or None, reason when not used)."""
    try:
        ds, lay = _open(path, layer)
    except RuntimeError:
        return None, "a map file that cannot be opened"
    names = _field_names(lay)
    kind = _geom_kind(lay)
    if kind == "table":
        return None, "a table inside a map file"
    count, box = _count_extent(lay, size)
    crs = _crs_info(lay)
    ct = _transformer(_srs_of(Item("", "", crs=crs)), _wgs84()) if not crs["assumed"] else None
    extent = _box_to(box, ct)
    it = Item("", path, layer, list(parts), max(count, 0), size=size, mtime=mtime, crs=crs, extent=extent)
    rows = _sample(lay, names, skip_names=(kind != "polygons"), text_only=(kind != "polygons"))
    if kind == "polygons":
        codes = _code_fields(names, rows)
        if codes:
            level = max(lv for lv, _s in codes.values())
            it.role, it.level = LEVEL_ROLE[level], level
            byl = {}
            for n, (lv, share) in codes.items():
                byl.setdefault(lv, []).append((share, n))
            mapping = {}
            for lv, key in CODE_KEYS.items():
                cands = sorted(byl.get(lv, []), key=lambda s: (-s[0], 0 if n_in(s[1], GUESS[key]) else 1))
                mapping[key] = cands[0][1] if cands else ""
            for lv, key in NAME_KEYS.items():
                mapping[key] = _pick_field(names, key, avoid=set(codes))
            it.fields = mapping
            dates = [d for d in (_date(r.get(n, "")) for r in rows[:200] for n in names if n.lower() in DATE_FIELDS)
                     if d]
            it.date = max(dates) if dates else ""
            _read_admin(it, lay, names, cancelled)
            ds = None
            return it, ""
        nf = next((n for n in names if BRGY_FIELD.search(n.upper()) and not re.search(r"CODE|PCODE|PSGC", n.upper())
                   and sum(1 for r in rows if r.get(n)) >= 0.8 * max(1, len(rows))), "")
        if nf:
            it.role = "barangay_names"
            it.fields = {"brgy": nf}
            it.evidence = f"{_n(it.count, 'outline')} with barangay names ({nf}) but no barangay codes"
            it.problems.append(_f("W-F3", f"{it.name} has outlines but no barangay codes. I use the barangay code, "
                                  "not the name, so I cannot start with it.",
                                  "Use the PSA/NAMRIA map that has a column like PH0201506019.", file=it.name))
            return it, ""
        return None, "outlines without barangay codes"
    if kind == "lines":
        best, share, stop = "", 0.0, ""
        for n in names:
            vals = [r.get(n, "").strip() for r in rows]
            if not vals:
                continue
            road = sum(1 for v in vals if v and (v.casefold() in ROAD_TYPES or ROAD_WORDS.search(v.upper())))
            other = sum(1 for v in vals if v and v.casefold() in NOT_ROADS)
            if other / len(vals) >= ROAD_SHARE:
                stop = n
            if road / len(vals) > share:
                best, share = n, road / len(vals)
        if stop and share < ROAD_SHARE:
            return None, f"lines, but not roads (rivers, railways or power lines, in {stop})"
        it.role = "roads"
        if share >= ROAD_SHARE:
            it.fields = {"type": best}
            it.evidence = f"{_n(it.count, 'road piece')} (road type in {best})"
        else:
            it.evidence = f"{_n(it.count, 'line')}, no road type"
            it.problems.append(_f("W-C4", f"The roads file {it.name} has no road type. I use every line as a road.",
                                  "Nothing to do.", file=it.name))
        return it, ""
    if kind == "points":
        sf = next((n for n in names if SCHOOL_FIELD.search(n.upper())), "")
        if not sf:
            for n in names:
                vals = [r.get(n, "") for r in rows if r.get(n, "")]
                if len(vals) >= 0.5 * max(1, len(rows)) and \
                        sum(1 for v in vals if SCHOOL_WORDS.search(v.upper())) >= 0.3 * len(vals):
                    sf = n
                    break
        if sf:
            it.role = "schools"
            it.fields = {"name": sf}
            it.evidence = f"{_n(it.count, 'school point')} ({sf})"
            return it, ""
        return None, "points that are not schools"
    return None, "not a map or a table"


def n_in(name, cands):
    return name.lower() in {c.lower() for c in cands}


def _read_admin(it, lay, names, cancelled=None):
    """The code and name columns of a coded map, every row (no geometry): per town for a barangay map, else the names
    by code. Stores it.towns and the evidence sentence."""
    m = it.fields
    code_f = m.get(CODE_KEYS[it.level], "")
    wanted = [n for n in (code_f, m.get("brgy"), m.get("citymun"), m.get("citymun_code"), m.get("prov"),
                          m.get("prov_code"), m.get("reg"), m.get("reg_code")) if n]
    idx = {n: names.index(n) for n in wanted}
    try:
        lay.SetIgnoredFields(["OGR_GEOMETRY", "OGR_STYLE"] + [n for n in names if n not in idx])
    except RuntimeError:
        pass
    lay.ResetReading()
    towns, nocode, garbled, repaired = {}, [], 0, 0

    def get(f, key):
        n = m.get(key)
        return _val(f, idx[n]) if n in idx else ""

    for k, f in enumerate(lay):
        if cancelled and k % 5000 == 4999 and cancelled():
            break
        code, lv = parse_code(_val(f, idx[code_f]))
        nm = get(f, NAME_KEYS[it.level])
        fixed = _repair_text(nm)
        if fixed:
            garbled += 1
            repaired += 1
            nm = fixed
        if it.level != 10:
            key = _prefix(_val(f, idx[code_f]), it.level)
            if key:
                towns.setdefault(key, {"name": nm, "prov_name": get(f, "prov"), "reg_name": get(f, "reg")})
            continue
        if not code or lv != 10:
            nocode.append([f.GetFID(), nm, town_code(get(f, "citymun_code")) or ""])
            continue
        t = towns.setdefault(code[:9], {"fids": [], "codes": [], "names": [], "town_name": "", "prov_name": "",
                                        "reg_name": "", "chain": [], "moved": []})
        t["fids"].append(f.GetFID())
        t["codes"].append(code)
        t["names"].append(nm or code)
        for key, out in (("citymun", "town_name"), ("prov", "prov_name"), ("reg", "reg_name")):
            if not t[out]:
                v = get(f, key)
                t[out] = _repair_text(v) or v
        own_t = town_code(get(f, "citymun_code"))
        own_p = prov_code(get(f, "prov_code"))
        own_r, _lv = parse_code(get(f, "reg_code"))
        if own_t and own_t != code[:9]:
            t["chain"].append([nm, code, f"town {own_t}"])
        elif own_p and own_p != code[:7]:
            t["chain"].append([nm, code, f"province {own_p}"])
        if own_r and _lv == 2 and own_r != code[:4]:
            (t["moved"] if {own_r, code[:4]} & MOVED_REGIONS else t["chain"]).append([nm, code, f"region {own_r}"])
    try:
        lay.SetIgnoredFields([])
    except RuntimeError:
        pass
    lay.ResetReading()
    it.towns = towns
    it.info["nocode"] = nocode[:200]
    it.info["nocode_count"] = len(nocode)
    it.info["repaired_names"] = repaired
    it.info["cpg"] = any(p.lower().endswith(".cpg") for p in it.parts)
    what = {10: "barangay", 7: "town or city", 5: "province", 2: "region"}[it.level]
    many = {10: "barangays", 7: "towns and cities", 5: "provinces", 2: "regions"}[it.level]
    code_f_txt = f"codes in {code_f}"
    if it.level == 10:
        n = sum(len(t["codes"]) for t in towns.values())
        it.evidence = f"{_n(n, what, many)}, with PSGC codes ({code_f})"
        if len(towns) > 1:
            it.evidence += f", in {_n(len(towns), 'town')}"
        _boxes(it, towns)
    else:
        it.evidence = f"{_n(len(towns), what, many)}, with {code_f_txt}"
    if nocode:
        it.problems.append(_f("W-C12", f"{_n(len(nocode), 'outline')} of {it.name} {'has' if len(nocode) == 1 else 'have'}"
                              f" no barangay code ({_list(r[1] for r in nocode)}). They are left out.",
                              "Ask for a map with every code filled in.", file=it.name))


def _boxes(it, towns):
    """Each town's box in WGS 84: from the .shp record headers when the map is a shapefile, else from the geometries
    (small maps only)."""
    src = _srs_of(it)
    ct = _transformer(src, _wgs84()) if not it.crs.get("assumed") else None
    boxes = {}
    if it.path.lower().endswith(".shp"):
        try:
            boxes = _shp_boxes(it.path)
        except (OSError, struct.error):
            boxes = {}
    elif it.count <= 50000:
        try:
            ds, lay = _open(it.path, it.layer)
            lay.ResetReading()
            for f in lay:
                g = f.GetGeometryRef()
                if g is not None and not g.IsEmpty():
                    e = g.GetEnvelope()
                    boxes[f.GetFID()] = (e[0], e[2], e[1], e[3])
            ds = None
        except RuntimeError:
            boxes = {}
    for t in towns.values():
        t["bbox"] = _box_to(_union_box([boxes.get(fid) for fid in t["fids"]]), ct) if boxes else None


# ---------------------------------------------------------------------------------------------------- reading tables
def _decode(raw):
    encs = ("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252", "latin-1")
    for enc in encs:
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    raise ValueError("Cannot read the file's text encoding")


def _header_score(cells):
    m = PC.guess_mapping([c for c in cells if c])
    return ("precinct" in m) * 2 + ("voters" in m) + ("barangay" in m or "psgc" in m)


def _read_text_table(path):
    """A delimited text table whatever its extension, with title lines above its header skipped (W-C19)."""
    with open(path, "rb") as fh:
        raw = fh.read()
    text, enc = _decode(raw)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    hdr_i, delim = 0, ","
    for i, ln in enumerate(lines[:20]):
        d = max(",;\t|", key=lambda c: (ln.count(c), c == ","))
        cells = next(csv.reader([ln], delimiter=d), [])
        if i == 0:
            delim = d
        if _header_score(cells) >= 3:
            hdr_i, delim = i, d
            break
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim)
    headers, rows, blank, seen = None, [], 0, 0
    for cells in reader:
        if headers is None:
            if not any(c.strip() for c in cells):
                continue
            if seen < hdr_i:
                seen += 1
                continue
            headers = [c.strip() for c in cells]
            continue
        if not cells:
            blank += 1
            continue
        row = {h: (cells[i].strip() if i < len(cells) else "") for i, h in enumerate(headers)}
        row["_row"], row["_cells"] = reader.line_num, len(cells)
        rows.append(row)
    return headers or [], rows, {"encoding": PC._ENC_NAMES.get(enc, enc), "delimiter": delim, "blank_lines": blank,
                                 "single_column_hint": False, "title_lines": hdr_i}


def _read_table(path):
    """(headers, rows, info) of a POP-like table, read as pop_check reads it; a header that is not on the first line
    is found (W-C19), and a text table is read whatever its extension. Raises OSError / ValueError / csv.Error."""
    ext = os.path.splitext(path)[1].lower()
    if ext in PC.SHEETS:
        headers, rows, info = PC.read_file(path)   # title lines above the header are skipped there, as in a CSV
        info = dict(info, title_lines=len(info.get("titles") or []))
        if _header_score(headers) >= 3:
            return headers, rows, info
        for k, r in enumerate(rows[:20]):
            cand = [r.get(h, "") for h in headers]
            if _header_score(cand) >= 3:
                new = [c.strip() for c in cand]
                out = []
                for r2 in rows[k + 1:]:
                    d = {nh: r2.get(h, "") for nh, h in zip(new, headers)}
                    d["_row"], d["_cells"] = r2["_row"], r2["_cells"]
                    out.append(d)
                return new, out, dict(info, title_lines=k + 1)
        return headers, rows, info
    if ext in (".csv", ".txt"):
        headers, rows, info = PC.read_file(path)   # title lines above the header are skipped there (1.4.0)
        if _header_score(headers) >= 3 or not rows:
            return headers, rows, dict(info, title_lines=len(info.get("titles") or []))
    return _read_text_table(path)


def _is_text_table(path):
    """A file of another extension that holds a delimited table with precinct numbers (a renamed POP)."""
    try:
        if os.path.getsize(path) > 50 * 1024 * 1024:
            return False
        with open(path, "rb") as fh:
            head = fh.read(65536)
    except OSError:
        return False
    if head[:4] in (b"%PDF", b"PK\x03\x04"):
        return False
    try:
        text, _enc = _decode(head)
    except ValueError:
        return False
    if sum(1 for ch in text[:4096] if ord(ch) < 9) > 4:
        return False
    return bool(re.search(r"\b\d{4}[A-Z]\b", text)) and any(d in text for d in ",;\t|")


def _precinct_share(rows, col):
    vals = [r.get(col, "") for r in rows if (r.get(col, "") or "").strip()]
    if not vals:
        return 0.0
    return sum(1 for v in vals if _PREC.match(PC.normalize_precinct(v))) / len(vals)


def _pop_mapping(headers, rows):
    """pop_check's guess, completed by content: the precinct column (the one with the most precinct numbers) and the
    PSGC column (a column of barangay codes, even under a name like 'Brgy Code')."""
    mapping = PC.guess_mapping(headers)
    usable = [h for h in headers if h and not PC._namey(h)]
    if mapping.get("precinct") is None or _precinct_share(rows, mapping["precinct"]) < POP_SHARE:
        best = max(usable, key=lambda h: _precinct_share(rows, h), default=None)
        if best and _precinct_share(rows, best) >= POP_SHARE:
            for k in [k for k, v in mapping.items() if v == best]:
                del mapping[k]
            mapping["precinct"] = best

    def code_share(h):
        vals = [r.get(h, "") for r in rows[:SAMPLE] if (r.get(h, "") or "").strip()]
        if not vals:
            return 0.0
        return sum(1 for v in vals if parse_code(v)[1] == 10 or _DAMAGED.match(v.strip())) / len(vals)

    b = mapping.get("barangay")
    if b and "psgc" not in mapping and code_share(b) >= POP_SHARE:
        mapping["psgc"] = mapping.pop("barangay")
        used = set(mapping.values())
        rest = PC.guess_mapping([h for h in headers if h not in used])
        if rest.get("barangay"):
            mapping["barangay"] = rest["barangay"]
    if "psgc" not in mapping:
        used = set(mapping.values())
        cand = max((h for h in usable if h not in used), key=code_share, default=None)
        if cand and code_share(cand) >= POP_SHARE:
            mapping["psgc"] = cand
    return mapping


def _classify_table(path, parts, size, mtime):
    try:
        headers, rows, info = _read_table(path)
    except (OSError, ValueError, csv.Error, RuntimeError):
        return None, "a table that cannot be read"
    if not headers or not rows:
        return None, "an empty table"
    mapping = _pop_mapping(headers, rows)
    if _precinct_share(rows, mapping.get("precinct")) < POP_SHARE:
        return None, "a table, but not a POP (no column of precinct numbers such as 0001A)"
    pcol, bcol, scol, vcol = (mapping.get(k) for k in ("precinct", "barangay", "psgc", "voters"))
    ents, nums, dup, damaged, prows = {}, set(), 0, 0, 0
    tcol = next((h for h in headers if h and h not in mapping.values() and not PC._namey(h)
                 and TOWN_COL.search(re.sub(r"[^A-Z0-9 ]+", " ", h.upper())) and "VOTING" not in h.upper()
                 and "CENTER" not in h.upper()), "")
    tvals = set()
    for r in rows:
        prc = PC.normalize_precinct(r.get(pcol, ""))
        if not _PREC.match(prc):
            continue
        prows += 1
        raw = (r.get(scol, "") if scol else "").strip()
        nm = (r.get(bcol, "") if bcol else "").strip()
        if _DAMAGED.match(raw.replace(" ", "")):
            damaged += 1
        e = ents.setdefault(f"{raw.upper()}|{name_key(nm)}", {"raw": raw, "name": nm, "rows": 0, "est": 0,
                                                            "mothers": 0, "app": 0, "voters": 0, "app_voters": 0,
                                                            "letters": {}})
        e["rows"] += 1
        v = PC.parse_int(r.get(vcol, "")) if vcol else None
        if _EST.match(prc):
            e["est"] += 1
            e["voters"] += v or 0
            e["letters"][prc[4]] = e["letters"].get(prc[4], 0) + 1
            if prc.endswith("A"):
                e["mothers"] += 1
            if prc in nums:
                dup += 1
            nums.add(prc)
        elif _APP.match(prc):
            e["app"] += 1
            e["app_voters"] += v or 0
        if tcol and r.get(tcol, "").strip():
            tvals.add(r[tcol].strip().casefold())
    it = Item("pop", path, "", list(parts), prows, size=size, mtime=mtime, fields=mapping)
    stated = PC.pop_date(path, headers, rows, info)   # its date column, by the maps' own rule: never a guess
    it.date = (stated["date"] or "") if stated["where"].startswith("column") else ""
    it.info = {"entities": list(ents.values()), "encoding": info.get("encoding"), "delimiter": info.get("delimiter"),
               "blank_lines": info.get("blank_lines", 0), "title_lines": info.get("title_lines", 0),
               "has_codes": bool(scol) and any(parse_code(e["raw"])[1] == 10 or _DAMAGED.match(e["raw"])
                                               for e in ents.values()),
               "damaged": damaged, "dup_numbers": dup, "town_column": tcol, "town_values": len(tvals)}
    est = sum(e["est"] for e in ents.values())
    nb = len({e["raw"].upper() or name_key(e["name"]) for e in ents.values()})
    it.evidence = f"{_n(est, 'precinct')} in {_n(nb, 'barangay')}" + (", with PSGC codes" if scol else
                                                                        ", no barangay codes")
    return it, ""


# ---------------------------------------------------------------------------------------------------- one dataset
def _classify(kind, path, parts, size, mtime, cancelled=None):
    """[(Item or None, reason)] for one dataset (a GeoPackage gives one per layer)."""
    ext = os.path.splitext(path)[1].lower()
    if kind == "shp":
        low = {os.path.basename(p).casefold() for p in parts}
        stem = os.path.basename(path)[:-4]
        miss = [e for e in (".dbf", ".shx") if (stem + e).casefold() not in low]
        if miss:
            it = Item("broken", path, "", list(parts), size=size, mtime=mtime)
            try:
                with open(path, "rb") as fh:
                    head = fh.read(100)
                st = struct.unpack("<i", head[32:36])[0] if len(head) >= 36 else 0
            except OSError:
                st = 0
            it.info["geom"] = {1: "points", 3: "lines", 5: "polygons", 8: "points"}.get(st % 10, "unknown")
            it.evidence = f"a map file without its {' and '.join(stem + e for e in miss)}"
            why = ("so the names and codes are missing" if ".dbf" in miss else "so its outlines cannot be read")
            it.problems.append(_f("W-F2", f"{os.path.basename(path)} has no {' and no '.join(stem + e for e in miss)} "
                                  f"next to it, {why}.", "Copy every file with the same name (.shp .shx .dbf .prj "
                                  ".cpg) into one folder.", file=os.path.basename(path)))
            return [(it, "")]
        return [_classify_vector(path, "", parts, size, mtime, cancelled)]
    if kind == "vector":
        if ext == ".json":
            try:
                with open(path, "rb") as fh:
                    head = fh.read(4096)
            except OSError:
                return [(None, "a file that cannot be opened")]
            if b"Feature" not in head:
                return [(None, "not a map or a table")]
        try:
            ds = ogr.Open(path, 0)
        except RuntimeError:
            ds = None
        if ds is None:
            return [(None, "a map file that cannot be opened")]
        names = [ds.GetLayer(i).GetName() for i in range(ds.GetLayerCount())]
        ds = None
        if META_TABLE in names:
            return [(None, "a town workspace made by this add-on")]
        named = len(names) > 1 or ext in (".gpkg", ".sqlite") or os.path.isdir(path)
        out = [_classify_vector(path, nm if named else "", parts, size, mtime, cancelled) for nm in names]
        return out or [(None, "a map file with no layers")]
    if kind == "table":
        return [_classify_table(path, parts, size, mtime)]
    if kind == "image":
        return [(None, "a picture (image)")]
    if kind == "orphan":
        return [(None, f"part of a map, but {os.path.splitext(os.path.basename(path))[0]}.shp is missing")]
    if kind == "archive":
        return [(None, "an archive")]
    if kind == "pdf":
        return [(None, "a PDF file")]
    if ext not in OTHER_WORDS and _is_text_table(path):
        it, _why = _classify_table(path, parts, size, mtime)
        if it:
            return [(it, "")]
    return [(None, OTHER_WORDS.get(ext, "not a map or a table"))]


def _zip_problem(path):
    """W-C18 for a zip that holds maps or tables (its list of names is read, nothing is unpacked); None otherwise."""
    ext = os.path.splitext(path)[1].lower()
    name = os.path.basename(path)
    msg = _f("W-C18", f"Found {name}. I do not open zip files.", "Unzip it and choose the folder again.", file=name)
    if ext != ".zip":
        return msg
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
    except (zipfile.BadZipFile, OSError):
        return None
    return msg if any(os.path.splitext(n.rstrip("/"))[1].lower() in DATA_IN_ZIP for n in names) else None


# ---------------------------------------------------------------------------------------------------- the scan
def _load_cache(out_dir):
    try:
        with open(os.path.join(out_dir, CACHE_NAME), encoding="utf-8") as fh:
            data = json.load(fh)
        return data.get("entries", {}) if data.get("version") == CACHE_VERSION else {}
    except (OSError, ValueError):
        return {}


def _save_cache(out_dir, entries):
    try:
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, CACHE_NAME)
        with open(path + ".part", "w", encoding="utf-8") as fh:
            json.dump({"version": CACHE_VERSION, "entries": entries}, fh)
        os.replace(path + ".part", path)
    except OSError:
        pass   # a cache that cannot be saved only makes the next scan slower


def scan_folder(folder, extra_paths=None, progress=None, cancelled=None, out_dir=None):
    """Find the files in a folder (and in extra_paths: files or folders picked one by one) by what is inside them.

    progress(fraction, text) and cancelled() are optional; a cancelled scan returns what was found so far with
    `stopped` True. out_dir: the output folder, skipped by the walk and holding the scan cache (keyed on path, size
    and modification time). Nothing else is written. Returns a Scan."""
    t0 = time.time()
    scan = Scan(os.path.abspath(folder) if folder else "", [os.path.abspath(p) for p in (extra_paths or [])],
                os.path.abspath(out_dir) if out_dir else "")
    paths, too_many = _walk([scan.folder] + scan.extra_paths, scan.out_dir)
    scan.files_seen = len(paths)
    if too_many:
        scan.problems.append(_f("W-C18", f"The folder holds more than {MAX_FILES:,} files. I looked at the first "
                                f"{MAX_FILES:,} only.", "Choose the folder that holds only your map and POP files."))
    groups = _groups(paths)
    cache = _load_cache(scan.out_dir) if scan.out_dir else {}
    fresh = {}
    for i, (kind, path, parts) in enumerate(groups):
        if cancelled and cancelled():
            scan.stopped = True
            break
        if progress:
            progress(i / max(1, len(groups)), f"Reading {os.path.basename(path)} ({i + 1} of {len(groups)})")
        size, mtime = _stat(parts)
        if kind == "archive":
            prob = _zip_problem(path)
            if prob:
                scan.problems.append(prob)
            scan.unused.append((path, "a zip file: unzip it if it holds your files" if prob else
                                "an archive without maps or tables"))
            continue
        if kind == "pdf":
            scan.pdfs.append(path)
        sig = _signature(parts)
        if sig in cache:
            results = [(Item.from_dict(d) if d else None, why) for d, why in cache[sig]]
        else:
            try:
                results = _classify(kind, path, parts, size, mtime, cancelled)
            except (RuntimeError, OSError, ValueError, struct.error) as exc:   # one bad file never stops the scan
                results = [(None, f"a file that cannot be read ({type(exc).__name__})")]
        fresh[sig] = [(it.to_dict() if it else None, why) for it, why in results]
        for it, why in results:
            if it:
                scan.items.append(it)
            else:
                scan.unused.append((path, why))
    if scan.out_dir and not scan.stopped:
        _save_cache(scan.out_dir, fresh)
    _build_towns(scan)
    scan.seconds = time.time() - t0
    if progress:
        progress(1.0, "Done")
    return scan


def _build_towns(scan):
    towns = TownDict()
    maps = sorted(scan.of_role("barangays"), key=lambda it: (-sum(len(t["codes"]) for t in it.towns.values()),
                                                              -it.mtime))
    names_by_code, prov_names, reg_names = {}, {}, {}
    for it in scan.of_role("towns"):
        for c, t in it.towns.items():
            names_by_code.setdefault(c[:9], t)
    for it in scan.of_role("provinces"):
        for c, t in it.towns.items():
            prov_names.setdefault(c[:7], t.get("name", ""))
    for it in scan.of_role("regions"):
        for c, t in it.towns.items():
            reg_names.setdefault(c[:4], t.get("name", ""))
    for it in maps:
        for code7, t in it.towns.items():
            town = towns.get(code7) or Town(code7)
            town.maps.append(it)
            dict.__setitem__(towns, code7, town)
    # POPs: codes first, names only for a POP without usable codes (PROV-R2, PROV-R3)
    known = {c for it in maps for t in it.towns.values() for c in t["codes"]}
    for it in scan.of_role("pop"):
        _assign_pop(it, known, towns)
        for code7 in it.towns:
            town = towns.get(code7)
            if town is None:
                town = Town(code7)
                dict.__setitem__(towns, code7, town)
            town.pops.append(it)
    for code7, town in towns.items():
        town.maps.sort(key=lambda it: (-len(it.towns[code7]["codes"]), -it.count, -it.mtime))
        town.pops.sort(key=lambda it: (-it.towns[code7]["rows"], -it.mtime))
        m = town.maps[0].towns[code7] if town.maps else {}
        t = names_by_code.get(code7, {})
        town.full_name = m.get("town_name") or t.get("name") or f"Town {code7}"
        town.prov_code, town.reg_code = code7[:7], code7[:4]
        town.prov_name = m.get("prov_name") or prov_names.get(code7[:7]) or t.get("prov_name") or code7[:7]
        town.reg_name = m.get("reg_name") or reg_names.get(code7[:4]) or t.get("reg_name") or code7[:4]
        if town.maps:
            seen = {}
            for c, nm in zip(m["codes"], m["names"]):
                seen.setdefault(c, nm)
            town.barangays = sorted(seen.items())
            town.extent = m.get("bbox")
        town.roads = [r for r in scan.of_role("roads") if town.extent is None or _meets(r.extent, town.extent)]
        town.schools = [s for s in scan.of_role("schools") if town.extent is None or _meets(s.extent, town.extent)]
        if town.pops:
            town.pop_stats = dict(town.pops[0].towns[code7])
    fulls = {c: t.full_name for c, t in towns.items()}
    for c, town in towns.items():
        town.name = display_name(town.full_name, [v for k, v in fulls.items() if k != c])
    # a POP named after a town but holding another town's codes (W-F8), and PDF POPs (W-F7)
    for it in scan.of_role("pop"):
        stem = _fold(os.path.splitext(os.path.basename(it.path))[0])
        hits = [t for t in towns.values() if len(_fold(t.name)) >= 4 and _fold(t.name) in stem]
        if hits:
            best = max(hits, key=lambda t: len(_fold(t.name)))
            if best.code not in it.towns:
                it.info["name_hint"] = best.code
    scan.towns = towns
    _conflicts(scan)


def _assign_pop(it, known, towns):
    """Which towns a POP holds: by the first 7 digits of its codes; by names when it has none (the town whose
    barangays its names match); W-F10 when it holds several towns without codes."""
    ents = it.info.get("entities", [])
    nine = [e for e in ents if _old9(e["raw"])]
    old9 = False
    if nine and known:
        hit_z = sum(1 for e in nine if PC.normalize_psgc(e["raw"]) in known)
        hit_o = sum(1 for e in nine if _old9(e["raw"]) in known)
        old9 = hit_o > hit_z
    it.info["old9"] = old9
    by_town, uncoded = {}, []
    for e in ents:
        code, how = _pop_code(e["raw"], old9, known or None)
        if code:
            by_town.setdefault(code[:9], []).append(e)
        else:
            uncoded.append(e)
    rows_all = sum(e["rows"] for e in ents) or 1
    main = {}
    stray = {}
    for c, es in by_town.items():
        n = sum(e["rows"] for e in es)
        (main if n >= max(1, STRAY_SHARE * rows_all) or len(by_town) == 1 else stray)[c] = es
    if uncoded:
        keys = {}
        for code7, town in towns.items():
            if town.maps:
                t = town.maps[0].towns[code7]
                keys[code7] = {name_key(n, s) for n in t["names"] for s in (1, 2)}
        cands = list(main) if main else list(keys)
        hits = {c: sum(1 for e in uncoded if name_key(e["name"], 1) in keys.get(c, ())
                       or name_key(e["name"], 2) in keys.get(c, ())) for c in cands}
        ranked = sorted(hits, key=lambda c: -hits[c])
        if main and len(main) == 1:
            main[next(iter(main))].extend(uncoded)
        elif ranked and hits[ranked[0]] >= max(1, 0.5 * len(uncoded)):
            first = ranked[0]
            second = ranked[1] if len(ranked) > 1 else None
            spread = second and hits[second] >= max(3, 0.2 * len(uncoded)) and not main
            multi = not main and (it.info.get("town_values", 0) >= 2 or (it.info.get("dup_numbers") and spread))
            if multi:
                it.info["multi_nocode"] = True
                for c in ranked:
                    if hits[c] >= max(3, 0.2 * len(uncoded)):
                        main.setdefault(c, [])
            else:
                main.setdefault(first, []).extend(uncoded)
        elif not main and it.info.get("town_values", 0) >= 2:
            it.info["multi_nocode"] = True
        if not main:
            it.problems.append(_f("W-C6", f"I could not tell which town {os.path.basename(it.path)} is for: its "
                                  "barangays have no codes, and their names do not match one town of the map.",
                                  "Use a POP with the barangay codes, or check the barangay names.",
                                  file=os.path.basename(it.path)))
    it.info["stray"] = {c: sum(e["rows"] for e in es) for c, es in stray.items()}
    it.towns = {}
    for c, es in main.items():
        it.towns[c] = {"rows": sum(e["rows"] for e in es), "barangays": len({e["raw"].upper() or name_key(e["name"])
                                                                             for e in es}),
                       "precincts": sum(e["est"] for e in es), "mothers": sum(e["mothers"] for e in es),
                       "voters": sum(e["voters"] for e in es), "app": sum(e["app"] for e in es),
                       "app_voters": sum(e["app_voters"] for e in es)}
    if len(it.towns) > 1:
        it.evidence += f", {_n(len(it.towns), 'town')}"


def _conflicts(scan):
    """PROV-R15: two files of one kind for the same town are both kept and listed; the first is the default."""
    out = []
    for town in scan.towns.values():
        for role, cands in (("barangays", town.maps), ("pop", town.pops), ("roads", town.roads),
                            ("schools", town.schools)):
            if len(cands) > 1:
                out.append({"role": role, "town": town.code, "town_name": town.name,
                            "paths": [c.path for c in cands], "default": cands[0].path,
                            "files": [(c.name, c.size, datetime.datetime.fromtimestamp(c.mtime).date().isoformat())
                                      for c in cands]})
    scan.conflicts = out


def check_folder(scan):
    """Screen 1's rows: the files found (W-N1), the folder's problems (W-F1, W-F2, W-F3, W-C1, W-C18) and what is
    missing. Findings, worst first."""
    out = list(scan.problems)
    ok, why = scan.ready()
    if not scan.of_role("barangays"):
        out += [p for it in scan.of_role("barangay_names") for p in it.problems]
        if not scan.of_role("barangay_names"):
            out.append(_f("W-F1", _WF1, "Ask your provincial office for the map."))
    for it in scan.of_role("broken"):
        out += it.problems
    if not scan.of_role("pop"):
        out.append(_f("W-F7", why if not ok and "POP" in why else "I could not find a POP file.",
                      "Add the POP (CSV or Excel) to the folder."))
    if not scan.of_role("roads"):
        out.append(_f("W-C1", _WC1, "Add a roads file for better drafts."))
    for c in scan.conflicts:
        if c["role"] in ("barangays", "roads"):
            out.append(_f("W-C18", f"There are two {ROLES[c['role']].lower()} files for {c['town_name']}: "
                          f"{_list(f[0] for f in c['files'])}. I will use {os.path.basename(c['default'])}.",
                          "You can choose the other with Use this one."))
    for it in scan.items:
        if it.role in ("barangays", "towns", "provinces", "regions", "roads", "schools", "pop"):
            out.append(_f("W-N1", f"{ROLES[it.role]}: {it.name}, {it.evidence}.", file=it.name))
    out.append(_f("W-N1", "File names do not matter: I recognise each file by what is inside it. Nothing in the data "
                  "folder was changed."))
    order = {"fix": 0, "check": 1, "note": 2}
    return sorted(out, key=lambda f: order[f.level])


_WF1 = ("I did not find a barangay map. A barangay map has one outline for each barangay and a column of barangay "
        "codes such as PH0201506019. Ask your provincial office for the PSA/NAMRIA barangay map, then add the whole "
        "set of files (.shp .shx .dbf .prj) to the folder.")
_WC1 = ("No roads file was found. The temporary territories will be cut by land area with straight lines, not along "
        "streets. Add a roads file for better drafts.")


# ---------------------------------------------------------------------------------------------------- the dry run
@dataclass
class TownCheck:
    """The dry run of one town (screen 3). findings: FIX FIRST, PLEASE CHECK, GOOD TO KNOW (pop_check Findings: the
    wizard's W-* rows and, as they are, the POP-* rows of Check POP file). The rest is what Make needs: the files
    chosen, the barangays, how each POP barangay was matched, and the left-overs for the Match the barangays box."""
    code: str
    name: str = ""
    province: str = ""
    region: str = ""
    findings: list = field(default_factory=list)
    barangay_map: object = None
    pop: object = None
    roads: object = None
    schools: object = None
    mapping: dict = field(default_factory=dict)      # build_workspace's mapping of the barangay map
    fids: list = field(default_factory=list)         # the town's features in the barangay map
    barangays: list = field(default_factory=list)    # [(code, name)]
    pop_mapping: dict = field(default_factory=dict)
    pop_totals: dict = field(default_factory=dict)
    pop_rows: list = field(default_factory=list)     # the POP's file rows that are this town's
    matched: dict = field(default_factory=dict)      # POP barangay (code or name) -> (map code, how)
    unmatched: list = field(default_factory=list)    # [{'name', 'code', 'rows', 'suggest'}] for the Match box
    mothers: dict = field(default_factory=dict)      # map code -> mother precincts in the POP
    areas_ha: dict = field(default_factory=dict)
    pieces: dict = field(default_factory=dict)
    road_pieces: dict = field(default_factory=dict)  # map code -> road pieces inside
    plan: dict = field(default_factory=dict)         # map code -> way (from the planner)
    row_brgy: dict = field(default_factory=dict)     # POP file row -> its map code (Make joins the POP by this)
    seconds: float = 0.0
    estimate_s: float = 0.0
    stamp: dict = field(default_factory=dict, repr=False)

    def counts(self):
        return {lv: sum(1 for f in self.findings if f.level == lv) for lv in ("fix", "check", "note")}

    @property
    def can_make(self):
        return self.counts()["fix"] == 0

    def verdict(self):
        """(state, words): 'fix' / 'check' / 'good', and the banner of screen 3."""
        c = self.counts()
        if c["fix"]:
            return "fix", f"CANNOT BE MADE YET - {c['fix']} to fix first, {c['check']} to check."
        if c["check"]:
            return "check", f"CAN BE USED - 0 to fix first, {c['check']} to check."
        return "good", "GOOD TO USE - nothing to fix or check."

    def report_csv(self):
        """Save this list: levels, ids, files, rows, barangays, precinct numbers and our own sentences; no cell of a
        voter-name column (pop_check never quotes one)."""
        out = io.StringIO()
        w = csv.writer(out, lineterminator="\n")
        w.writerow(["Town", "Level", "Rule", "File", "Row", "Barangay", "Precinct", "What is wrong", "What to do"])
        for f in self.findings:
            w.writerow([self.name, LEVEL_WORDS[f.level], f.rule, f.where.get("file", ""), f.rows_text(),
                        f.where.get("brgy", ""), f.where.get("precinct", ""), f.text, f.fix])
        return out.getvalue()


def _geoms(item, fids):
    """[(fid, geometry clone or None)] of the town's features, and the layer's CRS."""
    ds, lay = _open(item.path, item.layer)
    out = []
    for fid in fids:
        try:
            f = lay.GetFeature(fid)
        except RuntimeError:
            f = None
        g = f.GetGeometryRef() if f is not None else None
        out.append((fid, g.Clone() if g is not None else None))
    ds = None
    return out


def _polygonal(g):
    """The polygons of a geometry as one MultiPolygon (a repaired outline may hold stray lines); None when empty."""
    if g is None or g.IsEmpty():
        return None
    t = ogr.GT_Flatten(g.GetGeometryType())
    if t == ogr.wkbPolygon:
        return ogr.ForceToMultiPolygon(g)
    if t == ogr.wkbMultiPolygon:
        return g
    if t == ogr.wkbGeometryCollection:
        mp = ogr.Geometry(ogr.wkbMultiPolygon)
        for i in range(g.GetGeometryCount()):
            p = _polygonal(g.GetGeometryRef(i))
            if p is not None:
                for j in range(p.GetGeometryCount()):
                    mp.AddGeometry(p.GetGeometryRef(j))
        return mp if mp.GetGeometryCount() else None
    return None


def _valid(g):
    """(geometry, state): state 'ok', 'repaired' or 'broken' (W-F13, W-N8)."""
    if g is None or g.IsEmpty():
        return None, "broken"
    g.FlattenTo2D()
    gdal.PushErrorHandler("CPLQuietErrorHandler")   # GEOS prints "Self-intersection at..." for each bad outline
    try:
        if g.IsValid():
            return _polygonal(g), "ok"
    except RuntimeError:
        pass
    finally:
        gdal.PopErrorHandler()
    try:
        fixed = _polygonal(g.MakeValid())
    except (RuntimeError, AttributeError):
        try:
            fixed = _polygonal(g.Buffer(0))
        except RuntimeError:
            fixed = None
    return (fixed, "repaired") if fixed is not None and fixed.Area() > 0 else (None, "broken")


def _env(g):
    e = g.GetEnvelope()
    return (e[0], e[2], e[1], e[3])


def _shape_checks(tc, add, town_name, geoms_m, item, utm):
    """W-C14 (overlaps and gaps), W-C15 (pieces), and the areas for W-C16. geoms_m: [(code, name, geometry in metres)]."""
    names = {c: n for c, n, _g in geoms_m}
    for c, n, g in geoms_m:
        tc.areas_ha[c] = tc.areas_ha.get(c, 0.0) + g.Area() / 1e4
        k = sum(1 for i in range(g.GetGeometryCount()) if g.GetGeometryRef(i).Area() >= PIECE_M2)
        tc.pieces[c] = tc.pieces.get(c, 0) + k
    for c, k in tc.pieces.items():
        if k >= 2:
            add(_f("W-C15", f"{names[c]} is made of {k} separate pieces (islands). Each piece will be given to one "
                   "precinct, so a territory is never cut across the sea. If a barangay has fewer pieces than "
                   "precincts, the largest piece is cut.", "Nothing to do.", brgy=names[c], brgy_key=c))
    envs = [_env(g) for _c, _nm, g in geoms_m]
    over = []
    for i in range(len(geoms_m)):
        for j in range(i + 1, len(geoms_m)):
            if not _meets(envs[i], envs[j]):
                continue
            gi, gj = geoms_m[i][2], geoms_m[j][2]
            try:
                inter = _polygonal(gi.Intersection(gj))
                a = inter.Area() if inter is not None else 0.0
            except RuntimeError:
                continue
            if a > OVERLAP_SHARE * min(gi.Area(), gj.Area()):
                over.append((geoms_m[i][1], geoms_m[j][1], a / 1e4, geoms_m[i][0]))
    for a, b, ha, c in over[:PC.CAP]:
        add(_f("W-C14", f"Barangay {a} and {b} overlap by {ha:,.1f} ha. Drafts near the line may overlap.",
               "Ask for a corrected map or fix the line first.", brgy=a, brgy_key=c))
    gaps = []
    try:
        u = ogr.Geometry(ogr.wkbMultiPolygon)
        for _c, _nm, g in geoms_m:
            for i in range(g.GetGeometryCount()):
                u.AddGeometry(g.GetGeometryRef(i))
        u = _polygonal(u.UnionCascaded())
        for i in range(u.GetGeometryCount() if u is not None else 0):
            poly = u.GetGeometryRef(i)
            for r in range(1, poly.GetGeometryCount()):
                hole = ogr.Geometry(ogr.wkbPolygon)
                hole.AddGeometry(poly.GetGeometryRef(r).Clone())
                if hole.Area() > GAP_M * GAP_M and not hole.Buffer(-GAP_M / 2).IsEmpty():
                    gaps.append(hole)
    except RuntimeError:
        gaps = []
    if gaps:
        gaps = [h for h in gaps if not _covered_elsewhere(item, tc.fids, h, utm)]
    if gaps:
        add(_f("W-C14", f"The barangay outlines of {town_name} leave {_n(len(gaps), 'gap')} wider than {GAP_M:.0f} m "
               f"inside the town ({sum(h.Area() for h in gaps) / 1e4:,.1f} ha). Drafts there may leave land "
               "outside every precinct.", "Ask for a corrected map or fix the line first."))


def _covered_elsewhere(item, fids, hole_m, utm):
    """True when a hole in the town is land of the map's other features (a barangay of another town inside it)."""
    if utm is None:
        return False
    try:
        src = _srs_of(item)
        ct = _transformer(utm, src)
        h = hole_m.Clone()
        h.Transform(ct)
        ds, lay = _open(item.path, item.layer)
        lay.SetSpatialFilter(h)
        mine, cov = set(fids), 0.0
        for f in lay:
            if f.GetFID() in mine or f.GetGeometryRef() is None:
                continue
            g = f.GetGeometryRef().Clone()
            g.Transform(_transformer(src, utm))
            inter = _polygonal(g.Intersection(hole_m))
            cov += inter.Area() if inter is not None else 0.0
        ds = None
        return cov >= 0.9 * hole_m.Area()
    except RuntimeError:
        return False


def _load_roads(road_item, box_wgs, cache):
    """The road lines inside a box (WGS 84), read with a box filter and no attributes (PROV-R14): a national roads
    file is never read whole. cache keeps them for the next town of a province. Returns (box in the file's CRS,
    [(envelope, geometry)])."""
    src = _srs_of(road_item)
    to_src = _transformer(_wgs84(), src) if not road_item.crs.get("assumed") else None
    box = _box_to(box_wgs, to_src)
    key = (road_item.path, road_item.layer)
    loaded = cache.get(key)
    if loaded is not None and _inside(box, loaded[0]):
        return loaded
    ds, lay = _open(road_item.path, road_item.layer)
    try:
        lay.SetIgnoredFields(["OGR_STYLE"] + _field_names(lay))
    except RuntimeError:
        pass
    if box:
        lay.SetSpatialFilterRect(box[0], box[1], box[2], box[3])
    feats = []
    for f in lay:
        g = f.GetGeometryRef()
        if g is not None and not g.IsEmpty():
            g = g.Clone()
            g.FlattenTo2D()
            feats.append((_env(g), g))
    ds = None
    cache[key] = (box, feats)
    return cache[key]


def _roads_cover(road_item, geoms_wgs, town_box, cache):
    """({map code: road pieces inside}, road pieces of the town). geoms_wgs: [(code, geometry in WGS 84)]."""
    src = _srs_of(road_item)
    loaded = _load_roads(road_item, town_box, cache)
    box = _box_to(town_box, _transformer(_wgs84(), src) if not road_item.crs.get("assumed") else None)
    to_road = _transformer(_wgs84(), src) if not road_item.crs.get("assumed") else None
    brgys = []
    for code, g in geoms_wgs:
        h = g.Clone()
        if to_road is not None:
            h.Transform(to_road)
        brgys.append((code, _env(h), h))
    cover = {c: 0 for c, _e, _g in brgys}
    used = 0
    for env, g in loaded[1]:
        if not _meets(env, box):
            continue
        hit = False
        for c, e, h in brgys:
            if _meets(env, e):
                try:
                    if h.Intersects(g):
                        cover[c] += 1
                        hit = True
                except RuntimeError:
                    continue
        used += hit
    return cover, used


def _inside(a, b):
    return bool(a and b) and b[0] <= a[0] and b[1] <= a[1] and a[2] <= b[2] and a[3] <= b[3]


def output_checks(out_dir, town_name):
    """W-F11 and W-F12 for a save folder chosen on screen 4: [Finding] (empty when it can be used)."""
    found = []
    _output_checks(found.append, out_dir, town_name)
    return found


def _output_checks(add, out_dir, town_name):
    """W-F11 and W-F12: the output folder can be written, has room, and its path is short enough for Windows."""
    folder = os.path.abspath(out_dir)
    target = os.path.join(folder, f"{safe_name(town_name)}_Precincts.gpkg.part")
    if len(target) > MAX_PATH:
        add(_f("W-F12", f"The save path is too long for Windows ({len(target)} characters).",
               "Choose a shorter folder, for example C:\\COMELEC."))
    probe_dir = folder
    while probe_dir and not os.path.isdir(probe_dir):
        parent = os.path.dirname(probe_dir)
        if parent == probe_dir:
            break
        probe_dir = parent
    ok = True
    try:
        probe = os.path.join(probe_dir, f".start-write-test-{os.getpid()}")
        with open(probe, "wb") as fh:
            fh.write(b"")
        os.remove(probe)
        ok = shutil.disk_usage(probe_dir).free >= MIN_FREE
    except OSError:
        ok = False
    if not ok:
        add(_f("W-F11", f"I cannot save in {folder}. The folder is read-only or full.",
               "Choose another folder, for example Documents."))


def _normalise_plan(result):
    """The planner's answer as {map code: way}, way one of WAYS."""
    out = {}
    items = result.items() if isinstance(result, dict) else (
        (getattr(r, "code", None) or (r.get("code") if isinstance(r, dict) else None), r) for r in (result or []))
    for code, v in items:
        if isinstance(v, dict):
            v = v.get("way")
        elif not isinstance(v, (str, int)) and v is not None:
            v = getattr(v, "way", None)
        w = v if v in WAYS else _WAY_ALIASES.get(v if not isinstance(v, str) else v.lower().replace(" ", "_"), "none")
        c = PC.normalize_psgc(code) or code
        if c:
            out[c] = w
    return out


def check_town(scan, code7, out_dir=None, planner=None, _stamp=None, _roads_cache=None):
    """The dry run of one town (screen 3): every W-F, W-C and W-N check of section 11, plus every finding of Check POP
    file on the town's POP rows (W-C20 and W-F7, shown as they are, with their POP-* ids). Nothing is written (W-F11
    makes and deletes one small file in out_dir).

    planner: optional, planner(scan, code7, tc) -> {barangay code: way}, way 'streets', 'straight', 'islands', 'whole'
    or 'none' (or 1-5, or objects/dicts with .way / ['way']): how each barangay's temporary territories would be made.
    tc is this TownCheck, its files and POP matching already filled (batch.planner makes the town with them).
    Without it the W-N7 line is left out. Returns a TownCheck; its verdict is FIX FIRST when any row is."""
    t0 = time.time()
    code = town_code(code7) or str(code7)
    town = scan.towns.get(code)
    tname = town.name if town else code
    tc = TownCheck(code, tname, town.prov_name if town else "", town.reg_name if town else "")
    tc.stamp = _stamp if _stamp is not None else stamp(scan)
    found = []
    add = found.append
    roads_cache = _roads_cache if _roads_cache is not None else {}

    # ---- the folder: the barangay map
    maps = town.maps if town else []
    for p in scan.problems:
        add(p)
    broken = [it for it in scan.of_role("broken") if it.info.get("geom") in ("polygons", "unknown")]
    if not maps:
        if scan.of_role("barangays"):
            add(_f("W-F6", f"The map has no barangay of {tname} (codes beginning {code}).",
                   "Choose another town or another map."))
        elif scan.of_role("barangay_names"):
            for it in scan.of_role("barangay_names"):
                add(_f("W-F3", f"This map has outlines but no barangay codes ({it.name}, {_n(it.count, 'outline')}). "
                       "I use the barangay code, not the name, so I cannot start.",
                       "Use the PSA/NAMRIA map that has a column like PH0201506019.", file=it.name))
        else:
            add(_f("W-F1", _WF1, "Ask your provincial office for the map."))
        for it in broken:
            found.extend(it.problems)
    else:
        for it in broken:
            for p in it.problems:
                add(_f(p.rule, p.text, p.fix, level="check", file=p.where.get("file", "")))

    bmap = scan.pick("barangays", code, maps) if maps else None
    geoms_m, geoms_wgs, town_box = [], [], None
    if bmap is not None and code in bmap.towns:
        t = bmap.towns[code]
        tc.barangay_map, tc.mapping, tc.fids = bmap, dict(bmap.fields), list(t["fids"])
        pairs = list(zip(t["fids"], t["codes"], t["names"]))
        seen = {}
        for _fid, c, nm in pairs:
            seen.setdefault(c, []).append(nm)
        tc.barangays = sorted((c, v[0]) for c, v in seen.items())
        if len(maps) > 1:
            others = [m for m in maps if m is not bmap]
            add(_f("W-C18", f"There are two barangay maps for {tname}. I used {bmap.name} "
                   f"({_n(len(t['codes']), 'barangay')} of {tname}) and left {_list(m.name for m in others)}.",
                   "You can choose the other with Use this one.", file=bmap.name))
        for c, nms in seen.items():                                                     # W-F4
            if len(nms) > 1:
                add(_f("W-F4", f"Two barangays of {tname} have the same code {c} ({' and '.join(nms[:3])}). I cannot "
                       "tell them apart.", "Ask for a corrected map.", brgy=nms[0], brgy_key=c, file=bmap.name))
        for p in bmap.problems:
            if p.rule != "W-C12":
                add(p)
        nocode = [r for r in bmap.info.get("nocode", []) if r[2] == code]
        chain = t.get("chain", [])
        if chain or nocode:                                                             # W-C12
            ex = chain[0] if chain else None
            txt = (f"{_n(len(chain), 'barangay')} {'has a code that does' if len(chain) == 1 else 'have codes that do'}"
                   f" not fit {'its' if len(chain) == 1 else 'their'} town (for example {ex[0]}: its code is {ex[1]}, "
                   f"the map says {ex[2]}). I used the barangay code only." if chain else "")
            if nocode:
                txt += (" " if txt else "") + (f"{_n(len(nocode), 'outline')} of {tname} {'has' if len(nocode) == 1 else 'have'} "
                                               f"no barangay code ({_list(r[1] for r in nocode)}); left out.")
            add(_f("W-C12", txt, "Please check these.", file=bmap.name))
        for nm, c, claim in t.get("moved", [])[:1]:                                    # W-N10
            add(_f("W-N10", f"This town's region code differs between the codes and the map's region column "
                   f"({c[2:4]} and {claim.split()[-1][2:]}). I used the barangay code only.", file=bmap.name))
        if bmap.crs.get("assumed"):                                                     # W-C13
            add(_f("W-C13", "The map has no position file (.prj). The numbers look like latitude/longitude, so I "
                   "assumed WGS 84.", "Ask for the .prj file if the map does not line up.", file=bmap.name))
        elif bmap.crs.get("old"):
            add(_f("W-C13", "The map uses the old Luzon 1911 position system. It can be up to about 150 m off against "
                   "satellite pictures (guess).", "Ask for a PRS92 or WGS 84 copy.", file=bmap.name))
        if bmap.info.get("repaired_names") and not bmap.info.get("cpg"):              # W-N6
            add(_f("W-N6", "The map's names were saved without a code page. I read them as UTF-8 and they now show "
                   "correctly (for example Peñablanca).", file=bmap.name))
        # the outlines
        try:
            raw = _geoms(bmap, tc.fids)
        except RuntimeError:
            raw = []
        src = _srs_of(bmap)
        to_wgs = _transformer(src, _wgs84()) if not bmap.crs.get("assumed") else None
        good, repaired, broken_names = [], [], []
        for (fid, g), (_f2, c, nm) in zip(raw, pairs):
            vg, state = _valid(g)
            if state == "broken":
                broken_names.append(nm)
                continue
            if state == "repaired":
                repaired.append(nm)
            w = vg.Clone()
            if to_wgs is not None:
                try:
                    w.Transform(to_wgs)
                except RuntimeError:
                    broken_names.append(nm)
                    continue
            good.append((c, nm, vg, w))
        if pairs and not good:                                                          # W-F13
            add(_f("W-F13", f"The outlines of {tname} are empty or broken in this map file.",
                   "Ask for another copy.", file=bmap.name))
        elif broken_names:
            add(_f("W-F13", f"{_n(len(broken_names), 'outline')} of {tname} {'is' if len(broken_names) == 1 else 'are'} "
                   f"empty or broken: {_list(broken_names)}. {'It' if len(broken_names) == 1 else 'They'} will get "
                   "no territory.", "Ask for another copy, or draw them yourself.", level="check", file=bmap.name))
        if repaired:                                                                     # W-N8
            add(_f("W-N8", f"{_n(len(repaired), 'outline')} {'was' if len(repaired) == 1 else 'were'} invalid "
                   "(self-crossing). I repaired them in the new file only.", file=bmap.name))
        if good:
            town_box = _union_box([_env(w) for _c, _n2, _g, w in good])
            if not _meets(town_box, PH_BOX):                                            # W-F5
                ex = _env(good[0][2])
                add(_f("W-F5", f"The positions in the map file do not fall in the Philippines (for example "
                       f"{ex[0]:,.0f}, {ex[1]:,.0f}{' with no position file' if bmap.crs.get('assumed') else ''}).",
                       "Ask where the file came from, or ask for the .prj file.", file=bmap.name))
            else:
                lon, lat = (town_box[0] + town_box[2]) / 2, (town_box[1] + town_box[3]) / 2
                epsg = utm_epsg(lon, lat)
                zone = epsg % 100
                utm = osr.SpatialReference()
                utm.ImportFromEPSG(epsg)
                utm.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
                to_m = _transformer(_wgs84(), utm)
                for c, nm, _g, w in good:
                    m = w.Clone()
                    m.Transform(to_m)
                    geoms_m.append((c, nm, _polygonal(m) or m))
                    geoms_wgs.append((c, w))
                edge = min(lon - (zone * 6 - 186), (zone * 6 - 180) - lon)
                where = "in the middle of" if edge > 1.0 else "near the edge of"
                crs_txt = (f"{bmap.crs.get('name') or 'its own system'}" +
                           (f" (EPSG:{bmap.crs['epsg']})" if bmap.crs.get("epsg") else ""))
                add(_f("W-N3", f"The map is in {crs_txt}. The workspace is stored in WGS 84. Distances use UTM zone "
                       f"{zone}N. {tname} is at {lon:.1f} E, {where} zone {zone}N.", file=bmap.name))
                _shape_checks(tc, add, tname, geoms_m, bmap, utm)
        more = bmap.count > len(t["codes"])
        add(_f("W-N1", f"Barangay map: {bmap.name}, {_n(bmap.count, 'barangay')}, codes in "
               f"{bmap.fields.get('brgy_code')}." + (f" Only the {_n(len(t['codes']), 'barangay')} of {tname} were "
                                                     "read." if more else ""), file=bmap.name))

    # ---- the POP
    pops = town.pops if town else []
    pop = scan.pick("pop", code, pops)
    if pop is None:
        hint = next((p for p in scan.of_role("pop") if p.info.get("name_hint") == code and p.towns), None)
        pdf = next((p for p in scan.pdfs if len(_fold(tname)) >= 4 and _fold(tname) in _fold(os.path.basename(p))),
                   None)
        if hint is not None:                                                           # W-F8
            other = next(iter(hint.towns))
            oname = scan.towns[other].name if other in scan.towns else other
            add(_f("W-F8", f"{hint.name} belongs to {oname} (its barangay codes begin {other}), but you chose "
                   f"{tname} ({code}).", "Choose the other town, or give the right POP.", file=hint.name))
        elif pdf:                                                                        # W-F7
            add(_f("W-F7", f"Found {os.path.basename(pdf)}. I cannot read PDF files.", "Ask for the CSV or Excel "
                   "version of the POP, or open the PDF's table in Excel and save it as .xlsx.",
                   file=os.path.basename(pdf)))
        else:
            add(_f("W-F7", f"I did not find a POP file for {tname}. A POP file is a table (CSV or Excel) with one row "
                   "per precinct, such as 0001A, and its registered voters.", "Add the POP of this town to the "
                   "folder, then check again."))
    else:
        _check_pop(scan, tc, add, pop, pops, code, tname)

    # ---- the size of the town
    nb = len(tc.barangays)
    nprec = tc.pop_totals.get("est_rows", 0)
    if nb > BIG_BRGYS or nprec > BIG_PRECINCTS:                                        # W-C21
        add(_f("W-C21", f"{tname} has {_n(nb, 'barangay')} and {_n(nprec, 'precinct')}. Making the draft can take "
               f"up to {max(1, round(SEC_PER_BRGY * nb * 3 / 60))} minutes (guess). You can press Stop at any time.",
               "Nothing to do."))
    for c, k in sorted(tc.mothers.items()):                                            # W-C16
        ha = tc.areas_ha.get(c)
        if ha is not None and k > 1 and ha / k < SMALL_HA:
            nm = dict(tc.barangays).get(c, c)
            add(_f("W-C16", f"Barangay {nm} ({ha:,.1f} ha) has {_n(k, 'precinct')}. The drafts will be very small.",
                   "Consider drawing them yourself.", brgy=nm, brgy_key=c))

    # ---- roads and schools
    roads_all = scan.of_role("roads")
    reach = [r for r in (town.roads if town else []) if town_box is None or _meets(r.extent, town_box)]
    if not roads_all:
        add(_f("W-C1", _WC1, "Add a roads file for better drafts."))
    elif not reach:
        add(_f("W-C3", f"The roads file{'s' if len(roads_all) > 1 else ''} {_list(r.name for r in roads_all)} "
               f"{'does' if len(roads_all) == 1 else 'do'} not reach {tname}. "
               f"{'It is' if len(roads_all) == 1 else 'They are'} for another place, so I will not use "
               f"{'it' if len(roads_all) == 1 else 'them'}.", "Add a roads file of this town for better drafts."))
    if reach and geoms_wgs:
        best = None
        for r in reach:
            try:
                cover, used = _roads_cover(r, geoms_wgs, town_box, roads_cache)
            except RuntimeError:
                continue
            score = (sum(1 for v in cover.values() if v), used)
            if best is None or score > best[0]:
                best = (score, r, cover, used)
        choice = scan.pick("roads", code, [b for b in reach])
        if best is not None:
            if choice is not best[1] and any(scan.choices.get(k) for k in (("roads", code), ("roads", "*"))):
                try:
                    cover, used = _roads_cover(choice, geoms_wgs, town_box, roads_cache)
                    best = ((0, used), choice, cover, used)
                except RuntimeError:
                    pass
            _s, r, cover, used = best
            tc.roads, tc.road_pieces = r, cover
            if len(reach) > 1:
                add(_f("W-C18", f"There are two roads files for {tname}. I used {r.name} and left "
                       f"{_list(x.name for x in reach if x is not r)}.", "You can choose the other with Use this one.",
                       file=r.name))
            for p in r.problems:
                add(p)
            missing = [c for c, v in cover.items() if not v]
            if missing:                                                                  # W-C2
                nm = dict(tc.barangays)
                add(_f("W-C2", f"The roads cover {len(cover) - len(missing)} of the {len(cover)} barangays of {tname}. "
                       f"The {_n(len(missing), 'other')} ({_list(nm.get(c, c) for c in missing)}) will be divided by "
                       "land area with straight lines.", "Nothing, or add their roads.", file=r.name))
            add(_f("W-N4", f"Only the town was read from {r.name} ({_n(r.count, 'piece')}; {used:,} used).",
                   file=r.name))
    elif reach and not geoms_wgs:
        tc.roads = scan.pick("roads", code, reach)
    sch = [s for s in (town.schools if town else []) if town_box is None or _meets(s.extent, town_box)]
    if sch:                                                                              # W-N9
        tc.schools = scan.pick("schools", code, sch)
        add(_f("W-N9", f"Schools: {tc.schools.name}, kept for reference only. They do not change the drafts.",
               file=tc.schools.name))

    # ---- the output folder
    if out_dir:
        _output_checks(add, out_dir, tname)

    # ---- how the territories will be made (the planner, another module)
    if planner is not None and tc.barangays and not any(f.level == "fix" for f in found):
        try:
            tc.plan = _normalise_plan(planner(scan, code, tc))
        except Exception:  # noqa: BLE001 - the dry run says so in words, never with a Python error
            tc.plan = {}
            add(_f("W-N7", "I could not work out in advance how the temporary territories will be made.",
                   "Press Check again. If it stays, make the town and look at each barangay.", level="check"))
        if tc.plan:
            k = {w: sum(1 for v in tc.plan.values() if v == w) for w in WAYS}
            words = {"streets": "along streets by land area", "straight": "by straight cuts",
                     "islands": "one island or piece each",
                     "whole": lambda n: f"whole barangay{'s' if n != 1 else ''} (one precinct)"}
            parts = []
            for w in ("streets", "straight", "islands", "whole"):
                if k[w]:
                    txt = words[w](k[w]) if callable(words[w]) else words[w]
                    lead = _n(k[w], "barangay") if not parts and w != "whole" else f"{k[w]:,}"
                    parts.append(f"{lead} {txt}")
            add(_f("W-N7", f"Temporary territories: {', '.join(parts) or 'none'}. They are drafts made by fixed rules. "
                   "Drafts with the same inputs are always the same. No AI is used."))
            if k["none"]:
                nm = dict(tc.barangays)
                left = [nm.get(c, c) for c, w in tc.plan.items() if w == "none"]
                add(_f("W-N7", f"{_n(len(left), 'barangay')} cannot be divided by the rules and will be listed under "
                       f"Still to draw: {_list(left)}.", "Draw them yourself in 2 Draw.", level="check"))

    # ---- time
    tc.seconds = time.time() - t0
    tc.estimate_s = round(SEC_PER_BRGY * max(1, nb) + 3)
    add(_f("W-N11", f"The check took {max(1, round(tc.seconds))} second{'s' if round(tc.seconds) != 1 else ''}. "
           f"Making the file will take about {tc.estimate_s:.0f} seconds (guess)."))
    order = {"fix": 0, "check": 1, "note": 2}
    tc.findings = sorted(found, key=lambda f: order[f.level])
    return tc


def town_rows(tc):
    """(headers, rows) of the town's POP rows, read as the dry run read them (a header below title lines found, the
    other towns' rows of a several-town POP left out): what Make imports, joined by tc.row_brgy."""
    headers, rows, _info = _read_table(tc.pop.path)
    mine = set(tc.pop_rows)
    return headers, [r for r in rows if r.get("_row") in mine]


def _check_pop(scan, tc, add, pop, pops, code, tname):
    """The POP rows of the town: Check POP file's findings as they are (W-C20, W-F7), then how they fit the map
    (W-F8, W-F9, W-F10, W-C6 to W-C11, W-C17, W-C18, W-C19, W-N2, W-N5)."""
    tc.pop = pop
    fname = pop.name
    if len(pops) > 1:
        others = [p for p in pops if p is not pop]
        same = all(_hash(p.path) == _hash(pop.path) for p in others)
        if same:
            add(_f("W-N1", f"{fname} and {_list(p.name for p in others)} hold the same POP. I used {fname}.",
                   file=fname))
        else:
            add(_f("W-C18", f"There are two POP files for {tname}: {fname} and {_list(p.name for p in others)}. I "
                   f"used {fname} ({_n(pop.towns.get(code, {}).get('rows', 0), 'row')} of {tname}).",
                   "Choose the right one with Use this one.", file=fname))
    if pop.info.get("multi_nocode"):                                                     # W-F10
        add(_f("W-F10", f"{fname} has barangays of several towns, and it has no barangay codes"
               + (f" (only a column {pop.info.get('town_column')} that says which town)" if pop.info.get("town_column")
                  else ", and no column that says which town") + ".", "Split it into one file per town.", file=fname))
        return
    try:
        headers, rows, info = _read_table(pop.path)
    except FileNotFoundError:
        add(_f("POP-P1", "The file cannot be opened.", "Check that it still exists and is not open in another program.",
               level="fix", file=fname))
        return
    except (OSError, ValueError, csv.Error, RuntimeError):
        add(_f("POP-P1", "The file cannot be read.", "Open it in Excel and save it again as CSV.", level="fix",
               file=fname))
        return
    mapping = dict(pop.fields) if all(v in headers for v in pop.fields.values()) else _pop_mapping(headers, rows)
    tc.pop_mapping = mapping
    pcol, scol, bcol = mapping.get("precinct"), mapping.get("psgc"), mapping.get("barangay")
    map_codes = {c for c, _n2 in tc.barangays}
    known = {c for t in scan.towns.values() for c, _n2 in t.barangays} or None
    old9 = pop.info.get("old9", False)

    def row_code(r):
        return _pop_code(r.get(scol, "") if scol else "", old9, known)

    towns_in = {}
    for r in rows:
        if not _PREC.match(PC.normalize_precinct(r.get(pcol, "") if pcol else "")):
            continue
        c, _how = row_code(r)
        if c:
            towns_in[c[:9]] = towns_in.get(c[:9], 0) + 1
    coded_rows = sum(towns_in.values())
    if towns_in and code not in towns_in:                                                # W-F8
        other = max(towns_in, key=towns_in.get)
        oname = scan.towns[other].name if other in scan.towns else other
        add(_f("W-F8", f"{fname} belongs to {oname} (its barangay codes begin {other}), but you chose {tname} "
               f"({code}).", "Choose the other town, or give the right POP.", file=fname))
        return
    mine = []
    stray = {}
    town_names = {name_key(n, s) for _c, n in tc.barangays for s in (1, 2)}
    for r in rows:
        c, how = row_code(r)
        if c and c[:9] != code:
            if _PREC.match(PC.normalize_precinct(r.get(pcol, "") if pcol else "")):
                stray.setdefault(c[:9], []).append(r["_row"])
            continue
        if not c and len(towns_in) > 1:
            nm = r.get(bcol, "") if bcol else ""
            if not nm or (name_key(nm, 1) not in town_names and name_key(nm, 2) not in town_names):
                continue
        mine.append(r)
    tc.pop_rows = [r["_row"] for r in mine]
    if len(towns_in) > 1:
        big = {c: n for c, n in towns_in.items() if c != code and n >= max(1, STRAY_SHARE * coded_rows)}
        small = {c: stray[c] for c in stray if c not in big}
        if big:
            add(_f("W-N5", f"{fname} holds the barangays of {_n(len(big) + 1, 'town')}. I used the "
                   f"{_n(towns_in.get(code, 0), 'row')} of {tname}.", file=fname))
        for c, rws in small.items():                                                    # a stray code (W-C12)
            oname = scan.towns[c].name if c in scan.towns else c
            add(_f("W-C12", f"{_n(len(rws), 'row')} of {fname} {'has' if len(rws) == 1 else 'have'} a barangay code "
                   f"of another town ({c}, {oname}). I left {'it' if len(rws) == 1 else 'them'} out of {tname}.",
                   "Check the code in the Barangay PSGC column.", rows=rws, file=fname))
    findings, totals = PC.check_rows(headers, mine, mapping, None, info)
    tc.pop_totals = totals
    for f in findings:                                                                  # W-C20, W-F7: as they are
        f.where["file"] = fname
        add(f)
    if info.get("title_lines"):                                                         # W-C19
        add(_f("W-C19", f"I skipped {_n(info['title_lines'], 'title line')} at the top of {fname}.", level="note",
               file=fname))
    if info.get("encoding"):                                                            # W-N5
        sep = {",": "comma", ";": "semicolon", "\t": "tab", "|": "bar"}.get(info.get("delimiter"), "")
        add(_f("W-N5", f"I read {fname} as {info['encoding']}" + (f", separator {sep}" if sep else "")
               + (f", {_n(info['blank_lines'], 'blank row')} skipped" if info.get("blank_lines") else "") + ".",
               file=fname))
    # ---- matching the POP barangays to the map (codes first, PROV-R2; names only without a usable code, PROV-R3)
    ents, damaged_rows, converted = {}, [], set()
    for r in mine:
        prc = PC.normalize_precinct(r.get(pcol, "") if pcol else "")
        if not _PREC.match(prc):
            continue
        c, how = row_code(r)
        nm = (r.get(bcol, "") if bcol else "").strip()
        if how == "damaged":
            damaged_rows.append(r["_row"])
        key = c or nm
        if not key:
            continue
        e = ents.setdefault(key, {"code": c, "name": nm, "rows": [], "how": how, "mothers": 0})
        e["rows"].append(r["_row"])
        if not e["name"] and nm:
            e["name"] = nm
        if _EST.match(prc) and prc.endswith("A"):
            e["mothers"] += 1
        if how == "converted":
            converted.add(c)
    # the add-on's one rule (pop_check.match_barangays), as Import POP: codes first; a code that is not on the map is
    # never rescued by name; a code and a name that point to two barangays belong to neither (POP-L5)
    by_code = [e for e in ents.values() if e["code"]]
    by_name = [e for e in ents.values() if not e["code"]]
    manual = {n: PC.normalize_psgc(m) or m for n, m in scan.matches.get(code, {}).items()}
    rule = PC.match_barangays([(PC.normalize_psgc(c) or c, c, n) for c, n in tc.barangays],
                              [(e["code"] or "", e["name"]) for e in ents.values()], manual)
    hits, left, unknown, conflicts = {}, [], [], []
    for e in ents.values():
        bid, how = rule[(e["code"] or "", e["name"])]
        if bid is not None:
            if e["code"] and how == "code":
                tc.matched[e["code"]] = (bid, "converted" if e["how"] == "converted" else "code")
            else:
                tc.matched[e["code"] or e["name"]] = (bid, how)
                hits[e["name"]] = (bid, how)
        elif how == "conflict":
            conflicts.append(e)
        elif e["code"]:
            unknown.append(e)
        else:
            left.append(e["name"])
    for e in ents.values():
        c = tc.matched.get(e["code"] or e["name"], (None,))[0]
        if c:
            tc.mothers[c] = tc.mothers.get(c, 0) + e["mothers"]
            tc.row_brgy.update((rn, c) for rn in e["rows"])
    names_by_code = dict(tc.barangays)
    tc.unmatched = []
    for n in left:
        e = next(x for x in by_name if x["name"] == n)
        s = suggest(tc.barangays, n)
        tc.unmatched.append({"name": n, "code": "", "rows": e["rows"], "suggest": s})
    if tc.barangays and ents and not tc.matched:                                        # W-F9
        add(_f("W-F9", f"None of the {_n(len(ents), 'barangay')} in the POP match a barangay of {tname} on the map. "
               "The POP may be for another town, or the map is for another year. I cannot continue.",
               "Choose the right POP or the right map.", file=fname))
        return
    if not tc.barangays:
        return
    if unknown or left:                                                                  # W-C6
        shown = [f"{e['name'] or 'no name'} ({e['code']})" for e in unknown] + left
        add(_f("W-C6", f"The POP has {_n(len(shown), 'barangay')} that {'is' if len(shown) == 1 else 'are'} not on "
               f"the map: {_list(shown)}. They may be new or renamed since the map was made. Their precincts are in "
               "the table but get no territory: the panel lists them under Needs your attention.",
               "Check them with the provincial office." + (" Match the names in the Match the barangays box."
                                                           if left else ""),
               rows=[r for e in unknown for r in e["rows"]][:50], file=fname))
    for e in conflicts:                                                                  # POP-L5, as Import POP
        other = next((c for c, nm in tc.barangays if PC.name_key(nm) == PC.name_key(e["name"])), "")
        add(_f("POP-L5", f"The code {e['code']} and the name {e['name']} point to two barangays on the map "
               f"({names_by_code.get(e['code'], e['code'])} and {names_by_code.get(other, e['name'])}). "
               f"{'Its precinct gets' if e['mothers'] == 1 else 'Its precincts get'} no territory.",
               "Correct the code or the name in the POP.", level=PC.RULE_LEVEL["POP-L5"], rows=e["rows"][:50],
               file=fname))
    used = {c for c, _h in tc.matched.values()}
    absent = [names_by_code[c] for c in sorted(names_by_code) if c not in used]
    if absent:                                                                           # W-C7
        add(_f("W-C7", f"The map has {_n(len(absent), 'barangay')} that {'is' if len(absent) == 1 else 'are'} not in "
               f"the POP: {_list(absent)}. {'It' if len(absent) == 1 else 'They'} will be made with no precincts.",
               "Check that the POP lists them.", file=fname))
    if by_name:                                                                          # W-C8
        exact = sum(1 for _c, h in hits.values() if h == "name")
        tidy = sum(1 for _c, h in hits.values() if h == "tidied")
        man = sum(1 for _c, h in hits.values() if h == "manual")
        lead = ("The POP has no barangay codes, so I" if not by_code and not damaged_rows else
                f"{_n(sum(len(e['rows']) for e in by_name), 'row')} of the POP have no usable barangay code, so I")
        txt = (f"{lead} matched {_n(len(hits), 'barangay')} by name: {exact} exactly, {tidy} after tidying (STA. to "
               "Santa)" + (f", {man} chosen by you" if man else "") + ". Please look at them.")
        if left:
            sug = [f"{u['name']} to {u['suggest'][1]}" for u in tc.unmatched if u["suggest"]]
            txt += (f" {_n(len(left), 'name')} {'is' if len(left) == 1 else 'are'} left for the Match the barangays "
                    f"box: {_list(left)}." + (f" Closest on the map: {_list(sug)}." if sug else ""))
        add(_f("W-C8", txt, "Look at the matches, and match the rest in the Match the barangays box.", file=fname))
        reps = {}
        for c, nm in tc.barangays:
            reps.setdefault(name_key(nm, 2), []).append(nm)
        risky = [n for v in reps.values() if len(v) > 1 for n in v]
        risky += [nm for _c, nm in tc.barangays if (re.search(r"\d", nm) or _ROMAN.search(nm.upper()))
                  and nm not in risky]
        if risky:                                                                        # W-C9
            add(_f("W-C9", f"Barangay names repeat or hold numbers in {tname} ({_list(risky)}). Names are not enough "
                   "here.", "Use a POP that has the barangay codes.", file=fname))
    if damaged_rows:                                                                     # W-C10
        add(_f("W-C10", f"Excel has damaged the barangay codes in {_n(len(damaged_rows), 'row')} (for example "
               "2.02E+08). I matched those rows by name.", "To fix it, ask for the original file, or set the column to "
               "Text in Excel and type the codes again.", rows=damaged_rows[:50], file=fname))
    if converted:                                                                        # W-C11
        ok = len(converted & map_codes)
        if ok == len(converted):
            add(_f("W-C11", f"The POP uses the older 9-digit codes. I converted them to 10 digits and all {ok} are on "
                   "the map.", level="note", file=fname))
        else:
            add(_f("W-C11", f"The POP uses the older 9-digit codes. {ok} of {len(converted)} matched the map after "
                   "conversion; the others are listed as not on the map.", "Check them.", file=fname))
    if tc.barangay_map is not None and tc.barangay_map.date and pop.date:                # W-C17
        d_map = datetime.date.fromisoformat(tc.barangay_map.date)
        d_pop = datetime.date.fromisoformat(pop.date)
        if (d_pop - d_map).days > 365:
            add(_f("W-C17", f"The barangay map is from {d_map:%d %b %Y}. The POP is from {d_pop:%B %Y}. New or renamed "
                   "barangays may be missing from the map.", "Ask for a newer map if barangays are missing.",
                   file=tc.barangay_map.name))
    n_code = sum(1 for _c, h in tc.matched.values() if h in ("code", "converted"))
    letters = {}
    for r in mine:
        prc = PC.normalize_precinct(r.get(pcol, "") if pcol else "")
        if _EST.match(prc):
            letters[prc[4]] = letters.get(prc[4], 0) + 1
    t = totals
    line = (f"{n_code} of {len(ents)} barangays matched by code." if n_code else
            f"{len(tc.matched)} of {len(ents)} barangays matched by name.")
    if letters:
        line += (f" {' + '.join(str(letters[k]) for k in sorted(letters))} precincts, {t.get('est_voters', 0):,} "
                 "voters.")
    if t.get("app_rows"):
        line += (f" {_n(t['app_rows'], 'APP precinct')} {'has' if t['app_rows'] == 1 else 'have'} voters but "
                 "get no territory.")
    add(_f("W-N2", line, file=fname))
    add(_f("W-N1", f"POP: {fname}, {_n(t.get('est_rows', 0), 'precinct')}"
           + (f", codes in {scol}." if scol else ", no barangay codes.")
           + " File names do not matter, and nothing in the data folder was changed.", file=fname))


def check_province(scan, prov_code5, out_dir=None, planner=None, progress=None, cancelled=None):
    """Start all (D25): the dry run of every town of a province, {town code: TownCheck} in code order. The roads are
    read once per file for the whole run; the stamp is taken once."""
    p = prov_code(prov_code5) or prov_code5
    towns = scan.towns_of(p)
    st = stamp(scan)
    cache = {}
    out = {}
    box = _union_box([t.extent for t in towns])
    if box:
        for r in {id(r): r for t in towns for r in t.roads}.values():
            try:
                _load_roads(r, box, cache)
            except RuntimeError:
                pass
    for i, t in enumerate(towns):
        if cancelled and cancelled():
            break
        if progress:
            progress(i / max(1, len(towns)), f"Checking {t.name} ({i + 1} of {len(towns)})")
        out[t.code] = check_town(scan, t.code, out_dir=out_dir, planner=planner, _stamp=st, _roads_cache=cache)
    if progress:
        progress(1.0, "Done")
    return out


# ---------------------------------------------------------------------------------------------------- staleness
def _hash(path):
    """SHA-256 of a file; a file over 32 MB is hashed by samples (its start, eight places in it and its end) with its
    size, so a check of national roads stays quick."""
    try:
        size = os.path.getsize(path)
        h = hashlib.sha256(str(size).encode())
        with open(path, "rb") as fh:
            if size <= FULL_HASH:
                for b in iter(lambda: fh.read(1 << 20), b""):
                    h.update(b)
            else:
                for k in range(10):
                    fh.seek(max(0, min(size - (1 << 20), size * k // 9)))
                    h.update(fh.read(1 << 20))
        return h.hexdigest()
    except OSError:
        return ""


def _inputs(scan):
    return sorted({p for it in scan.items for p in (it.parts or [it.path]) if os.path.isfile(p)})


def _listing(scan):
    paths, _too = _walk([scan.folder] + list(scan.extra_paths), scan.out_dir)
    h = hashlib.sha256()
    for p in sorted(paths):
        try:
            st = os.stat(p)
            h.update(f"{p}|{st.st_size}|{st.st_mtime_ns}\n".encode("utf-8", "replace"))
        except OSError:
            continue
    return h.hexdigest()


def stamp(scan):
    """Size, modification time and hash of every input file (each part of each map, table, roads and schools file),
    and a digest of the folder's list of files (a file added or removed changes it)."""
    files = {}
    for p in _inputs(scan):
        try:
            st = os.stat(p)
            files[p] = [st.st_size, st.st_mtime_ns, _hash(p)]
        except OSError:
            files[p] = None
    return {"files": files, "listing": _listing(scan), "taken": time.time()}


def is_stale(scan, old):
    """True when any input changed since `old` = stamp(scan) (its size, date or content), or files were added to or
    removed from the folder: the check must then be run again."""
    if not old or "files" not in old:
        return True
    for p, was in old["files"].items():
        try:
            st = os.stat(p)
        except OSError:
            return True
        if was is None or st.st_size != was[0] or st.st_mtime_ns != was[1] or _hash(p) != was[2]:
            return True
    return _listing(scan) != old.get("listing")
