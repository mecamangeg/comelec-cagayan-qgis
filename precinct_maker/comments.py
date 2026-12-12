"""Comments for the AI, attached to what the Election Officer clicked (smart pick), with an approval step.

The EO clicks (or right-clicks) a spot; pick() finds the element there - voting center, sitio/purok, a corner where
precincts meet, the boundary between two precincts, the barangay boundary, a road, a precinct, a barangay - and the
comment stores it (KIND, TARGET, CONTEXT with its geometry), so the AI knows exactly what "here" means.
Status: open -> (AI) proposed, with PLAN -> (EO) approved / rejected / not_an_issue -> (AI) done.  Reversible edits
may go straight from open to done; merges, renumbering and boundary changes of barangays are proposed first. The EO's
answers in Review (plan #5): Approve, Approve with changes (their own command runs instead: recorded as done plus a
thread entry), Reject (an optional reason the AI reads), Not an issue (closed, nothing changed).

Stored in the workspace GeoPackage as the point layer `ai_comments` (travels with the file).
  pick(ws, point, tol) -> {kind, label, targets, wkt, geom}      add(ws, point, text, element=None) -> id
  open_comments(ws) (open + approved: for the AI)   proposals(ws)   all_comments(ws)
  propose(ws, id, plan, command=None, proposal=None)   approve(ws, id)
  resolve(ws, id, reply, status="done"|"rejected"|"not_an_issue", who=None, thread=None)   show(ws)
  reject(ws, id, reason="")   not_an_issue(ws, id)   with_changes(ws, id, command, proposed="")   (the EO's answers)
  rows (all_comments ...) carry area_wkt / point_wkt / vc_fid of an area or point proposal ("" / None when absent)
  mark_working(ws, id)   working(ws)   reset_working(ws, id=None, keep=())   (the AI companion's job: AI WORKING pin)
  pin_at(ws, point, tol) -> the row of the pin there (right-click)   restyle_shown(ws) (pins of an older add-on)
A proposal with a quick command (quick.py) is carried out the moment the EO approves it: no second trip to the AI.

The reply thread (plan #5): every reply, from the EO or the AI, kept in order in the table `ai_comment_replies`
(COMMENT_ID, AT, WHO = EO | AI, TEXT), made on the first reply (a workspace of 1.2.0-beta4 or older gets it then).
propose, approve, resolve (done, rejected, not an issue) and Undo (put_back) add their entry themselves; REPLY on the
comment keeps the latest text, as before.
  reply(ws, id, who, text) -> entry id     thread(ws, id) -> [{id, at, who, text}] oldest first
  threads(ws, ids=None) -> {comment id: [...]}     drop_reply(ws, entry id)
  with author("AI"): ...   entries written inside are the AI's (companion.py); outside, the EO's
"""
import base64
import contextlib
import datetime
import json
import os
import traceback

from osgeo import gdal, ogr
from qgis.core import (Qgis, QgsCategorizedSymbolRenderer, QgsCoordinateTransform, QgsFeature, QgsFields,
                       QgsGeometry, QgsMarkerSymbol, QgsMessageLog, QgsPalLayerSettings, QgsPointXY, QgsProject,
                       QgsRendererCategory, QgsSvgMarkerSymbolLayer, QgsVectorFileWriter, QgsVectorLayer,
                       QgsVectorLayerSimpleLabeling, QgsWkbTypes)

from .compat import log_text, string_field

TABLE = "ai_comments"
TITLE = "AI comments"
FIELDS = [("CREATED", 20), ("BRGY", 50), ("PRC_NO", 10), ("TEXT", 254), ("STATUS", 10), ("REPLY", 254),
          ("DONE_AT", 20), ("KIND", 30), ("TARGET", 254), ("CONTEXT", 0), ("PLAN", 0), ("COMMAND", 254)]
