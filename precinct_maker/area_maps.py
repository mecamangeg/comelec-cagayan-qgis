"""Province, legislative district and region maps (beta10; build notes PROV-R9 to PROV-R16, questions 13 and 14 of
10 December 2026). No widgets: the panel and the tests call it.

One PDF from one multi-page layout, A2 landscape by default:
- page 1, the whole area: its towns (a region: its provinces) shaded by voters, each with its name, precincts and
  voters, and a table of them with a Drawn column, the totals, and the APP voters on their own line (question 6);
- then one page per town (a region: per province) with its barangays (its towns) shaded the same way, and their table.

Counts are the POP files' as the folder scan read them (inputs.Scan): precincts are the POP's precinct rows, voters as
published, the APP voters included and also on their own line. Drawn is the share of a town's POP mother precincts
whose territory is drawn and no longer a draft (TEMPORARY DRAFT or AI DRAFT), read from the town's map file in the
folder of the started towns ('-': not started). A district's towns come from Wikipedia's list (districts.py); a city
split between districts shows only its barangays of that district.

Safety: no precinct shapes, no basemap, no internet, no personal name, never 'official' (PROV-R9, R10). Everything is
built in a private QgsProject on fresh memory layers (PROV-R12): the EO's project and files are never touched; a
town's map file is only read. The PDF is written as <name>.part and renamed when complete (atlas._place).
"""
import datetime
import os
import sqlite3
import time
from dataclasses import dataclass, field

from qgis.core import (Qgis, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsExpressionContextUtils,
                       QgsFeature, QgsFeatureRequest,
                       QgsFillSymbol, QgsGeometry, QgsLayoutExporter, QgsLayoutItemPage, QgsLayoutMultiFrame,
                       QgsPrintLayout, QgsProject, QgsRectangle, QgsRuleBasedRenderer, QgsSingleSymbolRenderer,
                       QgsVectorLayer)

from . import atlas, districts, inputs, layouts, styles
from .compat import text_format
from .pop_check import LEVEL_WORDS, Finding, name_key

KINDS = ("province", "district", "region")
PAPER = "A2"
DPI = 150
AREA_VAR = "pm_area"      # each page map's area code: the grey towns around do not name the page's own town
WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")
COLORS = ("#fff7bc", "#fee391", "#fec44f", "#fe9929", "#cc4c02")   # ColorBrewer YlOrBr, 5 classes: light to dark
NO_POP_COLOR = "#d9d9d9"
DISCLAIMER = ("Boundaries are indicative (PSA/NAMRIA, via OCHA COD-AB): they do not settle political or administrative "
              "boundaries and are not a technical description.")
RULE_LEVEL = {
    "AREA-F1": "fix",     # a town of the area has no POP: grey, 'no POP yet', not counted (PROV-R6)
    "AREA-F2": "fix",     # nothing to map: no town of the area is on a barangay map
    "AREA-C1": "check",   # POP barangays not on the map: counted in the town's total, not shown on its page
    "AREA-C2": "check",   # barangays of the map with no POP rows: grey on the town's page
    "AREA-C3": "check",   # a table does not fit its page
    "AREA-N1": "note",    # towns not started, or no folder of started towns: Drawn shows '-'
    "AREA-N2": "note",    # no basemap: no internet needed
    "AREA-N3": "note",    # the district's towns come from Wikipedia's list; a split city shows its part
}


class AreaError(Exception):
    """Something the user must know, in plain words: the text is shown as it is."""


def _n(n, one, many=None):
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def _num(v):
    return "" if v is None else f"{v:,}"


@dataclass
class Area:
    """A town, a province or a barangay as the map counts it. voters None: no POP figures (grey). parts: the next
    level down, for the area's own page. mothers and drawn_mothers feed the Drawn column (drawn None: not started)."""
    code: str
    name: str
    geometry: object = None              # QgsGeometry in WGS 84, or None
    barangays: int = 0
    towns: int = 0
    precincts: int = None
    voters: int = None
    app: int = 0
    app_voters: int = 0
    mothers: int = 0
    drawn: int = None
    parts: list = field(default_factory=list)
    lost: list = field(default_factory=list)      # POP barangays not on the map: [(name, voters)]
    empty: list = field(default_factory=list)     # map barangays with no POP rows: names
    part_of: str = ""                             # a split city in a district map: the district
    pop_date: str = None                          # 1.4.0: the date its POP file states (ISO; "" none; None no POP)

    @property
    def has_pop(self):
        return self.voters is not None

    def pop_text(self):
        """The POP of column (1.4.0, decision 3a): '2 Jul 2026', 'not stated', or '' with no POP."""
        if self.pop_date is None:
            return ""
        words = pop_date_words(self.pop_date)
        return " ".join(w[:3] if i == 1 else w for i, w in enumerate(words.split())) if words else "not stated"

    def drawn_text(self):
        if self.drawn is None or not self.mothers:
            return "-"
        return f"{round(100.0 * self.drawn / self.mothers):d}%"


@dataclass
class AreaPlan:
    """What a province, district or region map would print. units: page 2 onwards, in print order."""
    kind: str
    key: str
    name: str
    settings: dict
    office: str = ""
    units: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    blocked_text: str = ""
    layout: object = None
    project: object = None                 # the private QgsProject that holds the layout's layers
    layers: list = field(default_factory=list)
    draft_codes: set = field(default_factory=set)
    total: Area = None
    around: list = field(default_factory=list)   # a district map: the province's other towns, in grey (names only)

    @property
    def unit_words(self):
        return ("province", "provinces") if self.kind == "region" else ("town", "towns")

    @property
    def paper(self):
        return self.settings.get("paper", PAPER)

    @property
    def pages(self):
        return 1 + len(self.units)

    def fix_units(self):
        return [u for u in self.units if not u.has_pop]

    def counts(self):
        return {lv: sum(1 for f in self.findings if f.level == lv) for lv in ("fix", "check", "note")}

    def verdict(self):
        """(state, words) for the banner: 'fix', 'check' or 'good'."""
        if self.blocked_text:
            return "fix", self.blocked_text
        one, many = self.unit_words
        ready = (f"1 overview page and {_n(len(self.units), one + ' page', one + ' pages')}, {self.paper} landscape, "
                 "one PDF")
        bad = self.fix_units()
        if bad:
            return "fix", (f"Ready to make: {ready}. {_n(len(bad), one + ' has', many + ' have')} no POP yet "
                           f"({', '.join(u.name for u in bad)}): the map would be marked DRAFT.")
        c = self.counts()["check"]
        if c:
            return "check", f"Ready to make: {ready}. {_n(c, 'thing')} to check."
        return "good", f"Ready to make: {ready}."

    def describe(self):
        return f"{self.name} - towns, precincts and voters, {self.paper}"


