"""Fine-tuning precinct territories after they are drawn (by the AI or by hand).

One implementation for the panel buttons (step 2 Draw, "Fine-tune") and for the AI (QGIS MCP execute_code), so a
click and a prompt do exactly the same thing:

  give_area(ws, area, to_prc)          the land inside `area` (polygon, layer CRS) moves to precinct `to_prc`;
                                       only land of other precincts of the SAME barangay is taken: no gap, no overlap
  give_plan(ws, area, to_prc)          what give_area would do, changing nothing (for the map preview)
  change_number(ws, prc, new_no)      a precinct takes another POP number of its barangay; the precinct that had it
                                       takes the old one; both get their POP data (spin-offs, voters, cluster, VC)
  number_check(ws, prc, new_no)        the same checks, changing nothing (for a preview)
  describe(ws, brgy, only=None)        COVERAGE of every precinct of a barangay (or only those numbers), from the
                                       roads layer and neighbours
  mark_checked(ws, prc, note="")       REMARKS start with "Checked on the ground YYYY-MM-DD"
  merge_precincts(ws, [prc, ...])      one territory; every established precinct becomes a spin-off of the survivor
                                       (lowest number); voters summed; the POP kept in the workspace follows. A POP
                                       precinct with no territory on the map (deleted by hand) may be named: its POP
                                       voters join, it brings no land (the way out when Renumber waits for it)
  merge_plan(ws, [prc, ...])           what merge_precincts would do, changing nothing (for a preview)
  neighbours(ws, prc)                  precincts of the same barangay sharing a boundary, longest first
  from_one(ws, new_no, src_no, share)  1.4.0, a new POP precinct's territory cut out of one precinct, sized by voters
                                       (or the whole of it when that precinct has no POP voters: a renumbered one)
  land_to_one(ws, gone_no, to_no)      1.4.0, a precinct the POP dropped gives all its land to one neighbour

Edits go through the layer's edit buffer (one Undo step each; Save on the yellow line writes them), except
merge_precincts, which also rewrites the stored POP and therefore saves at once.
Each one refuses (locks.Locked) to change a precinct locked as final (locks.py); describe of a whole barangay skips
them.
"""
import datetime
import math
import re
from collections import Counter

from qgis.core import QgsCoordinateTransform, QgsFeature, QgsGeometry, QgsProject, QgsSpatialIndex, QgsWkbTypes

try:   # the receiver's edge takes the corners of the land it receives (see _join)
    from qgis.analysis import QgsGeometrySnapper
except ImportError:  # pragma: no cover - qgis.analysis is part of every QGIS desktop install
    QgsGeometrySnapper = None

from . import locks
from . import pop_table
from . import precincts as P
from . import schema

# REMARKS after a merge, in the EO's words (never the field name COVERAGE): the to-do, and what quick.run writes once
# it has rewritten the description
REWRITE_NOTE = "Rewrite the territory description."
REWRITTEN_NOTE = "Territory description rewritten from the roads: check it on the ground."
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
DIRS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


def _txt(v):
    return "" if v is None or str(v) == "NULL" else str(v).strip()


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _layer(ws):
    lyr = ws.precincts
    if not lyr.isEditable() and not lyr.startEditing():
        raise RuntimeError("The precincts layer cannot be edited (read-only file?)")
    return lyr


def find(ws, prc):
    """The precinct numbered `prc`, or, given a feature (the one the EO clicked), that very precinct: two precincts
    can share a number until 4 Check catches it, and the panel must change the one clicked."""
    if isinstance(prc, QgsFeature):
        f = ws.precincts.getFeature(prc.id())
        if not f.isValid():
            raise ValueError("That precinct is no longer in this workspace")
        return f
    f = next((f for f in ws.precincts.getFeatures() if _txt(f["PRC_NO"]).upper() == _txt(prc).upper()), None)
    if f is None:
        raise ValueError(f"No precinct {prc} in this workspace")
    return f


def _polygons(g):
    """Polygon parts only (an intersection can also return lines or points along shared edges)."""
    if g is None or g.isEmpty():
        return QgsGeometry()
    if g.type() == QgsWkbTypes.GeometryType.PolygonGeometry and not g.isMultipart():
        return g
    parts = [p for p in g.asGeometryCollection() if p.type() == QgsWkbTypes.GeometryType.PolygonGeometry
             and not p.isEmpty()]
    return QgsGeometry.collectGeometry(parts) if parts else QgsGeometry()


def _metric(ws):
    return QgsCoordinateTransform(ws.precincts.crs(), ws.measure_crs, QgsProject.instance())


def _m2(ws, g):
    g = QgsGeometry(g)
    g.transform(_metric(ws))
    return g.area()