# BASIS: what the precincts a proposal changes looked like when it was made (quick.basis, plan #3); Approve compares it
# and sends an out-of-date proposal back to the AI. Added to an older workspace's comments on first use (layer()).
FIELDS.append(("BASIS", 0))
# Each status has its own colour AND shape, and its word starts the pin's label (plan U8): colour alone fails
# colour-blind users. The colours were checked for deuteranopia and protanopia (docs/usability/pin-colours.md).
#   (status, colour, shape, size in mm, white mark on it, word on the pin, legend)
STATUS_STYLE = (
    ("open", "#c62828", "circle", 4.4, "!", "OPEN", "Open: waiting for the AI"),
    # set by the add-on while the AI companion (Hermes) works on the comment (docs/hermes-companion-plan.md 6.4)
    ("working", "#6a1b9a", "hexagon", 4.8, "hourglass", "AI WORKING", "The AI is working on it"),
    ("proposed", "#ffb000", "diamond", 5.2, None, "PROPOSAL", "AI proposal: waiting for you"),
    ("approved", "#1565c0", "square", 3.8, None, "APPROVED", "Approved: the AI will apply it"),
    ("done", "#00897b", "circle", 4.4, "tick", "DONE", "Done"),
    ("rejected", "#cfcfcf", "circle", 2.4, None, "CLOSED", "Closed: rejected (the reason is in its replies)"),
    # the EO's "Not an issue" in Review (plan #5): grey like a closed pin, but a small square, so it differs in shape too
    ("not_an_issue", "#9e9e9e", "square", 2.6, None, "NOT AN ISSUE", "Not an issue: closed, nothing changed"),
)
STATUS_WORDS = {s[0]: s[5] for s in STATUS_STYLE}
CLOSED = ("rejected", "not_an_issue")   # closed with no change: small grey pins
STYLE_KEY, STYLE_VERSION = "precinct_maker/pin_style", "4"   # pins styled by an older add-on are restyled on open
# the white marks, as SVG (no font needed): "!" on an open comment, a tick on a done one
_MARKS = {
    "!": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20"><rect x="8.4" y="3.2" width="3.2" height="8.8" '
         'rx="1.4" fill="#ffffff"/><circle cx="10" cy="15.4" r="1.9" fill="#ffffff"/></svg>',
    "tick": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20"><path d="M4.6 10.4 L8.4 14.2 L15.4 5.8" '
            'fill="none" stroke="#ffffff" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    "hourglass": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20"><path d="M5.5 3.5 H14.5 L10 10 L14.5 '
                 '16.5 H5.5 L10 10 Z" fill="#ffffff"/></svg>',
}
LABEL = ("CASE " + " ".join(f"WHEN \"STATUS\" = '{s[0]}' THEN '{s[5]}'" for s in STATUS_STYLE)
         + " ELSE upper(\"STATUS\") END || ': ' || left(\"TEXT\", 40) || if(length(\"TEXT\") > 40, '...', '')")


REPLIES = "ai_comment_replies"                      # the reply thread (plan #5), one row per reply
REPLY_FIELDS = ("COMMENT_ID", "AT", "WHO", "TEXT")
WHO = ("EO", "AI")
THREAD_MAX = 2000                                  # characters kept per reply (REPLY on the comment keeps 254)
WITH_CHANGES = "Approved with changes"             # the EO's entry when their own command ran instead of the AI's
# the first word of the entry resolve() writes, by the status it closes with
CLOSING_WORDS = {"done": "Done", "rejected": "Rejected", "not_an_issue": "Not an issue"}
_AUTHOR = []                                       # who writes the thread now: author("AI") in companion.py


def _now():
    return f"{datetime.datetime.now():%Y-%m-%d %H:%M}"


def _stamp():
    return f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}"


def _txt(v):
    return "" if v is None or str(v) == "NULL" else str(v).strip()


def layer(ws):
    """The comments layer of this workspace, created on first use and upgraded with any missing field."""
    lyr = QgsVectorLayer(f"{ws.gpkg}|layername={TABLE}", TITLE, "ogr")
    if not lyr.isValid():
        fs = QgsFields()
        for name, length in FIELDS:
            fs.append(string_field(name, length))
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.layerName = TABLE
        opts.actionOnExistingFile = QgsVectorFileWriter.CreateOrOverwriteLayer
        w = QgsVectorFileWriter.create(ws.gpkg, fs, QgsWkbTypes.Type.Point, ws.crs,
                                       QgsProject.instance().transformContext(), opts)
        del w
        lyr = QgsVectorLayer(f"{ws.gpkg}|layername={TABLE}", TITLE, "ogr")
        if not lyr.isValid():
            raise RuntimeError("Could not create the comments layer in the workspace")
    missing = [string_field(n, ln) for n, ln in FIELDS if lyr.fields().indexOf(n) < 0]
    if missing:
        lyr.dataProvider().addAttributes(missing)
        lyr.updateFields()
    return lyr


# ------------------------------------------------------------------------------------------ smart pick
def _m(ws, g):
    g = QgsGeometry(g)
    g.transform(QgsCoordinateTransform(ws.crs, ws.measure_crs, QgsProject.instance()))
    return g


