"""COMELEC rule checks for a precinct map. Each issue cites where the rule comes from.

Areas and tolerances are computed in the workspace's local UTM zone (metres), even
though the data is stored in EPSG:4326.
"""
import collections
import datetime
import hashlib
import html
import math
import re
import traceback

from qgis.core import (Qgis, QgsApplication, QgsCoordinateTransform, QgsFeature, QgsGeometry, QgsMessageLog,
                       QgsPointXY, QgsProcessing, QgsProcessingContext, QgsProcessingFeedback, QgsProject,
                       QgsSpatialIndex, QgsVectorLayer, QgsWkbTypes)
from qgis.PyQt.QtGui import QColor

from . import pop_table, schema
from .compat import log_text
from .precincts import _txt, brgy_key, mother_number, propose_renumbering, split_list

ERROR, WARNING, INFO = "Error", "Warning", "Info"
SEV_ORDER = {ERROR: 0, WARNING: 1, INFO: 2}

REFS = {
    "geometry": "Valid polygons are needed for every other check",
    "every_brgy": "RA 8189 s.6: every barangay shall have at least one precinct",
    "number": "RA 8189 s.5: permanent numbering, Arabic numeral + letter; mother = A",
    "duplicate": "RA 8189 s.5: each precinct has its own permanent number",
    "sequence": "COMELEC Min. Res. No. 24-0354 (May 30, 2024): 0001A in the first barangay, then consecutive",
    "inside_brgy": "A precinct is a subdivision of one barangay (RA 8189 s.6; BP 881 s.149)",
    "overlap": "RA 8189 s.3 & s.4: each residence belongs to exactly one precinct",
    "gap": "RA 8189 s.4: every resident must fall in a precinct territory shown on the precinct maps",
    "coverage_edge": "RA 8189 s.3 & s.4: neighbouring precincts share one boundary, so each residence is in exactly "
                     "one precinct",
    "contiguous": "RA 8189 s.6: contiguous and compact territory (islands excepted, s.6(a)(2))",
    "compact": "RA 8189 s.6: compact territory",
    "voters": "RA 8189 s.6: no more than 200 voters per established precinct; spin-off when reached",
    "cluster": "Clustering resolution for the election (limit set in COMELEC Cagayan QGIS)",
    "voting_center": "BP 881 s.154: polling place within the precinct territory, as central as possible",
    "coverage": "RA 8189 s.3: precinct map stated in streets, street blocks or sitios",
    "pop": "Project of Precincts: one territory for each mother precinct of the barangay in the POP",
    "pop_vc": "Project of Precincts: each precinct votes at the voting center the POP gives it; the map and the POP "
              "must agree",
    "pop_values": "Project of Precincts: a precinct's voters, spin-offs and clusters are the POP's; they change only "
                  "through Import POP",
}
# 1.4.0: the POP's values a precinct of the map must carry as the stored POP gives them (the voting center: pop_vc)
POP_VALUE_WORDS = {"TOT_RV": "voters", "MALE_REG": "male voters", "FEMALE_REG": "female voters",
                   "SPIN_OFFS": "spin-offs", "CP_NO": "clustered numbers"}


def _pop_differs(k, have, want):
    if k in ("SPIN_OFFS", "CP_NO"):
        return sorted(split_list(have)) != sorted(split_list(want))
    try:
        return int(have) != int(want)
    except (TypeError, ValueError):
        return _txt(have) != _txt(want)

# QGIS's own coverage check (item #4): neighbouring precincts of a barangay must meet on exactly the same line
COVERAGE_ALG = "native:coveragevalidate"   # QGIS 3.36+ with GEOS 3.12+; skipped quietly where it is missing
GAP_WIDTH_M = 1.0      # gaps narrower than this are findings too (the algorithm's GAP_WIDTH), in metres
COVERAGE_MIN_M = 0.01   # boundaries closer than 1 cm meet: the rest is rounding in the stored coordinates, not land
COVERAGE_MIN_M2 = 0.01  # a finding has at least this much land in two precincts, or in none, inside the barangay
_COVERAGE_SEEN = collections.OrderedDict()   # a barangay's precincts as they were -> its findings (newest last)
_COVERAGE_KEEP = 512


