"""Precinct operations: start from a barangay, number/renumber, recompute totals.

Numbering follows RA 8189 s.5 (Arabic numeral + letter; mother = A, spin-offs B, C ...)
and COMELEC Minute Resolution No. 24-0354 (May 30, 2024): the first barangay starts
with 0001A, mother precincts are numbered consecutively across the city/municipality
in barangay order, and spin-offs keep the number of their mother precinct.
"""
import bisect
import re

from qgis.core import (QgsCoordinateTransform, QgsDistanceArea, QgsFeature, QgsFeatureRequest, QgsGeometry,
                       QgsProject, QgsVectorLayerUtils, QgsWkbTypes)
from qgis.PyQt.QtCore import QTimer

from . import pop_table
from .compat import bar_text, drop_redo, log_text, log_warning

MOTHER = re.compile(r"^(\d{4})A$")
SPIN = re.compile(r"^(\d{4})([B-Z])$")


def shared_length(ws, a, b):
    """Metres of boundary that precincts `a` and `b` (features) share. Drawn territories often overlap or miss by a
    hair, so each one's outline is measured inside a 1 m band around the other, and the shorter of the two counts:
    the same figure whichever of the two is asked about (the right-click menu, the boundary's label, the AI's brief).
    One-sided, an outline running close beside the other's for a stretch counted that stretch too (306 m against the
    278 m the two really share, 0210A/0218A in the trial copy)."""
    tr = QgsCoordinateTransform(ws.precincts.crs(), ws.measure_crs, QgsProject.instance())
    ga, gb = QgsGeometry(a.geometry()), QgsGeometry(b.geometry())
    ga.transform(tr)
    gb.transform(tr)

    def along(x, y):
        return x.convertToType(QgsWkbTypes.GeometryType.LineGeometry, True).intersection(y.buffer(1.0, 4)).length()
    return min(along(ga, gb), along(gb, ga))


def brgy_key(feat):
    code = feat["BRGY_CODE"]
    return str(code) if code not in (None, "") and str(code) != "NULL" else str(feat["BRGY"] or "")


def _txt(v):
    return "" if v is None or str(v) == "NULL" else str(v).strip()


def split_list(text):
    return [p.strip().upper() for p in re.split(r"[,;/\s]+", _txt(text)) if p.strip()]


def mother_number(prc_no):
    m = MOTHER.match(_txt(prc_no).upper())
    return int(m.group(1)) if m else None


def next_number(layer):
    """The town's highest mother number + 1 (0001A in an empty layer). A new piece of a barangay that already has
    precincts first tries a gap in that barangay's own range (gap() below; the number guard does it)."""
    nums = [mother_number(f["PRC_NO"]) for f in layer.getFeatures()]
    nums = [n for n in nums if n is not None]
    return f"{(max(nums) + 1) if nums else 1:04d}A"


def gap(own, used, key, pop=None):
    """The lowest number between a barangay's lowest and highest mother number (`own`) that is free, or None. So after
    a merge the next new piece takes the freed number back instead of one far past the town's highest.
    `used`: {number: {barangay keys of the precincts that have it}} for every other precinct of the town (unsaved
    edits included). Free: no precinct has it; with a POP, the POP gives it to no other barangay; and it is not a
    hole inside another barangay's run of numbers (both nearest used numbers that barangay's): that barangay's own
    freed number, even when this barangay's range reaches past it (a piece numbered past the town's highest)."""
    if not own:
        return None
    nums = sorted(used)
    return next((n for n in range(min(own), max(own) + 1) if _free(n, used, key, pop, nums)), None)


def _free(n, used, key, pop=None, nums=None):
    """gap()'s test for one number (`nums`: sorted(used), when the caller has it)."""
    if n in used or (pop and pop.owner(n) not in (None, key)):
        return False
    nums = nums if nums is not None else sorted(used)
    i = bisect.bisect_left(nums, n)
    below = used[nums[i - 1]] if i > 0 else None
    above = used[nums[i]] if i < len(nums) else None
    return not (below and below == above and key not in below)


_GUARDS = {}
SLIVER_M2 = 100.0   # a piece a split cuts off that is smaller than this (m²) is not a precinct: joined back
SLIVER_THIN_M = 1.0  # ... nor one thinner than this on average (2 x area / perimeter, in metres)
OWN_COMMAND = "COMELEC Cagayan QGIS"   # the add-on's own edit commands (text starts so): their pieces are meant
LAST_REJOIN = []     # the last slivers joined back: [{"m2", "to"}] (the tests read it)


def _gpkg(layer):
    return layer.source().split("|")[0]


def _empty(value):
    # A split part's cleared fields hold QgsUnsetAttributeValue until saved (QGIS 3.28+).
    return type(value).__name__ == "QgsUnsetAttributeValue" or _txt(value) == ""


def fill_from_pop(layer, fid, feat, values):
    """Write POP values (voters, spin-offs, cluster, voting center) into the fields that are still empty. True when
    a field was written."""
    wrote = False
    for name, value in values.items():
        idx = layer.fields().indexOf(name)
        if idx >= 0 and _empty(feat[name]):
            layer.changeAttributeValue(fid, idx, value)
            wrote = True
    return wrote