def _ring(g):
    return g.convertToType(QgsWkbTypes.GeometryType.LineGeometry, True)


def pick(ws, point, tol):
    """What the EO clicked: the nearest element within `tol` (layer units), in order of precision."""
    p = QgsGeometry(point) if isinstance(point, QgsGeometry) else QgsGeometry.fromPointXY(QgsPointXY(point))
    box = p.buffer(tol, 4).boundingBox()

    def near(lyr, dist):
        if lyr is None:
            return []
        out = [(dist(f.geometry()), f) for f in lyr.getFeatures(box)]
        return sorted([(d, f) for d, f in out if d <= tol], key=lambda x: x[0])

    def el(kind, label, targets, geom):
        return {"kind": kind, "label": label, "targets": targets, "geom": geom, "wkt": geom.asWkt(7)}
    vc = near(ws.voting_centers, lambda g: g.distance(p))
    if vc:
        f = vc[0][1]
        return el("voting_center", f"Voting center: {_txt(f['VC_NAME'])}", [_txt(f["VC_NAME"])], f.geometry())
    pl = near(ws.layers.get("places"), lambda g: g.distance(p))
    if pl:
        f = pl[0][1]
        return el("place", f"Sitio/purok: {_txt(f['NAME'])}", [_txt(f["NAME"])], f.geometry())
    edges = near(ws.precincts, lambda g: _ring(g).distance(p))
    nos = [_txt(f["PRC_NO"]) for _d, f in edges]
    if len(edges) >= 3:
        return el("junction", f"Corner where {', '.join(nos)} meet", nos, p)
    if len(edges) == 2:
        # the line both share: drawn territories often overlap by a hair (touches() is then false) and the rings'
        # intersection is often lines plus points: keep its line parts
        cut = _ring(edges[0][1].geometry()).intersection(_ring(edges[1][1].geometry()))
        lines = [g for g in cut.asGeometryCollection()
                 if g.type() == QgsWkbTypes.GeometryType.LineGeometry and g.length() > 0]
        shared = QgsGeometry.collectGeometry(lines) if lines else QgsGeometry()
        if not shared.isEmpty():
            rd = near(ws.layers.get("roads"), lambda g: g.distance(p))
            follows = next((_txt(f["NAME"]) for _d, f in rd if _txt(f["NAME"])), "")
            a, b = sorted(nos)
            from . import precincts   # the same metres as the right-click menu's "shares ... m" (no import cycle)
            metres = precincts.shared_length(ws, edges[0][1], edges[1][1])
            return el("shared_boundary", f"Boundary between {a} and {b} ({metres:.0f} m"
                      + (f", along {follows})" if follows else ")"), sorted(nos), shared)
    brg = near(ws.barangays, lambda g: _ring(g).distance(p))
    if brg and edges:
        f = edges[0][1]
        others = [_txt(b["BRGY"]) for _d, b in brg if _txt(b["BRGY"]) != _txt(f["BRGY"])]
        return el("barangay_boundary", f"Barangay boundary of {_txt(f['BRGY'])} at {nos[0]}"
                  + (f" (with {others[0]})" if others else ""), [nos[0]] + others[:1], _ring(f.geometry()))
    rd = near(ws.layers.get("roads"), lambda g: g.distance(p))
    if rd:
        f = rd[0][1]
        name = _txt(f["NAME"]) or "unnamed road"
        return el("road", f"Road: {name}", [name], f.geometry())
    inside = next((f for f in ws.precincts.getFeatures(box) if f.geometry().contains(p)), None)
    if inside is not None:
        return el("precinct", f"Precinct {_txt(inside['PRC_NO'])} ({_txt(inside['BRGY'])})",
                  [_txt(inside["PRC_NO"])], inside.geometry())
    b = next((f for f in ws.barangays.getFeatures(box) if f.geometry().contains(p)), None)
    if b is not None:
        return el("barangay", f"Barangay {_txt(b['BRGY'])} (no precinct here)", [_txt(b["BRGY"])], b.geometry())
    return el("place_on_map", "This spot on the map", [], p)


# ------------------------------------------------------------------------------------------ store
def _where(ws, point):
    prc = next((f for f in ws.precincts.getFeatures(point.boundingBox()) if f.geometry().contains(point)), None)
    brg = next((f for f in ws.barangays.getFeatures(point.boundingBox()) if f.geometry().contains(point)), None)
    return (_txt(brg["BRGY"]) if brg is not None else "", _txt(prc["PRC_NO"]) if prc is not None else "")


