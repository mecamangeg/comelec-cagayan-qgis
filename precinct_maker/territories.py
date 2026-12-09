"""Temporary territories (1.3.0-beta8, start-a-town wizard, plan section 4): every barangay of a town divided among
its POP mother precincts by a fixed program. No AI, no internet, no house counts (decision W2): each territory gets
land in proportion to its mother precinct's share of the barangay's POP voters (within 15 %), along the streets where
there are roads, and the numbers run from north-west to south-east.

The engine of cagayan-precinct/scripts/draft_territories.py (the 29 Cagayan kits of 5 December), moved into the add-on
with the house parts removed. The kit builder keeps its own copy, with house counts (decision W9).

The way each barangay is drawn (the best its files allow):
  1 STREETS    along streets, by land area     roads cut the barangay into street blocks
  2 STRAIGHT   straight cuts by land area       no road divides the barangay
  3 ISLANDS    one island or piece each         the barangay is in several pieces (Patunungan has 7)
  4 WHOLE      the whole barangay               one mother precinct: this is its territory, not a draft
  5 NOT_DRAWN  not drawn: "Still to draw"       not on the map, no outline, or no division within 15 % (W4)
A barangay with no POP precinct gets nothing (NO_POP); a barangay that already has precincts is left as it is.

  mother_groups(pop) -> {brgy key: {"NNNNA": {"rv", "n_est"}}}   the POP's mother precincts that need a territory
  plan_ways(ws, groups=None, pop=None) -> [row]           the way of every barangay of the town, without dividing
  plan_barangay(ws, brgy, groups=None, pop=None) -> plan   one barangay divided in memory: writes nothing
  plan_town(ws, groups=None, pop=None, progress, cancel)   every barangay planned in memory (the dry run)
  draft_town(ws, progress=None, cancel=None, day=None, describe=True) -> report   draws and saves the town
  coverage(ws, feat, plan) -> {"NNNNA": text}              COVERAGE of a plan, as the add-on's Describe words it
  densify_boundaries(ws) -> corners added                  run by draft_town first (see the function)
  is_temporary(precinct feature) -> bool                   its REMARKS still start with TEMPORARY DRAFT (W3)

Same files, same territories: each barangay's random trees are seeded from its PSGC code (else its name), and every
step runs in a fixed order. APP precincts (0007P1) have no row in the workspace's POP table, so they get no
territory; spin-offs are listed on their mother's territory (SPIN_OFFS), as everywhere in the add-on.

Shapes are worked on in the layer CRS (EPSG:4326) so territory edges match the barangay line exactly; areas and lengths
are measured in the workspace's UTM zone. Main thread only; progress and Stop are checked between barangays.
"""
import datetime
import math
import time
import traceback
import zlib
from collections import defaultdict

from osgeo import gdal, ogr
from qgis.core import (Qgis, QgsCoordinateTransform, QgsFeature, QgsGeometry, QgsMessageLog, QgsPointXY, QgsProject,
                       QgsProviderRegistry, QgsSpatialIndex, QgsUnitTypes, QgsVectorLayer)

from . import blocks as BL
from . import finetune as F
from . import pop_table
from . import precincts as P
from . import schema
from .compat import distance_unit_meters, log_text
from .vendor import tree_part

ogr.UseExceptions()

NO_POP, STREETS, STRAIGHT, ISLANDS, WHOLE, NOT_DRAWN = 0, 1, 2, 3, 4, 5
WAY_NAMES = {NO_POP: "No POP precinct", STREETS: "Along streets, by land area",
             STRAIGHT: "Straight cuts by land area", ISLANDS: "One island or piece each", WHOLE: "Whole barangay",
             NOT_DRAWN: "Not drawn"}
DRAFT_MARK = "TEMPORARY DRAFT"
REMARK_KIND = {STREETS: "streets and land area", STRAIGHT: "straight lines, land area", ISLANDS: "islands"}
REMARK = (DRAFT_MARK + " ({kind}) {date}: its land is sized to its share of the POP voters, not to where they live. "
          "Move the lines to where this precinct's voters live.")
WHOLE_TEXT = "The whole barangay"     # COVERAGE of a barangay's only precinct (as the kits)
REGULAR, ISLAND = schema.PRECINCT_TYPES[0], schema.PRECINCT_TYPES[1]
ADMIN = ("REG", "REG_CODE", "PROV", "PROV_CODE", "CITY_MUN", "CM_CODE", "DIST", "DIST_CODE", "BRGY", "BRGY_CODE")
EDIT = "COMELEC Cagayan QGIS: temporary territories of "   # the number guard leaves the add-on's own commands alone
LOG_TAG = "COMELEC Cagayan QGIS"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

TOLERANCE = 0.15          # every territory within +/-15 % of its POP share of the barangay's land
DENSIFY_DEG = 0.0001      # boundary corners at most this far apart (about 11 m) ...
DENSIFY_M = 11.0          # ... in a layer whose units are not degrees (a dry run reading a projected map)
CAP_SHARE = 0.30          # a piece of land over 30 % of the smallest territory is cut in two (a straight line) ...
MIN_SPLIT_M2 = 600.0      # ... unless it is smaller than this
PIECE_M2 = 25.0           # a part smaller than this is not a piece of its own (the checker's gap tolerance)
ATTEMPTS = 5              # partitions tried, each on finer pieces, before a barangay is left to draw by hand
BISECT_STEPS = 24         # cut position found to 1/16,777,216 of the piece's length
SURCHARGE = {"road": 0.5, "straight": 0.0, "far": 2.0}   # higher = cut there first (GerryChain's max-weight cut)


