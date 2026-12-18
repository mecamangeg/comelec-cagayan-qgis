"""The barangay atlas (feature b, 1.3.0-beta7): one PDF with a page for each barangay of a town.

docs/feature-plan-2026-12-05.md section 4 (what the EO sees) and its build notes section 3 (the rules ATL-*). This
module has no widgets: the panel (dock.py, step 5) and the tests call it, and it takes the project as an argument so
that a later release can run it over several towns.

- plan_atlas() is "Check first": the barangays in scope, in POP order, the ones left out, and what each page would
  get wrong (FIX FIRST), should be looked at (PLEASE CHECK) or is good to know (GOOD TO KNOW), rules ATL-F*, -C*, -N*.
- make_atlas() plans again at the moment of printing (ATL-S3). With FIX FIRST barangays the EO has chosen: leave them
  out ('without') or print their pages marked DRAFT ('draft'); 'clean' prints only a plan without any.

Safety (ATL-S1, ATL-S2, ATL-O2):
- The one write is precincts.recompute_totals, as Export PDFs already does: it refreshes the barangays' TOT_* fields and
  the voting centers' VC_1. No precinct, POP row or style is written; styles stay on layer copies (layouts._style_xml).
- The atlas prints from its own temporary layout, never added to the project's layout list.
- The PDF is written as <name>.part and renamed only when complete. On Stop or an error the .part is deleted and an
  older PDF of the same name is kept. A target that cannot be replaced (open in a PDF viewer on Windows, or read-only)
  gives "<name> (2).pdf".
"""
import csv
import datetime
import io
import math
import os
import re
import shutil
import time
from dataclasses import dataclass, field

from qgis.core import (QgsFeatureRequest, QgsFeedback, QgsLayoutExporter, QgsLayoutItemAttributeTable,
                       QgsNetworkAccessManager, QgsProject)
from qgis.PyQt.QtCore import QTimer, QUrl
from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest

from . import layouts, pop_table, precincts, validate
from .pop_check import LEVEL_WORDS, Finding
from .workspace import safe_name

KINDS = ("all", "one", "some")
MAP_TITLE = "Barangay precinct map"
# The map of the atlas (settings key atlas_map; 1.3.0, phase 4): the precinct map, or the manual's Chapter 7 barangay
# map (barangay, roads and voting centers; no precincts, so every barangay gets a page and no precinct rule applies).
MAPS = {"precinct": MAP_TITLE, "ch7": "Chapter 7 barangay map"}
PAPER_FOR = {"precinct": "A3", "ch7": "A2"}   # the recommended paper of each map
DPI = 150                                   # ATL-O3
PAGE_RE = re.compile(rb"/Type\s*/Page(?![s\w])")
ALL = "(all pages)"

# ATL rules and their level (build notes section 3): one edit moves a rule between levels.
RULE_LEVEL = {
    "ATL-F1": "fix",     # a POP mother precinct of the barangay is not drawn
    "ATL-F2": "fix",     # wrong or duplicate number, bad shape, overlap, outside its barangay (step 4 errors)
    "ATL-F3": "fix",     # a precinct's voting center has no name: the table would print it empty
    "ATL-F4": "fix",     # no POP loaded: every page
    "ATL-F5": "fix",     # a barangay chosen on its own has no precincts
    "ATL-F6": "fix",     # a drawn mother number that is not in the stored POP: it would print stale voters
    "ATL-F7": "fix",     # the printed voters differ from the stored POP
    "ATL-F8": "fix",     # mixed POP (1.4.0): the barangay waits for a corrected POP: DRAFT, the final atlas waits
    "ATL-C1": "check",   # the other step 4 warnings
    "ATL-C2": "check",   # clustered number empty on the map while the POP has one
    "ATL-C3": "check",   # the precinct table runs onto more pages
    "ATL-C4": "check",   # a voting center's point lies outside the page's map
    "ATL-C5": "check",   # no internet for the basemap: every page
    "ATL-C6": "check",   # unsaved edits; a missing logo file; barangays left out
    "ATL-N1": "note",    # step 4's information rows
}
F2_FIX = {"geometry": "Fix its shape in step 2 (4 Check › Show me where finds it).",
          "number": "Give it a correct number in step 2 (right-click › Change number...).",
          "duplicate": "Give one of them another number in step 2.",
          "inside_brgy": "Move its boundary inside the barangay in step 2.",
          "overlap": "Remove the overlap in step 2 (Move boundary; in EO mode under More ▾)."}
C1_RULES = {"gap", "contiguous", "sequence", "cluster", "locked_changed", "voters", "voting_center", "pop_vc", "number",
            "coverage_edge", "pop_values"}
