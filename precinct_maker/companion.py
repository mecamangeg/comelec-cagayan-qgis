"""The AI companion's (Hermes') only way to read and change a workspace: short calls through the QGIS MCP tool
execute_code, in the live QGIS (docs/hermes-companion-plan.md, Part 4 and 6.5).

    from precinct_maker import companion as K
    K.hello()          K.brief(12)          K.preview("merge 214A 215A", 12)

  hello() -> {"addon_version", "workspace", "city_mun", "open", "working", "proposed", "qgis_version"}
        "open": comments waiting for the AI (open ones and approved proposals)
  brief(cid) -> {"comment", "barangay", "precincts", "issues", "pop_numbers", "pop_merged", "extent", "crs",
                 "voting_centers", "vc_choices", "earlier_closed"}
        everything about one comment in one call: the comment and what was clicked, with its reply thread
        (comment["thread"]: [[at, who, text], ...] oldest first, who "EO" or "AI": read it before proposing again; an
        EO's "Rejected: <reason>" is an instruction); the barangay's proposals the EO closed earlier as rejected or
        not an issue (earlier_closed: [{"id", "text", "label", "status", "plan", "command", "thread"}], newest first,
        at most 10: do not propose those again); its barangay's precincts (voters,
        spin-offs, clustered precinct, voting center, territory description, area in m², neighbours with the shared
        boundary in metres, "final": locked as final - never propose to change it); the checker's findings for that barangay; the POP numbers the clicked precincts could
        take ([number, the precinct that has it now or None]) and, of those, the ones merged away earlier ({number: the
        precinct that took its voters}: no voters of their own, free for the next new precinct); the map extent to
        look at (padded about 100 m); the voting centers there (fid for propose_point); vc_choices: every voting
        center of the EO's area, [name, where it stands or "not on the map yet"], own barangay's first, for
        "0213A votes at <name>"; each precinct's pop_vc: the voting center the POP gives it ("" if none)
  preview(command, cid=None) -> {"ok", "summary", "error", "command"}         reads a quick command; changes nothing
  propose(cid, command, why) -> {"status": "proposed", "summary", "command"}  merge / delete / renumber / describe /
        "0213A votes at <name>", for the PES to approve; command None: a proposal in words (why)
  propose_area(cid, area_wkt, to_prc, why) -> {"status": "proposed", "summary", "area_m2", "from"}
        land for a precinct: the area is a polygon in the layer's coordinates (EPSG:4326); Approve gives it
  propose_point(cid, vc_fid, point_wkt, why) -> {"status": "proposed", "summary", "moved_m"}
        a voting center's new place (a point, EPSG:4326); Approve moves it
  describe(cid, prcs) -> {"status": "done" | "proposed", "message"}
        rewrites territory descriptions now (Undo takes them back); while the PES has unsaved drawing it proposes the
        same instead, so their drawing is never saved by the AI
  reply(cid, text) -> {"status": "done"}           answers the comment (a question, "how do I ...")
  reject(cid, reason) -> {"status": "rejected"}    closes it with the reason (not allowed, or what is needed)
Every call that changes a comment adds the AI's entry to its reply thread (comments.py): "Proposal: ...", "Done: ...",
"Answer: ...", "Rejected: ...". The thread keeps the whole text; the comment's REPLY keeps 254 characters.

Map knowledge, read-only (knowledge.py; PES 4 Dec 2026): what the chat answers from, measured, never guessed. Each
returns a dict with "sources" and "notes" (say both):
  town()   barangay(name)   precinct(no)   schools(near=None, brgy=None, within_m=2000, limit=10)
  roads(name=None, brgy=None, near=None, limit=15)   where(lon, lat)   distance(a, b)   find(text, limit=10)
  figures(town=None, brgy=None)   (COMELEC's published 2026 BSKE POP of any Cagayan town)   sources()
While the add-on runs a question from its chat (Ask the AI), the calls that change a comment are refused: the chat
only answers; a change becomes a comment on the map, which the EO makes from the chat's "Make this a comment".

The gate is in the code: no function here merges, deletes, renumbers, marks a precinct checked, approves, undoes,
edits voters or POP numbers, deletes features or layers, or saves the project. Merges, deletions, renumbering, land
and voting-center moves are only proposed; the PES approves them in the panel (quick.approve).

Every function finds the workspace open in QGIS, acts on a comment that is open, approved or AI WORKING, returns
plain JSON-ready values, raises ValueError with the reason in plain words, and writes one line to
<workspace folder>/ai_logs/companion.log (time | function | comment | result).
"""
import datetime as _dt
import os as _os
import time as _time