@dataclass
class AreaResult:
    path: str
    pages: int
    bytes: int
    seconds: float
    wanted_path: str
    draft_names: list = field(default_factory=list)

    @property
    def renamed(self):
        return self.path != self.wanted_path


# ----------------------------------------------------------------------------------------------------- the scopes
def scopes(scan):
    """[(kind, key, label)] the scan can map: each province, each legislative district of a province that has more
    than one, each region. key: 'PH02015', 'PH02015|3rd Legislative District' or 'PH02'."""
    out, regions = [], {}
    for prov, pname in sorted(scan.provinces().items(), key=lambda kv: kv[1].casefold()):
        towns = [t for t in scan.towns_of(prov) if t.maps]
        if not towns:
            continue
        out.append(("province", prov, pname))
        found = sorted(_districts_of(towns), key=_district_order)
        if len(found) > 1:
            out += [("district", f"{prov}|{d}", f"{pname}, {d}") for d in found]
        for t in towns:
            regions.setdefault(t.reg_code, t.reg_name or t.reg_code)
    out += [("region", r, name) for r, name in sorted(regions.items(), key=lambda kv: kv[0])]
    return out


def _districts_of(towns):
    found = set()
    for t in towns:
        if districts.is_split(t.code):
            found |= {districts.barangay_district(c) for c, _nm in t.barangays} - {""}
        elif districts.town_district(t.code):
            found.add(districts.town_district(t.code))
    return found


def _district_order(label):
    head = label.split()[0]
    digits = "".join(ch for ch in head if ch.isdigit())
    return (int(digits) if digits else 0, label)


def scope_label(scan, kind, key):
    for k, kk, label in scopes(scan):
        if k == kind and kk == key:
            return label
    return key


# ----------------------------------------------------------------------------------------------------- the data
class _Reader:
    """Opens each barangay map once and reads a town's barangays by their feature ids (a national map is never read
    whole: PROV-R14)."""

    def __init__(self):
        self.layers = {}

    def barangays(self, scan, town):
        """{code: (name, geometry in WGS 84)} of the town's barangays on its barangay map."""
        item = scan.pick("barangays", town.code, town.maps)
        if item is None or town.code not in item.towns:
            return {}
        lay = self.layers.get(item.source)
        if lay is None:
            lay = self.layers[item.source] = QgsVectorLayer(item.source, "barangays", "ogr")
        t = item.towns[town.code]
        by_fid = {fid: (code, nm) for fid, code, nm in zip(t["fids"], t["codes"], t["names"])}
        tr = QgsCoordinateTransform(lay.crs(), WGS84, QgsProject.instance())
        geoms, names = {}, {}
        req = QgsFeatureRequest().setFilterFids(list(by_fid)).setNoAttributes()
        for f in lay.getFeatures(req):
            code, nm = by_fid.get(f.id(), (None, None))
            g = QgsGeometry(f.geometry())
            if code is None or g.isNull() or g.isEmpty():
                continue
            if not g.isGeosValid():
                g = g.makeValid()
            g.transform(tr)
            geoms.setdefault(code, []).append(g)
            names.setdefault(code, nm or code)
        return {c: (names[c], QgsGeometry.unaryUnion(gs) if len(gs) > 1 else gs[0]) for c, gs in geoms.items()}


def _pop_by_barangay(scan, town, pop, codes_names):
    """{barangay code: {rows, voters, app, app_voters}} of the town's POP, and the POP barangays not on its map
    [(name, voters)]. Codes first; a row with no code only by a name that is one barangay's (PROV-R3), or by the EO's
    Match the barangays choice."""
    per, lost = {}, {}
    known = set(codes_names)
    keys = {}
    for code, nm in codes_names.items():
        for step in (1, 2):
            keys.setdefault((step, name_key(nm, step)), set()).add(code)
    manual = scan.matches.get(town.code, {})
    alone = len(pop.towns) == 1
    old9 = pop.info.get("old9", False)
    for e in pop.info.get("entities", []):
        code, _how = inputs._pop_code(e["raw"], old9, known)
        if code and code[:9] != town.code:
            continue                                  # another town's rows of a POP that holds several
        if not code:
            if not alone and not manual.get(e["name"]):
                continue
            code = manual.get(e["name"])
            for step in (1, 2):
                if code:
                    break
                hit = keys.get((step, name_key(e["name"], step)), set())
                code = next(iter(hit)) if len(hit) == 1 else None
        v = {"rows": e["rows"], "voters": e["voters"] + e["app_voters"], "app": e["app"],
             "app_voters": e["app_voters"]}
        if code and code in known:
            acc = per.setdefault(code, {"rows": 0, "voters": 0, "app": 0, "app_voters": 0})
            for k_, x in v.items():
                acc[k_] += x
        else:
            name = e["name"] or e["raw"] or "(no name)"
            lost[name] = lost.get(name, 0) + v["voters"]
    return per, sorted(lost.items())


def _kit_maps(folder):
    """{town code: map file} of the started towns under folder (Start all's kit folders, or towns started one by one),
    read from each file's own record (CM_CODE). Read-only."""
    out = {}
    if not folder or not os.path.isdir(folder):
        return out
    base = folder.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(folder):
        if root.count(os.sep) - base >= 3:
            dirs[:] = []
        dirs[:] = [d for d in dirs if not d.startswith(".") and not d.endswith(".part")]
        for name in files:
            if not name.endswith("_Precincts.gpkg"):
                continue
            path = os.path.join(root, name)
            code = _read_code(path)
            if code and code not in out:
                out[code] = path
    return out


def _ro(path):
    from .workspace import ro_uri
    return sqlite3.connect(ro_uri(path), uri=True)


