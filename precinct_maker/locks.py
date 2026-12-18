"""Final (locked) precincts: a precinct settled on the ground is locked as final, and no command, button, right-click
action, approved proposal or AI changes it until an EO unlocks it, with a reason (plan #2, decision D2).

Stored in the workspace GeoPackage, so a lock travels with the file and survives a restart of QGIS:
  precinct_locks      PRC_NO, BRGY_KEY, BRGY, LOCKED_AT, NOTE, SIGNATURE, STEP
  precinct_lock_log   one row per unlock: PRC_NO, BRGY, LOCKED_AT, UNLOCKED_AT, REASON, NOTE, SIGNATURE, BRGY_KEY,
                      STEP, UNLOCK_STEP, UNDONE
SIGNATURE is what the precinct looked like when it was locked (its data and shape, hashed the way
snapshots.signature hashes a barangay), so 4 Check can report a change made by hand afterwards (rule locked_changed).
STEP is the Undo step (snapshots, ai_undo) that locked it: Undo of a lock removes it, logged as an unlock with the reason
"Undo of ...". An unlock is a decision with a reason, not an Undo step (quick.run): Lock as final reverses it. (Were it
one, Undo would lock the precinct again before it could take back the change the EO unlocked it for.) UNLOCK_STEP is
kept for an unlock made inside an Undo step; undone() puts such a lock back. No field is added to the precincts layer:
its fields follow the COMELEC manual, and the kits' forms depend on them.

  Locked(ValueError)                 .numbers: the final precincts in the way; the message says how to unlock
  signature(f) -> text               one precinct's data and shape, hashed
  locked(ws) -> {prc: row}           numbers(ws) -> set of numbers
  message(numbers, doing="change")   the plain refusal: "0215A is final (locked). To change it, right-click ..."
  check(ws, prcs, doing="change")    raises Locked when any of `prcs` (numbers or features) is final
  check_give(ws, area, to_prc)       the receiver and every precinct whose land the area takes (give area)
  describable(ws, brgy, only)        `only` checked; None (the whole barangay) -> the precincts that are not final
  may_unlock(ws, prc, reason)        None when this unlock is allowed, else why not (decision D2: ONE place)
  lock(ws, prc, note="", step=None)  unlock(ws, prc, reason, step=None)
  undone(ws, step, label="")         after Undo of `step`: its locks go (logged), its unlocks come back
  undo_conflicts(ws, sid) -> [prc]   final precincts that Undo of entry `sid` would change (Undo is refused)
  undo_preview(ws, sid)              {"conflicts", "unlocks", "relocks", "locks"}: the same, the locks that Undo
                                     removes or puts back, and whether that step made or removed any
  changed(ws) -> [(row, feature or None)]   final precincts that differ from how they were locked (4 Check)
  as_locked(ws, numbers) -> held     before Import POP writes the POP's values onto final precincts (8 December):
                                     {number: {"before", "locked_at", "follow"}}; follow: still as locked
  follow(ws, held) -> {no: sig}      after it: those locks take the precinct as it is now (4 Check stays quiet)
  put_back_signatures(ws, held)      Undo of that update (or the update failing): the locks as they were
  followed(ws, sid) -> held          what an Undo step's update did to final precincts (read from its saved copy)
  log(ws) -> [row]                   the unlocks, newest first
  sync(ws)                           the project variable the label expression reads (" (final)"), and the label

Territory stages (1.4.0): precinct_stages, one row per step a territory reached: PRC_NO, BRGY_KEY, BRGY, STAGE, REASON,
DAY, WHO (a title, never a person's name), SHAPE_FP, NOTE. The newest row of a precinct is its stage. "Territory
checked" holds while the precinct's number, POP values and shape stay as they were (SHAPE_FP): a later edit or a POP
update clears it. A final (locked) precinct's stage is Final, read from the locks, which stay the record of finality.
  shape_fp(f) -> text                 what a check holds to, hashed
  stages(ws) -> {prc: stage}          each precinct's stage now ("current" False: changed since)
  set_stage(ws, prc, stage, reason, note="")   a new stage row (Territory checked needs one of REASONS)
  add_stages(ws) -> bool              the upgrade: the table, with the locks and "Checked on the ground" remarks read in
"""
import datetime
import hashlib
import json
import os
import re
import sqlite3
import urllib.request

