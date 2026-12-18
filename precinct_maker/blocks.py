"""Street blocks: precincts built from blocks (improvement plan item #8, phase 2: the unit-assignment model).

In a barangay switched to street blocks, the land is cut once into blocks along its roads, its rivers and the barangay
line. Each block belongs to one precinct (its PRC_NO), and a precinct is simply its blocks joined together, so moving
land means moving blocks: gaps and overlaps cannot happen. It is optional per barangay. A workspace without the
`blocks` table (every workspace made before phase 2) behaves exactly as before.

  layer(ws) -> the blocks layer, or None          ensure_layer(ws) -> it, made on demand (table `blocks` in the file)
  uses_blocks(ws, brgy) -> bool                   brgy: name, key (PSGC code, else name), or a barangay/precinct
  cut(ws, brgy, waterways=None) -> [QgsGeometry]  the blocks: barangay line + roads (+ waterways), polygonized; slivers
                                                  merged into their longest-boundary neighbour. Nothing is written
  adopt(ws, brgy, geoms) -> ([{g, prc, src}], report)   each block takes the precinct holding most of it; a block that
                                                  a precinct boundary splits into real parts is cut along it first
  preview(ws, brgy) -> {...}                      what make() would do: blocks, and each precinct's area before/after
  make(ws, brgy, houses=None) -> {...}            cut + adopt + write the blocks + rebuild the precincts
  rebuild(ws, brgy, only=None) -> {prc: parts}    precinct shape = its blocks joined (coverage union, else unaryUnion),
                                                  written in ONE edit command of the precinct layer; the caller saves
  move_blocks(ws, block_ids, target) -> {...}     blocks (BLOCK_ID, in the target's barangay) go to precinct `target`
  give_area(ws, area, target) -> {...}            the blocks whose middle lies inside `area` go to `target`
  renumber(ws, brgy, mapping)                     the blocks follow precinct number changes (merge, renumber)
  follow(ws, brgy) -> n                           the blocks follow precinct shapes changed by hand (a split)
  split_blocks(ws, line, brgy=None) -> [ids]      cut the blocks a line crosses (each side keeps the precinct)
  stop_using(ws, brgy) -> n                       delete the barangay's blocks; the precincts keep their shapes
  BlockIndex(ws, brgy=None)                       spatial index for dragging a boundary (#7): .at(point), .near(geom)
  rows(ws, brgy) / restore(ws, brgy, rows)        the barangay's blocks as plain data, for Undo (snapshots.py)

The blocks layer is saved at once by every function here; the precinct layer is changed through its edit buffer, and
quick.run() saves it (one Undo step: snapshots.take saves the barangay's blocks with its precincts). Shapes are worked
on in the layer's CRS (EPSG:4326), so block edges match the barangay line exactly; areas and lengths are measured in
the workspace's metric CRS.
"""
import contextlib
import json
import sys
from collections import Counter

from osgeo import gdal, ogr, osr
from qgis.core import (Qgis, QgsCoordinateTransform, QgsFeature, QgsFeatureRequest, QgsFillSymbol, QgsGeometry,
                       QgsGeometryParameters, QgsMessageLog, QgsPointXY, QgsProject, QgsSingleSymbolRenderer,
                       QgsSpatialIndex, QgsVectorLayer, QgsWkbTypes)
from qgis.PyQt.QtCore import QByteArray

from . import finetune as F
from . import precincts as P
from .compat import log_text, roll_back

ROLE = TABLE = "blocks"
TITLE = "Street blocks"
FIELDS = (("BLOCK_ID", "int", 10), ("BRGY", "text", 50), ("BRGY_CODE", "text", 20), ("PRC_NO", "text", 10),
          ("HOUSES", "int", 10), ("SOURCE", "text", 10))
ALIASES = {"BLOCK_ID": "Block", "BRGY": "Barangay", "BRGY_CODE": "Barangay PSGC", "PRC_NO": "Precinct No.",
           "HOUSES": "Houses", "SOURCE": "Made from"}
SOURCES = ("roads", "split", "hand")      # cut along the roads / cut along a precinct boundary or a line / by hand
SLIVER_M2 = 150.0     # a block smaller than this joins the neighbour it shares the longest boundary with
THIN_M = 4.0          # ... and so does a strip thinner than this (a road drawn just beside the barangay line)
SHATTER_SHARE = 0.20  # adopting: a block is cut along a precinct boundary when each side holds over 20 % of it ...
KEEP_SHARE = 0.01     # ... or when a side holds over 1 % of its own precinct (big rural blocks, few roads)
PIECE_M2 = 1.0        # following a hand split: parts smaller than this are drawing noise
ROW_M = 80.0          # block numbers run in rows of this height, north to south, then west to east
GRID = 1e-9          # every block corner the add-on makes sits on this grid (layer units): the 9 decimals of the undo
                      # signature (snapshots.py). Undo puts back each block's exact shape (WKB), on the grid or not
WATER_WORDS = ("waterway", "river", "creek", "stream", "canal", "ilog", "sapa")
EDIT = "COMELEC Cagayan QGIS: "
LOG_TAG = "COMELEC Cagayan QGIS"

def _txt(v):
    # as finetune._txt; not an alias of it: finetune -> locks -> snapshots -> blocks imports this module while finetune
    # is still loading (phase 1's locks), so F's names are read only inside functions
    return "" if v is None or str(v) == "NULL" else str(v).strip()


_QUIET = []           # inside snapshots.undo: restored precincts must not cut the blocks (they are put back too)
_OURS = {}            # precinct layer id -> {fid: wkb}: shapes rebuild() wrote, told apart from the EO's hand edits
_HOOKS = {}           # precinct layer id -> (before, after): the blocks follow hand splits once they are saved


# ------------------------------------------------------------------------------------------ small helpers
def _no(v):
    return _txt(v).upper()


def _tr(ws):
    return QgsCoordinateTransform(ws.precincts.crs(), ws.measure_crs, QgsProject.instance())


def _m(g, tr):
    g = QgsGeometry(g)
    g.transform(tr)
    return g


def _polys(g):
    return F._polygons(g)


def _union(geoms):
    geoms = [g for g in geoms if g is not None and not g.isEmpty()]
    if not geoms:
        return QgsGeometry()
    if len(geoms) == 1:
        return QgsGeometry(geoms[0])
    return _polys(QgsGeometry.unaryUnion(geoms).makeValid())