def _read_code(path):
    from .workspace import META_TABLE
    try:
        con = _ro(path)
        try:
            sql = f'SELECT value FROM "{META_TABLE}" WHERE key = ?'   # nosec B608 - a constant table name
            row = con.execute(sql, ("CM_CODE",)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return inputs.town_code(row[0]) if row and row[0] else None


def drawn_in(path):
    """(POP mother precincts, those drawn and no longer a draft) of a town's map file, read-only; None when the file
    cannot be read. A draft is a territory whose REMARKS start with TEMPORARY DRAFT (Start a town) or AI DRAFT (the
    Cagayan kits of 5 December), as kit.DRAFT_PREFIXES."""
    from . import pop_table
    from .kit import DRAFT_PREFIXES
    from .precincts import mother_number
    try:
        pop = pop_table.load(path)
        con = _ro(path)
        try:
            rows = con.execute('SELECT "PRC_NO", "BRGY_CODE", "BRGY", "REMARKS" FROM "precincts"').fetchall()
        finally:
            con.close()
    except (sqlite3.Error, RuntimeError, OSError, ValueError):
        return None
    done = set()
    for prc, code, brgy, remarks in rows:
        n = mother_number(prc)
        if n is None or str(remarks or "").startswith(DRAFT_PREFIXES):
            continue
        key = str(code) if code not in (None, "") else str(brgy or "")
        done.add((key, n))
    total = sum(len(pop.active(k)) for k in pop.by_brgy)
    drawn = sum(1 for k in pop.by_brgy for n in pop.active(k) if (k, n) in done)
    return total, drawn


_POP_DATES = {}


def pop_date_words(iso):
    from .pop_check import date_words
    return date_words(iso)


def _pop_date(item):
    """The date a town's POP file states (pop_check.pop_date: a date column, its title lines, or the _index.csv
    beside it), read once per file version. "" when it states none, or one that is not clear (07/02/2026)."""
    path = getattr(item, "path", "") or ""
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_mtime, st.st_size)
    except OSError:
        return getattr(item, "date", "") or ""
    if key not in _POP_DATES:
        from .pop_check import pop_date
        try:
            got = pop_date(path)   # the scan's own date (the same rule) only for a file read_file cannot read
            _POP_DATES[key] = got["date"] or ("" if got["text"] else getattr(item, "date", "")) or ""
        except Exception:  # noqa: BLE001 - no date is not an error
            _POP_DATES[key] = ""
    return _POP_DATES[key]


def _town_area(scan, town, reader, kits, only=None, part_of=""):
    """The town as an Area with its barangays as parts. only: the barangay codes to keep (a split city's part of a
    district)."""
    found = reader.barangays(scan, town)
    if only is not None:
        found = {c: v for c, v in found.items() if c in only}
    pop = scan.pick("pop", town.code, town.pops)
    per, lost = _pop_by_barangay(scan, town, pop, {c: nm for c, (nm, _g) in found.items()}) if pop else ({}, [])
    parts = []
    for code, (nm, g) in sorted(found.items(), key=lambda kv: (kv[1][0] or "").casefold()):
        f = per.get(code)
        parts.append(Area(code, nm, g, barangays=1, precincts=f["rows"] if f else (0 if pop else None),
                          voters=f["voters"] if f else (0 if pop else None), app=f["app"] if f else 0,
                          app_voters=f["app_voters"] if f else 0))
    geoms = [a.geometry for a in parts if a.geometry is not None]
    a = Area(town.code, town.name + (" (part)" if part_of else ""),
             QgsGeometry.unaryUnion(geoms) if geoms else None, barangays=len(parts), towns=1, parts=parts,
             part_of=part_of)
    if pop:
        a.pop_date = _pop_date(pop)
        if only is None:
            s = pop.towns.get(town.code, {})
            a.precincts, a.voters = s.get("rows", 0), s.get("voters", 0) + s.get("app_voters", 0)
            a.app, a.app_voters = s.get("app", 0), s.get("app_voters", 0)
            a.lost = [(nm, v) for nm, v in lost]
            a.mothers = s.get("mothers", 0)
        else:
            a.precincts = sum(p.precincts or 0 for p in parts)
            a.voters = sum(p.voters or 0 for p in parts)
            a.app, a.app_voters = sum(p.app for p in parts), sum(p.app_voters for p in parts)
        a.empty = [p.name for p in parts if not p.precincts]
    kit = kits.get(town.code)
    got = drawn_in(kit) if kit and only is None else None
    if got is not None:
        a.mothers, a.drawn = got
    return a


def _outline(scan, town, reader, skip=()):
    """A town around a district map, for orientation only: its name and outline (its barangays on the map, without
    those in `skip`), no figures. None when none of them is on the map."""
    gs = [g for c, (_nm, g) in reader.barangays(scan, town).items() if c not in skip and g is not None]
    if not gs:
        return None
    return Area(town.code, town.name, QgsGeometry.unaryUnion(gs) if len(gs) > 1 else gs[0])


def _sum_area(code, name, parts):
    """A province (region map) or the whole area: the sum of its parts with a POP."""
    geoms = [p.geometry for p in parts if p.geometry is not None]
    a = Area(code, name, QgsGeometry.unaryUnion(geoms) if geoms else None, parts=parts)
    with_pop = [p for p in parts if p.has_pop]
    a.barangays = sum(p.barangays for p in parts)
    a.towns = sum(p.towns for p in parts)
    if with_pop:
        a.precincts = sum(p.precincts for p in with_pop)
        a.voters = sum(p.voters for p in with_pop)
        a.app, a.app_voters = sum(p.app for p in with_pop), sum(p.app_voters for p in with_pop)
    a.mothers = sum(p.mothers for p in with_pop)
    started = [p for p in parts if p.drawn is not None]
    if started:
        a.drawn = sum(p.drawn for p in started)
    return a


# ----------------------------------------------------------------------------------------------------- the plan
def _office(kind, prov_name, reg_name):
    """PROV-R10: an office line built from the data, no personal name."""
    if kind == "region":
        return f"Office of the Regional Election Director, {reg_name}"
    return f"Office of the Provincial Election Supervisor, {prov_name}"


