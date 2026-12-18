"""Send back (1.4.0, phase 3; docs/eo-mode-plan-2026-12-11.md, step 7): the EO's return to the provincial office.

One button makes <Town>_return_<YYYY-MM-DD>.zip in the kit folder, holding:
- the map file (a consistent copy: SQLite's backup, so a file QGIS has open is copied whole);
- the newest barangay atlas (maps/atlas);
- <Town>_changes_since_kit.csv: what changed since the kit was issued, compared with the kit as issued
  (<Town>_Precincts.as_issued.gpkg, snapshots.keep_as_issued), one row per precinct or voting center;
- return.json: the kit ID, the town, when it was sent back, the add-on's version and the files (for phase 4, where
  the provincial office opens the return).
The copy in the ZIP records EO_RETURNED_AT, and every precinct whose Territory checked is still current moves to the
stage "EO reviewed" in it (locks.stage_row). The map file gets both once the ZIP is made, never before.

The atlas the ZIP holds is the newest PDF in maps/atlas. When the add-on makes an atlas it records a fingerprint of the
map (map_fp: every precinct's number, POP values and shape, and the voting centers' points); Send back compares it
with the map as it is, so the EO is told when the atlas is older than the last change.

The office side (1.4.0, phase 4; full mode): the provincial office receives a return ZIP (receive). It is unpacked into
a folder of its own beside the ZIP, with the office's own copy of the kit as issued beside the map file (found by kit
ID in Start all's Kits_index.csv, or as EO_Kit_<Town> in the kits folder), so `changes` shows what the EO changed since
the kit. The office goes through it barangay by barangay (by_barangay) and accepts each one or sends it back with a
reason (decide): every precinct of the barangay gets the stage "Province accepted" (or "EBAD accepted" on EBAD's
computer, whose key file names EBAD) or "Sent back". make_reply writes <Town>_reply_<YYYY-MM-DD>.csv for the EO. A
newer kit of the town in the index lets the office mark the return's precincts "Replaced" (replace_all).
"""
import csv
import datetime
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
import zlib

from qgis.core import QgsGeometry, QgsVectorLayer

from . import locks
from . import precincts as P
from . import snapshots as S

RETURNED_KEY = S.RETURNED_KEY          # the information table's row: when the map was last sent back
ATLAS_KEY = "EO_ATLAS"                 # {"path", "fp", "made"}: the last atlas made, and the map it was made from
REVIEWED = locks.REVIEWED              # the stage of a precinct the EO checked, once sent back
CHECKED_STAGES = (locks.CHECKED, REVIEWED, locks.FINAL)
LAND_M2 = 1.0                          # a boundary moved less than this (rounding) is not a change
VC_M = 1.0                             # nor a voting center moved less than this
CHANGES_HEADERS = ["Precinct", "Barangay", "What changed", "Voters then", "Voters now", "Land moved (m2)",
                   "Territory", "Voting center"]
KIND_WORDS = {"new": "new precinct", "dropped": "dropped from the POP", "voters": "voters",
              "spin": "spin-offs", "cluster": "clustered numbers", "boundary": "boundary moved",
              "description": "territory description", "vc_name": "voting center",
              "vc_placed": "voting center placed", "vc_moved": "voting center moved",
              "vc_gone": "voting center removed"}


def _txt(v):
    return "" if v is None or str(v) == "NULL" else str(v).strip()


def _int(v):
    try:
        return int(_txt(v) or 0)
    except ValueError:
        return 0


def _layer(gpkg, name):
    lyr = QgsVectorLayer(f"{gpkg}|layername={name}", name, "ogr")
    return lyr if lyr.isValid() else None


def _precincts(features):
    """{number: what the comparison needs} of precinct features (the first one of a number)."""
    out = {}
    for f in features:
        no = _txt(f["PRC_NO"]).upper()
        if not no or no in out:
            continue
        names = f.fields().names()

        def val(k, f=f, names=names):
            return _txt(f[k]) if k in names else ""
        out[no] = {"brgy": val("BRGY"), "key": P.brgy_key(f), "rv": _int(f["TOT_RV"]) if "TOT_RV" in names else 0,
                   "spin": val("SPIN_OFFS"), "cp": val("CP_NO"), "coverage": val("COVERAGE"),
                   "vc": val("VC_NAME"), "geom": QgsGeometry(f.geometry()) if f.hasGeometry() else QgsGeometry()}
    return out


def _vcs(features):
    out = {}
    for f in features:
        names = f.fields().names()
        name = _txt(f["VC_NAME"]) if "VC_NAME" in names else ""
        if name and name.upper() not in out and f.hasGeometry():
            out[name.upper()] = {"name": name, "brgy": _txt(f["BRGY"]) if "BRGY" in names else "",
                                 "geom": QgsGeometry(f.geometry())}
    return out


def _m2(ws, g):
    from . import finetune
    return finetune._m2(ws, g) if g is not None and not g.isEmpty() else 0.0