def _txt(v):
    return "" if v is None or str(v) == "NULL" else str(v).strip()


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _log(text, level=None):
    QgsMessageLog.logMessage(log_text(text), LOG_TAG, level if level is not None else Qgis.MessageLevel.Warning)


def date_text(day=None):
    """'7 Dec 2026' (English month names, whatever the computer's language)."""
    day = day or datetime.date.today()
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def remark(way, day=None):
    """The REMARKS of a temporary territory drawn the given way ('' for the whole barangay: it is not a draft)."""
    return REMARK.format(kind=REMARK_KIND[way], date=date_text(day)) if way in REMARK_KIND else ""


def seed_of(key):
    """The fixed seed of a barangay: from its PSGC code (else its name), the same on every computer."""
    return zlib.crc32(_txt(key).encode("utf-8")) & 0x7FFFFFFF


# ------------------------------------------------------------------------------------------ the POP's mother precincts
def mother_groups(pop):
    """{barangay key: {"NNNNA": {"rv": voters of the mother and its spin-offs, "n_est": established precincts}}} from a
    pop_table.Pop. Numbers merged into another precinct (MERGED_INTO) have no voters and get no territory; APP
    precincts are not in the table."""
    out = {}
    for key in sorted(pop.by_brgy):
        for n in pop.active(key):
            prc = f"{n:04d}A"
            row = pop.rows.get(prc) or {}
            out.setdefault(key, {})[prc] = {"rv": _int(row.get("TOT_RV")),
                                            "n_est": 1 + len(P.split_list(row.get("SPIN_OFFS")))}
    return out


def _groups(ws, groups, pop):
    if groups is not None:
        return groups
    if pop is None:
        pop = pop_table.load(getattr(ws, "gpkg", None))
    return mother_groups(pop)


# ------------------------------------------------------------------------------------------ outlines
def _measure_crs(ws):
    return ws.measure_crs


def _to_m(ws):
    return QgsCoordinateTransform(ws.barangays.crs(), _measure_crs(ws), QgsProject.instance())


def _metric(g, to_m):
    g = QgsGeometry(g)
    g.transform(to_m)
    return g


def densify_step(crs):
    """About 11 m in the layer's units: DENSIFY_DEG in degrees (every workspace), else DENSIFY_M converted."""
    if crs.isGeographic():
        return DENSIFY_DEG
    return DENSIFY_M * QgsUnitTypes.fromUnitToUnitFactor(distance_unit_meters(), crs.mapUnits())


def _outline(feat, step):
    """The barangay's outline made valid, with a corner every `step` (as densify_boundaries writes it)."""
    g = feat.geometry()
    if g is None or g.isEmpty():
        return QgsGeometry()
    if not g.isGeosValid():
        g = BL._polys(g.makeValid())
    d = g.densifyByDistance(step)
    if d is None or d.isEmpty():
        d = QgsGeometry(g)
    d.convertToMultiType()
    return d


def _pieces(g, to_m, min_m2=PIECE_M2):
    """The parts of a (multi)polygon larger than min_m2 (metric)."""
    return [p for p in BL._parts(g) if _metric(p, to_m).area() >= min_m2]


class _View:
    """What blocks.cut reads of a workspace, with the barangay's outline as given (densified in memory), so planning
    reads the outline that draft_town writes and changes nothing."""

    def __init__(self, ws, feat, outline):
        # only the two fields blocks.cut reads (precincts.brgy_key): a memory layer refuses values longer than a
        # copied field's length, and the source may hold some (a long VC_1)
        lyr = QgsVectorLayer("MultiPolygon?field=BRGY:string&field=BRGY_CODE:string", "outline", "memory")
        lyr.setCrs(ws.barangays.crs())
        f = QgsFeature(lyr.fields())
        f.setAttributes([_txt(feat["BRGY"]) or None, _txt(feat["BRGY_CODE"]) or None])
        f.setGeometry(outline)
        if not lyr.dataProvider().addFeatures([f]):
            raise RuntimeError(f"{_txt(feat['BRGY'])}: {lyr.dataProvider().lastError()}")
        self.barangays = self.precincts = lyr     # blocks.cut reads only the CRS of the precincts layer
        self.layers = {"roads": ws.layers.get("roads")}
        self.measure_crs = _measure_crs(ws)
        self.feature = next(lyr.getFeatures())


class _DescribeView:
    """The workspace as finetune.describe reads it, for one barangay's planned territories, before they are saved: its
    precincts are those territories in a memory layer (describe writes COVERAGE there, never in the file), its
    barangays only those near this one, in the layer's order; the roads and the file are the workspace's own.

    describe names a neighbouring barangay only where it lies within 3 m of the territory, but it measures every
    sample point's distance to every barangay of the town (two thirds of Make's time on Tuguegarao City, 49
    barangays, and on Calayan's long island coasts). A barangay farther than NEAR_DEG from this one can never be
    named, and of a near one only its land within NEAR_DEG of this one is kept: any point within 3 m of a territory
    lies there, so each distance under 3 m is the same, and the text is the same as describe gives on the saved map
    (a test compares them)."""
    NEAR_DEG = 0.0005    # about 55 m

    def __init__(self, ws, feat, plan):
        crs = ws.barangays.crs()
        mine = feat.geometry()
        box = mine.boundingBox()
        box.grow(self.NEAR_DEG)
        zone = mine.buffer(self.NEAR_DEG, 4)
        near = QgsVectorLayer("MultiPolygon?field=BRGY:string&field=BRGY_CODE:string", "near", "memory")
        near.setCrs(crs)
        feats = []
        for b in ws.barangays.getFeatures():
            if b.hasGeometry() and b.geometry().boundingBox().intersects(box) \
                    and b.geometry().distance(mine) <= self.NEAR_DEG:
                f = QgsFeature(near.fields())
                f.setAttributes([_txt(b["BRGY"]) or None, _txt(b["BRGY_CODE"]) or None])
                part = BL._polys(b.geometry().intersection(zone))
                f.setGeometry(part if not part.isEmpty() else b.geometry())
                feats.append(f)
        prc = QgsVectorLayer("MultiPolygon?field=PRC_NO:string&field=BRGY:string&field=BRGY_CODE:string"
                             "&field=COVERAGE:string", "planned", "memory")
        prc.setCrs(crs)
        ours = []
        for no in sorted(plan["territories"]):
            f = QgsFeature(prc.fields())
            f.setAttributes([no, _txt(feat["BRGY"]) or None, _txt(feat["BRGY_CODE"]) or None, None])
            f.setGeometry(plan["territories"][no])
            ours.append(f)
        for lyr, fs in ((near, feats), (prc, ours)):
            if not lyr.dataProvider().addFeatures(fs):
                raise RuntimeError(lyr.dataProvider().lastError())
        self.barangays, self.precincts = near, prc
        self.layers = dict(ws.layers, barangays=near, precincts=prc)
        self.gpkg = ws.gpkg
        self.measure_crs = _measure_crs(ws)