from osgeo import gdal, ogr
from qgis.core import QgsExpressionContextUtils, QgsFeature, QgsProject

from . import precincts as P
from . import snapshots as S

ogr.UseExceptions()
TABLE = "precinct_locks"
LOG = "precinct_lock_log"
FIELDS = ("PRC_NO", "BRGY_KEY", "BRGY", "LOCKED_AT", "NOTE", "SIGNATURE", "STEP")
LOG_FIELDS = ("PRC_NO", "BRGY", "LOCKED_AT", "UNLOCKED_AT", "REASON", "NOTE", "SIGNATURE", "BRGY_KEY", "STEP",
              "UNLOCK_STEP", "UNDONE")
# the project variable the precinct label reads: the final precincts' numbers, comma-separated (styles.FINAL)
VARIABLE = "precinct_maker_final"
UNLOCK_HOW = "right-click {n} → Unlock"


class Locked(ValueError):
    """A change would touch a final (locked) precinct. str() is the plain message, with how to unlock."""

    def __init__(self, numbers, doing="change"):
        self.numbers = sorted(set(numbers))
        super().__init__(message(self.numbers, doing))


def _txt(v):
    return "" if v is None or str(v) == "NULL" else str(v).strip()


def _no(prc):
    """A precinct's number (upper case), given the number or the precinct itself (a feature)."""
    return _txt(prc["PRC_NO"] if isinstance(prc, QgsFeature) else prc).upper()


def _now():
    return f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}"


def _and(items):
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def message(numbers, doing="change"):
    """The refusal in plain words, with how to fix it (Part 3A, 5)."""
    nos = sorted(set(numbers))
    if not nos:
        return ""
    if doing == "undo":
        if len(nos) == 1:
            return (f"Undo would change {nos[0]}, which is final (locked). To undo, first "
                    f"{UNLOCK_HOW.format(n=nos[0])}.")
        return (f"Undo would change {_and(nos)}, which are final (locked). To undo, first right-click each one → "
                "Unlock.")
    if doing == "approve":
        if len(nos) == 1:
            return (f"This proposal changes {nos[0]}, which is final (locked). To approve it, first "
                    f"{UNLOCK_HOW.format(n=nos[0])}; or reject the proposal.")
        return (f"This proposal changes {_and(nos)}, which are final (locked). To approve it, first right-click each "
                "one → Unlock; or reject the proposal.")
    if len(nos) == 1:
        return f"{nos[0]} is final (locked). To change it, {UNLOCK_HOW.format(n=nos[0])}."
    return f"{_and(nos)} are final (locked). To change them, right-click each one → Unlock."


# ------------------------------------------------------------------------------------------ storage
# One open of the GeoPackage per read (both tables) and per change (both tables): opening it is most of the time taken.
# Reads go straight to SQLite, read-only (about 1 ms; GDAL takes about 10 ms to open a GeoPackage, and every command
# read as the EO types checks the locks); changes go through OGR, which registers the tables in the GeoPackage.
STAGES = "precinct_stages"
STAGE_FIELDS = ("PRC_NO", "BRGY_KEY", "BRGY", "STAGE", "REASON", "DAY", "WHO", "SHAPE_FP", "NOTE")
TABLES = {TABLE: FIELDS, LOG: LOG_FIELDS, STAGES: STAGE_FIELDS}