def _moved_m2(ws, old, new):
    """The land that changed side between two shapes of one precinct, in m² (0 when the same shape)."""
    if old.isEmpty() or new.isEmpty():
        return _m2(ws, new if old.isEmpty() else old)
    if old.asWkt(9) == new.asWkt(9):
        return 0.0
    diff = old.symDifference(new)
    return _m2(ws, diff) if diff is not None else 0.0


def _distance_m(ws, a, b):
    from . import finetune
    t = finetune._metric(ws)
    pa, pb = QgsGeometry(a), QgsGeometry(b)
    pa.transform(t)
    pb.transform(t)
    return pa.distance(pb)


def _split(text):
    return sorted(x.strip().upper() for x in _txt(text).replace(";", ",").split(",") if x.strip())


def changes(ws, base=None):
    """What changed since the kit as issued (or since the map file `base`): [{"prc", "brgy", "key", "kinds"
    (KIND_WORDS keys), "rv_then", "rv_now", "m2", "vc", "old", "new" (QgsGeometry or None)}], the precincts by number,
    then the voting centers (prc ""). None when the kit as issued is not there to compare with (a kit made before
    1.4.0 has none). Unsaved edits count."""
    base = base or S.as_issued(ws)
    if not base or not os.path.exists(base):
        return None
    lyr = _layer(base, "precincts")
    old = _precincts(lyr.getFeatures()) if lyr is not None else {}
    new = _precincts(ws.precincts.getFeatures())
    rows = []
    for no in sorted(set(old) | set(new)):
        o, n = old.get(no), new.get(no)
        kinds, m2 = [], 0.0
        if o is None:
            kinds.append("new")
            m2 = _m2(ws, n["geom"])
        elif n is None:
            kinds.append("dropped")
            m2 = _m2(ws, o["geom"])
        else:
            if o["rv"] != n["rv"]:
                kinds.append("voters")
            if _split(o["spin"]) != _split(n["spin"]):
                kinds.append("spin")
            if _split(o["cp"]) != _split(n["cp"]):
                kinds.append("cluster")
            m2 = _moved_m2(ws, o["geom"], n["geom"])
            if m2 >= LAND_M2:
                kinds.append("boundary")
            if o["coverage"] != n["coverage"]:
                kinds.append("description")
            if o["vc"].upper() != n["vc"].upper():
                kinds.append("vc_name")
        if kinds:
            cur = n or o
            rows.append({"prc": no, "brgy": cur["brgy"], "key": cur["key"], "kinds": kinds,
                         "rv_then": o["rv"] if o else None, "rv_now": n["rv"] if n else None, "m2": round(m2),
                         "vc": cur["vc"], "old": o["geom"] if o else None, "new": n["geom"] if n else None})
    vc_old_lyr, vc_new_lyr = _layer(base, "voting_centers"), ws.layers.get("voting_centers")
    vo = _vcs(vc_old_lyr.getFeatures()) if vc_old_lyr is not None else {}
    vn = _vcs(vc_new_lyr.getFeatures()) if vc_new_lyr is not None else {}
    for k in sorted(set(vo) | set(vn)):
        o, n = vo.get(k), vn.get(k)
        dist = 0.0
        if o is None:
            kind = "vc_placed"
        elif n is None:
            kind = "vc_gone"
        else:
            dist = _distance_m(ws, o["geom"], n["geom"])
            if dist < VC_M:
                continue
            kind = "vc_moved"
        cur = n or o
        rows.append({"prc": "", "brgy": cur["brgy"], "key": "", "kinds": [kind], "rv_then": None, "rv_now": None,
                     "m2": round(dist), "vc": cur["name"], "old": o["geom"] if o else None,
                     "new": n["geom"] if n else None})
    return rows


def describe(row):
    """One change in the EO's words: 'voters 120 → 134; boundary moved (2,300 m²)'."""
    words = []
    for k in row["kinds"]:
        if k == "voters":
            words.append(f"voters {row['rv_then']} → {row['rv_now']}")
        elif k in ("boundary", "new", "dropped") and row["m2"]:
            words.append(f"{KIND_WORDS[k]} ({row['m2']:,} m²)")
        elif k == "vc_moved":
            words.append(f"{KIND_WORDS[k]} ({row['m2']:,} m)")
        else:
            words.append(KIND_WORDS[k])
    return "; ".join(words)


def stage_words(st):
    """A precinct's stage as the lists show it: 'Territory checked (adjusted), 2026-12-11'; 'check again: changed
    since 2026-12-11'; 'not checked'."""
    if not st:
        return "not checked"
    if not st["current"]:
        return f"check again: changed since {st['day']}"
    reason = f" ({st['reason']})" if st.get("reason") else ""
    return f"{st['stage']}{reason}, {st['day']}"


