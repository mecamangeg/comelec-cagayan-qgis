"""Adjust boundary (1.5.0, docs/adjust-boundary-plan.md): the engine behind the tool. It has no buttons, so a test (or
the AI) can use it exactly as the tool does.

The EO picks a precinct; its boundary shows a few points to drag:
  anchor points   where it meets two other precincts, the barangay line or land of no precinct; where a line of the
                  precinct has fewer than 3, its sharpest corners become anchor points too. Moved, never removed
  bend points     suggested at the clear bends of each side, or added by clicking a side. Added, moved, removed

  ol = outline(ws, prc)                    the points of a precinct (its number, or the feature the EO clicked)
  ol.points                                Point objects: .kind ("anchor" / "bend"), .why, .xy (layer CRS)
  ol.hint(point), ol.locked(point)         what the cursor says over a point; the locked precincts it would change
  ol.add_bend(xy, within_m=None)           a bend point on the side nearest xy; the shape does not change
  ol.preview(point, xy) -> [QgsGeometry]   the new lines only, fast enough to follow the mouse
  ol.snap(xy, within_m) -> QgsPointXY      a drop near a precinct corner or a road crossing goes onto it (or None)
  ol.plan_move(point, xy) -> Plan          everything moving the point would do, changing nothing
  ol.plan_remove(point) -> Plan            the same for removing a bend point (Plan.forget: only ol.forget(point))
  outline(ws, prc, previous=ol)            after a change: the points that are still corners stay where they were

How a change is worked out: all at once, from one copy of the map, never as several Give land steps (their result
could depend on their order: the plan's review).
  1. The lines that move. A bend point: the two pieces of its line next to it. An anchor point: every line that meets
     there, the line between two neighbours too. Each piece ends at the next point along its line: its fixed end.
  2. Each new piece runs from its fixed end to the new place of the point:
     - along the barangay line, when an anchor point on it slides;
     - along the roads, when the old piece ran along a road and the road path is mostly road and no long way round;
     - stretched, when the old piece did not run along a road;
     - straight, when a bend point is removed, or when nothing else fits.
  3. Every precinct line through the point has its stretch between the two fixed ends replaced by the new pieces
     ("ring surgery"). A line two precincts share gets the very same corners in both.
  4. The checks: every line simple and the right way round, valid shapes; the precincts touched still cover exactly
     the land they covered, with no new overlap; nothing enters a precinct not touched or leaves the barangay; no
     sliver; no locked precinct. Old flaws (a hairline gap from before) may not get worse; they are not mended either.
Plan.ok False: Plan.reason says why in the EO's words and Plan.spot is where. Nothing here writes to the layer:
quick.plan_for(ws, "adjust", plan=plan) and quick.run do the change (one Undo step, the territory descriptions, the
checks; in a barangay of street blocks, whole blocks move).

Shapes stay in the layer's CRS; lengths, areas and new lines are worked out in the workspace's metric CRS. A corner
that does not move keeps its coordinates to the last digit; a new corner sits on the add-on's grid (blocks.GRID, the 9
decimals of a degree that street blocks use).
"""
import heapq
import math
from collections import defaultdict

from qgis.core import (Qgis, QgsCoordinateTransform, QgsFeature, QgsGeometry, QgsPointXY, QgsProject, QgsRectangle,
                       QgsSpatialIndex)

from . import blocks as B
from . import finetune as F
from . import locks
from . import precincts as P

EDGE, GAP = "EDGE", "GAP"     # what is across a piece of outline when it is no precinct of the barangay
DECIMALS = round(-math.log10(B.GRID))   # a new corner is rounded to this many decimals of the layer's units
NEAR_M = 0.10                 # two lines less than this apart count as one (a hairline gap from before)
PROBE_M = 0.6                 # what is across a segment is looked up this far out from its middle
SMOOTH_M = 1.0                # a run of outline shorter than this between two runs of one neighbour is that neighbour
BEND_MIN_M, BEND_SHARE = 30.0, 0.12     # suggested bend points: Douglas-Peucker at this tolerance (or share of a side)
ON_ROAD_M, ON_ROAD_SHARE = 8.0, 0.70    # a piece ran along a road: this share of it within this of a road
FREE_COST = 1.6               # the road path: a metre across land costs this many metres along a road
FREE_SHARE, FREE_MIN_M = 0.25, 30.0     # ... taken only if at most this share (or this much) of it is across land
DETOUR, DETOUR_M = 2.0, 50.0  # ... and it is at most this many times the straight line, plus this
ROAD_GAP_M = 30.0             # two road ends this close are joined (a break in the road data)
CORRIDOR = (40.0, 250.0, 0.4)  # the roads looked at: this far either side of the straight line (min, max, share)
LANE_M = 10.0                 # two new pieces with this much road in common ran up one lane and back: straight
SLIVER_M2, THIN_M = B.SLIVER_M2, B.THIN_M   # a precinct smaller or thinner than this is a sliver (street blocks' sizes)
BIG_SHARE = 0.25              # a change that moves more than this share of a precinct's land is asked about first
AREA_EPS = 1.0                # m²: less than this is drawing noise
ROADS_AROUND_M = 300.0        # roads this far around the barangay are read
SLIDE_END_M = 1.0             # an anchor point sliding along the barangay line stops this far from the next point
KEEP_M = 0.01                 # an added bend point never moved is put back on its line when the line is this close

SHORTER = "Move the point a shorter way, or add a bend point first."
FOLD = "This side would fold over itself. " + SHORTER
GAP_LEFT = "This would leave land with no precinct. Move the point the other way, or a shorter way."
OUTSIDE = "Points stop at the barangay line: this would cross it."
DROP_INSIDE = "Points stop at the barangay line: drop it inside the barangay."
STALE = "The map changed since the points were found: they are found again. Try once more."
NOT_MOVED = "The point did not move."
NO_REMOVE = "Anchor points can't be removed; you can move them."
NO_SLIDE = "This anchor point can't slide along the barangay line here."


# ------------------------------------------------------------------------------------------ small helpers
def _txt(v):
    return F._txt(v)


def _no(f):
    return _txt(f["PRC_NO"]).upper()


def _dist(a, b):
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _length(pts):
    return sum(_dist(a, b) for a, b in zip(pts, pts[1:]))


def _ha(m2):
    """An area in the EO's words: "450 m²", "1.7 ha"."""
    if m2 < 1000:
        return f"{m2:,.0f} m²"
    return f"{m2 / 10000:,.1f} ha" if m2 < 1e6 else f"{m2 / 10000:,.0f} ha"


def _and(items):
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _dp(pts, tol):
    """Douglas-Peucker on a polyline [(x, y)]: the indices kept, the first and the last always."""
    keep = {0, len(pts) - 1}
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        (x1, y1), (x2, y2) = pts[a], pts[b]
        L = math.hypot(x2 - x1, y2 - y1)
        best, idx = 0.0, None
        for i in range(a + 1, b):
            x, y = pts[i]
            d = abs((x2 - x1) * (y1 - y) - (x1 - x) * (y2 - y1)) / L if L > 1e-9 else math.hypot(x - x1, y - y1)
            if d > best:
                best, idx = d, i
        if idx is not None and best > tol:
            keep.add(idx)
            stack += [(a, idx), (idx, b)]
    return sorted(keep)


def _bend_tol(pts):
    return max(BEND_MIN_M, BEND_SHARE * _length(pts))