def _load(gpkg):
    """{TABLE: [row], LOG: [row]}, in one read. Rows: {"id", field: text}. A table not made yet: []."""
    out = {t: [] for t in TABLES}
    if not gpkg or not os.path.exists(gpkg):
        return out
    try:
        con = sqlite3.connect("file:" + urllib.request.pathname2url(os.path.abspath(gpkg)) + "?mode=ro", uri=True,
                              timeout=5)
        try:
            have = {r[0] for r in con.execute("select name from sqlite_master where type = 'table' and name in "   # nosec B608
                                              f"({', '.join('?' * len(TABLES))})", tuple(TABLES))}
            for table, fields in TABLES.items():
                if table in have:
                    cur = con.execute(f'select * from "{table}"')   # nosec B608 - a fixed name
                    names = [c[0] for c in cur.description]
                    for r in cur:
                        rec = dict(zip(names, r))
                        out[table].append({"id": rec.get("fid"), **{k: _txt(rec.get(k)) for k in fields}})
        finally:
            con.close()
        return out
    except sqlite3.Error:   # busy at this moment, or not readable this way: read it through GDAL
        out = {t: [] for t in TABLES}
    ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR | gdal.OF_READONLY)
    try:
        for table, fields in TABLES.items():
            lyr = ds.GetLayerByName(table) if ds else None
            if lyr is not None:
                out[table] = [{"id": f.GetFID(), **{k: _txt(S._get(f, k)) for k in fields}} for f in lyr]
    finally:
        lyr = ds = None
    return out


class _Edit:
    """Both tables open for changes, in one open (made, or given missing fields, on first use):
    with _Edit(gpkg) as e: e.add(LOG, row); e.delete(TABLE, fid); e.update(LOG, fid, UNDONE=...)."""

    def __init__(self, gpkg):
        self.gpkg = gpkg

    def __enter__(self):
        self.ds = ogr.Open(self.gpkg, 1)
        self.lyr = {}
        for table, fields in TABLES.items():
            lyr = self.ds.GetLayerByName(table)
            if lyr is None:
                lyr = self.ds.CreateLayer(table, None, ogr.wkbNone, options=["FID=fid"])
            defn = lyr.GetLayerDefn()
            have = {defn.GetFieldDefn(i).GetName().upper() for i in range(defn.GetFieldCount())}
            for name in fields:
                if name not in have:
                    lyr.CreateField(ogr.FieldDefn(name, ogr.OFTString))
            self.lyr[table] = lyr
        return self

    def add(self, table, row):
        lyr = self.lyr[table]
        f = ogr.Feature(lyr.GetLayerDefn())
        for k in TABLES[table]:
            if row.get(k) not in (None, ""):
                f.SetField(k, str(row[k])[:254])
        lyr.CreateFeature(f)
        return f.GetFID()

    def delete(self, table, fid):
        if self.lyr[table].GetFeature(fid) is not None:
            self.lyr[table].DeleteFeature(fid)

    def update(self, table, fid, **vals):
        f = self.lyr[table].GetFeature(fid)
        if f is not None:
            for k, v in vals.items():
                f.SetField(k, v)
            self.lyr[table].SetFeature(f)

    def __exit__(self, *exc):
        self.lyr = self.ds = None
        return False


# ------------------------------------------------------------------------------------------ reading
def signature(f):
    """One precinct's data and shape, hashed as snapshots.signature hashes a barangay (a lock does not count)."""
    return hashlib.sha1(json.dumps(S._row(f), sort_keys=True, default=str).encode(), usedforsecurity=False).hexdigest()


def _locked(rows):
    return {r["PRC_NO"].upper(): r for r in rows if r["PRC_NO"]}


def locked(ws):
    """{number: row} of the final precincts of this workspace."""
    return _locked(_load(getattr(ws, "gpkg", None))[TABLE])


def numbers(ws):
    return set(locked(ws))


def log(ws):
    """The unlocks, newest first: [{PRC_NO, BRGY, LOCKED_AT, UNLOCKED_AT, REASON, NOTE, UNDONE, ...}]."""
    return sorted(_load(getattr(ws, "gpkg", None))[LOG], key=lambda r: r["id"], reverse=True)


def _feats(ws, no):
    return [f for f in ws.precincts.getFeatures() if _txt(f["PRC_NO"]).upper() == no]