def plan_area(scan, kind, key, settings=None, kits_folder=None, progress=None, cancelled=None):
    """Check first: the units of the map in print order, what each page would get wrong, and the layout (built in a
    private project, so the tables are measured). Changes nothing anywhere."""
    if kind not in KINDS:
        raise ValueError(f"area kind {kind!r}")
    s = dict(settings or {})
    s.setdefault("paper", PAPER)
    reader, kits = _Reader(), _kit_maps(kits_folder)
    plan = AreaPlan(kind, key, scope_label(scan, kind, key), s)
    add = _adder(plan)
    if kind == "region":
        towns = sorted((t for t in scan.towns.values() if t.reg_code == key and t.maps), key=lambda t: t.code)
    else:
        prov = key.split("|", 1)[0]
        towns = [t for t in scan.towns_of(prov) if t.maps]
    if not towns:
        plan.blocked_text = (f"No town of {plan.name} is on a barangay map in the folder. Add the barangay map with "
                             "the PSGC codes, then press Look again.")
        add("AREA-F2", plan.blocked_text, "")
        return plan
    first = towns[0]
    plan.office = _office(kind, first.prov_name, first.reg_name)
    chosen = []
    if kind == "district":
        label = key.split("|", 1)[1]
        for t in towns:
            if districts.is_split(t.code):
                only = {c for c, _nm in t.barangays if districts.barangay_district(c) == label}
                if only:
                    chosen.append((t, only))
            elif districts.town_district(t.code) == label:
                chosen.append((t, None))
    else:
        chosen = [(t, None) for t in towns]
    areas = []
    for i, (t, only) in enumerate(chosen):
        if cancelled and cancelled():
            raise AreaError("Stopped. Nothing was made.")
        if progress:
            progress(i, len(chosen), t.name)
        areas.append(_town_area(scan, t, reader, kits, only, key.split("|", 1)[1] if only is not None else ""))
    if kind == "region":
        by_prov = {}
        for a, (t, _o) in zip(areas, chosen):
            by_prov.setdefault((t.prov_code, t.prov_name), []).append(a)
        plan.units = [_sum_area(p, name, parts) for (p, name), parts in
                      sorted(by_prov.items(), key=lambda kv: kv[0][1].casefold())]
    else:
        plan.units = sorted(areas, key=lambda a: a.name.casefold())
    plan.total = _sum_area(key, plan.name, plan.units)
    if kind == "district":   # the rest of the province, for orientation: a town outside, or a split city's other part
        part = {t.code: only for t, only in chosen}
        plan.around = [a for a in (_outline(scan, t, reader, part.get(t.code) or ()) for t in towns
                                   if t.code not in part or part[t.code] is not None) if a is not None]
    _findings(plan, add, chosen, kits_folder, kits)
    plan.draft_codes = {u.code for u in plan.fix_units()}
    build_layout(plan)
    return plan


def _adder(plan):
    def add(rule, text, fix, where=None):
        plan.findings.append(Finding(rule, text, fix, {"brgy": (where or "")}, "tab", level=RULE_LEVEL[rule]))
    return add


def _findings(plan, add, chosen, kits_folder, kits):
    towns = [a for u in plan.units for a in (u.parts if plan.kind == "region" else [u])]
    for a in towns:
        if not a.has_pop:
            add("AREA-F1", f"{a.name} has no POP file in the folder: it shows grey, 'no POP yet', and is not counted "
                "in the totals.", "Add its POP file (CSV or Excel) to the folder and press Check again, or make the "
                "map marked DRAFT.", a.name)
        if a.lost:
            v = sum(x for _nm, x in a.lost)
            add("AREA-C1", f"{a.name}: {_n(len(a.lost), 'barangay')} of the POP {'is' if len(a.lost) == 1 else 'are'} "
                f"not on the barangay map ({', '.join(nm for nm, _x in a.lost[:6])}"
                f"{'...' if len(a.lost) > 6 else ''}; {v:,} voters). Their voters are in the town's total; they are "
                "not shown on its page.", "Check the barangay codes of the POP, or match the barangays in Start a "
                "town.", a.name)
        if a.has_pop and a.empty:
            has = "has" if len(a.empty) == 1 else "have"
            add("AREA-C2", f"{a.name}: {_n(len(a.empty), 'barangay')} of the map {has}"
                f" no rows in the POP ({', '.join(a.empty[:6])}{'...' if len(a.empty) > 6 else ''}): grey on its page.",
                "Check that the POP is complete.", a.name)
    if not kits_folder:
        add("AREA-N1", "Drawn shows '-' for every town: no folder of started towns was chosen.",
            "Choose the folder that holds the towns' map files (Start all's kit folders) to fill it.")
    else:
        left = [a.name for a in towns if a.drawn is None and not a.part_of]
        if left:
            add("AREA-N1", f"{_n(len(left), 'town is', 'towns are')} not started in {kits_folder}: Drawn shows '-' "
                f"({', '.join(left[:8])}{'...' if len(left) > 8 else ''}).", "")
    add("AREA-N2", "This map has no basemap, so it works without internet.", "")
    if plan.kind == "district":
        add("AREA-N3", "The towns of this district come from Wikipedia's list of legislative districts (read "
            f"{districts.AS_OF}). Check them.", "")
        for a in towns:
            if a.part_of:
                add("AREA-N3", f"{a.name.replace(' (part)', '')} is split between districts: only its "
                    f"{_n(a.barangays, 'barangay')} of {a.part_of} are on this map.", "", a.name)


# ----------------------------------------------------------------------------------------------------- the layout
def _memory(name, areas, crs_utm, project, extra=None):
    """A fresh memory layer of areas (PROV-R12), in the map's UTM zone."""
    lay = QgsVectorLayer("MultiPolygon?crs=" + crs_utm.authid() + "&field=code:string&field=name:string"
                         "&field=precincts:integer&field=voters:integer&field=app_voters:integer"
                         "&field=barangays:integer&field=towns:integer&field=drawn:string&field=col:integer"
                         "&field=pop_date:string",
                         name, "memory")
    tr = QgsCoordinateTransform(WGS84, crs_utm, QgsProject.instance())
    feats = []
    for i, a in enumerate(areas):
        f = QgsFeature(lay.fields())
        if a.geometry is not None:
            g = QgsGeometry(a.geometry)
            g.transform(tr)
            g.convertToMultiType()
            f.setGeometry(g)
        col = (extra or {}).get(a.code, 0)
        f.setAttributes([a.code, a.name, a.precincts, a.voters, a.app_voters, a.barangays, a.towns, a.drawn_text(),
                         col, a.pop_text()])
        feats.append(f)
    lay.dataProvider().addFeatures(feats)
    lay.updateExtents()
    project.addMapLayer(lay, False)
    return lay