def _dissolve(geoms):
    """The blocks of one precinct joined: GEOS coverage union (QGIS 3.36+; exact and fast on blocks that share their
    edges), else unaryUnion. A coverage union that comes out invalid (blocks not noded alike) is not used."""
    geoms = [g for g in geoms if g is not None and not g.isEmpty()]
    if not geoms:
        return QgsGeometry()
    out = None
    if len(geoms) > 1:
        coll = QgsGeometry.collectGeometry(geoms)
        if hasattr(coll, "unionCoverage"):
            try:
                u = coll.unionCoverage()
                if u is not None and not u.isNull() and not u.isEmpty() and u.isGeosValid() and \
                        abs(u.area() - coll.area()) <= 1e-9 * max(coll.area(), 1e-12) + 1e-14:
                    out = u
            except Exception:  # noqa: BLE001 - an older GEOS: the plain union below
                out = None
    if out is None:
        out = _union(geoms)
    out = _polys(out)
    out.convertToMultiType()
    return out


def _boundary(g):
    return QgsGeometry(g.constGet().boundary())


def _line_length(g):
    if g is None or g.isEmpty():
        return 0.0
    if g.type() == QgsWkbTypes.GeometryType.LineGeometry:
        return g.length()
    return sum(p.length() for p in g.asGeometryCollection() if p.type() == QgsWkbTypes.GeometryType.LineGeometry)


def _shared(a, b):
    """Length of the boundary two metric shapes share (0 when they only touch at a point, or not at all)."""
    if not a.boundingBox().intersects(b.boundingBox()):
        return 0.0
    return _line_length(a.intersection(b))


def _parts(g):
    if g is None or g.isEmpty():
        return []
    return [p for p in g.asGeometryCollection() if p.type() == QgsWkbTypes.GeometryType.PolygonGeometry
            and not p.isEmpty()] if g.isMultipart() else [g]


def _log(text, level=None):
    QgsMessageLog.logMessage(log_text(text), LOG_TAG, level if level is not None else Qgis.MessageLevel.Warning)


@contextlib.contextmanager
def quiet():
    """While snapshots.undo saves the restored precincts: the blocks do not follow them (they are put back too)."""
    _QUIET.append(1)
    try:
        yield
    finally:
        _QUIET.pop()


# ------------------------------------------------------------------------------------------ the layer
def layer(ws):
    """The street blocks layer of the workspace, or None (a workspace that never used blocks)."""
    lyr = ws.layers.get(ROLE) if ws is not None else None
    try:
        return lyr if lyr is not None and lyr.isValid() else None
    except RuntimeError:   # removed from the project
        return None


def has_table(gpkg):
    ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR | gdal.OF_READONLY) if gpkg else None
    try:
        return ds is not None and ds.GetLayerByName(TABLE) is not None
    finally:
        ds = None


def _create_table(gpkg, crs):
    epsg = crs.postgisSrid() or 4326
    ds = ogr.Open(gpkg, 1)
    try:
        if ds.GetLayerByName(TABLE) is not None:
            return
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(int(epsg))
        lyr = ds.CreateLayer(TABLE, srs, ogr.wkbMultiPolygon, options=["FID=fid", "GEOMETRY_NAME=geom"])
        for name, kind, width in FIELDS:
            fd = ogr.FieldDefn(name, ogr.OFTInteger if kind == "int" else ogr.OFTString)
            fd.SetWidth(width)
            lyr.CreateField(fd)
    finally:
        ds = None


def style(lyr):
    """Thin grey lines inside the precincts; no fill, no labels (the precinct numbers stay readable)."""
    sym = QgsFillSymbol.createSimple({"style": "no", "outline_color": "95,95,95,190", "outline_width": "0.2",
                                      "outline_style": "solid"})
    lyr.setRenderer(QgsSingleSymbolRenderer(sym))
    lyr.setLabelsEnabled(False)
    lyr.triggerRepaint()


def open_layer(gpkg):
    """The blocks table of `gpkg` as a map layer, with its role, field names and style (None when there is none)."""
    from .compat import set_split_policy
    from .workspace import ROLE_KEY
    lyr = QgsVectorLayer(f"{gpkg}|layername={TABLE}", TITLE, "ogr")
    if not lyr.isValid():
        return None
    lyr.setCustomProperty(ROLE_KEY, ROLE)
    for name, alias in ALIASES.items():
        i = lyr.fields().indexOf(name)
        if i >= 0:
            lyr.setFieldAlias(i, alias)
    for name in ("PRC_NO", "BRGY", "BRGY_CODE"):   # a block split by hand keeps its precinct and barangay
        set_split_policy(lyr, name, "Duplicate")
    style(lyr)
    return lyr


def add_to_project(ws, lyr, project=None):
    """Put the blocks map just above the precincts, in the workspace's group (drawn over the precinct colours)."""
    project = project or QgsProject.instance()
    project.addMapLayer(lyr, False)
    root = project.layerTreeRoot()
    node = root.findLayer(ws.precincts.id())
    parent = node.parent() if node is not None else None
    if parent is None:
        root.insertLayer(0, lyr)
    else:
        parent.insertLayer(parent.children().index(node), lyr)
    ws.layers[ROLE] = lyr


def load(ws, project=None):
    """Opening a workspace: its street blocks map, when the file has one. Returns the layer or None."""
    if layer(ws) is not None or not has_table(ws.gpkg):
        return layer(ws)
    lyr = open_layer(ws.gpkg)
    if lyr is not None:
        add_to_project(ws, lyr, project)
        activate(ws)
    return lyr


def ensure_layer(ws, project=None):
    """The blocks layer, made on demand: the table in the workspace file, the map in the project."""
    lyr = layer(ws)
    if lyr is not None:
        return lyr
    if not has_table(ws.gpkg):
        _create_table(ws.gpkg, ws.crs)
    lyr = load(ws, project)
    if lyr is None:
        raise RuntimeError("The street blocks could not be added to the workspace file (read-only file?)")
    return lyr


# ------------------------------------------------------------------------------------------ which barangay
def _brgy(ws, brgy):
    """(key, name, barangay feature) of a barangay given by name, key or feature. ValueError when unknown."""
    if isinstance(brgy, QgsFeature):
        key = P.brgy_key(brgy)
        for b in ws.barangays.getFeatures():
            if P.brgy_key(b) == key:
                return key, _txt(b["BRGY"]), b
        return key, _txt(brgy["BRGY"]), None
    s = _txt(brgy)
    found = None
    for b in ws.barangays.getFeatures():
        if P.brgy_key(b) == s:
            return s, _txt(b["BRGY"]), b
        if found is None and _txt(b["BRGY"]).lower() == s.lower():
            found = b
    if found is None:
        raise ValueError(f"No barangay {s} in this workspace")
    return P.brgy_key(found), _txt(found["BRGY"]), found


def _key(ws, brgy):
    if isinstance(brgy, QgsFeature):
        return P.brgy_key(brgy)
    s = _txt(brgy)
    lyr = layer(ws)
    if lyr is not None:   # a key or a name used by the blocks themselves: no need to look up the barangay
        for f in lyr.getFeatures(_attrs_only(lyr)):
            if P.brgy_key(f) == s:
                return s
    try:
        return _brgy(ws, brgy)[0]
    except ValueError:
        return s