# ------------------------------------------------------------------------------------------ the guards
def check(ws, prcs, doing="change", final=None):
    """Raise Locked when any of `prcs` (numbers or features) is final. `final`: numbers(ws), when the caller has it."""
    final = numbers(ws) if final is None else final
    if not final:
        return
    hit = sorted({_no(p) for p in prcs if p is not None and _no(p)} & final)
    if hit:
        raise Locked(hit, doing)


def check_give(ws, area, to_prc):
    """Give area: the receiver and every precinct of its barangay whose land the area takes (as give_area finds them)
    must not be final."""
    final = numbers(ws)
    if not final:
        return
    from . import finetune as F   # finetune imports this module
    target = F.find(ws, to_prc)
    key = P.brgy_key(target)
    hit = {_no(target)} & final
    area = area.makeValid()
    for f in ws.precincts.getFeatures(area.boundingBox()):
        if f.id() == target.id() or P.brgy_key(f) != key or _no(f) not in final or not f.geometry().intersects(area):
            continue
        piece = F._polygons(f.geometry().intersection(area).makeValid())
        if not piece.isEmpty() and F._m2(ws, piece) >= 1.0:
            hit.add(_no(f))
    if hit:
        raise Locked(hit)


def describable(ws, brgy, only):
    """Territory descriptions: named precincts must not be final (raises Locked); the whole barangay (`only` None)
    means its precincts that are not final (None when none of them is final). Raises Locked when all are."""
    final = numbers(ws)
    if not final:
        return only
    if only:
        check(ws, only, final=final)
        return only
    mine = [_txt(f["PRC_NO"]).upper() for f in ws.precincts.getFeatures() if _txt(f["BRGY"]) == brgy]
    free = [n for n in mine if n not in final]
    if not free and mine:
        raise Locked(mine)
    return free if len(free) < len(mine) else None


def may_unlock(ws, prc, reason):
    """Decision D2 (recommended, 3 Dec 2026): any EO may unlock a final precinct; the reason is required and kept in
    the lock log with the date. None when allowed, else why not, in plain words. A "PES only" rule goes HERE, so every
    way to unlock (right-click, typed command, More menu) follows it."""
    if len(_txt(reason)) < 3:
        return (f"Say why you unlock {_no(prc)}: the reason is kept in the lock log with the date "
                f"(e.g. the barangay captain showed a new boundary).")
    return None


# ------------------------------------------------------------------------------------------ lock, unlock
def lock(ws, prc, note="", step=None):
    """Lock precinct `prc` (number or feature) as final, as it is now. Returns its row. The map label follows (sync)."""
    no = _no(prc)
    feats = [prc] if isinstance(prc, QgsFeature) else _feats(ws, no)
    if not feats:
        raise ValueError(f"No precinct {no} in this workspace")
    final = numbers(ws)
    if no in final:
        raise ValueError(f"{no} is already final (locked)")
    f = ws.precincts.getFeature(feats[0].id()) if feats[0].id() >= 0 else feats[0]
    row = {"PRC_NO": no, "BRGY_KEY": P.brgy_key(f), "BRGY": _txt(f["BRGY"]), "LOCKED_AT": _now(),
           "NOTE": _txt(note), "SIGNATURE": signature(f), "STEP": "" if step is None else str(step)}
    with _Edit(ws.gpkg) as e:
        row["id"] = e.add(TABLE, row)
    sync(ws, value=",".join(sorted(final | {no})))
    return row


def unlock(ws, prc, reason, step=None):
    """Unlock a final precinct: it can be changed again. The reason is required (may_unlock) and logged with the date.
    Returns the log row."""
    no = _no(prc)
    final = locked(ws)
    row = final.get(no)
    if row is None:
        raise ValueError(f"{no} is not final (not locked): nothing to unlock")
    why = may_unlock(ws, no, reason)
    if why:
        raise ValueError(why)
    with _Edit(ws.gpkg) as e:
        entry = _log_unlock(e, row, _txt(reason), step)
    sync(ws, value=",".join(sorted(set(final) - {no})))
    return entry