def changes_csv(ws, rows, stages=None):
    """The list of changes as CSV text (written with a BOM, so Excel reads the ² and the →). stages: locks.stages,
    when they are not yet on the map file (make_return)."""
    st = locks.stages(ws) if stages is None else stages
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(CHANGES_HEADERS)
    for r in rows or []:
        w.writerow([r["prc"], r["brgy"], describe(r), "" if r["rv_then"] is None else r["rv_then"],
                    "" if r["rv_now"] is None else r["rv_now"], r["m2"] if r["prc"] else "",
                    stage_words(st.get(r["prc"])) if r["prc"] else "", r["vc"]])
    return buf.getvalue()


def map_fp(ws):
    """A fingerprint of the map an atlas prints: every precinct's number, POP values and shape (locks.shape_fp), and
    the voting centers' names and points."""
    h = hashlib.sha1(usedforsecurity=False)
    for fp in sorted(locks.shape_fp(f) for f in ws.precincts.getFeatures()):
        h.update(fp.encode())
    vc = ws.layers.get("voting_centers")
    if vc is not None:
        names = vc.fields().names()
        pts = sorted(f"{_txt(f['VC_NAME']) if 'VC_NAME' in names else ''}|"
                     f"{f.geometry().asWkt(7) if f.hasGeometry() else ''}" for f in vc.getFeatures())
        h.update("\n".join(pts).encode())
    return h.hexdigest()


def note_atlas(ws, path):
    """The atlas just made (atlas.make_atlas's result path): recorded with the map it was made from."""
    from . import workspace as W
    if not path or not ws or not ws.gpkg:
        return
    W.write_meta(ws.gpkg, **{ATLAS_KEY: json.dumps({"path": os.path.relpath(path, ws.folder), "fp": map_fp(ws),
                                                    "made": f"{datetime.datetime.now():%Y-%m-%d %H:%M}"})})


def atlas_folder(ws):
    return os.path.join(ws.folder, "maps", "atlas")


def newest_atlas(ws):
    """{"path", "made" (datetime), "current" (True / False / None when not known)} of the newest atlas PDF in
    maps/atlas (DRAFT ones included), or None when there is none."""
    from . import workspace as W
    folder = atlas_folder(ws)
    pdfs = [os.path.join(folder, n) for n in os.listdir(folder) if n.lower().endswith(".pdf")] \
        if os.path.isdir(folder) else []
    if not pdfs:
        return None
    path = max(pdfs, key=os.path.getmtime)
    try:
        rec = json.loads(W.read_meta(ws.gpkg).get(ATLAS_KEY) or "{}")
    except ValueError:
        rec = {}
    same = bool(rec.get("path")) and \
        os.path.normcase(os.path.abspath(os.path.join(ws.folder, rec["path"]))) == os.path.normcase(path)
    return {"path": path, "made": datetime.datetime.fromtimestamp(os.path.getmtime(path)),
            "current": (rec.get("fp") == map_fp(ws)) if same else None}


def unsaved(ws):
    """The workspace layers with unsaved changes (their names)."""
    out = []
    for lyr in ws.layers.values():
        try:
            if lyr is not None and lyr.isEditable() and lyr.isModified():
                out.append(lyr.name())
        except RuntimeError:                      # a layer removed from the project
            continue
    return out


def checked_numbers(ws, stages=None):
    """The precincts on the map whose territory check still holds (Territory checked, EO reviewed or Final)."""
    st = stages if stages is not None else locks.stages(ws)
    return sorted(no for no, s in st.items() if s["current"] and s["stage"] in CHECKED_STAGES)


def return_name(ws, day=None, folder=None):
    """<folder>/<Town>_return_<YYYY-MM-DD>.zip; a second return of the same day gets _2, _3 ..."""
    from .kit import slug
    day = day or datetime.date.today()
    folder = folder or ws.folder
    stem = f"{slug(ws.citymun)}_return_{day:%Y-%m-%d}"
    path, n = os.path.join(folder, stem + ".zip"), 1
    while os.path.exists(path):
        n += 1
        path = os.path.join(folder, f"{stem}_{n}.zip")
    return path