def add(ws, point, text, element=None):
    lyr = layer(ws)
    point = QgsGeometry(point) if isinstance(point, QgsGeometry) else QgsGeometry.fromPointXY(QgsPointXY(point))
    brgy, prc = _where(ws, point)
    f = QgsFeature(lyr.fields())
    f.setGeometry(point)
    vals = {"CREATED": _now(), "BRGY": brgy, "PRC_NO": prc, "TEXT": text.strip()[:254], "STATUS": "open"}
    if element:
        vals.update(KIND=element["kind"], TARGET="|".join(element["targets"])[:254],
                    CONTEXT=json.dumps({k: element[k] for k in ("kind", "label", "targets", "wkt")}))
    for k, v in vals.items():
        f[k] = v
    ok, out = lyr.dataProvider().addFeatures([f])
    if not ok:
        raise RuntimeError("Could not save the comment")
    _refresh_shown()
    return out[0].id()


def _rows(ws, statuses=None):
    rows = []
    for f in layer(ws).getFeatures():
        st = _txt(f["STATUS"])
        if statuses and st not in statuses:
            continue
        p = f.geometry().centroid().asPoint() if f.hasGeometry() else None   # a row added without a point
        try:
            ctx = json.loads(f["CONTEXT"]) if _txt(f["CONTEXT"]) else {}
        except ValueError:   # edited by hand: keep the comment, drop the element
            ctx = {}
        ctx = ctx if isinstance(ctx, dict) else {}
        prop = ctx.get("proposal") if isinstance(ctx.get("proposal"), dict) else {}
        rows.append({"id": f.id(), "created": f["CREATED"], "brgy": f["BRGY"], "prc": f["PRC_NO"], "text": f["TEXT"],
                     "status": st, "reply": f["REPLY"], "kind": _txt(f["KIND"]), "targets": ctx.get("targets", []),
                     "label": ctx.get("label", ""), "wkt": ctx.get("wkt", ""), "plan": _txt(f["PLAN"]),
                     "command": _txt(f["COMMAND"]) if f.fields().indexOf("COMMAND") >= 0 else "",
                     "basis": _txt(f["BASIS"]) if f.fields().indexOf("BASIS") >= 0 else "",
                     "lon": p.x() if p else None, "lat": p.y() if p else None,
                     # an AI proposal with an area (land to give) or a point (a voting center's new place): the panel
                     # draws it; Approve carries it out (quick.approve)
                     "area_wkt": _txt(prop.get("area_wkt")) if prop.get("type") == "area" else "",
                     "point_wkt": _txt(prop.get("point_wkt")) if prop.get("type") == "point" else "",
                     "vc_fid": _fid(prop.get("vc_fid")) if prop.get("type") == "point" else None,
                     "proposal": prop})
    return rows


