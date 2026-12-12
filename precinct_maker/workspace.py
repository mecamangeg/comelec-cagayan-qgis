"""Create, open and find a COMELEC Cagayan QGIS workspace.

A workspace is ONE GeoPackage for one city/municipality (the Election Officer's
area of responsibility). It holds the layers in schema.LAYERS plus a small
key/value table `precinct_maker_meta`, so it can be e-mailed or copied as one file.
"""
import datetime
import math
import os
import re
import urllib.parse

from osgeo import ogr, osr
from qgis.core import (QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeatureRequest,
                       QgsGeometry, QgsProject, QgsVectorLayer)

from . import schema
from .compat import log_text

ROLE_KEY = "precinct_maker/role"
# Layers made on demand, not by every workspace: street blocks (phase 2, blocks.py). A workspace without them is
# complete and behaves exactly as before; when the file has them, they are loaded with it.
OPTIONAL_ROLES = ("blocks",)
META_TABLE = "precinct_maker_meta"
PLUGIN_VERSION = "1.4.0-beta1"
STORAGE_EPSG = 4326  # the COMELEC QGIS Manual / instructor standard

ogr.UseExceptions()
osr.UseExceptions()


def safe_name(text):
    return re.sub(r"[^A-Za-z0-9]+", "_", text or "").strip("_") or "Workspace"


def utm_epsg(lon, lat):
    zone = int(math.floor((lon + 180) / 6)) + 1
    return (32600 if lat >= 0 else 32700) + zone


# --------------------------------------------------------------------------- creation

def _create_gpkg(path, epsg, rows, meta):
    """Create the GeoPackage and write all initial data in ONE OGR session.

    rows: {role: [(wkb_bytes, {field: value}), ...]}. Writing everything before QGIS opens
    the file avoids two database connections (GDAL + QGIS) writing at the same time.
    """
    drv = ogr.GetDriverByName("GPKG")
    ds = drv.CreateDataSource(path)
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    gtypes = {"MultiPolygon": ogr.wkbMultiPolygon, "Point": ogr.wkbPoint, "LineString": ogr.wkbLineString}
    for role, spec in schema.LAYERS.items():
        lyr = ds.CreateLayer(spec["table"], srs, gtypes[spec["geom"]], options=["FID=fid", "GEOMETRY_NAME=geom"])
        for name, kind, width in spec["fields"]:
            fd = ogr.FieldDefn(name, ogr.OFTInteger if kind == schema.INT else ogr.OFTString)
            fd.SetWidth(width)
            lyr.CreateField(fd)
        if rows.get(role):
            lyr.StartTransaction()
            for wkb, attrs in rows[role]:
                f = ogr.Feature(lyr.GetLayerDefn())
                f.SetGeometry(ogr.CreateGeometryFromWkb(wkb))
                for k, v in attrs.items():
                    if v is not None:
                        f.SetField(k, v)
                lyr.CreateFeature(f)
            lyr.CommitTransaction()
    mlyr = ds.CreateLayer(META_TABLE, None, ogr.wkbNone)
    for name in ("key", "value"):
        mlyr.CreateField(ogr.FieldDefn(name, ogr.OFTString))
    for key, value in meta.items():
        f = ogr.Feature(mlyr.GetLayerDefn())
        f.SetField("key", key)
        f.SetField("value", "" if value is None else str(value))
        mlyr.CreateFeature(f)
    ds = None


def ro_uri(path):
    """A file's SQLite address, to open it read-only: sqlite3.connect(ro_uri(path), uri=True). The path is escaped: as
    it stands, a "#", "?" or "%" in a folder's name ends or changes the path, and SQLite then opens another file, or
    makes an empty one. A drive (C:\\...) and a network folder (\\\\server\\share) work too."""
    p = os.path.abspath(path).replace(os.sep, "/")
    return "file://" + ("" if p.startswith("/") else "/") + urllib.parse.quote(p, safe="/:") + "?mode=ro"