def _log_unlock(e, row, reason, step=None):
    entry = {**{k: row.get(k, "") for k in FIELDS}, "UNLOCKED_AT": _now(), "REASON": reason,
             "UNLOCK_STEP": "" if step is None else str(step)}
    entry["id"] = e.add(LOG, entry)
    e.delete(TABLE, row["id"])
    return entry


def undone(ws, step, label="", log_it=True, signatures=None):
    """Undo of step `step` (snapshots) was done: the locks it made go (logged as unlocked by that Undo), and the locks
    it removed come back as they were (their log row marked UNDONE). log_it=False: a step that failed part-way and was
    put back - its locks and unlocks are simply dropped, nothing is logged. signatures: followed(ws, step), read
    before the Undo (it clears the saved copy): the locks an update made follow take back their old signature.
    Returns {"unlocked": [...], "locked": [...]}.
    """
    put_back_signatures(ws, signatures)
    step = str(step)
    out = {"unlocked": [], "locked": []}
    t = _load(getattr(ws, "gpkg", None))
    final = _locked(t[TABLE])
    gone = [r for r in final.values() if r["STEP"] == step]
    back = [e for e in t[LOG] if e["UNLOCK_STEP"] == step and not e["UNDONE"]]
    if not gone and not back:
        return out
    with _Edit(ws.gpkg) as e:
        for row in gone:
            if log_it:
                _log_unlock(e, row, f"Undo of '{label}'" if label else "Undo")
            else:
                e.delete(TABLE, row["id"])
            out["unlocked"].append(row["PRC_NO"])
        now = set(final) - set(out["unlocked"])
        for entry in sorted(back, key=lambda r: r["id"], reverse=True):
            if entry["PRC_NO"] in now:
                continue
            e.add(TABLE, {k: entry.get(k, "") for k in FIELDS})
            if log_it:
                e.update(LOG, entry["id"], UNDONE=_now())
            else:
                e.delete(LOG, entry["id"])
            now.add(entry["PRC_NO"])
            out["locked"].append(entry["PRC_NO"])
    sync(ws, value=",".join(sorted(now)))
    return out


def undo_preview(ws, sid):
    """What Undo of entry `sid` (snapshots) means for the final precincts: {"conflicts": the final precincts it would
    change (Undo is then refused), "unlocks": those it unlocks (that step locked them), "relocks": those it locks
    again, "locks": did that step make or remove a lock, also one unlocked by hand since? Redo does not put such a step
    back}. One read of the lock tables; the saved copy is read only when another lock could be in the way."""
    t = _load(getattr(ws, "gpkg", None))
    final = _locked(t[TABLE])
    step = str(sid)
    unlocks = sorted(n for n, r in final.items() if r["STEP"] == step)
    relocks = sorted({e["PRC_NO"] for e in t[LOG] if e["UNLOCK_STEP"] == step and not e["UNDONE"]} - set(final))
    others = {n: r for n, r in final.items() if r["STEP"] != step}
    logged = any(step in (e["STEP"], e["UNLOCK_STEP"]) for e in t[LOG])
    return {"conflicts": _conflicts(ws, sid, others) if others else [], "unlocks": unlocks, "relocks": relocks,
            "locks": bool(unlocks or relocks or logged)}


def undo_conflicts(ws, sid):
    """The final precincts that Undo of entry `sid` (snapshots) would change: its saved copy of the barangay differs
    from them now. Locks made by that very step do not count: its Undo removes them. [] when Undo may go ahead."""
    return undo_preview(ws, sid)["conflicts"]


