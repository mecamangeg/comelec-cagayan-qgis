"""Undo for commands: before a quick command (or the AI) changes a barangay, its precincts and POP rows are saved;
the panel's Undo puts them back exactly. Stored in the workspace GeoPackage (table ai_undo), so an undo survives
a restart of QGIS and travels with the file. The last KEEP commands can be undone, newest first.

  take(ws, brgy_key, label, source="", comment=None, vc_fids=(), place_fids=(), before=None) -> id
                                    before the change (saves the barangay as it is); source = who or what made it
                                    (SOURCES); comment = {"id", "before"}: the comment the change was made for, put back
                                    as it was by undo (comments.put_back); vc_fids = voting centers whose points the
                                    change moves: their points are saved too (moving a voting center), and undo puts
                                    them back; place_fids = sitio / purok points whose fields the change edits (their
                                    form), saved whole; before = copy_before()'s copy, made earlier
  copy_before(ws, brgy_key, ...) -> copy   what take() saves, made now and kept in memory: the form's step makes it
                                    before the form opens and writes it only when the form changed something
  add_part(ws, sid, "voting_centers" or "places", [{"fid", "absent": True}])   a point the change added (a placed
                                    voting center, a new sitio / purok): undo removes it, redo adds it again
  finish(ws, sid)                   after the change (remembers the result, to warn when it was edited since)
  last(ws) -> {id, created, label, brgy, edited_since, town, redoable} or None
  peek(ws) -> {id, created, label, brgy} or None   the same, quickly (for the panel's Undo label)
  undo(ws, force=False, keep=True, no_redo="") -> label   raises EditedSince when the barangay was changed after
                                    the command (unless force). The entry stays, marked undone (keep=False forgets it:
                                    a command that failed part-way and was put back). no_redo: why Redo may not put it
                                    back (quick._undo: it made or removed locks)
  drop(ws, sid)                     forget one (a command that changed nothing)
  history(ws) -> [{id, created, label, brgy, source, by, undone, redone}]   newest first, undone ones included

key TOWN instead of a barangay's key: the whole town (every precinct, the whole POP table and the barangays' order in
the POP, POP_ORDER), for Renumber precincts, which changes numbers in every barangay, and Import POP, which also
rewrites the barangays' order. Undo puts all of it back, the same way. A whole-town copy made before 1.3.0-beta9 has
no order part: its Undo leaves the order as it is.

Street blocks (phase 2): in a workspace with a street blocks map, the saved copy also holds the barangay's blocks
("blocks": [] when it has none), the signature includes them, and undo puts blocks and precincts back together. From
1.3.0-beta9's fourth follow-ups round each saved block also has its exact shape (WKB), as a precinct has (below).
add_blocks_part(ws, sid) gives an entry made before the blocks map existed an empty one (make street blocks). A copy
without that part (every workspace without blocks, every entry made before phase 2) leaves the blocks alone.

Stages (1.4.0): a command that marks a territory checked (Checked on the ground) also writes its row in
precinct_stages. finish() notes the rows the command wrote, and undo takes exactly those back: a check made by hand
since stays.

Undone entries stay in the list (UNDONE = when); last(), peek() and undo() skip them. They keep their saved copy
only while Redo can put them back (below).
Workspaces whose undo table was made by 1.2.0-beta or earlier lack SOURCE and UNDONE: the columns are added on the
next write, and reading works without them. A saved copy without voting-center points (every one made before
1.2.0-beta3) is undone as before.

Each saved precinct has its shape twice: the 9-decimal text that the signature and describe_change read, and from
1.3.0-beta9 the exact shape (WKB, as hex), which undo puts back. The text alone moves a corner by up to half a
billionth of a degree, and a territory with a hairline slit (QGIS 3.34 leaves some after Give area) then crosses
itself: QGIS 3.34 cannot split it. A copy made before has only the text, and is put back from it as before.

Redo (1.5.0-beta2, docs/panel-redesign/build-plan.md): Undo keeps what it replaces, so Redo can put it back.
  The history is a line with a cursor: Undo takes the newest step still done; Redo the oldest step undone since then.
  Before Undo writes anything it saves the step's Redo copy (REDO, JSON): the barangay as it is (precincts with
  exact shapes, POP rows, the step's voting center and sitio / purok points with their fields, blocks) and the check
  rows it is about to delete. The step's saved copy from before (DATA, AFTER) stays: Redo makes the step undoable
  again. The Redo copy also holds "sig" (full_signature right after the Undo: precincts, points, blocks, POP rows,
  check rows), and from the start of a Redo "redo_mark" (the newest stage row then). A point Undo removed (a placed
  voting center, an added sitio) is added again under its own id (its fid in the file, which no other point gets):
  the steps after it on the line find it by that id.
  redo(ws) -> label     refuses (EditedSince) when the barangay changed since the Undo; nothing is written then
  peek_redo(ws) -> {id, label, brgy, created, ok, why} or None   quickly, for the panel's Redo label
  redo_changes(ws, sid) -> numbers   the precincts Redo of entry sid would change (the final-precinct check)
  end_redo(ws)          nothing can be redone any more: finish() does it (a new step that changed something; one that
                        failed leaves Redo as it was), restore(), and the panel when QGIS's own drawing is saved (not
                        inside own_writes(): Undo's and Redo's own saves)
  Steps of the whole town, steps made for a comment and steps that made or removed locks are not redone (their
  REDO holds {"why": ...}). Undo and Redo that stop part-way are finished by pressing them again: Undo uses the copy
  it saved first (state "undoing"); Redo, marked "redoing" first, deletes the check rows it had added, then redoes.
  When something else is changed instead, a Redo that stopped part-way counts as done: Undo can take it back.

Restore points (1.4.0, EO mode): copies of the whole map file, so the EO can go back further than Undo.
  keep_as_issued(ws) -> path        a kit's file as issued, copied once at its first open (<Town>_Precincts.as_issued
                                    .gpkg beside it) and never overwritten: "back to the kit as issued". Only a map
                                    that is still as issued is copied (the kit makers record what its map holds:
                                    mark_as_issued). A copy of another kit is set aside, never used
  as_issued(ws) -> path or None     that copy, when it is there, of this kit and whole
  take_restore_point(ws) -> path    a copy in restore_points/ (the newest RESTORE_KEEP of each label kept)
  watch_saves(ws)                   in EO mode, a save first copies the file as it was (the last save), at most once
                                    every RESTORE_EVERY_S seconds: "back to the last save"
  restore_points(ws) -> [{path, created, label}]   this kit's, newest first, the as-issued copy last
  restore(ws, path)                 the EO's tables (precincts, voting centers, the POP, stages, locks), the
                                    barangays' order and the POP record put back from a copy, all or nothing; the
                                    file as it was is kept as a restore point first, so going back can itself be
                                    undone; unsaved edits are dropped
"""
import contextlib
import datetime
import hashlib
import json
import time

from osgeo import gdal, ogr
from qgis.core import QgsFeature, QgsGeometry
from qgis.PyQt.QtCore import QByteArray