def _seg_project(p, a, b):
    """(distance, t, (x, y)): the point of segment a-b nearest p."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 < 1e-18 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2))
    q = (a[0] + t * dx, a[1] + t * dy)
    return _dist(p, q), t, q


def _polyline(pts):
    return QgsGeometry.fromPolylineXY([QgsPointXY(x, y) for x, y in pts])


def _signed_area(pts):
    """The signed area of a closed line [(x, y)] (first corner not repeated), counter-clockwise positive. Worked from
    the first corner, so big map coordinates lose no digits."""
    x0, y0 = pts[0]
    s = 0.0
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
        s += (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
    return s / 2.0


def _contains(engine, x, y):
    g = QgsGeometry.fromPointXY(QgsPointXY(x, y))   # kept alive while GEOS reads it: a freed temporary crashed QGIS
    return engine.contains(g.constGet())


# A corner: (x, y) in the layer's CRS and (x, y) in metres, as one tuple (lx, ly, mx, my).
def _m(v):
    return v[2], v[3]


def _same(v, w):
    return v[0] == w[0] and v[1] == w[1]


def _fids(label):
    return set() if label in (EDGE, GAP, None) else {label}


# ------------------------------------------------------------------------------------------ the roads
class _Roads:
    """The roads around a barangay, in metres, and the road path between two points (the test of 18 Dec, adopted)."""

    def __init__(self, net):
        self.lines, self.index, self._bufs = [], QgsSpatialIndex(), {}
        lyr = net.ws.layers.get("roads")
        if lyr is None:
            return
        project = QgsProject.instance()
        to_m = QgsCoordinateTransform(lyr.crs(), net.ws.measure_crs, project)
        box = QgsRectangle(net.brgy_m.boundingBox())
        box.grow(ROADS_AROUND_M)
        layer_box = QgsCoordinateTransform(net.ws.measure_crs, lyr.crs(), project).transformBoundingBox(box)
        for f in lyr.getFeatures(layer_box):
            if not f.hasGeometry() or f.geometry().isEmpty():
                continue
            g = QgsGeometry(f.geometry())
            g.transform(to_m)
            feat = QgsFeature(len(self.lines))
            feat.setGeometry(g)
            self.index.addFeature(feat)
            self.lines.append(g)

    def _buffer(self, i):
        if i not in self._bufs:
            self._bufs[i] = self.lines[i].buffer(ON_ROAD_M, 4)
        return self._bufs[i]

    def share(self, pts):
        """The share of the polyline `pts` (metres) within ON_ROAD_M of a road (as the test of 18 Dec measured it)."""
        if not self.lines or len(pts) < 2:
            return 0.0
        g = _polyline(pts)
        L = g.length()
        if L <= 0:
            return 0.0
        box = g.boundingBox()
        box.grow(2 * ON_ROAD_M)
        near = [self._buffer(i) for i in self.index.intersects(box)]
        if not near:
            return 0.0
        return g.intersection(QgsGeometry.unaryUnion(near)).length() / L

    def path(self, a, b):
        """The road path from a to b (metres), or None: mostly road, no long way round, inside the corridor."""
        if not self.lines:
            return None
        chord = _dist(a, b)
        if chord < 1.0:
            return None
        width = min(CORRIDOR[1], max(CORRIDOR[0], CORRIDOR[2] * chord))
        corridor = _polyline([a, b]).buffer(width, 4)
        clipped = []
        for i in self.index.intersects(corridor.boundingBox()):
            g = self.lines[i].intersection(corridor)
            if not g.isEmpty() and g.type() == Qgis.GeometryType.Line:
                clipped.append(g)
        if not clipped:
            return None
        nodes, edges = {}, defaultdict(list)

        def node(x, y):
            k = (round(x, 2), round(y, 2))
            nodes.setdefault(k, (x, y))
            return k
        noded = QgsGeometry.unaryUnion(clipped)
        parts = noded.asMultiPolyline() if noded.isMultipart() else [noded.asPolyline()]
        seqs = [s for s in ([(p.x(), p.y()) for p in part] for part in parts) if len(s) > 1]

        def nearest_on(seq, spot):
            """(distance, segment, position, spot) of the place on road `seq` nearest `spot`."""
            return min((_seg_project(spot, seq[i], seq[i + 1]) + (i,) for i in range(len(seq) - 1)),
                       key=lambda r: r[0])
        for seq in seqs:
            for end in (a, b):                           # the spot on each road nearest each end is a node too
                d, t, q, i = nearest_on(seq, end)
                if 0.0 < t < 1.0:
                    seq.insert(i + 1, q)
        count = defaultdict(int)
        for seq in seqs:
            for e in (seq[0], seq[-1]):
                count[node(*e)] += 1
        bridges = []
        for si, seq in enumerate(seqs):                  # a road that stops short of another, or just past its line
            for e in (seq[0], seq[-1]):
                if count[node(*e)] != 1:
                    continue
                for oi, other in enumerate(seqs):
                    if oi == si:
                        continue
                    d, t, q, i = nearest_on(other, e)
                    if d <= ROAD_GAP_M and 0.0 < t < 1.0:
                        other.insert(i + 1, q)
                        bridges.append((e, q))
        for seq in seqs:
            ks = [node(x, y) for x, y in seq]
            for u, v in zip(ks, ks[1:]):
                if u != v:
                    d = _dist(nodes[u], nodes[v])
                    edges[u].append((v, d, False))
                    edges[v].append((u, d, False))
        for e, q in bridges:                             # crossed as land (none when the two are within 1 cm)
            u, v = node(*e), node(*q)
            if u != v:
                d = _dist(nodes[u], nodes[v])
                edges[u].append((v, d, True))
                edges[v].append((u, d, True))
        ends = [k for k, e in edges.items() if len(e) == 1]
        for u in ends:                                   # a break in the road data: crossed as land
            for v in list(nodes):
                if v != u and all(w != v for w, _d, _f in edges[u]):
                    d = _dist(nodes[u], nodes[v])
                    if d <= ROAD_GAP_M:
                        edges[u].append((v, d, True))
                        edges[v].append((u, d, True))
        A, Z = node(*a), node(*b)
        for end in (A, Z):                               # the two ends reach any road node across land
            for v in list(nodes):
                if v not in (A, Z):
                    d = _dist(nodes[end], nodes[v])
                    edges[end].append((v, d, True))
                    edges[v].append((end, d, True))
        edges[A].append((Z, chord, True))
        edges[Z].append((A, chord, True))
        dist, prev, todo = {A: 0.0}, {}, [(0.0, A)]
        while todo:
            d, u = heapq.heappop(todo)
            if u == Z:
                break
            if d > dist.get(u, 1e30):
                continue
            for v, w, free in edges[u]:
                nd = d + (w * FREE_COST if free else w)
                if nd < dist.get(v, 1e30):
                    dist[v], prev[v] = nd, (u, free, w)
                    heapq.heappush(todo, (nd, v))
        if Z not in prev:
            return None
        out, k, free_m = [Z], Z, 0.0
        while k != A:
            u, free, w = prev[k]
            free_m += w if free else 0.0
            out.append(u)
            k = u
        pts = [nodes[k] for k in reversed(out)]
        pts[0], pts[-1] = a, b
        L = _length(pts)
        if len(pts) <= 2 or free_m > max(FREE_MIN_M, FREE_SHARE * L) or L > DETOUR * chord + DETOUR_M:
            return None
        return pts


# ------------------------------------------------------------------------------------------ the barangay
class _Ring:
    """One line of a precinct: an outer line or an inner one. `v`: its corners (lx, ly, mx, my), not closed.
    `labels[i]`: what is across the segment from corner i to corner i + 1."""

    def __init__(self, fid, part, k, verts, labels=None):
        self.fid, self.part, self.k, self.v, self.labels = fid, part, k, verts, labels

    def copy(self):
        return _Ring(self.fid, self.part, self.k, list(self.v), list(self.labels) if self.labels is not None else None)

    def metres(self):
        return [_m(v) for v in self.v]


class _Net:
    """A barangay as the engine sees it: its precincts (each line labelled with what is across it), the barangay line
    and the roads, read once from the layers as they are now."""

    def __init__(self, ws, key):
        self.ws, self.key = ws, key
        lyr = ws.precincts
        project = QgsProject.instance()
        self.fwd = QgsCoordinateTransform(lyr.crs(), ws.measure_crs, project)
        self.back = QgsCoordinateTransform(ws.measure_crs, lyr.crs(), project)
        self.feats, self.mg, self.eng, self._rings = {}, {}, {}, {}
        self.index = QgsSpatialIndex()
        for f in lyr.getFeatures():
            if P.brgy_key(f) != key or not f.hasGeometry() or f.geometry().isEmpty():
                continue
            self.feats[f.id()] = f
            g = QgsGeometry(f.geometry())
            g.transform(self.fwd)
            self.mg[f.id()] = g
            feat = QgsFeature(f.id())
            feat.setGeometry(g)
            self.index.addFeature(feat)
        brgy = next((b for b in ws.barangays.getFeatures() if P.brgy_key(b) == key), None)
        if brgy is not None and brgy.hasGeometry() and not brgy.geometry().isEmpty():
            g = QgsGeometry(brgy.geometry())
            g.transform(QgsCoordinateTransform(ws.barangays.crs(), ws.measure_crs, project))
        else:                                            # no barangay shape: the precincts' outer line stands for it
            g = QgsGeometry.unaryUnion(list(self.mg.values()))
        self.brgy_m = g
        self.brgy_eng = self._engine(g)
        self.locked = {n.upper() for n in locks.numbers(ws)}
        self._roads = None
        self.signature = {fid: f.geometry().asWkb() for fid, f in self.feats.items()}

    @staticmethod
    def _engine(g):
        e = QgsGeometry.createGeometryEngine(g.constGet())   # g is kept (self.mg, self.brgy_m) as long as the engine
        e.prepareGeometry()
        return e

    def engine(self, fid):
        if fid not in self.eng:
            self.eng[fid] = self._engine(self.mg[fid])
        return self.eng[fid]

    @property
    def roads(self):
        if self._roads is None:
            self._roads = _Roads(self)
        return self._roads

    def no(self, label):
        if label == EDGE:
            return "the barangay line"
        if label == GAP:
            return "land of no precinct"
        return _no(self.feats[label])

    def near(self, pt_m, dist=NEAR_M):
        r = QgsRectangle(pt_m[0] - dist, pt_m[1] - dist, pt_m[0] + dist, pt_m[1] + dist)
        return [fid for fid in self.index.intersects(r) if fid in self.feats]

    def corner_near(self, pt_m, dist=NEAR_M):
        """The corner of a precinct line nearest `pt_m` (metres) within `dist`, or None. A point dropped there lands
        on it exactly: a few tenths of a millimetre off, the lines would miss each other, and no check would see that
        they close off land or cut it in two."""
        best = None
        for fid in self.near(pt_m, dist):
            for ring in self.rings_of(fid):
                for v in ring.v:
                    d = _dist(_m(v), pt_m)
                    if d <= dist and (best is None or d < best[0]):
                        best = (d, v)
        return best and best[1]

    def to_layer(self, x, y):
        """A new corner from metres: on the grid in the layer's CRS, and its metres from there (so both agree)."""
        p = self.back.transform(QgsPointXY(x, y))
        lx, ly = round(p.x(), DECIMALS), round(p.y(), DECIMALS)
        q = self.fwd.transform(QgsPointXY(lx, ly))
        return (lx, ly, q.x(), q.y())

    def rings_of(self, fid):
        """The lines of a precinct, labelled, as fresh copies (the caller may change them). Repeated corners are
        dropped; a line of fewer than 3 corners is left out."""
        if fid not in self._rings:
            out = []
            g = self.feats[fid].geometry()
            gm = self.mg[fid]
            polys = g.asMultiPolygon() if g.isMultipart() else [g.asPolygon()]
            polys_m = gm.asMultiPolygon() if gm.isMultipart() else [gm.asPolygon()]
            for pi, (poly, poly_m) in enumerate(zip(polys, polys_m)):
                for k, (ring, ring_m) in enumerate(zip(poly, poly_m)):
                    verts = []
                    for p, q in zip(ring[:-1], ring_m[:-1]):
                        v = (p.x(), p.y(), q.x(), q.y())
                        if not verts or not _same(verts[-1], v):
                            verts.append(v)
                    while len(verts) > 1 and _same(verts[0], verts[-1]):
                        verts.pop()
                    if len(verts) >= 3:
                        r = _Ring(fid, pi, k, verts)
                        self._label(r)
                        out.append(r)
            self._rings[fid] = out
        return [r.copy() for r in self._rings[fid]]

    def _label(self, ring):
        """What is across each segment of `ring`: a precinct's feature id, EDGE (outside the barangay) or GAP (inside
        it, no precinct)."""
        own = self.engine(ring.fid)
        pts = ring.metres()
        n = len(pts)
        labels = []
        for i in range(n):
            a, b = pts[i], pts[(i + 1) % n]
            L = _dist(a, b)
            if L < 1e-6:
                labels.append(None)
                continue
            mx, my = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
            nx, ny = -(b[1] - a[1]) / L * PROBE_M, (b[0] - a[0]) / L * PROBE_M
            outs = [xy for xy in ((mx + nx, my + ny), (mx - nx, my - ny)) if not _contains(own, *xy)]
            if len(outs) != 1:
                labels.append(None)
                continue
            x, y = outs[0]
            lab = next((fid for fid in self.near((x, y), 0.01) if fid != ring.fid and _contains(self.engine(fid), x, y)),
                       None)
            if lab is None:
                lab = GAP if _contains(self.brgy_eng, x, y) else EDGE
            labels.append(lab)
        if all(x is None for x in labels):
            labels = [EDGE] * n
        for _ in range(2):                                # a segment that could not be told takes the one before it
            for i in range(n):
                if labels[i] is None:
                    labels[i] = labels[i - 1]
        runs = _runs(labels)                              # a short run between two runs of one neighbour (a probe that
        if len(runs) > 2:                                 # fell past a sharp corner) is that neighbour
            for idx, (s, e, lab) in enumerate(runs):
                before, after = runs[idx - 1][2], runs[(idx + 1) % len(runs)][2]
                if before == after != lab and _length([pts[(s + j) % n] for j in range((e - s) % n + 1)]) < SMOOTH_M:
                    for j in range((e - s) % n):
                        labels[(s + j) % n] = before
        ring.labels = labels