def _fid(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def open_comments(ws):
    """What the AI should act on: new comments, and proposals the EO has approved."""
    return _rows(ws, {"open", "approved"})


def proposals(ws):
    return _rows(ws, {"proposed"})


def all_comments(ws):
    return _rows(ws)


def _set(ws, cid, **vals):
    """Change a comment's fields on disk; returns its STATUS as it was."""
    lyr = layer(ws)
    f = lyr.getFeature(cid)
    if not f.isValid():
        raise ValueError(f"No comment {cid} in this workspace")
    was = _txt(f["STATUS"])
    # STATUS was made 10 characters wide; "not_an_issue" has 12. SQLite keeps the whole word and GDAL only warns
    # ("Value of field 'STATUS' has 12 characters ..."): that known warning is kept out of the log
    long_ = any(isinstance(v, str) and 0 < lyr.fields().field(k).length() < len(v) for k, v in vals.items())
    if long_:
        gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        lyr.dataProvider().changeAttributeValues({cid: {lyr.fields().indexOf(k): v for k, v in vals.items()}})
    finally:
        if long_:
            gdal.PopErrorHandler()
    _refresh_shown()
    return was


def propose(ws, cid, plan, command=None, proposal=None, basis=None):
    """The AI's plan for an edit that needs the EO's approval (merge, renumber, barangay boundary ...). With a quick
    `command` (quick.py, e.g. "merge 0214A 0215A into 0215A"), Approve in the panel carries it out at once.
    `proposal`: what an area or point proposal carries (companion.propose_area / propose_point), kept in CONTEXT:
    {"type": "area", "area_wkt", "to", "why"} or {"type": "point", "point_wkt", "vc_fid", "why"}. A new proposal
    replaces an earlier one (none: the earlier area or point is dropped); the thread keeps every one (the AI's entry
    "Proposal: <plan> Command: <command>").
    `basis`: quick.basis() - the precincts it changes as they are now, for Approve's out-of-date check (none: not
    checked, as for a proposal in words)."""
    f = layer(ws).getFeature(cid)
    if not f.isValid():
        raise ValueError(f"No comment {cid} in this workspace")
    ctx = _ctx(f)
    vals = {}
    if proposal or "proposal" in ctx:
        if proposal:
            ctx["proposal"] = dict(proposal)
        else:
            ctx.pop("proposal")
        vals["CONTEXT"] = json.dumps(ctx) if ctx else None
    _set(ws, cid, STATUS="proposed", PLAN=plan, COMMAND=command or None,
         REPLY="Proposal: see the plan; approve or reject it", BASIS=basis or None, **vals)
    _append(ws, cid, "AI", f"Proposal: {_txt(plan)}" + (f" Command: {command}" if command else ""), quiet=True)


def approve(ws, cid):
    """The EO approves a proposal the AI then applies (one in words, or one that no longer fits the map)."""
    _set(ws, cid, STATUS="approved", REPLY=f"Approved by the EO {_now()}")
    _append(ws, cid, "EO", "Approved: the AI will apply it.", quiet=True)


def resolve(ws, cid, reply, status="done", who=None, thread=None, detail=None):
    """Close a comment: done (what was done, or the AI's answer), rejected (the reason) or not_an_issue. Its thread
    gets an entry: `thread`, or the status's word and `detail` (the longer account; default: the reply) ("Rejected:
    ..."; a proposal carried out when the EO approved it: "Approved and done: ..."). A reply that already starts
    "Done: " (quick.done_reply) is not given the word twice. `who`: EO or AI; by default the AI inside author("AI")
    (its companion calls), else the EO."""
    prev = _set(ws, cid, STATUS=status, REPLY=(reply or "")[:254], DONE_AT=_now())
    if thread is None:
        word = CLOSING_WORDS.get(status, STATUS_WORDS.get(status, status).capitalize())
        if status == "done" and prev == "proposed":
            last = (thread_of(ws, cid) or [{}])[-1]
            if not (last.get("who") == "EO" and str(last.get("text", "")).startswith(WITH_CHANGES)):
                word = "Approved and done"   # quick.approve: the AI's command, carried out at the EO's approval
        body = _txt(detail) or _txt(reply)
        if body.startswith("Done: "):
            body = body[len("Done: "):]
        thread = f"{word}: {body}" if body else f"{word}."
    _append(ws, cid, who or _who(), thread, quiet=True)


def reject(ws, cid, reason=""):
    """The EO rejects a proposal (Review's Reject..., a pin's Reject...), with an optional reason: the AI reads it
    and does not propose the same again (a reason is an instruction). Nothing changes on the map."""
    reason = _txt(reason)
    resolve(ws, cid, "Rejected by the EO" + (f": {reason}" if reason else ""), "rejected", who="EO",
            thread=f"Rejected: {reason}" if reason else "Rejected (no reason given).")


def not_an_issue(ws, cid):
    """The EO closes a proposal as not an issue (Review): no change, and nothing for the AI to apply."""
    resolve(ws, cid, "Not an issue (closed by the EO); nothing was changed", "not_an_issue", who="EO",
            thread="Not an issue: closed with no change.")


def with_changes(ws, cid, command, proposed=""):
    """The EO approves a proposal with changes: their own `command` instead of the AI's `proposed` one. Written to
    the thread before the command runs (quick.run then closes the comment as done: approved_with_changes is recorded
    as done plus this entry). Returns the entry's id: drop_reply() takes it back when the command could not be done."""
    if not layer(ws).getFeature(cid).isValid():
        raise ValueError(f"No comment {cid} in this workspace")
    proposed = _txt(proposed)
    return _append(ws, cid, "EO", f"{WITH_CHANGES}: {_txt(command)}"
                   + (f" (the AI proposed: {proposed})" if proposed and proposed != _txt(command) else "") + ".")


# ------------------------------------------------------------------------------------------ the reply thread
@contextlib.contextmanager
def author(who):
    """Entries written inside are by `who` ("AI": companion.py wraps each of its calls in it)."""
    _AUTHOR.append(who)
    try:
        yield
    finally:
        _AUTHOR.pop()


def _who():
    return _AUTHOR[-1] if _AUTHOR else "EO"


def _replies(gpkg, write=False):
    """(dataset, layer) of the reply table; layer None when reading a workspace that has none yet. Writing makes
    the table, or adds a field an older one lacks."""
    if write:
        ds = ogr.Open(gpkg, 1)
        lyr = ds.GetLayerByName(REPLIES)
        if lyr is None:
            lyr = ds.CreateLayer(REPLIES, None, ogr.wkbNone, options=["FID=fid"])
        defn = lyr.GetLayerDefn()
        have = {defn.GetFieldDefn(i).GetName().upper() for i in range(defn.GetFieldCount())}
        for name in REPLY_FIELDS:
            if name not in have:
                lyr.CreateField(ogr.FieldDefn(name, ogr.OFTInteger if name == "COMMENT_ID" else ogr.OFTString))
        return ds, lyr
    ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR | gdal.OF_READONLY)
    return ds, (ds.GetLayerByName(REPLIES) if ds else None)