def read_meta(gpkg):
    """Read the key/value table through QGIS (same connection pool as the map layers)."""
    lyr = QgsVectorLayer(f"{gpkg}|layername={META_TABLE}", "meta", "ogr")
    if not lyr.isValid():
        return {}
    return {f["key"]: f["value"] for f in lyr.getFeatures()}


def write_meta(gpkg, **kv):
    """Set rows of the key/value table: a key that is there gets its new value, a new key a new row. Nothing else
    changes (no new field: 1.2.2 opens the file as before). Used for the POP's provenance (pop_file, pop_sha256,
    pop_loaded_at, pop_digest, pop_new). The table is not in Undo's saved copies, but Undo of an Import POP or of
    Renumber precincts puts back the POP record from before it (pop_import.put_back_record)."""
    ds = ogr.Open(gpkg, 1)
    try:
        if ds is None or ds.GetLayerByName(META_TABLE) is None:
            raise ValueError(f"{os.path.basename(gpkg)} has no {META_TABLE} table")
        ds.StartTransaction()
        try:
            set_meta(ds, **kv)
            ds.CommitTransaction()
        except Exception:
            ds.RollbackTransaction()
            raise
    finally:
        ds = None


def set_meta(ds, **kv):
    """write_meta in a map file that is open already (an ogr dataset), as part of the caller's transaction."""
    lyr = ds.GetLayerByName(META_TABLE)
    have = {}
    for f in lyr:
        have.setdefault(f.GetField("key"), f.GetFID())
    for key, value in kv.items():
        text = "" if value is None else str(value)
        if key in have:
            f = lyr.GetFeature(have[key])
            f.SetField("value", text)
            lyr.SetFeature(f)
        else:
            f = ogr.Feature(lyr.GetLayerDefn())
            f.SetField("key", key)
            f.SetField("value", text)
            lyr.CreateFeature(f)