def make_return(ws, folder=None, day=None, with_atlas=True):
    """Send back: the return ZIP (see the module's text). Refuses while there are unsaved changes. The ZIP is made
    first, from a copy that carries the new stages and the time; the map file gets them only once the ZIP is there, so
    a return that cannot be made (a full disk, a locked file) changes nothing. Returns {"path", "changes" (the rows,
    or None without the kit as issued), "atlas" (newest_atlas, or None), "reviewed" (the numbers moved to EO
    reviewed), "returned_at"}."""
    from .kit import addon_version, slug
    if unsaved(ws):
        raise ValueError("Save the unsaved changes first (Save on the yellow line), then press Send back again")
    rows = changes(ws)
    atl = newest_atlas(ws) if with_atlas else None
    st = locks.stages(ws)
    stages = [locks.stage_row(ws, no, REVIEWED, reason=s["reason"], note=s["note"])
              for no, s in sorted(st.items()) if s["current"] and s["stage"] == locks.CHECKED]
    reviewed = [row["PRC_NO"] for row in stages]
    for row in stages:                           # as they will be once recorded, for the list of changes
        st[row["PRC_NO"]] = dict(st[row["PRC_NO"]], stage=REVIEWED, day=row["DAY"])
    returned_at = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}"
    town = slug(ws.citymun)
    target = return_name(ws, day, folder)
    part = target + ".part"
    tmp = tempfile.mkdtemp(prefix=".return-", dir=os.path.dirname(target))

    def record(gpkg):                            # both, or neither
        locks.add_stage_rows(gpkg, stages, **{RETURNED_KEY: returned_at})
    try:
        copy = S._copy_file(ws.gpkg, os.path.join(tmp, os.path.basename(ws.gpkg)))
        record(copy)
        meta = _meta_of(copy)
        files = [os.path.basename(ws.gpkg)]
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(copy, os.path.basename(ws.gpkg))
            if atl:
                name = "atlas/" + os.path.basename(atl["path"])
                z.write(atl["path"], name)
                files.append(name)
            if rows is not None:
                csv_name = f"{town}_changes_since_kit.csv"
                z.writestr(csv_name, "﻿" + changes_csv(ws, rows, st))
                files.append(csv_name)
            manifest = {"kit_id": meta.get("KIT_ID") or "", "kit_version": meta.get("KIT_VERSION") or "",
                        "town": ws.citymun, "province": (ws.meta or {}).get("PROV", ""),
                        "returned_at": returned_at, "addon_version": addon_version(),
                        "pop_file": meta.get("pop_file") or "", "pop_date": meta.get("pop_date") or "",
                        "changes": None if rows is None else len(rows), "reviewed": reviewed,
                        "atlas": os.path.basename(atl["path"]) if atl else "",
                        "atlas_current": atl["current"] if atl else None, "files": files + ["return.json"]}
            z.writestr("return.json", json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True))
        os.replace(part, target)
        try:
            record(ws.gpkg)
        except Exception:
            os.remove(target)                    # never a ZIP the map file knows nothing of
            raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if os.path.exists(part):
            os.remove(part)
    return {"path": target, "changes": rows, "atlas": atl, "reviewed": reviewed, "returned_at": returned_at}


# ------------------------------------------------------------------------ the office side (1.4.0, phase 4)
PROVINCE = "Province accepted"
EBAD = "EBAD accepted"
SENT_BACK = "Sent back"
REPLACED = "Replaced"
OFFICE_STAGES = (PROVINCE, EBAD, SENT_BACK, REPLACED)
RECEIVED_KEY = S.RECEIVED_KEY          # the received copy's information table: {"zip", "received_at", ...} (JSON)
RETURN_JSON = "return.json"
MAX_JSON = 2_000_000                   # bytes of return.json (a real one: a few thousand)
MAX_UNPACKED = 2_000_000_000           # bytes a return may unpack to (a kit's map file is tens of MB)
INDEX_CSV = "Kits_index.csv"           # Start all's index of all kits (batch.write_index)
REPLY_HEADERS = ["Barangay", "Decision", "Reason", "Day", "By", "Precincts", "What changed"]
DECISION_WORDS = {PROVINCE: "accepted", EBAD: "accepted", SENT_BACK: "sent back", REPLACED: "replaced"}


# every way a damaged (zlib, EOF), locked or odd (a password, another compression) ZIP fails to be read
ZIP_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, OSError, RuntimeError)


class ReturnError(ValueError):
    """A return ZIP that cannot be received, in plain words. Nothing was kept."""


def _meta_of(gpkg):
    """A map file's information table, read through sqlite and closed at once (never through QGIS, whose connection
    pool keeps a file open: Windows then cannot move or delete it)."""
    from . import workspace as W
    try:
        con = sqlite3.connect(W.ro_uri(gpkg), uri=True, timeout=5)
        try:
            return {str(k): _txt(v) for k, v in con.execute(f'SELECT "key", "value" FROM "{W.META_TABLE}"')}   # nosec B608
        finally:
            con.close()
    except sqlite3.Error:
        return {}


def _meta_now(gpkg):
    """_meta_of for a map file the office may have decided on already: None when it cannot be read now ({} would say
    "never received"). A file a power cut left part-way (its journal is beside it) is put right by SQLite first, as
    opening it in QGIS does."""
    from . import workspace as W
    ro = W.ro_uri(gpkg)
    for uri in (ro, ro[:-len("mode=ro")] + "mode=rw"):
        try:
            con = sqlite3.connect(uri, uri=True, timeout=2)
            try:
                return {str(k): _txt(v) for k, v in con.execute(f'SELECT "key", "value" FROM "{W.META_TABLE}"')}   # nosec B608
            finally:
                con.close()
        except sqlite3.Error:
            continue
    return None


def _safe_member(name):
    """A ZIP member that may be unpacked: a plain relative path that stays inside the folder."""
    return bool(name) and not name.startswith("/") and "\\" not in name and ":" not in name \
        and ".." not in name.split("/") and not name.endswith("/")


