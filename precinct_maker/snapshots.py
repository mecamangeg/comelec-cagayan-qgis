"""Undo for commands: before a quick command (or the AI) changes a barangay, its precincts and POP rows are saved;
the panel's Undo puts them back exactly. Stored in the workspace GeoPackage (table ai_undo), so an undo survives
a restart of QGIS and travels with the file. The last KEEP commands can be undone, newest first.

  take(ws, brgy_key, label, source="", comment=None, vc_fids=()) -> id   before the change (saves the barangay as it
                                    is); source = who or what made it (SOURCES); comment = {"id", "before"}: the comment
                                    the change was made for, put back as it was by undo (comments.put_back);
                                    vc_fids = voting centers whose points the change moves: their points are saved too
                                    (an approved AI proposal to move a voting center), and undo puts them back
  finish(ws, sid)                   after the change (remembers the result, to warn when it was edited since)
  last(ws) -> {id, created, label, brgy, edited_since} or None
  peek(ws) -> {id, created, label, brgy} or None   the same, quickly (for the panel's Undo label)
  undo(ws, force=False, keep=True) -> label   raises EditedSince when the barangay was changed after the command
                                    (unless force). The entry stays, marked undone (keep=False forgets it: a command
                                    that failed part-way and was put back)
  drop(ws, sid)                     forget one (a command that changed nothing)
  history(ws) -> [{id, created, label, brgy, source, by, undone}]   newest first, undone ones included (History)

key TOWN instead of a barangay's key: the whole town (every precinct, the whole POP table and the barangays' order in
the POP, POP_ORDER), for Renumber precincts, which changes numbers in every barangay, and Import POP, which also
rewrites the barangays' order. Undo puts all of it back, the same way. A whole-town copy made before 1.3.0-beta9 has
no order part: its Undo leaves the order as it is.

Street blocks (phase 2): in a workspace with a street blocks map, the saved copy also holds the barangay's blocks
("blocks": [] when it has none), the signature includes them, and undo puts blocks and precincts back together. From
1.3.0-beta9's fourth follow-ups round each saved block also has its exact shape (WKB), as a precinct has (below).
add_blocks_part(ws, sid) gives an entry made before the blocks map existed an empty one (make street blocks). A copy
without that part (every workspace without blocks, every entry made before phase 2) leaves the blocks alone.

Undone entries stay in the list (UNDONE = when), without their saved copy; last(), peek() and undo() skip them.
Workspaces whose undo table was made by 1.2.0-beta or earlier lack SOURCE and UNDONE: the columns are added on the
next write, and reading works without them. A saved copy without voting-center points (every one made before
1.2.0-beta3) is undone as before.

Each saved precinct has its shape twice: the 9-decimal text that the signature and describe_change read, and from
1.3.0-beta9 the exact shape (WKB, as hex), which undo puts back. The text alone moves a corner by up to half a
billionth of a degree, and a territory with a hairline slit (QGIS 3.34 leaves some after Give area) then crosses
itself: QGIS 3.34 cannot split it. A copy made before has only the text, and is put back from it as before.
"""
import datetime
import hashlib
import json

from osgeo import gdal, ogr
from qgis.core import QgsFeature, QgsGeometry
from qgis.PyQt.QtCore import QByteArray

from . import blocks as B
from . import comments as C
from . import pop_table
from . import precincts as P

ogr.UseExceptions()
TABLE = "ai_undo"
FIELDS = ("CREATED", "LABEL", "BRGY_KEY", "BRGY", "DATA", "AFTER", "SOURCE", "UNDONE")
KEEP = 30
# who or what made a change, as History shows it
SOURCES = {"button": "Button", "command": "Typed command", "menu": "Right-click menu",
           "approved": "Approved AI proposal", "ai": "AI"}
NOT_RECORDED = "Not recorded"
TOWN = "*"                       # the key of an undo point for the whole town (no barangay key is "*")
TOWN_NAME = "all barangays"      # how History and the Undo question name it


class EditedSince(ValueError):
    """The barangay was edited after the command: undoing it would also undo those edits."""


def _txt(v):
    return "" if v is None or str(v) == "NULL" else str(v).strip()