def _attrs_only(lyr):
    from .compat import no_geometry_flag
    req = QgsFeatureRequest().setFlags(no_geometry_flag())
    return req.setSubsetOfAttributes(["BRGY", "BRGY_CODE", "PRC_NO", "BLOCK_ID"], lyr.fields())


def _feats(ws, key, rect=None, geometry=True):
    lyr = layer(ws)
    if lyr is None:
        return []
    req = _attrs_only(lyr) if not geometry else (QgsFeatureRequest(rect) if rect is not None else QgsFeatureRequest())
    return [f for f in lyr.getFeatures(req) if P.brgy_key(f) == key]


def uses_blocks(ws, brgy):
    """Is this barangay built from street blocks? (False in every workspace that never made blocks.)"""
    lyr = layer(ws)
    if lyr is None:
        return False
    key = _key(ws, brgy)
    return any(P.brgy_key(f) == key for f in lyr.getFeatures(_attrs_only(lyr)))


def barangays_using(ws):
    """The keys of the barangays built from street blocks."""
    lyr = layer(ws)
    return {P.brgy_key(f) for f in lyr.getFeatures(_attrs_only(lyr))} if lyr is not None else set()


def _precincts(ws, key):
    """[(number, shape in the layer's CRS, feature)] of the barangay; a number used twice cannot own blocks."""
    out = [(_no(f["PRC_NO"]), f.geometry(), f) for f in ws.precincts.getFeatures()
           if P.brgy_key(f) == key and f.hasGeometry() and not f.geometry().isEmpty()]
    twice = sorted(n for n, c in Counter(n for n, _g, _f in out).items() if c > 1 or not n)
    if twice:
        raise ValueError(f"Two precincts of {_txt(out[0][2]['BRGY'])} have the same number "
                         f"({', '.join(twice) or 'none'}): give one its own number first (Change number)")
    return out


def waterways(project=None):
    """Line maps of rivers and creeks in the project (any layer whose name says so): they cut blocks too."""
    project = project or QgsProject.instance()
    out = []
    for lyr in project.mapLayers().values():
        try:
            line = isinstance(lyr, QgsVectorLayer) and lyr.geometryType() == QgsWkbTypes.GeometryType.LineGeometry
        except RuntimeError:
            continue
        if line and any(w in lyr.name().lower() for w in WATER_WORDS):
            out.append(lyr)
    return out


# ------------------------------------------------------------------------------------------ cutting
def _merge_slivers(items, tr, by_prc=False):
    """Blocks under SLIVER_M2, or thinner than THIN_M on average, join the neighbour they share the longest boundary
    with (with by_prc: a neighbour of the same precinct first). items: [{"g": shape, "prc": ..., ...}], changed in
    place."""
    def measure(it):
        it["mg"] = _m(it["g"], tr)
        it["m2"] = it["mg"].area()
        it["per"] = it["mg"].length()

    def small(it):
        return it["m2"] < SLIVER_M2 or (it["per"] > 0 and 2.0 * it["m2"] / it["per"] < THIN_M)
    for it in items:
        measure(it)
    while True:
        merged = False
        for s in sorted((it for it in items if small(it)), key=lambda it: it["m2"]):
            if not any(x is s for x in items) or not small(s):
                continue
            best = None
            for o in items:
                if o is s:
                    continue
                shared = _shared(s["mg"], o["mg"])
                if shared <= 0:
                    continue
                rank = ((o.get("prc") == s.get("prc")) if by_prc else True, shared)
                if best is None or rank > best[0]:
                    best = (rank, o)
            if best is None:
                continue
            o = best[1]
            o["g"] = _union([o["g"], s["g"]])
            if o.get("src") == "roads" and s.get("src") == "split":
                o["src"] = "split"
            measure(o)
            items[:] = [x for x in items if x is not s]
            merged = True
        if not merged:
            break
    for it in items:
        for k in ("mg", "m2", "per"):
            it.pop(k, None)
    return items


def _grid():
    p = QgsGeometryParameters()
    p.setGridSize(GRID)
    return p


def _renode(items):
    """Node all block edges alike, on the GRID (snap rounding): a cut that ends on a block edge puts a corner on the
    block across it too, and no corner is closer than the grid to an edge. The blocks then form an exact coverage, so
    coverage union and coverage validation work and an Undo (9 decimals) gives back the same valid shapes. Each block
    becomes the faces of that linework whose middle lies in it; a block thinner than the grid disappears. Returns the
    blocks kept (the same dicts)."""
    geoms = [it["g"] for it in items]
    if not geoms:
        return items
    lines = QgsGeometry.unaryUnion([_boundary(g) for g in geoms], _grid())
    faces = QgsGeometry.polygonize([lines]).asGeometryCollection() if not lines.isEmpty() else []
    idx = QgsSpatialIndex()
    for i, g in enumerate(geoms):
        f = QgsFeature(i)
        f.setGeometry(g)
        idx.addFeature(f)
    got = {}
    for face in faces:
        if face.isEmpty() or face.area() <= 0:
            continue
        p = face.pointOnSurface()
        i = next((i for i in idx.intersects(p.boundingBox()) if geoms[i].contains(p)), None)
        if i is None:   # its middle in no block (snapping moved an edge a hair): the block it overlaps most
            best = (0.0, None)
            for j in idx.intersects(face.boundingBox()):
                inter = _polys(geoms[j].intersection(face))
                a = inter.area() if not inter.isEmpty() else 0.0
                if a > best[0]:
                    best = (a, j)
            i = best[1]
            if i is not None and best[0] < 0.5 * face.area():
                i = None   # mostly outside every block: a gap between them stays a gap
        if i is not None:
            got.setdefault(i, []).append(face)
    out = []
    for i, it in enumerate(items):
        fs = got.get(i)
        if not fs:
            continue
        g = _dissolve(fs) if len(fs) > 1 else QgsGeometry(fs[0])
        g.convertToMultiType()
        it["g"] = g
        out.append(it)
    return out