def attach_number_guard(layer):
    """Give every NEW precinct a free number, counting unsaved edits too.

    With a POP in the workspace (Import POP), the new piece takes the next unused POP number of
    its own barangay (Linao East 0210A -> 0211A, 0212A ...) and that precinct's POP data.
    Without one, or once the barangay's POP numbers are used up, it takes the lowest free number
    inside its own barangay's range (between the barangay's lowest and highest number: a number
    freed by a merge), else the next number in the city/municipality. Free means no precinct of
    the town has it, unsaved ones included; with a POP, also not a POP number of another barangay.
    The form default is computed from saved data, so several splits before saving could repeat a
    number; this hook also fixes such repeats as they happen. An edit step in which it numbered a new
    precinct is then recorded again, in an order QGIS's Redo can put back (_reorder).
    """
    if layer.id() in _GUARDS:
        return
    idx = layer.fields().indexOf("PRC_NO")
    saving = []
    cmd = {"on": False, "nested": False}   # the edit command under way (QGIS's split): its new pieces, changed shapes
    rebuilding = []           # set while a split is made again without its slivers (_rejoin)
    hold = []                 # set while _rejoin runs: it makes its own step one QGIS can redo at its end (settle)
    quiet = []                # set while this guard records a step again (_reorder): every hook keeps still
    buf = layer.editBuffer()
    seen = [min([0, *buf.addedFeatures()]) if buf is not None else 0]   # the lowest new-precinct id seen (on_added)
    da = QgsDistanceArea()
    da.setSourceCrs(layer.crs(), QgsProject.instance().transformContext())
    da.setEllipsoid("WGS84")

    def is_sliver(g):
        m2 = da.measureArea(g)
        per = da.measurePerimeter(g)
        return m2 < SLIVER_M2 or (per > 0 and 2.0 * m2 / per < SLIVER_THIN_M)

    def started(text):
        if quiet:
            return
        cmd.update(on=not str(text).startswith(OWN_COMMAND), text=str(text), pieces=[], slivers=[], changed={},
                   nested=False, fields=_field_ops(layer))
        buf = layer.editBuffer() if cmd["on"] else None
        # the unsaved shapes as they are before this command (the saved ones are read from the file when needed):
        # own_slivers tells the precinct the split cut by them
        cmd["was"] = {} if buf is None else {**{fid: QgsGeometry(f.geometry()) for fid, f in
                                                buf.addedFeatures().items() if f.hasGeometry()},
                                             **{fid: QgsGeometry(g) for fid, g in buf.changedGeometries().items()}}

    def was(fid):
        """A precinct's shape before the command under way: unsaved (kept by started), else as saved."""
        g = cmd.get("was", {}).get(fid)
        if g is None and fid >= 0:
            f = next(layer.dataProvider().getFeatures(QgsFeatureRequest(fid)), None)
            g = QgsGeometry(f.geometry()) if f is not None and f.hasGeometry() else None
        return g

    def inside(piece, before):
        try:
            return before.intersection(piece).area() >= 0.9 * piece.area()
        except Exception:  # noqa: BLE001 - a shape GEOS cannot read is not taken
            return False

    def changed(fid, geom):
        if cmd["on"] and not rebuilding and not quiet:
            cmd["changed"][fid] = QgsGeometry(geom)

    def own_slivers():
        """QGIS keeps one part of a cut precinct as the precinct itself: the first part GEOS gives, which is not always
        the largest (QGIS 3.34 gave a hook's sliver first, so the precinct kept the sliver and both real halves came
        as new pieces). A precinct left with only a sliver takes its largest new piece instead, and the sliver is
        joined back like the others. Only the precinct the split cut (smaller after it), and only pieces that lie in
        its shape from before: topological editing also adds corners to a neighbour, which may be small and carry the
        same number (review7 Low)."""
        for fid, g in list(cmd["changed"].items()):
            if not is_sliver(g):
                continue
            no = _txt(layer.getFeature(fid)["PRC_NO"]).upper()
            before = was(fid)
            if before is not None and not before.area() > g.area() * (1 + 1e-9):
                continue                       # not cut: a neighbour given a corner, its land as it was
            mine = [p for p in cmd["pieces"] if no and p["from"] == no
                    and (before is None or inside(p["geom"], before))]
            if not mine:
                continue
            big = max(mine, key=lambda p: da.measureArea(p["geom"]))
            cmd["pieces"].remove(big)
            cmd["changed"][fid] = QgsGeometry(big["geom"])
            cmd["slivers"].append({"from": no, "attrs": big["attrs"], "geom": QgsGeometry(g), "m2": da.measureArea(g)})

    def ended():
        if quiet:
            return
        if cmd["on"] and not rebuilding and cmd["changed"] and cmd["pieces"]:
            own_slivers()
        state = None
        if cmd["on"] and not rebuilding and cmd["slivers"]:
            state = {k: cmd[k] for k in ("text", "pieces", "slivers", "changed")}
        cmd["on"] = False
        if hold:
            return              # _rejoin's own step: _rejoin settles it once it has read its new pieces
        if settle() and state is not None:
            state.update(index=layer.undoStack().index(), hold=hold, settle=settle)
            QTimer.singleShot(0, lambda: _rejoin(layer, state, rebuilding))

    def settle():
        """After an edit step in which this guard numbered new precincts: record it again, so that QGIS can redo it
        (_reorder). False when that went wrong and the step was taken back."""
        if not cmd.get("nested") or quiet:
            return True
        cmd["nested"] = False
        return _reorder(layer, cmd.get("text", ""), cmd.get("fields"), quiet) != "lost"

    def put(fid, number):
        """A new precinct's number. This runs while QGIS adds the precinct, so QGIS keeps the change in the edit step
        before the precinct itself: settle puts the step in an order QGIS can redo."""
        layer.changeAttributeValue(fid, idx, number)
        cmd["nested"] = True

    def on_added(fid):
        # Only NEW, unsaved precincts (negative ids). Saving announces each saved precinct again under its
        # permanent id, and undoing a deletion re-adds one: those keep their numbers.
        if fid >= 0 or saving:
            return
        known = fid >= seen[0]
        seen[0] = min(seen[0], fid)
        if quiet or known or layer.undoStack().canRedo():
            # This guard recording a step again (_reorder: the precinct comes with its number), or a new precinct
            # coming back: QGIS's Redo (Ctrl+Shift+Z, the panel's Redo) or the Undo of its deletion. QGIS counts new
            # ids down and never gives one twice, so an id that is not below every id seen is a precinct seen before:
            # it comes back with the number this guard gave it. Changing it during a Redo would edit the layer in the
            # middle of the Redo, which closed QGIS (found 18 Dec 2026). An edit step clears what Redo could put back,
            # so canRedo() is false while QGIS's tools add precincts.
            return
        feat = layer.getFeature(fid)
        no = _txt(feat["PRC_NO"]).upper()
        if cmd["on"] and not rebuilding and feat.hasGeometry():
            # A split (QGIS changes the precinct it cuts, then adds the new pieces): a piece it cut off by accident
            # (the line crossed the boundary twice, or hooked back) is not a precinct. It gets no number; once the
            # split ends it is joined back to the precinct beside it (_rejoin). "from": the number QGIS gave it.
            piece = {"from": no, "attrs": feat.attributes(), "geom": QgsGeometry(feat.geometry())}
            if cmd["changed"] and is_sliver(feat.geometry()):
                cmd["slivers"].append({**piece, "m2": da.measureArea(feat.geometry())})
                return
            cmd["pieces"].append(piece)
        if no and not MOTHER.match(no):
            return  # IP or hand-typed special number: leave it to the checker
        key = brgy_key(feat)
        used, own = {}, set()          # every other precinct's number (-> its barangays); the piece's barangay's
        for f in layer.getFeatures():
            if f.id() == fid:
                continue
            m = mother_number(f["PRC_NO"])
            if m is not None:
                k = brgy_key(f)
                used.setdefault(m, set()).add(k)
                if k == key:
                    own.add(m)
        others = set(used)
        pop = pop_table.load(_gpkg(layer))
        nums = pop.numbers(key) if pop else []
        if nums:
            n = mother_number(no)
            if n is not None and n in nums and n not in others:
                if fill_from_pop(layer, fid, feat, pop.values(no)):
                    cmd["nested"] = True
                return
            free = pop.free(key, others)
            if free:
                put(fid, free)
                fill_from_pop(layer, fid, layer.getFeature(fid), pop.values(free))
                return
        n = mother_number(no)
        own |= set(nums)
        if n is not None and own and min(own) <= n <= max(own) and _free(n, used, key, pop):
            return  # already a free number inside its barangay's range (typed in the form): keep it
        g = gap(own, used, key, pop)
        if g is not None:
            put(fid, f"{g:04d}A")
            return
        if pop:
            # Beyond the POP: never take a number the POP gives to another barangay.
            if n is None or n in others or pop.owner(n) not in (None, key):
                put(fid, f"{max(others | {pop.top()}) + 1:04d}A")
        elif not no or n in others:
            put(fid, f"{(max(others) + 1) if others else 1:04d}A")

    layer.featureAdded.connect(on_added)
    layer.editCommandStarted.connect(started)
    layer.editCommandEnded.connect(ended)
    layer.editCommandDestroyed.connect(lambda: cmd.update(on=False, nested=False))
    layer.geometryChanged.connect(changed)
    layer.beforeCommitChanges.connect(lambda *_: saving.append(True))
    layer.afterCommitChanges.connect(saving.clear)
    layer.afterRollBack.connect(saving.clear)
    layer.willBeDeleted.connect(lambda lid=layer.id(): _GUARDS.pop(lid, None))
    _GUARDS[layer.id()] = on_added