def _parts(g):
    return g.constGet().numGeometries() if g.isMultipart() else 1


# ------------------------------------------------------------------------------------------ give area
def _join(ws, target_g, taken):
    """The receiver's territory with the pieces it receives, as one shape where they touch.

    A piece cut out of a neighbour gets new corners where the drawn area crosses the shared line, and floating point
    puts them a hair (about 1e-15 degree) off the receiver's straight edge. A plain union then sometimes keeps the piece
    as a separate part (about 1 drawn area in 5, 3 Dec 2026), and 4 Check reports "Territory is in 2 separate
    pieces". When the union has more parts than the receiver had, the receiver's edge first takes the pieces' corners
    that lie on it (QgsGeometrySnapper, within about 1 mm) and the union is made again. A piece that really does not
    touch the receiver stays a separate part, and the result says so."""
    new = _polygons(QgsGeometry.unaryUnion([target_g] + taken).makeValid())
    if QgsGeometrySnapper is None or new.isEmpty() or _parts(new) <= _parts(target_g):
        return new
    tol = 1e-8 if ws.precincts.crs().isGeographic() else 1e-3
    snapped = QgsGeometrySnapper.snapGeometry(target_g, tol, taken, QgsGeometrySnapper.SnapMode.PreferNodes)
    if snapped is None or snapped.isEmpty():
        return new
    again = _polygons(QgsGeometry.unaryUnion([snapped] + taken).makeValid())
    return again if not again.isEmpty() and _parts(again) < _parts(new) else new


def give_plan(ws, area, to_prc):
    """What give_area would do, changing nothing (the map preview before approving, and give_area itself, so both
    give the same land). Returns {"target": the receiving precinct, "to", "from": [donor numbers], "changes": {fid:
    the donor's territory left}, "before": {donor number: its territory now}, "donor_feats": [the donors], "taken":
    [the pieces that move], "new": the receiver's territory after, "area_m2", "parts", "donor_parts"}. Raises
    ValueError as give_area does."""
    target = find(ws, to_prc)
    key = P.brgy_key(target)
    blocks = _blocks_of(ws, key)
    if blocks:   # street blocks (phase 2): the land that moves is whole blocks, those whose middle is inside the area
        to = blocks._no(target["PRC_NO"])
        moving = [f.geometry() for f in blocks.blocks_in(ws, area, key) if blocks._no(f["PRC_NO"]) != to]
        if not moving:
            raise ValueError(f"{_txt(target['BRGY'])} uses street blocks: land moves in whole blocks, and the area you "
                             f"drew holds the middle of no block of another precinct. Draw around the middle of each "
                             f"block that {to} should receive")
        area = QgsGeometry.unaryUnion(moving)   # the preview shows exactly the blocks give_area moves
    area = area.makeValid()
    changes, taken, donors, before, feats = {}, [], [], {}, []
    for f in ws.precincts.getFeatures(area.boundingBox()):
        if f.id() == target.id() or P.brgy_key(f) != key or not f.geometry().intersects(area):
            continue
        piece = _polygons(f.geometry().intersection(area).makeValid())
        if piece.isEmpty() or _m2(ws, piece) < 1.0:
            continue
        rest = _polygons(f.geometry().difference(area).makeValid())
        if rest.isEmpty() or _m2(ws, rest) < 1.0:
            raise ValueError(f"That would leave {_txt(f['PRC_NO'])} with no territory: use Merge precincts instead")
        rest.convertToMultiType()
        changes[f.id()] = rest
        taken.append(piece)
        donors.append(_txt(f["PRC_NO"]))
        before[_txt(f["PRC_NO"])] = QgsGeometry(f.geometry())
        feats.append(f)
    if not taken:
        raise ValueError(f"The area does not cover any other precinct of {_txt(target['BRGY'])}")
    new_t = _join(ws, target.geometry(), taken)
    new_t.convertToMultiType()
    return {"target": target, "to": _txt(target["PRC_NO"]), "from": donors, "changes": changes, "before": before,
            "donor_feats": feats, "taken": taken, "new": new_t, "area_m2": round(sum(_m2(ws, g) for g in taken)), "parts": _parts(new_t),
            "donor_parts": {p: _parts(g) for p, g in zip(donors, changes.values())}}