def cut(ws, brgy, water=None):
    """The street blocks of a barangay: its boundary, the workspace roads and the waterways (layers in `water`, else
    those found in the project), polygonized; slivers merged. Nothing is written. [QgsGeometry] in the layer's CRS."""
    key, name, b = _brgy(ws, brgy)
    if b is None or not b.hasGeometry():
        raise ValueError(f"{name} has no boundary in this workspace")
    B = b.geometry().makeValid()
    box = B.boundingBox()
    box.grow(max(box.width(), box.height()) * 0.01 + 1e-6)
    lines = [_boundary(B)]
    sources = [ws.layers.get("roads")] + list(water if water is not None else waterways())
    for lyr in sources:
        if lyr is None:
            continue
        tr = None if lyr.crs() == ws.precincts.crs() else QgsCoordinateTransform(lyr.crs(), ws.precincts.crs(),
                                                                                  QgsProject.instance())
        req_box = box if tr is None else tr.transformBoundingBox(box, Qgis.TransformDirection.Reverse)
        for f in lyr.getFeatures(QgsFeatureRequest(req_box)):
            g = f.geometry()
            if g is None or g.isEmpty():
                continue
            if tr is not None:
                g = QgsGeometry(g)
                g.transform(tr)
            if g.boundingBox().intersects(box):
                lines.append(g)
    faces = QgsGeometry.polygonize([QgsGeometry.unaryUnion(lines)]).asGeometryCollection()
    items = []
    for face in faces:
        if not face.boundingBox().intersects(B.boundingBox()):
            continue
        if not B.contains(face):
            # a road drawn a hair beside the barangay line: noding can move that edge by millimetres, so the face is
            # clipped to the barangay (and a face outside it comes out empty)
            face = _polys(face.intersection(B).makeValid())
            if face.isEmpty():
                continue
        face.convertToMultiType()
        items.append({"g": face, "prc": None, "src": "roads"})
    if items:   # what the faces miss of the barangay (millimetre slivers along its line) joins its neighbour below
        rest = _polys(B.difference(_union([it["g"] for it in items])).makeValid())
        items += [{"g": p, "prc": None, "src": "roads"} for p in _parts(rest)]
    if not items:   # no usable lines at all: the barangay is one block
        g = QgsGeometry(B)
        g.convertToMultiType()
        items = [{"g": g, "prc": None, "src": "roads"}]
    tr = _tr(ws)
    items = _merge_slivers(_renode(items), tr)   # noded first, so neighbours' shared edges measure right
    return [it["g"] for it in _renode(items)]


def _cut_by(g, keep, tr):
    """Cut block `g` along the precincts in `keep` ([(number, shape)]): [{g, prc, src: split}]. The rest of the block
    (land of precincts holding only a little of it, or of none) goes with the piece it shares most boundary with."""
    pieces = []
    for no, pg in keep:
        piece = _polys(g.intersection(pg).makeValid())
        if not piece.isEmpty():
            pieces.append({"g": piece, "prc": no, "src": "split"})
    if not pieces:
        return [{"g": g, "prc": None, "src": "roads"}]
    rest = _polys(g.difference(_union([p["g"] for p in pieces])).makeValid())
    for part in _parts(rest):
        mp = _m(part, tr)
        if mp.area() < 1e-4:
            continue
        best = max(pieces, key=lambda p: _shared(mp, _m(p["g"], tr)))
        best["g"] = _union([best["g"], part])
    return pieces


def adopt(ws, brgy, geoms):
    """Each block takes the precinct holding the largest share of it ("adopting" the drawn precincts). A block that
    precinct boundaries split into real parts (a part over 20 % of the block, or over 1 % of its precinct) is cut along
    them first: the "shatter" idea from Districtr. Every precinct keeps at least one block; a block in no precinct
    takes its neighbour's. Nothing is written. Returns ([{"g", "prc", "src"}], {"cut", "filled", "unassigned"})."""
    key, name, _b = _brgy(ws, brgy)
    tr = _tr(ws)
    precs = [(no, g, _m(g, tr)) for no, g, _f in _precincts(ws, key)]
    if not precs:
        raise ValueError(f"{name} has no precincts yet: start them first (1. Start precincts for this barangay)")
    parea = {no: mg.area() for no, _g, mg in precs}
    items, report = [], {"cut": 0, "filled": 0, "unassigned": 0}
    for g in geoms:
        mg = _m(g, tr)
        total = mg.area()
        shares = []
        for no, pg, pmg in precs:
            if not pg.boundingBox().intersects(g.boundingBox()):
                continue
            inter = _polys(mg.intersection(pmg))
            a = inter.area() if not inter.isEmpty() else 0.0
            if a > 0:
                shares.append((a, no, pg))
        shares.sort(key=lambda s: -s[0])
        if not shares:
            items.append({"g": g, "prc": None, "src": "roads"})
            continue
        keep = [(no, pg) for a, no, pg in shares
                if a >= SLIVER_M2 and (a >= SHATTER_SHARE * total or a >= KEEP_SHARE * parea[no])]
        if len(keep) <= 1:
            items.append({"g": g, "prc": shares[0][1], "src": "roads"})
            continue
        report["cut"] += 1
        items += _cut_by(g, keep, tr)
    # every precinct keeps land: one with no block takes its part of the block where it has most
    for no, pg, pmg in precs:
        if any(it["prc"] == no for it in items):
            continue
        best = None
        for it in items:
            if not it["g"].boundingBox().intersects(pg.boundingBox()):
                continue
            inter = _polys(_m(it["g"], tr).intersection(pmg))
            a = inter.area() if not inter.isEmpty() else 0.0
            if a > 0 and (best is None or a > best[0]):
                best = (a, it)
        if best is None:
            continue
        it = best[1]
        piece = _polys(it["g"].intersection(pg).makeValid())
        rest = _polys(it["g"].difference(pg).makeValid())
        if piece.isEmpty():
            continue
        items.remove(it)
        items.append({"g": piece, "prc": no, "src": "split"})
        if not rest.isEmpty():
            items.append({"g": rest, "prc": it["prc"], "src": "split"})
        report["cut"] += 1
    # parts of a multi-part block become blocks of their own
    flat = []
    for it in items:
        for part in _parts(it["g"]):
            part = QgsGeometry(part)
            part.convertToMultiType()
            flat.append({"g": part, "prc": it["prc"], "src": it["src"]})
    items = _renode(flat)
    # a block in no precinct (a gap in the drawing) takes the precinct of the neighbour it shares most boundary with
    while True:
        changed = False
        for it in items:
            if it["prc"] is not None:
                continue
            mg = _m(it["g"], tr)
            best = max(((_shared(mg, _m(o["g"], tr)), o["prc"]) for o in items if o["prc"] is not None),
                       default=(0.0, None))
            if best[0] > 0:
                it["prc"] = best[1]
                report["filled"] += 1
                changed = True
        if not changed:
            break
    report["unassigned"] = sum(1 for it in items if it["prc"] is None)
    items = _renode(_merge_slivers(items, tr, by_prc=True))
    return items, report


def _number(items, tr, start=1):
    """BLOCK_ID 1, 2, 3 ... in rows of ROW_M metres, north to south, then west to east (as the skill's prep.py)."""
    def where(it):
        p = _m(it["g"].pointOnSurface(), tr).asPoint()
        return (-round(p.y() / ROW_M), p.x())
    items.sort(key=where)
    for i, it in enumerate(items, start):
        it["id"] = i
    return items