def _rejoin(layer, state, rebuilding):
    """Make a split again without the slivers it cut off by accident: QGIS's split is undone, then its shapes are
    put back, each sliver joined to the piece of the cut precinct it shares the longest boundary with (else the
    nearest),
    and its real new pieces added again, so they take the right numbers (the number guard). One edit command with
    the split's own name: one Undo reverses it all. Nothing is done if anything happened after the split."""
    stack = layer.undoStack()
    if (not layer.isEditable() or stack.index() != state["index"] or rebuilding or stack.index() <= 0
            or stack.command(stack.index() - 1).text() != state["text"]):
        return
    idx = layer.fields().indexOf("PRC_NO")
    pk = set(layer.primaryKeyAttributes())
    hold = state.get("hold", [])
    rebuilding.append(True)
    hold.append(True)          # the guard leaves this step to the end of this function (settle, below)
    begun = False
    try:
        layer.undoStack().undo()                                   # the split as QGIS made it
        geoms = dict(state["changed"])                             # fid -> its shape after the split
        pieces = [dict(p) for p in state["pieces"]]
        # the precincts the split cut: smaller after it (topological editing also adds corners to neighbours)
        cut = [fid for fid, g in geoms.items() if g.area() < layer.getFeature(fid).geometry().area() * (1 - 1e-9)]

        def outline_along(g, other):
            return g.convertToType(QgsWkbTypes.GeometryType.LineGeometry, True).intersection(
                other.buffer(1e-7, 2)).length()                     # about 1 cm in degrees: they touch
        for sl in state["slivers"]:
            # back into the land it was cut from: the precinct the split cut or one of its new pieces (never a
            # neighbour, so no land changes precinct or barangay), the one sharing the longest boundary, else nearest
            g = sl["geom"]
            mine = [("fid", fid, geoms[fid]) for fid in cut] + [("piece", i, p["geom"]) for i, p in enumerate(pieces)]
            best = max(mine, key=lambda c: outline_along(g, c[2]), default=None)
            if best is None or outline_along(g, best[2]) <= 0:
                best = min(mine, key=lambda c: c[2].distance(g), default=None)
            if best is None:
                continue
            joined = QgsGeometry(best[2]).combine(g)
            if best[0] == "fid":
                geoms[best[1]] = joined
            else:
                pieces[best[1]]["geom"] = joined
            sl["to"] = best[:2]
        layer.beginEditCommand(state["text"])
        begun = True
        for fid, g in geoms.items():
            layer.changeGeometry(fid, g)
        feats, added = [], []
        layer.featureAdded.connect(added.append)
        for p in pieces:   # as QGIS's split made them, with the number it gave them: the guard numbers them again
            attrs = {i: v for i, v in enumerate(p["attrs"]) if i not in pk and not _empty(v)}
            attrs[idx] = p["from"]
            feats.append(QgsVectorLayerUtils.createFeature(layer, p["geom"], attrs))
        rebuilding.clear()                                         # the guard numbers the pieces added again
        try:
            layer.addFeatures(feats)
        finally:
            layer.featureAdded.disconnect(added.append)
        layer.endEditCommand()
        begun = False
    except Exception as exc:  # noqa: BLE001 - never half a split, never a Python error window
        rebuilding.clear()
        if begun:
            layer.destroyEditCommand()     # back to before the split: it is drawn again
            what = "The split was taken back: draw it again."
        else:
            # the split as QGIS made it, sliver included (recorded again by the guard first: QGIS can redo it)
            layer.undoStack().redo()
            what = "The split stays as QGIS made it: 4 Check will show the sliver."
        _tell(f"A sliver the split line cut off could not be joined back ({exc}). {what}", warn=True)
        return
    finally:
        rebuilding.clear()
        hold.clear()
    LAST_REJOIN[:] = []
    for sl in state["slivers"]:
        kind, i = sl.get("to", (None, None))
        fid = i if kind == "fid" else (added[i] if kind == "piece" and i < len(added) else None)
        LAST_REJOIN.append({"m2": round(sl["m2"], 1), "to": _txt(layer.getFeature(fid)["PRC_NO"]) if fid is not None
                            else ""})
    if state.get("settle") is not None:
        state["settle"]()      # the guard numbered the pieces again in this step: recorded again, QGIS can redo it
    text = "; ".join(f"{r['m2']:g} m² joined back to {r['to'] or 'the precinct beside it'}" for r in LAST_REJOIN)
    _tell(f"The split line also cut off a sliver (it crossed the boundary twice, or hooked back): {text}. A sliver is "
          "not a precinct.")