class Issue:
    """key: the barangay's key (precincts.brgy_key: PSGC code, else name) where it is known for certain, so a caller
    (the barangay atlas) need not match `brgy`, which may be the POP's spelling. None when not set."""
    __slots__ = ("severity", "rule", "brgy", "precinct", "message", "geometry", "key")

    def __init__(self, severity, rule, brgy, precinct, message, geometry=None, key=None):
        self.severity, self.rule, self.brgy, self.precinct = severity, rule, brgy, precinct
        self.message, self.geometry, self.key = message, geometry, key

    @property
    def reference(self):
        return REFS.get(self.rule, "")


def run_checks(ws, max_voters=200, max_cp_voters=0, gap_tol_m2=25.0, overlap_tol_m2=1.0,
               outside_tol_m2=25.0, compact_min=0.12, list_unmapped=True, gap_width_m=GAP_WIDTH_M,
               coverage_brgy=None):
    """Every rule on the workspace. gap_width_m: QGIS's coverage check also finds gaps narrower than this (metres);
    None leaves that check out. coverage_brgy: run that check in this barangay only (a command, which looks at the
    one barangay it changed: a cold cache then never costs a whole town's check)."""
    issues = []
    to_m = QgsCoordinateTransform(ws.crs, ws.measure_crs, QgsProject.instance())

    def metric(g):
        g = QgsGeometry(g)
        g.transform(to_m)
        return g

    def add(sev, rule, brgy, prc, msg, geom=None, key=None):
        issues.append(Issue(sev, rule, brgy, prc, msg, geom, key))

    brgys = {}
    for b in ws.barangays.getFeatures():
        brgys[brgy_key(b)] = (b, metric(b.geometry()).makeValid())

    precs = []
    for p in ws.precincts.getFeatures():
        g = p.geometry()
        name, brgy = _txt(p["PRC_NO"]).upper(), _txt(p["BRGY"])
        if g.isEmpty():
            add(ERROR, "geometry", brgy, name, "Precinct has no shape", None)
            continue
        if not g.isGeosValid():
            add(ERROR, "geometry", brgy, name, "Invalid polygon (self-intersection). Use Vector > Geometry Tools "
                "> Check Validity or the Vertex tool to fix it.", g)
        precs.append((p, metric(g).makeValid()))

    # --- numbering ------------------------------------------------------------------------
    seen = {}
    for p, _ in precs:
        no, brgy = _txt(p["PRC_NO"]).upper(), _txt(p["BRGY"])
        if not no:
            add(ERROR, "number", brgy, "", "Precinct without a number", p.geometry())
        elif not re.match(schema.MOTHER_RE, no):
            add(ERROR, "number", brgy, no, f"'{no}' is not a mother/original precinct number (e.g. 0001A). "
                "Spin-offs (B, C ...) share the mother's territory: list them in 'Spin-off precincts'.",
                p.geometry())
        else:
            seen.setdefault(no, []).append(p)
        for s in split_list(p["SPIN_OFFS"]):
            if no[:4].isdigit() and not (s[:4] == no[:4] and re.match(r"^\d{4}[B-Z]$", s)):
                add(WARNING, "number", brgy, no, f"Spin-off '{s}' does not belong to mother precinct {no}",
                    p.geometry())
    for no, feats in seen.items():
        if len(feats) > 1:
            for p in feats:
                add(ERROR, "duplicate", _txt(p["BRGY"]), no, f"Precinct number {no} is used {len(feats)} times",
                    p.geometry())
    pop = pop_table.load(ws.gpkg)
    if pop:  # the POP's own numbers are the reference: check against them, not a fresh sequence
        drawn = {}
        for p, _ in precs:
            no, key, n = _txt(p["PRC_NO"]).upper(), brgy_key(p), mother_number(p["PRC_NO"])
            if n is None:
                continue
            drawn.setdefault(key, set()).add(n)
            if n in pop.merged and n in pop.numbers(key):
                add(INFO, "pop", _txt(p["BRGY"]), no, f"{no} is a new precinct on a number merged into "
                    f"{pop.merged[n]} earlier: it has no POP voters yet (they are counted in {pop.merged[n]})",
                    p.geometry())
            if n not in pop.numbers(key):
                owner = pop.owner(n)
                where = f" (in the POP it belongs to {pop.names[owner]})" if owner else ""
                own = pop.numbers(key)
                add(WARNING, "pop", _txt(p["BRGY"]), no, f"{no} is not a POP precinct of this barangay{where}. "
                    + (f"Its POP precincts are {pop_table.ranges(own)}." if own else "The POP has none here."),
                    p.geometry())
        for p, _ in precs:   # 1.4.0: the map carries the stored POP's values (they change only through Import POP)
            no = _txt(p["PRC_NO"]).upper()
            r = pop.rows.get(no)
            if not r or r.get("MERGED_INTO") or pop_table._key(r.get("BRGY_CODE"), r.get("BRGY")) != brgy_key(p):
                continue
            want = pop.values(no)
            diff = [w for k, w in POP_VALUE_WORDS.items() if k in want and k in p.fields().names()
                    and _pop_differs(k, p[k], want[k])]
            if diff:
                add(WARNING, "pop_values", _txt(p["BRGY"]), no, f"Its {', '.join(diff)} differ from the POP kept in "
                    "this workspace. The POP's values change only through Import POP (step 3): import the POP "
                    "again to put them back", p.geometry())
        for key in pop.by_brgy:
            nums = pop.active(key)
            missing = [n for n in nums if n not in drawn.get(key, set())]
            if missing and key in brgys:
                add(WARNING, "pop", pop.names[key], "", f"{len(nums) - len(missing)} of {len(nums)} POP precincts "
                    f"drawn. Still to draw: {pop_table.ranges(missing)}", brgys[key][0].geometry(), key=key)
    elif not any(i.rule in ("number", "duplicate") and i.severity == ERROR for i in issues):
        for row in propose_renumbering(ws):
            if row["changed"] and row["old"] != row["new"]:
                g = ws.precincts.getFeature(row["fid"]).geometry()
                add(WARNING, "sequence", row["brgy"], row["old"],
                    f"Expected {row['new']} by barangay order. Use 'Renumber precincts' to fix all at once.", g)

    # --- territory ------------------------------------------------------------------------
    by_brgy = {}
    for p, mg in precs:
        by_brgy.setdefault(brgy_key(p), []).append((p, mg))
    unmapped = [b for key, (b, _bg) in brgys.items() if key not in by_brgy]
    if list_unmapped:
        for b in unmapped:
            add(ERROR, "every_brgy", _txt(b["BRGY"]), "", "Barangay has no precinct yet", b.geometry())
    elif unmapped:
        add(INFO, "every_brgy", "", "", f"{len(unmapped)} of {len(brgys)} barangays have no precincts yet "
            "(tick 'List every barangay ...' to see them)", None)
    for p, mg in precs:
        no, key = _txt(p["PRC_NO"]).upper(), brgy_key(p)
        if key not in brgys:
            add(ERROR, "inside_brgy", _txt(p["BRGY"]), no, "Precinct is not inside any barangay of this "
                "city/municipality", p.geometry())
            continue
        outside = mg.difference(brgys[key][1]).area()
        if outside > outside_tol_m2:
            add(ERROR, "inside_brgy", _txt(p["BRGY"]), no,
                f"{outside:,.0f} m² of this precinct lies outside Barangay {_txt(p['BRGY'])}", p.geometry())

    index = QgsSpatialIndex()
    for i, (p, mg) in enumerate(precs):
        f = QgsFeature(i)
        f.setGeometry(mg)
        index.addFeature(f)
    for i, (p, mg) in enumerate(precs):
        for j in index.intersects(mg.boundingBox()):
            if j <= i:
                continue
            area = mg.intersection(precs[j][1]).area()
            if area > overlap_tol_m2:
                a, b2 = _txt(p["PRC_NO"]), _txt(precs[j][0]["PRC_NO"])
                inter = p.geometry().intersection(precs[j][0].geometry())
                add(ERROR, "overlap", _txt(p["BRGY"]), f"{a} / {b2}", f"Precincts {a} and {b2} overlap by "
                    f"{area:,.0f} m²", inter if not inter.isEmpty() else p.geometry())

    for key, items in by_brgy.items():
        if key not in brgys:
            continue
        b, bg = brgys[key]
        gap = bg.difference(QgsGeometry.unaryUnion([mg for _, mg in items]))
        if gap.area() > gap_tol_m2:
            back = QgsGeometry(gap)
            back.transform(to_m, QgsCoordinateTransform.TransformDirection.ReverseTransform)
            add(WARNING, "gap", _txt(b["BRGY"]), "", f"{gap.area():,.0f} m² of the barangay is not in any precinct",
                back)

    if gap_width_m is not None:   # hairline gaps and slivers along shared boundaries (item #4)
        issues.extend(coverage_issues(ws, by_brgy, brgys, gap_width_m, only=coverage_brgy))

    for p, mg in precs:
        no, brgy = _txt(p["PRC_NO"]).upper(), _txt(p["BRGY"])
        parts = [g for g in mg.asGeometryCollection() if g.area() > gap_tol_m2] if mg.isMultipart() else [mg]
        if len(parts) > 1 and not _txt(p["PRC_TYPE"]).startswith("Island"):
            add(WARNING, "contiguous", brgy, no, f"Territory is in {len(parts)} separate pieces. Join them, or set "
                "Type to 'Island' if they are islands.", p.geometry())
        per = mg.length()
        if per > 0:
            pp = 4 * math.pi * mg.area() / (per * per)
            if pp < compact_min:
                add(INFO, "compact", brgy, no, f"Very elongated or irregular shape (compactness {pp:.2f})",
                    p.geometry())

    # --- voters -----------------------------------------------------------------------------
    cp_totals = {}
    for p, _ in precs:
        no, brgy = _txt(p["PRC_NO"]).upper(), _txt(p["BRGY"])
        rv = p["TOT_RV"]
        rv = int(rv) if rv not in (None, "") and str(rv) != "NULL" else None
        n_est = 1 + len(split_list(p["SPIN_OFFS"]))
        if rv and max_voters and rv / n_est > max_voters:
            add(WARNING, "voters", brgy, no, f"{rv} voters in {n_est} established precinct(s) = "
                f"{rv / n_est:.0f} each, above {max_voters}. A spin-off precinct is due.", p.geometry())
        cps = split_list(p["CP_NO"])
        if rv and len(cps) == 1:
            cp_totals.setdefault(cps[0], [0, []])
            cp_totals[cps[0]][0] += rv
            cp_totals[cps[0]][1].append(p)
    if max_cp_voters:
        for cp, (rv, feats) in cp_totals.items():
            if rv > max_cp_voters:
                for p in feats:
                    add(WARNING, "cluster", _txt(p["BRGY"]), _txt(p["PRC_NO"]),
                        f"Clustered precinct {cp} has {rv} voters, above the limit of {max_cp_voters}", p.geometry())

    # --- voting centers & coverage ------------------------------------------------------------
    # A precinct may vote at any voting center of the EO's area (voting_centers.py): Linao East's precincts vote at a
    # school that stands in Linao Norte; a big barangay has two or more voting centers.
    from . import voting_centers as VCS
    cat = VCS.Catalog(ws)
    for v in ws.voting_centers.getFeatures():
        name = _txt(v["VC_NAME"]).upper()
        if not name:
            add(WARNING, "voting_center", _txt(v["BRGY"]), "", "Voting center without a name", v.geometry(),
                key=brgy_key(v))
            continue
        if brgy_key(v) not in brgys:
            add(WARNING, "voting_center", _txt(v["BRGY"]), "", f"Voting center {v['VC_NAME']} is outside the "
                "barangays of this city/municipality", v.geometry(), key=brgy_key(v))
    for p, mg in precs:
        no, brgy = _txt(p["PRC_NO"]).upper(), _txt(p["BRGY"])
        if not _txt(p["COVERAGE"]):
            add(WARNING, "coverage", brgy, no, "Territory description is empty (list the streets, blocks, "
                "sitios or puroks)", p.geometry())
        vc_name = _txt(p["VC_NAME"])
        pop_vc = cat.pop_vc(no)
        if not vc_name:
            add(WARNING, "voting_center", brgy, no, "No voting center assigned"
                + (f" (the POP says {pop_vc})" if pop_vc else ""), p.geometry(), key=brgy_key(p))
            continue
        state, v = cat.resolve(vc_name, brgy_key(p))
        if state == "missing":
            add(WARNING, "voting_center", brgy, no, f"Voting center '{vc_name}' is not on the map and not in the POP: "
                "add its point where it stands, or choose another (right-click the precinct › Change voting "
                "center...)", p.geometry(), key=brgy_key(p))
        elif state == "pop_only":
            add(WARNING, "voting_center", brgy, no, f"Voting center '{vc_name}' (in the POP) has no point on the map "
                "yet: add it where it stands", p.geometry(), key=brgy_key(p))
        elif state == "ambiguous":
            add(WARNING, "voting_center", brgy, no, f"{len(v)} voting centers are named '{vc_name}' (in "
                f"{', '.join(sorted({x['brgy'] for x in v}))}): give each its own name, so it is clear where "
                f"{no} votes", p.geometry(), key=brgy_key(p))
        elif v["key"] != brgy_key(p):
            add(INFO, "voting_center", brgy, no, f"Votes at {VCS.short(vc_name)}, which stands in {v['brgy']} "
                f"(outside {brgy})", v["geometry"], key=brgy_key(p))
        elif not p.geometry().contains(v["geometry"]):
            add(INFO, "voting_center", brgy, no, f"{vc_name} is outside this precinct's own territory "
                "(normal when one school serves several precincts)", v["geometry"], key=brgy_key(p))
        if pop_vc and VCS.norm(pop_vc) != VCS.norm(vc_name):
            add(WARNING, "pop_vc", brgy, no, f"THE MAP AND THE POP DISAGREE: {no} votes at {vc_name} on the map, "
                f"but the POP says {pop_vc}. Correct the POP and import it again, or set the map back "
                "(right-click the precinct › Change voting center...)", p.geometry(), key=brgy_key(p))
        own = set(split_list(p["SPIN_OFFS"]))
        for spin, d in sorted(cat.spins(no).items()):
            if spin not in own:
                continue
            add(INFO, "voting_center", brgy, no, f"Spin-off {spin} votes at {d['vc']} (the POP), not at "
                f"{VCS.short(vc_name)}", p.geometry(), key=brgy_key(p))
            if cat.resolve(d["vc"], brgy_key(p))[0] != "ok":
                add(WARNING, "voting_center", brgy, no, f"Voting center '{d['vc']}' of spin-off {spin} has no "
                    "point on the map yet: add it where it stands", p.geometry(), key=brgy_key(p))

    _locked_changed(ws, add)
    issues.sort(key=lambda i: (SEV_ORDER[i.severity], i.brgy or "", i.precinct or "", i.rule))
    return issues