def _get(f, name):
    i = f.GetFieldIndex(name)
    return f.GetField(i) if i >= 0 else None


def _append(ws, cid, who, text, quiet=False):
    """Add one entry to the thread; returns its id. quiet: an entry the add-on writes by itself (after a change that
    is already saved): a failure is logged, never raised over that change."""
    text = _txt(text)[:THREAD_MAX]
    if not text:
        return None
    try:
        ds, lyr = _replies(ws.gpkg, write=True)
        try:
            f = ogr.Feature(lyr.GetLayerDefn())
            for k, v in (("COMMENT_ID", int(cid)), ("AT", _stamp()), ("WHO", who if who in WHO else "EO"),
                         ("TEXT", text)):
                f.SetField(k, v)
            lyr.CreateFeature(f)
            return f.GetFID()
        finally:
            lyr = ds = None
    except Exception:  # noqa: BLE001 - see quiet
        if not quiet:
            raise
        QgsMessageLog.logMessage(log_text(f"The reply to comment {cid} could not be kept:\n{traceback.format_exc()}"),
                                 "COMELEC Cagayan QGIS", Qgis.MessageLevel.Warning)
        return None


def reply(ws, cid, who, text):
    """Add a reply to comment `cid`'s thread, by the EO or the AI ("EO" / "AI"). REPLY on the comment keeps the latest
    text. Its status does not change. Returns the entry's id."""
    who = _txt(who).upper()
    if who not in WHO:
        raise ValueError("A reply is by the EO or the AI")
    text = _txt(text)
    if not text:
        raise ValueError("Write the reply")
    if not layer(ws).getFeature(cid).isValid():
        raise ValueError(f"No comment {cid} in this workspace")
    rid = _append(ws, cid, who, text)
    _set(ws, cid, REPLY=text[:254])
    return rid


def drop_reply(ws, rid):
    """Take back one entry (an 'Approved with changes' whose command could not be done)."""
    if rid is None:
        return
    ds, lyr = _replies(ws.gpkg, write=True)
    try:
        if lyr.GetFeature(int(rid)) is not None:
            lyr.DeleteFeature(int(rid))
    finally:
        lyr = ds = None


def _drop_thread(ws, cid):
    """A comment removed (Undo of the comment window's "... now"): its replies go with it."""
    ds, lyr = _replies(ws.gpkg)
    try:
        if lyr is None:
            return
        lyr.SetAttributeFilter(f"COMMENT_ID = {int(cid)}")
        ids = [f.GetFID() for f in lyr]
    finally:
        lyr = ds = None
    if ids:
        ds, lyr = _replies(ws.gpkg, write=True)
        try:
            for rid in ids:
                lyr.DeleteFeature(rid)
        finally:
            lyr = ds = None


def threads(ws, ids=None):
    """{comment id: [{"id", "at", "who", "text"}, ...]}, each oldest first (the order they were written); only the
    comments in `ids` when given. {} for a workspace with no replies yet."""
    out = {}
    if not getattr(ws, "gpkg", None):
        return out
    want = None if ids is None else {int(i) for i in ids}
    ds, lyr = _replies(ws.gpkg)
    try:
        if lyr is None:
            return out
        if want is not None and len(want) == 1:
            lyr.SetAttributeFilter(f"COMMENT_ID = {next(iter(want))}")
        for f in lyr:
            c = _get(f, "COMMENT_ID")
            if c is None or (want is not None and int(c) not in want):
                continue
            out.setdefault(int(c), []).append({"id": f.GetFID(), "at": _txt(_get(f, "AT")),
                                               "who": _txt(_get(f, "WHO")), "text": _txt(_get(f, "TEXT"))})
    finally:
        lyr = ds = None
    for entries in out.values():
        entries.sort(key=lambda e: e["id"])
    return out