def _tell(text, warn=False):
    """A line in QGIS's message bar (none in a script without QGIS's window)."""
    try:
        from qgis.utils import iface
        if iface is not None:
            bar = iface.messageBar()
            (bar.pushWarning if warn else bar.pushInfo)("COMELEC Cagayan QGIS", bar_text(text))
    except Exception:  # noqa: BLE001 - the message helps; the work is done
        pass   # nosec B110


# --------------------------------------------------------------------------- QGIS's Redo of a numbered precinct

def _reorder(layer, text, fields, quiet):
    """Record the edit step that just ended again, so that QGIS's Redo can put it back.

    The number guard numbers a new precinct while QGIS adds it (featureAdded), so QGIS keeps the number change in the
    step before the precinct itself. QGIS's Undo of such a step works, but its Redo changes a precinct that is not
    there yet, and QGIS closes: QgsVectorLayerUndoCommandChangeAttribute::redo checks for the precinct only with a
    debug-build assert, while its undo checks it (qgis/QGIS#23243). Found 18 Dec 2026, in QGIS 4.4.0. So the step is
    undone and made again as one edit step with the same name: the same edits, the new precincts last, each with its
    number and POP values already in it. The new precincts get new ids.

    Returns "done"; "skipped" when the step is not the layer's newest or changed fields (nothing is changed then);
    or "lost" when it went wrong part-way: the step is then taken back, nothing is left to redo, and the user is
    told."""
    stack = layer.undoStack()
    try:
        if (not layer.isEditable() or stack.index() <= 0 or stack.index() != stack.count()
                or stack.command(stack.index() - 1).text() != text or fields is None or _field_ops(layer) != fields):
            return "skipped"
    except RuntimeError:          # the layer is gone
        return "skipped"
    quiet.append(True)
    undone = begun = False
    try:
        after = _edits(layer)
        stack.undo()              # safe: QGIS's Undo checks for the precinct
        undone = True
        before = _edits(layer)
        layer.beginEditCommand(text)
        begun = True
        _replay(layer, before, after)
        layer.endEditCommand()
        begun = False
    except Exception as exc:  # noqa: BLE001 - never half a step, never one QGIS cannot redo
        if begun:
            layer.destroyEditCommand()      # back to before the step, with nothing to redo
        elif undone:
            drop_redo(stack)                # the step as QGIS recorded it must never be redone
        if not undone:
            log_warning(f"'{text}' could not be made ready for Redo ({exc}): it stays as QGIS made it.")
            return "skipped"
        _tell(f"COMELEC Cagayan QGIS could not keep your last edit ({text}) ready for Redo ({exc}), so it was taken "
              "back. Please do it again.", warn=True)
        return "lost"
    finally:
        quiet.clear()
    if not _alike(_edits(layer), after):
        log_warning(f"'{text}' was recorded again for Redo, but its edits differ from QGIS's own.")
    return "done"


