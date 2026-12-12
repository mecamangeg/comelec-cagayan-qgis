"""Start a town and Start all (beta8): a town's map file made from the files the dry run checked, by fixed rules.

No AI and no internet: this module never imports chat, ai_job or companion, and making a town reads only files on
this computer (test_batch proves both; only a kit's PDFs may use the online satellite background, as the Cagayan
kits do). Everything happens in a private QgsProject, never the EO's, inside a folder of its own (<Town>_start.part)
whose files get their real names only when the town is whole and checked: Stop or a failure leaves nothing behind.

  prepare(tc, folder, ...)            the town's workspace: barangays by code, POP, roads, sure voting centers
  planner(scan, code7, tc)            the dry run's W-N7 (inputs.check_town), by the same code as Make
  start_town(tc, out_dir, ...)        the wizard's "Make my town map": gpkg, qgz and start report in out_dir
  start_all(scan, prov, out_dir, ...) Start all (D25): one kit folder per town (kit.make_kit) and Start_report.csv
  write_index(out_dir, made)          Kits_index.csv (1.4.0): every kit in out_dir, its kit ID, town, sources, counts
                                      and findings; the provincial office finds a returned map's kit by it
"""
import csv
import datetime
import gc
import json
import os
import re
import tempfile
import time
import traceback

from qgis.core import (Qgis, QgsApplication, QgsCoordinateTransform, QgsFeature, QgsFeatureRequest, QgsGeometry,
                       QgsMessageLog, QgsProject, QgsVectorLayer)

from . import inputs, kit, pop_import, pop_table, territories, workspace
from .compat import log_text
from .pop_check import LEVEL_WORDS

STEPS = ("Copying the barangays", "Loading the POP", "Adding the roads", "Placing voting centers",
         "Drawing temporary territories", "Checking the result", "Saving")
COPY, POP, ROADS, VCS, DRAW, CHECK, SAVE = range(len(STEPS))
REPORT_CSV = "Start_report.csv"
REPORT_COLUMNS = ["Town", "PSGC", "Result", "Why", "Barangays", "Temporary territories", "Still to draw",
                  "Voting centers placed", "Voting centers to place", "Kit folder", "Seconds"]
# the index of all kits (1.4.0, phase 4): one row per kit in the folder; the office finds a return's kit by its ID
INDEX_CSV = "Kits_index.csv"           # returns.INDEX_CSV
INDEX_COLUMNS = ["Kit ID", "Town", "PSGC", "Province", "Issued", "Kit folder", "Kit ZIP", "POP file", "POP date",
                 "POP SHA-256", "Boundaries", "Roads", "Roads date", "Add-on version", "Barangays",
                 "Precinct territories", "Drawn", "Temporary drafts", "Registered voters", "Findings"]
FINDINGS_SHOWN = 8                     # an index row names this many of the dry run's findings, then "and N more"

# DepEd's short forms, spelled out before a school's name is compared with the POP's voting center (section 4: a
# voting center is placed only when exactly one school in its barangay has its name). Measured on the 29 Cagayan
# POPs on 7 Dec 2026: 88 placed, none wrong in the misses looked at; the rest are left to place.
SCHOOL_WORDS = {"ES": "ELEMENTARY SCHOOL", "CES": "CENTRAL ELEMENTARY SCHOOL", "CS": "CENTRAL SCHOOL",
                "PS": "PRIMARY SCHOOL", "IS": "INTEGRATED SCHOOL", "HS": "HIGH SCHOOL", "NHS": "NATIONAL HIGH SCHOOL",
                "NATL": "NATIONAL", "ELEM": "ELEMENTARY", "SCH": "SCHOOL", "STA": "SANTA", "STO": "SANTO"}
NAME_FIELDS = ("NAME", "ROAD_NAME", "RD_NAME", "STREET", "STR_NAME")


class StartError(Exception):
    """Why a town was not made, in plain words. Nothing of that town was saved."""


class StartExists(StartError):
    """The town's map file (or kit) is already in the folder: it is never overwritten."""


class StartStopped(StartError):
    """The EO pressed Stop."""


def _log(text):
    QgsMessageLog.logMessage(log_text(text), "COMELEC Cagayan QGIS", Qgis.MessageLevel.Warning)