def _count_houses(items, houses):
    """HOUSES per block from a point (or building outline) layer in the same CRS; None when there is no layer."""
    if houses is None:
        return
    for it in items:
        it["houses"] = 0
    idx = QgsSpatialIndex()
    for i, it in enumerate(items):
        f = QgsFeature(i)
        f.setGeometry(it["g"])
        idx.addFeature(f)
    for h in houses.getFeatures():
        if not h.hasGeometry():
            continue
        p = h.geometry() if h.geometry().type() == QgsWkbTypes.GeometryType.PointGeometry \
            else h.geometry().pointOnSurface()
        for i in idx.intersects(p.boundingBox()):
            if items[i]["g"].contains(p):
                items[i]["houses"] += 1
                break


def preview(ws, brgy, water=None):
    """What make() would do, changing nothing: {"brgy", "key", "blocks", "cut", "filled", "unassigned", "precincts":
    [{"prc", "before_m2", "after_m2", "change_pct"}], "max_change_pct", "items"}."""
    key, name, _b = _brgy(ws, brgy)
    tr = _tr(ws)
    items, rep = adopt(ws, key, cut(ws, key, water))
    after = Counter()
    for it in items:
        if it["prc"] is not None:
            after[it["prc"]] += _m(it["g"], tr).area()
    rows = []
    for no, g, _f in _precincts(ws, key):
        before = _m(g, tr).area()
        pct = 100.0 * (after[no] - before) / before if before else 0.0
        rows.append({"prc": no, "before_m2": round(before), "after_m2": round(after[no]), "change_pct": round(pct, 2)})
    rows.sort(key=lambda r: r["prc"])
    return {"brgy": name, "key": key, "blocks": len(items), **rep, "precincts": rows,
            "max_change_pct": max((abs(r["change_pct"]) for r in rows), default=0.0), "items": items}


# ------------------------------------------------------------------------------------------ writing
def _write(ws, label, delete=(), add=(), prc=None, geoms=None):
    """One saved change of the blocks layer: delete fids, add [(attrs, shape)], set PRC_NO {fid: number}, set shapes
    {fid: shape}. The layer is left as it was (editing or not)."""
    lyr = ensure_layer(ws)
    if lyr.isModified() and not lyr.commitChanges(False):
        raise RuntimeError(f"Saving the street blocks failed: {'; '.join(lyr.commitErrors())}")
    was = lyr.isEditable()
    if not was and not lyr.startEditing():
        raise RuntimeError("The street blocks cannot be changed (read-only file?)")
    try:
        lyr.beginEditCommand(EDIT + label)
        if delete:
            lyr.deleteFeatures(list(delete))
        i = lyr.fields().indexOf("PRC_NO")
        for fid, no in (prc or {}).items():
            lyr.changeAttributeValue(fid, i, no)
        for fid, g in (geoms or {}).items():
            lyr.changeGeometry(fid, g)
        feats = []
        for attrs, g in add:
            f = QgsFeature(lyr.fields())
            for k, v in attrs.items():
                if lyr.fields().indexOf(k) >= 0:
                    f[k] = v
            g = QgsGeometry(g)
            g.convertToMultiType()
            f.setGeometry(g)
            feats.append(f)
        if feats and not lyr.addFeatures(feats):
            raise RuntimeError("The street blocks could not be added")
        lyr.endEditCommand()
    except Exception:
        lyr.destroyEditCommand()
        if not was:
            lyr.rollBack()
        raise
    if not lyr.commitChanges(not was):
        msg = "; ".join(lyr.commitErrors())
        roll_back(lyr, not was)
        raise RuntimeError(f"The street blocks could not be saved: {msg}")
    lyr.reload()                                           # QGIS 4 + GDAL: make sure the save reaches the file


def _attrs(b, it):
    return {"BLOCK_ID": it["id"], "BRGY": _txt(b["BRGY"]) or None, "BRGY_CODE": _txt(b["BRGY_CODE"]) or None,
            "PRC_NO": it.get("prc"), "HOUSES": it.get("houses"), "SOURCE": it.get("src") or "roads"}


def make(ws, brgy, houses=None, water=None, plan=None):
    """Cut the barangay into street blocks, let them adopt its precincts, save them, and rebuild the precincts from
    them (precinct layer edit buffer: the caller saves). `plan`: a preview() of the same barangay to use as it is.
    Returns the preview's numbers (without the shapes)."""
    key, name, b = _brgy(ws, brgy)
    p = plan if plan is not None and plan.get("key") == key else preview(ws, key, water)
    items = _number(list(p["items"]), _tr(ws))
    _count_houses(items, houses)
    old = [f.id() for f in _feats(ws, key, geometry=False)]
    _write(ws, f"street blocks of {name}", delete=old, add=[(_attrs(b, it), it["g"]) for it in items])
    rebuild(ws, key)
    return {k: v for k, v in p.items() if k != "items"}


def _gkey(p):
    return round(p.x() / GRID), round(p.y() / GRID)


def _near(eng, p):
    """Is point `p` on the line (prepared engine), within two grid steps?"""
    pg = QgsGeometry.fromPointXY(p)          # kept alive while GEOS reads it
    return eng.distance(pg.constGet()) <= 2 * GRID


def _tidy(g, line, corners, junctions):
    """A precinct joined from blocks, its corners on the barangay line made those of the line itself: a corner that
    only marks where a road meets the line (no precinct boundary starts there) is dropped, and a corner of the line
    gets its exact place back (blocks sit on the GRID). The precinct next door, in the neighbouring barangay, keeps
    the same corners on the edge it shares, so the two never part or overlap once measured in metres: a long edge
    with an extra corner is bent there in metres, straight in the other precinct. Shapes do not change (the dropped
    corners lie on the line). A result that would not be valid keeps the shape as joined."""
    eng = QgsGeometry.createGeometryEngine(line.constGet())
    eng.prepareGeometry()
    polys = []
    changed = False
    for poly in g.asMultiPolygon():
        rings = []
        for ring in poly:
            pts = []
            for p in ring[:-1]:
                k = _gkey(p)
                if k in corners:
                    pts.append(corners[k])
                    changed = changed or corners[k] != p
                elif k in junctions:
                    pts.append(p)
                elif _near(eng, p):
                    changed = True                  # where a road meets the barangay line
                else:
                    pts.append(p)
            if len(pts) < 3:
                pts = list(ring[:-1])
            rings.append(pts + [pts[0]])
        polys.append(rings)
    if not changed:
        return g
    out = QgsGeometry.fromMultiPolygonXY(polys)
    return out if out.isGeosValid() and not out.isEmpty() else g