def _wanted(name, gpkg):
    """Does a return's ZIP member belong to a return: its map file, return.json, the list of changes, the atlas?"""
    parts = name.split("/")
    return _safe_member(name) and (name in (gpkg, RETURN_JSON) or len(parts) == 1 and name.lower().endswith(".csv")
                                   or len(parts) == 2 and parts[0] == "atlas" and name.lower().endswith(".pdf"))


def _clean(manifest):
    """return.json as this add-on writes it, whatever the file says: texts are texts, the rest its own kind or
    None."""
    out = {k: "" if v is None or isinstance(v, (dict, list)) else str(v) for k, v in manifest.items()}
    state, count = manifest.get("atlas_current"), manifest.get("changes")
    out["atlas_current"] = state if isinstance(state, bool) else None
    out["changes"] = count if isinstance(count, int) and not isinstance(count, bool) else None
    for k in ("reviewed", "files"):
        out[k] = [str(v) for v in manifest[k]] if isinstance(manifest.get(k), list) else []
    return out


def read_return(zip_path):
    """A return ZIP's return.json, with "_gpkg": the map file's name in the ZIP. Raises ReturnError."""
    name = os.path.basename(zip_path)
    try:
        with zipfile.ZipFile(zip_path) as z:
            names = z.namelist()
            if RETURN_JSON in names and z.getinfo(RETURN_JSON).file_size > MAX_JSON:
                raise ReturnError(f"The return.json in {name} is far too large to be one. Ask the EO to send it again.")
            raw = z.read(RETURN_JSON) if RETURN_JSON in names else None
    except ZIP_ERRORS as exc:
        raise ReturnError(f"{name} cannot be read as a ZIP file ({exc}). Ask the EO to send it again.") from None
    if raw is None:
        raise ReturnError(f"{name} is not a returned map: it has no return.json. The EO makes a return with Send back "
                          "(step 7 of EO mode).")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        manifest = None
    if not isinstance(manifest, dict):
        raise ReturnError(f"The return.json in {name} cannot be read. Ask the EO to send it again.")
    maps = [n for n in names if _safe_member(n) and "/" not in n and n.lower().endswith(".gpkg")]
    if len(maps) != 1:
        raise ReturnError(f"{name} holds {'no' if not maps else len(maps)} map files: a return holds one. Ask the EO "
                          "to send it again.")
    return dict(_clean(manifest), _gpkg=maps[0])


def read_index(folder):
    """The rows of Kits_index.csv in `folder` ([] when there is none)."""
    path = os.path.join(folder, INDEX_CSV)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))
    except (OSError, csv.Error, UnicodeDecodeError):
        return []


def _kit_candidates(manifest, folders):
    """Where the kit of a return may be (kit folders and kit ZIPs that exist): the index rows with its kit ID first,
    then EO_Kit_<Town> in each folder."""
    from . import kit
    kit_id, town = manifest.get("kit_id") or "", manifest.get("town") or ""
    out = []
    for folder in folders:
        for row in read_index(folder):
            if kit_id and row.get("Kit ID") == kit_id:
                # names beside the index, as batch.write_index writes them: never a path elsewhere
                out += [os.path.join(folder, row[c]) for c in ("Kit folder", "Kit ZIP")
                        if row.get(c) and _safe_member(row[c]) and "/" not in row[c]]
        if town:
            out += [kit.kit_folder(folder, town), kit.kit_folder(folder, town) + ".zip"]
    seen, uniq = set(), []
    for p in out:
        key = os.path.normcase(os.path.abspath(p))
        if key not in seen and os.path.exists(p):
            seen.add(key)
            uniq.append(p)
    return uniq