def classes(values, n=5):
    """Up to n voter classes [(low, high)] by quantile, rounded to tens: every value falls in one class."""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return []
    if vals[0] == vals[-1]:
        return [(vals[0], vals[-1])]
    cuts = []
    for i in range(1, n):
        q = vals[min(len(vals) - 1, int(round(i * len(vals) / float(n))))]
        q = int(round(q / 10.0)) * 10
        if vals[0] < q < vals[-1] and (not cuts or q > cuts[-1]):
            cuts.append(q)
    out, lo = [], vals[0]
    for c in cuts:
        out.append((lo, c - 1))
        lo = c
    out.append((lo, vals[-1]))
    return out


def _style(layer, areas, no_pop_words, outline="#4d4d4d", width=0.3):
    """Shaded by voters (rule-based, one rule per class) and grey with no POP; on the memory layer only."""
    root = QgsRuleBasedRenderer.Rule(None)
    cls = classes([a.voters for a in areas if a.has_pop])
    colors = COLORS if len(cls) >= len(COLORS) else COLORS[len(COLORS) - len(cls):]
    for (lo, hi), color in zip(cls, colors):
        sym = QgsFillSymbol.createSimple({"color": color, "outline_color": outline, "outline_width": str(width)})
        label = f"{lo:,} voters" if lo == hi else f"{lo:,} to {hi:,} voters"
        root.appendChild(QgsRuleBasedRenderer.Rule(sym, 0, 0, f'"voters" >= {lo} AND "voters" <= {hi}', label))
    if any(not a.has_pop for a in areas):
        sym = QgsFillSymbol.createSimple({"color": NO_POP_COLOR, "outline_color": outline, "outline_width": str(width)})
        root.appendChild(QgsRuleBasedRenderer.Rule(sym, 0, 0, '"voters" IS NULL', no_pop_words))
    layer.setRenderer(QgsRuleBasedRenderer(root))


def _labels(layer, size, numbers):
    """Each area's name; on the overview also its precincts and voters (question 13)."""
    if numbers:      # in an islands inset only the name: a piece of a town is not the town
        expr = ("CASE WHEN @map_id LIKE 'inset%' THEN \"name\" ELSE \"name\" || '\\n' || CASE WHEN \"voters\" IS "
                "NULL THEN 'no POP yet' ELSE format_number(\"precincts\", 0) || ' precincts\\n' || "
                "format_number(\"voters\", 0) || ' voters' END END")
    else:
        expr = '"name"'
    styles._label(layer, expr, text_format(size, bold=numbers, buffer_color="#ffffff", buffer_size=0.8),
                  placement=Qgis.LabelPlacement.Horizontal, priority=6, wrap=0 if numbers else 18)


def _context(name, areas, crs_utm, project, size):
    """The other towns (or provinces) around a page's area: light grey with their names, for orientation."""
    lay = _memory(name, areas, crs_utm, project)
    lay.setRenderer(QgsSingleSymbolRenderer(   # (a rule-based renderer with only its root rule draws nothing)
        QgsFillSymbol.createSimple({"color": "#f3f3f3", "outline_color": "#9a9a9a", "outline_width": "0.25"})))
    styles._label(lay, f"CASE WHEN \"code\" = @{AREA_VAR} THEN '' ELSE \"name\" END",   # not the page's own town
                  text_format(size, italic=True, color="#7a7a7a", buffer_color="#ffffff"),
                  placement=Qgis.LabelPlacement.Horizontal, priority=2, wrap=16)
    return lay


def _parts_of(geom):
    if geom is None or geom.isEmpty():
        return []
    return [QgsGeometry(g) for g in geom.asGeometryCollection()] if geom.isMultipart() else [QgsGeometry(geom)]


def frames(geom_utm, gap_m=5000.0):
    """(main extent, islands extent or None): the islands are the outlying pieces (PROV design: Babuyan) that would
    make the map much larger than the mainland while holding little of its land, shown in an inset."""
    parts = _parts_of(geom_utm)
    full = geom_utm.boundingBox() if geom_utm is not None and not geom_utm.isEmpty() else QgsRectangle()
    if len(parts) < 2:
        return full, None
    # Pieces whose boxes, grown by gap_m, touch are one group (a box is coarser than the coast, and far quicker than
    # buffering a coastline: 0.2 s against 6 s for Cagayan). The group with the most land is the mainland.
    boxes = [_grow_m(p.boundingBox(), gap_m) for p in parts]
    group = list(range(len(parts)))

    def root(i):
        while group[i] != i:
            group[i] = group[group[i]]
            i = group[i]
        return i
    for i in range(len(parts)):
        for j in range(i + 1, len(parts)):
            if boxes[i].intersects(boxes[j]):
                group[root(i)] = root(j)
    land = {}
    for i, p in enumerate(parts):
        land[root(i)] = land.get(root(i), 0.0) + p.area()
    if len(land) < 2:
        return full, None
    mainland = max(land, key=land.get)
    main = [p for i, p in enumerate(parts) if root(i) == mainland]
    away = [p for i, p in enumerate(parts) if root(i) != mainland]
    m_ext, a_ext = QgsRectangle(main[0].boundingBox()), QgsRectangle(away[0].boundingBox())
    for p in main[1:]:
        m_ext.combineExtentWith(p.boundingBox())
    for p in away[1:]:
        a_ext.combineExtentWith(p.boundingBox())
    share = sum(p.area() for p in away) / (sum(p.area() for p in parts) or 1.0)
    sea = full.area() / max(m_ext.area() + a_ext.area(), 1.0)
    # Islands with little of the land (Babuyan: 6 % of Cagayan's), or a big island far off with much sea between
    # (Fuga: 37 % of Aparri's land, the map 6 times sea); never islands that are equal parts of the town (Calayan).
    if full.area() < 1.4 * max(m_ext.area(), 1.0) or not (share <= 0.15 or (share <= 0.45 and sea >= 4.0)):
        return full, None
    return m_ext, a_ext