def _street_blocks(ws, feat, outline):
    view = _View(ws, feat, outline)
    return BL.cut(view, view.feature, water=[])


# ------------------------------------------------------------------------------------------ pieces of land (units)
def _faces(g, line):
    """g (polygon, layer CRS) cut by `line`: the pieces inside g, or [g] when the line misses it."""
    lines = QgsGeometry.unaryUnion([BL._boundary(g), line])
    faces = QgsGeometry.polygonize([lines]).asGeometryCollection()
    out = [f for f in faces if not f.isEmpty() and f.area() > 0 and g.contains(f.pointOnSurface())]
    return out if len(out) >= 2 else [g]


def _split(g, to_m, to_ll):
    """g cut in two by a straight line across its long side, where each side holds half its land."""
    gm = _metric(g, to_m)
    obb = gm.orientedMinimumBoundingBox()[0]
    ring = obb.asPolygon()[0] if not obb.isMultipart() else obb.asMultiPolygon()[0][0]
    e1 = (ring[1].x() - ring[0].x(), ring[1].y() - ring[0].y())
    e2 = (ring[2].x() - ring[1].x(), ring[2].y() - ring[1].y())
    ax = e1 if math.hypot(*e1) >= math.hypot(*e2) else e2
    n = math.hypot(*ax) or 1.0
    u = (ax[0] / n, ax[1] / n)
    v = (-u[1], u[0])
    c0 = gm.centroid().asPoint()
    span = [(p.x() - c0.x()) * u[0] + (p.y() - c0.y()) * u[1] for p in ring]
    lo, hi = min(span), max(span)
    big = 4 * (hi - lo) + 1000.0

    def at(t, s):
        return QgsPointXY(c0.x() + u[0] * t + v[0] * s, c0.y() + u[1] * t + v[1] * s)
    half_area = gm.area() / 2
    a, b = lo, hi
    for _ in range(BISECT_STEPS):     # the area median: bisection on the cut position
        t = (a + b) / 2
        half = QgsGeometry.fromPolygonXY([[at(lo - 1, -big), at(t, -big), at(t, big), at(lo - 1, big)]])
        if gm.intersection(half).area() < half_area:
            a = t
        else:
            b = t
    t = min(max((a + b) / 2, lo + 0.05 * (hi - lo)), hi - 0.05 * (hi - lo))
    line = QgsGeometry.fromPolylineXY([at(t, -big), at(t, big)]).densifyByCount(60)
    line.transform(to_ll)
    return _faces(g, line)


def _weigh(unit, to_m):
    unit["w"] = _metric(unit["g"], to_m).area() / 10000.0   # hectares
    return unit


def _refine(units, cap, to_m, to_ll, force=False):
    """One round: every piece over `cap` hectares (or every piece, with force) cut in two. Returns (units, changed)."""
    out, changed = [], False
    for u in units:
        if (force or u["w"] > cap) and u["w"] * 10000.0 > MIN_SPLIT_M2:
            pieces = _split(u["g"], to_m, to_ll)
            if len(pieces) >= 2:
                changed = True
                out.extend(_weigh({"g": g, "blk": u["blk"]}, to_m) for g in pieces)
                continue
        out.append(u)
    return out, changed


def _renode(units, to_m):
    units = BL._renode(units)   # every shared edge noded alike, so neighbours measure and dissolve exactly
    for u in units:
        _weigh(u, to_m)
    return units


def _units(blocks, weights, to_m, to_ll):
    """The street blocks, cut by straight lines where too big. [{"g", "blk", "w"}], w in hectares."""
    units = [_weigh({"g": g, "blk": i}, to_m) for i, g in enumerate(blocks)]
    total = sum(u["w"] for u in units)
    cap = CAP_SHARE * total * min(weights.values()) / sum(weights.values())
    for _ in range(12):           # each round halves every piece that is still too big
        units, changed = _refine(units, cap, to_m, to_ll)
        if not changed:
            break
    return _renode(units, to_m)