def _final_shapes(ws, lyr, skip):
    """{fid: shape} of the precincts locked as final (the fids in `skip`, those being rebuilt, left out)."""
    from . import locks       # here, not at the top: locks imports snapshots, which imports this module
    final = locks.numbers(ws)
    if not final:
        return {}
    return {f.id(): QgsGeometry(f.geometry()) for f in lyr.getFeatures()
            if f.id() not in skip and f.hasGeometry() and _no(f["PRC_NO"]) in final}


def rebuild(ws, brgy, only=None):
    """Each precinct of the barangay (or only those numbers) becomes its blocks joined together, written in ONE edit
    command of the precinct layer (the caller saves). A precinct without blocks keeps its shape. {number: parts}."""
    key = _key(ws, brgy)
    try:
        b = _brgy(ws, key)[2]
    except ValueError:
        b = None
    only = {_no(n) for n in only} if only else None
    groups = {}
    for f in _feats(ws, key):
        if f.hasGeometry():
            groups.setdefault(_no(f["PRC_NO"]), []).append(f.geometry())
    lyr = F._layer(ws)
    changes, out = {}, {}
    ours = _OURS.setdefault(lyr.id(), {})
    precs = _precincts(ws, key)
    joined = {no: _dissolve(groups[no]) for no, _g, _f in precs
              if groups.get(no) and (only is None or no in only)}
    if b is not None and b.hasGeometry():
        # corners shared by two precincts (a boundary between them meets the barangay line there) stay
        seen = Counter()
        for no, g, _f in precs:
            seen.update({_gkey(v) for v in (joined.get(no) or g).vertices()})
        junctions = {k for k, n in seen.items() if n > 1}
        corners = {}
        for v in b.geometry().vertices():
            corners.setdefault(_gkey(v), QgsPointXY(v.x(), v.y()))
        line = _boundary(b.geometry())
        joined = {no: _tidy(g, line, corners, junctions) for no, g in joined.items()}
    for no, _g, f in precs:
        new = joined.get(no)
        if new is None:
            continue
        out[no] = len(_parts(new))
        if not f.geometry().isGeosEqual(new):
            changes[f.id()] = new
        else:   # already its blocks joined (a merge's shape): not a hand edit for the blocks to follow
            ours[f.id()] = bytes(f.geometry().asWkb())
    if changes:
        lyr.beginEditCommand(EDIT + "precincts rebuilt from their street blocks")
        for fid, g in changes.items():
            lyr.changeGeometry(fid, g)
        # as topological editing does after a split: where a boundary between two precincts now meets the barangay
        # line, the precinct next door (in the neighbouring barangay) gets that corner too. Not one locked as final: a
        # final precinct is never changed (locks.py), and with a new corner 4 Check would call it changed by hand, a
        # warning no Undo clears (Undo puts back this barangay only)
        final = _final_shapes(ws, lyr, changes)
        for g in changes.values():
            lyr.addTopologicalPoints(g)
        for fid, g in final.items():
            if bytes(lyr.getFeature(fid).geometry().asWkb()) != bytes(g.asWkb()):
                lyr.changeGeometry(fid, g)
        for fid in changes:
            ours[fid] = bytes(lyr.getFeature(fid).geometry().asWkb())
        lyr.endEditCommand()
    return out


# ------------------------------------------------------------------------------------------ moving blocks
def _area_m2(ws, feats):
    tr = _tr(ws)
    return sum(_m(f.geometry(), tr).area() for f in feats if f.hasGeometry())


def move_blocks(ws, block_ids, target):
    """Blocks of the target's barangay (their BLOCK_ID numbers) go to precinct `target` (a number, or the precinct
    clicked); both sides are rebuilt. Returns what finetune.give_area returns: {"to", "from", "area_m2", "parts",
    "donor_parts"}, plus "blocks" (how many moved) and "ids"."""
    t = F.find(ws, target)
    key, to = P.brgy_key(t), _no(t["PRC_NO"])
    name = _txt(t["BRGY"])
    try:
        ids = sorted({int(i) for i in block_ids})
    except (TypeError, ValueError):
        raise ValueError("Give the street blocks by their numbers (whole numbers)") from None
    if not ids:
        raise ValueError("Which street blocks? Give their numbers")
    feats = {}
    for f in _feats(ws, key):
        try:
            feats[int(f["BLOCK_ID"])] = f
        except (TypeError, ValueError):
            continue
    missing = [i for i in ids if i not in feats]
    if missing:
        raise ValueError(f"No street block {', '.join(map(str, missing))} in {name}")
    moving = [feats[i] for i in ids if _no(feats[i]["PRC_NO"]) != to]
    if not moving:
        raise ValueError(f"{'That street block is' if len(ids) == 1 else 'Those street blocks are'} in {to} already")
    left = Counter(_no(f["PRC_NO"]) for f in feats.values())
    for f in moving:
        left[_no(f["PRC_NO"])] -= 1
    donors = sorted({_no(f["PRC_NO"]) for f in moving})
    empty = [d for d in donors if left[d] <= 0 and d]
    if empty:
        raise ValueError(f"That would leave {empty[0]} with no street blocks: use Merge precincts instead")
    area = _area_m2(ws, moving)
    _write(ws, f"{len(moving)} street block(s) to {to}", prc={f.id(): to for f in moving})
    parts = rebuild(ws, key, only={to, *donors})
    donors = [d for d in donors if d]
    return {"to": to, "from": donors, "area_m2": round(area), "parts": parts.get(to, 1),
            "donor_parts": {d: parts.get(d, 1) for d in donors}, "blocks": len(moving),
            "ids": sorted(int(f["BLOCK_ID"]) for f in moving)}


def blocks_in(ws, area, key=None):
    """The blocks whose middle lies inside `area` (a polygon in the layer's CRS), of one barangay when `key` given."""
    area = area.makeValid()
    lyr = layer(ws)
    if lyr is None:
        return []
    return [f for f in lyr.getFeatures(QgsFeatureRequest(area.boundingBox()))
            if (key is None or P.brgy_key(f) == key) and f.hasGeometry()
            and area.contains(f.geometry().pointOnSurface())]


def give_area(ws, area, target):
    """finetune.give_area in a barangay built from street blocks: the blocks of other precincts whose middle lies
    inside the drawn area go to `target` (a number or the precinct clicked)."""
    t = F.find(ws, target)
    key, to = P.brgy_key(t), _no(t["PRC_NO"])
    ids = [int(f["BLOCK_ID"]) for f in blocks_in(ws, area, key) if _no(f["PRC_NO"]) != to]
    if not ids:
        raise ValueError(f"{_txt(t['BRGY'])} uses street blocks: land moves in whole blocks, and the area you drew "
                         f"holds the middle of no block of another precinct. Draw around the middle of each block "
                         f"that {to} should receive")
    return move_blocks(ws, ids, t)