def _mine(key, brgy_key):
    """Does an undo point for `key` hold this barangay key? (TOWN holds every one.)"""
    return key == TOWN or brgy_key == key


def _plain(v):
    """A QGIS attribute value as JSON (NULL -> None)."""
    if v is None or str(v) == "NULL" or type(v).__name__ in ("QVariant", "QgsUnsetAttributeValue"):
        return None
    return v if isinstance(v, (int, float, str, bool)) else str(v)


def _feats(ws, key):
    return [f for f in ws.precincts.getFeatures() if _mine(key, P.brgy_key(f))]


def _row(f):
    names = [n for n in f.fields().names() if n.lower() != "fid"]
    return {"attrs": {n: _plain(f[n]) for n in names},
            "wkt": f.geometry().asWkt(9) if f.hasGeometry() else ""}


def _saved_row(f):
    """_row and the exact shape (WKB as hex), for the saved copy: undo puts the exact shape back (see above)."""
    r = _row(f)
    if f.hasGeometry():
        r["wkb"] = bytes(f.geometry().asWkb().toHex()).decode("ascii")
    return r


def _shape(row):
    """A saved precinct's shape: exact when the copy has it, else from its 9-decimal text (a copy made before
    1.3.0-beta9). None when it has no shape."""
    if row.get("wkb"):
        g = QgsGeometry()
        g.fromWkb(QByteArray.fromHex(row["wkb"].encode("ascii")))
        if not g.isNull():
            return g
    return QgsGeometry.fromWkt(row["wkt"]) if row.get("wkt") else None


def _pop_rows(gpkg, key):
    pop = pop_table.load(gpkg)
    return [dict(r) for r in pop.rows.values() if _mine(key, pop_table._key(r.get("BRGY_CODE"), r.get("BRGY")))]


def signature(ws, key, vc_fids=()):
    """What the barangay's precincts look like now (numbers, data, shapes), as one short hash; with `vc_fids`, the
    points of those voting centers too (a snapshot that holds them)."""
    rows = sorted((json.dumps(_row(f), sort_keys=True, default=str) for f in _feats(ws, key)))
    for fid in sorted(vc_fids):
        rows.append(f"voting center {fid}: {_point_wkt(ws, fid)}")
    rows += B.signature_rows(ws, key)   # street blocks: none for a barangay without them (signature as before)
    return hashlib.sha1("\n".join(rows).encode(), usedforsecurity=False).hexdigest()


def _order(ws):
    """The barangays' order in the POP, {"fid": POP_ORDER}, for a whole-town copy; None when the barangay layer has
    no POP_ORDER field."""
    lyr = getattr(ws, "barangays", None)
    if lyr is None or lyr.fields().indexOf("POP_ORDER") < 0:
        return None
    return {str(f.id()): _plain(f["POP_ORDER"]) for f in lyr.getFeatures()}


def _restore_order(ws, saved):
    """Put the barangays' order in the POP back as the saved copy has it (only the values that differ; a barangay
    deleted since is left alone). Saved at once; the layer stays as it was: editing or not."""
    now = _order(ws)
    if not saved or now is None:
        return
    lyr = ws.barangays
    changes = {int(fid): {"POP_ORDER": v} for fid, v in saved.items() if fid in now and now[fid] != v}
    if not changes:
        return
    if lyr.isModified() and not lyr.commitChanges(False):   # pending edits first, so the undo is one clean save
        raise RuntimeError(f"Saving failed: {lyr.commitErrors()}")
    P._write(lyr, changes)
    if lyr.isModified():
        if not lyr.commitChanges(False):
            msg = "; ".join(lyr.commitErrors())
            lyr.rollBack(False)
            raise RuntimeError(f"Undo could not be saved: {msg}")
        lyr.reload()                                       # QGIS 4 + GDAL: make sure the save reaches the file


def _point_wkt(ws, fid):
    vl = ws.layers.get("voting_centers")
    f = vl.getFeature(int(fid)) if vl is not None else QgsFeature()
    return f.geometry().asWkt(9) if f.isValid() and f.hasGeometry() else ""