class _Run:
    """progress(step, text) and Stop between the steps."""

    def __init__(self, progress, cancelled):
        self.progress, self.cancelled = progress, cancelled

    def at(self, step, text=None):
        self.stop_if_asked()
        if self.progress is not None:
            self.progress(step, text or STEPS[step])

    def stop_if_asked(self):
        if self.cancelled is not None and self.cancelled():
            raise StartStopped("Stopped. Nothing was saved.")


# ------------------------------------------------------------------------------------------------------ the parts
def school_key(name):
    """'ALINUNU ELEMENTARY SCHOOL, ALINUNU, ABULUG, CAGAYAN' and 'Alinunu ES' -> 'ALINUNU ELEMENTARY SCHOOL'."""
    t = str(name or "").split(",")[0].upper().replace("'", "")
    return " ".join(SCHOOL_WORDS.get(w, w) for w in re.sub(r"[^A-Z0-9]+", " ", t).split())


def _lines(geom):
    """The single 2D lines of a geometry (the roads table holds LineStrings)."""
    out = []
    for part in (geom.asGeometryCollection() if geom.isMultipart() else [geom]):
        if part.isEmpty() or part.type() != Qgis.GeometryType.Line or part.length() <= 0:
            continue
        part = QgsGeometry(part)
        part.get().dropZValue()
        part.get().dropMValue()
        out.append(part)
    return out


def _outline(ws):
    return QgsGeometry.unaryUnion([f.geometry() for f in ws.aor.getFeatures()])


def add_roads(ws, item):
    """The road pieces of the roads file that lie in the town, cut at its outline, into the workspace's roads (NAME
    where the file has a name column, TYPE from the road-type column the scan found). Returns the number added."""
    src = QgsVectorLayer(item.source, "roads", "ogr")
    if not src.isValid():
        raise StartError(f"The roads file {item.name} could not be opened. Nothing was saved.")
    town = _outline(ws)
    to_src = QgsCoordinateTransform(ws.crs, src.crs(), QgsProject.instance())
    to_ws = QgsCoordinateTransform(src.crs(), ws.crs, QgsProject.instance())
    engine = QgsGeometry.createGeometryEngine(town.constGet())
    engine.prepareGeometry()
    names = {n.upper(): n for n in src.fields().names()}
    name_f = next((names[k] for k in NAME_FIELDS if k in names), None)
    type_f = (item.fields or {}).get("type")
    type_f = type_f if type_f in src.fields().names() else None
    fields = ws.roads.fields()
    feats = []
    req = QgsFeatureRequest().setFilterRect(to_src.transformBoundingBox(town.boundingBox()))
    for f in src.getFeatures(req):
        g = QgsGeometry(f.geometry())
        if g.isEmpty():
            continue
        g.transform(to_ws)
        if not engine.intersects(g.constGet()):
            continue
        cut = g if engine.contains(g.constGet()) else g.intersection(town)
        nm = kit._txt(f[name_f])[:80] if name_f else ""
        tp = kit._txt(f[type_f])[:30] if type_f else ""
        for part in _lines(cut):
            nf = QgsFeature(fields)
            nf.setGeometry(part)
            nf["NAME"], nf["TYPE"] = nm or None, tp or None
            feats.append(nf)
    if feats and not ws.roads.dataProvider().addFeatures(feats)[0]:
        raise StartError(f"The roads could not be saved in the map file ({ws.roads.dataProvider().lastError()}). "
                         "Nothing was saved.")
    ws.roads.updateExtents()
    ws.roads.reload()
    return len(feats)


def _pop_centers(ws):
    """{barangay key: {voting center name}} of the POP stored in the workspace: each territory's and each spin-off's
    that votes elsewhere."""
    from .voting_centers import spins_of
    out = {}
    for r in pop_table.load(ws.gpkg).rows.values():
        key = pop_table._key(r.get("BRGY_CODE"), r.get("BRGY"))
        names = out.setdefault(key, set())
        if kit._txt(r.get("VC_NAME")):
            names.add(kit._txt(r.get("VC_NAME")))
        names.update(kit._txt(d.get("vc")) for d in spins_of(r).values() if kit._txt(d.get("vc")))
    return out