def _kit_map_to(candidate, part):
    """Copy the map file of a kit (its folder, or its ZIP) to `part`; returns its KIT_ID ("" when there is none, or it
    cannot be read)."""
    if os.path.isdir(candidate):
        try:
            maps = [n for n in os.listdir(candidate) if n.endswith("_Precincts.gpkg")]
            if len(maps) != 1:
                return ""
            S._copy_file(os.path.join(candidate, maps[0]), part)
        except OSError:
            return ""
    else:
        try:
            with zipfile.ZipFile(candidate) as z:
                maps = [n for n in z.namelist() if _safe_member(n) and n.endswith("_Precincts.gpkg")
                        and n.count("/") <= 1]
                if len(maps) != 1:
                    return ""
                with z.open(maps[0]) as src, open(part, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        except ZIP_ERRORS:
            return ""
    return _meta_of(part).get("KIT_ID") or ""


def place_kit(gpkg, manifest, folders):
    """Put the office's own kit as issued beside the received map file (<stem>.as_issued.gpkg), found in `folders`.
    Returns where it came from (or the copy, when it is already there), or "" when no kit of that kit ID is there. A
    kit of another kit ID is never used, nor one changed since it was issued (S.still_as_issued: the kit in its ZIP is
    then tried), nor a copy already there that is either."""
    target = os.path.splitext(gpkg)[0] + S.AS_ISSUED
    want = manifest.get("kit_id") or ""
    if not want:
        return ""
    if S.still_as_issued(target, want):
        return target
    part = target + ".part"
    for cand in _kit_candidates(manifest, folders):
        S.remove_db(part)
        if _kit_map_to(cand, part) == want and S.still_as_issued(part, want):
            os.replace(part, target)
            return cand
    S.remove_db(part)
    return ""


def newer_kit(manifest, folders):
    """{"kit_id", "issued"} of the newest kit of the return's town in the kits index that was issued after the
    return's kit, or None."""
    town, issued = (manifest.get("town") or "").upper(), manifest.get("kit_version") or ""
    best = None
    for folder in folders:
        for row in read_index(folder):
            day = row.get("Issued") or ""
            if (row.get("Town") or "").upper() == town and row.get("Kit ID") != manifest.get("kit_id") \
                    and day > issued and (best is None or day > best["issued"]):
                best = {"kit_id": row.get("Kit ID") or "", "issued": day}
    return best


def receive(zip_path, dest=None, kits=(), now=None):
    """The office receives a return ZIP (full mode). It is unpacked into a folder of its own, <dest>/<the ZIP's name>/
    (dest: beside the ZIP), with the kit as issued beside the map file (place_kit: the office's own copy, from the
    folders `kits`), so changes() shows what the EO changed since the kit. The received map file records RECEIVED_KEY,
    so it is never taken for the kit as issued itself. The same return received again opens its folder as it is: the
    office's decisions stay (a kit not found the first time is looked for again). Another return of the same name gets
    <name>_2. A folder that was there before is never removed, whatever fails. Returns {"folder", "gpkg", "manifest",
    "kit" (where the kit came from, or ""), "again", "newer" (newer_kit), "mode_log" (the days full mode opened the EO's
    file, as returned)}. Raises ReturnError."""
    manifest = read_return(zip_path)
    kits = [k for k in kits if k and os.path.isdir(k)]
    stem = os.path.splitext(os.path.basename(zip_path))[0]
    dest = dest or os.path.dirname(os.path.abspath(zip_path))
    folder, n = os.path.join(dest, stem), 1
    while os.path.exists(folder):
        try:
            with open(os.path.join(folder, RETURN_JSON), encoding="utf-8") as fh:
                was = json.load(fh)
        except (OSError, ValueError):
            was = {}
        gpkg = os.path.join(folder, manifest["_gpkg"])
        if isinstance(was, dict) and was.get("kit_id") == manifest.get("kit_id") \
                and was.get("returned_at") == manifest.get("returned_at") and os.path.isfile(gpkg):
            meta = _meta_now(gpkg)
            if meta is None:                     # never taken for a folder nothing was decided in yet
                raise ReturnError(f"This return is already in {folder}, but the map file there cannot be read at the "
                                  "moment. Close it in other programs, and receive the return again. Nothing was "
                                  "changed.")
            rec = _record(meta)
            if not rec:                          # unpacked before (by hand, or stopped part-way): finished now
                return _take_in(zip_path, folder, manifest, kits, now, made=False)
            return {"folder": folder, "gpkg": gpkg, "manifest": manifest,
                    "kit": place_kit(gpkg, manifest, kits) or rec.get("kit", ""), "again": True,
                    "newer": newer_kit(manifest, kits), "mode_log": rec.get("mode_log", [])}
        n += 1
        folder = os.path.join(dest, f"{stem}_{n}")
    part = folder + ".part"
    shutil.rmtree(part, ignore_errors=True)
    try:
        os.makedirs(part)
        with zipfile.ZipFile(zip_path) as z:
            names = [n for n in z.namelist() if _wanted(n, manifest["_gpkg"])]
            if sum(z.getinfo(n).file_size for n in names) > MAX_UNPACKED:
                raise OSError("it would unpack to more than a return can hold")
            for name in names:
                target = os.path.join(part, *name.split("/"))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with z.open(name) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        os.replace(part, folder)
    except ZIP_ERRORS as exc:
        shutil.rmtree(part, ignore_errors=True)
        raise ReturnError(f"{os.path.basename(zip_path)} could not be unpacked in {dest}: "
                          f"{getattr(exc, 'strerror', None) or exc}. Nothing was kept.") from None
    return _take_in(zip_path, folder, manifest, kits, now)


def _take_in(zip_path, folder, manifest, kits, now=None, made=True):
    """receive's second half, on the unpacked folder: check the map file, put the office's kit beside it, and record
    that it was received. All of it, or ReturnError and no folder (made: this call unpacked it; a folder that was
    there before stays as it is)."""
    from . import workspace as W

    def undone():
        if made:
            shutil.rmtree(folder, ignore_errors=True)
            return "Nothing was kept."
        return f"The folder {folder} was there before, and was left as it is."
    gpkg = os.path.join(folder, manifest["_gpkg"])
    meta = _meta_of(gpkg)
    problem = ""
    if not meta:
        problem = f"The map file in {os.path.basename(zip_path)} cannot be read."
    elif (meta.get("KIT_ID") or "") != (manifest.get("kit_id") or ""):
        problem = (f"The map file in {os.path.basename(zip_path)} is of kit {meta.get('KIT_ID') or '(none)'}, but its "
                   f"return.json names kit {manifest.get('kit_id') or '(none)'}.")
    if problem:
        raise ReturnError(f"{problem} Ask the EO to send it again. {undone()}")
    mode_log = [ln for ln in (meta.get("mode_log") or "").splitlines() if ln.strip()]
    now = now or datetime.datetime.now()
    try:
        kit_path = place_kit(gpkg, manifest, kits)
        W.write_meta(gpkg, **{RECEIVED_KEY: json.dumps(
            {"zip": os.path.basename(zip_path), "received_at": f"{now:%Y-%m-%d %H:%M:%S}",
             "returned_at": manifest.get("returned_at") or "", "kit": kit_path, "mode_log": mode_log},
            ensure_ascii=False, sort_keys=True)})
    except (ValueError, OSError, RuntimeError) as exc:     # never a folder that looks received and is not
        raise ReturnError(f"{os.path.basename(zip_path)} could not be received in {folder}: "
                          f"{getattr(exc, 'strerror', None) or exc}. {undone()}") from None
    return {"folder": folder, "gpkg": gpkg, "manifest": manifest, "kit": kit_path, "again": False,
            "newer": newer_kit(manifest, kits), "mode_log": mode_log}


def _received(gpkg):
    return _record(_meta_of(gpkg))


def _record(meta):
    """RECEIVED_KEY's record in an information table ({} when there is none)."""
    try:
        rec = json.loads(meta.get(RECEIVED_KEY) or "{}")
    except ValueError:
        rec = {}
    return rec if isinstance(rec, dict) else {}


def received(ws):
    """The record of a received return ({"zip", "received_at", "returned_at", "kit", "mode_log"}), or {} when the
    open map file is not one the office received."""
    return _received(ws.gpkg) if ws is not None and ws.gpkg else {}


def office_stage():
    """The stage Accept records on this computer: EBAD accepted when the key file names EBAD, else Province
    accepted."""
    from . import eo_mode
    key = eo_mode.installed_key() or {}
    return EBAD if "EBAD" in (key.get("office") or "").upper() else PROVINCE


def _stage_rows(ws):
    """({number: its newest office decision (Province accepted, EBAD accepted, Sent back, Replaced)}, {number: its
    newest stage of another kind (the EO's: Territory checked, EO reviewed; a final lock)}), each with "current" (the
    precinct is as it was then). Read from the stages table itself, so a final precinct shows the office's decision
    too, and the EO's check still shows after the office decided. A later stage of another kind ends a decision."""
    feats = {}
    for f in ws.precincts.getFeatures():
        feats.setdefault(_txt(f["PRC_NO"]).upper(), f)
    tables = locks._load(ws.gpkg)
    office, eo = {}, {}
    for r in sorted(tables[locks.STAGES], key=lambda r: r["id"] or 0):
        no = r["PRC_NO"].upper()
        if no not in feats:
            continue
        row = {"stage": r["STAGE"], "reason": r["REASON"], "day": r["DAY"], "who": r["WHO"], "note": r["NOTE"],
               "current": locks.shape_fp(feats[no]) == r["SHAPE_FP"]}
        if r["STAGE"] in OFFICE_STAGES:
            office[no] = row
        else:
            eo[no] = row
            office.pop(no, None)
    for r in tables[locks.TABLE]:
        no = r["PRC_NO"].upper()
        if no in feats:
            eo[no] = {"stage": locks.FINAL, "reason": "locked as final", "day": r["LOCKED_AT"][:10], "who": "",
                      "note": r["NOTE"], "current": True}
    return office, eo


def by_barangay(ws, rows=None):
    """The return barangay by barangay, for the office: [{"key", "brgy", "changes" (rows of changes(); [] without the
    kit as issued), "precincts" (numbers), "stages" (locks.stages of them), "eo_checked" (their numbers whose check
    holds: Territory checked, EO reviewed or Final), "decision" ("accepted", "sent back", "replaced", or "" when not
    decided), "stage", "reason", "day", "who"}], by barangay name. Every barangay with a precinct or a change is
    listed. A decision holds while every precinct of the barangay is as it was when the office decided."""
    if rows is None:
        rows = changes(ws) or []
    st = locks.stages(ws)
    office, eo = _stage_rows(ws)
    names, out = {}, {}
    for b in ws.barangays.getFeatures():
        names[P.brgy_key(b)] = _txt(b["BRGY"]) if "BRGY" in b.fields().names() else P.brgy_key(b)

    def entry(key, brgy):
        if key not in out:
            out[key] = {"key": key, "brgy": names.get(key) or brgy or key, "changes": [], "precincts": [],
                        "stages": {}, "eo_checked": [], "decision": "", "stage": "", "reason": "", "day": "",
                        "who": ""}
        return out[key]
    for f in ws.precincts.getFeatures():
        no = _txt(f["PRC_NO"]).upper()
        e = entry(P.brgy_key(f), _txt(f["BRGY"]))
        if no and no not in e["precincts"]:
            e["precincts"].append(no)
    by_name = {v.upper(): k for k, v in names.items()}
    for r in rows:
        key = r["key"] or by_name.get((r["brgy"] or "").upper(), r["brgy"] or "")
        entry(key, r["brgy"])["changes"].append(r)
    for e in out.values():
        e["precincts"].sort()
        e["stages"] = {no: st[no] for no in e["precincts"] if no in st}
        e["eo_checked"] = [no for no in e["precincts"] if no in eo and eo[no]["current"]
                           and eo[no]["stage"] in CHECKED_STAGES]
        dec = [office.get(no) for no in e["precincts"]]
        if not e["precincts"] or not all(d is not None and d["current"] for d in dec):
            continue
        kinds = {d["stage"] for d in dec}
        pick = next((d for d in dec if d["stage"] == SENT_BACK), None)
        if pick is None and (kinds == {REPLACED} or kinds <= {PROVINCE, EBAD}):
            pick = dec[-1]
        if pick is not None:
            e.update(decision=DECISION_WORDS[pick["stage"]], stage=pick["stage"], reason=pick["reason"],
                     day=pick["day"], who=pick["who"])
    return sorted(out.values(), key=lambda e: (e["brgy"].upper(), e["key"]))


def _numbers_of(ws, key=None):
    return sorted({_txt(f["PRC_NO"]).upper() for f in ws.precincts.getFeatures()
                   if _txt(f["PRC_NO"]) and (key is None or P.brgy_key(f) == key)})


def decide(ws, key, stage, reason="", note=""):
    """The office's decision on one barangay: every precinct of it gets `stage` (office_stage() to accept; SENT_BACK
    with the office's reason, which the EO reads in the reply; REPLACED). Full mode only. Returns the numbers."""
    from . import eo_mode
    if not eo_mode.is_full():
        raise ValueError("Only the provincial office accepts or sends back a returned map (full mode).")
    if stage not in OFFICE_STAGES:
        raise ValueError(f"Not an office decision: {stage}")
    reason = " ".join(_txt(reason).split())
    if stage == SENT_BACK and not reason:
        raise ValueError("Say why the barangay is sent back: the EO reads it in the reply.")
    numbers = _numbers_of(ws, key)
    if not numbers:
        raise ValueError("That barangay has no precincts on this map.")
    for no in numbers:
        locks.set_stage(ws, no, stage, reason=reason, note=note)
    return numbers


def replace_all(ws, kit_id):
    """Every precinct of the received map: Replaced, by the newer kit `kit_id`. Full mode only. Returns the numbers."""
    from . import eo_mode
    if not eo_mode.is_full():
        raise ValueError("Only the provincial office marks a returned map replaced (full mode).")
    numbers = _numbers_of(ws)
    for no in numbers:
        locks.set_stage(ws, no, REPLACED, reason=f"replaced by kit {kit_id}")
    return numbers


def reply_name(ws, day=None, folder=None):
    """<folder>/<Town>_reply_<YYYY-MM-DD>.csv; a second reply of the same day gets _2, _3 ..."""
    from .kit import slug
    day = day or datetime.date.today()
    folder = folder or ws.folder
    stem = f"{slug(ws.citymun)}_reply_{day:%Y-%m-%d}"
    path, n = os.path.join(folder, stem + ".csv"), 1
    while os.path.exists(path):
        n += 1
        path = os.path.join(folder, f"{stem}_{n}.csv")
    return path


def make_reply(ws, folder=None, day=None):
    """The office's reply to the EO: <Town>_reply_<YYYY-MM-DD>.csv (with a BOM, for Excel), one row per barangay: the
    decision ("not decided yet" when none), the reason, the day, which office, its precincts and what changed.
    Returns {"path", "accepted", "sent_back", "replaced", "open"} (numbers of barangays)."""
    rows = by_barangay(ws)
    path = reply_name(ws, day, folder)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(REPLY_HEADERS)
    counts = {"accepted": 0, "sent back": 0, "replaced": 0, "": 0}
    for e in rows:
        counts[e["decision"]] += 1
        w.writerow([e["brgy"], e["stage"] or "not decided yet", e["reason"], e["day"], e["who"],
                    ", ".join(e["precincts"]),
                    "; ".join(f"{r['prc'] or r['vc']}: {describe(r)}" for r in e["changes"])])
    with open(path + ".part", "w", encoding="utf-8-sig", newline="") as fh:
        fh.write(buf.getvalue())
    os.replace(path + ".part", path)
    return {"path": path, "accepted": counts["accepted"], "sent_back": counts["sent back"],
            "replaced": counts["replaced"], "open": counts[""]}