# ------------------------------------------------------------------------------------------ graph + partition
def _graph(units, to_m):
    """Adjacency with shared metres and the kind of line: road (different street blocks), straight (one block cut
    here), far (separate pieces joined so the graph is connected: an island, or a corner touch)."""
    ms = [_metric(u["g"], to_m) for u in units]
    idx = QgsSpatialIndex()
    for i, gm in enumerate(ms):
        f = QgsFeature(i)
        f.setGeometry(gm)
        idx.addFeature(f)
    nbrs = {i: set() for i in range(len(units))}
    edges = {}
    for i, gm in enumerate(ms):
        box = gm.boundingBox()
        box.grow(0.5)
        for j in sorted(idx.intersects(box)):
            if j <= i:
                continue
            shared = BL._shared(gm, ms[j])
            if shared >= 1.0:
                nbrs[i].add(j)
                nbrs[j].add(i)
                edges[(i, j)] = (shared, "straight" if units[i]["blk"] == units[j]["blk"] else "road")
    while True:   # join separate pieces to their nearest neighbour, smallest piece first
        comp, seen = [], set()
        for s in range(len(units)):
            if s in seen:
                continue
            stack, part = [s], {s}
            seen.add(s)
            while stack:
                a = stack.pop()
                for b in sorted(nbrs[a]):
                    if b not in seen:
                        seen.add(b)
                        part.add(b)
                        stack.append(b)
            comp.append(part)
        if len(comp) <= 1:
            break
        comp.sort(key=lambda c: (len(c), min(c)))
        small = comp[0]
        best = None
        for a in sorted(small):
            box = ms[a].boundingBox()
            for b in range(len(units)):
                if b in small:
                    continue
                if best is not None:   # a box farther than the best distance cannot hold a nearer piece
                    ob = ms[b].boundingBox()
                    dx = max(ob.xMinimum() - box.xMaximum(), box.xMinimum() - ob.xMaximum(), 0.0)
                    dy = max(ob.yMinimum() - box.yMaximum(), box.yMinimum() - ob.yMaximum(), 0.0)
                    if math.hypot(dx, dy) >= best[0]:
                        continue
                d = ms[a].distance(ms[b])
                if best is None or d < best[0]:
                    best = (d, a, b)
        _d, a, b = best
        nbrs[a].add(b)
        nbrs[b].add(a)
        edges[(min(a, b), max(a, b))] = (0.0, "far")
    return nbrs, edges, ms


def _edge_cost(length, kind):
    return length * (2.0 if kind == "straight" else 1.0)


def _worst(plan, units, targets):
    got = defaultdict(float)
    for v, p in plan.items():
        got[p] += units[v]["w"]
    return max(abs(got[p] - t) / t if t > 0 else 0.0 for p, t in targets.items()), got


def _plan_score(plan, units, edges, targets):
    dev, got = _worst(plan, units, targets)
    cut = sum(_edge_cost(length, kind) for (a, b), (length, kind) in edges.items() if plan[a] != plan[b])
    return (dev > TOLERANCE + 1e-9, cut * (1.0 + dev)), dev, got


def _polish(plan, units, edges, nbrs, targets, passes=30):
    """Local clean-up of a plan: move one boundary piece at a time to the neighbouring territory when that shortens
    the inside boundary, both territories stay one piece, and no territory leaves the tolerance (or gets further from
    its target than the plan's worst). Removes the spikes and hooks a random tree can leave."""
    plan = dict(plan)
    cost = {}
    for (a, b), (length, kind) in edges.items():
        cost[(a, b)] = cost[(b, a)] = _edge_cost(length, kind)
    got = defaultdict(float)
    members = defaultdict(set)
    for v, p in plan.items():
        got[p] += units[v]["w"]
        members[p].add(v)
    worst = max(abs(got[p] - t) / t if t > 0 else 0.0 for p, t in targets.items())
    limit = max(TOLERANCE, worst) + 1e-9

    def ok(p, w):
        t = targets[p]
        return t <= 0 or abs(w - t) / t <= limit

    def still_one_piece(p, v):
        rest = members[p] - {v}
        if not rest:
            return False
        start = min(rest)
        seen, stack = {start}, [start]
        while stack:
            a = stack.pop()
            for b in nbrs[a]:
                if b in rest and b not in seen:
                    seen.add(b)
                    stack.append(b)
        return len(seen) == len(rest)
    for _ in range(passes):
        moved = 0
        for v in sorted(plan):
            a = plan[v]
            for b in sorted({plan[w] for w in nbrs[v]} - {a}):
                gain = sum(cost.get((v, w), 0.0) * ((plan[w] == b) - (plan[w] == a)) for w in sorted(nbrs[v]))
                wv = units[v]["w"]
                if gain <= 1e-6 or not ok(a, got[a] - wv) or not ok(b, got[b] + wv) or not still_one_piece(a, v):
                    continue
                plan[v] = b
                members[a].discard(v)
                members[b].add(v)
                got[a] -= wv
                got[b] += wv
                moved += 1
                break
        if not moved:
            break
    return plan


def _partition(units, edges, nbrs, targets, seed):
    surcharge = {k: SURCHARGE[kind] for k, (_l, kind) in edges.items()}
    g = tree_part.Graph(nbrs, {i: u["w"] for i, u in enumerate(units)},
                        lambda a, b: surcharge.get((min(a, b), max(a, b)), 0.0))
    n = 60 if len(targets) <= 6 else 40
    plans, _stats = tree_part.tree_plans(g, targets, n=n, seed=seed, eps_ladder=(0.05, 0.10, 0.15),
                                         fallback=(0.25, 0.40, 0.70), max_attempts=20, restarts=4)
    if not plans:
        return None
    best = sorted(plans, key=lambda p: _plan_score(p, units, edges, targets)[0])[:5]   # polish the 5 best
    return min((_polish(p, units, edges, nbrs, targets) for p in best),
               key=lambda p: _plan_score(p, units, edges, targets)[0])