def place_voting_centers(ws, item):
    """Section 4 and W5: a POP voting center is placed on the one school of its barangay that has its name (the POP's
    name before the first comma, DepEd's ES, NHS... spelled out). Two schools with the name, or none, and it is left
    for the EO to place: a wrong pin is worse than none. Returns (placed [names], to place [names])."""
    want = _pop_centers(ws)
    every = sorted({n for names in want.values() for n in names})
    if item is None or not every:
        return [], every
    src = QgsVectorLayer(item.source, "schools", "ogr")
    name_f = (item.fields or {}).get("name")
    if not src.isValid() or name_f not in src.fields().names():
        return [], every
    engines = []
    for b in ws.barangays.getFeatures():
        e = QgsGeometry.createGeometryEngine(b.geometry().constGet())
        e.prepareGeometry()
        engines.append((kit._txt(b["BRGY_CODE"]) or kit._txt(b["BRGY"]), b, e))
    town = _outline(ws)
    to_src = QgsCoordinateTransform(ws.crs, src.crs(), QgsProject.instance())
    to_ws = QgsCoordinateTransform(src.crs(), ws.crs, QgsProject.instance())
    inside = {}
    req = QgsFeatureRequest().setFilterRect(to_src.transformBoundingBox(town.boundingBox()))
    for f in src.getFeatures(req):
        g = QgsGeometry(f.geometry())
        if g.isNull() or g.isEmpty() or g.type() != Qgis.GeometryType.Point:
            continue
        g.transform(to_ws)
        pts = g.asMultiPoint() if g.isMultipart() else [g.asPoint()]
        if not pts:
            continue
        pg = QgsGeometry.fromPointXY(pts[0])
        for key, _b, e in engines:
            if e.contains(pg.constGet()):
                inside.setdefault(key, []).append((school_key(f[name_f]), pg))
                break
    fields = ws.voting_centers.fields()
    copy = [n for n in fields.names() if n in ("REG", "REG_CODE", "PROV", "PROV_CODE", "CITY_MUN", "CM_CODE", "DIST",
                                               "DIST_CODE", "BRGY", "BRGY_CODE")]
    by_key = {key: b for key, b, _e in engines}
    placed, todo, feats = [], [], []
    for key, names in sorted(want.items()):
        for name in sorted(names):
            hits = [pg for k, pg in inside.get(key, []) if k and k == school_key(name)]
            if len(hits) != 1 or key not in by_key:
                todo.append(name)
                continue
            nf = QgsFeature(fields)
            nf.setGeometry(hits[0])
            for n in copy:
                nf[n] = by_key[key][n]
            nf["VC_NAME"] = name
            feats.append(nf)
            placed.append(name)
    if feats and not ws.voting_centers.dataProvider().addFeatures(feats)[0]:
        raise StartError("The voting centers could not be saved in the map file "
                         f"({ws.voting_centers.dataProvider().lastError()}). Nothing was saved.")
    ws.voting_centers.updateExtents()
    ws.voting_centers.reload()
    return sorted(set(placed)), sorted(set(todo) - set(placed))


def prepare(tc, folder, project=None, qgz=None, run=None, district="", vcs=True):
    """The town's workspace in `folder`: its barangays copied from the barangay map by code (outlines repaired in the
    copy only), the town's POP rows joined to them as the dry run matched them (tc.row_brgy: codes first, names only
    for a row without a code), the roads inside the town, and (vcs) the voting centers that can be placed for certain.
    qgz: also write the QGIS project there, set up in `project` (styles, forms, basemaps; relative paths).
    Returns (Workspace, info)."""
    run = run or _Run(None, None)
    try:
        return _prepare(tc, folder, project, qgz, run, district, vcs, {})
    except BaseException as exc:
        # the failed steps' layers would live on in the traceback's frames: let them go now, so the folder can be
        # removed (Windows keeps an open file); the traceback keeps its lines for the log
        traceback.clear_frames(exc.__traceback__)
        gc.collect()
        QgsApplication.processEvents()
        raise