def _conflicts(ws, sid, final):
    r = next((x for x in S._all(ws.gpkg) if x["id"] == sid), None)
    if r is None:
        return []
    key, data = r["BRGY_KEY"], S._data(r)
    if not data:
        return []
    saved = {}
    for row in data.get("precincts", []):
        # only what S._row gives (the precinct's fields and shape as text): the exact shape ("wkb") is only for Undo,
        # and a field a later add-on adds to the copy must not look like a change (review7 Low)
        row = {k: v for k, v in row.items() if k in ("attrs", "wkt")}
        saved.setdefault(_txt(row["attrs"].get("PRC_NO")).upper(), []).append(
            json.dumps(row, sort_keys=True, default=str))
    now = {}
    for f in S._feats(ws, key):
        now.setdefault(_txt(f["PRC_NO"]).upper(), []).append(json.dumps(S._row(f), sort_keys=True, default=str))
    held = data.get("lock_signatures") or {}
    hit = []
    for no, lk in final.items():
        if lk["BRGY_KEY"] != key and no not in now and no not in saved:
            continue
        if no in held and held[no].get("locked_at") == lk["LOCKED_AT"] and len(now.get(no, [])) == 1 and \
                held[no].get("after") and \
                hashlib.sha1(now[no][0].encode(), usedforsecurity=False).hexdigest() == held[no]["after"]:
            continue   # as that update left it (Import POP, 8 December): its Undo puts it and its lock back
        if sorted(saved.get(no, [])) != sorted(now.get(no, [])):
            hit.append(no)
    return sorted(hit)


# ------------------------------------------------------------------------------------------ Import POP (8 December)
def as_locked(ws, numbers):
    """Before Import POP writes the POP's values onto these final precincts (the owner's decision of 8 December):
    {number: {"before": the lock's SIGNATURE, "locked_at": LOCKED_AT, "follow": True when the precinct is as it was
    locked}} for each with exactly one precinct on the map. Only a lock that was as locked follows the update (follow):
    a change made by hand before it is still reported by 4 Check."""
    final = locked(ws)
    want = {_no(n) for n in numbers} & set(final)
    if not want:
        return {}
    feats = {}
    for f in ws.precincts.getFeatures():
        no = _txt(f["PRC_NO"]).upper()
        if no in want:
            feats.setdefault(no, []).append(f)
    return {no: {"before": final[no]["SIGNATURE"], "locked_at": final[no]["LOCKED_AT"],
                 "follow": signature(feats[no][0]) == final[no]["SIGNATURE"]}
            for no in sorted(want) if len(feats.get(no, [])) == 1}


def follow(ws, held):
    """After Import POP wrote the POP's values onto the final precincts in `held` (as_locked, taken before): each lock
    that was as locked takes the precinct as it is now, so 4 Check does not report the update as a change by hand (rule
    locked_changed). The shape was not touched, and every one stays final. Returns {number: its signature now}, kept
    in the update's Undo step so that its Undo is not refused for these precincts (_conflicts)."""
    if not held:
        return {}
    final = locked(ws)
    now = {}
    for f in ws.precincts.getFeatures():
        no = _txt(f["PRC_NO"]).upper()
        if no in held:
            now[no] = signature(f)
    todo = {no: h for no, h in held.items() if h.get("follow") and no in now and final.get(no) is not None
            and final[no]["LOCKED_AT"] == h.get("locked_at")}
    if todo:
        with _Edit(ws.gpkg) as e:
            for no in todo:
                e.update(TABLE, final[no]["id"], SIGNATURE=now[no])
    return now


def put_back_signatures(ws, held):
    """Undo of an update that made locks follow it (or the update failing part-way): each of those locks takes back
    the signature it had before the update. A lock made again since (another LOCKED_AT) is left alone."""
    todo = {no: h for no, h in (held or {}).items() if h.get("follow")}
    if not todo:
        return
    final = locked(ws)
    with _Edit(ws.gpkg) as e:
        for no, h in todo.items():
            r = final.get(no)
            if r is not None and r["LOCKED_AT"] == h.get("locked_at"):
                e.update(TABLE, r["id"], SIGNATURE=h.get("before", ""))


def followed(ws, sid):
    """The locks that the update saved as Undo step `sid` made follow it ({number: {"before", "locked_at"}}), read
    from its saved copy; {} for any other step."""
    r = next((x for x in S._all(ws.gpkg) if x["id"] == sid), None)
    return (S._data(r).get("lock_signatures") or {}) if r is not None else {}