def _renumber_nw_se(plan, ms, groups, units, targets):
    """Within each size class (same number of established precincts), numbers run north-west to south-east, unless
    that puts a territory of the class beyond the tolerance (the Linao East rule; here class by class, so one class
    that cannot follow it does not stop the others)."""
    cx = defaultdict(lambda: [0.0, 0.0, 0.0])
    for v, p in plan.items():
        c = ms[v].centroid().asPoint()
        a = ms[v].area() or 1e-6
        cx[p][0] += c.x() * a
        cx[p][1] += c.y() * a
        cx[p][2] += a
    key = {p: (s[0] / s[2]) - (s[1] / s[2]) for p, s in cx.items()}     # small x - y = north-west
    by_class = defaultdict(list)
    for p in sorted(targets):
        by_class[groups[p]["n_est"]].append(p)
    limit = max(TOLERANCE, _worst(plan, units, targets)[0]) + 1e-9
    for n_est in sorted(by_class):
        nums = by_class[n_est]
        if len(nums) < 2:
            continue
        mapping = {p: p for p in targets}
        for old, new in zip(sorted(nums, key=lambda p: (key[p], p)), nums):
            mapping[old] = new
        trial = {v: mapping[p] for v, p in plan.items()}
        if _worst(trial, units, targets)[0] <= limit:
            plan = trial
            key = {mapping[p]: k for p, k in key.items()}
    return plan


# ------------------------------------------------------------------------------------------ planning (writes nothing)
def _find(ws, brgy):
    """The barangay feature of `brgy` (a feature, its key or its name), or None."""
    if isinstance(brgy, QgsFeature):
        return brgy
    s = _txt(brgy)
    named = None
    for b in ws.barangays.getFeatures():
        if P.brgy_key(b) == s:
            return b
        if named is None and _txt(b["BRGY"]).lower() == s.lower():
            named = b
    return named


def _base(key, name, way, groups, reason=""):
    return {"key": key, "name": name, "way": way, "way_name": WAY_NAMES[way], "reason": reason,
            "mothers": len(groups), "numbers": sorted(groups), "territories": {}, "rows": [], "worst_pct": 0.0,
            "rv": sum(g["rv"] for g in groups.values()), "straight_m": 0.0, "straight_km": 0.0, "units": 0,
            "blocks": 0, "pieces": 0, "seed": seed_of(key), "seconds": 0.0}


def way_of(ws, feat, groups, to_m=None):
    """(way, reason, outline, street blocks or None) of one barangay on the map, without dividing it."""
    if not groups:
        return NO_POP, "no POP precinct in this barangay", None, None
    outline = _outline(feat, densify_step(ws.barangays.crs()))
    if outline.isEmpty():
        return NOT_DRAWN, "the barangay has no outline on the map", None, None
    to_m = to_m or _to_m(ws)
    if len(groups) == 1:
        return WHOLE, "", outline, None
    if len(_pieces(outline, to_m)) >= 2:
        return ISLANDS, "", outline, None
    blocks = _street_blocks(ws, feat, outline)
    return (STREETS if len(blocks) >= 2 else STRAIGHT), "", outline, blocks


def plan_barangay(ws, brgy, groups=None, pop=None, seed=None):
    """One barangay divided among its POP mother precincts, in memory: nothing is written, nothing is changed.

    ws: a Workspace, or any object with .barangays (a layer with BRGY and BRGY_CODE; POP_ORDER optional), .layers
    (dict; "roads" optional), .measure_crs (metric) and, without `groups` or `pop`, .gpkg (its POP table).
    brgy: the barangay feature, its key (PSGC code, else name) or its name. groups: {"NNNNA": {"rv", "n_est"}} of this
    barangay (default: from `pop`, else the workspace's POP table). Returns a dict:
      key, name, way (1-5, or 0 with no POP precinct), way_name, reason (why not drawn), mothers, numbers,
      territories {"NNNNA": QgsGeometry, layer CRS, multipolygon}, rows [{prc, rv, n_est, share_pct, m2, target_m2,
      dev_pct, parts, type}], worst_pct (largest |deviation| from the POP share, %), straight_m / straight_km (the
      straight lines between territories), units, blocks, pieces, seed, seconds."""
    feat = _find(ws, brgy)
    key = P.brgy_key(feat) if feat is not None else _txt(brgy)
    if groups is None:
        groups = _groups(ws, None, pop).get(key, {})
    return _plan(ws, feat, key, _txt(feat["BRGY"]) if feat is not None else key, groups, seed)


def _plan(ws, feat, key, name, groups, seed=None):
    """plan_barangay for a barangay already found (feat None: a POP barangay that is not on the map)."""
    t0 = time.perf_counter()
    if feat is None:
        return dict(_base(key, name, NOT_DRAWN if groups else NO_POP, groups, "not on the map"),
                    seconds=round(time.perf_counter() - t0, 3))
    to_m = _to_m(ws)
    way, reason, outline, blocks = way_of(ws, feat, groups, to_m)
    out = _base(key, name, way, groups, reason)
    if seed is not None:
        out["seed"] = seed
    if way in (NO_POP, NOT_DRAWN):
        out["seconds"] = round(time.perf_counter() - t0, 3)
        return out
    pieces = _pieces(outline, to_m)
    out["pieces"] = len(pieces)
    if way == WHOLE:
        prc = next(iter(groups))
        out["territories"] = {prc: outline}
        m2 = _metric(outline, to_m).area()
        out["rows"] = [{"prc": prc, "rv": groups[prc]["rv"], "n_est": groups[prc]["n_est"], "share_pct": 100.0,
                        "m2": round(m2, 1), "target_m2": round(m2, 1), "dev_pct": 0.0, "parts": len(pieces),
                        "type": ISLAND if len(pieces) >= 2 else REGULAR}]
        out["seconds"] = round(time.perf_counter() - t0, 3)
        return out
    try:
        _divide(ws, feat, out, groups, outline, blocks, to_m)
    except Exception as exc:  # noqa: BLE001 - one barangay's trouble never stops the town: it is left to draw (W4)
        _log(f"Temporary territories of {name}: {traceback.format_exc()}")
        out.update(way=NOT_DRAWN, way_name=WAY_NAMES[NOT_DRAWN], territories={}, rows=[],
                   reason=f"could not be divided ({exc})")
    if out["way"] == NOT_DRAWN:
        out.update(territories={}, rows=[])
    out["seconds"] = round(time.perf_counter() - t0, 3)
    return out