def _prepare(tc, folder, project, qgz, run, district, vcs, info):
    run.at(COPY, f"Copying the {len(tc.barangays):,} barangays of {tc.name}")
    src = QgsVectorLayer(tc.barangay_map.source, "barangay map", "ogr")
    if not src.isValid():
        raise StartError(f"The barangay map {tc.barangay_map.name} could not be opened. Nothing was saved.")
    try:
        built = workspace.build_workspace(src, tc.mapping, tc.name, folder, district=district, citymun_code=tc.code,
                                          display_name=tc.name)
    except ValueError as exc:
        raise StartError(f"{exc} Nothing was saved.") from None
    src = None
    gpkg = os.path.join(folder, f"{kit.slug(tc.name)}_Precincts.gpkg")
    if os.path.abspath(built) != os.path.abspath(gpkg):
        os.replace(built, gpkg)     # 'Peñablanca' -> Penablanca_Precincts.gpkg, as the kits name it
    layers = workspace.check_workspace(gpkg)
    if qgz:
        ws, info["setup_problems"] = kit.write_project(project, layers, gpkg, qgz, tc.name)
    else:
        ws = workspace.Workspace(dict(layers), gpkg)
    info["barangays"] = ws.barangays.featureCount()

    run.at(POP, f"Loading the POP ({os.path.basename(tc.pop.path)})")
    headers, rows = inputs.town_rows(tc)
    info["pop"] = pop_import.import_pop(ws, tc.pop.path, tc.pop_mapping, rows=rows, headers=headers,
                                        brgy_code=lambda r: tc.row_brgy.get(r.get("_row")))
    from . import quick
    quick._record_file(ws, tc.pop.path)    # 1.4.0: the POP's file, fingerprint and date, as Import POP records them
    run.at(ROADS)
    info["roads"] = add_roads(ws, tc.roads) if tc.roads is not None else 0
    if tc.roads is not None:               # 1.4.0: the kit's list of sources names the roads and their date
        when = tc.roads.date or (datetime.date.fromtimestamp(tc.roads.mtime).isoformat() if tc.roads.mtime else "")
        try:
            workspace.write_meta(ws.gpkg, ROADS_SOURCE=tc.roads.name, ROADS_DATE=when)
        except Exception:  # noqa: BLE001 - provenance only
            pass   # nosec B110
    if vcs:
        run.at(VCS)
        info["placed"], info["to_place"] = place_voting_centers(ws, tc.schools)
    return ws, info


def _draw(ws, run, day, project):
    """draft_town with progress and Stop between barangays; Stop raises StartStopped."""
    def progress(done, total, name):
        if run.progress is not None:
            run.progress(DRAW, f"Drawing temporary territories: {done:,} of {total:,} barangays"
                         + (f" ({name})" if name else ""))
    run.at(DRAW)
    rep = territories.draft_town(ws, progress=progress, cancel=run.cancelled, day=day, project=project)
    if rep.get("cancelled"):
        raise StartStopped("Stopped. Nothing was saved.")
    return rep


def _close(project, ws):
    """Let the private project and the layers go, so the file can be renamed (Windows keeps an open file)."""
    if ws is not None:
        ws.layers.clear()
    if project is not None:
        project.clear()
    gc.collect()
    QgsApplication.processEvents()


def _ways(report):
    out = {}
    for b in report.get("barangays", []):
        out[b["way_name"]] = out.get(b["way_name"], 0) + 1
    return out


def _result(tc, info, rep, t0):
    pop = info.get("pop", {})
    return {"town": tc.name, "code": tc.code, "barangays": info.get("barangays", 0), "territories": rep["drawn"],
            # precincts: the POP's established precincts (mothers and spin-offs); pop_records: the rows stored, one
            # per mother number
            "precincts": (tc.pop_totals or {}).get("est_rows") or pop.get("pop_stored", 0),
            "pop_records": pop.get("pop_stored", 0), "mothers": pop.get("mother_precincts_in_pop", 0),
            "app": len(pop.get("app_precincts", [])), "roads": info.get("roads", 0),
            "placed": info.get("placed", []), "to_place": info.get("to_place", []),
            "still_to_draw": rep.get("still_to_draw", []), "ways": _ways(rep),
            "setup_problems": info.get("setup_problems", []), "seconds": round(time.time() - t0, 1)}


def _verify(ws, result):
    """Checking the result: the file opens as a workspace and holds what was made."""
    try:
        layers = workspace.check_workspace(ws.gpkg)
    except RuntimeError as exc:
        raise StartError(f"The new map file did not open again ({exc}). Nothing was saved.") from None
    n = layers["precincts"].featureCount()
    stored = len(pop_table.load(ws.gpkg).rows)
    layers = None
    if n != result["territories"]:
        raise StartError(f"The new map file holds {n:,} territories, not the {result['territories']:,} drawn. "
                         "Nothing was saved. Make the town again.")
    if stored != result["pop_records"]:
        raise StartError(f"The new map file holds {stored:,} POP rows, not {result['pop_records']:,}. Nothing was "
                         "saved. Make the town again.")