from qgis.core import Qgis as _Qgis
from qgis.core import QgsCoordinateTransform as _Transform
from qgis.core import QgsGeometry as _Geometry
from qgis.core import QgsPointXY as _PointXY
from qgis.core import QgsProject as _Project

from . import comments as _C
from . import finetune as _F
from . import knowledge as _M
from . import locks as _L
from . import pop_table as _pop
from . import precincts as _P
from . import quick as _Q
from . import validate as _V
from . import voting_centers as _VCS
from . import workspace as _W

_ACTIVE = ("working", "open", "approved")   # the comments the AI may act on
# set by the add-on (ai_job.ChatJob) while Hermes answers a question from the chat: nothing may change then
_CHAT = {"on": False}
_CHANGES = ("propose", "propose_area", "propose_point", "describe", "reply", "reject")
CHAT_REFUSAL = ("This is a question in the chat (Ask the AI): the chat changes nothing. Answer it, and when the EO "
                "wants a change, end with a COMMENT: line so they can make it a comment on the map")
_LOG = ("ai_logs", "companion.log")
_PAD_M = 100.0                              # brief's extent: the clicked element and about this much around it
_txt = _C._txt


# ------------------------------------------------------------------------------------------ the calls
def hello():
    """Who is there: the add-on's version, the workspace open in QGIS, its city/municipality, and how many comments
    wait for the AI (open, and approved proposals), are being worked on, and wait for the PES (proposed)."""
    return _call("hello", None, _hello)


def brief(cid):
    """Everything the AI needs about comment `cid`, in one call (see the module's description)."""
    return _call("brief", cid, _brief, cid)


def preview(command, cid=None):
    """What a quick command would do, in plain words, changing nothing. With `cid`, "this"/"these" are what the
    comment was about, and the command is checked as propose() would check it."""
    return _call("preview", cid, _preview, command, cid)


def propose(cid, command, why):
    """Propose a quick command (merge, delete, renumber, describe, "0213A votes at <name>") for the PES to approve:
    Approve carries it out at once. `command` None: a proposal in words only (`why`), which the PES or the AI then carries out."""
    return _call("propose", cid, _propose, cid, command, why)


def propose_area(cid, area_wkt, to_prc, why):
    """Propose that precinct `to_prc` receives the land inside `area_wkt` (a polygon, EPSG:4326, drawn from roads or
    blocks): only land of other precincts of the same barangay moves, so no gap and no overlap."""
    return _call("propose_area", cid, _propose_area, cid, area_wkt, to_prc, why)


def propose_point(cid, vc_fid, point_wkt, why):
    """Propose a new place (a point, EPSG:4326) for voting center `vc_fid` (its fid: brief's voting_centers)."""
    return _call("propose_point", cid, _propose_point, cid, vc_fid, point_wkt, why)


def describe(cid, prcs):
    """Rewrite the territory descriptions of precincts `prcs` (numbers; none: the whole barangay of the comment) from
    the roads and neighbours, and close the comment as done. While the PES has unsaved drawing it is proposed
    instead (status "proposed")."""
    return _call("describe", cid, _describe, cid, prcs)


def reply(cid, text):
    """Answer the comment and close it as done (its pin's reply keeps 254 characters; its thread the whole answer)."""
    return _call("reply", cid, _reply, cid, text)


def reject(cid, reason):
    """Close the comment as rejected, with the reason: not allowed (and how it is done instead), or what is needed."""
    return _call("reject", cid, _reject, cid, reason)


# ------------------------------------------------------------------------------------------ map knowledge (read-only)
def town():
    """The open city/municipality: barangays (POP order), precincts drawn and in the POP, voters, voting centers,
    DepEd schools, roads by type, neighbouring towns."""
    return _look("town", _M.town)


def barangay(name):
    """One barangay (of another town too): PSGC, area, voters, precincts drawn and not, voting centers, neighbours
    with the shared boundary, DepEd schools in it and within 500 m, roads by type and by name, sitios."""
    return _look("barangay", _M.barangay, name)