def changed(ws):
    """Final precincts that are not as they were locked (changed or deleted by hand): [(lock row, feature or None)]."""
    out = []
    final = locked(ws)
    if not final:
        return out
    by_no = {}
    for f in ws.precincts.getFeatures():
        no = _txt(f["PRC_NO"]).upper()
        if no in final:
            by_no.setdefault(no, []).append(f)
    for no, row in sorted(final.items()):
        feats = by_no.get(no, [])
        if not feats:
            out.append((row, None))
        elif not any(signature(f) == row["SIGNATURE"] for f in feats) or len(feats) > 1:
            out.append((row, feats[0]))
    return out


# ------------------------------------------------------------------------------------------ the map
def sync(ws, project=None, value=None):
    """The final precincts' numbers into the project variable the precinct label reads (" (final)" after the number,
    and a thicker outline, on the map only), and the label itself on a workspace styled by an older add-on. Only
    written when it changed (it marks the project as changed)."""
    prj = project or QgsProject.instance()
    value = ",".join(sorted(numbers(ws))) if value is None else value
    scope = QgsExpressionContextUtils.projectScope(prj)
    have = scope.variable(VARIABLE) if scope.hasVariable(VARIABLE) else None
    changed_ = _txt(have) != value
    if changed_:
        QgsExpressionContextUtils.setProjectVariable(prj, VARIABLE, value)
    lyr = ws.layers.get("precincts") if hasattr(ws, "layers") else None
    if lyr is not None:
        from . import styles
        if styles.show_final(lyr) or changed_:
            lyr.triggerRepaint()
    return value


# ------------------------------------------------------------------------------------------ territory stages (1.4.0)
CHECKED = "Territory checked"
REVIEWED = "EO reviewed"               # a territory check, once sent back (returns.make_return)
FINAL = "Final"
# why the EO calls a territory checked (plan, step 3 Review): the words are stored as they are
REASONS = ("matches records", "adjusted", "provisional", "referred to the province")
GROUND = "checked on the ground"       # the reason of Checked on the ground (finetune.mark_checked) and its old remarks
STAGE_POP_FIELDS = ("PRC_NO", "TOT_RV", "SPIN_OFFS", "CP_NO", "VC_NAME")


def shape_fp(f):
    """What a territory check holds to: the precinct's number, its POP values and its shape (9 decimals, as Undo's
    signature reads shapes), hashed. Another shape, number or POP value gives another fingerprint."""
    names = f.fields().names()
    vals = [_txt(f[k]) if k in names else "" for k in STAGE_POP_FIELDS]
    wkt = f.geometry().asWkt(9) if f.hasGeometry() else ""
    return hashlib.sha1(json.dumps([vals, wkt]).encode(), usedforsecurity=False).hexdigest()


def who():
    """The title a stage row records: never a person's name. EO mode: the Election Officer; full mode: the office the
    key file names, else "Provincial office"."""
    from . import eo_mode
    if not eo_mode.is_full():
        return "Election Officer"
    key = eo_mode.installed_key() or {}
    return key.get("office") or "Provincial office"


def stages(ws):
    """{number: {"stage", "reason", "day", "who", "note", "current"}}: each precinct's newest stage. current is False
    when its number, POP values or shape changed since (a check that no longer holds); a precinct no longer on the map
    is left out. A final (locked) precinct: stage Final, current. Unsaved edits count."""
    rows = _load(ws.gpkg)
    feats = {}
    for f in ws.precincts.getFeatures():
        feats.setdefault(_no(f), f)
    out = {}
    for r in sorted(rows[STAGES], key=lambda r: r["id"] or 0):     # in the order written: the newest wins
        no = r["PRC_NO"].upper()
        f = feats.get(no)
        if f is None:
            continue
        out[no] = {"stage": r["STAGE"], "reason": r["REASON"], "day": r["DAY"], "who": r["WHO"], "note": r["NOTE"],
                   "current": shape_fp(f) == r["SHAPE_FP"]}
    for r in rows[TABLE]:
        no = r["PRC_NO"].upper()
        if no in feats:
            out[no] = {"stage": FINAL, "reason": "locked as final", "day": r["LOCKED_AT"][:10], "who": "",
                       "note": r["NOTE"], "current": True}
    return out