# ---------------------------------------------------------------------------------------------- the dry run's plan
def planner(scan, code7, tc):
    """W-N7 of the dry run (inputs.check_town): how each barangay's temporary territories would be made, worked out by
    the same code as Make on a throwaway copy of the town (a temporary folder, deleted at once; the EO's files and
    folders are not touched). {map code: way}; barangays with no POP precinct and POP barangays not on the map are
    left out (W-C7 and W-C6 list them)."""
    work = tempfile.mkdtemp(prefix="comelec_check_")
    ws = None
    try:
        ws, _info = prepare(tc, work, vcs=False)
        rows = territories.plan_ways(ws)
        return {r["key"]: r["way"] for r in rows
                if r["way"] != territories.NO_POP and r["reason"] != "not on the map"}
    finally:
        _close(None, ws)
        ws = None
        kit._remove(work)


# ------------------------------------------------------------------------------------------------- one town
def town_files(tc):
    """{'gpkg', 'qgz', 'report'}: the names Start a town gives its three files."""
    s = kit.slug(tc.name)
    return {"gpkg": f"{s}_Precincts.gpkg", "qgz": f"{s}_Precincts.qgz", "report": f"{s}_start_report.txt"}


def already_there(tc, out_dir):
    """The first of the town's three files already in out_dir, or None (screen 4 refuses that folder)."""
    for name in town_files(tc).values():
        if os.path.exists(os.path.join(out_dir, name)):
            return name
    return None


def start_town(tc, out_dir, progress=None, cancelled=None, day=None, district=""):
    """The wizard's "Make my town map" (screens 4 to 6): <Town>_Precincts.gpkg, <Town>_Precincts.qgz and
    <Town>_start_report.txt in out_dir, made whole in <Town>_start.part, checked, then renamed. Never overwrites
    (StartExists). progress(step, text): step one of STEPS. cancelled() -> True: Stop, StartStopped, nothing left.
    Returns the Done screen's figures: town, barangays, territories, precincts, mothers, placed, to_place,
    still_to_draw, ways, files, seconds."""
    if not tc.can_make:
        raise StartError(f"{tc.name} has something to fix first (see Check my files). Nothing was made.")
    t0 = time.time()
    run = _Run(progress, cancelled)
    names = town_files(tc)
    final = {k: os.path.join(out_dir, v) for k, v in names.items()}
    there = already_there(tc, out_dir)
    if there:
        raise StartExists(f"{there} is already in {out_dir}. Nothing was changed. Choose another folder: I never "
                          "overwrite a map file.")
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as exc:
        raise StartError(f"I cannot save in {out_dir} ({exc.strerror or exc}). Choose another folder, for example "
                         "Documents.") from None
    part = os.path.join(out_dir, f"{kit.slug(tc.name)}_start.part")
    kit._remove(part)
    os.makedirs(part)
    project, ws = QgsProject(), None
    day = day or datetime.date.today()
    try:
        ws, info = prepare(tc, part, project, qgz=os.path.join(part, names["qgz"]), run=run, district=district)
        rep = _draw(ws, run, day, project)
        result = _result(tc, info, rep, t0)
        run.at(CHECK)
        _verify(ws, result)
        run.at(SAVE)
        gpkg = ws.gpkg
        with open(os.path.join(part, names["report"]), "w", encoding="utf-8", newline="\r\n") as fh:
            fh.write(start_report(tc, result, day))
        _close(project, ws)
        ws = project = None
        if not kit.close_gpkg(gpkg):
            raise StartError(f"The new map file {os.path.basename(gpkg)} is still in use, so it cannot get its name. "
                             "Nothing was saved. Close other programs using it and make the town again.")
        run.stop_if_asked()
        moved = []
        try:
            for k in ("gpkg", "qgz", "report"):
                kit._rename(os.path.join(part, names[k]), final[k])
                moved.append(final[k])
        except OSError as exc:
            for p in moved:
                kit._remove(p)
            raise StartError(f"The files could not get their names in {out_dir} ({exc.strerror or exc}). Nothing was "
                             "saved. Make the town again.") from None
        kit._remove(part)
        result["files"] = final
        result["seconds"] = round(time.time() - t0, 1)
        return result
    except BaseException:
        _close(project, ws)
        ws = project = None
        kit._remove(part)
        raise