def _field_ops(layer):
    """The layer's fields and the added and deleted ones among its unsaved edits: an edit step that changes them is
    not recorded again (_reorder). None when the layer is not being edited. Never raises: it runs in a hook."""
    try:
        buf = layer.editBuffer()
        if buf is None:
            return None
        return (layer.fields().names(), [f.name() for f in buf.addedAttributes()], sorted(buf.deletedAttributeIds()))
    except Exception:  # noqa: BLE001 - then the step is not recorded again: it stays as QGIS made it
        return None


def _edits(layer):
    """A copy of the layer's unsaved feature edits: what an edit step did is the difference of two of these."""
    buf = layer.editBuffer()
    return {"added": {fid: QgsFeature(f) for fid, f in buf.addedFeatures().items()},
            "geoms": {fid: QgsGeometry(g) for fid, g in buf.changedGeometries().items()},
            "attrs": {fid: dict(vals) for fid, vals in buf.changedAttributeValues().items()},
            "deleted": set(buf.deletedFeatureIds())}


def _wkb(g):
    return g.asWkb().data() if g is not None and not g.isNull() else b""


def _same(a, b):
    """Two field values alike (NULL, QgsUnsetAttributeValue and Qt dates included). When unsure: not alike."""
    if type(a) is not type(b):
        return False
    try:
        return bool(a == b) or repr(a) == repr(b)
    except Exception:  # noqa: BLE001 - a value that cannot be compared is written again
        return False


def _replay(layer, before, after):
    """Make the edits `after` has and `before` lacks (_reorder), inside the edit step under way: deletions, changed
    shapes and fields, then each new feature, added whole as in `after`, in the order QGIS added them."""
    def ok(done, what):
        if not done:
            raise RuntimeError(f"QGIS refused to {what}")
    kept = set(before["added"]) & set(after["added"])
    for fid in sorted((after["deleted"] - before["deleted"]) | (set(before["added"]) - kept)):
        ok(layer.deleteFeature(fid), f"delete feature {fid}")
    for fid, g in after["geoms"].items():
        if fid not in before["geoms"] or _wkb(before["geoms"][fid]) != _wkb(g):
            ok(layer.changeGeometry(fid, QgsGeometry(g), True), f"change the shape of feature {fid}")
    for fid, vals in after["attrs"].items():
        was = before["attrs"].get(fid, {})
        for i, v in vals.items():
            if i not in was or not _same(was[i], v):
                ok(layer.changeAttributeValue(fid, i, v, skipDefaultValues=True), f"change field {i} of feature {fid}")
    for fid in kept:
        a, b = before["added"][fid], after["added"][fid]
        if _wkb(a.geometry()) != _wkb(b.geometry()):
            ok(layer.changeGeometry(fid, QgsGeometry(b.geometry()), True), f"change the shape of feature {fid}")
        for i, (x, y) in enumerate(zip(a.attributes(), b.attributes())):
            if not _same(x, y):
                ok(layer.changeAttributeValue(fid, i, y, skipDefaultValues=True), f"change field {i} of feature {fid}")
    for fid in sorted(set(after["added"]) - kept, reverse=True):     # QGIS counts new ids down
        ok(layer.addFeature(QgsFeature(after["added"][fid])), "add a feature")