C1_FIX = {"gap": "Close the gap in step 2 (Move boundary; in EO mode under More ▾), or leave it if it is land with no "
                 "voters.",
          "contiguous": "Check the separate pieces in step 2.",
          "sequence": "Use Renumber precincts in step 2 if the order should change.",
          "cluster": "Check the clustered precinct's voters in step 3.",
          "locked_changed": "Check the change in step 2; unlock the precinct first if it was meant.",
          "voters": "Consider a new spin-off or a split (step 2). The page prints as it is.",
          "voting_center": "Add or place the voting center's point: its icon at the top of the panel, or the small "
                           "arrow beside it.",
          "pop_vc": "Correct the POP and import it again, or change the voting center (right-click the precinct).",
          "number": "Check the spin-off numbers in step 3.",
          "coverage_edge": "Fix it with Move boundary in step 2 (in EO mode under More ▾).",
          "pop_values": "Press Import POP again (step 3): the POP's values come back."}


class AtlasError(Exception):
    """Something the EO must know, in plain words (ATL-W1): the text is shown as it is."""


class AtlasFinding(Finding):
    """A row of Check first: a Finding (pop_check) of the ATL rules, with the place Show me where zooms to."""
    __slots__ = ("geometry",)

    def __init__(self, rule, text, fix="", where=None, geometry=None):
        has_place = geometry is not None and not geometry.isEmpty()
        super().__init__(rule, text, fix, where, "geometry" if has_place else "tab", level=RULE_LEVEL[rule])
        self.geometry = geometry if has_place else None


class AtlasStopped(Exception):
    """The EO pressed Stop. Nothing was saved."""

    def __init__(self, done, total):
        super().__init__(f"Stopped at barangay {done} of {total}")
        self.done, self.total = done, total


@dataclass
class AtlasPlan:
    """What an atlas run would print. pages: [(barangay key, name)] in print order. left_out: names of barangays in
    the scope that have no precincts drawn (they get no page). blocked_text: why nothing can be printed, else ''."""
    kind: str
    keys: list
    settings: dict
    town: str
    pages: list = field(default_factory=list)
    left_out: list = field(default_factory=list)
    blocked_text: str = ""
    layout: object = None                 # the temporary layout the atlas prints from (held until the export returns)
    findings: list = field(default_factory=list)
    fix_keys: set = field(default_factory=set)    # barangays with a page that have a FIX FIRST row
    town_fix: bool = False                # a FIX FIRST row of every page (no POP)
    pages_by_key: dict = field(default_factory=dict)   # barangay key -> PDF pages (a long table adds pages)
    basemap_ok: object = None             # True / False (no internet) / None (not probed)
    checked_at: float = 0.0

    @property
    def map(self):
        """'precinct' or 'ch7' (the settings' atlas_map)."""
        return map_of(self.settings)

    @property
    def total_pages(self):
        return sum(self.pages_by_key.values()) or len(self.pages)

    def fix_pages(self):
        """[(key, name)] of the pages that cannot print as final."""
        return list(self.pages) if self.town_fix else [(k, n) for k, n in self.pages if k in self.fix_keys]

    def counts(self):
        return {lv: sum(1 for f in self.findings if f.level == lv) for lv in ("fix", "check", "note")}

    def verdict(self):
        """(state, words) for the banner: 'fix', 'check' or 'good' (the CheckWindow colours)."""
        if self.blocked_text:
            return "fix", self.blocked_text
        bad, n = len(self.fix_pages()), len(self.pages)
        nopage = self._no_page()
        words = ""
        if bad:
            words = (f"{_n(n - bad, 'barangay is', 'barangays are')} ready.  {_n(bad, 'needs', 'need')} fixing first: "
                     f"{'its page' if bad == 1 else 'their pages'} would print marked DRAFT.")
        if nopage:
            words = (words or f"{_n(n, 'barangay is', 'barangays are')} ready.") + (
                f"  {_n(nopage, 'chosen barangay has', 'chosen barangays have')} no precincts drawn yet, so "
                f"{'it gets' if nopage == 1 else 'they get'} no page.")
        if words:
            return "fix", words
        c = self.counts()["check"]
        if c:
            return "check", (f"Everything can be printed: {_n(n, 'barangay')}, {_n(self.total_pages, 'page')}. "
                             f"{_n(c, 'thing')} to check.")
        return "good", f"Everything is ready: {_n(n, 'barangay')}, {_n(self.total_pages, 'page')}."

    def status(self):
        """The panel's status line after a check (without the time)."""
        if self.blocked_text:
            return self.blocked_text
        bad = len(self.fix_pages())
        todo = bad + self._no_page()
        if todo:
            return f"{len(self.pages) - bad} ready, {todo} to fix first."
        c = self.counts()["check"]
        return f"{len(self.pages)} ready" + (f", {c} to check." if c else ".")

    def _no_page(self):
        """Barangays chosen (one or several) that have no precincts, so no page (ATL-F5)."""
        return sum(1 for f in self.findings if f.rule == "ATL-F5")

    @property
    def paper(self):
        return self.settings.get("paper", PAPER_FOR[self.map])

    @property
    def ready(self):
        return not self.blocked_text and bool(self.pages)

    def describe(self):
        """'Abulug - Barangay precinct map, A3', the first line of the progress window."""
        return f"{self.town} - {MAPS[self.map]}, {self.paper}"