def start_report(tc, result, day):
    """<Town>_start_report.txt: what I found and what I made. Barangay names, numbers and counts only: no person's
    name (the POP holds none, and none is written)."""
    ways = result["ways"]
    out = [f"{kit.PRODUCT}: Start a town", f"{tc.name}, {tc.province}".rstrip(", "),
           f"Made on {kit.long_date(day)} with add-on {kit.addon_version()}.",
           "No AI was used: fixed rules drew the temporary territories. Nothing was sent anywhere.", "",
           "WHAT I MADE",
           f"  {result['barangays']:,} barangays, {result['territories']:,} TEMPORARY territories, POP of "
           f"{result['precincts']:,} precincts ({result['mothers']:,} mother precincts"
           + (f", {result['app']:,} APP precincts with no territory" if result["app"] else "") + ").",
           f"  {result['roads']:,} road pieces inside the town.", "",
           "HOW THE TEMPORARY TERRITORIES WERE MADE"]
    out += [f"  {n:>4}  {w}" for w, n in sorted(ways.items(), key=lambda x: -x[1])] or ["  none"]
    out += ["  Each territory's land is sized to its share of the POP voters, not to where they live. Its REMARKS",
            "  start with TEMPORARY DRAFT: move its lines to the real streets, creeks and sitio lines in 2 Draw.", ""]
    if result["still_to_draw"]:
        out.append("STILL TO DRAW (draw these yourself in 2 Draw)")
        out += [f"  {s['name']}: {s['numbers']} ({s['reason']})" for s in result["still_to_draw"]]
        out.append("")
    out.append("VOTING CENTERS")
    out.append(f"  Placed: {len(result['placed']):,} (the only school of its barangay with the POP's name).")
    out.append(f"  To place yourself: {len(result['to_place']):,}.")
    out += [f"    {n}" for n in result["to_place"]]
    out.append("")
    c = tc.counts()
    out.append(f"WHAT THE CHECK FOUND: {c['fix']} to fix first, {c['check']} to check, {c['note']} good to know")
    for f in tc.findings:
        where = ", ".join(x for x in (f.where.get("file", ""), f.rows_text(), f.where.get("brgy", "")) if x)
        out.append(f"  {LEVEL_WORDS[f.level]:<13} {f.text}" + (f" [{where}]" if where else ""))
        if f.fix:
            out.append(f"  {'':<13} What to do: {f.fix}")
    if result["setup_problems"]:
        out += ["", "THE QGIS PROJECT"] + [f"  Saved without its {p}" for p in result["setup_problems"]]
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------------------------------------- Start all
def _town_pop_csv(tc, folder):
    """The town's POP rows alone, as a CSV in the work folder (make_kit keeps only the columns the add-on reads)."""
    headers, rows = inputs.town_rows(tc)
    path = os.path.join(folder, f"POP_{kit.slug(tc.name)}_rows.csv")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        for r in rows:
            w.writerow([r.get(h, "") for h in headers])
    return path


def _write_report(out_dir, rows):
    path = os.path.join(out_dir, REPORT_CSV)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, REPORT_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)
    return path


def _findings_text(tc):
    """The dry run's PLEASE CHECK and GOOD TO KNOW rows of a town, in one cell of the index."""
    rows = [f"{LEVEL_WORDS.get(f.level, f.level)}: {f.text}" for f in tc.findings if f.level != "fix"]
    more = len(rows) - FINDINGS_SHOWN
    return " | ".join(rows[:FINDINGS_SHOWN]) + (f" | and {more} more" if more > 0 else "")