def thread_of(ws, cid):
    """Comment `cid`'s replies, oldest first: [{"id", "at", "who", "text"}]."""
    return threads(ws, [cid]).get(int(cid), [])


thread = thread_of   # comments.thread(ws, cid)


def _ctx(f):
    try:
        ctx = json.loads(f["CONTEXT"]) if _txt(f["CONTEXT"]) else {}
    except ValueError:
        ctx = {}
    return ctx if isinstance(ctx, dict) else {}


def mark_working(ws, cid):
    """The add-on handed the comment to the AI companion (Hermes): the pin says AI WORKING until the AI answers.
    Only an open comment or an approved proposal can go to the AI; what it was is kept for reset_working()."""
    f = layer(ws).getFeature(cid)
    if not f.isValid():
        raise ValueError(f"No comment {cid} in this workspace")
    st = _txt(f["STATUS"])
    if st not in ("open", "approved"):
        raise ValueError(f"Comment {cid} is {STATUS_WORDS.get(st, st)}: there is nothing for the AI to do")
    ctx = _ctx(f)
    ctx["was"], ctx["was_reply"] = st, _txt(f["REPLY"])
    _set(ws, cid, STATUS="working", CONTEXT=json.dumps(ctx), REPLY=f"The AI is working on it (since {_now()})")


def working(ws):
    """Comments the AI companion is working on now."""
    return _rows(ws, {"working"})


def reset_working(ws, cid=None, keep=()):
    """The AI did not answer (time limit, Cancel, Hermes stopped, QGIS restarted): back to what it was - open, or an
    approved proposal - with its old reply. One comment, or every working one whose id is not in `keep` (the jobs
    still running). Returns how many were put back."""
    n = 0
    for f in list(layer(ws).getFeatures()):
        if _txt(f["STATUS"]) != "working" or f.id() in keep or (cid is not None and f.id() != cid):
            continue
        ctx = _ctx(f)
        was, reply = ctx.pop("was", "open"), ctx.pop("was_reply", "")
        _set(ws, f.id(), STATUS=was if was in ("open", "approved") else "open",
             CONTEXT=json.dumps(ctx) if ctx else None, REPLY=reply or None)
        n += 1
    return n


def state(ws, cid):
    """A comment's status and reply as they are now, for Undo to put back (None: no such comment). A comment on AI
    WORKING gives what it was before the AI took it (open, or an approved proposal, with its old reply): undoing the
    AI's change must not bring back AI WORKING with no job behind it."""
    f = layer(ws).getFeature(cid)
    if not f.isValid():
        return None
    if _txt(f["STATUS"]) == "working":
        ctx = _ctx(f)
        was, reply = ctx.pop("was", "open"), ctx.pop("was_reply", "")
        return {"STATUS": was if was in ("open", "approved") else "open", "REPLY": reply or None, "DONE_AT": None,
                "CONTEXT": json.dumps(ctx) if ctx else None}
    return {k: (_txt(f[k]) or None) for k in ("STATUS", "REPLY", "DONE_AT")}


def put_back(ws, cid, before):
    """Undo of a change made for this comment: the comment as it was before. An approved AI proposal waits for
    approval again. `before` None: the comment was made for that change (the comment window's "... now" button), so
    its pin goes too. A comment removed by hand since is left alone."""
    lyr = layer(ws)
    if not lyr.getFeature(cid).isValid():
        return
    if before is None:
        if not lyr.dataProvider().deleteFeatures([cid]):
            raise RuntimeError("Could not remove the comment")
        _refresh_shown()
        try:
            _drop_thread(ws, cid)
        except Exception:  # noqa: BLE001 - replies of a removed comment are never shown: not worth failing Undo
            pass   # nosec B110
    else:
        _set(ws, cid, **before)
        again = {"proposed": "the proposal waits for approval again.",
                 "approved": "the approved proposal waits for the AI again."}.get(_txt(before.get("STATUS")),
                                                                                  "the comment is open again.")
        _append(ws, cid, "EO", f"Undone: the change was taken back; {again}", quiet=True)


def _refresh_shown():
    for lyr in QgsProject.instance().mapLayersByName(TITLE):
        lyr.reload()
        lyr.triggerRepaint()