@dataclass
class AtlasResult:
    path: str
    pages: int
    bytes: int
    seconds: float
    barangays: list                       # names, in print order
    left_out: list
    wanted_path: str                      # the name it should have had: differs when the old file could not be replaced
    each_folder: str = ""                 # "Also one PDF for each barangay": their folder
    each_files: list = field(default_factory=list)
    draft_names: list = field(default_factory=list)   # pages marked DRAFT
    fixed_out: list = field(default_factory=list)     # barangays left out to fix first

    @property
    def renamed(self):
        return self.path != self.wanted_path


# --------------------------------------------------------------------------------------------- the scope

def barangays(ws):
    """[{key, name, precincts}] of the town in POP order, counting the drawn precincts (read only: the Where list)."""
    count = {}
    for f in ws.precincts.getFeatures():
        if precincts._txt(f["PRC_NO"]):
            k = precincts.brgy_key(f)
            count[k] = count.get(k, 0) + 1
    out = []
    for b in precincts.barangay_order(ws):
        k = precincts.brgy_key(b)
        out.append({"key": k, "name": precincts._txt(b["BRGY"]) or k, "precincts": count.get(k, 0)})
    return out


def map_of(settings):
    """The atlas's map: 'precinct' (the default) or 'ch7'."""
    m = (settings or {}).get("atlas_map") or "precinct"
    return m if m in MAPS else "precinct"


def scope_settings(settings, kind, keys):
    """The layout settings for one atlas run (ATL-SC-1): every barangay with precincts (the Chapter 7 map: every
    barangay), one, or a list."""
    if kind not in KINDS:
        raise ValueError(f"atlas kind {kind!r}")
    s = dict(settings)
    s.update(transient=True, only_with_precincts=map_of(s) == "precinct", only_brgy="")
    if map_of(s) == "ch7":
        s["brgymap_paper"] = s.get("paper") or PAPER_FOR["ch7"]
    s.pop("exclude_brgys", None)
    s.pop("draft_keys", None)
    s["only_brgys"] = None if kind == "all" else [str(k) for k in (keys or [])]
    return s


def _pages(layout):
    """[(key, name)] of the atlas pages in print order: the atlas's own count and order (updateFeatures), never a
    second one. The pages are read by name, with the page name set to the feature id for the moment, not by seeking
    each page: a seek refreshes every item of the layout (about 40 ms a page; 1.6 s of Tuguegarao City's 49)."""
    atlas = layout.atlas()
    page_name = atlas.pageNameExpression()
    atlas.setPageNameExpression("@id")
    try:
        n = atlas.updateFeatures()
        fids = [int(atlas.nameForPage(i)) for i in range(n)]
    finally:
        atlas.setPageNameExpression(page_name)
        atlas.updateFeatures()
    by_id = {f.id(): f for f in atlas.coverageLayer().getFeatures(QgsFeatureRequest().setFilterFids(fids))}
    return [(precincts.brgy_key(by_id[i]), precincts._txt(by_id[i]["BRGY"])) for i in fids]