def _alike(now, after):
    """The same unsaved edits, the features added in the step compared in the order they were added."""
    if now["deleted"] != after["deleted"] or set(now["geoms"]) != set(after["geoms"]) \
            or set(now["attrs"]) != set(after["attrs"]):
        return False
    if any(_wkb(g) != _wkb(now["geoms"][fid]) for fid, g in after["geoms"].items()):
        return False
    if any(set(vals) != set(now["attrs"][fid]) or not all(_same(v, now["attrs"][fid][i]) for i, v in vals.items())
           for fid, vals in after["attrs"].items()):
        return False
    kept = set(now["added"]) & set(after["added"])
    pairs = [(fid, fid) for fid in kept] + list(zip(sorted(set(now["added"]) - kept, reverse=True),
                                                     sorted(set(after["added"]) - kept, reverse=True)))
    if len(now["added"]) != len(after["added"]) or len(pairs) != len(after["added"]):
        return False
    return all(_wkb(now["added"][a].geometry()) == _wkb(after["added"][b].geometry())
               and len(now["added"][a].attributes()) == len(after["added"][b].attributes())
               and all(_same(x, y) for x, y in zip(now["added"][a].attributes(), after["added"][b].attributes()))
               for a, b in pairs)


def precincts_in_barangay(ws, brgy_feat):
    key = brgy_key(brgy_feat)
    return [f for f in ws.precincts.getFeatures() if brgy_key(f) == key]


def start_from_barangay(ws, brgy_feat):
    """Add one precinct covering the whole barangay, ready to be split.

    Splitting a copy of the barangay (instead of drawing precincts freehand) guarantees
    the precincts fill the barangay exactly: no gaps, no overlaps, no spill-over.
    """
    layer = ws.precincts
    if precincts_in_barangay(ws, brgy_feat):
        raise ValueError("This barangay already has precincts. Split them instead.")
    if not layer.isEditable():
        layer.startEditing()
    geom = QgsGeometry(brgy_feat.geometry())
    attrs = {layer.fields().indexOf(k): brgy_feat[k] for k in
             ("REG", "REG_CODE", "PROV", "PROV_CODE", "CITY_MUN", "CM_CODE", "DIST", "DIST_CODE",
              "BRGY", "BRGY_CODE") if layer.fields().indexOf(k) >= 0}
    pop = pop_table.load(_gpkg(layer))
    used = {mother_number(f["PRC_NO"]) for f in layer.getFeatures()}
    used.discard(None)
    no = ((pop.free(brgy_key(brgy_feat), used) or f"{max(used | {pop.top()}) + 1:04d}A") if pop
          else next_number(layer))
    attrs[layer.fields().indexOf("PRC_NO")] = no
    attrs[layer.fields().indexOf("PRC_TYPE")] = "Regular"
    for name, value in (pop.values(no) if pop else {}).items():
        if layer.fields().indexOf(name) >= 0:
            attrs[layer.fields().indexOf(name)] = value
    feat = QgsVectorLayerUtils.createFeature(layer, geom, attrs)
    layer.beginEditCommand("COMELEC Cagayan QGIS: start precincts from barangay")
    layer.addFeature(feat)
    layer.endEditCommand()
    return attrs[layer.fields().indexOf("PRC_NO")]


# --------------------------------------------------------------------------- renumbering

def barangay_order(ws):
    feats = list(ws.barangays.getFeatures())
    feats.sort(key=lambda f: (f["POP_ORDER"] if f["POP_ORDER"] not in (None, "") and str(f["POP_ORDER"]) != "NULL"
                              else 10 ** 6, _txt(f["BRGY"]).upper()))
    return feats


def propose_renumbering(ws):
    """Return a list of dicts: fid, brgy, old, new, old_spin, new_spin (only rows that change are flagged)."""
    by_brgy = {}
    for f in ws.precincts.getFeatures():
        if _txt(f["PRC_NO"]).upper().startswith(("IP", "SKI")):
            continue  # IP precincts follow Res. 11075 numbering; left as they are
        by_brgy.setdefault(brgy_key(f), []).append(f)

    plan, n = [], 0
    for b in barangay_order(ws):
        feats = by_brgy.pop(brgy_key(b), [])

        def sort_key(f):
            num = mother_number(f["PRC_NO"])
            c = f.geometry().pointOnSurface().asPoint() if not f.geometry().isEmpty() else None
            return (num is None, num or 0, -(c.y() if c else 0), c.x() if c else 0)

        for f in sorted(feats, key=sort_key):
            n += 1
            old = _txt(f["PRC_NO"]).upper()
            new = f"{n:04d}A"
            old_num = mother_number(old)
            spins = []
            for s in split_list(f["SPIN_OFFS"]):
                m = SPIN.match(s)
                spins.append(f"{n:04d}{m.group(2)}" if m and (old_num is None or int(m.group(1)) == old_num) else s)
            plan.append({"fid": f.id(), "brgy": _txt(f["BRGY"]), "old": old, "new": new,
                         "old_spin": _txt(f["SPIN_OFFS"]), "new_spin": ", ".join(spins),
                         "changed": old != new or _txt(f["SPIN_OFFS"]) != ", ".join(spins)})
    for feats in by_brgy.values():  # precincts outside every barangay: flagged, not renumbered
        for f in feats:
            plan.append({"fid": f.id(), "brgy": _txt(f["BRGY"]) or "(outside barangays)", "old": _txt(f["PRC_NO"]),
                         "new": _txt(f["PRC_NO"]), "old_spin": _txt(f["SPIN_OFFS"]),
                         "new_spin": _txt(f["SPIN_OFFS"]), "changed": False})
    return plan