def precinct(no):
    """One precinct as drawn now: voters, voting center and how far, area, territory description, neighbours, roads,
    DepEd schools in it and the nearest; a POP number not drawn yet: what the POP says."""
    return _look("precinct", _M.precinct, no)


def schools(near=None, brgy=None, within_m=2000, limit=10):
    """DepEd schools in barangay `brgy`, near place `near` (precinct, barangay, voting center, school, [lon, lat]), or
    every school of the town."""
    return _look("schools", _M.schools, near=near, brgy=brgy, within_m=within_m, limit=limit)


def roads(name=None, brgy=None, near=None, limit=15):
    """Roads (OpenStreetMap): named `name`, in barangay `brgy`, or within 200 m of place `near`."""
    return _look("roads", _M.roads, name=name, brgy=brgy, near=near, limit=limit)


def where(lon, lat):
    """What is at a point: town, barangay, precinct, nearest roads, DepEd school and voting center."""
    return _look("where", _M.where, lon, lat)


def distance(a, b):
    """Straight-line distance (and direction) between two places."""
    return _look("distance", _M.distance, a, b)


def find(text, limit=10):
    """Every name matching `text`: barangays, precincts, voting centers, sitios, DepEd schools, roads, towns."""
    return _look("find", _M.find, text, limit=limit)


def figures(town=None, brgy=None):
    """COMELEC's published 2026 BSKE POP: the province's towns; one town's barangays; one barangay's precincts."""
    return _look("figures", _M.pop_figures, town=town, brgy=brgy)


def sources():
    """The data the answers come from, and what each one cannot tell."""
    return _look("sources", _M.sources)


# ------------------------------------------------------------------------------------------ plumbing
def _workspace():
    ws = _W.Workspace.from_project()
    if ws is None or not ws.gpkg:
        raise ValueError("No workspace is open in QGIS")
    if not ws.is_complete():
        raise ValueError("The workspace open in QGIS is missing some of its layers: open it again (1 Setup)")
    return ws


def _log(ws, fn, cid, result):
    try:
        folder = _os.path.join(ws.folder, _LOG[0])
        _os.makedirs(folder, exist_ok=True)
        text = " ".join(str(result).split())[:400]
        with open(_os.path.join(folder, _LOG[1]), "a", encoding="utf-8") as fh:
            fh.write(f"{_dt.datetime.now():%Y-%m-%d %H:%M:%S} | {fn} | {'-' if cid is None else cid} | {text}\n")
    except OSError:   # a read-only folder: the call itself still counts
        pass


def _short(out):
    if not isinstance(out, dict):
        return str(out)[:120]
    keys = ("town", "barangay", "no", "about", "count", "province", "text")
    return ", ".join(f"{k}={out[k]}" for k in keys if out.get(k) not in (None, "", [])) or "ok"


def _look(fn, impl, *args, **kw):
    """A read-only lookup (knowledge.py): logged like the other calls, refused reasons in plain words."""
    ws = _workspace()
    t0 = _time.time()
    try:
        out = impl(*args, **kw)
    except ValueError as exc:
        _log(ws, fn, None, f"refused: {exc}")
        raise
    except Exception as exc:
        _log(ws, fn, None, f"error: {type(exc).__name__}: {exc}")
        raise
    _log(ws, fn, None, f"{_short(out)} ({_time.time() - t0:.2f} s)")
    return out


def _call(fn, cid, impl, *args):
    ws = _workspace()   # none open: nowhere to log
    if _CHAT["on"] and fn in _CHANGES:
        _log(ws, fn, cid, f"refused: {CHAT_REFUSAL}")
        raise ValueError(CHAT_REFUSAL)
    t0 = _time.time()
    try:
        with _C.author("AI"):   # the thread entries these calls write are the AI's
            out, short = impl(ws, *args)
    except ValueError as exc:
        _log(ws, fn, cid, f"refused: {exc}")
        raise
    except RuntimeError as exc:   # saving failed ...: the add-on's message is already plain
        _log(ws, fn, cid, f"failed: {exc}")
        raise ValueError(str(exc)) from exc
    except Exception as exc:
        _log(ws, fn, cid, f"error: {type(exc).__name__}: {exc}")
        raise
    _log(ws, fn, cid, f"{short} ({_time.time() - t0:.2f} s)")
    return out