def _data(r):
    """The saved copy of an entry ({} when it has none: undone, or unreadable)."""
    try:
        data = json.loads(r["DATA"]) if r.get("DATA") else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _vc_fids(data):
    """The voting centers whose points a saved copy holds (none in a copy made before 1.2.0-beta3)."""
    return [int(p["fid"]) for p in data.get("voting_centers") or [] if isinstance(p, dict) and "fid" in p]


def _sig(ws, r):
    return signature(ws, r["BRGY_KEY"], _vc_fids(_data(r)))


def _restore_points(ws, points):
    """Put voting-center points back where the saved copy has them (one save; the layer stays as it was: editing or
    not). A voting center deleted since is left alone."""
    vl = ws.layers.get("voting_centers")
    if not points or vl is None:
        return
    if vl.isModified() and not vl.commitChanges(False):   # pending edits first, so the undo is one clean save
        raise RuntimeError(f"Saving failed: {vl.commitErrors()}")
    was_editing = vl.isEditable()
    if not was_editing and not vl.startEditing():
        raise RuntimeError("The voting centers layer cannot be edited (read-only file?)")
    vl.beginEditCommand("COMELEC Cagayan QGIS: undo voting center move")
    for p in points:
        if p.get("wkt") and vl.getFeature(int(p["fid"])).isValid():
            vl.changeGeometry(int(p["fid"]), QgsGeometry.fromWkt(p["wkt"]))
    vl.endEditCommand()
    if not vl.commitChanges(not was_editing):
        msg = "; ".join(vl.commitErrors())
        vl.rollBack(not was_editing)
        raise RuntimeError(f"Undo could not be saved: {msg}")
    vl.reload()                                            # QGIS 4 + GDAL: make sure the save reaches the file


def _open(gpkg, write=False):
    if write:
        ds = ogr.Open(gpkg, 1)
        lyr = ds.GetLayerByName(TABLE)
        if lyr is None:
            lyr = ds.CreateLayer(TABLE, None, ogr.wkbNone, options=["FID=fid"])
        defn = lyr.GetLayerDefn()
        have = {defn.GetFieldDefn(i).GetName().upper() for i in range(defn.GetFieldCount())}
        for name in FIELDS:                      # a new table, or an older one without SOURCE / UNDONE
            if name not in have:
                lyr.CreateField(ogr.FieldDefn(name, ogr.OFTString))
        return ds, lyr
    ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR | gdal.OF_READONLY)
    return ds, (ds.GetLayerByName(TABLE) if ds else None)


def _get(f, name):
    """A field's value, or None when the table has no such field (an older workspace)."""
    i = f.GetFieldIndex(name)
    return f.GetField(i) if i >= 0 else None


def _all(gpkg):
    ds, lyr = _open(gpkg)
    out = []
    if lyr is not None:
        for f in lyr:
            out.append({"id": f.GetFID(), **{k: _get(f, k) for k in FIELDS}})
    ds = None
    return sorted(out, key=lambda r: r["id"])


def _active(gpkg):
    """The entries Undo can still take back, oldest first."""
    return [r for r in _all(gpkg) if not r["UNDONE"]]


def take(ws, key, label, source="", comment=None, vc_fids=(), lock_signatures=None):
    """Save the barangay (or the town) before a change; returns the entry's id. lock_signatures: Import POP's
    locks.as_locked, the final precincts whose locks it makes follow it; their Undo puts the old signatures back
    (locks.followed, locks.undone)."""
    feats = _feats(ws, key)
    brgy = TOWN_NAME if key == TOWN else (_txt(feats[0]["BRGY"]) if feats else key)
    data = {"precincts": [_saved_row(f) for f in feats], "pop": _pop_rows(ws.gpkg, key)}
    if comment:
        data["comment"] = comment
    if vc_fids:
        data["voting_centers"] = [{"fid": int(fid), "wkt": _point_wkt(ws, fid)} for fid in vc_fids]
    if B.layer(ws) is not None:   # street blocks: saved with the precincts, put back with them
        data["blocks"] = B.rows(ws, key, exact=True)
    order = _order(ws) if key == TOWN else None
    if order is not None:                        # the barangays' order in the POP (Import POP rewrites it)
        data["barangay_order"] = order
    if lock_signatures:
        data["lock_signatures"] = lock_signatures
    ds, lyr = _open(ws.gpkg, write=True)
    try:
        f = ogr.Feature(lyr.GetLayerDefn())
        for k, v in {"CREATED": f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}", "LABEL": label[:254],
                     "BRGY_KEY": key, "BRGY": brgy, "DATA": json.dumps(data), "AFTER": "",
                     "SOURCE": source or "", "UNDONE": ""}.items():
            f.SetField(k, v)
        lyr.CreateFeature(f)
        sid = f.GetFID()
        old = sorted(g.GetFID() for g in lyr)[:-KEEP]   # keep the newest KEEP
        for fid in old:
            lyr.DeleteFeature(fid)
    finally:
        ds = None
    return sid