def coverage_algorithm():
    """QGIS's coverage check (a new copy for one run), or None where this QGIS does not have it (QGIS before 3.36, or
    built with GEOS older than 3.12): the rule is then left out without a message."""
    try:
        reg = QgsApplication.processingRegistry()
        if reg is None or reg.algorithmById(COVERAGE_ALG) is None:
            return None
        return reg.createAlgorithmById(COVERAGE_ALG)
    except Exception:  # noqa: BLE001 - a missing or broken Processing never stops the other checks
        return None


def _polygonal(g):
    """The polygon parts of a geometry made valid, as one multipolygon; None when it has none."""
    if g is None or g.isEmpty():
        return None
    if g.type() == QgsWkbTypes.GeometryType.PolygonGeometry:
        out = QgsGeometry(g)
    else:
        parts = [x for x in g.asGeometryCollection() if x.type() == QgsWkbTypes.GeometryType.PolygonGeometry]
        if not parts:
            return None
        out = QgsGeometry.collectGeometry(parts)
    out.convertToMultiType()
    return out


def invalid_edges(polygons, crs, gap_width_m=GAP_WIDTH_M):
    """Run QGIS's coverage check (native:coveragevalidate) on the polygons of one barangay, in a metric `crs`. Returns
    the lines where neighbouring polygons do not meet exactly (overlaps, edges that do not match, gaps narrower than
    gap_width_m); [] when they all match; None when the check is missing or could not run."""
    alg = coverage_algorithm()
    if alg is None:
        return None
    lyr = QgsVectorLayer("MultiPolygon", "coverage", "memory")
    lyr.setCrs(crs)
    feats = []
    for g in polygons:
        f = QgsFeature(lyr.fields())
        f.setGeometry(g)
        feats.append(f)
    lyr.dataProvider().addFeatures(feats)
    ctx = QgsProcessingContext()
    res, ok = alg.run({"INPUT": lyr, "GAP_WIDTH": float(gap_width_m or 0.0),
                       "INVALID_EDGES": QgsProcessing.TEMPORARY_OUTPUT}, ctx, QgsProcessingFeedback(False))
    if not ok:
        return None
    dest = res.get("INVALID_EDGES") or res.get("OUTPUT")    # QGIS 4.2 returns the layer under OUTPUT
    out = ctx.getMapLayer(dest) if isinstance(dest, str) else dest
    if out is None:
        return [] if res.get("IS_VALID") else None
    return [QgsGeometry(f.geometry()) for f in out.getFeatures()
            if f.hasGeometry() and not f.geometry().isEmpty() and f.geometry().length() > 0]


