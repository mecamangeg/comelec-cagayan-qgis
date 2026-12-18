"""The voting centers a precinct may vote at: every voting center in the election officer's area (PES, 4 Dec 2026).

A precinct often votes at a school in another barangay: Linao East's precincts vote at Linao Elementary School,
which stands in Linao Norte, and a big barangay may have two or more voting centers (Western Bicutan, Taguig).
So a precinct's voting center is chosen from all of them, not from its own barangay only.

The area (jurisdiction) is the barangays of the POP kept in the workspace, when there is one. An EO's POP lists
exactly the barangays that EO answers for, so in a city with more than one EO (one per legislative district, e.g.
"EO, 1st District, Quezon City") only that district's voting centers are offered. Without a POP, it is every
barangay of the workspace.

  Catalog(ws)                       the voting centers of the area: points on the map, and POP names with no point
  Catalog.choices(key)              the list to choose from, barangay `key`'s own first
  Catalog.resolve(name, key)        which point a precinct's voting center is ("ok", "pop_only", "missing", ...)
  Catalog.find(text)                the choices a typed name matches (any part of the name or its barangay)
  Catalog.pop_vc(no) / spins(no)    what the POP says: the precinct's voting center, its spin-offs voting elsewhere
  refresh(ws)                       the form's list layer and the project variables, after a change
  unplaced(ws)                      1.4.0: the POP's voting centers with no point yet ("not on the map yet"); the atlas
                                    prints them in its table only
  place(ws, name, point)            1.4.0: put one of them on the map (the add-on's own edit: EO mode keeps it)
  check_place(ws, name, point)      1.5.0: can it stand there? (its POP name, the barangay it would stand in)
The POP's names are kept as they are (they must match COMELEC's records); the barangay where a school really stands
comes from its point.
"""
import json
import re

from qgis.core import QgsExpressionContextUtils, QgsFeature, QgsMapLayer, QgsProject, QgsVectorLayer

from . import pop_table
from .compat import log_text, roll_back
from .precincts import _txt, brgy_key

LIST_NAME = "Voting center list (COMELEC Cagayan QGIS)"   # the form's searchable list (a layer kept in memory)
LIST_ROLE = "precinct_maker_vc_list"
POP_VAR = "pm_pop_vc"      # project variable {"0210A": the POP's voting center}: the form's soft check reads it
SPINS_VAR = "pm_vc_spins"  # project variable {"0185A": "Spin-off 0185C votes at ..."}: the door map prints it
NOT_ON_MAP = "not on the map yet"


def norm(name):
    """A voting center's name as it is compared: capitals, single spaces."""
    return re.sub(r"\s+", " ", "" if name is None else str(name)).strip().upper()


def short(name):
    """'LINAO ELEMENTARY SCHOOL, LINAO EAST, TUGUEGARAO CITY' -> 'LINAO ELEMENTARY SCHOOL'."""
    return (_txt(name).split(",")[0] or _txt(name)).strip()


def spins_of(row):
    """{spin-off number: {"vc", "rv"}} of a POP row: its established precincts that vote at another school."""
    try:
        data = json.loads((row or {}).get("VC_SPINS") or "{}")
    except (TypeError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("vc")}


def jurisdiction(ws, pop):
    """The barangay keys of the EO's area: the POP's barangays found on the map, else every barangay."""
    keys = {brgy_key(b) for b in ws.barangays.getFeatures()}
    mine = set(pop.by_brgy) & keys if pop else set()
    return mine or keys