def _n(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


def plan_atlas(ws, settings, kind="all", keys=None, project=None, probe=None, checks=True):
    """Check first (ATL-SC-1, ATL-SC-2, the rules ATL-*): refresh the totals, build the temporary layout, read its
    pages and what each would get wrong. Never raises for the EO's data: blocked_text says why nothing would print.
    probe(project, ws) -> True/False/None tests the basemap (default probe_basemap); it is called only when the
    basemap is ticked. checks=False: the pages only."""
    project = project or QgsProject.instance()
    precincts.recompute_totals(ws)
    s = scope_settings(settings, kind, keys)
    town = ws.citymun or ws.meta.get("CITY_MUN", "") or "Town"
    plan = AtlasPlan(kind=kind, keys=list(keys or []), settings=s, town=town)
    rows = barangays(ws)
    if kind == "all":
        wanted = rows
    else:
        by_key = {r["key"]: r for r in rows}
        wanted = [by_key[str(k)] for k in plan.keys if str(k) in by_key]
    plan.checked_at = time.time()
    if plan.map == "ch7":
        return _plan_ch7(ws, plan, wanted, project, probe, checks)
    plan.left_out = [r["name"] for r in wanted if r["precincts"] == 0]
    if checks and kind != "all":       # ATL-F5: a barangay chosen on its own (or among several) without precincts
        outline = _outlines(ws)
        plan.findings += [AtlasFinding("ATL-F5", "No precincts drawn yet, so it has no page.",
                                       "Draw its precincts in step 2, or choose other barangays under Where.",
                                       {"brgy_key": r["key"], "brgy": r["name"], "precinct": ""}, outline.get(r["key"]))
                          for r in wanted if r["precincts"] == 0]
    if not ws.precincts.featureCount():
        plan.blocked_text = "Nothing to make yet: no precincts are drawn. Draw them in step 2 first."
        return plan
    if kind != "all" and not wanted:
        plan.blocked_text = "Nothing to make yet: choose the barangays to print under Where."
        return plan
    plan.layout = layouts.barangay_layout(ws, s, project)
    plan.pages = _pages(plan.layout)
    if not plan.pages:
        names = ", ".join(plan.left_out)
        plan.blocked_text = (f"Nothing to make yet: {names} {'has' if len(plan.left_out) == 1 else 'have'} no precincts "
                             "drawn. Draw them in step 2 first." if names else
                             "Nothing to make yet: no barangay has precincts drawn. Draw them in step 2 first.")
        plan.layout = None
        return plan
    if checks:
        _check(ws, plan, project, probe or probe_basemap)
    return plan


def _plan_ch7(ws, plan, wanted, project, probe, checks):
    """The Chapter 7 map: a page for every barangay in scope, drawn or not; no precinct rule, so no FIX FIRST row and
    no DRAFT. Its rows: the basemap and the unsaved edits or missing logo (ATL-C5, C6), the unnamed roads (ATL-N1)."""
    if plan.kind != "all" and not wanted:
        plan.blocked_text = "Nothing to make yet: choose the barangays to print under Where."
        return plan
    plan.layout = layouts.brgymap_layout(ws, plan.settings, project)
    plan.pages = _pages(plan.layout)
    if not plan.pages:
        plan.blocked_text = "Nothing to make yet: the map has no barangays."
        plan.layout = None
        return plan
    plan.pages_by_key = {k: 1 for k, _n_ in plan.pages}
    if checks:
        outline = _outlines(ws)
        names = dict(plan.pages)

        def add(rule, key, prc, text, fix, geom=None):
            plan.findings.append(AtlasFinding(rule, text, fix, {"brgy_key": key or "", "brgy": names.get(key, ALL)
                                                                if key else ALL, "precinct": prc or ""},
                                              geom if geom is not None else outline.get(key)))
        _whole_atlas(ws, plan, project, probe or probe_basemap, add)
        unnamed = _unnamed_roads(ws, [outline[k] for k in names if k in outline])
        if unnamed:
            add("ATL-N1", None, "", f"{_n(unnamed, 'road has', 'roads have')} no name, so "
                f"{'it prints' if unnamed == 1 else 'they print'} without a label.",
                "Nothing to do. To name a road, type its NAME in the roads layer (step 2).")
        rank = {"fix": 0, "check": 1, "note": 2}
        plan.findings.sort(key=lambda f: (rank[f.level], f.rule))
    return plan


def _unnamed_roads(ws, outlines):
    """ATL-N1 (the Chapter 7 map): the roads without a NAME that cross the printed barangays, each counted once."""
    roads = getattr(ws, "roads", None)
    if roads is None or not outlines or roads.fields().indexOf("NAME") < 0:
        return 0
    from qgis.core import QgsGeometry
    area = QgsGeometry.unaryUnion(outlines)
    if area is None or area.isEmpty():
        return 0
    box = area.boundingBox()
    eng = QgsGeometry.createGeometryEngine(area.constGet())
    eng.prepareGeometry()
    n = 0
    req = QgsFeatureRequest().setFilterExpression("coalesce(trim(\"NAME\"), '') = ''").setFilterRect(box)
    for f in roads.getFeatures(req):
        g = f.geometry()
        if g is not None and not g.isEmpty() and eng.intersects(g.constGet()):
            n += 1
    return n


def _outlines(ws):
    """Barangay key -> its boundary: Show me where of a row that has no place of its own (a long table, no precincts)."""
    out = {}
    for b in ws.barangays.getFeatures():
        out.setdefault(precincts.brgy_key(b), b.geometry())
    return out


def _norm(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().upper()


def _int(v):
    try:
        return int(float(str(v).replace(",", ""))) if v not in (None, "") and str(v) != "NULL" else None
    except ValueError:
        return None


def _check(ws, plan, project, probe):
    """The rules of build notes section 3 on the pages of `plan` (its layout is built): fills plan.findings, fix_keys,
    town_fix, pages_by_key and basemap_ok. Reads only."""
    s = plan.settings
    names = dict(plan.pages)
    in_scope = set(names)
    order = {k: i for i, (k, _n_) in enumerate(plan.pages)}
    rows = plan.findings
    outline = _outlines(ws)

    def add(rule, key, prc, text, fix, geom=None):     # a row with no place of its own shows its barangay
        rows.append(AtlasFinding(rule, text, fix, {"brgy_key": key or "", "brgy": names.get(key, ALL) if key else ALL,
                                                   "precinct": prc or ""},
                                 geom if geom is not None and not geom.isEmpty() else outline.get(key)))

    feats, prc_key = {}, {}
    for f in ws.precincts.getFeatures():
        no = precincts._txt(f["PRC_NO"]).upper()
        if no:
            k = precincts.brgy_key(f)
            prc_key.setdefault(no, k)
            if k in in_scope:
                feats.setdefault(k, []).append(f)
    pop = pop_table.load(ws.gpkg)
    if not pop:
        add("ATL-F4", None, "", "No POP is loaded, so the precinct numbers and voters cannot be checked against it.",
            "Import the POP in step 3, then press Check again.")
    from . import pop_import, workspace
    for key, w in sorted(pop_import.waiting_of(workspace.read_meta(ws.gpkg)).items()):
        if key in in_scope:   # mixed POP: the page prints its own, earlier POP; the final atlas waits for the new one
            add("ATL-F8", key, "", f"{layouts.waiting_line(w)} "
                f"({pop_import.WAITING_WHY.get(w.get('why'), w.get('why') or '')}).",
                "Import the corrected POP in step 3 when it comes. Until then, its page can print marked DRAFT.")
    # step 4's rules, once (ATL-F1, F2, F6, C1, N1), each filed under its barangay by key (Issue.key), else by its
    # precinct, else by name (the map's or the POP's spelling)
    name_key = {}
    for b in ws.barangays.getFeatures():
        name_key.setdefault(_norm(b["BRGY"]), precincts.brgy_key(b))
    for k, n in pop.names.items():
        name_key.setdefault(_norm(n), k)
    for i in validate.run_checks(ws):
        key = i.key or prc_key.get((i.precinct or "").upper()) or name_key.get(_norm(i.brgy))
        if key not in in_scope:
            continue
        geom = i.geometry
        if i.severity == validate.ERROR and i.rule in F2_FIX:
            add("ATL-F2", key, i.precinct, i.message, F2_FIX[i.rule], geom)
        elif i.rule == "pop" and i.severity == validate.WARNING and not i.precinct:
            add("ATL-F1", key, "", i.message + ".", "Draw the missing precincts in step 2.", geom)
        elif i.rule == "pop" and i.severity == validate.WARNING:
            add("ATL-F6", key, i.precinct, f"{i.message} Its page would print it with old or no voters.",
                "Merge it, change its number or delete it (step 2).", geom)
        elif i.rule == "voting_center" and i.message.startswith("No voting center assigned"):
            continue                                                    # ATL-F3 below
        elif i.severity == validate.WARNING and i.rule in C1_RULES:
            add("ATL-C1", key, i.precinct, i.message, C1_FIX.get(i.rule, "See step 4 Check."), geom)
        elif i.severity == validate.INFO:
            add("ATL-N1", key, i.precinct, i.message, "Nothing to do.", geom)
    # the precincts' own fields against the stored POP (ATL-F3, F7, C2)
    for k, fs in feats.items():
        for f in fs:
            no = precincts._txt(f["PRC_NO"]).upper()
            if not precincts._txt(f["VC_NAME"]):
                add("ATL-F3", k, no, "Its voting center has no name, so the table would print it empty.",
                    "Choose its voting center in step 2 (right-click the precinct › Change voting center...).",
                    f.geometry())
            vals = pop.values(no) if pop and no in pop.rows else {}
            want, have = _int(vals.get("TOT_RV")), _int(f["TOT_RV"])
            if want is not None and have != want:
                add("ATL-F7", k, no, f"The map prints {have or 0:,} voters; the POP gives {want:,}.",
                    "Press Import POP again (step 3), or correct the voters.", f.geometry())
            if vals.get("CP_NO") and not precincts._txt(f["CP_NO"]):
                add("ATL-C2", k, no, f"Clustered number is empty; the POP gives {vals['CP_NO']}.",
                    "Press Import POP again (step 3).", f.geometry())
    _measure_pages(ws, plan, feats, add, project)
    _whole_atlas(ws, plan, project, probe, add)
    if plan.kind == "all" and plan.left_out:
        one = len(plan.left_out) == 1
        add("ATL-C6", None, "", f"{_n(len(plan.left_out), 'barangay has', 'barangays have')} no precincts drawn yet "
            f"and {'gets' if one else 'get'} no page: {', '.join(plan.left_out)}.",
            f"Draw {'its' if one else 'their'} precincts in step 2 when you are ready.")
    rank = {"fix": 0, "check": 1, "note": 2}
    rows.sort(key=lambda f: (rank[f.level], order.get(f.where["brgy_key"], -1), f.where["precinct"], f.rule))
    plan.town_fix = any(f.rule == "ATL-F4" for f in rows)
    plan.fix_keys = {f.where["brgy_key"] for f in rows if f.level == "fix" and f.where["brgy_key"] in in_scope}


def _whole_atlas(ws, plan, project, probe, add):
    """The rows of the whole atlas, for both maps: no internet for the basemap (ATL-C5), unsaved edits and a missing
    logo (ATL-C6)."""
    s = plan.settings
    if s.get("basemap", True) and layouts._basemap(project) is not None:
        try:
            plan.basemap_ok = probe(project, ws)
        except Exception:                 # a probe error means no row (build notes, ATL-C5)
            plan.basemap_ok = None
        if plan.basemap_ok is False:
            add("ATL-C5", None, "", "No internet: the basemap would print white.",
                "Tick 'Leave the basemap out of this atlas', or connect to the internet and press Check again.")
    if any(lyr.isEditable() and lyr.isModified() for lyr in ws.layers.values() if lyr is not None):
        add("ATL-C6", None, "", "There are unsaved changes. The atlas prints the map as it is now.",
            "Save your edits (step 2) so the map and the PDF stay the same.")
    logo = s.get("logo_path") or ""
    if logo and not os.path.exists(logo):
        add("ATL-C6", None, "", f"The logo file is missing ({os.path.basename(logo)}), so the pages print without it.",
            "Choose the logo again under Names on the map, or clear the box.")


def _measure_pages(ws, plan, feats, add, project=None):
    """ATL-C3 and ATL-C4 without rendering: each page is sought, its precinct table refreshed and its frames counted,
    and the voting centers of its precincts are looked for inside the main map's extent. The pages are sought on a
    copy of the layout with only the main map and the tables (layouts.barangay_layout measure=True): a seek refreshes
    every item, and the labels, legend and location map cost half of it. Should the copy's pages ever differ from the
    plan's, the plan's own layout is measured."""
    from . import voting_centers as VC
    lay = layouts.barangay_layout(ws, plan.settings, project, measure=True)
    if _pages(lay) != plan.pages:
        lay = plan.layout
    atlas = lay.atlas()
    # The table beside the map and the one under it (question 16): a page shows one of them, the other is empty.
    tables = [mf for mf in lay.multiFrames() if isinstance(mf, QgsLayoutItemAttributeTable)]
    main = lay.itemById("main_map")
    cat = VC.Catalog(ws)
    for i, (k, name) in enumerate(plan.pages):
        atlas.seekTo(i)
        frames = 1
        for table in tables:            # seekTo refreshes them (a second refresh gave the same counts, 49 pages)
            frames = max(frames, table.frameCount())
        plan.pages_by_key[k] = frames
        if frames > 1:
            add("ATL-C3", k, "", f"{_n(len(feats.get(k, [])), 'precinct')} do not fit on one page: this barangay "
                f"prints on {frames} pages.", "Nothing to do: the table continues on the next page.")
        ext = main.extent() if main is not None else None
        if ext is None:
            continue
        seen = set()
        for f in feats.get(k, []):
            vc = precincts._txt(f["VC_NAME"])
            if not vc or vc.upper() in seen:
                continue
            seen.add(vc.upper())
            state, v = cat.resolve(vc, k)
            if state == "ok" and v.get("geometry") is not None and not v["geometry"].isEmpty():
                pt = v["geometry"].asPoint() if not v["geometry"].isMultipart() else v["geometry"].centroid().asPoint()
                if not ext.contains(pt):
                    add("ATL-C4", k, precincts._txt(f["PRC_NO"]).upper(),
                        f"Its voting center, {VC.short(vc)}, stands outside this page's map, so the map does not show "
                        "it (the table still names it).", "Check that the point is in the right place (step 2).",
                        v["geometry"])
    if plan.pages:
        atlas.seekTo(0)


def probe_basemap(project, ws, timeout_ms=5000):
    """ATL-C5: fetch one tile of the ticked basemap (an XYZ layer) at the town's centre. True when it came, False when
    it did not within timeout_ms, None when there is nothing to test (no basemap, or not an XYZ one)."""
    base = layouts._basemap(project)
    if base is None or base.providerType() != "wms":
        return None
    m = re.search(r"(?:^|&)url=([^&]+)", base.source())
    if not m or "type=xyz" not in base.source():
        return None
    url = QUrl.fromPercentEncoding(m.group(1).encode())
    c = ws.aor.extent().center()
    from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform
    pt = QgsCoordinateTransform(ws.crs, QgsCoordinateReferenceSystem("EPSG:4326"), project).transform(c)
    z = 14
    lat = max(-85.0, min(85.0, pt.y()))
    x = int((pt.x() + 180.0) / 360.0 * 2 ** z)
    y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * 2 ** z)
    for a, b in (("{x}", x), ("{y}", y), ("{z}", z), ("{-y}", 2 ** z - 1 - y)):
        url = url.replace(a, str(b))
    fb = QgsFeedback()
    QTimer.singleShot(timeout_ms, fb.cancel)
    reply = QgsNetworkAccessManager.blockingGet(QNetworkRequest(QUrl(url)), "", True, fb)
    return reply.error() == QNetworkReply.NetworkError.NoError and len(bytes(reply.content())) > 0


def list_csv(plan):
    """Save list... of the check window: Level, Barangay, Precinct, What is wrong, What to do (no voter's name)."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Level", "Barangay", "Precinct", "What is wrong", "What to do"])
    for f in plan.findings:
        w.writerow([LEVEL_WORDS[f.level], f.where["brgy"], f.where["precinct"], f.text, f.fix])
    return out.getvalue()


# --------------------------------------------------------------------------------------------- the file

def _words(plan):
    """(the atlas word, the one-page word) of the file names: Precinct_Atlas / Precinct_Map, or for the Chapter 7 map
    Barangay_Maps / Barangay_Map."""
    return ("Barangay_Maps", "Barangay_Map") if plan.map == "ch7" else ("Precinct_Atlas", "Precinct_Map")


def file_name(plan, day=None, draft=False):
    """ATL-O1: <Town>_Precinct_Atlas_<date>.pdf (all), <Town>_Precinct_Map_<Barangay>_<date>.pdf (one barangay),
    <Town>_Precinct_Atlas_<n>_barangays_<date>.pdf (several); _DRAFT before .pdf when a page is marked DRAFT. The
    Chapter 7 map: Barangay_Maps and Barangay_Map in their place."""
    day = (day or datetime.date.today()).isoformat()
    town = safe_name(plan.town)
    many, one = _words(plan)
    if plan.kind == "all":
        stem = f"{town}_{many}_{day}"
    elif len(plan.pages) == 1:
        stem = f"{town}_{one}_{safe_name(plan.pages[0][1])}_{day}"
    else:
        stem = f"{town}_{many}_{len(plan.pages)}_barangays_{day}"
    return stem + ("_DRAFT" if draft else "") + ".pdf"


def _writable_folder(folder):
    try:
        os.makedirs(folder, exist_ok=True)
        probe = os.path.join(folder, f".atlas-write-test-{os.getpid()}")
        with open(probe, "wb") as fh:
            fh.write(b"")
        os.remove(probe)
    except OSError as exc:
        raise AtlasError(f"The atlas cannot be saved in {folder}: {exc.strerror or exc}. The town folder must be on "
                         "this computer and not read-only (not a CD or a write-protected flash drive): copy it to this "
                         "computer, open the copy, and press Make the atlas again.") from None


def _numbered(path, n):
    stem, ext = os.path.splitext(path)
    return f"{stem} ({n}){ext}"


def _place(part, target):
    """Rename the finished .part to target; when target cannot be replaced (open in a viewer on Windows, read-only),
    to 'target (2).pdf', then (3)... Returns the path used (ATL-O2)."""
    for path in [target] + [_numbered(target, n) for n in range(2, 10)]:
        if os.path.exists(path) and not os.access(path, os.W_OK):
            continue
        try:
            os.replace(part, path)
            return path
        except PermissionError:
            continue
    _remove_quietly(part)
    raise AtlasError(f"The atlas could not be saved: {os.path.basename(target)} and its numbered copies are all open "
                     "in another program. Close the PDF viewer and press Make the atlas again.")


def _remove_quietly(path):
    try:
        if os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def count_pdf_pages(path):
    with open(path, "rb") as fh:
        return len(PAGE_RE.findall(fh.read()))


class _Progress:
    """Feeds the caller's feedback from one export of a run that has `parts` exports: progress, Stop, and which
    barangay is being printed (on_page(number, total, name))."""

    def __init__(self, outer, plan, part=0, parts=1, on_page=None):
        self.outer, self.plan, self.part, self.parts, self.on_page = outer, plan, part, parts, on_page
        self.inner = QgsFeedback()
        self.done = 0
        self.inner.progressChanged.connect(self._changed)

    def start(self):
        """The first page: QGIS sends no progress for it (the progress is already 0)."""
        if self.on_page and self.plan.pages:
            self.done = 1
            self.on_page(1, len(self.plan.pages), self.plan.pages[0][1])
        return self.inner

    def _changed(self, pct):
        total = len(self.plan.pages)
        self.done = min(total, int(pct * total / 100.0 + 0.5) + 1) if total else 0
        if self.outer is not None:
            self.outer.setProgress((self.part + pct / 100.0) * 100.0 / self.parts)
        if self.on_page and total:
            self.on_page(self.done, total, self.plan.pages[self.done - 1][1])
        if self.outer is not None and self.outer.isCanceled():
            self.inner.cancel()


MODES = ("clean", "without", "draft")


def make_atlas(ws, settings, kind="all", keys=None, mode="clean", out_folder=None, per_barangay=False, feedback=None,
               project=None, day=None, on_page=None, probe=None):
    """Make the atlas PDF. Plans again first (ATL-S3) and uses that plan. Barangays without precincts are left out and
    named. FIX FIRST barangays, by `mode`: 'without' leaves them out (ATL-D2), 'draft' prints their pages with the red
    DRAFT band and _DRAFT in the file name (ATL-D1); 'clean' refuses while there are any. Raises AtlasError (plain
    words) or AtlasStopped; returns AtlasResult."""
    if mode not in MODES:
        raise ValueError(f"atlas mode {mode!r}")
    t0 = time.time()
    project = project or QgsProject.instance()
    plan = plan_atlas(ws, settings, kind, keys, project, probe=probe)
    if plan.blocked_text:
        raise AtlasError(plan.blocked_text)
    bad = plan.fix_pages()
    draft_names, fixed_out = [], []
    if bad and mode == "clean":
        raise AtlasError(f"{_n(len(bad), 'barangay needs', 'barangays need')} fixing first: "
                         f"{', '.join(n for _k, n in bad)}. Fix {'it' if len(bad) == 1 else 'them'}, or press Make the "
                         "atlas again and choose to leave them out or to print them marked DRAFT.")
    if bad and mode == "without":
        if len(bad) == len(plan.pages):
            raise AtlasError("Every page needs fixing first, so leaving them out leaves nothing to print. Fix the "
                             "problems (press Check first to see them), or print the pages marked DRAFT.")
        fixed_out = [n for _k, n in bad]
        plan.settings = dict(plan.settings, exclude_brgys=[k for k, _n_ in bad])
    elif bad and mode == "draft":
        draft_names = [n for _k, n in bad]
        plan.settings = dict(plan.settings, draft_keys=[layouts.ALL_PAGES] if plan.town_fix else [k for k, _n_ in bad])
    if bad and mode != "clean":           # the same plan, printed without those pages or with the DRAFT band
        plan.layout = layouts.barangay_layout(ws, plan.settings, project)   # (the Chapter 7 map has no FIX FIRST)
        plan.pages = _pages(plan.layout)
    folder = out_folder or os.path.join(ws.folder, "maps", "atlas")
    _writable_folder(folder)
    target = os.path.join(folder, file_name(plan, day, draft=bool(draft_names)))
    part = target + ".part"
    _remove_quietly(part)
    parts = 2 if per_barangay else 1
    prog = _Progress(feedback, plan, 0, parts, on_page)
    try:
        result, err = layouts.export_atlas_pdf(plan.layout, part, DPI, prog.start())
    except Exception:
        _remove_quietly(part)
        raise
    if result == QgsLayoutExporter.ExportResult.Canceled or (feedback is not None and feedback.isCanceled()):
        _remove_quietly(part)
        raise AtlasStopped(prog.done, len(plan.pages))
    if result != QgsLayoutExporter.ExportResult.Success or not os.path.exists(part):
        _remove_quietly(part)
        raise AtlasError(_export_failed(result, err, folder))
    pages = count_pdf_pages(part)
    path = _place(part, target)
    res = AtlasResult(path=path, pages=pages, bytes=os.path.getsize(path), seconds=0.0,
                      barangays=[name for _k, name in plan.pages], left_out=list(plan.left_out), wanted_path=target,
                      draft_names=draft_names, fixed_out=fixed_out)
    if per_barangay:
        res.each_folder, res.each_files = _each(plan, folder, day, feedback, on_page)
    res.seconds = time.time() - t0
    return res


def _export_failed(result, err, folder):
    if result == QgsLayoutExporter.ExportResult.FileError:
        return (f"The atlas could not be written in {folder}. Check that the disk is not full and that the folder is "
                "not read-only, then press Make the atlas again.")
    return ("The atlas could not be made" + (f": {err}" if err else "") + ". Nothing was saved and your map is "
            "unchanged. Press Make the atlas again; if it happens again, tell the PES.")


def _each(plan, folder, day, feedback, on_page):
    """'Also one PDF for each barangay': <folder>/<date>_by_barangay/<Town>_Precinct_Map_<Barangay>_<date>.pdf (the
    Chapter 7 map: _Barangay_Map_), built in a hidden folder and moved in only when all are made (a file open in a
    viewer gets ' (2)')."""
    day_s = (day or datetime.date.today()).isoformat()
    final = os.path.join(folder, f"{day_s}_by_barangay")
    tmp = os.path.join(folder, f".{day_s}_by_barangay.part-{os.getpid()}")
    _remove_quietly(tmp)
    os.makedirs(tmp)
    town = safe_name(plan.town)
    ok = plan.layout.atlas().setFilenameExpression(   # as workspace.safe_name: runs of other characters become one _
        f"'{town}_{_words(plan)[1]}_' || regexp_replace(regexp_replace(\"BRGY\", '[^A-Za-z0-9]+', '_'), '^_+|_+$', '') "
        f"|| '_{day_s}' || CASE WHEN {layouts.draft_expression()} THEN '_DRAFT' ELSE '' END")
    if isinstance(ok, tuple):
        ok = ok[0]
    if ok is False:
        raise AtlasError("The file names for one PDF per barangay could not be set. Untick 'Also one PDF for each "
                         "barangay' and press Make the atlas again; tell the PES.")
    prog = _Progress(feedback, plan, 1, 2, on_page)
    st = layouts.pdf_settings(DPI)
    st.exportMetadata = False
    res = QgsLayoutExporter.exportToPdfs(plan.layout.atlas(), os.path.join(tmp, "map.pdf"), st, prog.start())
    result, err = (res[0], res[1] or "") if isinstance(res, tuple) else (res, "")
    if result == QgsLayoutExporter.ExportResult.Canceled or (feedback is not None and feedback.isCanceled()):
        _remove_quietly(tmp)
        raise AtlasStopped(prog.done, len(plan.pages))
    if result != QgsLayoutExporter.ExportResult.Success:
        _remove_quietly(tmp)
        raise AtlasError(_export_failed(result, err, folder))
    os.makedirs(final, exist_ok=True)
    placed = [_place(os.path.join(tmp, name), os.path.join(final, name))
              for name in sorted(os.listdir(tmp)) if name.lower().endswith(".pdf")]
    _remove_quietly(tmp)
    return final, placed