def build_workspace(src_layer, mapping, citymun_value, out_dir, district="", feedback=None, prov_value=None,
                    citymun_code=None, display_name=None):
    """Copy the barangays of one city/municipality into a new workspace GeoPackage.

    mapping: dict with source field names for keys brgy, brgy_code, citymun, citymun_code,
             prov, prov_code, reg, reg_code (codes/prov/reg may be '' when absent).
    prov_value narrows the match to one province when the source covers several.
    citymun_code ('PH0201506', Start a town): take the barangays whose code begins with it, whatever the names say
    (a national map is read by code, never whole by name), repair broken outlines in the new file only, and store
    the code as CM_CODE; display_name is then the town's name (CITY_MUN and the file name; default citymun_value).
    Returns the GeoPackage path. Never overwrites an existing workspace.
    """
    def log(msg):
        if feedback:
            feedback(msg)

    def quoted(v):
        return "'" + str(v).replace("'", "''") + "'"

    if citymun_code:
        feats, citymun_value = _town_features(src_layer, mapping, citymun_code), display_name or citymun_value
        if not feats:
            raise ValueError(f"No barangays of {citymun_value} ({citymun_code}) were found in the map")
    else:
        fld = mapping["citymun"]
        expr = f'"{fld}" = {quoted(citymun_value)}'
        if prov_value and mapping.get("prov"):  # town names repeat across provinces (San Jose, ...)
            expr += f' AND "{mapping["prov"]}" = {quoted(prov_value)}'
        feats = list(src_layer.getFeatures(QgsFeatureRequest().setFilterExpression(expr)))
        if not feats:
            raise ValueError(f"No barangays found where {fld} = {citymun_value}")

    # Stored in EPSG:4326 - WGS 84, as taught in the COMELEC QGIS Manual, so workspace files
    # line up with the instructor's and colleagues' files. Metric checks use MEASURE_EPSG (UTM).
    epsg = STORAGE_EPSG
    crs = QgsCoordinateReferenceSystem(f"EPSG:{epsg}")
    tr = QgsCoordinateTransform(src_layer.crs(), crs, QgsProject.instance())

    os.makedirs(out_dir, exist_ok=True)
    gpkg = os.path.join(out_dir, f"{safe_name(citymun_value)}_Precincts.gpkg")
    if os.path.exists(gpkg):
        raise FileExistsError(gpkg)

    def val(f, key):
        name = mapping.get(key) or ""
        if not name or f.fields().indexOf(name) < 0:
            return None
        v = f[name]
        return None if v is None or str(v) == "NULL" else str(v)

    first = feats[0]
    cm_code = citymun_code or val(first, "citymun_code")
    # The district the EO typed wins; else Wikipedia's list (districts.py, Question 14). A town split between
    # districts (Manila...) has none of its own: each barangay gets its own below.
    from . import districts
    typed = (district or "").strip()
    listed = "" if typed else districts.town_district(cm_code)
    split = not typed and districts.is_split(cm_code)
    if listed:
        log(f"District: {listed} (from Wikipedia's list of legislative districts; check it in 1 Setup)")
    elif split:
        log(f"District: {citymun_value} is in {districts.split_count(cm_code)} legislative districts; each "
            "barangay gets its own (from Wikipedia's list)")
    admin = {
        "REG": val(first, "reg"), "REG_CODE": val(first, "reg_code"),
        "PROV": val(first, "prov"), "PROV_CODE": val(first, "prov_code"),
        "CITY_MUN": citymun_value, "CM_CODE": cm_code,
        "DIST": typed or listed or None, "DIST_CODE": None,
    }

    feats.sort(key=lambda f: (val(f, "brgy") or "").upper())
    brgy_rows, geoms = [], []
    repaired = 0
    for order, f in enumerate(feats, start=1):
        g = QgsGeometry(f.geometry())
        g.transform(tr)
        if citymun_code and not g.isEmpty() and not g.isGeosValid():   # W-N8: repaired in the new file only
            from .finetune import _polygons
            g, repaired = _polygons(g.makeValid()), repaired + 1
        if citymun_code and (g.isNull() or g.isEmpty()):   # never a barangay without an outline (W-F13)
            raise ValueError(f"Barangay {val(f, 'brgy') or val(f, 'brgy_code') or f.id()} of {citymun_value} has no "
                             "usable outline in the map. Ask for another copy of the map, then start again.")
        g.convertToMultiType()
        geoms.append(g)
        attrs = dict(admin, BRGY=val(f, "brgy"), BRGY_CODE=val(f, "brgy_code"), POP_ORDER=order)
        if split:
            attrs["DIST"] = districts.barangay_district(attrs["BRGY_CODE"]) or None
        brgy_rows.append((bytes(g.asWkb()), attrs))
    union = QgsGeometry.unaryUnion(geoms)
    union.convertToMultiType()
    c = union.centroid().asPoint()
    measure_epsg = utm_epsg(c.x(), c.y())

    log(f"Creating {os.path.basename(gpkg)} in EPSG:{epsg} - WGS 84")
    meta = dict(admin, EPSG=epsg, MEASURE_EPSG=measure_epsg, CREATED=datetime.date.today().isoformat(),
                PLUGIN_VERSION=PLUGIN_VERSION, SOURCE=src_layer.source().split("|")[0])
    _create_gpkg(gpkg, epsg, {"barangays": brgy_rows, "aor": [(bytes(union.asWkb()), admin)]}, meta)
    log(f"Copied {len(brgy_rows)} barangays of {citymun_value}" + (f" ({repaired} outlines repaired)" if repaired
                                                                     else ""))
    return gpkg


def _town_features(src_layer, mapping, citymun_code):
    """The features of the barangays whose code begins with the town's ('PH0201506'): the codes are read first,
    without the outlines, then only the town's outlines (a national map is never read whole)."""
    from .compat import no_geometry_flag
    from .pop_check import normalize_psgc
    want = str(citymun_code).strip().upper()
    want = want if want.startswith("PH") else "PH" + want.zfill(7)
    fld = mapping.get("brgy_code") or ""
    if src_layer.fields().indexOf(fld) < 0:
        raise ValueError(f"The map has no barangay code field {fld or ''}: Start a town needs the barangay codes")
    req = QgsFeatureRequest().setFlags(no_geometry_flag()).setSubsetOfAttributes([fld], src_layer.fields())
    fids = [f.id() for f in src_layer.getFeatures(req) if (normalize_psgc(f[fld]) or "")[:9] == want]
    if not fids:
        return []
    return list(src_layer.getFeatures(QgsFeatureRequest().setFilterFids(fids)))