def pin_symbol(status):
    """The pin of one status: its colour, its shape and size, and a white "!" or tick where it has one."""
    st, colour, shape, size, mark, _word, _legend = next(s for s in STATUS_STYLE if s[0] == status)
    sym = QgsMarkerSymbol.createSimple({"name": shape, "color": colour, "size": str(size), "outline_width": "0.5",
                                        # a light grey dot needs a dark edge on pale imagery; the others a white one
                                        "outline_color": "#424242" if st in CLOSED else "#ffffff"})
    if mark:
        sym.appendSymbolLayer(QgsSvgMarkerSymbolLayer(
            "base64:" + base64.b64encode(_MARKS[mark].encode()).decode(), size * 0.8))
    return sym


def legend_html():
    """The pins' key for the panel, under Review AI proposals (U8): the shape, colour and word of each status."""
    glyph = {"open": "&#9679;", "working": "&#8987;", "proposed": "&#9670;", "approved": "&#9632;", "done": "&#10003;",
             "rejected": "&#8226;", "not_an_issue": "&#9642;"}
    ink = {"rejected": "#8a8a8a", "not_an_issue": "#757575"}   # the pins' greys are too faint as text on the panel
    return "Pins: " + " &middot; ".join(f'<span style="color:{ink.get(s[0], s[1])}">{glyph[s[0]]}</span>&nbsp;'
                                        f'{s[5].lower()}' for s in STATUS_STYLE)


def style(lyr):
    """Colour AND shape per status, and the status word at the start of each pin's label (U8)."""
    lyr.setRenderer(QgsCategorizedSymbolRenderer("STATUS", [QgsRendererCategory(s[0], pin_symbol(s[0]), s[6])
                                                            for s in STATUS_STYLE]))
    s = QgsPalLayerSettings()
    s.isExpression = True
    s.fieldName = LABEL
    lyr.setLabeling(QgsVectorLayerSimpleLabeling(s))
    lyr.setLabelsEnabled(True)
    lyr.setCustomProperty(STYLE_KEY, STYLE_VERSION)
    lyr.triggerRepaint()


def _shown(ws):
    """The pins layers in the project that show this workspace's comments."""
    if not getattr(ws, "gpkg", None):   # a workspace detected without its file
        return []
    here = os.path.normcase(os.path.abspath(ws.gpkg))
    return [lyr for lyr in QgsProject.instance().mapLayersByName(TITLE)
            if os.path.normcase(os.path.abspath(lyr.source().split("|")[0])) == here]


def restyle_shown(ws):
    """Pins saved in a project by an older add-on (colour only) get this version's shapes and words."""
    for lyr in _shown(ws):
        if str(lyr.customProperty(STYLE_KEY, "")) != STYLE_VERSION:
            style(lyr)


def pin_at(ws, point, tol):
    """The pin within `tol` (layer units) of `point`, nearest first, as a row (see all_comments); None when there is
    none, or the pins are not on the map."""
    shown = _shown(ws)
    if not shown:
        return None
    p = QgsGeometry(point) if isinstance(point, QgsGeometry) else QgsGeometry.fromPointXY(QgsPointXY(point))
    box = p.buffer(max(tol, 1e-9), 4).boundingBox()
    near = sorted((f.geometry().distance(p), f.id()) for f in shown[0].getFeatures(box) if f.hasGeometry())
    if not near or near[0][0] > tol:
        return None
    return next((r for r in _rows(ws) if r["id"] == near[0][1]), None)


def show(ws, upgrade=True):
    """Add the comments layer to the project (once), styled per status (U8): red circle with "!" open, amber
    diamond proposal, blue square approved, green circle with a tick done, small grey dot closed, small grey
    square not an issue. upgrade=False (opening a workspace): the table is only read, never given missing fields;
    that waits for the first use, so opening a file never writes to it."""
    prj = QgsProject.instance()
    mine = _shown(ws)
    stale = [lyr.id() for lyr in prj.mapLayersByName(TITLE) if lyr.id() not in {m.id() for m in mine}]
    if stale:   # pins of a workspace no longer open: they would show over this one, and hide its own
        prj.removeMapLayers(stale)
    if mine:
        restyle_shown(ws)
        return mine[0]
    lyr = layer(ws) if upgrade else QgsVectorLayer(f"{ws.gpkg}|layername={TABLE}", TITLE, "ogr")
    style(lyr)
    QgsProject.instance().addMapLayer(lyr, False)
    QgsProject.instance().layerTreeRoot().insertLayer(0, lyr)
    return lyr