def apply_renumbering(ws, plan):
    """The map's side only, in the layer's edit buffer. A workspace with a POP renumbers through
    quick.renumber_all, which also renumbers the POP table and saves both at once (one Undo step)."""
    layer = ws.precincts
    if not layer.isEditable():
        layer.startEditing()
    i_no, i_spin = layer.fields().indexOf("PRC_NO"), layer.fields().indexOf("SPIN_OFFS")
    layer.beginEditCommand("COMELEC Cagayan QGIS: renumber precincts (Res. 24-0354)")
    for row in plan:
        if row["changed"]:
            layer.changeAttributeValue(row["fid"], i_no, row["new"])
            layer.changeAttributeValue(row["fid"], i_spin, row["new_spin"] or None)
    layer.endEditCommand()
    return sum(1 for r in plan if r["changed"])


def pop_undrawn(ws, pop=None):
    """The POP numbers that still have their own voters (not merged away) and that no precinct has on the map yet,
    sorted. Renumbering waits until there are none: numbering only the drawn precincts consecutively would give them
    numbers the POP gives to precincts still to draw."""
    pop = pop if pop is not None else pop_table.load(ws.gpkg)
    drawn = {_txt(f["PRC_NO"]).upper() for f in ws.precincts.getFeatures()}
    return sorted(no for no, r in pop.rows.items() if MOTHER.match(no) and not r.get("MERGED_INTO")
                  and no.upper() not in drawn)


def renumbered_pop(rows, plan):
    """The POP rows after a renumbering `plan` (propose_renumbering): each row takes its precinct's new number and
    spin-offs. Rows of merged-away numbers (MERGED_INTO) are dropped: consecutive numbers close every gap, so those
    numbers no longer exist (one could otherwise share a number with a renumbered precinct). The same rule as the
    Claude Code skill's renumber_all."""
    remap = {r["old"]: (r["new"], r["new_spin"]) for r in plan if r["changed"]}
    out = []
    for r in rows:
        if r.get("MERGED_INTO"):
            continue
        r = dict(r)
        old = _txt(r.get("PRC_NO")).upper()
        if old in remap:
            r["PRC_NO"], spin = remap[old]
            r["SPIN_OFFS"] = spin or None
        out.append(r)
    return out


# --------------------------------------------------------------------------- totals

def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _not_yet(f, row):
    """The values of `row` that feature `f` does not hold yet (a field its layer does not have is left out)."""
    def plain(v):
        return None if v is None or str(v) == "NULL" else v
    return {n: v for n, v in row.items() if f.fields().indexOf(n) >= 0 and plain(f[n]) != plain(v)}


def _write(layer, changes):
    """changes: {fid: {field_name: value}}; uses the edit buffer when the layer is being edited."""
    idx = {n: layer.fields().indexOf(n) for row in changes.values() for n in row}
    if layer.isEditable() and not changes:
        return                                   # no empty step for Undo to find
    if layer.isEditable():
        layer.beginEditCommand("COMELEC Cagayan QGIS: update totals")
        for fid, row in changes.items():
            for name, value in row.items():
                layer.changeAttributeValue(fid, idx[name], value)
        layer.endEditCommand()
    else:
        layer.dataProvider().changeAttributeValues(
            {fid: {idx[n]: v for n, v in row.items()} for fid, row in changes.items()})
        layer.reload()
    layer.triggerRepaint()