# --------------------------------------------------------------------------- loading / finding

class Workspace:
    """The workspace layers present in the current project."""

    def __init__(self, layers, gpkg):
        self.layers = layers  # role -> QgsVectorLayer
        self.gpkg = gpkg
        self.meta = read_meta(gpkg) if gpkg and os.path.exists(gpkg) else {}

    def __getattr__(self, role):
        layers = self.__dict__.get("layers", {})
        if role in layers:
            return layers[role]
        raise AttributeError(role)

    @property
    def folder(self):
        return os.path.dirname(self.gpkg)

    @property
    def citymun(self):
        return self.meta.get("CITY_MUN") or ""

    @property
    def crs(self):
        return self.layers["barangays"].crs()

    @property
    def measure_crs(self):
        """Metric CRS (local UTM zone) used only for areas, distances and tolerances."""
        epsg = self.meta.get("MEASURE_EPSG")
        if not epsg:
            from qgis.core import QgsCoordinateTransform as _T
            c = self.layers["barangays"].extent().center()
            c = _T(self.crs, QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance()).transform(c)
            epsg = utm_epsg(c.x(), c.y())
        return QgsCoordinateReferenceSystem(f"EPSG:{epsg}")

    def is_complete(self):
        return all(r in self.layers for r in schema.LAYERS)

    @staticmethod
    def from_project(project=None):
        """The workspace in the project: its layers, all from ONE file. When layers of two workspace files are in the
        project (one loaded on top of another), the file the add-on loaded last wins, else the top-most in the layer
        tree; never a mix of the two (a mix made Undo, the AI and unloading act on the wrong file)."""
        project = project or QgsProject.instance()
        tree = [n.layer() for n in project.layerTreeRoot().findLayers() if n.layer() is not None]
        seen = {lyr.id() for lyr in tree}
        files = {}   # normalised path -> (path as written, {role: layer}), in tree order (top first)
        for lyr in tree + [x for x in project.mapLayers().values() if x.id() not in seen]:
            role = lyr.customProperty(ROLE_KEY)
            if role in schema.LAYERS or role in OPTIONAL_ROLES:
                path = lyr.source().split("|")[0]
                files.setdefault(os.path.normcase(os.path.abspath(path)), (path, {}))[1].setdefault(role, lyr)
        last, _ok = project.readEntry("precinct_maker", "gpkg", "")
        found = [files[k] for k in ([os.path.normcase(os.path.abspath(last))] if last else []) if k in files]
        for gpkg, layers in found + list(files.values()):
            if "barangays" in layers:   # roles in the schema's order, however the layers were found (words, lists)
                return Workspace({r: layers[r] for r in (*schema.LAYERS, *OPTIONAL_ROLES) if r in layers}, gpkg)
        return None


def check_workspace(gpkg):
    """Open every workspace table of `gpkg`; {role: layer}, or RuntimeError naming the first one missing."""
    opened = {}
    for role in schema.TREE_ORDER:
        spec = schema.LAYERS[role]
        lyr = QgsVectorLayer(f"{gpkg}|layername={spec['table']}", spec["title"], "ogr")
        if not lyr.isValid():
            raise RuntimeError(f"{os.path.basename(gpkg)} is not a complete workspace (no '{spec['table']}' table). "
                               "Choose a *_Precincts.gpkg made by this add-on.")
        opened[role] = lyr
    return opened