def _grow_m(rect, m):
    return QgsRectangle(rect.xMinimum() - m, rect.yMinimum() - m, rect.xMaximum() + m, rect.yMaximum() + m)


def _grow(rect, f):
    r = QgsRectangle(rect)
    r.scale(f)
    return r


def _emptiest_corner(map_item, geom_utm, w, h):
    """Which corner of the map frame (in mm from its top-left) the area's land covers least: the inset goes there."""
    ext = map_item.extent()
    fw, fh = map_item.rect().width(), map_item.rect().height()
    sx, sy = ext.width() / fw, ext.height() / fh
    best, where = None, (0.0, fh - h)
    for cx, cy in ((0.0, 0.0), (fw - w, 0.0), (0.0, fh - h), (fw - w, fh - h)):
        r = QgsRectangle(ext.xMinimum() + cx * sx, ext.yMaximum() - (cy + h) * sy,
                         ext.xMinimum() + (cx + w) * sx, ext.yMaximum() - cy * sy)
        covered = geom_utm.intersection(QgsGeometry.fromRect(r)).area() if geom_utm is not None else 0.0
        if best is None or covered < best:
            best, where = covered, (cx, cy)
    return where


def build_layout(plan):
    """The multi-page layout of the plan, in its own private project (never the EO's)."""
    s = plan.settings
    paper = s.get("paper", PAPER)
    W, H = layouts.PAPERS[paper]
    k = W / 594.0
    project = QgsProject()
    plan.project, plan.layers = project, []
    lay = QgsPrintLayout(project)
    lay.initializeDefaults()
    lay.setName(f"COMELEC Cagayan QGIS - {plan.name}")
    pages = lay.pageCollection()
    land = QgsLayoutItemPage.Orientation.Landscape
    pages.page(0).setPageSize(paper, land)
    for _u in plan.units:
        p = QgsLayoutItemPage(lay)
        p.setPageSize(paper, land)
        pages.addPage(p)
    geom_all = plan.total.geometry
    c = geom_all.centroid().asPoint() if geom_all is not None and not geom_all.isEmpty() else None
    crs = QgsCoordinateReferenceSystem(f"EPSG:{inputs.utm_epsg(c.x(), c.y()) if c else 32651}")
    one, many = plan.unit_words
    top_word = "PROVINCES" if plan.kind == "region" else "TOWNS"
    unit_layer = _memory(many, plan.units, crs, project)
    _style(unit_layer, plan.units, "No POP yet")
    _labels(unit_layer, 9 * k, numbers=True)
    plan.layers.append(unit_layer)
    total_pages = 1 + len(plan.units)
    around = _context("rest of the province", plan.around, crs, project, 9 * k) if plan.around else None
    if around is not None:
        plan.layers.append(around)
    _page(plan, lay, 0, k, W, H, crs, f"{plan.name.upper()}: {top_word}, PRECINCTS AND VOTERS", plan.total,
          plan.units, unit_layer, around, one.capitalize(), total_pages, draft=bool(plan.draft_codes))
    if plan.kind == "region":
        context = _context("provinces around", plan.units, crs, project, 10 * k)
    else:
        context = _context("towns around", plan.units + plan.around, crs, project, 9 * k)
    plan.layers.append(context)
    for i, u in enumerate(plan.units, start=1):
        sub = "TOWNS" if plan.kind == "region" else "BARANGAYS"
        layer = _memory(f"{u.name} {sub.lower()}", u.parts, crs, project)
        _style(layer, u.parts, "No POP yet" if plan.kind == "region" else "No POP rows", width=0.2)
        _labels(layer, (8 if plan.kind == "region" else 7) * k, numbers=False)
        plan.layers.append(layer)
        prov = "" if plan.kind == "region" else f", {_first_prov(plan)}"
        title = (f"{u.name.upper()}: TOWNS, PRECINCTS AND VOTERS" if plan.kind == "region" else
                 f"{u.name.upper()}{prov.upper()}: BARANGAYS, PRECINCTS AND VOTERS")
        _page(plan, lay, i, k, W, H, crs, title, u, u.parts, layer, context,
              "Town" if plan.kind == "region" else "Barangay", total_pages, draft=u.code in plan.draft_codes)
    plan.layout = lay
    _check_tables(plan)
    return lay


def _first_prov(plan):
    return plan.name.split(",", 1)[0] if plan.kind == "district" else plan.name