def _cid(cid):
    if isinstance(cid, bool):
        raise ValueError("A comment is given by its id, a whole number (e.g. 12)")
    try:
        return int(str(cid).strip())
    except ValueError:
        raise ValueError(f"{cid!r} is not a comment id: give its number (e.g. 12)") from None


def _comment(ws, cid):
    """The comment as a row (comments.all_comments), when the AI may act on it."""
    n = _cid(cid)
    row = next((r for r in _C.all_comments(ws) if r["id"] == n), None)
    if row is None:
        raise ValueError(f"No comment {n} in this workspace")
    if row["status"] not in _ACTIVE:
        word = _C.STATUS_WORDS.get(row["status"], row["status"].upper() or "without a status")
        raise ValueError(f"Comment {n} is {word}: the AI acts only on an open comment, an approved proposal, or a "
                         "comment it is working on")
    return row


def _precinct(ws, no):
    no = _txt(no).upper()
    if not no:
        return None
    return next((f for f in ws.precincts.getFeatures() if _txt(f["PRC_NO"]).upper() == no), None)


def _scope(ws, row):
    """The barangays the comment is about: where its pin is, and those of the precincts it was made on."""
    names = {_txt(row["brgy"])} - {""}
    for t in row["targets"]:
        f = _precinct(ws, t)
        if f is not None:
            names.add(_txt(f["BRGY"]))
    return names


def _brgy_name(ws, row):
    if _txt(row["brgy"]):
        return _txt(row["brgy"])
    f = next((f for f in (_precinct(ws, t) for t in list(row["targets"]) + [row["prc"]]) if f is not None), None)
    return _txt(f["BRGY"]) if f is not None else ""


def _n(v):
    try:
        return int(v) if _txt(v) != "" else None
    except (TypeError, ValueError):
        return None


def _sentence(text):
    text = _txt(text)
    return text if not text or text[-1] in ".!?" else text + "."


def _join(why, summary):
    why = _sentence(why)
    return f"{why} {summary}" if why else summary


def _wkt(ws, text, kind):
    g = _Geometry.fromWkt(_txt(text))
    if g is None or g.isNull() or g.isEmpty():
        example = "POLYGON((lon lat, lon lat, ...))" if kind == "area" else "POINT(lon lat)"
        raise ValueError(f"The {kind} is not valid WKT: write it as {example}, in EPSG:4326")
    box = ws.barangays.extent()
    box.grow(0.01)
    if not g.boundingBox().intersects(box):
        raise ValueError(f"The {kind} is not on the map of {ws.citymun or 'this workspace'}: coordinates are longitude "
                         "and latitude (EPSG:4326), as in brief's extent")
    return g


def _not_command(text):
    return (f"Not a quick command: {text!r}. Land, or a line along a road, creek or houses: propose_area. A voting "
            "center's place: propose_point. Anything else: propose in words (command None), reply, or reject.")


def _gate(plan):
    """What a comment's AI may never propose, even as a quick command."""
    if plan.action == "checked":
        raise ValueError("Only the person who walked the ground marks a precinct as checked: reject this comment and "
                         "say how (right-click the precinct, then Checked on the ground)")
    if plan.action == "undo":
        raise ValueError("Undo is the PES's own button (at the top of the panel): the AI never proposes it")
    if plan.action == "give":
        raise ValueError("Land for a precinct is proposed with propose_area (the area drawn)")
    if plan.action in ("lock", "unlock"):
        raise ValueError(_Q.ONLY_EO)


def _plan(ws, row, command, clicked=True):
    """A quick command as the comment's AI may propose it: parsed with what was clicked ("this", "these"; not when
    `clicked` is False), inside the gate and the comment's own barangay."""
    element = {"kind": row["kind"], "targets": row["targets"]} if clicked else None
    plan = _Q.parse(ws, _txt(command), element, _txt(row["brgy"]) or None)
    if plan is None:
        raise ValueError(_not_command(_txt(command)))
    _gate(plan)
    if not plan.ok:
        raise ValueError(plan.error)
    scope, where = _scope(ws, row), plan.args.get("brgy")
    if scope and where and where not in scope:
        raise ValueError(f"That changes {where}, not {' or '.join(sorted(scope))} (the barangay of this comment): a "
                         "comment changes its own barangay only")
    return plan