def renumber(ws, brgy, mapping):
    """Precinct numbers changed (merge: {gone: survivor}; renumber: {old: new}, a swap both ways): the blocks follow.
    Returns how many blocks changed."""
    key = _key(ws, brgy)
    m = {_no(k): _no(v) for k, v in mapping.items()}
    changes = {f.id(): m[_no(f["PRC_NO"])] for f in _feats(ws, key, geometry=False) if _no(f["PRC_NO"]) in m}
    if changes:
        _write(ws, "street blocks follow the new precinct numbers", prc=changes)
    return len(changes)


def _next_id(ws, key):
    ids = []
    for f in _feats(ws, key, geometry=False):
        try:
            ids.append(int(f["BLOCK_ID"]))
        except (TypeError, ValueError):
            pass
    return max(ids, default=0) + 1


def _apply_items(ws, key, label, replaced, new_items, prc=None):
    """Replace blocks `replaced` (features) by `new_items` ([{g, prc, src}]), renode the barangay's blocks, save once.
    `prc`: {fid: number} for blocks that only change precinct. Returns the new blocks' ids."""
    _k, _name, b = _brgy(ws, key)
    gone = {f.id() for f in replaced}
    stay = [f for f in _feats(ws, key) if f.id() not in gone]
    items = [{"g": f.geometry(), "fid": f.id()} for f in stay] + [dict(it) for it in new_items]
    before = {it["fid"]: bytes(it["g"].asWkb()) for it in items if "fid" in it}
    items = _renode(items)
    kept = {it["fid"] for it in items if "fid" in it}
    gone |= {fid for fid in before if fid not in kept}          # thinner than the grid: gone
    geoms = {it["fid"]: it["g"] for it in items if "fid" in it and bytes(it["g"].asWkb()) != before[it["fid"]]}
    prc = {fid: no for fid, no in (prc or {}).items() if fid not in gone}
    nxt = _next_id(ws, key)
    fresh = _number([it for it in items if "fid" not in it], _tr(ws), nxt)
    _write(ws, label, delete=gone, add=[(_attrs(b, it), it["g"]) for it in fresh], prc=prc, geoms=geoms)
    return [it["id"] for it in fresh]


def follow(ws, brgy):
    """The precincts were split or reshaped by hand (saved): each block a precinct boundary crosses is cut along it
    (SOURCE split), and each block takes the precinct it lies in. The precincts are not changed. Returns how many
    blocks were cut."""
    key = _key(ws, brgy)
    tr = _tr(ws)
    precs = [(no, g, _m(g, tr)) for no, g, _f in _precincts(ws, key)]
    if not precs:
        return 0
    cut_feats, new_items, renum = [], [], {}
    for f in _feats(ws, key):
        if not f.hasGeometry():
            continue
        g = f.geometry()
        mg = _m(g, tr)
        shares = []
        for no, pg, pmg in precs:
            if pg.boundingBox().intersects(g.boundingBox()):
                inter = _polys(mg.intersection(pmg))
                a = inter.area() if not inter.isEmpty() else 0.0
                if a >= PIECE_M2:
                    shares.append((a, no, pg))
        shares.sort(key=lambda s: -s[0])
        if not shares:
            continue
        if len(shares) == 1:
            if _no(f["PRC_NO"]) != shares[0][1]:
                renum[f.id()] = shares[0][1]
            continue
        pieces = _cut_by(g, [(no, pg) for _a, no, pg in shares], tr)
        flat = []
        for p in pieces:
            for part in _parts(p["g"]):
                if _m(part, tr).area() >= PIECE_M2:
                    flat.append({"g": part, "prc": p["prc"], "src": "split"})
        if len(flat) < 2:
            if flat and _no(f["PRC_NO"]) != flat[0]["prc"]:
                renum[f.id()] = flat[0]["prc"]
            continue
        cut_feats.append(f)
        new_items += flat
    if not cut_feats and not renum:
        return 0
    if not cut_feats:   # numbers only (Renumber precincts, a number typed by hand): no shape changes
        _write(ws, "street blocks follow the precinct numbers", prc=renum)
        return 0
    _apply_items(ws, key, "street blocks follow the precinct boundaries", cut_feats, new_items, prc=renum)
    return len(cut_feats)


def split_blocks(ws, line, brgy=None):
    """Cut the street blocks that `line` (layer CRS) crosses, when a boundary must cross a block: each side becomes a
    block of its own (SOURCE split) and keeps the block's precinct. Returns the new blocks' ids ([] when the line
    crosses no block)."""
    lyr = layer(ws)
    if lyr is None:
        return []
    keys = {_key(ws, brgy)} if brgy is not None else None
    by_key = {}
    for f in lyr.getFeatures(QgsFeatureRequest(line.boundingBox())):
        k = P.brgy_key(f)
        if (keys is None or k in keys) and f.hasGeometry() and f.geometry().intersects(line):
            by_key.setdefault(k, []).append(f)
    out = []
    for key, feats in by_key.items():
        replaced, new_items = [], []
        for f in feats:
            g = f.geometry()
            faces = QgsGeometry.polygonize([QgsGeometry.unaryUnion([_boundary(g), line])]).asGeometryCollection()
            faces = [x for x in faces if g.contains(x.pointOnSurface())]
            if len(faces) < 2:
                continue
            replaced.append(f)
            new_items += [{"g": x, "prc": _no(f["PRC_NO"]) or None, "src": "split"} for x in faces]
        if replaced:
            out += _apply_items(ws, key, "street blocks cut along a line", replaced, new_items)
    return out


def stop_using(ws, brgy):
    """The barangay stops using street blocks: its blocks are deleted, the precincts keep the shapes they have now.
    Returns how many blocks were deleted."""
    key = _key(ws, brgy)
    gone = [f.id() for f in _feats(ws, key, geometry=False)]
    if gone:
        _write(ws, "stop using street blocks", delete=gone)
    return len(gone)


def summary(ws, brgy):
    """{"blocks": n, "per_precinct": {number: blocks}} of a barangay (for messages and the AI)."""
    key = _key(ws, brgy)
    c = Counter(_no(f["PRC_NO"]) for f in _feats(ws, key, geometry=False))
    return {"blocks": sum(c.values()), "per_precinct": dict(sorted(c.items()))}