def _divide(ws, feat, out, groups, outline, blocks, to_m):
    to_ll = QgsCoordinateTransform(_measure_crs(ws), ws.barangays.crs(), QgsProject.instance())
    if blocks is None:
        blocks = _street_blocks(ws, feat, outline)
    out["blocks"] = len(blocks)
    weights = {p: max(g["rv"], 1) for p, g in groups.items()}
    rv = sum(weights.values())
    units = _units(blocks, weights, to_m, to_ll)
    seed = out["seed"]
    plan = targets = edges = ms = None
    for attempt in range(ATTEMPTS):
        nbrs, edges, ms = _graph(units, to_m)
        total = sum(u["w"] for u in units)
        targets = {p: total * r / rv for p, r in weights.items()}
        if len(units) >= len(targets):
            plan = _partition(units, edges, nbrs, targets, seed + attempt)
            if plan is not None and _worst(plan, units, targets)[0] <= TOLERANCE + 1e-9:
                break
            plan = None
        if attempt == ATTEMPTS - 1:
            break
        # too coarse to fit the targets: cut finer and try again
        cap = CAP_SHARE * total * min(weights.values()) / rv / (2 ** (attempt + 1))
        units, _changed = _refine(units, cap, to_m, to_ll, force=len(units) < 2 * len(targets))
        units = _renode(units, to_m)
    if plan is None:
        out.update(way=NOT_DRAWN, way_name=WAY_NAMES[NOT_DRAWN], units=len(units),
                   reason=f"no division within {round(TOLERANCE * 100)} % of the POP shares was found")
        return
    plan = _renumber_nw_se(plan, ms, groups, units, targets)
    _key, dev, got = _plan_score(plan, units, edges, targets)
    terr = {p: BL._dissolve([units[v]["g"] for v in sorted(plan) if plan[v] == p]) for p in sorted(targets)}
    straight = sum(length for (a, b), (length, kind) in edges.items() if kind == "straight" and plan[a] != plan[b])
    rows = []
    for p in sorted(targets):
        parts = len(_pieces(terr[p], to_m))
        rows.append({"prc": p, "rv": groups[p]["rv"], "n_est": groups[p]["n_est"],
                     "share_pct": round(100.0 * weights[p] / rv, 2), "m2": round(got[p] * 10000.0, 1),
                     "target_m2": round(targets[p] * 10000.0, 1),
                     "dev_pct": round(100.0 * (got[p] - targets[p]) / targets[p], 2) if targets[p] else 0.0,
                     "parts": parts, "type": ISLAND if out["way"] == ISLANDS and parts >= 2 else REGULAR})
    out.update(territories=terr, rows=rows, worst_pct=round(100.0 * dev, 2), straight_m=round(straight, 1),
               straight_km=round(straight / 1000.0, 3), units=len(units))


def _town(ws, groups, pop):
    """[(barangay feature or None, key, name, groups)] in POP order, then the POP barangays not on the map."""
    if pop is None and groups is None:
        pop = pop_table.load(getattr(ws, "gpkg", None))
    groups = _groups(ws, groups, pop)
    out, seen = [], set()
    if ws.barangays.fields().indexOf("POP_ORDER") >= 0:
        order = P.barangay_order(ws)
    else:   # a map that is not a workspace yet (the dry run): by name
        order = sorted(ws.barangays.getFeatures(), key=lambda f: _txt(f["BRGY"]).upper())
    for b in order:
        key = P.brgy_key(b)
        seen.add(key)
        out.append((b, key, _txt(b["BRGY"]), groups.get(key, {})))
    names = pop.names if pop is not None else {}
    for key in sorted(k for k in groups if k not in seen and groups[k]):
        out.append((None, key, names.get(key, key), groups[key]))
    return out


def _still(plan):
    return {"key": plan["key"], "name": plan["name"], "numbers": pop_table.ranges(
        [int(n[:4]) for n in plan["numbers"]]), "count": plan["mothers"], "reason": plan["reason"]}


def plan_ways(ws, groups=None, pop=None):
    """The way each barangay of the town would be drawn, without dividing any (the dry run's quick look). A row per
    barangay in POP order, then the POP barangays not on the map: {key, name, way, way_name, mothers, reason}.
    Only a division can show that a barangay cannot be divided within 15 %: plan_town does that."""
    to_m = _to_m(ws)
    rows = []
    for b, key, name, g in _town(ws, groups, pop):
        if b is None:
            way, reason = NOT_DRAWN, "not on the map"
        else:
            way, reason, _o, _b = way_of(ws, b, g, to_m)
        rows.append({"key": key, "name": name, "way": way, "way_name": WAY_NAMES[way], "mothers": len(g),
                     "reason": reason})
    return rows