class Catalog:
    """Every voting center of the EO's area, read once: the points on the map, and the POP's voting centers that
    have no point yet."""

    def __init__(self, ws, pop=None):
        self.pop = pop_table.load(ws.gpkg) if pop is None else pop
        self.names = {brgy_key(b): _txt(b["BRGY"]) for b in ws.barangays.getFeatures()}
        self.area = jurisdiction(ws, self.pop)
        self.points = {}        # norm(name) -> [{"fid", "name", "brgy", "key", "nature", "geometry"}]
        for v in ws.voting_centers.getFeatures():
            name, key = _txt(v["VC_NAME"]), brgy_key(v)
            if not name or key not in self.area or not v.hasGeometry() or v.geometry().isEmpty():
                continue        # 4 Check reports a point with no name or outside the area
            self.points.setdefault(norm(name), []).append(
                {"fid": v.id(), "name": name, "brgy": self.names.get(key) or _txt(v["BRGY"]), "key": key,
                 "nature": _txt(v["VC_NATURE"]), "geometry": v.geometry()})
        self.pop_only = {}      # norm(name) -> the POP's spelling, for POP voting centers with no point
        for r in self.pop.rows.values():
            if r.get("MERGED_INTO"):
                continue
            for name in [r.get("VC_NAME")] + [d["vc"] for d in spins_of(r).values()]:
                if _txt(name) and norm(name) not in self.points:
                    self.pop_only.setdefault(norm(name), _txt(name))
        self.used = {}          # norm(name) -> {"precincts": [numbers], "voters": n, "keys": {barangay keys}}
        for f in ws.precincts.getFeatures():
            n = norm(f["VC_NAME"])
            if n and _txt(f["PRC_NO"]):
                u = self.used.setdefault(n, {"precincts": [], "voters": 0, "keys": set()})
                u["precincts"].append(_txt(f["PRC_NO"]).upper())
                u["keys"].add(brgy_key(f))
                try:
                    u["voters"] += int(f["TOT_RV"] or 0)
                except (TypeError, ValueError):
                    pass

    # -------------------------------------------------------------------------------------------- the list
    def choices(self, key=None):
        """[{"name", "stands_in", "key", "on_map", "fid", "precincts", "voters", "own"}], one per point and one per
        POP name with no point; barangay `key`'s own first (a point standing there, or a voting center its
        precincts use), then by name."""
        out = []
        none = {"precincts": [], "voters": 0, "keys": set()}
        for n, pts in self.points.items():
            u = self.used.get(n, none)
            for p in pts:
                out.append({"name": p["name"], "stands_in": p["brgy"], "key": p["key"], "on_map": True,
                            "fid": p["fid"], "precincts": sorted(u["precincts"]), "voters": u["voters"],
                            "own": key is not None and (p["key"] == key or key in u["keys"])})
        for n, name in self.pop_only.items():
            u = self.used.get(n, none)
            out.append({"name": name, "stands_in": "", "key": None, "on_map": False, "fid": None,
                        "precincts": sorted(u["precincts"]), "voters": u["voters"],
                        "own": key is not None and key in u["keys"]})
        out.sort(key=lambda c: (not c["own"], norm(c["name"]), c["stands_in"]))
        return out

    @staticmethod
    def label(c):
        """How a choice reads in the form's list: 'NAME  (Linao Norte)' or 'NAME  (not on the map yet)'."""
        return f"{c['name']}  ({c['stands_in'] if c['on_map'] else NOT_ON_MAP})"

    def find(self, text):
        """The choices a typed name matches: the whole name (or the part before its first comma); else every word
        of `text` in the name or its barangay ('linao elementary', 'norte high'). One entry per distinct name."""
        want = norm(text)
        if not want:
            return []
        every = self.choices()
        exact = [c for c in every if want in (norm(c["name"]), norm(short(c["name"])))]
        if exact:
            return _distinct(exact)
        words = [w for w in re.split(r"[\s,.;:]+", want) if w]
        hit = _distinct([c for c in every if all(w in norm(f"{c['name']} {c['stands_in']}") for w in words)])
        if len(hit) > 1:   # whole words break a tie: 'norte high' is HIGH SCHOOL, not NATIONAL HIGHWAY
            whole = [c for c in hit if all(re.search(rf"\b{re.escape(w)}\b", norm(f"{c['name']} {c['stands_in']}"))
                                           for w in words)]
            hit = whole or hit
        return hit

    # -------------------------------------------------------------------------------------------- a precinct's
    def resolve(self, name, key=None):
        """(state, point) for a precinct's voting center: ("ok", point), ("pop_only", None): in the POP, no point
        yet; ("missing", None); ("ambiguous", [points]): two or more points have the name, none of them in barangay
        `key`; ("none", None): no name."""
        n = norm(name)
        if not n:
            return "none", None
        pts = self.points.get(n, [])
        if len(pts) == 1:
            return "ok", pts[0]
        if pts:
            own = [p for p in pts if p["key"] == key]
            return ("ok", own[0]) if len(own) == 1 else ("ambiguous", pts)
        return ("pop_only", None) if n in self.pop_only else ("missing", None)

    def known(self, name):
        """True when `name` is a voting center of the area (a point, or a POP name)."""
        return norm(name) in self.points or norm(name) in self.pop_only

    def pop_vc(self, no):
        """The voting center the POP gives mother precinct `no` (or "")."""
        r = self.pop.rows.get(_txt(no).upper()) or {}
        return "" if r.get("MERGED_INTO") else _txt(r.get("VC_NAME"))

    def spins(self, no):
        """{spin-off: {"vc", "rv"}}: the POP's established precincts of `no` that vote at another school."""
        r = self.pop.rows.get(_txt(no).upper()) or {}
        return {} if r.get("MERGED_INTO") else spins_of(r)

    def where(self, name, key=None):
        """'stands in Linao Norte' / 'not on the map yet' / '' for a voting center's name."""
        state, p = self.resolve(name, key)
        if state == "ok":
            return f"stands in {p['brgy']}"
        return NOT_ON_MAP if state == "pop_only" else ""