# ------------------------------------------------------------------------------------------ for the drag tool (#7)
class BlockIndex:
    """The street blocks of one barangay (or of the whole workspace) with a spatial index, for a map tool that asks
    "which block is under the cursor?" while the mouse moves (#7, drag a boundary). Points and shapes are in the
    blocks layer's CRS. Build a new one after the blocks change."""

    def __init__(self, ws, brgy=None):
        lyr = layer(ws)
        self.key = _key(ws, brgy) if brgy is not None else None
        self.features = {}
        self.index = QgsSpatialIndex()
        if lyr is None:
            return
        for f in lyr.getFeatures():
            if f.hasGeometry() and (self.key is None or P.brgy_key(f) == self.key):
                self.features[f.id()] = f
                self.index.addFeature(f)

    def __len__(self):
        return len(self.features)

    def at(self, point):
        """The block containing `point` (QgsPointXY or a point QgsGeometry), or None."""
        g = point if isinstance(point, QgsGeometry) else QgsGeometry.fromPointXY(point)
        for fid in self.index.intersects(g.boundingBox()):
            f = self.features[fid]
            if f.geometry().intersects(g):
                return f
        return None

    def near(self, geom):
        """The blocks a shape (a drag path, a drawn area) touches."""
        return [self.features[fid] for fid in self.index.intersects(geom.boundingBox())
                if self.features[fid].geometry().intersects(geom)]

    def ids(self, feats):
        return sorted(int(f["BLOCK_ID"]) for f in feats)


# ------------------------------------------------------------------------------------------ undo (snapshots.py)
def _plain(v):
    if v is None or str(v) == "NULL" or type(v).__name__ in ("QVariant", "QgsUnsetAttributeValue"):
        return None
    return v if isinstance(v, (int, float, str, bool)) else str(v)


def rows(ws, brgy, exact=False):
    """The barangay's blocks as plain data ([{"attrs", "wkt"}], by BLOCK_ID), for an undo point. exact: each also has
    its exact shape ("wkb", as hex), for the saved copy: Undo puts that back, as it does a precinct's, so a block
    moved by hand with QGIS's tools (its corners off the GRID) comes back to the last digit. The signature reads the
    text only."""
    key = _key(ws, brgy)
    out = []
    for f in _feats(ws, key):
        attrs = {n: _plain(f[n]) for n in f.fields().names() if n.lower() != "fid"}
        r = {"attrs": attrs, "wkt": f.geometry().asWkt(9) if f.hasGeometry() else ""}
        if exact and f.hasGeometry():
            r["wkb"] = bytes(f.geometry().asWkb().toHex()).decode("ascii")
        out.append(r)
    return sorted(out, key=lambda r: (r["attrs"].get("BLOCK_ID") or 0, r["wkt"]))


def _shape(r):
    """A saved block's shape: exact when the copy has it, else from its 9-decimal text (a copy made before
    1.3.0-beta9's fourth follow-ups round). As snapshots._shape for precincts."""
    if r.get("wkb"):
        g = QgsGeometry()
        g.fromWkb(QByteArray.fromHex(r["wkb"].encode("ascii")))
        if not g.isNull():
            return g
    return QgsGeometry.fromWkt(r["wkt"])


def signature_rows(ws, brgy):
    """Lines for snapshots.signature: empty for a barangay without blocks (its signature is as before)."""
    return [f"street block: {json.dumps(r, sort_keys=True, default=str)}" for r in rows(ws, brgy)] \
        if layer(ws) is not None else []


def restore(ws, brgy, saved):
    """Put the barangay's blocks back as an undo point saved them (none: the barangay had no blocks then)."""
    key = _key(ws, brgy)
    if layer(ws) is None and not saved:
        return
    gone = [f.id() for f in _feats(ws, key, geometry=False)]
    if not gone and not saved:
        return
    add = [({k: v for k, v in r["attrs"].items()}, _shape(r)) for r in saved if r.get("wkt")]
    _write(ws, "undo street blocks", delete=gone, add=add)


# ------------------------------------------------------------------------------------------ hand edits
def _touched(ws, lyr):
    """Before the precinct layer saves: (barangays built from blocks whose precinct shapes the EO changed by hand,
    barangays whose precinct numbers changed)."""
    buf = lyr.editBuffer()
    using = barangays_using(ws)
    if buf is None or not using:
        return set(), set()
    ours = _OURS.get(lyr.id(), {})
    shapes, numbers = set(), set()
    for f in buf.addedFeatures().values():
        shapes.add(P.brgy_key(f))
    for fid, g in buf.changedGeometries().items():
        if fid in ours and ours[fid] == bytes(g.asWkb()):
            continue
        f = lyr.getFeature(fid)
        if f.isValid():
            shapes.add(P.brgy_key(f))
    i = lyr.fields().indexOf("PRC_NO")
    for fid, attrs in buf.changedAttributeValues().items():
        if i in attrs:
            f = lyr.getFeature(fid)
            if f.isValid():
                numbers.add(P.brgy_key(f))
    return shapes & using, (numbers - shapes) & using


def activate(ws):
    """Once a hand split (or a boundary moved by hand) in a barangay built from street blocks is saved, the blocks
    follow it. Attached once per precinct layer, only in a workspace that has street blocks. A hook left by an older
    copy of this module (the add-on was updated and reloaded) takes itself off."""
    if layer(ws) is None:
        return
    lyr = ws.precincts
    old = _HOOKS.get(lyr.id())
    if old is not None:
        return
    module = sys.modules.get(__name__)
    pending = {}

    def stale():
        if sys.modules.get(__name__) is module:
            return False
        detach(lyr)
        return True

    def before(*_):
        pending.clear()
        if _QUIET or stale():
            return
        try:
            pending["shapes"], pending["numbers"] = _touched(ws, lyr)
        except Exception as exc:  # noqa: BLE001 - never stop a save
            _log(f"Street blocks: could not read the edits being saved: {exc}")

    def after(*_):
        work = dict(pending)
        pending.clear()
        _OURS.pop(lyr.id(), None)
        if _QUIET or stale() or not work:
            return
        # numbers changed by hand or by Renumber precincts (a swap included): each block takes the number of the
        # precinct it lies in. After Change number / Merge the blocks already follow (finetune): nothing to do then
        keys = set(work.get("shapes", ())) | set(work.get("numbers", ()))
        for key in sorted(keys):
            try:
                n = follow(ws, key)
                if n:
                    _log(f"Street blocks: {n} block(s) cut to follow the precinct boundaries", Qgis.MessageLevel.Info)
            except Exception as exc:  # noqa: BLE001 - the precincts are saved; the blocks follow at the next change
                _log(f"Street blocks could not follow the precincts just saved: {exc}")

    lyr.beforeCommitChanges.connect(before)
    lyr.afterCommitChanges.connect(after)
    lyr.willBeDeleted.connect(lambda lid=lyr.id(): _HOOKS.pop(lid, None))
    _HOOKS[lyr.id()] = (lyr, before, after)


def detach(lyr=None):
    """Take the hooks off (one precinct layer, or all): the add-on is unloaded or updated."""
    for lid in [lyr.id()] if lyr is not None else list(_HOOKS):
        hook = _HOOKS.pop(lid, None)
        if hook is None:
            continue
        layer_, before, after = hook
        for sig, slot in ((getattr(layer_, "beforeCommitChanges", None), before),
                          (getattr(layer_, "afterCommitChanges", None), after)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError, AttributeError):
                pass