def _page(plan, lay, n, k, W, H, crs, title, area, rows, layer, context, row_word, total_pages, draft=False):
    """One page: header, title, the map (with an islands inset when needed), north arrow, scale, legend, the table, the
    totals and the notes."""
    top = lay.pageCollection().page(n).pos().y()
    mgn = 10 * k
    rw = 175 * k
    map_w = W - 3 * mgn - rw
    rx = 2 * mgn + map_w
    layouts._box(lay, mgn / 2, top + mgn / 2, W - mgn, H - mgn, fill="255,255,255,0", width=0.7)
    _head(lay, plan, mgn, top + mgn, map_w, k)
    layouts._label(lay, title, mgn, top + mgn + 22 * k, map_w, 14 * k, 22 * k, bold=True, align="center",
                   valign="middle")
    my, mh = top + mgn + 40 * k, H - 2 * mgn - 40 * k
    shown = [layer] + ([context] if context is not None else [])
    m = layouts._map(lay, mgn, my, map_w, mh, shown, crs, f"map_{n}")
    QgsExpressionContextUtils.setLayoutItemVariable(m, AREA_VAR, area.code)
    tr = QgsCoordinateTransform(WGS84, crs, QgsProject.instance())
    g = QgsGeometry(area.geometry) if area.geometry is not None else None
    if g is not None:
        g.transform(tr)
    main_ext, islands = frames(g) if g is not None else (QgsRectangle(), None)
    if not main_ext.isEmpty():
        m.zoomToExtent(_grow(main_ext, 1.06))
    if islands is not None:
        iw, ih = map_w * 0.30, mh * 0.30
        cx, cy = _emptiest_corner(m, g, iw, ih)
        inset = layouts._map(lay, mgn + cx, my + cy, iw, ih, shown, crs, f"inset_{n}")
        QgsExpressionContextUtils.setLayoutItemVariable(inset, AREA_VAR, area.code)
        inset.zoomToExtent(_grow(islands, 1.15))
        inset.setBackgroundColor(layouts.QColor("#ffffff"))
        layouts._label(lay, "Islands (inset, at another scale)", mgn + cx + 1 * k, my + cy + 1 * k, iw - 2 * k,
                       5 * k, 8 * k, italic=True, color="#333333")
    if draft:
        band = layouts._label(lay, layouts.DRAFT_TEXT, mgn + 4 * k, my + 4 * k, map_w - 8 * k, 14 * k, 26 * k,
                              bold=True, align="center", valign="middle", color="#c00000")
        band.setBackgroundEnabled(True)
        band.setBackgroundColor(layouts.QColor(255, 255, 255, 220))
        band.setFrameEnabled(True)
        band.setFrameStrokeColor(layouts.QColor("#c00000"))

    y = top + mgn
    layouts._north_arrow(lay, m, rx, y, 22 * k)
    sb = layouts._scalebar(lay, m, rx + 26 * k, y + 2 * k, rw - 26 * k, 12 * k, font=9 * k)
    sy = layouts._under(sb)
    layouts._label(lay, f"SCALE 1:[% format_number(item_variables('map_{n}')['map_scale'], 0) %]",
                   rx + 26 * k, sy, rw - 26 * k, 6 * k, 10 * k)
    layouts._label(lay, f"Coordinate Reference System: [% item_variables('map_{n}')['map_crs'] %] - "
                        f"[% item_variables('map_{n}')['map_crs_description'] %]",
                   rx + 26 * k, sy + 6 * k, rw - 26 * k, 6 * k, 8 * k)
    y = max(y + 28 * k, sy + 13 * k)
    n_cls = len(classes([a.voters for a in rows if a.has_pop])) + (1 if any(not a.has_pop for a in rows) else 0)
    leg_h = (12 + 6.5 * max(1, n_cls)) * k
    layouts._legend(lay, m, [layer], rx, y, rw, leg_h, title="REGISTERED VOTERS", font=9 * k, columns=1,
                    title_font=11 * k)
    y += leg_h + 3 * k
    foot_h = 58 * k
    totals = _totals_text(plan, area, n == 0)
    tot_h = (6 + 4.2 * totals.count("\n")) * k
    heading = f"{row_word.upper()}S, PRECINCTS AND VOTERS" if row_word != "Town" else "TOWNS, PRECINCTS AND VOTERS"
    layouts._label(lay, heading, rx, y, rw, 6 * k, 11 * k, bold=True)
    t_y, t_h = y + 7 * k, top + H - mgn - foot_h - tot_h - 2 * k - (y + 7 * k)
    _table_of(plan, lay, layer, rows, row_word, rx, t_y, rw, t_h, k, n)
    layouts._label(lay, totals, rx, t_y + t_h + 1 * k, rw, tot_h, 8.5 * k)
    fy = top + H - mgn - foot_h
    layouts._label(lay, _footnote(plan), rx, fy, rw, foot_h - 7 * k, 7 * k, color="#333333")
    layouts._label(lay, f"Page {n + 1} of {total_pages}", rx, top + H - mgn - 6 * k, rw, 5 * k, 7.5 * k,
                   align="right", color="#333333")


def _head(lay, plan, x, y, w, k):
    logo = plan.settings.get("logo_path") or ""
    if logo and os.path.exists(logo):
        pic = layouts.QgsLayoutItemPicture(lay)
        pic.setPicturePath(logo)
        lay.addLayoutItem(pic)
        layouts._move(pic, x, y, 22 * k, 22 * k)
    layouts._label(lay, "Republic of the Philippines", x, y, w, 5 * k, 10 * k, align="center")
    layouts._label(lay, "COMMISSION ON ELECTIONS", x, y + 4.5 * k, w, 8 * k, 16 * k, bold=True, align="center")
    layouts._label(lay, layouts._esc(plan.office), x, y + 12 * k, w, 6 * k, 10 * k, align="center")


def _totals_text(plan, area, overview):
    one, many = plan.unit_words
    if not area.has_pop:
        return f"{area.name}: no POP yet, so no figures."
    head = (f"Total, {area.name}: " + (f"{_n(len(plan.units), one, many)}, " if overview else "")
            + (f"{_n(area.towns, 'town')}, " if overview and plan.kind == "region" else "")
            + f"{_n(area.barangays, 'barangay')}, {_n(area.precincts, 'precinct')}, {_n(area.voters, 'voter')}")
    lines = [head, f"of which at APP precincts: {_n(area.app, 'precinct')}, {_n(area.app_voters, 'voter')}"]
    missing = [u.name for u in (plan.units if overview else []) if not u.has_pop]
    if missing:
        lines.append(f"Not counted (no POP yet): {', '.join(missing)}")
    if not overview and area.lost:
        lines.append(f"Not on this map: {_n(len(area.lost), 'POP barangay')}, "
                     f"{sum(v for _nm, v in area.lost):,} voters (in the total)")
    return "\n".join(lines)


def _footnote(plan):
    src = "Boundaries: PSA/NAMRIA (COD-AB, via OCHA); precincts and voters: the POP files"
    if plan.kind == "district":
        src += f"; legislative districts: Wikipedia (read {districts.AS_OF}; CC BY-SA 4.0)"
    addr = plan.settings.get("office_address") or ""
    return ((f"{layouts._esc(addr)}\n" if addr else "") + f"Data sources: {src}.\n{DISCLAIMER}\n"
            "Voters are the POP's figures as published. Those at APP precincts (accessible polling places) are "
            "included, and also shown on their own line. Drawn: the share of the POP's mother precincts drawn on the "
            "town's map and no longer a draft ('-': not started)."
            + (" POP of: the date the town's POP file states." if plan.kind != "region" else "") + "\n"
            "Generated [%format_date(now(), 'MMMM d, yyyy')%] with COMELEC Cagayan QGIS.")