def _apart(lines, rings):
    """How far apart the boundaries are along `lines`, in metres: for each corner, the distance to the second-nearest
    precinct boundary (0 where two boundaries meet); the largest of these."""
    worst = 0.0
    for line in lines:
        for v in line.vertices():
            pt = QgsGeometry.fromPointXY(QgsPointXY(v.x(), v.y()))
            d = sorted(r.distance(pt) for _no, r in rings)
            worst = max(worst, d[1] if len(d) > 1 else d[0] if d else 0.0)
    return worst


def coverage_issues(ws, by_brgy, brgys, gap_width_m=GAP_WIDTH_M, only=None):
    """Rule coverage_edge: in each barangay with two or more precincts, the places where neighbouring precincts do not
    meet on exactly the same line (a hairline gap, a thin sliver of overlap), the leftovers of hand edits. One Warning
    per place, naming the precincts whose boundaries meet there (those with a real share of the place), with the
    flagged lines as its geometry so Zoom goes to the exact spot.

    by_brgy: barangay key -> [(precinct feature, metric geometry made valid)]; brgys: key -> (barangay, metric
    geometry), as in run_checks. Mismatches under COVERAGE_MIN_M (rounding, not land) are not reported. only: the
    barangay name to check (the others are skipped)."""
    if coverage_algorithm() is None:
        return []
    back = QgsCoordinateTransform(ws.measure_crs, ws.crs, QgsProject.instance())
    width = f"{float(gap_width_m or 0.0):g} m"
    reach = max(float(gap_width_m or 0.0), 0.1)
    out = []
    for key, items in by_brgy.items():
        if key not in brgys or len(items) < 2:
            continue
        polys = [(_txt(p["PRC_NO"]).upper() or "?", _polygonal(mg)) for p, mg in items]
        polys = [(no, g) for no, g in polys if g is not None]
        if len(polys) < 2:
            continue
        brgy = _txt(brgys[key][0]["BRGY"])
        if only is not None and brgy != only:
            continue
        # a barangay unchanged since the last check gives the same findings: a command checks the town before and
        # after it changes one barangay (quick.run), so only that barangay is checked again
        digest = hashlib.blake2b(digest_size=20)
        for no, g in sorted(polys, key=lambda x: x[0]):
            digest.update(no.encode() + b"\0" + bytes(g.asWkb()))
        seen = (key, brgy, ws.crs.authid(), float(gap_width_m or 0.0), digest.hexdigest())
        if seen not in _COVERAGE_SEEN:
            try:
                found = _coverage_places(ws, brgy, brgys[key][1], polys, gap_width_m, width, reach, back)
            except Exception:  # noqa: BLE001 - one barangay's trouble never stops the other checks
                QgsMessageLog.logMessage(log_text(traceback.format_exc()), "COMELEC Cagayan QGIS",
                                         Qgis.MessageLevel.Warning)
                continue
            if found is None:      # the check could not run: nothing to remember
                continue
            _COVERAGE_SEEN[seen] = found
            while len(_COVERAGE_SEEN) > _COVERAGE_KEEP:
                _COVERAGE_SEEN.popitem(last=False)
        _COVERAGE_SEEN.move_to_end(seen)
        out.extend(Issue(i.severity, i.rule, i.brgy, i.precinct, i.message, QgsGeometry(i.geometry), i.key)
                   for i in _COVERAGE_SEEN[seen])
    return out