def _runs(labels):
    """The runs of one label along a closed line: [(first corner, corner after the last segment, label)]. One label
    all round: [(0, 0, label)]."""
    n = len(labels)
    starts = [i for i in range(n) if labels[i] != labels[i - 1]]
    if not starts:
        return [(0, 0, labels[0])]
    return [(s, starts[(j + 1) % len(starts)], labels[s]) for j, s in enumerate(starts)]


def _sharpest(pts, have):
    """The order in which corners become anchor points (best first): farthest from the middle of the line; then
    farthest from the one anchor point; then farthest from the line through the two. Ties go by coordinates (to the
    millimetre, then exact), so the choice is the same wherever the line starts and whichever way it runs."""
    def tie(i):
        return round(pts[i][0], 3), round(pts[i][1], 3), pts[i][0], pts[i][1]
    if not have:
        cx = math.fsum(p[0] for p in pts) / len(pts)
        cy = math.fsum(p[1] for p in pts) / len(pts)
        return lambda i: (-round(_dist(pts[i], (cx, cy)), 6),) + tie(i)
    if len(have) == 1:
        return lambda i: (-round(_dist(pts[i], have[0]), 6),) + tie(i)
    (x1, y1), (x2, y2) = have[0], have[1]
    L = math.hypot(x2 - x1, y2 - y1) or 1e-9
    return lambda i: (-round(abs((x2 - x1) * (y1 - pts[i][1]) - (x1 - pts[i][0]) * (y2 - y1)) / L, 6),) + tie(i)


# ------------------------------------------------------------------------------------------ points and plans
class Point:
    """A point of the outline: an anchor point or a bend point.

    kind   "anchor" or "bend"
    why    anchor: "meet" (three or more precincts meet), "edge" (on the barangay line), "gap" (where land of no
           precinct starts), "made" (a sharpest corner, so the line keeps at least 3); bend: "suggested" or "added"
    ring   the line of the precinct it is on (index into Outline.rings)
    v      (lx, ly, mx, my)
    meets  the numbers of the precincts a change of this point touches, sorted
    moved  False for an added bend point that was never moved: removing it only takes it away"""

    def __init__(self, kind, why, ring, v, meets=()):
        self.kind, self.why, self.ring, self.v, self.meets = kind, why, ring, v, list(meets)
        self.moved = why != "added"

    @property
    def xy(self):
        return QgsPointXY(self.v[0], self.v[1])

    @property
    def m(self):
        return _m(self.v)

    @property
    def removable(self):
        return self.kind == "bend"

    def __repr__(self):
        return f"Point({self.kind}, {self.why}, {self.m[0]:.1f}, {self.m[1]:.1f})"


class Plan:
    """What a move or a removal would do. ok False: `reason` (the EO's words) and `spot` (layer CRS) say why.

    shapes   {fid: the precinct's new shape, layer CRS, multi}       before   {fid: its shape now}
    numbers  {fid: its number}            touched  the numbers changed, sorted      picked  the picked precinct's fid
    lines    the new lines, layer CRS (the preview)                   target  where the point went (a corner) or None
    changes  [{"no", "gained", "lost", "from": {no: m2}, "to": {no: m2}}] (m²), the picked precinct first
    gained / lost   the picked precinct's land gained / given, layer CRS (the preview's colours)
    points   [(what, name, from no, to no)]: voting centers and sitios that change precinct
    big      the change is asked about first (decision 2 of the plan)
    summary  the change in the EO's words      label   the edit's name
    forget   nothing to write: an added bend point never moved is only taken away (Outline.forget)"""

    def __init__(self, ok=True, reason="", spot=None):
        self.ok, self.reason, self.spot = ok, reason, spot
        self.shapes, self.before, self.numbers, self.lines = {}, {}, {}, []
        self.changes, self.points, self.touched = [], [], []
        self.big = self.forget = False
        self.gained = self.lost = self.picked = self.target = None
        self.summary = self.label = ""

    def __repr__(self):
        return f"Plan(ok={self.ok}, {self.reason or self.summary})"