from . import blocks as B
from . import comments as C
from . import pop_table
from . import precincts as P
from .compat import log_warning, roll_back

ogr.UseExceptions()
TABLE = "ai_undo"
FIELDS = ("CREATED", "LABEL", "BRGY_KEY", "BRGY", "DATA", "AFTER", "SOURCE", "UNDONE", "REDO", "REDONE")
KEEP = 30
# who or what made a change, as History shows it
SOURCES = {"button": "Button", "command": "Typed command", "menu": "Right-click menu",
           "approved": "Approved AI proposal", "ai": "AI"}
NOT_RECORDED = "Not recorded"
TOWN = "*"                       # the key of an undo point for the whole town (no barangay key is "*")
TOWN_NAME = "all barangays"      # how History and the Undo question name it
# Redo (1.5.0-beta2): why a step cannot be redone, as the panel's Redo hint says it
WHY_TOWN = "it was a step for the whole town"
WHY_COMMENT = "it was made for a comment"
WHY_LOCKS = "it made or removed final (locked) precincts"
_OWN = [0]                       # > 0 inside own_writes()


@contextlib.contextmanager
def own_writes():
    """The saves Undo and Redo make themselves: a save of a workspace layer then does not end Redo (end_redo)."""
    _OWN[0] += 1
    try:
        yield
    finally:
        _OWN[0] -= 1


def writing():
    """True inside own_writes()."""
    return _OWN[0] > 0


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


def signature(ws, key, vc_fids=(), place_fids=()):
    """What the barangay's precincts look like now (numbers, data, shapes), as one short hash; with `vc_fids`, the
    points of those voting centers too (a snapshot that holds them); with `place_fids`, those sitio / purok points
    (their fields and place)."""
    rows = sorted((json.dumps(_row(f), sort_keys=True, default=str) for f in _feats(ws, key)))
    for fid in sorted(vc_fids):
        rows.append(f"voting center {fid}: {_point_wkt(ws, fid)}")
    for fid in sorted(place_fids):
        p = _point_row(ws, fid, "places", attrs=True)
        rows.append(f"place {fid}: {json.dumps({k: p.get(k) for k in ('attrs', 'wkt')}, sort_keys=True, default=str)}")
    rows += B.signature_rows(ws, key)   # street blocks: none for a barangay without them (signature as before)
    return hashlib.sha1("\n".join(rows).encode(), usedforsecurity=False).hexdigest()


def _order(ws):
    """The barangays' order in the POP, {"fid": POP_ORDER}, for a whole-town copy; None when the barangay layer has
    no POP_ORDER field."""
    lyr = getattr(ws, "barangays", None)
    if lyr is None or lyr.fields().indexOf("POP_ORDER") < 0:
        return None
    return {str(f.id()): _plain(f["POP_ORDER"]) for f in lyr.getFeatures()}


def _restore_order(ws, saved, what="Undo"):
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
            roll_back(lyr, False)
            raise RuntimeError(f"{what} could not be saved: {msg}")
        lyr.reload()                                       # QGIS 4 + GDAL: make sure the save reaches the file


def _point_row(ws, fid, role="voting_centers", attrs=False):
    """A voting center's point (or, role "places", a sitio's or purok's) for a saved copy: {"fid", "wkt"} (what the
    signature reads) and its exact shape ("wkb", from 1.5.0-beta2: Redo puts back a point moved by hand to the last
    digit, as a precinct); with `attrs`, its fields too, so it can be added again once it is gone."""
    vl = ws.layers.get(role)
    f = vl.getFeature(int(fid)) if vl is not None else QgsFeature()
    row = {"fid": int(fid), "wkt": f.geometry().asWkt(9) if f.isValid() and f.hasGeometry() else ""}
    if row["wkt"]:
        row["wkb"] = bytes(f.geometry().asWkb().toHex()).decode("ascii")
    if attrs and f.isValid():
        row["attrs"] = {n: _plain(f[n]) for n in f.fields().names() if n.lower() != "fid"}
    return row


def _point_wkt(ws, fid, role="voting_centers"):
    vl = ws.layers.get(role)
    f = vl.getFeature(int(fid)) if vl is not None else QgsFeature()
    return f.geometry().asWkt(9) if f.isValid() and f.hasGeometry() else ""


def _data(r):
    """The saved copy of an entry ({} when it has none: undone, or unreadable)."""
    try:
        data = json.loads(r["DATA"]) if r.get("DATA") else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _fids(data, part):
    """The points a saved copy holds in `part` ("voting_centers" or "places")."""
    return [int(p["fid"]) for p in data.get(part) or [] if isinstance(p, dict) and "fid" in p]


def _vc_fids(data):
    """The voting centers whose points a saved copy holds (none in a copy made before 1.2.0-beta3)."""
    return _fids(data, "voting_centers")


def _sig(ws, r):
    data = _data(r)
    return signature(ws, r["BRGY_KEY"], _vc_fids(data), _fids(data, "places"))


POINT_NAMES = {"voting_centers": ("voting centers", "voting center"), "places": ("sitios / puroks", "sitio / purok")}


def _restore_points(ws, points, what="Undo", role="voting_centers"):
    """Put voting-center points (or, role "places", sitio and purok points) back as the saved copy has them, in one
    save; the layer stays as it was: editing or not. A point the copy says was not there ("absent": a placed voting
    center, an added sitio) is removed. One that is gone is added again when the copy has its fields (Redo of those
    steps), under its own id: the steps after it find it, and a Redo pressed again does not add it twice. Without them
    (a move) it is left alone, as before. A sitio's fields go back too (its form); a voting center's are left as they
    are."""
    vl = ws.layers.get(role)
    if not points or vl is None:
        return
    names, one = POINT_NAMES.get(role, (role, role))
    if vl.isModified() and not vl.commitChanges(False):   # pending edits first, so the undo is one clean save
        raise RuntimeError(f"Saving failed: {vl.commitErrors()}")
    was_editing = vl.isEditable()
    if not was_editing and not vl.startEditing():
        raise RuntimeError(f"The {names} layer cannot be edited (read-only file?)")
    ids, again = set(vl.allFeatureIds()), set()
    vl.beginEditCommand(f"COMELEC Cagayan QGIS: {what.lower()} {one} move")
    for p in points:
        fid = int(p["fid"])
        there = fid in ids
        if p.get("absent"):
            if there:
                vl.deleteFeature(fid)
            continue
        if there:
            if p.get("wkt"):
                vl.changeGeometry(fid, _shape(p))   # exact when the copy has it (1.5.0-beta2), as a precinct
            if role == "places" and p.get("attrs"):
                f = vl.getFeature(fid)
                new = {vl.fields().indexOf(k): v for k, v in p["attrs"].items()
                       if vl.fields().indexOf(k) >= 0 and _plain(f[k]) != v}
                if new:
                    vl.changeAttributeValues(fid, new, skipDefaultValues=True)
        elif p.get("attrs") and p.get("wkt"):
            nf = QgsFeature(vl.fields())
            for k, v in {**p["attrs"], "fid": fid}.items():   # the file gives a new row the id its fid field holds
                if vl.fields().indexOf(k) >= 0:
                    nf[k] = v
            nf.setGeometry(_shape(p))
            if not vl.addFeature(nf):
                vl.destroyEditCommand()
                if not was_editing:
                    vl.rollBack()
                raise RuntimeError(f"{what}: a point could not be added to the {names}")
            again.add(fid)
    vl.endEditCommand()
    if not vl.commitChanges(not was_editing):
        msg = "; ".join(vl.commitErrors())
        roll_back(vl, not was_editing)
        raise RuntimeError(f"{what} could not be saved: {msg}")
    vl.reload()                                            # QGIS 4 + GDAL: make sure the save reaches the file
    if again - set(vl.allFeatureIds()):
        raise RuntimeError(f"{what}: a point of the {names} did not come back under its own id")