def _coverage_places(ws, brgy, bg, polys, gap_width_m, width, reach, back):
    """The coverage_edge findings of one barangay (metric outline `bg`) and its precincts [(number, metric polygon)];
    None when the check could not run. QGIS flags whole edges where the boundaries do not match, and narrow notches of
    the barangay's own outline too. A finding is only the stretch where two precinct boundaries are really apart (more
    than COVERAGE_MIN_M), off the barangay's outline, with land in two precincts or in none beside it inside the
    barangay (COVERAGE_MIN_M2): Zoom shows the gap or sliver itself."""
    edges = invalid_edges([g for _no, g in polys], ws.measure_crs, gap_width_m)
    if not edges:
        return edges
    out = []
    rings = [(no, g.convertToType(QgsWkbTypes.GeometryType.LineGeometry, True)) for no, g in polys]
    outline = bg.convertToType(QgsWkbTypes.GeometryType.LineGeometry, True)
    zone = QgsGeometry.unaryUnion([e.buffer(reach, 4) for e in edges])
    for place in (zone.asGeometryCollection() if zone.isMultipart() else [zone]):
        lines = [e.intersection(place) for e in edges if e.intersects(place)]
        lines = [g for g in lines if not g.isEmpty() and g.length() > 0]
        near = [(no, r) for no, r in rings if r.intersects(place)]
        if not lines or not near:
            continue
        # where two boundaries meet (closer than 1 cm) is not a finding, however QGIS judged the edge; nor is the
        # barangay's own outline (a notch of it between two precincts is not theirs to fix)
        pads = [r.intersection(place).buffer(COVERAGE_MIN_M, 2) for _no, r in near]
        met = [a.intersection(b) for i, a in enumerate(pads) for b in pads[i + 1:]]
        edge = outline.intersection(place)
        if not edge.isEmpty():
            met.append(edge.buffer(COVERAGE_MIN_M, 2))
        met = [g for g in met if not g.isEmpty()]
        apart = QgsGeometry.unaryUnion(lines)
        if met:
            apart = apart.difference(QgsGeometry.unaryUnion(met))
        if apart.isEmpty() or apart.length() <= 0:
            continue
        worst = _apart([apart], near)                       # how far apart the two boundaries are, at most
        reach_zone = apart.buffer(max(reach, worst) + COVERAGE_MIN_M, 4)
        mine = [g.intersection(reach_zone) for no, g in polys if g.intersects(reach_zone)]
        holes = bg.intersection(reach_zone).difference(QgsGeometry.unaryUnion(mine)).area() if mine else 0.0
        twice = sum(max(a.intersection(b).area(), 0.0) for i, a in enumerate(mine) for b in mine[i + 1:])
        if max(holes, 0.0) + twice < COVERAGE_MIN_M2:
            continue
        share = [(no, r.intersection(reach_zone).length()) for no, r in near]
        most = max(length for _no, length in share)
        named = sorted(no for no, length in share if length > 0 and length >= 0.25 * most)
        size = f"under {width}" if worst < float(gap_width_m or 0.0) else f"up to {worst:.1f} m"
        if len(named) > 1:
            who = ", ".join(named[:-1]) + " and " + named[-1]
            msg = f"Boundary between {who} does not match exactly here (gap or overlap {size})."
        else:
            msg = f"Edge of {named[0]} does not match its neighbour exactly here (gap or overlap {size})."
        apart.transform(back)
        out.append(Issue(WARNING, "coverage_edge", brgy, " / ".join(named),
                         msg + " Fix it with Move boundary (under More ▾ in EO mode): drag the corners of one side "
                               "onto the other.", apart))
    return out