def give_area(ws, area, to_prc):
    locks.check_give(ws, area, to_prc)        # the receiver and every donor: none may be final
    target = find(ws, to_prc)
    blocks = _blocks_of(ws, P.brgy_key(target))
    if blocks:   # street blocks (phase 2): whole blocks move (those whose middle is inside the area), then the shapes
        return blocks.give_area(ws, area, target)
    lyr = _layer(ws)
    g = give_plan(ws, area, to_prc)
    lyr.beginEditCommand(f"COMELEC Cagayan QGIS: give area to {g['to']}")
    for fid, rest in g["changes"].items():
        lyr.changeGeometry(fid, rest)
    lyr.changeGeometry(g["target"].id(), g["new"])
    lyr.endEditCommand()
    return {k: g[k] for k in ("to", "from", "area_m2", "parts", "donor_parts")}


# ------------------------------------------------------------------------------------------ numbers
def pop_numbers(ws, prc, pop=None):
    """The POP mother numbers of this precinct's barangay, each with the precinct that holds it now (or None).
    `pop`: the POP table when the caller has loaded it already (reading it is most of the time taken)."""
    f = find(ws, prc)
    pop = pop if pop is not None else pop_table.load(ws.gpkg)
    held = {_txt(g["PRC_NO"]).upper(): _txt(g["PRC_NO"]) for g in ws.precincts.getFeatures()}
    return [(f"{n:04d}A", held.get(f"{n:04d}A")) for n in pop.numbers(P.brgy_key(f))] if pop else []



def number_check(ws, prc, new_no):
    """Can precinct `prc` take number `new_no`? -> (feature, the precinct holding new_no now or None, POP).
    Raises ValueError with the reason when it cannot. Changes nothing (the preview uses it too)."""
    f = find(ws, prc)
    old, new_no = _txt(f["PRC_NO"]).upper(), _txt(new_no).upper()
    pop = pop_table.load(ws.gpkg)
    if new_no == old:
        return f, None, pop
    if pop and new_no not in {n for n, _h in pop_numbers(ws, f, pop)}:
        raise ValueError(f"{new_no} is not a POP number of {_txt(f['BRGY'])}")
    if not pop and not re.match(schema.MOTHER_RE, new_no):
        raise ValueError(f"{new_no} is not a mother precinct number (four digits and A, e.g. 0217A)")
    holder = next((g for g in ws.precincts.getFeatures() if _txt(g["PRC_NO"]).upper() == new_no), None)
    if holder is not None and P.brgy_key(holder) != P.brgy_key(f):   # without a POP nothing else stops this
        raise ValueError(f"{new_no} is the number of a precinct of {_txt(holder['BRGY'])}: a precinct takes a "
                         f"number of its own barangay ({_txt(f['BRGY'])})")
    return f, holder, pop


def change_number(ws, prc, new_no):
    locks.check(ws, [prc, new_no])            # the precinct, and the one that has that number now (swap)
    lyr = _layer(ws)
    f, holder, pop = number_check(ws, prc, new_no)
    old, new_no = _txt(f["PRC_NO"]).upper(), _txt(new_no).upper()
    if new_no == old:
        return {"changed": False}
    i = lyr.fields().indexOf
    fields = [k for k in pop_table.FILL_FIELDS if i(k) >= 0]

    def values(no, feat):
        if pop:
            v = pop.values(no)
            return {k: v.get(k) for k in fields}
        return {k: feat[k] for k in fields} if feat is not None else {}   # no POP: data travels with the number
    new_vals, old_vals = values(new_no, holder), values(old, f)
    lyr.beginEditCommand(f"COMELEC Cagayan QGIS: number {old} -> {new_no}")
    lyr.changeAttributeValue(f.id(), i("PRC_NO"), new_no)
    for k, v in new_vals.items():
        lyr.changeAttributeValue(f.id(), i(k), v)
    if holder is not None:
        lyr.changeAttributeValue(holder.id(), i("PRC_NO"), old)
        for k, v in old_vals.items():
            lyr.changeAttributeValue(holder.id(), i(k), v)
    lyr.endEditCommand()
    _blocks_follow(ws, P.brgy_key(f), {old: new_no, new_no: old} if holder is not None else {old: new_no})
    return {"changed": True, "precinct": new_no, "swapped_with": old if holder is not None else None}