def load_workspace(gpkg, project=None, basemap_key="google_satellite"):
    """Add the workspace layers to the project, styled and configured. Returns a Workspace."""
    from . import basemaps, forms, styles

    project = project or QgsProject.instance()
    existing = Workspace.from_project(project)
    if existing and os.path.normcase(existing.gpkg) == os.path.normcase(gpkg):
        return existing

    meta = read_meta(gpkg)
    opened = check_workspace(gpkg)  # a file that is not a complete workspace adds nothing to the project
    root = project.layerTreeRoot()
    group = root.insertGroup(0, f"COMELEC Cagayan QGIS: {meta.get('CITY_MUN', '')}")
    layers = {}
    for role, lyr in opened.items():
        lyr.setCustomProperty(ROLE_KEY, role)
        project.addMapLayer(lyr, False)
        group.addLayer(lyr)
        layers[role] = lyr

    ws = Workspace(layers, gpkg)
    for role, lyr in layers.items():
        for name, alias in schema.ALIASES.items():
            idx = lyr.fields().indexOf(name)
            if idx >= 0:
                lyr.setFieldAlias(idx, alias)
    project.setCrs(ws.crs)
    project.setEllipsoid("EPSG:7030")  # WGS 84: scale bars and measurements in metres
    project.writeEntry("precinct_maker", "gpkg", gpkg)
    _load_optional(ws, project)

    # Each step runs even if an earlier one fails (e.g. an API difference in an older QGIS),
    # so a cosmetic problem never leaves a half-configured workspace. Failures go to the log.
    steps = [("styles", lambda: styles.apply_all(ws)), ("forms", lambda: forms.configure_all(ws)),
             ("saved styles", lambda: styles.save_defaults(ws)),
             ("snapping", lambda: configure_editing(project, ws)), ("number guard", lambda: activate(ws, project))]
    if basemap_key:
        steps.append(("basemap", lambda: basemaps.add_basemap(basemap_key, project)))
    ws.setup_errors = []
    for name, step in steps:
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - report, keep going
            ws.setup_errors.append(f"{name}: {exc}")
            from qgis.core import Qgis, QgsMessageLog
            QgsMessageLog.logMessage(log_text(f"Workspace setup step '{name}' failed: {exc}"), "COMELEC Cagayan QGIS",
                                     Qgis.MessageLevel.Warning)
    return ws


def _load_optional(ws, project):
    """The street blocks map (phase 2), when the file has one: above the precincts, thin grey lines. A file without
    it (every workspace made before phase 2) loads exactly as before."""
    try:
        from . import blocks
        blocks.load(ws, project)
    except Exception as exc:  # noqa: BLE001 - the workspace opens without them; the log says why
        from qgis.core import Qgis, QgsMessageLog
        QgsMessageLog.logMessage(log_text(f"The street blocks could not be loaded: {exc}"), "COMELEC Cagayan QGIS",
                                 Qgis.MessageLevel.Warning)


def unload_workspace(ws, project=None):
    """Take a workspace's layers (and their group, once empty) out of the project. The file is not touched."""
    project = project or QgsProject.instance()
    root = project.layerTreeRoot()
    ids = [lyr.id() for lyr in ws.layers.values()]
    if ws.gpkg:  # other layers kept in the same file belong to it too (the AI comments pins)
        here = os.path.normcase(os.path.abspath(ws.gpkg))
        ids += [lyr.id() for lyr in project.mapLayers().values() if lyr.id() not in ids
                and os.path.normcase(os.path.abspath(lyr.source().split("|")[0])) == here]
    ids += [lyr.id() for lyr in project.mapLayers().values()   # the form's voting center list (in memory)
            if lyr.customProperty("precinct_maker_vc_list") and lyr.id() not in ids]
    groups = {root.findLayer(i).parent() for i in ids if root.findLayer(i) is not None}
    project.removeMapLayers(ids)
    for g in groups:
        if g is not None and g is not root and not g.children() and g.parent() is not None:
            g.parent().removeChildNode(g)


def upgrade(ws):
    """The map-file upgrade of 1.4.0, when a file made earlier is opened: the stored POP's POP_DATE column (filled with
    the date the information table records for it) and the precinct_stages table (the locks and "Checked on the
    ground" remarks read in: locks.add_stages). Nothing is deleted or renamed, so 1.2.2 and 1.3.0 still open the file.
    A file that cannot be written (opened from inside a ZIP, read-only) is left as it is. Returns what was added."""
    from . import locks, pop_table
    added = []
    if not ws.gpkg or not os.path.exists(ws.gpkg) or not os.access(ws.gpkg, os.W_OK):
        return added
    if pop_table.add_date_column(ws.gpkg, read_meta(ws.gpkg).get("pop_date") or ""):
        added.append("pop_precincts.POP_DATE")
    if locks.add_stages(ws):
        added.append(locks.STAGES)
    return added