def _pending(ws):
    """Workspace layers with unsaved edits (the PES is drawing): a change by the AI would save them."""
    out = []
    for role, lyr in ws.layers.items():
        try:
            if lyr.isModified():
                out.append(lyr.name() or role)
        except RuntimeError:   # a layer removed from the project
            continue
    return out


# ------------------------------------------------------------------------------------------ the work
def _hello(ws):
    rows = _C.all_comments(ws)

    def count(*statuses):
        return sum(1 for r in rows if r["status"] in statuses)
    out = {"addon_version": _W.PLUGIN_VERSION, "workspace": ws.gpkg, "city_mun": ws.citymun,
           "open": count("open", "approved"), "working": count("working"), "proposed": count("proposed"),
           "qgis_version": str(_Qgis.version())}
    return out, (f"{ws.citymun}: {out['open']} open, {out['working']} working, {out['proposed']} proposed "
                 f"(add-on {out['addon_version']})")


def _brief(ws, cid):
    row = _comment(ws, cid)
    name = _brgy_name(ws, row)
    b = next((b for b in ws.barangays.getFeatures() if _txt(b["BRGY"]) == name), None) if name else None
    key = _P.brgy_key(b) if b is not None else None
    mine = sorted((f for f in ws.precincts.getFeatures()
                   if name and (_P.brgy_key(f) == key if key is not None else _txt(f["BRGY"]) == name)),
                  key=lambda f: _txt(f["PRC_NO"]))
    crs = ws.precincts.crs()
    to_m = _Transform(crs, ws.measure_crs, _Project.instance())

    def metric(g):
        g = _Geometry(g)
        g.transform(to_m)
        return g
    final = _L.numbers(ws)   # locked as final (plan #2): the AI never proposes to change them
    precincts = []
    for f in mine:
        precincts.append({
            "prc": _txt(f["PRC_NO"]), "voters": _n(f["TOT_RV"]), "male": _n(f["MALE_REG"]),
            "female": _n(f["FEMALE_REG"]), "spin_offs": _P.split_list(f["SPIN_OFFS"]), "cp": _P.split_list(f["CP_NO"]),
            "vc": _txt(f["VC_NAME"]), "type": _txt(f["PRC_TYPE"]), "territory": _txt(f["COVERAGE"]),
            "area_m2": round(metric(f.geometry()).area()) if f.hasGeometry() else 0,
            "neighbours": [[p, m] for p, m in _F.neighbours(ws, f)], "final": _txt(f["PRC_NO"]).upper() in final})
    known = [p["voters"] for p in precincts if p["voters"] is not None]
    issues = [{"severity": i.severity, "rule": i.rule, "prc": i.precinct or "", "message": i.message}
              for i in (_V.run_checks(ws, coverage_brgy=name) if name else []) if (i.brgy or "") == name]
    pop = _pop.load(ws.gpkg)
    targets = [f for f in (_precinct(ws, t) for t in row["targets"]) if f is not None]
    if not targets and _precinct(ws, row["prc"]) is not None:
        targets = [_precinct(ws, row["prc"])]
    pop_numbers = {_txt(f["PRC_NO"]): [[n, h] for n, h in _F.pop_numbers(ws, f, pop)] for f in targets}
    # POP numbers merged away earlier (1.2.0-beta3): no voters of their own, free for the next new precinct there
    listed = {n for nums in pop_numbers.values() for n, _h in nums}
    pop_merged = {f"{n:04d}A": into for n, into in (getattr(pop, "merged", None) or {}).items()
                  if f"{n:04d}A" in listed}
    # what to look at: the clicked element (or the pin), padded
    g = _Geometry.fromWkt(row["wkt"]) if _txt(row["wkt"]) else _Geometry()
    if (g.isNull() or g.isEmpty()) and row["lon"] is not None:
        g = _Geometry.fromPointXY(_PointXY(row["lon"], row["lat"]))
    extent = None
    if not g.isNull() and not g.isEmpty():
        box = metric(g).boundingBox()
        box.grow(_PAD_M)
        box = _Transform(ws.measure_crs, crs, _Project.instance()).transformBoundingBox(box)
        extent = [round(v, 7) for v in (box.xMinimum(), box.yMinimum(), box.xMaximum(), box.yMaximum())]
    # the voting centers there: in the barangay, used by its precincts, or the one clicked
    used = {_txt(f["VC_NAME"]).upper() for f in mine if _txt(f["VC_NAME"])}
    voters_at = {}
    for f in ws.precincts.getFeatures():
        if _txt(f["VC_NAME"]):
            voters_at.setdefault(_txt(f["VC_NAME"]).upper(), []).append(_txt(f["PRC_NO"]))
    vcs = []
    for v in ws.voting_centers.getFeatures():
        vg = v.geometry() if v.hasGeometry() else _Geometry()
        vname = _txt(v["VC_NAME"])
        clicked = row["kind"] == "voting_center" and not vg.isEmpty() and not g.isEmpty() and vg.distance(g) < 1e-7
        inside = b is not None and not vg.isEmpty() and b.geometry().contains(vg)
        if clicked or inside or vname.upper() in used:
            p = vg.asPoint() if not vg.isEmpty() else None
            vcs.append({"fid": v.id(), "name": vname, "brgy": _txt(v["BRGY"]), "lon": round(p.x(), 7) if p else None,
                        "lat": round(p.y(), 7) if p else None, "clicked": clicked,
                        "precincts": sorted(voters_at.get(vname.upper(), []))})
    # every voting center of the EO's area: a precinct may vote at one in another barangay ("0213A votes at ...")
    cat = _VCS.Catalog(ws, pop)
    vc_choices = [[c["name"], c["stands_in"] if c["on_map"] else _VCS.NOT_ON_MAP] for c in cat.choices(key)]
    for p in precincts:
        p["pop_vc"] = cat.pop_vc(p["prc"])
    # the reply threads (plan #5): this comment's, and those of the barangay's proposals the EO closed earlier as
    # rejected or not an issue (an EO's reason is an instruction: those are not proposed again)
    closed = sorted((r for r in _C.all_comments(ws) if r["status"] in _C.CLOSED and r["id"] != row["id"]
                     and r["plan"] and name and _brgy_name(ws, r) == name), key=lambda r: -r["id"])[:10]
    threads = _C.threads(ws, [row["id"]] + [r["id"] for r in closed])

    def entries(cid):
        return [[e["at"], e["who"], e["text"]] for e in threads.get(cid, [])]
    comment = {"id": row["id"], "text": _txt(row["text"]), "kind": row["kind"],
               "targets": [_txt(t) for t in row["targets"]], "label": _txt(row["label"]), "status": row["status"],
               "created": _txt(row["created"]), "brgy": _txt(row["brgy"]), "prc": _txt(row["prc"]),
               "lon": row["lon"], "lat": row["lat"], "wkt": _txt(row["wkt"]),
               # an approved proposal comes back to the AI with what was approved
               "reply": _txt(row["reply"]), "plan": row["plan"], "command": row["command"],
               "proposal": row["proposal"], "thread": entries(row["id"])}
    earlier = [{"id": r["id"], "text": _txt(r["text"]), "label": _txt(r["label"]), "status": r["status"],
                "plan": r["plan"], "command": r["command"], "thread": entries(r["id"])} for r in closed]
    out = {"comment": comment,
           "barangay": {"name": name, "voters": sum(known) if known else None, "precincts": len(precincts)},
           "precincts": precincts, "issues": issues, "pop_numbers": pop_numbers, "pop_merged": pop_merged,
           "extent": extent,
           "crs": crs.authid(), "voting_centers": vcs, "vc_choices": vc_choices, "earlier_closed": earlier}
    return out, (f"{name or 'no barangay'}: {len(precincts)} precincts, {len(issues)} findings, {len(vcs)} voting "
                 "centers")