# ------------------------------------------------------------------------------------------ descriptions
def _dir(c, p):
    ang = math.degrees(math.atan2(p.y() - c.y(), p.x() - c.x()))
    return DIRS[int(((90 - ang) % 360 + 22.5) // 45) % 8]


def describe(ws, brgy, step_m=12.0, near_m=15.0, only=None):
    """COVERAGE for every precinct of `brgy` (or only the numbers in `only`): the roads (or neighbouring
    barangays/precincts) on each side. The others keep their text, which the EO may have corrected by hand."""
    only = locks.describable(ws, brgy, only)   # final precincts keep theirs (named ones: refused)
    lyr = _layer(ws)
    only = {_txt(n).upper() for n in only} if only else None
    tr = _metric(ws)

    def m(g):
        g = QgsGeometry(g)
        g.transform(tr)
        return g
    roads, idx = {}, QgsSpatialIndex()
    rl = ws.layers.get("roads")
    if rl is not None and rl.fields().indexOf("NAME") >= 0:
        for f in rl.getFeatures():
            name = _txt(f["NAME"])
            if name:
                g = m(f.geometry())
                ff = QgsFeature(f.id())
                ff.setGeometry(g)
                idx.addFeature(ff)
                roads[f.id()] = (name, g)
    mine = [f for f in lyr.getFeatures() if _txt(f["BRGY"]) == brgy]
    if not mine:
        raise ValueError(f"No precincts in {brgy}")
    geoms = {f.id(): m(f.geometry()) for f in mine}
    others = {_txt(b["BRGY"]): m(b.geometry()) for b in ws.barangays.getFeatures() if _txt(b["BRGY"]) != brgy}
    out = {}
    lyr.beginEditCommand(f"COMELEC Cagayan QGIS: territory descriptions of {brgy}")
    for f in mine:
        if only is not None and _txt(f["PRC_NO"]).upper() not in only:
            continue
        g = geoms[f.id()]
        c = g.centroid().asPoint()
        ring = g.convertToType(QgsWkbTypes.GeometryType.LineGeometry, True)
        n = max(int(ring.length() / step_m), 12)
        votes = {d: Counter() for d in DIRS}
        for k in range(n):
            pt = ring.interpolate(k * ring.length() / n)
            label = None
            for rid in idx.nearestNeighbor(pt.asPoint(), 3, near_m):
                name, rg = roads[rid]
                if rg.distance(pt) <= near_m:
                    label = name
                    break
            if label is None:
                nb = next((name for name, og in others.items() if og.distance(pt) < 3), None)
                if nb:
                    label = f"boundary with {nb}"
                else:
                    nf = next((o for o in mine if o.id() != f.id() and geoms[o.id()].distance(pt) < 2), None)
                    label = f"precinct {_txt(nf['PRC_NO'])}" if nf is not None else None
            if label:
                votes[_dir(c, pt.asPoint())][label] += 1
        seen, parts = set(), []
        for d in DIRS:
            names = [nm for nm, cnt in votes[d].most_common(3) if cnt >= 2 and nm not in seen]
            seen.update(names)
            if names:
                parts.append(f"{d}: {', '.join(names)}")
        text = ("; ".join(parts) or "see map")[:254]
        lyr.changeAttributeValue(f.id(), lyr.fields().indexOf("COVERAGE"), text)
        out[_txt(f["PRC_NO"])] = text
    lyr.endEditCommand()
    return out


def neighbours(ws, prc):
    """The precincts of the same barangay that share a boundary with `prc`: [(number, shared metres)], longest first."""
    f = find(ws, prc)
    out = []
    box = f.geometry().boundingBox()
    box.grow(box.width() * 0.01 + 1e-6)
    for g in ws.precincts.getFeatures(box):
        if g.id() == f.id() or P.brgy_key(g) != P.brgy_key(f):
            continue
        # drawn territories often overlap or miss by a hair: each outline inside a 1 m band of the other, the shorter
        shared = P.shared_length(ws, f, g)
        if shared >= 2.0:
            out.append((_txt(g["PRC_NO"]), round(shared)))
    return sorted(out, key=lambda x: -x[1])


def mark_checked(ws, prc, note=""):
    """Write "Checked on the ground <date>" into the precinct's remarks (an edit like any other: it still has to be
    saved) and record its stage, Territory checked, at once. Returns the remarks."""
    locks.check(ws, [prc])
    lyr = _layer(ws)
    f = find(ws, prc)
    old = _txt(f["REMARKS"])
    if old.startswith("Checked on the ground"):
        old = old.split(". ", 1)[1] if ". " in old else ""
    # the check is ONE sentence, so the next check replaces it whole (a ". " inside the note left a fragment)
    note = _txt(note).rstrip(".").replace(". ", "; ")
    text = f"Checked on the ground {datetime.date.today():%Y-%m-%d}{': ' + note if note else ''}. {old}".strip()
    lyr.beginEditCommand(f"COMELEC Cagayan QGIS: {_txt(f['PRC_NO'])} checked on the ground")
    lyr.changeAttributeValue(f.id(), lyr.fields().indexOf("REMARKS"), text[:254])
    lyr.endEditCommand()
    locks.set_stage(ws, f, locks.CHECKED, locks.GROUND, note)   # 1.4.0: its stage, held to its shape and POP values
    return text[:254]


# ------------------------------------------------------------------------------------------ merge
def _known_sum(feats, k):
    """Sum of a count field; None (unknown) when no precinct has it, not 0."""
    vals = [f[k] for f in feats if _txt(f[k]) != ""]
    return sum(_int(v) for v in vals) if vals else None


def _undrawn_row(no, pop):
    """The POP row of mother precinct `no` when it has no territory on the map (deleted by hand, or never drawn) but
    still its own voters. ValueError when the number is neither drawn nor such a POP precinct."""
    r = pop.rows.get(_txt(no).upper()) if pop else None
    if r is None or not pop_table.MOTHER.match(_txt(r.get("PRC_NO"))):
        raise ValueError(f"No precinct {no} in this workspace")
    if r.get("MERGED_INTO"):
        raise ValueError(f"{r['PRC_NO']} was merged into {r['MERGED_INTO']} earlier: it has no voters of its own left")
    return r


def merge_plan(ws, numbers, keep=None):
    """What merge_precincts would do, without doing it (the preview and the merge use the same numbers).
    A POP precinct with no territory on the map (deleted by hand, so Renumber waits for it) may be merged in by its
    number: its POP voters, established precincts and cluster join the survivor, which must be drawn; it brings no
    land. Those are m["undrawn"] (numbers) and m["undrawn_rows"] (their POP rows); m["feats"] are the drawn ones.
    A drawn precinct whose number is not in the POP kept in the workspace (the POP dropped it: Needs your attention's
    "merge it into a neighbour, or delete it") brings its land only: no established precinct, voters or cluster, so
    the survivor and the stored POP gain nothing for it (beta9 round 4). Those are m["land_only"]. Such a precinct
    takes the others in only when none of them is in the POP. m["counted"]: something joins the survivor's POP values
    (when not, merge_precincts leaves them and the stored POP exactly as they are)."""
    drawn = {_txt(f["PRC_NO"]).upper() for f in ws.precincts.getFeatures()}
    pop = pop_table.load(ws.gpkg)
    feats, rows = [], {}
    for n in numbers:
        if isinstance(n, QgsFeature) or _txt(n).upper() in drawn:
            feats.append(find(ws, n))
        else:
            r = _undrawn_row(n, pop)
            rows[r["PRC_NO"]] = r
    feats = list({f.id(): f for f in feats}.values())   # a number given twice counts once
    rows = sorted(rows.values(), key=lambda r: r["PRC_NO"])
    if len(feats) + len(rows) < 2:
        raise ValueError("Choose two or more precincts to merge")
    if not feats:
        raise ValueError(f"{' and '.join(r['PRC_NO'] for r in rows)} are not drawn on the map: merge them into a "
                         "precinct that is drawn")
    keys = {P.brgy_key(f) for f in feats} | {pop_table._key(r.get("BRGY_CODE"), r.get("BRGY")) for r in rows}
    if len(keys) > 1:
        raise ValueError("Precincts of different barangays cannot be merged (a precinct lies in one barangay)")
    feats.sort(key=lambda f: P.mother_number(f["PRC_NO"]) or 10 ** 6)

    def land_only(f):
        no = _txt(f["PRC_NO"]).upper()
        return bool(pop) and bool(pop_table.MOTHER.match(no)) and no not in pop.rows

    in_pop = [f for f in feats if not land_only(f)]
    if keep is not None and any(r["PRC_NO"] == _txt(keep).upper() for r in rows):
        raise ValueError(f"{_txt(keep).upper()} is not drawn on the map, so it cannot take the others in: merge it "
                         f"into a precinct that is drawn, e.g. merge {_txt(keep).upper()} into "
                         f"{_txt((in_pop or feats)[0]['PRC_NO'])}")
    if keep is not None and not any(_txt(f["PRC_NO"]).upper() == _txt(keep).upper() for f in feats):
        raise ValueError(f"{keep} is not one of the precincts being merged")
    # the lowest number stays; a number the POP no longer has never takes in one it has
    surv = next((f for f in feats if keep and _txt(f["PRC_NO"]).upper() == _txt(keep).upper()), (in_pop or feats)[0])
    others = [f for f in feats if f.id() != surv.id()]
    if land_only(surv) and (in_pop or rows):
        no = _txt(surv["PRC_NO"])
        into = _txt((in_pop or feats)[0]["PRC_NO"]) if in_pop else "a precinct that is"
        raise ValueError(f"{no} is not in the POP, so it cannot take the others in: merge it into a precinct that is, "
                         f"e.g. merge {no} into {into}")
    lone = sorted(_txt(f["PRC_NO"]) for f in others if land_only(f))   # their land only
    counted = [f for f in others if not land_only(f)]
    geom = _polygons(QgsGeometry.unaryUnion([f.geometry() for f in feats]).makeValid())
    geom.convertToMultiType()
    n = P.mother_number(surv["PRC_NO"])
    if n is None:
        raise ValueError(f"{_txt(surv['PRC_NO'])} is not a mother precinct number: it cannot take the others in")
    est = [f"{n:04d}A"] + P.split_list(surv["SPIN_OFFS"])
    joining = sorted(counted + rows, key=lambda x: P.mother_number(x["PRC_NO"]) or 10 ** 6)   # drawn or not: by number
    for x in joining:
        est += [_txt(x["PRC_NO"])] + P.split_list(x["SPIN_OFFS"])
    if len(est) > len(LETTERS):
        raise ValueError(f"{len(est)} established precincts cannot share one number (A-Z)")
    # nothing joins the counts (land only): the survivor's spin-offs stay exactly as they are, none renamed
    spin = [f"{n:04d}{LETTERS[i]}" for i in range(1, len(est))] if joining else est[1:]
    cps = sorted({c for x in [surv] + counted + rows for c in P.split_list(x["CP_NO"])}, key=lambda c: (len(c), c))
    tot = {k: _known_sum([surv] + counted + rows, k) for k in ("TOT_RV", "MALE_REG", "FEMALE_REG")}
    return {"feats": feats, "survivor": surv, "others": others, "geom": geom, "established": est, "spin_offs": spin,
            "cps": cps, "totals": tot, "gone": sorted(_txt(x["PRC_NO"]) for x in others + rows),
            "parts": _parts(geom), "renamed": dict(zip(est[1:], spin)), "brgy": _txt(surv["BRGY"]),
            "undrawn": [r["PRC_NO"] for r in rows], "undrawn_rows": rows, "land_only": lone, "counted": bool(joining)}


def merge_precincts(ws, numbers, keep=None):
    locks.check(ws, numbers)                  # every precinct merged (a delete is a merge)
    lyr = _layer(ws)
    m = merge_plan(ws, numbers, keep)
    feats, surv, others, geom, est, spin, cps, tot = (m[k] for k in ("feats", "survivor", "others", "geom",
                                                                     "established", "spin_offs", "cps", "totals"))
    gone = set(m["gone"])
    bare = (f" {', '.join(m['undrawn'])} had no territory on the map: {'its' if len(m['undrawn']) == 1 else 'their'}"
            " POP voters only." if m["undrawn"] else "")
    lone = m["land_only"]
    land = (f" {', '.join(lone)} {'is' if len(lone) == 1 else 'are'} not in the POP: "
            f"{'its' if len(lone) == 1 else 'their'} land only." if lone else "")
    note = (f"{datetime.date.today():%Y-%m-%d}: merged {', '.join(sorted(gone))} into {_txt(surv['PRC_NO'])}"
            + (f" (established {', '.join(est)} -> {', '.join([est[0]] + spin)})" if m["counted"] else "")
            + f".{bare}{land} {REWRITE_NOTE}")
    i = lyr.fields().indexOf
    lyr.beginEditCommand(f"COMELEC Cagayan QGIS: merge {', '.join(_txt(f['PRC_NO']) for f in feats)}")
    lyr.changeGeometry(surv.id(), geom)
    counts = {"SPIN_OFFS": ", ".join(spin) or None, "CP_NO": ", ".join(cps) or None, **tot} if m["counted"] else {}
    for k, v in {**counts, "REMARKS": (note + " " + _txt(surv["REMARKS"]))[:254]}.items():
        lyr.changeAttributeValue(surv.id(), i(k), v)
    for f in others:
        lyr.deleteFeature(f.id())
    lyr.endEditCommand()
    _blocks_follow(ws, P.brgy_key(surv), {g: _txt(surv["PRC_NO"]) for g in gone}, rebuild=[_txt(surv["PRC_NO"])])
    if not lyr.commitChanges(False):
        raise RuntimeError(f"Saving failed: {lyr.commitErrors()}")
    lyr.reload()                                           # QGIS 4 + GDAL: make sure the save reaches the file
    pop = pop_table.load(ws.gpkg)
    if pop:
        rows = [dict(r) for r in pop.rows.values()]
        for r in rows:
            if r["PRC_NO"] == _txt(surv["PRC_NO"]):
                if m["counted"]:            # land only: the survivor's POP row stays exactly as it is
                    r.update(SPIN_OFFS=", ".join(spin) or None, CP_NO=", ".join(cps) or None, **tot)
            elif r["PRC_NO"] in gone:
                # Kept, not deleted: the number stays the barangay's and is free for its next new precinct. It has
                # no voters now (they are counted in the survivor), so nothing is counted twice.
                r.update(MERGED_INTO=_txt(surv["PRC_NO"]), SPIN_OFFS=None, CP_NO=None, TOT_RV=None, MALE_REG=None,
                         FEMALE_REG=None)
            elif r.get("MERGED_INTO") in gone:   # merged earlier into a precinct merged now: follow it
                r["MERGED_INTO"] = _txt(surv["PRC_NO"])
        pop_table.store(ws.gpkg, rows)
        try:   # provenance only: the POP is still the imported file's, so step 3 keeps its name (pop_import.trusted)
            from . import pop_import
            pop_import.follow_merge(ws.gpkg, pop)
        except Exception:  # noqa: BLE001 - never fails a merge
            pass   # nosec B110
    P.recompute_totals(ws)
    return {"survivor": _txt(surv["PRC_NO"]), "spin_offs": spin, "voters": tot["TOT_RV"], "parts": _parts(geom),
            "merged": sorted(gone)}


def delete_alone(ws, number):
    """Delete a drawn precinct that nothing takes in: its number is not in the stored POP and it has no neighbouring
    precinct in its barangay (quick._plan_delete_alone, review4 Low 3). Its land is left with no precinct; nothing
    else changes (no other precinct, and the stored POP has no row for it). In a barangay built from street blocks
    its blocks are numbered by their precincts, so it is refused there: stop using the blocks first."""
    locks.check(ws, [number])
    f = find(ws, number)
    if _blocks_of(ws, P.brgy_key(f)):
        raise ValueError(blocks_refusal(f))
    lyr = _layer(ws)
    lyr.beginEditCommand(f"COMELEC Cagayan QGIS: delete {_txt(f['PRC_NO'])}")
    lyr.deleteFeature(f.id())
    lyr.endEditCommand()
    if not lyr.commitChanges(False):
        raise RuntimeError(f"Saving failed: {lyr.commitErrors()}")
    lyr.reload()                                           # QGIS 4 + GDAL: make sure the save reaches the file
    P.recompute_totals(ws)
    return _txt(f["PRC_NO"])


def blocks_refusal(f):
    """Why delete_alone refuses precinct `f`: its barangay is built from street blocks. The preview says the same up
    front (quick._plan_delete_alone, review5 Low 4)."""
    return (f"{_txt(f['BRGY'])} is built from street blocks: stop using them first (2 Draw, Street blocks, Turn off), "
            f"then delete {_txt(f['PRC_NO'])}")


# ------------------------------------------------------------------------------------------ street blocks (phase 2)
def _blocks_of(ws, key):
    """The blocks module when this barangay is built from street blocks (blocks.py), else None: every barangay of a
    workspace without blocks takes the drawn-shape paths above, exactly as before."""
    from . import blocks
    return blocks if blocks.uses_blocks(ws, key) else None


def _blocks_follow(ws, key, mapping, rebuild=()):
    """In a barangay built from street blocks, the blocks take the precincts' new numbers (merge: {gone: survivor};
    renumber: {old: new}), and the precincts in `rebuild` become their blocks joined again (same edit buffer)."""
    blocks = _blocks_of(ws, key)
    if blocks:
        blocks.renumber(ws, key, mapping)
        if rebuild:
            blocks.rebuild(ws, key, only=rebuild)


# ------------------------------------------------------------------------------------------ the update (1.4.0)
def _pop_row(pop, no):
    r = pop.rows.get(_txt(no).upper())
    return r if r and not r.get("MERGED_INTO") else None


def from_one(ws, new_no, src_no, share=None):
    """"From one precinct" (1.4.0, the update in EO mode): a POP precinct that is not drawn yet (`new_no`, a number of
    the POP kept in the workspace, in the same barangay) gets its territory out of precinct `src_no`.
    The land is shared by POP voters, the new precinct's against those `src_no` keeps, along the streets where there
    are roads (as Start a town divides a barangay: territories); `share` (above 0, below 1) gives the new precinct that
    part of the land instead (the first piece of "From several precincts": then Give land from the others). A source
    with no POP voters of its own (a number the POP dropped, e.g. one it renumbered) gives its whole territory: it takes
    the new number and the new number's POP values. One edit command (the add-on's: the EO-mode guard keeps it), then
    saved; the number guard fills the new precinct's POP values. Returns {"new", "from", "whole", "share_pct",
    "m2_new", "m2_from"}. Raises ValueError in plain words (locks.Locked for a final precinct)."""
    from . import territories as T
    locks.check(ws, [src_no])
    new_no = _txt(new_no).upper()
    src = find(ws, src_no)
    src_no = _txt(src["PRC_NO"]).upper()
    pop = pop_table.load(ws.gpkg)
    row = _pop_row(pop, new_no)
    if row is None:
        raise ValueError(f"{new_no} is not a precinct of the POP kept in this workspace: import the POP first")
    key = P.brgy_key(src)
    if pop_table._key(row.get("BRGY_CODE"), row.get("BRGY")) != key:
        raise ValueError(f"The POP puts {new_no} in {row.get('BRGY') or '-'}, not in {_txt(src['BRGY'])}")
    if any(_txt(f["PRC_NO"]).upper() == new_no for f in ws.precincts.getFeatures()):
        raise ValueError(f"{new_no} is already drawn")
    if share is not None and not 0.0 < float(share) < 1.0:
        raise ValueError("The new precinct's part of the land must be more than none and less than all of it")
    rv_new = _int(row.get("TOT_RV"))
    src_row = _pop_row(pop, src_no)
    rv_src = _int(src_row.get("TOT_RV")) if src_row else 0
    lyr = _layer(ws)
    i = lyr.fields().indexOf
    if src_row is None and share is None:      # nothing of its own left: the new number takes the whole territory
        vals = pop.values(new_no)
        lyr.beginEditCommand(f"COMELEC Cagayan QGIS: {new_no} takes the territory of {src_no}")
        lyr.changeAttributeValue(src.id(), i("PRC_NO"), new_no)
        for k in pop_table.FILL_FIELDS:
            if i(k) >= 0:
                lyr.changeAttributeValue(src.id(), i(k), vals.get(k))
        lyr.endEditCommand()
        _save(lyr)
        m2 = round(_m2(ws, src.geometry()))
        return {"new": new_no, "from": src_no, "whole": True, "share_pct": 100.0, "m2_new": m2, "m2_from": 0}
    w_new, w_src = (round(1000 * float(share)), round(1000 * (1 - float(share)))) if share is not None else \
        (max(rv_new, 1), max(rv_src, 1))
    # two size classes (n_est), so the divider never swaps the two numbers between the pieces (_renumber_nw_se)
    groups = {src_no: {"rv": w_src, "n_est": 2}, new_no: {"rv": w_new, "n_est": 1}}
    plan = T._plan(ws, src, key, _txt(src["BRGY"]), groups)
    terr = plan.get("territories") or {}
    if new_no not in terr or src_no not in terr:
        raise ValueError(f"{src_no} could not be divided for {new_no} ({plan.get('reason') or 'no division found'}). "
                         f"Give {new_no} its land from several precincts instead")
    g_new, g_src = QgsGeometry(terr[new_no]), QgsGeometry(terr[src_no])
    g_new.convertToMultiType()
    g_src.convertToMultiType()
    f = QgsFeature(lyr.fields())
    for k, *_ in schema.ADMIN + schema.BRGY:   # where it is: the source's region, town and barangay
        if i(k) >= 0:
            f[k] = src[k]
    f["PRC_NO"] = new_no
    f.setGeometry(g_new)
    lyr.beginEditCommand(f"COMELEC Cagayan QGIS: {new_no} from {src_no}")
    lyr.changeGeometry(src.id(), g_src)
    lyr.addFeature(f)          # the number guard fills its POP values (precincts.attach_number_guard)
    lyr.endEditCommand()
    _save(lyr)
    return {"new": new_no, "from": src_no, "whole": False,
            "share_pct": round(100.0 * w_new / (w_new + w_src), 1),
            "m2_new": round(_m2(ws, g_new)), "m2_from": round(_m2(ws, g_src))}


def land_to_one(ws, gone_no, to_no):
    """A precinct the POP dropped (`gone_no`: drawn, and not a precinct of the POP kept in the workspace) gives all
    its land to one neighbour of its barangay (`to_no`) and goes (1.4.0): merge_precincts' land-only merge, so the
    neighbour and the stored POP gain no voters for it. Returns merge_precincts' result."""
    pop = pop_table.load(ws.gpkg)
    gone = find(ws, gone_no)
    gone_no = _txt(gone["PRC_NO"]).upper()
    if _pop_row(pop, gone_no) is not None:
        raise ValueError(f"{gone_no} is still in the POP, with its voters: only a precinct the POP dropped gives its "
                         "land this way")
    to = find(ws, to_no)
    if P.brgy_key(to) != P.brgy_key(gone):
        raise ValueError(f"{_txt(to['PRC_NO'])} is not in {_txt(gone['BRGY'])}: its land goes to a precinct of the "
                         "same barangay")
    return merge_precincts(ws, [to, gone], keep=_txt(to["PRC_NO"]))


def _save(lyr):
    if not lyr.commitChanges(False):
        raise RuntimeError(f"Saving failed: {lyr.commitErrors()}")
    lyr.reload()                                           # QGIS 4 + GDAL: make sure the save reaches the file