def plan_town(ws, groups=None, pop=None, progress=None, cancel=None):
    """Every barangay planned in memory, as draft_town would draw it (the same function, so the counts agree).
    Nothing is written. Returns {"barangays": [plan], "still_to_draw": [...], "cancelled", "seconds"}."""
    t0 = time.perf_counter()
    town = _town(ws, groups, pop)
    plans, cancelled = [], False
    for i, (b, key, name, g) in enumerate(town):
        if cancel is not None and cancel():
            cancelled = True
            break
        if progress is not None:
            progress(i, len(town), name)
        plans.append(_plan(ws, b, key, name, g))
    if progress is not None and not cancelled:
        progress(len(town), len(town), "")
    return {"barangays": plans, "still_to_draw": [_still(p) for p in plans if p["way"] == NOT_DRAWN],
            "cancelled": cancelled, "seconds": round(time.perf_counter() - t0, 2)}


# ------------------------------------------------------------------------------------------ writing
def _table(lyr):
    return QgsProviderRegistry.instance().decodeUri("ogr", lyr.source()).get("layerName") or ""


def _disk_rows(gpkg, table, fields):
    """{fid: {field: value}} read straight from the file (its own GDAL connection: what is really saved)."""
    ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR | gdal.OF_READONLY)
    try:
        lyr = ds.GetLayerByName(table)
        if lyr is None:
            return {}
        return {f.GetFID(): {k: f.GetField(k) for k in fields} for f in lyr}
    finally:
        ds = None


def densify_boundaries(ws, step=None):
    """A corner every `step` (default densify_step: about 11 m) along every barangay and town line, the lines
    themselves unchanged.

    Why (the densify lesson of the kits): a source boundary can have straight edges kilometres long. A straight edge in
    longitude/latitude is slightly curved in the UTM zone where the checker measures, so a territory with a corner
    part-way along such an edge measured up to 200 m2 outside its barangay, or overlapping the next one. With short
    edges the curve is negligible, and two barangays sharing an edge get the same corners. Written through the data
    provider (GDAL), reloaded, and checked on disk. Returns the corners added (0 when already done)."""
    added = 0
    for role in ("barangays", "aor"):
        lyr = ws.layers.get(role)
        if lyr is None:
            continue
        if lyr.isEditable() and lyr.isModified():
            raise RuntimeError(f"The {lyr.name()} layer has unsaved edits: save or discard them first")
        changes, counts = {}, {}
        each = step or densify_step(lyr.crs())
        for f in lyr.getFeatures():
            g = f.geometry()
            if g is None or g.isEmpty():
                continue
            d = g.densifyByDistance(each)
            if d is not None and not d.isEmpty() and d.constGet().nCoordinates() > g.constGet().nCoordinates():
                d.convertToMultiType()
                added += d.constGet().nCoordinates() - g.constGet().nCoordinates()
                changes[f.id()] = d
                counts[f.id()] = d.constGet().nCoordinates()
        if not changes:
            continue
        if not lyr.dataProvider().changeGeometryValues(changes):
            raise RuntimeError(f"The {lyr.name()} outlines could not be saved (read-only file?)")
        lyr.reload()
        ds = gdal.OpenEx(ws.gpkg, gdal.OF_VECTOR | gdal.OF_READONLY)
        try:
            t = ds.GetLayerByName(_table(lyr))
            for fid, n in counts.items():
                f = t.GetFeature(fid)
                ref = f.GetGeometryRef() if f is not None else None
                got = QgsGeometry()
                if ref is not None:
                    got.fromWkb(bytes(ref.ExportToIsoWkb()))
                if got.isNull() or got.constGet().nCoordinates() != n:
                    raise RuntimeError(f"The {lyr.name()} outlines were not saved as written (feature {fid})")
        finally:
            ds = None
    return added


def coverage(ws, feat, plan):
    """{"NNNNA": COVERAGE} of a plan's territories, as the add-on's Describe (finetune.describe) words it: the roads,
    neighbouring barangays and precincts on each side. Computed in memory; the whole barangay: WHOLE_TEXT."""
    if plan["way"] == WHOLE:
        return {p: WHOLE_TEXT for p in plan["territories"]}
    if not plan["territories"]:
        return {}
    return F.describe(_DescribeView(ws, feat, plan), plan["name"], only=sorted(plan["territories"]))


def _features(ws, feat, plan, pop, day, cover):
    """The precinct features of a plan, every field filled: the barangay's names and codes, the number, the POP
    values (spin-offs, cluster, voters, voting center), the type, REMARKS and COVERAGE."""
    fields = ws.precincts.fields()
    rows = {r["prc"]: r for r in plan["rows"]}
    text = remark(plan["way"], day)
    out = []
    for prc in sorted(plan["territories"]):
        values = {k: feat[k] for k in ADMIN if fields.indexOf(k) >= 0}
        values.update({k: v for k, v in pop.values(prc).items() if fields.indexOf(k) >= 0})
        values.update(PRC_NO=prc, PRC_TYPE=rows[prc]["type"], REMARKS=text[:254] or None,
                      COVERAGE=_txt(cover.get(prc))[:254] or None)
        f = QgsFeature(fields)
        for k, v in values.items():
            if fields.indexOf(k) >= 0:
                f[k] = v
        g = QgsGeometry(plan["territories"][prc])
        g.convertToMultiType()
        f.setGeometry(g)
        out.append(f)
    return out


def _row(plan, extra=None):
    r = {k: plan[k] for k in ("key", "name", "way", "way_name", "reason", "mothers", "worst_pct", "straight_km",
                              "units", "blocks", "pieces", "seconds")}
    r["territories"] = len(plan["territories"])
    r.update(extra or {})
    return r