def _preview(ws, command, cid):
    text = _txt(command)
    row = _comment(ws, cid) if cid is not None else None
    try:
        if row is not None:
            plan = _plan(ws, row, text)
        else:
            plan = _Q.parse(ws, text)
            if plan is None:
                raise ValueError(_not_command(text))
            _gate(plan)
        out = {"ok": plan.ok, "summary": plan.summary, "error": plan.error, "command": plan.command}
    except ValueError as exc:
        out = {"ok": False, "summary": "", "error": str(exc), "command": ""}
    return out, (f"ok: {out['command']}" if out["ok"] else f"not ok: {out['error']}")


def _propose(ws, cid, command, why):
    row = _comment(ws, cid)
    if command is None or not _txt(command):
        why = _txt(why)
        if not why:
            raise ValueError("Say what you propose (why): with no command it is the whole proposal")
        _C.propose(ws, row["id"], why)
        return {"status": "proposed", "summary": why, "command": ""}, f"proposed in words: {why}"
    plan = _plan(ws, row, command)
    p = _Q.propose(ws, row["id"], plan.command, _sentence(why))
    return {"status": "proposed", "summary": p.summary, "command": p.command}, f"proposed: {p.command}"


def _propose_area(ws, cid, area_wkt, to_prc, why):
    row = _comment(ws, cid)
    area = _wkt(ws, area_wkt, "area")
    i = _Q.area_check(ws, area, to_prc, scope=_scope(ws, row))
    pieces = ", ".join(f"{p} ({m:,} m²)" for p, m in i["taken"].items())
    summary = (f"Give about {i['area_m2']:,} m² to {i['to']} ({i['brgy']}), taken from {pieces}. Their territory "
               "descriptions are rewritten from the roads.")
    _C.propose(ws, row["id"], _join(why, summary), command=f"give area to {i['to']}",
               proposal={"type": "area", "area_wkt": area.asWkt(9), "to": i["to"], "why": _txt(why)},
               basis=_Q.basis(ws, [i["to"]] + i["from"]))   # Approve: out of date if they change meanwhile
    return ({"status": "proposed", "summary": summary, "area_m2": i["area_m2"], "from": i["from"]},
            f"proposed: give {i['area_m2']} m² to {i['to']} from {', '.join(i['from'])}")