def _distinct(choices):
    seen, out = set(), []
    for c in choices:
        if norm(c["name"]) not in seen:
            seen.add(norm(c["name"]))
            out.append(c)
    return out


# ------------------------------------------------------------------------------------------------ after a change
def unplaced(ws, catalog=None):
    """The POP's voting centers with no point on the map yet (1.4.0): [{"name" (the POP's spelling), "precincts": the
    numbers that vote there, "voters"}], by name, as the POP gives them (a spin-off that votes at another school counts
    there: VC_SPINS). The atlas prints them in its table only, with no point on its map."""
    cat = catalog or Catalog(ws)
    use = {n: {"precincts": set(), "voters": 0} for n in cat.pop_only}

    def num(v):
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    def count(name, no, rv):
        u = use.get(norm(name))
        if u is not None:
            u["precincts"].add(no)
            u["voters"] += rv
    for r in cat.pop.rows.values():
        if r.get("MERGED_INTO"):
            continue
        spins = spins_of(r)
        for no, d in spins.items():
            count(d["vc"], _txt(no).upper(), num(d.get("rv")))
        count(r.get("VC_NAME"), _txt(r.get("PRC_NO")).upper(),
              max(num(r.get("TOT_RV")) - sum(num(d.get("rv")) for d in spins.values()), 0))
    return [{"name": name, "precincts": sorted(use[n]["precincts"]), "voters": use[n]["voters"]}
            for n, name in sorted(cat.pop_only.items())]


def check_place(ws, name, point):
    """Can place() put voting center `name` at `point` (a QgsPointXY in the layer's CRS)? (its name as the POP spells
    it, the barangay it would stand in: a feature). Refuses, in plain words, a name that already has a point or is not
    one of the POP's, and a point outside the town. Nothing changes."""
    from qgis.core import QgsGeometry
    cat = Catalog(ws)
    n = norm(name)
    if n in cat.points:
        raise ValueError(f"{_txt(name)} is already on the map: move its point instead (Move a voting center)")
    if n not in cat.pop_only:
        raise ValueError(f"{_txt(name)} is not a voting center of the POP kept in this workspace")
    g = QgsGeometry.fromPointXY(point)
    b = next((b for b in ws.barangays.getFeatures() if b.hasGeometry() and b.geometry().contains(g)), None)
    if b is None:
        raise ValueError("That place is outside the town's barangays: put the voting center where it stands, inside "
                         "the area")
    return cat.pop_only[n], b


def place(ws, name, point):
    """Put a voting center of the POP that has no point yet at `point` (a QgsPointXY in the layer's CRS): a new point
    named as the POP spells it, with the region, town and barangay of the barangay it stands in (1.4.0, "Move a voting
    center places it"). The add-on's own edit command, so the EO-mode guard keeps it; saved. Refuses as check_place()
    does. Returns the point's fid."""
    from qgis.core import QgsGeometry
    from . import schema
    pop_name, b = check_place(ws, name, point)
    n, g = norm(pop_name), QgsGeometry.fromPointXY(point)
    lyr = ws.voting_centers
    if not lyr.isEditable() and not lyr.startEditing():
        raise RuntimeError("The voting centers layer cannot be edited (read-only file?)")
    f = QgsFeature(lyr.fields())
    for k, *_ in schema.ADMIN + schema.BRGY:
        if lyr.fields().indexOf(k) >= 0 and b.fields().indexOf(k) >= 0:
            f[k] = b[k]
    f["VC_NAME"] = pop_name
    f.setGeometry(g)
    lyr.beginEditCommand(f"COMELEC Cagayan QGIS: place voting center {pop_name}")
    lyr.addFeature(f)
    lyr.endEditCommand()
    if not lyr.commitChanges(False):
        errors = lyr.commitErrors()
        roll_back(lyr, False)                # nothing half-placed is left waiting to be saved
        raise RuntimeError(f"Saving failed: {errors}")
    lyr.reload()
    refresh(ws)
    return next((v.id() for v in lyr.getFeatures() if norm(v["VC_NAME"]) == n), None)