def _open(gpkg, write=False):
    if write:
        ds = ogr.Open(gpkg, 1)
        lyr = ds.GetLayerByName(TABLE)
        if lyr is None:
            lyr = ds.CreateLayer(TABLE, None, ogr.wkbNone, options=["FID=fid"])
        defn = lyr.GetLayerDefn()
        have = {defn.GetFieldDefn(i).GetName().upper() for i in range(defn.GetFieldCount())}
        for name in FIELDS:                      # a new table, or an older one without SOURCE / UNDONE / REDO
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


def copy_before(ws, key, comment=None, vc_fids=(), lock_signatures=None, place_fids=()):
    """What take() saves of the barangay (or the town), made now and kept in memory: {"key", "brgy", "data"}. Nothing is
    written, and nothing that can be redone ends: the form's step makes it before the form opens, and gives it to
    take(before=...) only when the form changed something."""
    feats = _feats(ws, key)
    brgy = TOWN_NAME if key == TOWN else (_txt(feats[0]["BRGY"]) if feats else key)
    data = {"precincts": [_saved_row(f) for f in feats], "pop": _pop_rows(ws.gpkg, key)}
    if comment:
        data["comment"] = comment
    if vc_fids:
        data["voting_centers"] = [_point_row(ws, fid) for fid in vc_fids]
    if place_fids:
        data["places"] = [_point_row(ws, fid, "places", attrs=True) for fid in place_fids]
    data["stage_before"] = _last_stage(ws)
    if B.layer(ws) is not None:   # street blocks: saved with the precincts, put back with them
        data["blocks"] = B.rows(ws, key, exact=True)
    order = _order(ws) if key == TOWN else None
    if order is not None:                        # the barangays' order in the POP (Import POP rewrites it)
        data["barangay_order"] = order
    if lock_signatures:
        data["lock_signatures"] = lock_signatures
    return {"key": key, "brgy": brgy, "data": data}


def take(ws, key, label, source="", comment=None, vc_fids=(), lock_signatures=None, place_fids=(), before=None):
    """Save the barangay (or the town) before a change; returns the entry's id. lock_signatures: Import POP's
    locks.as_locked, the final precincts whose locks it makes follow it; their Undo puts the old signatures back
    (locks.followed, locks.undone). before: copy_before()'s copy of it, made earlier."""
    before = before or copy_before(ws, key, comment, vc_fids, lock_signatures, place_fids)
    key, brgy, data = before["key"], before["brgy"], before["data"]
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


def _last_stage(ws):
    """The id of the newest row of the stages table (0: none yet)."""
    from . import locks
    return max((r["id"] or 0 for r in locks._load(ws.gpkg)[locks.STAGES]), default=0)


def _stages_since(ws, key, data):
    """The ids of the stage rows written for this barangay (or the town) since the copy was taken."""
    from . import locks
    if "stage_before" not in data:               # a copy made before 1.4.0
        return []
    return [r["id"] for r in locks._load(ws.gpkg)[locks.STAGES]
            if (r["id"] or 0) > data["stage_before"] and _mine(key, r["BRGY_KEY"])]


def finish(ws, sid):
    """The change of entry `sid` is made and saved: what it left (AFTER, the stage rows it wrote) goes into the entry,
    and what was undone before it cannot be redone any more."""
    rows = {r["id"]: r for r in _all(ws.gpkg)}
    if sid not in rows:
        return
    data = _data(rows[sid])
    data["stages_added"] = _stages_since(ws, rows[sid]["BRGY_KEY"], data)
    ds, lyr = _open(ws.gpkg, write=True)
    try:
        f = lyr.GetFeature(sid)
        f.SetField("AFTER", _sig(ws, rows[sid]))
        if data["stages_added"]:
            f.SetField("DATA", json.dumps(data))
        lyr.SetFeature(f)
    finally:
        ds = None
    end_redo(ws, data["stages_added"])


def _delete_stages(gpkg, ids):
    from . import locks
    if ids:
        with locks._Edit(gpkg) as e:
            for fid in ids:
                e.delete(locks.STAGES, fid)


def _with_reviews(gpkg, ids):
    """The stage rows `ids`, taken back, with the "EO reviewed" rows Send back made from them since: a review does not
    stay behind without its check."""
    from . import locks
    out, led = set(ids), {}
    for r in sorted(locks._load(gpkg)[locks.STAGES], key=lambda r: r["id"] or 0):
        no = r["PRC_NO"].upper()
        if r["id"] not in out and r["STAGE"] == locks.REVIEWED and led.get(no):
            out.add(r["id"])
        led[no] = r["id"] in out
    return sorted(out)


def drop(ws, sid):
    """Forget entry `sid`: its command failed and changed nothing on the map. The stage rows it wrote go too (Checked
    on the ground records its stage before its remark is saved)."""
    r = next((r for r in _all(ws.gpkg) if r["id"] == sid), None)
    if r is not None:
        _delete_stages(ws.gpkg, _stages_since(ws, r["BRGY_KEY"], _data(r)))
    ds, lyr = _open(ws.gpkg, write=True)
    try:
        if lyr.GetFeature(sid) is not None:
            lyr.DeleteFeature(sid)
    finally:
        ds = None


def _mark_undone(ws, sid, copy=None, why=""):
    """The entry stays in History as undone (with the time). With a Redo `copy` its saved copy stays too: Redo makes
    the step undoable again. Without one the saved copy is no longer needed, and REDO says `why` (if anything)."""
    ds, lyr = _open(ws.gpkg, write=True)
    try:
        f = lyr.GetFeature(sid)
        if f is not None:
            f.SetField("UNDONE", _now())
            if copy is not None:
                f.SetField("REDO", json.dumps(copy))
            else:
                f.SetField("DATA", "")
                f.SetField("AFTER", "")
                f.SetField("REDO", json.dumps({"why": why}) if why else "")
            lyr.SetFeature(f)
    finally:
        ds = None


def _now():
    return f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}"