def _propose_point(ws, cid, vc_fid, point_wkt, why):
    row = _comment(ws, cid)
    plan = _Q.plan_point(ws, vc_fid, _wkt(ws, point_wkt, "point"))
    if not plan.ok:
        raise ValueError(plan.error)
    a = plan.args
    _C.propose(ws, row["id"], _join(why, plan.summary), command=plan.command,
               proposal={"type": "point", "point_wkt": a["point_wkt"], "vc_fid": a["vc_fid"], "why": _txt(why)},
               basis=_Q.basis(ws, vc_fids=[a["vc_fid"]]))   # Approve: out of date if the point moves meanwhile
    return ({"status": "proposed", "summary": plan.summary, "moved_m": a["moved_m"]},
            f"proposed: {plan.command}, {a['moved_m']} m {a['direction']}")


def _describe(ws, cid, prcs):
    row = _comment(ws, cid)
    if isinstance(prcs, str):
        prcs = prcs.replace(",", " ").split()
    prcs = [_txt(p) for p in (prcs or []) if _txt(p)]
    name = _brgy_name(ws, row)
    if not prcs and not name:
        raise ValueError("Which precincts? Give their numbers, e.g. describe(12, ['0215A'])")
    plan = _plan(ws, row, "describe " + (" ".join(prcs) if prcs else name), clicked=False)
    if plan.action != "describe":
        raise ValueError("describe rewrites territory descriptions only: give precinct numbers")
    pending = _pending(ws)
    if pending:   # the PES is drawing: a change now would save their drawing too
        p = _Q.propose(ws, row["id"], plan.command, "Proposed instead of done: the map had unsaved drawing when the "
                       "AI answered.")
        return ({"status": "proposed", "message": f"Proposed, not done: {', '.join(pending)} had unsaved edits, which "
                 f"the AI does not save. Approve rewrites it. {p.summary}"}, f"proposed (unsaved drawing): {p.command}")
    r = _Q.run_text(ws, plan.command, comment_id=row["id"], source="ai")
    ws.precincts.triggerRepaint()
    return {"status": "done", "message": r["message"]}, f"done: {plan.command}"


def _reply(ws, cid, text):
    row = _comment(ws, cid)
    text = _txt(text)
    if not text:
        raise ValueError("Write the answer (up to 254 characters)")
    _C.resolve(ws, row["id"], text, "done", thread=f"Answer: {text}")   # the thread keeps the whole answer
    return {"status": "done"}, f"done: {text}"


def _reject(ws, cid, reason):
    row = _comment(ws, cid)
    reason = _txt(reason)
    if not reason:
        raise ValueError("Give the reason: why it cannot be done, and how it is done instead or what is needed")
    _C.resolve(ws, row["id"], reason, "rejected")
    return {"status": "rejected"}, f"rejected: {reason}"