def draft_town(ws, progress=None, cancel=None, day=None, describe=True, project=None):
    """Draw the temporary territories of every barangay of a loaded workspace and save them.

    project: the project the workspace is loaded in (default: the open one); the recount of totals writes the
    form's voting-center list and variables there (Start all passes its own private project).

    progress(done, total, barangay name) is called before each barangay; cancel() -> True stops between barangays.
    Each barangay is planned (plan_barangay), described (COVERAGE, as finetune.describe words it; describe=False
    leaves it empty) and saved in one write of the file (one GDAL transaction), so a Stop or a failure leaves only
    whole barangays. The territories go straight to the file, not through the edit buffer: their numbers and POP
    values are set here, and the number guard would read the POP again for each one (quadratic in a big town).
    Barangays that already have precincts are left as they are ("kept"). The barangay and town outlines are densified
    first (densify_boundaries). At the end the layer is reloaded, the territories checked on disk, and the totals
    recomputed.

    Returns {"barangays": [{key, name, way, way_name, reason, mothers, territories, worst_pct, straight_km, units,
    blocks, pieces, seconds, coverage}], "still_to_draw": [{key, name, numbers, count, reason}], "kept": [names],
    "drawn": territories added, "cancelled": bool, "densified": corners added, "seconds": total}."""
    t0 = time.perf_counter()
    layer = ws.precincts
    if layer.isEditable() and layer.isModified():
        raise RuntimeError("The precincts layer has unsaved edits: save or discard them first")
    pop = pop_table.load(ws.gpkg)
    if not pop:
        raise ValueError("This workspace has no POP: Import POP first, so each barangay's precincts are known")
    densified = densify_boundaries(ws)
    town = _town(ws, None, pop)
    drawn_keys = {P.brgy_key(f) for f in layer.getFeatures()}
    used = {_txt(f["PRC_NO"]).upper(): _txt(f["BRGY"]) for f in layer.getFeatures()}
    report = {"barangays": [], "still_to_draw": [], "kept": [], "drawn": 0, "cancelled": False,
              "densified": densified}
    written = {}
    try:
        for i, (b, key, name, groups) in enumerate(town):
            if cancel is not None and cancel():
                report["cancelled"] = True
                for _b, k, n, g in town[i:]:
                    if g and k not in drawn_keys:
                        report["still_to_draw"].append({"key": k, "name": n, "numbers": pop_table.ranges(
                            [int(p[:4]) for p in g]), "count": len(g), "reason": "stopped before it was drawn"})
                break
            if progress is not None:
                progress(i, len(town), name)
            if key in drawn_keys:
                report["kept"].append(name)
                continue
            plan = _plan(ws, b, key, name, groups)
            taken = sorted(n for n in plan["territories"] if n in used)
            if taken:
                plan.update(way=NOT_DRAWN, way_name=WAY_NAMES[NOT_DRAWN], territories={}, rows=[],
                            reason=f"{', '.join(taken)} already on the map (in {used[taken[0]] or 'another barangay'})")
            extra = {}
            if plan["territories"]:
                written[key] = _save_barangay(ws, b, plan, pop, day, describe, extra)
                for n in written[key]:
                    used[n] = name
                report["drawn"] += len(written[key])
            elif plan["way"] == NOT_DRAWN:
                report["still_to_draw"].append(_still(plan))
            report["barangays"].append(_row(plan, extra))
        else:
            if progress is not None:
                progress(len(town), len(town), "")
    finally:   # whatever happened, the layer shows what the file holds, and the totals follow it
        layer.reload()
        layer.updateExtents()
        layer.triggerRepaint()
        if written:
            P.recompute_totals(ws, save=True, project=project)
    _verify(ws, written)
    report["seconds"] = round(time.perf_counter() - t0, 2)
    return report


def _save_barangay(ws, feat, plan, pop, day, describe, extra):
    """One barangay's territories written to the file in one call (one transaction). Returns their numbers."""
    cover = {}
    if plan["way"] == WHOLE:
        cover = coverage(ws, feat, plan)
        extra["coverage"] = WHOLE_TEXT
    elif describe:
        try:
            cover = coverage(ws, feat, plan)
            extra["coverage"] = "written"
        except Exception as exc:  # noqa: BLE001 - the territories stand without it; 4 Check lists it as empty
            _log(f"Territory descriptions of {plan['name']}: {traceback.format_exc()}")
            extra["coverage"] = f"not written ({exc})"
    else:
        extra["coverage"] = "not written"
    feats = _features(ws, feat, plan, pop, day, cover)
    provider = ws.precincts.dataProvider()
    ok, _added = provider.addFeatures(feats)
    if not ok:
        raise RuntimeError(f"Saving the territories of {plan['name']} failed: {provider.lastError()}")
    return sorted(plan["territories"])


def _verify(ws, written):
    """Every territory drawn is in the file, in its barangay, with its REMARKS (read with GDAL, not through QGIS)."""
    if not written:
        return
    rows = _disk_rows(ws.gpkg, _table(ws.precincts), ("PRC_NO", "BRGY_CODE", "BRGY", "REMARKS"))
    on_disk = defaultdict(set)
    for r in rows.values():
        k = _txt(r["BRGY_CODE"]) or _txt(r["BRGY"])
        on_disk[k].add(_txt(r["PRC_NO"]).upper())
    missing = [f"{n} ({k})" for k, nums in sorted(written.items()) for n in nums if n not in on_disk[k]]
    if missing:
        raise RuntimeError(f"Territories not found in the file after saving: {', '.join(missing[:10])}")


def is_temporary(feature):
    """Is this precinct's territory still a temporary draft (its REMARKS start with TEMPORARY DRAFT)?"""
    return _txt(feature["REMARKS"]).upper().startswith(DRAFT_MARK)