def _set_fields(gpkg, sid, **vals):
    """Write fields of entry `sid`."""
    ds, lyr = _open(gpkg, write=True)
    try:
        f = lyr.GetFeature(sid)
        if f is not None:
            for k, v in vals.items():
                f.SetField(k, v)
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
            lyr.SetIgnoredFields([k for k in ("DATA", "AFTER", "REDO") if lyr.GetLayerDefn().GetFieldIndex(k) >= 0])
            for f in lyr:
                src = _txt(_get(f, "SOURCE"))
                out.append({"id": f.GetFID(), "created": _get(f, "CREATED"), "label": _get(f, "LABEL"),
                            "brgy": _get(f, "BRGY"), "source": src, "by": SOURCES.get(src, NOT_RECORDED),
                            "undone": _txt(_get(f, "UNDONE")), "redone": _txt(_get(f, "REDONE"))})
    finally:
        lyr = ds = None
    return sorted(out, key=lambda r: r["id"], reverse=True)[:n]


def last(ws):
    rows = _active(ws.gpkg)
    if not rows:
        return None
    r = rows[-1]
    return {"id": r["id"], "created": r["CREATED"], "label": r["LABEL"], "brgy": r["BRGY"],
            "edited_since": bool(r["AFTER"]) and _sig(ws, r) != r["AFTER"], "town": r["BRGY_KEY"] == TOWN,
            "redoable": not _redo_why(r["BRGY_KEY"], _data(r))}


def peek(ws):
    """The command Undo would undo next, without reading the saved precincts or comparing them (fast enough to run
    after every edit)."""
    ds, lyr = _open(ws.gpkg)
    best = None
    try:
        if lyr is not None:
            lyr.SetIgnoredFields([k for k in ("DATA", "AFTER", "REDO") if lyr.GetLayerDefn().GetFieldIndex(k) >= 0])
            for f in lyr:
                if _get(f, "UNDONE"):
                    continue
                if best is None or f.GetFID() > best["id"]:
                    best = {"id": f.GetFID(), "created": f.GetField("CREATED"), "label": f.GetField("LABEL"),
                            "brgy": f.GetField("BRGY"), "town": f.GetField("BRGY_KEY") == TOWN}
    finally:
        lyr = ds = None
    return best


def _redo_why(key, data):
    """Why Redo cannot put a step back once it is undone ("" when it can). 1.5.0-beta2 redoes the steps of one
    barangay that were not made for a comment (the PES's decision 3, 18 December 2026); quick._undo adds the steps
    that made or removed locks."""
    if key == TOWN:
        return WHY_TOWN
    if data.get("comment"):
        return WHY_COMMENT
    if data.get("lock_signatures"):
        return WHY_LOCKS
    return ""


def _redo_json(r):
    """An entry's Redo copy ({} when it has none); {"why": ...} for a step that cannot be redone."""
    try:
        copy = json.loads(r.get("REDO") or "{}")
    except ValueError:
        return {}
    return copy if isinstance(copy, dict) else {}


def _stage_rows(gpkg, key):
    """The stage rows of barangay `key` (or the town), whole (their id and STAGE_FIELDS), oldest first."""
    from . import locks
    return sorted((r for r in locks._load(gpkg)[locks.STAGES] if _mine(key, r["BRGY_KEY"])),
                  key=lambda r: r["id"] or 0)


def full_signature(ws, key, vc_fids=(), place_fids=()):
    """Redo's check, one hash: signature() (the precincts, the step's voting center and sitio / purok points, the
    street blocks) and the barangay's POP rows and stage rows (territory checks), which signature() leaves out. A
    stage row counts by what it says, not by its id: Redo of an earlier step writes its rows again with new ids, and
    the steps after it on the line must still be redone."""
    from . import locks
    rows = [signature(ws, key, vc_fids, place_fids)]
    rows += sorted(json.dumps(p, sort_keys=True, default=str) for p in _pop_rows(ws.gpkg, key))
    rows += sorted(json.dumps({k: r[k] for k in locks.STAGE_FIELDS}, sort_keys=True)
                   for r in _stage_rows(ws.gpkg, key))
    return hashlib.sha1("\n".join(rows).encode(), usedforsecurity=False).hexdigest()


def _redo_copy(ws, key, data, gone):
    """What Undo of a step is about to replace, for Redo: the barangay's precincts (exact shapes) and POP rows, the
    points of the voting centers the step moved, its street blocks, and the stage rows `gone` (whole, oldest first)."""
    from . import locks
    copy = {"state": "undoing", "precincts": [_saved_row(f) for f in _feats(ws, key)],
            "pop": _pop_rows(ws.gpkg, key)}
    if data.get("voting_centers"):               # with their fields: a placed one is added again
        copy["voting_centers"] = [_point_row(ws, fid, attrs=True) for fid in _vc_fids(data)]
    if data.get("places"):
        copy["places"] = [_point_row(ws, fid, "places", attrs=True) for fid in _fids(data, "places")]
    if "blocks" in data:
        copy["blocks"] = B.rows(ws, key, exact=True)
    want = set(gone)
    copy["stages"] = [{k: r[k] for k in locks.STAGE_FIELDS} for r in _stage_rows(ws.gpkg, TOWN) if r["id"] in want]
    return copy


def _complete(copy, data):
    """Does a Redo copy hold every part Redo writes?"""
    need = ["precincts", "pop", "stages", "sig"]
    need += [part for part in ("voting_centers", "places") if data.get(part)]
    need += ["blocks"] if "blocks" in data else []
    return all(k in copy for k in need)


def _top(rows):
    """The newest step that is done: Undo takes it next (None: none)."""
    done = [r for r in rows if not r["UNDONE"]]
    return done[-1] if done else None


def _next_redo(rows, redo_of=_redo_json):
    """(the step Redo puts back next, why it cannot: "" when it can), or (None, "") when there is nothing to redo. Redo
    takes the oldest step undone since the newest step that is done and still on the line: with its Redo copy, or why
    it cannot be redone. A step undone before a later change is off the line (end_redo cleared it), as is one undone
    before Redo was there. `rows`: oldest first, with id and UNDONE; redo_of(row): its Redo copy."""
    top = _top(rows)
    for r in rows:
        if not r["UNDONE"] or (top is not None and r["id"] <= top["id"]):
            continue
        copy = redo_of(r)
        if copy.get("state") in ("undone", "redoing"):
            return r, ""
        if copy.get("why"):
            return r, copy["why"]
    return None, ""