def recompute_totals(ws, save=False, project=None):
    """Fill the manual's count fields (TOT_PRC, TOT_M_PRC, ...) from the precinct polygons.
    project: where the form's voting-center list and variables go (default: the open project; Start all passes its
    own private project so a town made in the background never touches the EO's project).
    A voting center counts the precincts that vote there, from any barangay of the EO's area (voting_centers.py); a
    barangay's TOT_VC is the number of voting centers its precincts vote at, wherever they stand, and VC_1 the one
    most of them use. A spin-off that votes at another school (the POP) counts there, with its POP voters.
    Only the counts that changed are written: Run checks and the atlas count again too, and with a layer open for
    editing that must not leave "Unsaved changes" when nothing changed.
    save=True (a command or its Undo, which save themselves): totals written into a layer being edited (barangays,
    voting centers) are saved too, so no unsaved "update totals" step is left for the panel's Undo to find."""
    from . import voting_centers as VC
    cat = VC.Catalog(ws)
    zero = {"m": 0, "d": 0, "male": 0, "female": 0, "rv": 0}
    per_brgy, per_vc = {}, {}

    def at(name, key):   # the voting center's tally: its point's fid, else its name (POP name with no point)
        state, p = cat.resolve(name, key)
        return per_vc.setdefault(p["fid"] if state == "ok" else VC.norm(name), dict(zero))

    for f in ws.precincts.getFeatures():
        if not _txt(f["PRC_NO"]):
            continue
        spins = len(split_list(f["SPIN_OFFS"]))
        cps = set(split_list(f["CP_NO"]))
        key = brgy_key(f)
        b = per_brgy.setdefault(key, {"m": 0, "d": 0, "cps": set(), "male": 0, "female": 0, "rv": 0, "vcs": {}})
        b["m"] += 1
        b["d"] += spins
        b["cps"] |= cps
        b["male"] += _int(f["MALE_REG"])
        b["female"] += _int(f["FEMALE_REG"])
        b["rv"] += _int(f["TOT_RV"])
        vc = _txt(f["VC_NAME"])
        if vc:
            v = at(vc, key)
            v["m"] += 1
            v["d"] += spins
            v["male"] += _int(f["MALE_REG"])
            v["female"] += _int(f["FEMALE_REG"])
            v["rv"] += _int(f["TOT_RV"])
            spelled, uses = b["vcs"].get(VC.norm(vc), (vc, 0))
            b["vcs"][VC.norm(vc)] = (spelled, uses + 1)
            for spin, d in cat.spins(f["PRC_NO"]).items():   # a spin-off voting elsewhere counts there
                if spin in split_list(f["SPIN_OFFS"]):
                    o = at(d["vc"], key)
                    o["d"] += 1
                    v["d"] -= 1
                    moved = _int(d.get("rv"))
                    o["rv"] += moved
                    v["rv"] -= min(moved, v["rv"])
                    b["vcs"].setdefault(VC.norm(d["vc"]), (d["vc"], 0))

    vc_changes, stands = {}, {}
    for f in ws.voting_centers.getFeatures():
        if _txt(f["VC_NAME"]):
            stands.setdefault(brgy_key(f), set()).add(_txt(f["VC_NAME"]))
        v = per_vc.get(f.id(), zero)
        vc_changes[f.id()] = _not_yet(f, {"TOT_M_PRC": v["m"], "TOT_D_PRC": v["d"], "TOT_PRC": v["m"] + v["d"],
                                          "MALE_REG": v["male"], "FEMALE_REG": v["female"], "TOT_RV": v["rv"]})

    b_changes = {}
    for f in ws.barangays.getFeatures():
        b = per_brgy.get(brgy_key(f), {"m": 0, "d": 0, "cps": set(), "male": 0, "female": 0, "rv": 0, "vcs": {}})
        main = sorted(b["vcs"].values(), key=lambda x: (-x[1], VC.norm(x[0])))
        if not main:   # no precinct drawn (or none with a voting center) yet: the points that stand in it
            main = [(n, 0) for n in sorted(stands.get(brgy_key(f), ()), key=VC.norm)]
        b_changes[f.id()] = _not_yet(f, {"TOT_M_PRC": b["m"], "TOT_D_PRC": b["d"], "TOT_PRC": b["m"] + b["d"],
                                         "TOT_CPS": len(b["cps"]), "TOT_VC": len(main),
                                         "VC_1": main[0][0] if main else None,
                                         "MALE_REG": b["male"], "FEMALE_REG": b["female"], "TOT_RV": b["rv"]})
    if b_changes:
        _write(ws.barangays, {fid: row for fid, row in b_changes.items() if row})
    if vc_changes:
        _write(ws.voting_centers, {fid: row for fid, row in vc_changes.items() if row})
    if save:
        for layer in (ws.barangays, ws.voting_centers):
            if layer.isEditable() and layer.isModified():
                if not layer.commitChanges(False):
                    raise RuntimeError(f"Saving the totals failed: {'; '.join(layer.commitErrors())}")
                layer.reload()
    try:   # the form's voting center list and the POP's voting centers (project variables) follow
        VC.refresh(ws, project=project, catalog=cat)
    except Exception as exc:  # noqa: BLE001 - the list helps; the totals are what matter here
        from qgis.core import Qgis, QgsMessageLog
        QgsMessageLog.logMessage(log_text(f"The voting center list was not updated: {exc}"), "COMELEC Cagayan QGIS",
                                 Qgis.MessageLevel.Warning)
    return {"barangays": len(b_changes), "voting_centers": len(vc_changes)}


def progress(ws):
    """Numbers for the dock's progress line."""
    total = ws.barangays.featureCount()
    with_prc = {brgy_key(f) for f in ws.precincts.getFeatures()}
    done = sum(1 for b in ws.barangays.getFeatures() if brgy_key(b) in with_prc)
    req = QgsFeatureRequest().setNoAttributes() if hasattr(QgsFeatureRequest, "setNoAttributes") else QgsFeatureRequest()
    pop = pop_table.load(ws.gpkg)
    drawn = {(brgy_key(f), mother_number(f["PRC_NO"])) for f in ws.precincts.getFeatures()}
    return {"barangays": total, "barangays_done": done,
            "precincts": sum(1 for _ in ws.precincts.getFeatures(req)),
            "voting_centers": ws.voting_centers.featureCount(),
            "pop_precincts": sum(len(pop.active(k)) for k in pop.by_brgy),
            "pop_drawn": sum(1 for k in pop.by_brgy for n in pop.active(k) if (k, n) in drawn)}