# --- final (locked) precincts changed by hand (plan #2) ---------------------------------------------
REFS["locked_changed"] = ("Locked as final in COMELEC Cagayan QGIS: commands and the AI do not change it; a change "
                          "by hand is reported here")


def _locked_changed(ws, add):
    """A precinct locked as final that is no longer as it was locked: changed or deleted with QGIS's own tools (the
    add-on's commands refuse to change it). Unlock it and lock it again if the change is right; else Undo it."""
    from . import locks
    try:
        changed = locks.changed(ws)
    except Exception:  # noqa: BLE001 - an unreadable lock table must not stop the other checks
        return
    for row, f in changed:
        no, when = row["PRC_NO"], row["LOCKED_AT"][:16]
        if f is None:
            add(WARNING, "locked_changed", row["BRGY"], no, f"{no} was locked as final ({when}) but is no longer in "
                f"the workspace (deleted or given another number by hand). If that is right, type: unlock {no} and "
                "the reason.")
        else:
            add(WARNING, "locked_changed", _txt(f["BRGY"]), no, f"{no} changed after it was locked as final ({when}). "
                f"If the change is right: right-click {no} → Unlock, then lock it again. If it is not saved yet, "
                "Undo takes it back.", f.geometry())


def summary(issues):
    out = {ERROR: 0, WARNING: 0, INFO: 0}
    for i in issues:
        out[i.severity] += 1
    return out