def activate(ws, project=None):
    """Runtime hooks that live only while the plugin runs (re-attached when a project is opened).
    project: the project the workspace is loaded in (default: the open one). EO mode's guards go on last, and always:
    also when a step before them failed (the failure still goes to the caller)."""
    from . import eo_mode
    try:
        _activate(ws, project)
    finally:
        # EO mode (1.4.0): the layers the EO never changes are read-only; precincts and voting centers are guarded
        eo_mode.apply(ws)


def _activate(ws, project):
    from .compat import set_split_policy
    from .precincts import attach_number_guard
    # Projects saved by an earlier version may still say "default value": that renumbers the ORIGINAL part
    # of a split in QGIS 4. Copy the number instead; the guard numbers the new part.
    set_split_policy(ws.precincts, "PRC_NO", "Duplicate")
    attach_number_guard(ws.precincts)
    # pins saved in the project by an older version show colour only: give them their shapes and words (U8)
    from .comments import restyle_shown
    restyle_shown(ws)
    # street blocks (phase 2): blocks follow a hand split once it is saved; nothing in a workspace without blocks
    from .blocks import activate as blocks_follow_hand_edits
    blocks_follow_hand_edits(ws)
    # the form's list of every voting center of the EO's area, and the POP's voting centers (project variables):
    # made now, rebuilt after the voting-center points are saved and after every recount of totals
    from . import voting_centers
    voting_centers.refresh(ws, project=project)
    voting_centers.watch(ws, project=project)
    # 1.4.0: a kit's file as issued is copied once, before anything changes it ("back to the kit as issued"); a file
    # made earlier gets the POP_DATE column and the stages table (nothing deleted); in EO mode a save first keeps the
    # file as it was (a restore point)
    from . import snapshots
    for what, step in (("copied as issued", snapshots.keep_as_issued), ("upgraded for 1.4.0", upgrade),
                       ("watched for restore points", snapshots.watch_saves)):
        try:
            step(ws)
        except Exception as exc:  # noqa: BLE001 - the file stays as it was; the map still opens
            from qgis.core import Qgis, QgsMessageLog
            QgsMessageLog.logMessage(log_text(f"The map file could not be {what}: {exc}"),
                                     "COMELEC Cagayan QGIS", Qgis.MessageLevel.Warning)


def configure_editing(project, ws):
    """Snapping + topological editing + no overlaps between precincts.

    With these on, a precinct boundary that is moved drags the neighbouring
    precinct's shared boundary along, and new precincts cannot overlap old ones.
    """
    from qgis.core import Qgis, QgsSnappingConfig, QgsTolerance

    from qgis.PyQt.QtGui import QColor
    project.setSelectionColor(QColor(255, 230, 0, 70))  # see-through: the imagery stays visible under a selection
    project.setTopologicalEditing(True)
    mode = getattr(getattr(Qgis, "AvoidIntersectionsMode", None), "AvoidIntersectionsLayers", None)
    if mode is not None:
        project.setAvoidIntersectionsMode(mode)
    project.setAvoidIntersectionsLayers([ws.precincts])

    cfg = QgsSnappingConfig(project)
    cfg.setEnabled(True)
    try:
        cfg.setMode(Qgis.SnappingMode.AllLayers)
        cfg.setTypeFlag(Qgis.SnappingTypes(Qgis.SnappingType.Vertex | Qgis.SnappingType.Segment))
        cfg.setUnits(Qgis.MapToolUnit.Pixels)
    except (AttributeError, TypeError):  # older enum names / flag operators
        cfg.setMode(QgsSnappingConfig.AllLayers)
        cfg.setTypeFlag(QgsSnappingConfig.VertexFlag | QgsSnappingConfig.SegmentFlag)
        cfg.setUnits(QgsTolerance.Pixels)
    cfg.setTolerance(12)
    cfg.setIntersectionSnapping(True)
    project.setSnappingConfig(cfg)