def _table_of(plan, lay, layer, rows, row_word, x, y, w, h, k, n):
    """The page's table, sized to fit: the font shrinks, then the rows go into two side-by-side tables. It never adds
    a page (UseExistingFrames)."""
    overview = n == 0
    cols = [(row_word, '"name"', 40)]
    if overview and plan.kind == "region":
        cols.append(("Towns", 'format_number("towns", 0)', 11))
    if overview or plan.kind == "region":
        cols.append(("Barangays", 'format_number("barangays", 0)', 14))
    cols += [("Precincts", "CASE WHEN \"voters\" IS NULL THEN 'no POP yet' ELSE format_number(\"precincts\", 0) END",
              14),
             ("Voters", "coalesce(format_number(\"voters\", 0), '')", 15)]
    if overview or plan.kind == "region":
        cols.append(("Drawn", '"drawn"', 11))
    if overview and plan.kind != "region":   # 1.4.0: each town's POP date (a region's rows are provinces)
        cols.append(("POP of", '"pop_date"', 15))
    n_rows = len(rows)
    font = 9.0
    while font > 5.5 and (n_rows + 1) * _row_mm(font, k) > h:
        font -= 0.5
    halves = 1 if (n_rows + 1) * _row_mm(font, k) <= h else 2
    if halves == 2:                       # rows in name order, the first half left, the rest right
        order = sorted(rows, key=lambda a: a.name.casefold())
        cut = (len(order) + 1) // 2
        col_of = {a.code: (0 if i < cut else 1) for i, a in enumerate(order)}
        layer.startEditing()
        idx = layer.fields().indexOf("col")
        for f in layer.getFeatures():
            layer.changeAttributeValue(f.id(), idx, col_of.get(f["code"], 0))
        layer.commitChanges()
    tw = w if halves == 1 else (w - 2 * k) / 2
    tables = []
    for half in range(halves):
        flt = None if halves == 1 else f'"col" = {half}'
        widths = layouts._fit([c[2] for c in cols], tw, 0.8 * k)
        t = layouts._table(lay, layer, [(c[0], c[1], wd) for c, wd in zip(cols, widths)], x + half * (tw + 2 * k), y,
                           tw, h, feature_filter=flt, sort_expr='"name"', font=font * k, k=k)
        t.setResizeMode(QgsLayoutMultiFrame.ResizeMode.UseExistingFrames)
        t.setEmptyTableMessage("")
        tables.append(t)
    plan.settings.setdefault("_tables", []).append((n, tables))


def _row_mm(font_pt, k):
    """A table row's height in mm: the text line with its cell margins and grid line (measured on A2)."""
    return font_pt * 0.3528 * 1.35 + 2 * 0.8 * k + 0.5 * k


def _check_tables(plan):
    """AREA-C3: a table whose rows do not all fit its frame (the font and the two columns should make this rare)."""
    add = _adder(plan)
    for n, tables in plan.settings.pop("_tables", []):
        for t in tables:
            t.refresh()
            if t.totalSize().height() > t.frame(0).rect().height() + 0.5:
                name = plan.name if n == 0 else plan.units[n - 1].name
                add("AREA-C3", f"The table of {name} does not fit its page: its last rows would not print.",
                    "Choose a larger paper.", name)


def file_name(plan, day=None, draft=False):
    """<Area>_Towns_Precincts_Voters_<date>.pdf (a region: _Provinces_); _DRAFT before .pdf when marked DRAFT."""
    day = (day or datetime.date.today()).isoformat()
    from .workspace import safe_name
    what = "Provinces" if plan.kind == "region" else "Towns"
    return f"{safe_name(plan.name)}_{what}_Precincts_Voters_{day}" + ("_DRAFT" if draft else "") + ".pdf"


def make_area(scan, kind, key, settings=None, kits_folder=None, mode="clean", out_folder=None, day=None,
              progress=None, cancelled=None, writing=None):
    """Make the PDF. Checks again first and uses that plan. A town with no POP (FIX FIRST): 'clean' refuses; 'draft'
    prints the overview and that town's page with the red DRAFT band, and _DRAFT in the file name. writing() is
    called when the PDF itself is written, the part QGIS cannot stop."""
    if mode not in ("clean", "draft"):
        raise ValueError(f"area mode {mode!r}")
    t0 = time.time()
    plan = plan_area(scan, kind, key, settings, kits_folder, progress, cancelled)
    if plan.blocked_text:
        raise AreaError(plan.blocked_text)
    bad = plan.fix_units()
    if bad and mode == "clean":
        raise AreaError(f"{_n(len(bad), 'town has', 'towns have')} no POP yet: {', '.join(u.name for u in bad)}. "
                        "Add the POP files and press Check again, or make the map marked DRAFT.")
    if not out_folder:
        raise AreaError("Choose the folder to save the map in.")
    atlas._writable_folder(out_folder)
    target = os.path.join(out_folder, file_name(plan, day, draft=bool(bad)))
    part = target + ".part"
    atlas._remove_quietly(part)
    if cancelled and cancelled():
        raise AreaError("Stopped. Nothing was made.")
    if writing:
        writing()
    try:
        result, err = layouts.export_atlas_pdf(plan.layout, part, DPI)
    except Exception:
        atlas._remove_quietly(part)
        raise
    if result != QgsLayoutExporter.ExportResult.Success or not os.path.exists(part):
        atlas._remove_quietly(part)
        raise AreaError("The map could not be made" + (f": {err}" if err else "") + ". Nothing was saved. Press "
                        "Make the PDF again; if it happens again, tell the PES.")
    pages = atlas.count_pdf_pages(part)
    path = atlas._place(part, target)
    return AreaResult(path=path, pages=pages, bytes=os.path.getsize(path), seconds=time.time() - t0,
                      wanted_path=target, draft_names=[u.name for u in bad])


def list_csv(plan):
    """Save list... of the check window: Level, Town, What is wrong, What to do."""
    import csv
    import io
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Level", "Town", "What is wrong", "What to do"])
    for f in plan.findings:
        w.writerow([LEVEL_WORDS[f.level], f.where["brgy"], f.text, f.fix])
    return out.getvalue()


def table_rows(plan):
    """The overview table as [(name, barangays, precincts, voters, drawn)] (the tests and Save list...)."""
    return [(u.name, u.barangays, u.precincts, u.voters, u.drawn_text()) for u in plan.units]