def issues_layer(ws, issues, project=None):
    """(Re)create the 'COMELEC Cagayan QGIS check results' point layer."""
    from qgis.core import (QgsCategorizedSymbolRenderer, QgsMarkerSymbol, QgsRendererCategory)

    project = project or QgsProject.instance()
    for lyr in project.mapLayers().values():
        if lyr.customProperty("precinct_maker/role") == "issues":
            project.removeMapLayer(lyr.id())
    uri = (f"Point?crs={ws.crs.authid()}&field=severity:string(10)&field=rule:string(20)&field=barangay:string(80)"
           "&field=precinct:string(30)&field=message:string(254)&field=reference:string(200)")
    lyr = QgsVectorLayer(uri, "COMELEC Cagayan QGIS check results", "memory")
    feats = []
    for i in issues:
        if i.geometry is None or i.geometry.isEmpty():
            continue
        f = QgsFeature(lyr.fields())
        f.setGeometry(i.geometry.pointOnSurface())
        f.setAttributes([i.severity, i.rule, i.brgy, i.precinct, i.message[:254], i.reference[:200]])
        feats.append(f)
    lyr.dataProvider().addFeatures(feats)
    cats = []
    for sev, color in ((ERROR, "#e00000"), (WARNING, "#ff9900"), (INFO, "#1f78b4")):
        sym = QgsMarkerSymbol.createSimple({"name": "circle", "color": color, "outline_color": "#ffffff",
                                            "size": "3.2"})
        cats.append(QgsRendererCategory(sev, sym, sev))
    lyr.setRenderer(QgsCategorizedSymbolRenderer("severity", cats))
    lyr.setCustomProperty("precinct_maker/role", "issues")
    project.addMapLayer(lyr, False)
    project.layerTreeRoot().insertLayer(0, lyr)
    return lyr