def refresh(ws, project=None, catalog=None):
    """Rebuild the form's searchable list and the project variables (the POP's voting centers, the spin-offs that
    vote elsewhere). Called when a workspace opens, after the voting-center points are saved and after every
    recount of totals (a command, an Undo, an import). A project variable is written only when it changes, so
    opening a project does not mark it as changed."""
    project = project or QgsProject.instance()
    cat = catalog or Catalog(ws)
    _fill_list(project, cat)
    pop_vc, spins = {}, {}
    for no, r in cat.pop.rows.items():
        if r.get("MERGED_INTO"):
            continue
        if _txt(r.get("VC_NAME")):
            pop_vc[no] = _txt(r.get("VC_NAME"))
        lines = [f"Spin-off {s} votes at {d['vc']}" for s, d in sorted(spins_of(r).items())]
        if lines:
            spins[no] = "\n".join(lines)
    scope = QgsExpressionContextUtils.projectScope(project)
    for var, value in ((POP_VAR, json.dumps(pop_vc, sort_keys=True)), (SPINS_VAR, json.dumps(spins, sort_keys=True))):
        if scope.variable(var) != value:
            QgsExpressionContextUtils.setProjectVariable(project, var, value)
    return cat


def list_layer(project=None):
    """The form's list layer of this project, made when missing: fields KEY (the name stored in the precinct) and
    LABEL (what the list shows). Kept in memory, out of the Layers panel; QGIS does not ask to save it on exit."""
    project = project or QgsProject.instance()
    for lyr in project.mapLayers().values():
        if lyr.customProperty(LIST_ROLE):
            return lyr
    for lyr in project.mapLayersByName(LIST_NAME):   # one saved in the project by an earlier session: made again
        project.removeMapLayer(lyr.id())
    lyr = QgsVectorLayer("None?field=KEY:string(254)&field=LABEL:string(400)", LIST_NAME, "memory")
    lyr.setCustomProperty(LIST_ROLE, True)
    lyr.setCustomProperty("skipMemoryLayersCheck", 1)
    flags = getattr(QgsMapLayer, "LayerFlag", QgsMapLayer)
    try:
        lyr.setFlags(lyr.flags() | flags.Private)
    except (AttributeError, TypeError):  # pragma: no cover - an older QGIS: it shows in the Layers panel
        pass
    project.addMapLayer(lyr, False)
    return lyr


def _fill_list(project, cat):
    lyr = list_layer(project)
    pr = lyr.dataProvider()
    pr.truncate()
    feats = []
    for c in sorted(cat.choices(), key=lambda c: norm(c["name"])):
        f = QgsFeature(lyr.fields())
        f["KEY"], f["LABEL"] = c["name"], Catalog.label(c)
        feats.append(f)
    pr.addFeatures(feats)
    lyr.updateExtents()
    lyr.reload()
    return lyr


def watch(ws, project=None):
    """Keep the list in step with the voting-center points: rebuilt after their edits are saved."""
    vl = ws.voting_centers
    if vl.property("pm_vc_watch"):
        return
    vl.afterCommitChanges.connect(lambda: _safe_refresh(ws, project))
    vl.setProperty("pm_vc_watch", True)


def _safe_refresh(ws, project=None):
    try:
        refresh(ws, project)
    except Exception as exc:  # noqa: BLE001 - the list helps; it must never stop a save
        from qgis.core import Qgis, QgsMessageLog
        QgsMessageLog.logMessage(log_text(f"The voting center list was not updated: {exc}"), "COMELEC Cagayan QGIS",
                                 Qgis.MessageLevel.Warning)