def _put_back(ws, key, copy, label, stages_out=(), stages_in=None, what="Undo"):
    """Make barangay `key` (or the town) as `copy` has it: Undo with the copy saved before the step, Redo with the one
    saved before its Undo. In this order, each part repeatable: the precincts (one save), the POP rows, the barangays'
    order and the POP record (a whole-town copy), the stage rows (`stages_out` deleted, `stages_in` written again with
    new ids, in their order), the totals, the voting center points, the sitio / purok points, the street blocks.
    Returns the new stage ids."""
    from . import locks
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
        lyr.beginEditCommand(f"COMELEC Cagayan QGIS: {label}")
        for f in _feats(ws, key):
            lyr.deleteFeature(f.id())
        for row in copy["precincts"]:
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
        roll_back(lyr, not was_editing)
        raise RuntimeError(f"{what} could not be saved: {msg}")
    lyr.reload()                                           # QGIS 4 + GDAL: make sure the save reaches the file
    pop = pop_table.load(ws.gpkg)
    if pop or copy["pop"]:
        rows_ = [dict(p) for p in pop.rows.values()
                 if not _mine(key, pop_table._key(p.get("BRGY_CODE"), p.get("BRGY")))] + copy["pop"]
        rows_.sort(key=lambda p: (p.get("POP_ORDER") is None, p.get("POP_ORDER") or 0, p.get("PRC_NO") or ""))
        pop_table.store(ws.gpkg, rows_)
    _restore_order(ws, copy.get("barangay_order"), what)   # a whole-town copy: the barangays' order, as it was
    if "pop_record" in copy:   # Import POP, Renumber precincts: the POP record from before, with its POP (Low 7)
        try:   # provenance only, as every other write of the record (review5 Low 6)
            from . import pop_import
            pop_import.put_back_record(ws.gpkg, copy["pop_record"])
        except Exception as exc:  # noqa: BLE001 - never fails an Undo: the totals are recounted, the step marked undone
            log_warning(f"{what}: the POP's date and file name could not be put back: {exc}")
    if stages_out:
        _delete_stages(ws.gpkg, stages_out)
    added = []
    if stages_in:
        rows_ = [{k: r.get(k, "") for k in locks.STAGE_FIELDS} for r in stages_in]
        locks.add_stage_rows(ws.gpkg, rows_)
        added = [r["id"] for r in rows_]
    P.recompute_totals(ws, save=True)
    _restore_points(ws, copy.get("voting_centers"), what)
    _restore_points(ws, copy.get("places"), what, "places")
    if "blocks" in copy:                         # street blocks: back with their precincts
        B.restore(ws, key, copy["blocks"])
    elif key == TOWN:                            # Renumber precincts taken back: the blocks follow the old numbers
        for k in B.barangays_using(ws):
            B.follow(ws, k)
    return added


def undo(ws, force=False, keep=True, no_redo=""):
    rows = _all(ws.gpkg)
    r = _top(rows)
    if r is None:
        raise ValueError("Nothing to undo: no command has changed this workspace yet")
    key, data = r["BRGY_KEY"], json.loads(r["DATA"])
    nxt, _why = _next_redo(rows)
    if keep and nxt is not None and _redo_json(nxt).get("state") == "redoing":
        raise ValueError(f"Redo of '{nxt['LABEL']}' stopped part-way. Press Redo to finish it first")
    if not force and r["AFTER"] and _sig(ws, r) != r["AFTER"]:
        raise EditedSince(f"The precincts of {r['BRGY']} were edited after '{r['LABEL']}': undoing it also undoes "
                          "those edits")
    # the stage rows the command wrote; a command that failed part-way was never finished: every row since it began
    gone = data.get("stages_added", [] if r["AFTER"] else _stages_since(ws, key, data))
    gone = _with_reviews(ws.gpkg, gone) if gone else []
    why = no_redo or _redo_why(key, data)
    copy = None
    if keep and not why:                         # Redo's copy of what this Undo replaces, written before anything else
        copy = _redo_json(r)
        if copy.get("state") != "undoing":       # an Undo that stopped part-way goes on with the copy it saved first
            copy = _redo_copy(ws, key, data, gone)
            _set_fields(ws.gpkg, r["id"], REDO=json.dumps(copy))
    if not keep:                                 # a failed command: put back and forgotten (its caller says why)
        with own_writes():
            _put_back(ws, key, data, f"undo {r['LABEL']}", stages_out=gone)
        drop(ws, r["id"])
        return r["LABEL"]
    try:
        with own_writes():
            _put_back(ws, key, data, f"undo {r['LABEL']}", stages_out=gone)
        if data.get("comment"):   # the comment the change was made for, as it was (an approved proposal waits for
            # approval again). Not when a failed command is put back (keep=False): its comment was never closed
            C.put_back(ws, data["comment"]["id"], data["comment"].get("before"))
        if copy is not None:
            copy.update(state="undone", sig=full_signature(ws, key, _vc_fids(data), _fids(data, "places")))
        _mark_undone(ws, r["id"], copy, why)
    except Exception as exc:
        raise RuntimeError(f"Undo stopped part-way ({exc}). Press Undo again to finish it") from exc
    return r["LABEL"]


def peek_redo(ws):
    """What Redo would put back: {"id", "created", "label", "brgy", "ok", "why"} (ok False: it cannot, and why), or
    None when there is nothing to redo. Quick: only that step's Redo copy is read (for the panel's Redo label)."""
    ds, lyr = _open(ws.gpkg)
    try:
        if lyr is None or lyr.GetLayerDefn().GetFieldIndex("REDO") < 0:
            return None
        lyr.SetIgnoredFields(["DATA", "AFTER", "REDO"])
        rows = sorted(({"id": f.GetFID(), "UNDONE": _txt(_get(f, "UNDONE"))} for f in lyr), key=lambda r: r["id"])
        lyr.SetIgnoredFields([])
        found = {}

        def redo_of(row):
            f = lyr.GetFeature(row["id"])
            found.update(created=f.GetField("CREATED"), label=f.GetField("LABEL"), brgy=f.GetField("BRGY"))
            return _redo_json({"REDO": f.GetField("REDO")})
        r, why = _next_redo(rows, redo_of)
    finally:
        lyr = ds = None
    if r is None:
        return None
    return {"id": r["id"], **found, "ok": not why, "why": why}


def redo_changes(ws, sid):
    """The numbers of the precincts Redo of entry `sid` would change: those it puts back other than they are now, and
    those it removes (the final-precinct check, quick._plan_redo)."""
    r = next((x for x in _all(ws.gpkg) if x["id"] == sid), None)
    copy = _redo_json(r) if r is not None else {}
    if "precincts" not in copy:
        return []
    then, now = {}, {}
    for row in copy["precincts"]:
        row = {k: v for k, v in row.items() if k in ("attrs", "wkt")}   # as _row gives it (the WKB is only for Redo)
        then.setdefault(_txt(row["attrs"].get("PRC_NO")).upper(), []).append(
            json.dumps(row, sort_keys=True, default=str))
    for f in _feats(ws, r["BRGY_KEY"]):
        now.setdefault(_txt(f["PRC_NO"]).upper(), []).append(json.dumps(_row(f), sort_keys=True, default=str))
    return sorted(n for n in set(then) | set(now) if sorted(then.get(n, [])) != sorted(now.get(n, [])))