def html_report(ws, issues, settings):
    s = summary(issues)
    esc = html.escape
    rows = "\n".join(
        f"<tr class='{i.severity.lower()}'><td>{esc(i.severity)}</td><td>{esc(i.brgy or '')}</td>"
        f"<td>{esc(i.precinct or '')}</td><td>{esc(i.message)}</td><td class='ref'>{esc(i.reference)}</td></tr>"
        for i in issues)
    meta = ws.meta
    width = settings.get("gap_width_m", GAP_WIDTH_M)
    checked = width is not None and coverage_algorithm() is not None
    hairline = (f"hairline gaps along boundaries: narrower than {width:g} m" if checked
                else "hairline gaps along boundaries: not checked (needs QGIS 3.36 or newer)")
    title = f"Precinct map check: {meta.get('CITY_MUN', '')}, {meta.get('PROV', '')}"
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>{esc(title)}</title>
<style>
body{{font-family:Calibri,Arial,sans-serif;margin:24px;color:#1b1b1b}} h1{{margin:0 0 4px}}
.sub{{color:#555;margin-bottom:16px}} .cards{{display:flex;gap:12px;margin:12px 0 20px}}
.card{{padding:10px 16px;border-radius:8px;color:#fff;font-weight:bold}} .e{{background:#c62828}}
.w{{background:#ef6c00}} .i{{background:#1565c0}} table{{border-collapse:collapse;width:100%;font-size:13px}}
th,td{{border:1px solid #ddd;padding:5px 7px;text-align:left;vertical-align:top}} th{{background:#f3f3f3}}
tr.error td:first-child{{color:#c62828;font-weight:bold}} tr.warning td:first-child{{color:#ef6c00;font-weight:bold}}
tr.info td:first-child{{color:#1565c0}} .ref{{color:#555;font-size:12px}}
</style></head><body>
<h1>{esc(title)}</h1>
<div class="sub">Generated {datetime.datetime.now():%B %d, %Y %I:%M %p} by COMELEC Cagayan QGIS.
Limits used: {settings.get('max_voters', 200)} voters per established precinct;
clustered precinct limit: {settings.get('max_cp_voters') or 'not checked'};
{hairline}.</div>
<div class="cards"><div class="card e">{s[ERROR]} errors</div><div class="card w">{s[WARNING]} warnings</div>
<div class="card i">{s[INFO]} notes</div></div>
<table><tr><th>Severity</th><th>Barangay</th><th>Precinct</th><th>Finding</th><th>Basis</th></tr>
{rows or '<tr><td colspan=5>No findings. The precinct map passes every check.</td></tr>'}
</table>
<p class="sub">Checks are an aid to the Election Officer. The governing rules are the election laws and the
COMELEC resolutions in force for the election concerned.</p>
</body></html>"""


SEVERITY_COLORS = {ERROR: QColor("#c62828"), WARNING: QColor("#ef6c00"), INFO: QColor("#1565c0")}