def add_part(ws, sid, key, value):
    """Put `value` into entry `sid`'s saved copy under `key` (Import POP: what it left on final precincts, written
    once the update is done)."""
    ds, lyr = _open(ws.gpkg, write=True)
    try:
        f = lyr.GetFeature(sid)
        if f is None:
            return
        data = _data({"DATA": f.GetField("DATA")})
        data[key] = value
        f.SetField("DATA", json.dumps(data))
        lyr.SetFeature(f)
    finally:
        ds = None


def add_blocks_part(ws, sid):
    """The street blocks map was made after the entry was saved (make street blocks): the barangay had no blocks
    then, so its undo removes them."""
    ds, lyr = _open(ws.gpkg, write=True)
    try:
        f = lyr.GetFeature(sid)
        if f is None:
            return
        data = _data({"DATA": f.GetField("DATA")})
        if "blocks" not in data:
            data["blocks"] = []
            f.SetField("DATA", json.dumps(data))
            lyr.SetFeature(f)
    finally:
        ds = None


def finish(ws, sid):
    rows = {r["id"]: r for r in _all(ws.gpkg)}
    if sid not in rows:
        return
    ds, lyr = _open(ws.gpkg, write=True)
    try:
        f = lyr.GetFeature(sid)
        f.SetField("AFTER", _sig(ws, rows[sid]))
        lyr.SetFeature(f)
    finally:
        ds = None


def drop(ws, sid):
    ds, lyr = _open(ws.gpkg, write=True)
    try:
        if lyr.GetFeature(sid) is not None:
            lyr.DeleteFeature(sid)
    finally:
        ds = None


def _mark_undone(ws, sid):
    """The entry stays in History as undone (with the time); its saved copy is no longer needed."""
    ds, lyr = _open(ws.gpkg, write=True)
    try:
        f = lyr.GetFeature(sid)
        if f is not None:
            f.SetField("UNDONE", f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}")
            f.SetField("DATA", "")
            f.SetField("AFTER", "")
            lyr.SetFeature(f)
    finally:
        ds = None


def history(ws, n=KEEP):
    """The changes made by commands, buttons, the menu and the AI, newest first, undone ones included. Quick: the
    saved copies are not read."""
    ds, lyr = _open(ws.gpkg)
    out = []
    try:
        if lyr is not None:
            lyr.SetIgnoredFields([k for k in ("DATA", "AFTER") if lyr.GetLayerDefn().GetFieldIndex(k) >= 0])
            for f in lyr:
                src = _txt(_get(f, "SOURCE"))
                out.append({"id": f.GetFID(), "created": _get(f, "CREATED"), "label": _get(f, "LABEL"),
                            "brgy": _get(f, "BRGY"), "source": src, "by": SOURCES.get(src, NOT_RECORDED),
                            "undone": _txt(_get(f, "UNDONE"))})
    finally:
        lyr = ds = None
    return sorted(out, key=lambda r: r["id"], reverse=True)[:n]


def last(ws):
    rows = _active(ws.gpkg)
    if not rows:
        return None
    r = rows[-1]
    return {"id": r["id"], "created": r["CREATED"], "label": r["LABEL"], "brgy": r["BRGY"],
            "edited_since": bool(r["AFTER"]) and _sig(ws, r) != r["AFTER"]}