def redo(ws):
    """Put back the step Undo took back last (peek_redo says which): its barangay as it was just before that Undo. The
    step is done again, and can be undone again. Returns its label. Before anything is written: EditedSince when the
    barangay was changed since that Undo; ValueError when there is nothing to redo or the step cannot be redone."""
    rows = _all(ws.gpkg)
    r, why = _next_redo(rows)
    if r is None:
        raise ValueError("Nothing to redo")
    if why:
        raise ValueError(f"'{r['LABEL']}' cannot be redone yet: {why}")
    top = _top(rows)
    if top is not None and _redo_json(top).get("state") == "undoing":
        raise ValueError(f"Undo of '{top['LABEL']}' stopped part-way. Press Undo to finish it first")
    key, data, copy = r["BRGY_KEY"], _data(r), _redo_json(r)
    if not data or not _complete(copy, data):
        raise ValueError(f"'{r['LABEL']}' cannot be redone: its saved copy is not complete")
    if copy["state"] != "redoing":               # a Redo that stopped part-way is finished without this check
        if full_signature(ws, key, _vc_fids(data), _fids(data, "places")) != copy["sig"]:
            raise EditedSince(f"{r['BRGY']} was changed after '{r['LABEL']}' was undone: redoing it would undo those "
                              "changes. Nothing was changed")
        copy.update(state="redoing", redo_mark=_last_stage(ws))   # every row written from here on has a higher id
        _set_fields(ws.gpkg, r["id"], REDO=json.dumps(copy))
    # the check rows a Redo that stopped part-way had written already (none when this Redo has just begun)
    left = [x["id"] for x in _stage_rows(ws.gpkg, key) if (x["id"] or 0) > copy.get("redo_mark", 0)]
    try:
        with own_writes():
            added = _put_back(ws, key, copy, f"redo {r['LABEL']}", stages_out=left, stages_in=copy["stages"],
                              what="Redo")
        data["stages_added"] = added
        _set_fields(ws.gpkg, r["id"], UNDONE="", REDONE=_now(), REDO="", DATA=json.dumps(data), AFTER=_sig(ws, r))
    except Exception as exc:
        raise RuntimeError(f"Redo stopped part-way ({exc}). Press Redo again to finish it") from exc
    return r["LABEL"]


_ENDS = "UNDONE IS NOT NULL AND UNDONE <> '' AND REDO IS NOT NULL AND REDO <> ''"


def end_redo(ws, new_stages=()):
    """Something else was changed and saved (a new step; QGIS's own drawing; a restore point put back): nothing can be
    redone any more. Each undone step loses its Redo copy and its saved copy. A step whose Redo stopped part-way counts
    as done, as far as it got: it keeps its saved copy, so Undo can take it back, with the stage rows that Redo had
    written (all since it began but `new_stages`, the new step's own). A step whose Undo stopped part-way is still
    done: it keeps the copy its Undo goes on with. Only reads, unless there is something to end."""
    gpkg = getattr(ws, "gpkg", None)
    if not gpkg:
        return
    ds, lyr = _open(gpkg)
    try:
        defn = lyr.GetLayerDefn() if lyr is not None else None
        if defn is None or defn.GetFieldIndex("REDO") < 0 or defn.GetFieldIndex("UNDONE") < 0:
            return
        lyr.SetAttributeFilter(_ENDS)
        undone = [{"id": f.GetFID(), **{k: _get(f, k) for k in ("BRGY_KEY", "DATA", "REDO")}} for f in lyr]
    finally:
        lyr = ds = None
    for r in undone:
        copy = _redo_json(r)
        if copy.get("state") == "redoing":
            data = _data(r)
            data["stages_added"] = [x["id"] for x in _stage_rows(gpkg, r["BRGY_KEY"])
                                    if (x["id"] or 0) > copy.get("redo_mark", 0) and x["id"] not in new_stages]
            _set_fields(gpkg, r["id"], UNDONE="", REDONE=_now(), REDO="", DATA=json.dumps(data))
        else:
            _set_fields(gpkg, r["id"], REDO="", DATA="", AFTER="")


# ------------------------------------------------------------------------------------------ restore points (1.4.0)
RESTORE_FOLDER = "restore_points"
RESTORE_KEEP = 3                 # copies kept of each kind, automatic and named (a kit's file is tens of MB)
AUTO_LABEL = "before saving"     # the automatic copy at a save (watch_saves); every other label is a named point
RESTORE_EVERY_S = 120            # a save copies the file at most this often
AS_ISSUED = ".as_issued.gpkg"
# the information table of a map file the provincial office received (returns.receive, 1.4.0 phase 4): its kit as
# issued is the office's own copy, put beside it then, never a copy of the received file itself
RECEIVED_KEY = "OFFICE_RECEIVED"
RETURNED_KEY = "EO_RETURNED_AT"  # ... and of one the EO sent back (returns.make_return): when, last
PRINT_KEY = "KIT_PRINT"          # ... and of a kit: what its map was when it was issued (map_print)
# what a restore puts back: what the EO and the add-on change in a kit (the read-only layers never change in EO mode)
RESTORE_TABLES = ("precincts", "voting_centers", "pop_precincts", "precinct_stages", "precinct_locks",
                  "precinct_lock_log")
_WATCHED = {}


def remove_db(path):
    """Delete a GeoPackage copy with SQLite's side files; one that cannot be deleted stays."""
    import os
    for tail in ("", "-wal", "-shm", "-journal"):
        try:
            os.remove(path + tail)
        except OSError:
            pass


def _copy_file(src, dst):
    """A consistent copy of a GeoPackage (SQLite's backup, so a file QGIS has open copies whole), written beside the
    target first, checked, and then put in place: one file that opens read-only (no journal beside it). OSError when
    it cannot be made, or is not whole: nothing is left then, and `dst` is as it was."""
    import os
    import sqlite3
    from .workspace import ro_uri
    part = dst + ".part"
    remove_db(part)
    count = "select count(*) from sqlite_master where type = 'table'"
    try:
        s = sqlite3.connect(ro_uri(src), uri=True)
        try:
            want = s.execute(count).fetchone()[0]
            d = sqlite3.connect(part)
            try:
                s.backup(d)
            finally:
                d.close()
        finally:
            s.close()
        d = sqlite3.connect(part)
        try:
            d.execute("PRAGMA journal_mode=DELETE")
            got = d.execute(count).fetchone()[0]
        finally:
            d.close()
        if not want or got != want:
            raise OSError(f"the copy is not whole ({got} of {want} tables)")
        os.replace(part, dst)
    except (sqlite3.Error, OSError) as exc:
        remove_db(part)
        raise OSError(f"{os.path.basename(src)} could not be copied: {getattr(exc, 'strerror', None) or exc}") \
            from exc
    return dst


# what was read of the copies, which are never changed once made (a copy that could not be read is read again)
_KIT_IDS = {}                    # {path: ((mtime, size), KIT_ID)}
_WHOLE = {}                      # {path: ((mtime, size), KIT_ID)} of the kits as issued that are still_as_issued


def _meta_of(gpkg):
    """A copy's information table, through sqlite and closed at once: W.read_meta goes through QGIS's connection
    pool, which keeps the file open, and Windows then cannot delete it when it is pruned (Windows run, 1.4.0). None
    when it cannot be read (not a map file, or damaged)."""
    import sqlite3
    from . import workspace as W
    try:
        con = sqlite3.connect(W.ro_uri(gpkg), uri=True)
        try:
            return dict(con.execute(f'SELECT "key", "value" FROM "{W.META_TABLE}"').fetchall())   # nosec B608
        finally:
            con.close()
    except sqlite3.Error:
        return None