def set_stage(ws, prc, stage=CHECKED, reason="", note="", day=None):
    """Record that precinct `prc` (number or feature) reached `stage`, as it is now (unsaved edits count). Territory
    checked needs one of REASONS (or GROUND). Returns the row."""
    row = stage_row(ws, prc, stage, reason, note, day)
    add_stage_rows(ws.gpkg, [row])
    return row


def add_stage_rows(gpkg, rows, **meta):
    """Write stage rows (stage_row) into a map file, each gets its "id", and with them rows of its information table
    (`meta`: Send back's time): all of it, or nothing."""
    from . import workspace as W
    with _Edit(gpkg) as e:
        e.ds.StartTransaction()
        try:
            for row in rows:
                row["id"] = e.add(STAGES, row)
            if meta:
                W.set_meta(e.ds, **meta)
            e.ds.CommitTransaction()
        except Exception:
            e.ds.RollbackTransaction()
            raise


def stage_row(ws, prc, stage=CHECKED, reason="", note="", day=None):
    """set_stage's row, not written yet."""
    no = _no(prc)
    feats = [prc] if isinstance(prc, QgsFeature) else _feats(ws, no)
    if not feats:
        raise ValueError(f"No precinct {no} in this workspace")
    reason = _txt(reason)
    if stage == CHECKED and reason not in REASONS + (GROUND,):
        raise ValueError(f"Choose why {no} is checked: {', '.join(REASONS)}")
    f = feats[0]
    return {"PRC_NO": no, "BRGY_KEY": P.brgy_key(f), "BRGY": _txt(f["BRGY"]), "STAGE": stage, "REASON": reason,
            "DAY": day or f"{datetime.date.today():%Y-%m-%d}", "WHO": who(), "SHAPE_FP": shape_fp(f),
            "NOTE": _txt(note)}


GROUND_DAY = re.compile(r"^Checked on the ground (\d{4}-\d{2}-\d{2})")


def add_stages(ws):
    """The map-file upgrade of 1.4.0 (workspace.upgrade): the precinct_stages table, when the file has none, with what
    the file already says: each lock as Final (day locked) and each "Checked on the ground YYYY-MM-DD" remark as
    Territory checked (reason checked on the ground, that day). The locks and the remarks stay where they are. Returns
    True when the table was made."""
    if not ws.gpkg or not os.path.exists(ws.gpkg) or STAGES in _tables(ws.gpkg):
        return False
    rows = _load(ws.gpkg)
    out = []
    for f in ws.precincts.dataProvider().getFeatures():     # as saved: the fingerprint is of the file
        m = GROUND_DAY.match(_txt(f["REMARKS"])) if "REMARKS" in f.fields().names() else None
        if m and _no(f):
            out.append({"PRC_NO": _no(f), "BRGY_KEY": P.brgy_key(f), "BRGY": _txt(f["BRGY"]), "STAGE": CHECKED,
                        "REASON": GROUND, "DAY": m.group(1), "WHO": "", "SHAPE_FP": shape_fp(f), "NOTE": ""})
    for r in rows[TABLE]:
        out.append({"PRC_NO": r["PRC_NO"].upper(), "BRGY_KEY": r["BRGY_KEY"], "BRGY": r["BRGY"], "STAGE": FINAL,
                    "REASON": "locked as final", "DAY": r["LOCKED_AT"][:10], "WHO": "", "SHAPE_FP": "",
                    "NOTE": r["NOTE"]})
    with _Edit(ws.gpkg) as e:
        for row in out:
            e.add(STAGES, row)
    return True


def _tables(gpkg):
    ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR | gdal.OF_READONLY)
    try:
        return {ds.GetLayer(i).GetName() for i in range(ds.GetLayerCount())} if ds else set()
    finally:
        ds = None