class _Refusal(Exception):
    def __init__(self, reason, spot=None):
        super().__init__(reason)
        self.reason, self.spot = reason, spot


def outline(ws, prc, previous=None, suggest=True):
    """The points of precinct `prc` (its number, or the feature the EO clicked). `previous`: the outline before a
    change: its points that are still corners stay, and no bend points are suggested. `suggest` False: none either."""
    f = F.find(ws, prc)
    if f is None:
        raise ValueError(f"No precinct {prc} in this workspace")
    return Outline(ws, f, previous, suggest)


class Outline:
    """A precinct's points, and the changes they can make. Read once from the layers: stale() says the map changed."""

    def __init__(self, ws, feat, previous=None, suggest=True, net=None):
        self.ws, self.fid, self.no = ws, feat.id(), _no(feat)
        self.key = P.brgy_key(feat)
        self.brgy = _txt(feat["BRGY"])
        self.net = net if net is not None else _Net(ws, self.key)
        self.rings = self.net.rings_of(self.fid) if self.fid in self.net.feats else []
        self.points = []
        self.after = None            # (corner, kind, why) where the last plan that was ok put its point
        self._inserted = set()       # corners put on a line here (added bend points, made anchor points): not in the layer
        self._pos, self._cache, self._share = {}, {}, {}
        keep = previous._keep() if previous is not None and previous.fid == self.fid else None
        for ri, ring in enumerate(self.rings):
            if keep:
                for v in keep["added"]:
                    n = len(ring.v)
                    if _locate(ring, v, KEEP_M) is not None and len(ring.v) > n:
                        self._inserted.add((v[0], v[1]))
            self._points_of(ri, ring, keep, suggest and keep is None)

    # ---------------------------------------------------------------- finding the points
    def _meets(self, label):
        return sorted({self.no} | ({self.net.no(label)} if _fids(label) else set()))

    def _meeting(self, v):
        """The numbers of the other precincts that reach corner v (within NEAR_M): four precincts can meet at one."""
        g = QgsGeometry.fromPointXY(QgsPointXY(*_m(v)))
        return {_no(self.net.feats[fid]) for fid in self.net.near(_m(v), 2 * NEAR_M)
                if fid != self.fid and self.net.mg[fid].distance(g) <= NEAR_M}

    def _points_of(self, ri, ring, keep, suggest):
        net = self.net
        labels = ring.labels
        if all(lab == EDGE for lab in labels):
            return                                       # all of it on the barangay line: nothing to move
        pts, n = ring.metres(), len(ring.v)
        anchors = {}
        runs = _runs(labels)
        if len(runs) > 1:
            for s, _e, lab in runs:
                pair = {labels[s - 1], lab}
                why = "edge" if EDGE in pair else "gap" if GAP in pair else "meet"
                anchors[s] = (why, sorted({self.no} | self._meeting(ring.v[s])))
        while len(anchors) < 3:                          # at least 3 on every line: its sharpest corners
            have = [pts[i] for i in anchors]
            cands = [i for i in range(n) if i not in anchors and (labels[i] != EDGE or labels[i - 1] != EDGE)
                     and all(_dist(pts[i], h) > 1.0 for h in have)]
            if keep:                                     # after a change: the made anchor points that are still corners
                was = [i for i in cands if keep["points"].get((ring.v[i][0], ring.v[i][1]), ("",))[0] == "anchor"]
                cands = was or cands
            if not cands:
                i = self._insert_middle(ring)
                if i is None:
                    break
                anchors = {(k + 1 if k >= i else k): w for k, w in anchors.items()}
                anchors[i] = ("made", [self.no])
                pts, n = ring.metres(), len(ring.v)
                continue
            anchors[min(cands, key=_sharpest(pts, have))] = ("made", [self.no])
        order = sorted(anchors)
        for i in order:
            why, meets = anchors[i]
            self.points.append(Point("anchor", why, ri, ring.v[i], meets))
        if keep:                                         # after a change: the bend points that are still corners
            for i in range(n):
                if i in anchors or (labels[i] == EDGE and labels[i - 1] == EDGE):
                    continue
                k = keep["points"].get((ring.v[i][0], ring.v[i][1]))
                if k is not None and k[0] == "bend":
                    p = Point("bend", k[1], ri, ring.v[i], self._meets(labels[i]))
                    p.moved = k[2]
                    self.points.append(p)
            return
        if not suggest:
            return
        for j, a in enumerate(order):                    # the clear bends of each side (between two anchor points)
            b = order[(j + 1) % len(order)]
            if labels[a] == EDGE:
                continue
            idx = [(a + t) % n for t in range(((b - a) % n or n) + 1)]
            sp = [pts[i] for i in idx]
            for k in _dp(sp, _bend_tol(sp))[1:-1]:
                self.points.append(Point("bend", "suggested", ri, ring.v[idx[k]], self._meets(labels[idx[k]])))

    def _insert_middle(self, ring):
        """No corner can become an anchor point: a new corner in the middle of the longest segment not on the
        barangay line (ties: by where its middle is)."""
        pts, labels = ring.metres(), ring.labels
        n = len(pts)
        segs = [i for i in range(n) if labels[i] != EDGE]
        if not segs:
            return None

        def key(i):
            a, b = pts[i], pts[(i + 1) % n]
            return round(_dist(a, b), 6), round((a[0] + b[0]) / 2, 3), round((a[1] + b[1]) / 2, 3)
        best = max(segs, key=key)
        a, b = pts[best], pts[(best + 1) % n]
        v = self.net.to_layer((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        ring.v.insert(best + 1, v)
        ring.labels.insert(best + 1, labels[best])
        self._inserted.add((v[0], v[1]))
        self._changed()
        return best + 1

    def _keep(self):
        """What the next outline keeps: {corner (lx, ly): (kind, why, moved)}; and the added bend points never moved
        (not in the layer: put back on their line if it did not change)."""
        pts = {(p.v[0], p.v[1]): (p.kind, p.why, p.moved) for p in self.points}
        if self.after is not None:
            v, kind, why = self.after
            pts[(v[0], v[1])] = (kind, why, True)
        return {"points": pts, "added": [p.v for p in self.points if p.kind == "bend" and not p.moved]}

    def _changed(self):
        self._pos.clear()
        self._cache.clear()

    def _index(self, point):
        pos = self._pos.get(point.ring)
        if pos is None:
            pos = self._pos[point.ring] = {(v[0], v[1]): i for i, v in enumerate(self.rings[point.ring].v)}
        return pos[(point.v[0], point.v[1])]

    def pieces(self):
        """[(ring index, label, corners)]: the outline cut at its points, each piece with what is across it."""
        out = []
        for ri, ring in enumerate(self.rings):
            idx = sorted(self._index(p) for p in self.points if p.ring == ri)
            n = len(ring.v)
            for j, a in enumerate(idx):
                b = idx[(j + 1) % len(idx)]
                out.append((ri, ring.labels[a], [ring.v[(a + t) % n] for t in range(((b - a) % n or n) + 1)]))
        return out

    def stale(self):
        """True when a precinct of the barangay changed since this outline was read."""
        now = {f.id(): f.geometry().asWkb() for f in self.ws.precincts.getFeatures()
               if P.brgy_key(f) == self.key and f.hasGeometry() and not f.geometry().isEmpty()}
        return now != self.net.signature

    # ---------------------------------------------------------------- hints
    def locked(self, point):
        """The locked precincts a change of `point` would touch (the tool shows such a point grey)."""
        return sorted(set(point.meets) & self.net.locked)

    def hint(self, point):
        """What the cursor says over a point."""
        locked = self.locked(point)
        if locked:
            return f"Locked: precinct {_and(locked)} {'is' if len(locked) == 1 else 'are'} locked."
        if point.kind == "bend":
            return "Bend point: drag to move it, right-click to remove it."
        if point.why == "meet":
            return f"Anchor point: {_and(point.meets)} meet here. Drag to move it; it can't be removed."
        if point.why == "edge":
            return "Anchor point on the barangay line: it slides along the line."
        if point.why == "gap":
            return "Anchor point: land of no precinct starts here. Drag to move it; it can't be removed."
        return "Anchor point: keeps this precinct from flattening. You can move it, but not remove it."

    # ---------------------------------------------------------------- adding and forgetting a bend point
    def add_bend(self, xy, within_m=None):
        """A bend point on the side nearest `xy` (layer CRS), not on the barangay line; None if no side is within
        `within_m` metres (any distance when None). The shape does not change: the corner goes on the line. On a
        point already: that point."""
        pm = self.net.fwd.transform(QgsPointXY(xy))
        pm = (pm.x(), pm.y())
        best = None
        for ri, ring in enumerate(self.rings):
            if not any(p.ring == ri for p in self.points):
                continue
            pts = ring.metres()
            n = len(pts)
            for i in range(n):
                if ring.labels[i] == EDGE:
                    continue
                d, _t, q = _seg_project(pm, pts[i], pts[(i + 1) % n])
                if best is None or d < best[0]:
                    best = (d, ri, i, q)
        if best is None or (within_m is not None and best[0] > within_m):
            return None
        _d, ri, i, q = best
        ring = self.rings[ri]
        n = len(ring.v)
        for j in (i, (i + 1) % n):                        # on a corner already: that corner
            if _dist(_m(ring.v[j]), q) <= NEAR_M:
                old = next((p for p in self.points if p.ring == ri and _same(p.v, ring.v[j])), None)
                if old is not None:
                    return old
                p = Point("bend", "added", ri, ring.v[j], self._meets(ring.labels[i]))
                self.points.append(p)
                self._changed()
                return p
        v = self.net.to_layer(*q)
        ring.v.insert(i + 1, v)
        ring.labels.insert(i + 1, ring.labels[i])
        self._inserted.add((v[0], v[1]))
        p = Point("bend", "added", ri, v, self._meets(ring.labels[i]))
        self.points.append(p)
        self._changed()
        return p

    def forget(self, point):
        """Take away an added bend point that was never moved (Plan.forget): the line stays as it is."""
        if point not in self.points or point.kind != "bend":
            return
        key = (point.v[0], point.v[1])
        if key in self._inserted:
            i = self._index(point)
            ring = self.rings[point.ring]
            del ring.v[i]
            del ring.labels[i]
            self._inserted.discard(key)
        self.points.remove(point)
        self._changed()

    # ---------------------------------------------------------------- the lines a change moves
    def _neighbours(self, point):
        """The points before and after `point` along its line."""
        idx = sorted((self._index(p), k) for k, p in enumerate(self.points) if p.ring == point.ring)
        i = self._index(point)
        k = next(j for j, (pi, _k) in enumerate(idx) if pi == i)
        return self.points[idx[k - 1][1]], self.points[idx[(k + 1) % len(idx)][1]]

    def _rings_through(self, v):
        """[(ring copy, index of v in it)]: every line of another precinct of the barangay through v (within NEAR_M;
        v is put on a line that passes within NEAR_M of it)."""
        out = []
        for fid in self.net.near(_m(v), 2 * NEAR_M):
            if fid == self.fid:
                continue
            for ring in self.net.rings_of(fid):
                j = _locate(ring, v)
                if j is not None:
                    out.append((ring, j))
        return out

    def _lines(self, point, removing=False):
        """The lines the change moves, and the precinct lines through the point: ([line], [(ring, index)]). A line:
        {"F": its fixed end (a corner), "old_v"/"old": its old piece from F to the point (corners / metres), "label":
        what is across it from the first precinct that has it, "kind": "edge" (barangay line), "straight" or "rule",
        "sides": the precincts on either side}. Worked out once per point; each call gets fresh dicts."""
        key = (id(point), removing)
        if key not in self._cache:
            self._cache[key] = self._find_lines(point, removing)
        tmpl, rings = self._cache[key]
        return [dict(ln) for ln in tmpl], rings

    def _find_lines(self, point, removing):
        before, after = self._neighbours(point)
        ring = self.rings[point.ring]
        i = self._index(point)
        n = len(ring.v)
        lines = []
        for step, end, seg in ((-1, before, (i - 1) % n), (1, after, i)):
            path = _walk_to(ring, i, step, end.v)
            lab = ring.labels[seg]
            kind = "edge" if lab == EDGE else "straight" if removing else "rule"
            lines.append(_new_line(end.v, path[::-1], lab, kind, {self.fid} | _fids(lab)))
        own = ring.copy()                                 # corners put on the line here stay out of the layer, but
        ends = {(v[0], v[1]) for v in (point.v, before.v, after.v)}   # for those where a line now ends
        for k in range(len(own.v) - 1, -1, -1):
            if (own.v[k][0], own.v[k][1]) in self._inserted and (own.v[k][0], own.v[k][1]) not in ends:
                del own.v[k]
                del own.labels[k]
        rings = [(own, None)]
        for r, j in self._rings_through(point.v):
            rings.append((r, j))
            if point.kind != "anchor":
                continue
            m = len(r.v)                                  # the other lines that meet here: between two neighbours,
            for step, seg in ((-1, (j - 1) % m), (1, j)):  # or a neighbour's barangay line or gap
                lab = r.labels[seg]
                if lab == self.fid:
                    continue                              # a line of the picked precinct: found from its side
                sides = {r.fid} | _fids(lab)
                if any(ln["key"] == _line_key(sides, lab) for ln in lines):
                    continue
                run = _run(r, j, step, lab)
                if lab != EDGE:                           # its fixed end: its first clear bend
                    pts = [_m(v) for v in run]
                    run = run[:_dp(pts, _bend_tol(pts))[1] + 1]
                lines.append(_new_line(run[-1], run[::-1], lab, "edge" if lab == EDGE else "rule", sides))
        return lines, rings

    # ---------------------------------------------------------------- the new pieces
    def _on_road(self, ln):
        key = (ln["F"][0], ln["F"][1], ln["old"][-1], len(ln["old"]))
        if key not in self._share:
            self._share[key] = self.net.roads.share(ln["old"]) >= ON_ROAD_SHARE
        return self._share[key]

    def _paths(self, lines, target, no_roads=False):
        """The new piece of each line, in metres, from its fixed end to `target` (a corner): line["new"] and
        line["how"] ("road", "stretch" or "straight"; the barangay line's pieces are set by _slide)."""
        t = _m(target)
        for ln in lines:
            if ln["kind"] == "edge":
                continue
            F_m, old = _m(ln["F"]), ln["old"]
            if ln["kind"] == "straight":
                ln["new"], ln["how"] = [F_m, t], "straight"
                continue
            on_road = self._on_road(ln)
            road = self.net.roads.path(F_m, t) if on_road and not no_roads else None
            if road is not None:
                ln["new"], ln["how"] = road, "road"
            elif on_road or len(old) <= 2:
                ln["new"], ln["how"] = [F_m, t], "straight"
            else:                                         # stretched: each corner moves by its share of the length
                d = (t[0] - old[-1][0], t[1] - old[-1][1])
                L = _length(old) or 1.0
                acc, out = 0.0, []
                for j, (x, y) in enumerate(old):
                    if j:
                        acc += _dist(old[j - 1], old[j])
                    out.append((x + acc / L * d[0], y + acc / L * d[1]))
                out[0], out[-1] = F_m, t
                ln["new"], ln["how"] = out, "stretch"
        roads = [ln for ln in lines if ln.get("how") == "road"]
        for a in range(len(roads)):                      # up one lane and back down it: straight instead
            for b in range(a + 1, len(roads)):
                common = _polyline(roads[a]["new"]).buffer(0.5, 2).intersection(_polyline(roads[b]["new"]))
                if common.length() > LANE_M:
                    for ln in (roads[a], roads[b]):
                        ln["new"], ln["how"] = [_m(ln["F"]), t], "straight"

    def _slide(self, point, lines, xy_m):
        """An anchor point on the barangay line slides along it: its new place on the line the two barangay-line
        pieces make (from one fixed end through the point to the other), kept SLIDE_END_M from their ends. Those two
        pieces get their new corners (line["new_v"]). Returns the new place, a corner."""
        edges = [ln for ln in lines if ln["kind"] == "edge"]
        if len(edges) != 2:
            raise _Refusal(NO_SLIDE, point.xy)
        a, b = edges
        corners = a["old_v"] + b["old_v"][::-1][1:]      # a's fixed end ... the point ... b's fixed end
        pts = [_m(v) for v in corners]
        total = _length(pts)
        if total < 3 * SLIDE_END_M:
            raise _Refusal(NO_SLIDE, point.xy)
        best, acc = None, 0.0
        for i in range(len(pts) - 1):
            d, tt, _q = _seg_project(xy_m, pts[i], pts[i + 1])
            if best is None or d < best[0]:
                best = (d, acc + tt * _dist(pts[i], pts[i + 1]))
            acc += _dist(pts[i], pts[i + 1])
        pos = min(max(best[1], SLIDE_END_M), total - SLIDE_END_M)
        acc = 0.0
        for j in range(len(pts) - 1):                    # the point at `pos` along the line, on segment j
            L = _dist(pts[j], pts[j + 1])
            if acc + L >= pos or j == len(pts) - 2:
                tt = (pos - acc) / L if L > 0 else 0.0
                q = (pts[j][0] + tt * (pts[j + 1][0] - pts[j][0]), pts[j][1] + tt * (pts[j + 1][1] - pts[j][1]))
                break
            acc += L
        on = next((k for k in range(1, len(corners) - 1) if _dist(pts[k], q) <= NEAR_M), None)
        if on is not None:
            target = corners[on]
            a["new_v"], b["new_v"] = corners[:on + 1], corners[on:][::-1]
        else:
            target = self.net.to_layer(*q)
            a["new_v"], b["new_v"] = corners[:j + 1] + [target], corners[j + 1:][::-1] + [target]
        for ln in (a, b):
            ln["how"], ln["new"] = "edge", [_m(v) for v in ln["new_v"]]
        return target

    # ---------------------------------------------------------------- the plans
    def snap(self, xy, within_m):
        """Where a point dropped at `xy` (layer CRS) goes: the nearest precinct corner or road crossing within
        `within_m` metres (the tool passes a few pixels), as a QgsPointXY in the layer's CRS; None when there is none."""
        pm = self._metres_of(xy)
        best = None
        v = self.net.corner_near(pm, within_m)
        if v is not None:
            best = (_dist(_m(v), pm), QgsPointXY(v[0], v[1]))
        roads = self.net.roads
        if roads.lines:
            box = QgsRectangle(pm[0] - within_m, pm[1] - within_m, pm[0] + within_m, pm[1] + within_m)
            near = [roads.lines[i] for i in roads.index.intersects(box)]
            for i in range(len(near)):
                for j in range(i + 1, len(near)):
                    meet = near[i].intersection(near[j])
                    for g in ([] if meet.isEmpty() else meet.asGeometryCollection()):
                        if g.type() != Qgis.GeometryType.Point:
                            continue
                        q = g.asPoint()
                        d = _dist((q.x(), q.y()), pm)
                        if d <= within_m and (best is None or d < best[0]):
                            v = self.net.to_layer(q.x(), q.y())
                            best = (d, QgsPointXY(v[0], v[1]))
        return best and best[1]

    def preview(self, point, xy):
        """The new lines only (layer CRS polylines): fast, for following the mouse. [] if the point can't go there."""
        try:
            lines, _rings = self._lines(point)
            xy_m = self._metres_of(xy)
            target = self._target(point, lines, xy_m)
            self._paths(lines, target)
        except _Refusal:
            return []
        return [QgsGeometry.fromPolylineXY([self.net.back.transform(QgsPointXY(x, y)) for x, y in ln["new"]])
                for ln in lines]

    def _target(self, point, lines, xy_m):
        """Where `point` lands when dropped at `xy_m`: slid along the barangay line, onto a corner within NEAR_M, or
        on the grid at the spot."""
        if point.why == "edge":
            return self._slide(point, lines, xy_m)
        return self.net.corner_near(xy_m) or self.net.to_layer(*xy_m)

    def _metres_of(self, xy):
        p = self.net.fwd.transform(QgsPointXY(xy))
        return (p.x(), p.y())

    def plan_move(self, point, xy):
        """Everything moving `point` to `xy` (layer CRS) would do, changing nothing."""
        try:
            if self.stale():
                raise _Refusal(STALE)
            xy_m = self._metres_of(xy)
            if point.why != "edge" and not _contains(self.net.brgy_eng, *xy_m):
                raise _Refusal(DROP_INSIDE, QgsPointXY(xy))
            lines, rings = self._lines(point)
            target = self._target(point, lines, xy_m)
            if _dist(_m(target), point.m) < NEAR_M:
                raise _Refusal(NOT_MOVED, point.xy)
            self._paths(lines, target)
            plan = self._build(point, lines, rings, target)
            if not plan.ok and any(ln.get("how") == "road" for ln in lines):
                self._paths(lines, target, no_roads=True)   # a road path that does not fit: straight instead
                plan = self._build(point, lines, rings, target)
        except _Refusal as r:
            return Plan(False, r.reason, r.spot)
        if plan.ok:
            self.after = (target, point.kind, point.why)
        return plan

    def plan_remove(self, point):
        """Everything removing bend point `point` would do, changing nothing: the line runs straight between the
        points on either side of it. An added bend point that was never moved only goes away (Plan.forget)."""
        if point.kind != "bend":
            return Plan(False, NO_REMOVE, point.xy)
        if not point.moved:
            plan = Plan()
            plan.forget, plan.picked = True, self.fid
            plan.summary = "The bend point is taken away; the line does not change."
            return plan
        try:
            if self.stale():
                raise _Refusal(STALE)
            lines, rings = self._lines(point, removing=True)
            return self._build(point, lines, rings, None)
        except _Refusal as r:
            return Plan(False, r.reason, r.spot)

    # ---------------------------------------------------------------- the new shapes and their checks
    def _build(self, point, lines, rings, target):
        net = self.net
        removing = target is None
        touched = set().union(*(ln["sides"] for ln in lines))
        hit = sorted({_no(net.feats[f]) for f in touched} & net.locked)
        if hit:
            return Plan(False, locks.message(hit), point.xy)
        new_v = {}
        if not removing:
            for ln in lines:
                if ln["how"] == "stretch" and not _polyline(ln["new"]).isSimple():
                    return Plan(False, FOLD, point.xy)
                if ln["how"] == "edge":
                    new_v[id(ln)] = ln["new_v"]
                else:
                    new_v[id(ln)] = [ln["F"]] + [net.to_layer(x, y) for x, y in ln["new"][1:-1]] + [target]
        news = ([[_m(lines[0]["F"]), _m(lines[1]["F"])]] if removing else
                [ln["new"] for ln in lines if ln["how"] != "edge"])
        for pts in news:                                  # a new line may not leave the barangay (said so, rather than
            out = _polyline(pts).difference(net.brgy_m)   # as the neighbour whose barangay line it would cross)
            if out.length() > 1.0:
                return Plan(False, OUTSIDE, self._back_centroid(out))
        spliced = defaultdict(dict)                       # fid -> {(part, k): (new, new stretch, rest, old corners)}
        for ring, _i in rings:
            if ring.fid not in touched:
                continue
            res = _splice(ring, point.v, lines, new_v, removing)
            if res is None:
                return Plan(False, self._unclean(ring.fid, lines), point.xy)
            spliced[ring.fid][(ring.part, ring.k)] = res + (ring.v,)
        if touched - set(spliced):
            return Plan(False, self._unclean(next(iter(touched - set(spliced))), lines), point.xy)
        plan = Plan()
        plan.picked, plan.target = self.fid, target
        troubles = []
        for fid in sorted(touched):
            parts = defaultdict(list)
            for r in net.rings_of(fid):
                if (r.part, r.k) in spliced[fid]:
                    v, stretch, rest, old = spliced[fid][(r.part, r.k)]
                    trouble = _ring_trouble(v, stretch, rest, old)
                    if trouble:
                        troubles.append((fid, trouble, v))
                else:
                    v = r.v
                parts[r.part].append((r.k, v))
            polys = [[[QgsPointXY(x[0], x[1]) for x in v + v[:1]] for _k, v in sorted(ps, key=lambda t: t[0])]
                     for _p, ps in sorted(parts.items())]
            plan.shapes[fid] = QgsGeometry.fromMultiPolygonXY(polys)
            plan.before[fid] = QgsGeometry(net.feats[fid].geometry())
            plan.numbers[fid] = _no(net.feats[fid])
        if troubles:                                     # the clearest first: a neighbour swallowed, then the picked
            fid, kind, v = (next((t for t in troubles if t[1] == "gone" and t[0] != self.fid), None) or   # precinct
                            next((t for t in troubles if t[0] == self.fid), None) or troubles[0])
            return Plan(False, self._trouble(kind, fid), self._spot(v))
        plan.touched = sorted(plan.numbers.values())
        refused = self._check(plan, touched)
        if refused:
            return Plan(False, *refused)
        self._describe(plan, lines, new_v, removing)
        return plan

    def _unclean(self, fid, lines):
        other = (sorted({self.net.no(ln["label"]) for ln in lines if _fids(ln["label"])} - {self.no}) if
                 fid == self.fid else [_no(self.net.feats[fid])])
        return (f"The line between {self.no} and {_and(other) if other else 'its neighbour'} is not shared cleanly "
                "(an old gap or overlap). Fix it first with Move boundary (small fixes).")

    def _trouble(self, kind, fid):
        no = _no(self.net.feats[fid])
        mine = fid == self.fid
        if kind == "gone":
            return f"This would take all of {no}'s land. Move the point a shorter way."
        if kind == "split":
            return f"This would split {no} into pieces. " + SHORTER if mine else \
                f"This would cut precinct {no} in two. " + SHORTER
        if kind == "hole":
            return f"This would close off a hole inside {no}. " + SHORTER
        return f"This line would cross another part of {no}'s boundary. " + SHORTER if mine else \
            f"This line would cross precinct {no}'s boundary. " + SHORTER

    @staticmethod
    def _spot(ring_v):
        poly = QgsGeometry.fromPolygonXY([[QgsPointXY(x[0], x[1]) for x in ring_v + ring_v[:1]]])
        for err in poly.validateGeometry(Qgis.GeometryValidationEngine.Geos):
            if err.hasWhere():
                return err.where()
        return QgsPointXY(ring_v[0][0], ring_v[0][1])

    def _metres(self, g):
        g = QgsGeometry(g)
        g.transform(self.net.fwd)
        return g

    def _back_centroid(self, g_m):
        if g_m is None or g_m.isEmpty():
            return None
        c = g_m.pointOnSurface()
        return None if c.isEmpty() else self.net.back.transform(c.asPoint())

    def _check(self, plan, touched):
        """None, or (reason, spot) for the first check the new shapes fail."""
        net = self.net
        new_m = {fid: self._metres(g) for fid, g in plan.shapes.items()}
        old_m = {fid: net.mg[fid] for fid in touched}
        for fid in sorted(new_m):
            no = _no(net.feats[fid])
            # a shape flawed before may stay so (its new lines were checked one by one in _ring_trouble); a sound
            # shape may not become flawed. The checks below compare repaired copies (_sound)
            if not new_m[fid].isGeosValid() and old_m[fid].isGeosValid():
                errs = new_m[fid].validateGeometry(Qgis.GeometryValidationEngine.Geos)
                spot = next((e.where() for e in errs if e.hasWhere()), None)
                return self._trouble("cross", fid), (net.back.transform(spot) if spot is not None else None)
            g, old = new_m[fid], old_m[fid] = _sound(new_m[fid]), _sound(old_m[fid])
            parts = len([p for p in g.asGeometryCollection() if p.area() > AREA_EPS])
            was = len([p for p in old.asGeometryCollection() if p.area() > AREA_EPS])
            if parts > was:
                return self._trouble("split", fid), self._back_centroid(g)
            area, before = g.area(), old.area()
            if area < before:
                if area < AREA_EPS:
                    return self._trouble("gone", fid), self._back_centroid(old)
                if area < SLIVER_M2:
                    return (f"This would leave {no} as a sliver (smaller than {SLIVER_M2:.0f} m²). Move the point a "
                            "shorter way."), self._back_centroid(g)
                if g.buffer(-THIN_M / 2, 4).isEmpty():
                    return (f"This would leave {no} as a sliver (thinner than {THIN_M:.0f} m). Move the point a "
                            "shorter way."), self._back_centroid(g)
        fids = sorted(touched)
        for a in range(len(fids)):                       # no two precincts may overlap more than before
            for b in range(a + 1, len(fids)):
                x, y = fids[a], fids[b]
                now = new_m[x].intersection(new_m[y])
                if now.area() > old_m[x].intersection(old_m[y]).area() + AREA_EPS:
                    return (f"This would make {_no(net.feats[x])} and {_no(net.feats[y])} overlap. " + SHORTER,
                            self._back_centroid(now))
        u_old = QgsGeometry.unaryUnion(list(old_m.values()))
        u_new = QgsGeometry.unaryUnion(list(new_m.values()))
        left = u_old.difference(u_new)
        if left.area() > AREA_EPS:
            return GAP_LEFT, self._back_centroid(left)
        grown = u_new.difference(u_old)
        if grown.area() > AREA_EPS:
            for fid in net.index.intersects(grown.boundingBox()):
                if fid in touched or fid not in net.mg:
                    continue
                into = grown.intersection(net.mg[fid])
                if into.area() > AREA_EPS:
                    return (f"This would cross into precinct {_no(net.feats[fid])}. " + SHORTER,
                            self._back_centroid(into))
            out = grown.difference(net.brgy_m)
            if out.area() > AREA_EPS:
                return OUTSIDE, self._back_centroid(out)
        return None

    def _describe(self, plan, lines, new_v, removing):
        """The plan in the EO's words, and what the preview colours: land gained and given, points that change."""
        net = self.net
        new_m = {fid: self._metres(g) for fid, g in plan.shapes.items()}
        old_m = {fid: net.mg[fid] for fid in plan.shapes}
        order = [self.fid] + sorted(fid for fid in plan.shapes if fid != self.fid)
        for fid in order:
            gained = new_m[fid].difference(old_m[fid])
            lost = old_m[fid].difference(new_m[fid])
            frm = {plan.numbers[o]: round(gained.intersection(old_m[o]).area()) for o in order if o != fid}
            to = {plan.numbers[o]: round(lost.intersection(new_m[o]).area()) for o in order if o != fid}
            ch = {"no": plan.numbers[fid], "gained": round(gained.area()), "lost": round(lost.area()),
                  "from": {k: v for k, v in frm.items() if v >= AREA_EPS},
                  "to": {k: v for k, v in to.items() if v >= AREA_EPS}}
            plan.changes.append(ch)
            if max(ch["gained"], ch["lost"]) > BIG_SHARE * max(old_m[fid].area(), 1.0):
                plan.big = True
            if fid == self.fid:
                plan.gained, plan.lost = QgsGeometry(gained), QgsGeometry(lost)
                plan.gained.transform(net.back)
                plan.lost.transform(net.back)
        if removing:
            ends = [lines[0]["F"], lines[1]["F"]]
            plan.lines = [QgsGeometry.fromPolylineXY([QgsPointXY(v[0], v[1]) for v in ends])]
        else:
            plan.lines = [QgsGeometry.fromPolylineXY([QgsPointXY(v[0], v[1]) for v in new_v[id(ln)]])
                          for ln in lines if len(new_v[id(ln)]) >= 2]
        plan.points = self._points_moving(plan, old_m, new_m)
        if plan.points:
            plan.big = True
        me = plan.changes[0]
        bits = []
        for key, word, way in (("gained", "gains", "from"), ("lost", "gives", "to")):
            if me[key] < AREA_EPS:
                continue
            src = me[way]
            if len(src) > 1:
                parts = ", ".join(f"{_ha(v)} {way} {k}" for k, v in sorted(src.items(), key=lambda t: (-t[1], t[0])))
                bits.append(f"it {word} {_ha(me[key])} ({parts})")
            else:
                bits.append(f"it {word} {_ha(me[key])}" + (f" {way} {next(iter(src))}" if src else ""))
        text = f"Adjusted {self.no}: " + (" and ".join(bits) if bits else "no land changes hands") + "."
        between = [f"{c['no']} gains {_ha(v)} from {k}" for c in plan.changes[1:]
                   for k, v in sorted(c["from"].items()) if k != self.no]
        if between:
            text += " " + "; ".join(between) + "."
        for what, name, a, b in plan.points:
            text += f" The {what} {name} moves from {a} to {b}."
        plan.summary = text
        plan.label = f"adjust boundary of {self.no}"

    def _points_moving(self, plan, old_m, new_m):
        """Voting centers and sitios whose precinct changes: [(what, name, from, to)]."""
        out = []
        changed = QgsGeometry.unaryUnion([new_m[f].symDifference(old_m[f]) for f in new_m])
        if changed.isEmpty():
            return out
        project = QgsProject.instance()
        for role, what, field in POINT_ROLES:
            lyr = self.ws.layers.get(role)
            if lyr is None:
                continue
            to_m = QgsCoordinateTransform(lyr.crs(), self.ws.measure_crs, project)
            box = QgsCoordinateTransform(self.ws.measure_crs, lyr.crs(), project).transformBoundingBox(
                changed.boundingBox())
            for f in lyr.getFeatures(box):
                if not f.hasGeometry():
                    continue
                g = QgsGeometry(f.geometry())
                g.transform(to_m)
                if not changed.intersects(g):
                    continue
                a = next((plan.numbers[fid] for fid, s in old_m.items() if s.contains(g)), None)
                b = next((plan.numbers[fid] for fid, s in new_m.items() if s.contains(g)), None)
                if a != b and a is not None and b is not None:
                    name = _txt(f[field]) if field in f.fields().names() else ""
                    out.append((what, name or f"#{f.id()}", a, b))
        return out


POINT_ROLES = (("voting_centers", "voting center", "VC_NAME"), ("places", "sitio", "NAME"))


def points_in(ws, pieces, crs):
    """Voting centers and sitios inside land that changes precinct: `pieces` [(shape in `crs`, from no, to no)] (the
    street blocks that move). Returns [(what, name, from, to)]."""
    out = []
    if not pieces:
        return out
    project = QgsProject.instance()
    box = QgsGeometry.unaryUnion([g for g, _a, _b in pieces]).boundingBox()
    for role, what, field in POINT_ROLES:
        lyr = ws.layers.get(role)
        if lyr is None:
            continue
        to_crs = QgsCoordinateTransform(lyr.crs(), crs, project)
        for f in lyr.getFeatures(QgsCoordinateTransform(crs, lyr.crs(), project).transformBoundingBox(box)):
            if not f.hasGeometry():
                continue
            g = QgsGeometry(f.geometry())
            g.transform(to_crs)
            hit = next(((a, b) for piece, a, b in pieces if piece.contains(g)), None)
            if hit is not None:
                name = _txt(f[field]) if field in f.fields().names() else ""
                out.append((what, name or f"#{f.id()}", hit[0], hit[1]))
    return out


# ------------------------------------------------------------------------------------------ lines and ring surgery
def _line_key(sides, label):
    return frozenset(sides), (label if label in (EDGE, GAP) else None)


def _new_line(F_v, old_v, label, kind, sides):
    return {"F": F_v, "old_v": old_v, "old": [_m(v) for v in old_v], "label": label, "kind": kind,
            "sides": frozenset(sides), "key": _line_key(sides, label)}


def _across(ln, fid):
    """What is across line `ln` seen from precinct `fid`'s side."""
    other = ln["sides"] - {fid}
    return next(iter(other)) if other else ln["label"]


def _walk_to(ring, i, step, end_v):
    """The corners of `ring` from corner i, stepping `step`, to the corner end_v (both included)."""
    out, j, n = [ring.v[i]], i, len(ring.v)
    for _ in range(n):
        j = (j + step) % n
        out.append(ring.v[j])
        if _same(ring.v[j], end_v):
            return out
    raise _Refusal(STALE)


def _run(ring, j, step, label):
    """The corners of `ring` from corner j, stepping `step`, while what is across stays `label`."""
    m = len(ring.v)
    run, k = [ring.v[j]], j
    for _ in range(m):
        k = (k + step) % m
        run.append(ring.v[k])
        nxt = k if step == 1 else (k - 1) % m
        if ring.labels[nxt] != label or k == j:
            break
    return run


def _locate(ring, v, tol=NEAR_M):
    """The index of corner v on `ring`: a corner within `tol`, else v put on the nearest segment within `tol`; None
    when the ring does not pass that close."""
    p = _m(v)
    best = None
    for i, w in enumerate(ring.v):
        d = _dist(_m(w), p)
        if d <= tol and (best is None or d < best[0]):
            best = (d, i)
    if best is not None:
        return best[1]
    n = len(ring.v)
    for i in range(n):
        d, _t, _q = _seg_project(p, _m(ring.v[i]), _m(ring.v[(i + 1) % n]))
        if d <= tol and (best is None or d < best[0]):
            best = (d, i)
    if best is None:
        return None
    i = best[1]
    ring.v.insert(i + 1, v)
    if ring.labels is not None:
        ring.labels.insert(i + 1, ring.labels[i])
    return i + 1


def _splice(ring, point_v, lines, new_v, removing):
    """`ring`'s corners with its stretch through the point, between the fixed ends of the two lines it meets there,
    replaced by those lines' new pieces (removing: straight from one fixed end to the other). Each way from the point,
    the line looked for is the one across the first segment that way. Returns (new corners, the new stretch from one
    fixed end to the other, the rest of the line from there back), or None when the ring does not reach two fixed
    ends (a line not shared cleanly)."""
    r = ring.copy()
    mine = [ln for ln in lines if r.fid in ln["sides"]]
    if len(mine) < 2:
        return None
    for ln in mine:
        _locate(r, ln["F"])                               # a fixed end on a segment of this ring becomes a corner
    h = _locate(r, point_v)
    if h is None:
        return None
    n = len(r.v)
    longest = max(_length(ln["old"]) for ln in mine)

    def walk(step, skip):
        across = r.labels[(h - 1) % n] if step < 0 else r.labels[h]
        pool = [ln for ln in mine if ln is not skip]
        # the line across the first segment, allowed a longer way (an old spike or wiggle on this side); else any
        for cands, budget in (([ln for ln in pool if _across(ln, r.fid) == across], 3 * longest + 50.0),
                              (pool, 1.5 * longest + 5.0)):
            if not cands:
                continue
            j, acc = h, 0.0
            for _ in range(n - 1):
                k = (j + step) % n
                acc += _dist(_m(r.v[j]), _m(r.v[k]))
                j = k
                hit = next((ln for ln in cands if _dist(_m(r.v[j]), _m(ln["F"])) <= NEAR_M), None)
                if hit is not None:
                    return j, hit
                if acc > budget:
                    break
        return None, None

    a, la = walk(-1, None)
    if la is None:
        return None
    b, lb = walk(1, la)
    if lb is None or a == b or (h - a) % n + (b - h) % n >= n:
        return None
    mid = [] if removing else new_v[id(la)][1:] + new_v[id(lb)][::-1][1:-1]
    rot = r.v[a:] + r.v[:a]
    bb = (b - a) % n
    stretch, rest = _dedup([rot[0]] + mid + [rot[bb]]), rot[bb:] + rot[:1]
    out = _dedup([rot[0]] + mid + rot[bb:])
    while len(out) > 1 and _same(out[0], out[-1]):
        out.pop()
    return out, stretch, rest


def _dedup(corners):
    out = []
    for v in corners:
        if not out or not _same(out[-1], v):
            out.append(v)
    return out


def _ring_trouble(v_new, stretch, rest, v_old):
    """None, or what is wrong with a new line of a precinct: "gone" (no land left, or turned inside out), "split" (it
    crosses itself into pieces), "hole" (it touches itself round a hole), "cross" (it crosses itself). Only the new
    stretch is tested against the rest of the line: an old flaw elsewhere on the line (a spike from before) is left
    alone, neither held against the change nor mended."""
    if len({(v[0], v[1]) for v in v_new}) < 3:
        return "gone"
    s_pts = [_m(v) for v in stretch]
    s_line = _polyline(s_pts)
    bad = len(s_pts) > 2 and not s_line.isSimple()
    if not bad:
        ends = (s_pts[0], s_pts[-1])
        meet = s_line.intersection(_polyline([_m(v) for v in rest]))
        for g in ([] if meet.isEmpty() else meet.asGeometryCollection()):
            if g.type() == Qgis.GeometryType.Line:
                bad = g.length() > 1e-6
            elif g.type() == Qgis.GeometryType.Point:
                q = g.asPoint()
                bad = min(_dist((q.x(), q.y()), e) for e in ends) > 1e-3
            if bad:
                break
    pts = [_m(v) for v in v_new]
    if bad:
        old = [_m(v) for v in v_old]
        if not _polyline(old + old[:1]).isSimple():
            return "cross"
        fixed = QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in pts + pts[:1]]]).makeValid()
        polys = [g for g in fixed.asGeometryCollection() if g.type() == Qgis.GeometryType.Polygon and
                 g.area() > AREA_EPS]
        if len(polys) > 1:
            return "split"
        if any(len(g.asPolygon()) > 1 for g in polys if not g.isMultipart()):
            return "hole"
        return "cross"
    a_new, a_old = _signed_area(pts), _signed_area([_m(v) for v in v_old])
    if abs(a_new) < AREA_EPS or (a_new > 0) != (a_old > 0):
        return "gone"
    return None


def _sound(g):
    """`g` (metres) if valid; else its repair, polygons only, so areas can be compared with an old flaw in it."""
    if g.isGeosValid():
        return g
    fixed = g.makeValid()
    polys = [p for p in fixed.asGeometryCollection() if p.type() == Qgis.GeometryType.Polygon]
    return QgsGeometry.collectGeometry(polys) if polys else fixed