def peek(ws):
    """The command Undo would undo next, without reading the saved precincts or comparing them (fast enough to run
    after every edit)."""
    ds, lyr = _open(ws.gpkg)
    best = None
    try:
        if lyr is not None:
            lyr.SetIgnoredFields(["DATA", "AFTER"])
            for f in lyr:
                if _get(f, "UNDONE"):
                    continue
                if best is None or f.GetFID() > best["id"]:
                    best = {"id": f.GetFID(), "created": f.GetField("CREATED"), "label": f.GetField("LABEL"),
                            "brgy": f.GetField("BRGY")}
    finally:
        lyr = ds = None
    return best


def undo(ws, force=False, keep=True):
    rows = _active(ws.gpkg)
    if not rows:
        raise ValueError("Nothing to undo: no command has changed this workspace yet")
    r = rows[-1]
    key, data = r["BRGY_KEY"], json.loads(r["DATA"])
    if not force and r["AFTER"] and _sig(ws, r) != r["AFTER"]:
        raise EditedSince(f"The precincts of {r['BRGY']} were edited after '{r['LABEL']}': undoing it also undoes "
                          "those edits")
    lyr = ws.precincts
    if lyr.isModified() and not lyr.commitChanges(False):   # pending edits first, so the undo is one clean save
        raise RuntimeError(f"Saving failed: {lyr.commitErrors()}")
    was_editing = lyr.isEditable()
    if not was_editing and not lyr.startEditing():
        raise RuntimeError("The precincts layer cannot be edited (read-only file?)")
    guard = P._GUARDS.get(lyr.id())   # restored precincts keep their numbers: no automatic numbering
    if guard is not None:
        lyr.featureAdded.disconnect(guard)
    try:
        lyr.beginEditCommand(f"COMELEC Cagayan QGIS: undo {r['LABEL']}")
        for f in _feats(ws, key):
            lyr.deleteFeature(f.id())
        for row in data["precincts"]:
            nf = QgsFeature(lyr.fields())
            for k, v in row["attrs"].items():
                if lyr.fields().indexOf(k) >= 0:
                    nf[k] = v
            g = _shape(row)
            if g is not None:
                nf.setGeometry(g)
            lyr.addFeature(nf)
        lyr.endEditCommand()
    finally:
        if guard is not None:
            lyr.featureAdded.connect(guard)
    with B.quiet():                              # street blocks are put back below: they do not follow these shapes
        saved = lyr.commitChanges(not was_editing)   # left as it was: editing (the tool in use keeps working) or not
    if not saved:
        msg = "; ".join(lyr.commitErrors())
        lyr.rollBack(not was_editing)
        raise RuntimeError(f"Undo could not be saved: {msg}")
    lyr.reload()                                           # QGIS 4 + GDAL: make sure the save reaches the file
    pop = pop_table.load(ws.gpkg)
    if pop or data["pop"]:
        rows_ = [dict(p) for p in pop.rows.values()
                 if not _mine(key, pop_table._key(p.get("BRGY_CODE"), p.get("BRGY")))] + data["pop"]
        rows_.sort(key=lambda p: (p.get("POP_ORDER") is None, p.get("POP_ORDER") or 0, p.get("PRC_NO") or ""))
        pop_table.store(ws.gpkg, rows_)
    _restore_order(ws, data.get("barangay_order"))   # a whole-town copy: the barangays' order, as it was
    if "pop_record" in data:   # Import POP, Renumber precincts: the POP record from before, with its POP (Low 7)
        try:   # provenance only, as every other write of the record (review5 Low 6)
            from . import pop_import
            pop_import.put_back_record(ws.gpkg, data["pop_record"])
        except Exception:  # noqa: BLE001 - never fails an Undo: the totals are recounted and the step marked undone
            pass
    P.recompute_totals(ws, save=True)
    _restore_points(ws, data.get("voting_centers"))
    if "blocks" in data:                         # street blocks: back with their precincts
        B.restore(ws, key, data["blocks"])
    elif key == TOWN:                            # Renumber precincts taken back: the blocks follow the old numbers
        for k in B.barangays_using(ws):
            B.follow(ws, k)
    if keep and data.get("comment"):   # the comment the change was made for, as it was (an approved proposal waits
        # for approval again). Not when a failed command is put back (keep=False): its comment was never closed
        C.put_back(ws, data["comment"]["id"], data["comment"].get("before"))
    if keep:
        _mark_undone(ws, r["id"])
    else:
        drop(ws, r["id"])
    return r["LABEL"]