def write_index(out_dir, made=None):
    """Kits_index.csv in out_dir (1.4.0): one row per kit there (EO_Kit_<Town> folders, read from their map files:
    kit ID, town, the day issued, the sources), with the counts and the dry run's findings Start all had when it made
    the kit (`made`: {kit ID: {column: value}}), else those of the index as it was. A kit whose folder is gone keeps
    its row while its ZIP is there. Rewritten whole after each town; returns its path."""
    from .returns import _meta_of, read_index
    made = made or {}
    old = {r.get("Kit ID"): r for r in read_index(out_dir) if r.get("Kit ID")}
    rows = []
    for name in sorted(os.listdir(out_dir)):
        full = os.path.join(out_dir, name)
        if not name.startswith("EO_Kit_") or not os.path.isdir(full) or name.endswith(".part"):
            continue
        maps = [n for n in os.listdir(full) if n.endswith("_Precincts.gpkg")]
        meta = _meta_of(os.path.join(full, maps[0])) if len(maps) == 1 else {}
        kit_id = meta.get("KIT_ID") or ""
        if not kit_id:
            continue
        try:
            src = json.loads(meta.get("KIT_SOURCES") or "{}")
        except ValueError:
            src = {}
        src = src if isinstance(src, dict) else {}
        row = dict(old.get(kit_id) or {})
        row.update({"Kit ID": kit_id, "Town": meta.get("CITY_MUN") or row.get("Town", ""),
                    "PSGC": row.get("PSGC") or meta.get("CM_CODE") or "", "Province": meta.get("PROV") or "",
                    "Issued": meta.get("KIT_VERSION") or "", "Kit folder": name,
                    "Kit ZIP": name + ".zip" if os.path.isfile(full + ".zip") else "",
                    "POP file": src.get("pop_file", ""), "POP date": src.get("pop_date", ""),
                    "POP SHA-256": src.get("pop_sha256", ""), "Boundaries": src.get("boundaries", ""),
                    "Roads": src.get("roads", ""), "Roads date": src.get("roads_date", ""),
                    "Add-on version": src.get("addon_version", "")})
        row.update(made.get(kit_id) or {})
        rows.append({c: row.get(c, "") for c in INDEX_COLUMNS})
    listed = {r["Kit ID"] for r in rows}
    for kit_id, r in old.items():
        if kit_id not in listed and r.get("Kit ZIP") and os.path.isfile(os.path.join(out_dir, r["Kit ZIP"])):
            rows.append({c: r.get(c, "") for c in INDEX_COLUMNS})
    rows.sort(key=lambda r: (r["Town"].upper(), r["Issued"], r["Kit ID"]))
    path = os.path.join(out_dir, INDEX_CSV)
    with open(path + ".part", "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, INDEX_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    os.replace(path + ".part", path)
    return path


def _first_fix(tc):
    f = next((f for f in tc.findings if f.level == "fix"), None)
    return f"FIX FIRST: {f.text}" if f else "FIX FIRST"


def start_all(scan, prov, out_dir, checks=None, progress=None, cancelled=None, day=None, probe=None, codes=None):
    """Start all (D25): every town of the province `prov` ('PH02015') made into its own kit folder in out_dir, the same
    kit as Cagayan's (kit.make_kit): EO_Kit_<Town>/ and EO_Kit_<Town>.zip.

    A town with a FIX FIRST row is skipped and named; a town whose kit is already there is skipped, so Start all again
    carries on after a Stop; a town that fails is listed with its reason and the others are still made. A town whose
    files changed since its check (checks: {code: TownCheck} of the dry run) is checked again first.
    Start_report.csv in out_dir lists every town and is rewritten after each one, and so is Kits_index.csv
    (write_index: every kit in out_dir, with its kit ID, sources, counts and findings).
    codes: only these towns of the province (default: every town).
    probe: make_kit's online-basemap test (None: the atlas's; a test passes one that answers None).
    progress(i, n, town, text): i counts from 0. cancelled() -> True stops: the town being made leaves nothing, the
    towns made before it stay. Returns {"towns": [row], "made", "skipped", "failed", "stopped", "report", "index",
    "seconds"}."""
    t0 = time.time()
    day = day or datetime.date.today()
    towns = scan.towns_of(prov)
    if codes is not None:
        want = {inputs.town_code(c) or c for c in codes}
        towns = [t for t in towns if t.code in want]
    checks = dict(checks or {})
    os.makedirs(out_dir, exist_ok=True)
    rows, stopped = [], False
    counts = {"made": 0, "skipped": 0, "failed": 0}
    made = {}                    # {kit ID: the index's counts and findings} of the kits made now

    def row(t, result, why="", res=None, folder="", secs=0.0):
        res = res or {}
        return {"Town": t.name, "PSGC": t.code, "Result": result, "Why": why,
                "Barangays": res.get("barangays", len(t.barangays)), "Temporary territories": res.get("territories", ""),
                "Still to draw": len(res["still_to_draw"]) if "still_to_draw" in res else "",
                "Voting centers placed": len(res["placed"]) if "placed" in res else "",
                "Voting centers to place": len(res["to_place"]) if "to_place" in res else "",
                "Kit folder": os.path.basename(folder) if folder else "", "Seconds": round(secs, 1) if secs else ""}

    for i, t in enumerate(towns):
        if stopped or (cancelled is not None and cancelled()):
            stopped = True
            rows.append(row(t, "Not started", "Start all was stopped before this town."))
            continue
        folder = kit.kit_folder(out_dir, t.name)
        say = (lambda text, i=i, t=t: progress(i, len(towns), t.name, text)) if progress is not None else None
        if os.path.exists(folder) or os.path.exists(folder + ".zip"):
            counts["skipped"] += 1
            rows.append(row(t, "Already made", "Its kit is already in the folder: nothing was changed.",
                            folder=folder))
            _write_report(out_dir, rows)
            continue
        if say:
            say("Checking the files")
        tc = checks.get(t.code)
        if tc is None or inputs.is_stale(scan, tc.stamp):
            tc = inputs.check_town(scan, t.code, out_dir=out_dir)
        if not tc.can_make:
            counts["skipped"] += 1
            rows.append(row(t, "Skipped", _first_fix(tc)))
            _write_report(out_dir, rows)
            continue
        t1 = time.time()
        work = os.path.join(out_dir, f"{kit.slug(t.name)}_start.part")
        kit._remove(work)
        os.makedirs(work)
        project, ws = QgsProject(), None
        run = _Run((lambda step, text: say(text)) if say else None, cancelled)
        try:
            ws, info = prepare(tc, work, run=run)
            rep = _draw(ws, run, day, project)
            res = _result(tc, info, rep, t1)
            run.at(CHECK)
            _verify(ws, res)
            gpkg = ws.gpkg
            _close(project, ws)
            ws = project = None
            if not kit.close_gpkg(gpkg):
                raise StartError(f"The map file of {t.name} is still in use, so its kit cannot be made. Nothing of "
                                 "this town was saved.")
            pop_csv = _town_pop_csv(tc, work)
            rep_kit = kit.make_kit(gpkg, pop_csv, folder, progress=(lambda text, pct: say(text)) if say else None,
                                   cancelled=cancelled, probe=probe, day=day)
            c = rep_kit.counts
            made[rep_kit.kit_id] = {"PSGC": t.code, "Barangays": c.get("barangays", ""),
                                    "Precinct territories": c.get("mothers", ""), "Drawn": c.get("drawn", ""),
                                    "Temporary drafts": c.get("drafts", ""), "Registered voters": c.get("voters", ""),
                                    "Findings": _findings_text(tc)}
            counts["made"] += 1
            rows.append(row(t, "Made", "", res, folder, time.time() - t1))
        except (StartStopped, kit.KitStopped):
            stopped = True
            rows.append(row(t, "Stopped", "Stopped while it was being made: nothing of this town was saved."))
        except kit.KitExists as exc:
            counts["skipped"] += 1
            rows.append(row(t, "Already made", str(exc), folder=folder))
        except (StartError, kit.KitError, ValueError, RuntimeError, OSError) as exc:
            counts["failed"] += 1
            _log(f"Start all, {t.name}: {traceback.format_exc()}")
            rows.append(row(t, "Not made", f"{exc}"))
        except Exception as exc:  # noqa: BLE001 - one town's surprise must not stop the province; the log has it
            counts["failed"] += 1
            _log(f"Start all, {t.name}: {traceback.format_exc()}")
            rows.append(row(t, "Not made", f"An unexpected problem ({type(exc).__name__}: {exc}). The QGIS log "
                                           "(COMELEC Cagayan QGIS tab) has the details."))
        finally:
            _close(project, ws)
            ws = project = None
            kit._remove(work)
        _write_report(out_dir, rows)
        write_index(out_dir, made)
    report = _write_report(out_dir, rows)
    index = write_index(out_dir, made)
    return {"towns": rows, **counts, "stopped": stopped, "report": report, "index": index,
            "seconds": round(time.time() - t0, 1)}