def _kit_id(gpkg):
    """A map file's KIT_ID ("" when it is not a kit's); None when the file cannot be read."""
    meta = _meta_of(gpkg)
    return None if meta is None else _txt(meta.get("KIT_ID"))


def map_print(gpkg):
    """What a map file's precincts (every value and shape), voting centers (name, barangay, point; their counts
    follow the precincts) and stored POP (without its date, which the upgrade at the first open may add) are, hashed.
    "" when it cannot be read."""
    import sqlite3
    from . import workspace as W
    h = hashlib.sha1(usedforsecurity=False)
    try:
        con = sqlite3.connect(W.ro_uri(gpkg), uri=True)
        try:
            for table in ("precincts", "voting_centers", pop_table.TABLE):
                cols = [r[1] for r in con.execute(f'pragma table_info("{table}")')]
                if table == "voting_centers":
                    cols = [c for c in cols if c.lower() in ("fid", "geom", "brgy", "vc_name")]
                elif table == pop_table.TABLE:
                    cols = [c for c in cols if c.lower() not in ("fid", "pop_date")]
                    if not cols:
                        continue             # no POP was imported yet
                if not cols:
                    return ""
                names = ", ".join(f'"{c}"' for c in cols)
                by = "PRC_NO" if table == pop_table.TABLE else "fid"
                for row in con.execute(f'select {names} from "{table}" order by "{by}"'):   # nosec B608 - the table's own
                    h.update(repr(row).encode("utf-8"))
        finally:
            con.close()
    except sqlite3.Error:
        return ""
    return h.hexdigest()


def mark_as_issued(gpkg):
    """The last step of making a kit: its map file records what it holds now (PRINT_KEY). A copy of it can then be
    told from a map that was changed since (still_as_issued). Raises OSError when the map file cannot be read (tried
    three times: another program may hold it for a moment): a kit without it would never have a copy as issued."""
    import os
    from . import workspace as W
    for wait in (0.5, 1.5, 0):
        seen = map_print(gpkg)
        if seen:
            W.write_meta(gpkg, **{PRINT_KEY: seen})
            return
        time.sleep(wait)
    raise OSError(f"The map file {os.path.basename(gpkg)} could not be read to finish the kit. Close other programs "
                  "using it and make the kit again.")


def still_as_issued(gpkg, kit_id):
    """Is this map file the kit `kit_id` as it was issued: whole, not changed since, not sent back or received? False
    also when it cannot be read, or its kit did not record what it held."""
    meta = _meta_of(gpkg) or {}
    return bool(kit_id and _txt(meta.get("KIT_ID")) == kit_id and not _txt(meta.get(RETURNED_KEY))
                and not _txt(meta.get(RECEIVED_KEY)) and _txt(meta.get(PRINT_KEY))
                and _txt(meta.get(PRINT_KEY)) == map_print(gpkg))


def _same_kit(ws, path, live=None):
    """Is the copy at `path` of the kit that is open (the same KIT_ID; none in either: a map that is not a kit's)? A
    new kit of a town is often unpacked over the old one, and the old kit's copies are then still beside it. live:
    the open map's KIT_ID, when the caller has it."""
    import os
    try:
        st = os.stat(path)
    except OSError:
        return False
    at = (st.st_mtime_ns, st.st_size)
    if _KIT_IDS.get(path, (None,))[0] != at:
        _KIT_IDS.pop(path, None)
        kit_id = _kit_id(path)
        if kit_id is None:
            return False
        _KIT_IDS[path] = (at, kit_id)
    live = _kit_id(ws.gpkg) if live is None else live
    return live is not None and _KIT_IDS[path][1] == live


def _stem(ws):
    import os
    return os.path.splitext(os.path.basename(ws.gpkg))[0]


def as_issued_path(ws):
    import os
    return os.path.join(ws.folder, _stem(ws) + AS_ISSUED)


def as_issued(ws):
    """The kit as issued, when its copy is beside the map file, of this kit, and whole; else None."""
    path = as_issued_path(ws)
    if not _same_kit(ws, path):
        return None
    if _WHOLE.get(path) != _KIT_IDS[path]:
        if not still_as_issued(path, _KIT_IDS[path][1]):
            return None
        _WHOLE[path] = _KIT_IDS[path]
    return path


def keep_as_issued(ws):
    """A kit's map file (its information table has a KIT_ID) as issued: copied once, at the first open, beside it;
    never overwritten. Only a map that is still as issued is copied (still_as_issued): when the copy is lost or
    damaged, or could not be made in time, a changed map never takes its place, and there is none. A copy of another
    kit (a new kit unpacked over the old one), or a damaged one, is set aside first (<stem>.as_issued.old-<n>.gpkg). A
    file that is not a kit's, one that was sent back or that the provincial office received (returns.receive puts the
    office's own kit beside it), or a folder that cannot be written, gets none. Returns the copy's path, or None."""
    import os
    from . import workspace as W
    meta = W.read_meta(ws.gpkg) if ws.gpkg and not ws.gpkg.endswith(AS_ISSUED) else {}
    if not meta.get("KIT_ID"):
        return None
    kept = as_issued(ws)
    if kept or meta.get(RECEIVED_KEY) or meta.get(RETURNED_KEY):
        return kept
    path = as_issued_path(ws)
    if not os.access(ws.folder, os.W_OK):
        return None
    if not still_as_issued(ws.gpkg, _txt(meta["KIT_ID"])):
        log_warning("There is no copy of this kit as it was issued, and the map has changed since (or cannot be read "
                    "now), so none is made: the list of what changed since the kit cannot be made on this computer")
        return None
    if os.path.exists(path):
        n = 1
        while os.path.exists(f"{path[:-5]}.old-{n}.gpkg"):
            n += 1
        os.replace(path, f"{path[:-5]}.old-{n}.gpkg")
    return _copy_file(ws.gpkg, path)


def take_restore_point(ws, label="saved", keep=None):
    """A copy of the map file as it is on disk now, in restore_points/ beside it
    (<stem>.<YYYYMMDD-HHMMSS>.<label>.gpkg). The newest RESTORE_KEEP of its label are kept: the automatic copies at a
    save (AUTO_LABEL) never push out a named point, and going back and forth never pushes out "before the POP update".
    keep: a copy that stays whatever its age (the one restore goes back to). Returns the copy's path."""
    import os
    folder = os.path.join(ws.folder, RESTORE_FOLDER)
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    safe = "".join(c if c.isalnum() else "-" for c in label)[:30]
    path = os.path.join(folder, f"{_stem(ws)}.{stamp}.{safe}.gpkg")
    n = 1
    while os.path.exists(path):
        n += 1
        path = os.path.join(folder, f"{_stem(ws)}.{stamp}-{n}.{safe}.gpkg")
    _copy_file(ws.gpkg, path)
    for old in [p["path"] for p in restore_points(ws) if p["label"] == safe.replace("-", " ")][RESTORE_KEEP:]:
        if keep is None or os.path.abspath(old) != os.path.abspath(keep):
            remove_db(old)
    return path


def restore_points(ws):
    """[{"path", "created" (datetime), "label"}]: this kit's restore points, newest first; the kit as issued last.
    Copies of another kit, and copies that cannot be read, are left out."""
    import os
    import re
    out = []
    folder = os.path.join(ws.folder, RESTORE_FOLDER)
    pat = re.compile(re.escape(_stem(ws)) + r"\.(\d{8}-\d{6})(?:-\d+)?\.([^.]*)\.gpkg$")
    live = _kit_id(ws.gpkg)
    for name in os.listdir(folder) if os.path.isdir(folder) else ():
        m = pat.match(name)
        if m and _same_kit(ws, os.path.join(folder, name), live):
            out.append({"path": os.path.join(folder, name), "label": m.group(2).replace("-", " "),
                        "created": datetime.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S"),
                        "mtime": os.path.getmtime(os.path.join(folder, name))})
    out.sort(key=lambda p: (p["created"], p["mtime"]), reverse=True)
    issued = as_issued(ws)
    if issued:
        out.append({"path": issued, "label": "as issued", "created": datetime.datetime.fromtimestamp(
            os.path.getmtime(issued)), "mtime": os.path.getmtime(issued)})
    return out


def watch_saves(ws):
    """In EO mode, each save of the precincts or the voting centers first copies the map file as it was, the last
    save (take_restore_point), at most once every RESTORE_EVERY_S seconds. Attached once per layer."""
    from . import eo_mode

    def before(*_args):
        if eo_mode.is_full():
            return
        pts = [p for p in restore_points(ws) if p["label"] != "as issued"]
        if pts and time.time() - pts[0]["mtime"] < RESTORE_EVERY_S:
            return
        try:
            take_restore_point(ws, AUTO_LABEL)
        except Exception as exc:  # noqa: BLE001 - a copy that fails never stops a save, and the EO is told
            eo_mode.notify(f"No restore point could be made before this save ({exc}). Your work is saved as usual. "
                           "Check that the disk is not full.")

    for lyr in (ws.precincts, ws.layers.get("voting_centers")):
        if lyr is None or lyr.id() in _WATCHED:
            continue
        lyr.beforeCommitChanges.connect(before)
        lyr.willBeDeleted.connect(lambda lid=lyr.id(): _WATCHED.pop(lid, None))
        _WATCHED[lyr.id()] = before


def restore(ws, path):
    """Go back to a restore point (or the kit as issued): the EO's tables (RESTORE_TABLES), the barangays' order in the
    POP and the POP record of the information table are put back from the copy at `path`, all of it or nothing. The
    file as it is now is kept as a restore point first; then unsaved edits are dropped (the panel asks first). The
    layers reload; the totals, the voting-center list and the final marks follow (when one of them fails, the map is
    back all the same, and the EO is told). Returns the restore point made of the file as it was. ValueError, with
    nothing changed, when the copy is damaged or of another kit, or the open map file cannot be read now."""
    import os
    import sqlite3
    from . import eo_mode, locks, pop_import, voting_centers
    from . import precincts as P
    from . import workspace as W
    if not os.path.exists(path):
        raise ValueError("That restore point is no longer there")

    def tables(gpkg):
        """{table: (its columns, its number of rows)} of the RESTORE_TABLES and the barangays in a file."""
        con = sqlite3.connect(W.ro_uri(gpkg), uri=True)
        try:
            names = [t for (t,) in con.execute("select name from sqlite_master where type = 'table'")]
            return {t: ([r[1] for r in con.execute(f'pragma table_info("{t}")')],
                        con.execute(f'select count(*) from "{t}"').fetchone()[0])   # nosec B608 - a fixed name
                    for t in names if t in RESTORE_TABLES + ("barangays",)}
        finally:
            con.close()
    meta = _meta_of(path)
    try:
        theirs = tables(path) if meta is not None else {}
    except sqlite3.Error:
        theirs = {}
    # a whole map has its barangays; it may have no precincts yet, no stored POP and no stages (a copy from before the
    # first one was drawn, the first Import POP, or 1.4.0): going back then empties them
    if "precincts" not in theirs or not theirs.get("barangays", ((), 0))[1]:
        raise ValueError("That copy is damaged: it holds no map. Nothing was changed. Choose another one")
    now = _meta_of(ws.gpkg)
    try:
        mine = tables(ws.gpkg) if now is not None else {}
    except sqlite3.Error:
        mine = {}
    if "precincts" not in mine:
        raise ValueError("The map file that is open cannot be read at the moment. Nothing was changed. Close other "
                         "programs that use it, and go back again")
    if not _same_kit(ws, path, _txt(now.get("KIT_ID"))):
        raise ValueError("That copy is of another kit. Nothing was changed. Choose another one")
    before = take_restore_point(ws, "before going back", keep=path)
    for lyr in ws.layers.values():
        if lyr.isEditable():
            lyr.rollBack()
    ds = ogr.Open(ws.gpkg, 1)
    try:
        ds.ExecuteSQL("ATTACH DATABASE '" + path.replace("'", "''") + "' AS rp")
        try:
            ds.StartTransaction()
            try:
                for t in RESTORE_TABLES:
                    if t not in mine:
                        continue
                    ds.ExecuteSQL(f'DELETE FROM main."{t}"')   # nosec B608 - a fixed name
                    cols = [c for c in mine[t][0] if c in theirs.get(t, ((),))[0]]
                    if cols:
                        c = ", ".join(f'"{x}"' for x in cols)
                        ds.ExecuteSQL(f'INSERT INTO main."{t}" ({c}) SELECT {c} FROM rp."{t}"')   # nosec B608
                if "POP_ORDER" in mine["barangays"][0]:
                    then = ('(SELECT b."POP_ORDER" FROM rp."barangays" b WHERE b."fid" = main."barangays"."fid")'
                            if "POP_ORDER" in theirs["barangays"][0] else "NULL")
                    ds.ExecuteSQL(f'UPDATE main."barangays" SET "POP_ORDER" = {then}')   # nosec B608 - fixed names
                W.set_meta(ds, **pop_import.record_back(now, pop_import.record_of(meta)))
                ds.CommitTransaction()
            except Exception:
                ds.RollbackTransaction()         # all of it or none: the map stays as it was
                raise
        finally:
            ds.ExecuteSQL("DETACH DATABASE rp")
    finally:
        ds = None
    try:
        end_redo(ws)                             # the undone steps were of the map as it was: nothing to redo now
    except Exception as exc:  # noqa: BLE001 - the map is back: never reported as "could not go back"
        log_warning(f"Going back: Redo could not be ended: {exc}")
    for lyr in ws.layers.values():
        lyr.dataProvider().reloadData()
        lyr.reload()
        lyr.triggerRepaint()
    missed = []
    for step in (lambda: P.recompute_totals(ws, save=True), lambda: voting_centers.refresh(ws), lambda: locks.sync(ws)):
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - the map is back: never reported as "could not go back"
            missed.append(str(exc))
    if missed:
        eo_mode.notify("The map is back as it was then, but its totals and lists could not all be made again "
                       f"({'; '.join(missed)}). Close the map and open it again.")
    return before
