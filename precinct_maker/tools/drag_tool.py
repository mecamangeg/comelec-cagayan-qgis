# -*- coding: utf-8 -*-
"""COMELEC Cagayan QGIS - Drag a boundary (improvement plan item #7, phase 2)

Adapted from the LINZ Redistricting Plugin by North Road for the New Zealand Electoral Commission / LINZ
(https://github.com/north-road/qgis-redistricting-plugin, commit 7336a8ad06e55745a204557d679c39ada8e73ef8):

    LINZ Redistricting Plugin - Interactive Redistricting Tool
    (redistrict/gui/interactive_redistrict_tool.py: InteractiveRedistrictingTool,
    UniqueFeatureEdgeMatchCollectingFilter)
    __author__ = '(C) 2018 by Nyall Dawson'
    __date__ = '20/04/2018'
    __copyright__ = 'Copyright 2018, LINZ'

    LINZ Redistricting Plugin - Redistricting handler
    (redistrict/core/redistrict_handler.py: the edit-group pattern, begin/end/discard_edit_group)
    __author__ = '(C) 2018 by Nyall Dawson'
    __date__ = '30/04/2018'
    __copyright__ = 'Copyright 2018, LINZ'

    .. note:: This program is free software; you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation; either version 2 of the License, or
    (at your option) any later version.

Changed 2026-12-03 for COMELEC Cagayan QGIS (precinct_maker, then GPL-2.0-or-later, GPL-3.0-or-later with two
section 7 terms since 2026-12-07; the LINZ parts stay under their own notice above; by helper K for PES Michael
Camangeg): ported from QGIS 3 / PyQt5 to QGIS 4 / PyQt6 (qualified enums); the units are street blocks (blocks.py)
and the districts are precincts; press, drag and release instead of click, move and click; the edge is accepted only
where exactly two precincts of one barangay meet; a final (locked) precinct is refused before the drag starts; the
blocks passed are a preview (rubber bands) until release, then one quick.run step (one Undo, the lock check, the
checks, the change described); a live estimate by the cursor and in the message bar; the cursor shows the drag
direction; no sound.

  tool = DragBoundaryTool(canvas, ws, source="button", apply=..., offer=..., say=..., hint=..., status=..., stop=...)
        ws: the workspace, or a function returning the current one (the panel's ws is renewed on every refresh)
        apply(plan, source) -> result     carries out the move_blocks plan (the panel: _run_plan); default quick.run
        offer(precinct feature) -> bool   the barangay has no street blocks: ask to make them (True when made)
        say(text, level)                  a message for the EO ("info" / "warning")
        hint(text)                        the small label by the cursor ("" = the map mode's own words)
        status(text)                      the message bar line during a drag ("" = remove it)
        stop()                            leave the tool (Esc or right-click when no drag is under way)
  tool.boundary_at(map point) -> {...} or None      what the cursor is over (the tests call it)
  tool.cancel() -> bool                             Esc / right-click: drops the drag; True if one was under way
"""
import math

from qgis.core import QgsFeatureRequest, QgsGeometry, QgsPointLocator, QgsPointXY, QgsTolerance, QgsWkbTypes
from qgis.gui import QgsMapTool, QgsSnapIndicator
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QCursor

from .. import blocks as B
from .. import locks
from .. import precincts as P
from .. import preview as PV
from .. import quick as Q

SAMPLE_PX = 3            # while dragging, the path between two mouse positions is looked at every 3 pixels
DRAG_CURSORS = (Qt.CursorShape.SizeVerCursor, Qt.CursorShape.SizeFDiagCursor, Qt.CursorShape.SizeHorCursor,
                Qt.CursorShape.SizeBDiagCursor)   # two-way arrows across a horizontal, rising, upright, falling edge
LINE = QgsWkbTypes.GeometryType.LineGeometry


def _no(f):
    return B._no(f["PRC_NO"])


def _int(v):
    try:
        return None if v is None or str(v) in ("", "NULL") else int(v)
    except (TypeError, ValueError):
        return None


def _land(m2):
    ha = m2 / 10000.0
    return f"{ha:.2f} ha" if ha < 10 else f"{ha:,.1f} ha"


class UniqueFeatureEdgeMatchCollectingFilter(QgsPointLocator.MatchFilter):
    """
    A snapping filter which collects all nearby edges from unique
    features. Required because by default the snapper only returns
    a single match (the closest), yet we want to know ALL unique edges
    within the tolerance.
    """

    def __init__(self, tolerance):
        """
        Constructor for filter
        :param tolerance: maximum distance from cursor to edge allowed
        """
        super().__init__()
        self.matches = []
        self.tolerance = tolerance

    def acceptMatch(self, match):  # noqa: N802 - QgsPointLocator.MatchFilter override
        """
        Tests current match for validity, but also collects a list of unique
        matches
        :param match: snapping match candidate
        """
        if match.distance() > self.tolerance:
            return False

        # do we already have a match with this layer/feature combination?
        duplicate_matches = [m for m in self.matches if
                             m.layer() == match.layer() and m.featureId() == match.featureId()]
        if not duplicate_matches:
            # if not, record this match
            self.matches.append(match)

        # we always return True for valid matches, even if we consider them a duplicate
        # this allows the snapper to compare distances and always return the closest match
        return True

    def get_matches(self):
        """
        Returns the full list of unique layer/feature matches
        """
        return self.matches


class DragGroup:
    """The edit group of one drag (the redistricting handler's begin_edit_group / assign_district / end_edit_group /
    discard_edit_group). The NZ handler pushed each change into the layer's edit buffer at once; here the blocks the
    cursor passes are only collected and drawn (orange, as the preview draws land that moves), and end_edit_group()
    turns them into ONE move_blocks plan: quick.run then saves the barangay for Undo, checks the locks, moves the
    blocks, rebuilds both precincts, describes and checks. discard_edit_group() forgets them: nothing was written."""

    def __init__(self, ws, canvas, boundary, index, ratio):
        self.ws, self.boundary, self.index, self.ratio = ws, boundary, index, ratio
        self.a, self.b = boundary["numbers"]
        self.message = ""
        self.blocks = {}                 # fid -> block feature, in the order the cursor passed them
        self.m2 = {}                     # fid -> its land in m²
        self.target = self.donor = None  # known once the cursor enters the first block
        self.left = 0                    # the donor's blocks not moved (it keeps at least one)
        self.note = ""
        self._tr = B._tr(ws)
        self.view = PV.Preview(canvas, B.layer(ws) or ws.precincts)

    def begin_edit_group(self, message):
        """Begins a batch of block moves (nothing is written until end_edit_group)."""
        self.message = message
        line = self.boundary.get("line")
        if line is not None and not line.isEmpty():
            self.view._band(line, PV.CYAN, 3)            # the boundary being dragged

    def pass_over(self, point):
        """The cursor is over `point` (layer CRS): the block there changes side when it belongs to the donor. The
        first block entered decides the direction (NZ: the district other than the first block's). True if a block
        changed side."""
        blk = self.index.at(point)
        if blk is None or blk.id() in self.blocks:
            return False
        prc = _no(blk)
        if self.target is None:
            if prc not in (self.a, self.b):
                return False
            self.donor = prc
            self.target = self.b if prc == self.a else self.a
            self.left = sum(1 for f in self.index.features.values() if _no(f) == prc)
        if prc != self.donor:
            return False
        if self.left <= 1:
            self.note = (f"{self.donor} keeps its last street block: to join it to {self.target}, use Merge "
                         "precincts.")
            return False
        self.assign_district(blk)
        return True

    def assign_district(self, blk):
        """One block goes to the target, in the preview only."""
        self.blocks[blk.id()] = blk
        self.m2[blk.id()] = B._m(blk.geometry(), self._tr).area()
        self.left -= 1
        self.view._band(blk.geometry(), PV.ORANGE, 2, fill=PV.ORANGE_FILL)

    def ids(self):
        return sorted(int(f["BLOCK_ID"]) for f in self.blocks.values())

    def houses(self):
        """Houses in the blocks passed; None when a block's houses are not known."""
        hs = [_int(f["HOUSES"]) for f in self.blocks.values()]
        return None if not hs or any(h is None for h in hs) else sum(hs)

    def estimate(self):
        """(label by the cursor, message bar line): '0213A ← 3 blocks, 41 houses (≈ 80 voters)'; with no houses
        known, the land instead: '0213A ← 3 blocks, 1.20 ha'."""
        n = len(self.blocks)
        if not n:
            return "", ""
        what = f"{n} block{'s' if n != 1 else ''}"
        h = self.houses()
        v = round(h * self.ratio) if h is not None and self.ratio else None
        if h is None:
            rest = _land(sum(self.m2.values()))
        else:
            rest = f"{h:,} house{'s' if h != 1 else ''}" + (f" (≈ {v:,} voters)" if v is not None else "")
        label = f"{self.target} ← {what}, {rest}"
        line = f"{self.target} ← {what} from {self.donor}, {rest}."
        pop = self.boundary.get("voters") or {}
        if v is not None and pop.get(self.target) is not None and pop.get(self.donor) is not None:
            t, d = pop[self.target], pop[self.donor]
            line += (f" Voters, estimate: {self.target} {t:,} → ≈ {t + v:,}, {self.donor} {d:,} → ≈ "
                     f"{max(d - v, 0):,}.")
        line += " Release to apply; right-click or Esc cancels."
        if self.note:
            line += " " + self.note
        return label, line

    def end_edit_group(self):
        """Ends the batch: the move_blocks plan (one Undo step when run), or None when no block changed side."""
        if not self.blocks:
            return None
        to = self.boundary["features"][self.target]
        return Q.plan_for(self.ws, "move_blocks", block_ids=self.ids(), to=to)

    def discard_edit_group(self):
        """Ends the batch, discarding the changes: only the drawing goes (nothing was written)."""
        self.blocks, self.m2 = {}, {}
        self.view.clear()


class DragBoundaryTool(QgsMapTool):
    """
    A map tool for dragging the boundary between two precincts of a barangay built from street blocks: hover the
    boundary (the cursor becomes a two-way arrow only where exactly two precincts of one barangay meet), press, drag
    into the neighbour (each block passed changes side, drawn in orange), release to apply as one Undo step.
    Right-click or Esc cancels with no change.
    """

    def __init__(self, canvas, ws, source="button", apply=None, offer=None, say=None, hint=None, status=None,
                 stop=None):
        """
        Constructor for map tool
        :param canvas: linked map canvas
        :param ws: the workspace, or a function that returns the current one
        :param source: who started it, for History ("button": Fine-tune's More; "menu": the right-click menu)
        """
        super().__init__(canvas)
        self._ws = ws
        self.source = source
        self._apply, self._offer, self._say = apply, offer, say
        self._hint, self._status, self._stop = hint, status, stop

        self.snap_indicator = QgsSnapIndicator(self.canvas())

        self.is_active = False
        self.boundary = None        # what the cursor is over (hovering), or the boundary being dragged
        self.group = None
        self.click_point = None
        self.last_point = None
        self.final = set()
        self.text = ""              # the label by the cursor now
        self.line = ""              # the message bar line now
        self.result = None          # the last move done (quick.run's result)
        self._uses, self._index, self._ratio = {}, {}, {}
        self._hint_now = None
        self.cursor_shape = None
        self._set_cursor(Qt.CursorShape.ArrowCursor)

    # ------------------------------------------------------------------ the workspace
    @property
    def ws(self):
        return self._ws() if callable(self._ws) else self._ws

    @property
    def layer(self):
        return self.ws.precincts

    def _ready(self):
        """A workspace with its precincts map (the project may have been closed while the tool is on)."""
        try:
            ws = self.ws
            return ws is not None and ws.precincts is not None and ws.precincts.isValid()
        except (AttributeError, RuntimeError):
            return False

    def _warm(self):
        """Build the snapping index now (when the tool starts, after a move), not at the next hover."""
        try:
            self.canvas().snappingUtils().locatorForLayer(self.layer).init()
        except Exception:  # noqa: BLE001 - it is built at the next hover instead
            pass   # nosec B110

    def _uses_blocks(self, key, fresh=False):
        if fresh or key not in self._uses:
            self._uses[key] = B.uses_blocks(self.ws, key)
        return self._uses[key]

    def _block_index(self, key):
        if key not in self._index:
            self._index[key] = B.BlockIndex(self.ws, key)
        return self._index[key]

    def _voters_per_house(self, key):
        """The barangay's POP voters per house (all its precincts' voters / all its blocks' houses), or None when
        the houses of its blocks are not known."""
        if key not in self._ratio:
            houses = [_int(f["HOUSES"]) for f in self._block_index(key).features.values()]
            voters = sum(_int(f["TOT_RV"]) or 0 for f in self.ws.precincts.getFeatures(self._attrs())
                         if P.brgy_key(f) == key)
            known = houses and all(h is not None for h in houses) and sum(houses) > 0 and voters > 0
            self._ratio[key] = voters / sum(houses) if known else None
        return self._ratio[key]

    def _attrs(self):
        from ..compat import no_geometry_flag
        return QgsFeatureRequest().setFlags(no_geometry_flag()).setSubsetOfAttributes(
            ["PRC_NO", "BRGY", "BRGY_CODE", "TOT_RV"], self.layer.fields())

    # ------------------------------------------------------------------ snapping (as the NZ tool)
    def get_district_boundary_matches(self, point):
        """
        Returns a list of snapping matches corresponding to boundaries
        between existing districts (here: precincts), and the closest one
        :param point: map point to snap from
        """

        # use QGIS cursor tolerance setting
        tolerance = QgsTolerance.vertexSearchRadius(self.canvas().mapSettings())

        # collect matching edges
        locator = self.canvas().snappingUtils().locatorForLayer(self.layer)
        match_filter = UniqueFeatureEdgeMatchCollectingFilter(tolerance)
        best = locator.nearestEdge(point, tolerance, match_filter)
        return match_filter.get_matches(), best

    def boundary_at(self, point):
        """The boundary under the cursor (map CRS point) when exactly two precincts of one barangay meet there:
        {"numbers": (a, b), "key", "brgy", "match"}; None anywhere else (inside a precinct, the barangay's outer edge,
        a corner where three precincts meet)."""
        matches, best = self.get_district_boundary_matches(point)
        if len(matches) != 2:
            return None
        req = self._attrs().setFilterFids([m.featureId() for m in matches])
        feats = sorted(self.layer.getFeatures(req), key=_no)
        if len(feats) != 2:
            return None
        a, b = feats
        if P.brgy_key(a) != P.brgy_key(b) or not _no(a) or not _no(b) or _no(a) == _no(b):
            return None
        return {"numbers": (_no(a), _no(b)), "key": P.brgy_key(a), "brgy": P._txt(a["BRGY"]),
                "fids": (a.id(), b.id()), "match": best if best.isValid() else matches[0]}

    def _state(self, b):
        hit = sorted(set(b["numbers"]) & self.final)
        if hit:
            return "final", locks.message(hit)
        if not self._uses_blocks(b["key"]):
            return "no_blocks", (f"{b['brgy']} does not use street blocks yet: press here to make them first "
                                 "(dragging moves whole street blocks)")
        return "ok", f"Boundary between {b['numbers'][0]} and {b['numbers'][1]}: press and drag into the neighbour"

    @staticmethod
    def drag_cursor(match):
        """A two-way arrow across the edge under the cursor (the way the boundary moves)."""
        try:
            p1, p2 = match.edgePoints()
            angle = math.degrees(math.atan2(p2.y() - p1.y(), p2.x() - p1.x())) % 180.0
        except (TypeError, ValueError, AttributeError):
            return Qt.CursorShape.SizeHorCursor
        return DRAG_CURSORS[int(((angle + 22.5) % 180.0) // 45.0)]

    # ------------------------------------------------------------------ the mouse
    def canvasMoveEvent(self, event):  # noqa: N802 - Qt override
        if not self._ready():
            return
        if not self.is_active:
            self._hover(event.mapPoint())
        elif self.group is not None:
            self._drag_to(event.mapPoint())

    def _hover(self, point):
        b = self.boundary = self.boundary_at(point)
        if b is None:
            # snapping tool - no indicator off a two-precinct boundary
            self.snap_indicator.setMatch(QgsPointLocator.Match())
            self._set_cursor(Qt.CursorShape.ArrowCursor)
            self._tell_hint("")
            return
        state, text = self._state(b)
        # we require exactly 2 matches from different precincts of one barangay -- cursor must be over a border
        # of two features
        self.snap_indicator.setMatch(b["match"])
        self._set_cursor(self.drag_cursor(b["match"]) if state == "ok" else
                         Qt.CursorShape.ForbiddenCursor if state == "final" else Qt.CursorShape.ArrowCursor)
        self._tell_hint(text)

    def canvasPressEvent(self, event):  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.MiddleButton:
            return
        elif event.button() == Qt.MouseButton.RightButton:
            if not self.cancel() and self._stop is not None:
                self._stop()
            return
        if event.button() != Qt.MouseButton.LeftButton or self.is_active or not self._ready():
            return
        self.start(event.mapPoint())

    def start(self, point):
        """Press on a boundary: refused when a precinct is final; the offer when its barangay has no street blocks;
        else the drag begins. True when it began."""
        b = self.boundary_at(point)
        if b is None:
            self._tell("Press on a boundary between two precincts of one barangay: the cursor becomes a two-way arrow "
                       "there.")
            return False
        self.final = locks.numbers(self.ws)                 # as it is now, not as when the tool started
        hit = sorted(set(b["numbers"]) & self.final)
        if hit:
            self._tell(locks.message(hit), "warning")
            return False
        if not self._uses_blocks(b["key"], fresh=True):
            feats = {_no(f): f for f in self.layer.getFeatures(QgsFeatureRequest().setFilterFids(list(b["fids"])))}
            made = self._offer(feats[b["numbers"][0]]) if self._offer is not None else False
            for cache in (self._uses, self._index, self._ratio):
                cache.pop(b["key"], None)
            if made:
                self._tell(f"{b['brgy']} uses street blocks now. Press on the boundary again and drag into the "
                           "neighbour.")
            else:
                self._tell(f"{b['brgy']} does not use street blocks: make them first (Barangay group, Make street "
                           "blocks for this barangay). Dragging a boundary moves whole street blocks.")
            return False
        feats = {_no(f): f for f in self.layer.getFeatures(QgsFeatureRequest().setFilterFids(list(b["fids"])))}
        b["features"] = feats
        b["voters"] = {n: _int(f["TOT_RV"]) for n, f in feats.items()}
        try:
            ring = [feats[n].geometry().convertToType(LINE, True) for n in b["numbers"]]
            parts = [g for g in ring[0].intersection(ring[1]).asGeometryCollection()
                     if g.type() == LINE and g.length() > 0]
            b["line"] = QgsGeometry.collectGeometry(parts) if parts else None
        except Exception:  # noqa: BLE001 - the line only helps the eye
            b["line"] = None
        self.boundary = b
        self.group = DragGroup(self.ws, self.canvas(), b, self._block_index(b["key"]),
                               self._voters_per_house(b["key"]))
        self.group.begin_edit_group(f"Drag the boundary between {b['numbers'][0]} and {b['numbers'][1]}")
        self.is_active = True
        self.click_point = self.last_point = QgsPointXY(point)
        self.snap_indicator.setMatch(QgsPointLocator.Match())
        self._tell_hint(f"Drag into {b['numbers'][0]} or {b['numbers'][1]}: each street block you pass changes side")
        self.canvas().update()
        return True

    def _samples(self, p0, p1):
        """Points along the path from p0 to p1 (map CRS), every SAMPLE_PX pixels, p1 last (p0 left out)."""
        step = max(self.canvas().mapUnitsPerPixel() * SAMPLE_PX, 1e-12)
        n = max(1, int(math.ceil(p0.distance(p1) / step)))
        return [QgsPointXY(p0.x() + (p1.x() - p0.x()) * i / n, p0.y() + (p1.y() - p0.y()) * i / n)
                for i in range(1, n + 1)]

    def _drag_to(self, point):
        tolerance = QgsTolerance.vertexSearchRadius(self.canvas().mapSettings())
        changed = False
        for p in self._samples(self.last_point, point):
            if self.group.target is None and self.click_point.distance(p) < tolerance:
                continue        # NZ: nothing moves until the cursor has left the boundary
            changed |= self.group.pass_over(self.toLayerCoordinates(self.layer, p))
        self.last_point = QgsPointXY(point)
        if changed or (self.group.note and self.group.note not in self.line):
            self.update_decorator()

    def update_decorator(self):
        """The live estimate: by the cursor and in the message bar."""
        self.text, self.line = self.group.estimate() if self.group is not None else ("", "")
        if self.text:
            self._tell_hint(self.text)
        if self._status is not None:
            self._status(self.line)

    def canvasReleaseEvent(self, event):  # noqa: N802 - Qt override
        if event.button() != Qt.MouseButton.LeftButton or not self.is_active:
            return
        self._drag_to(event.mapPoint())      # the last stretch, when no move came before the release
        self.finish()

    def finish(self):
        """Release: the blocks passed move, as one Undo step. Returns quick.run's result, or None."""
        group, b = self.group, self.boundary
        plan = group.end_edit_group() if group is not None else None
        self.finalize_operation()
        if plan is None:
            self._tell("Nothing moved: press on the boundary and drag into the neighbour; each street block you pass "
                       "changes side.")
            return None
        if not plan.ok:
            self._tell(plan.error, "warning")
            return None
        result = self._apply(plan, self.source) if self._apply is not None else Q.run(self.ws, plan,
                                                                                      source=self.source)
        for cache in (self._index, self._uses):
            cache.pop(b["key"], None)          # the blocks changed: a new index for the next drag
        if self._ready():
            self._warm()                       # the precincts changed: their snapping index too
        self.result = result
        return result

    # ------------------------------------------------------------------ cancel (Esc, right-click)
    def keyPressEvent(self, event):  # noqa: N802 - Qt override
        if event.key() == Qt.Key.Key_Escape and not event.isAutoRepeat():
            if not self.cancel() and self._stop is not None:
                self._stop()

    def cancel(self):
        """
        Cancels an active drag: nothing is written. True if a drag was under way (the tool stays on), False if not
        (then Esc / right-click leave the tool).
        """
        if not self.is_active:
            return False
        if self.group is not None:
            self.group.discard_edit_group()
        self.finalize_operation()
        return True

    def finalize_operation(self):
        """
        Finalizes and cleans up after an active drag
        """
        if self.group is not None:
            self.group.view.clear()
        self.group = None
        self.is_active = False
        self.click_point = self.last_point = None
        self.text = self.line = ""
        if self._status is not None:
            self._status("")
        self._tell_hint("")
        self.canvas().update()

    def _set_cursor(self, shape):
        """The map's cursor while this tool is on (QgsMapTool keeps no getter: cursor_shape is the one shown)."""
        if shape != self.cursor_shape:
            self.cursor_shape = shape
            self.setCursor(QCursor(shape))

    # ------------------------------------------------------------------ talking to the EO
    def _tell(self, text, level="info"):
        if self._say is not None:
            self._say(text, level)

    def _tell_hint(self, text):
        if self._hint is not None and text != self._hint_now:
            self._hint_now = text
            self._hint(text)

    # ------------------------------------------------------------------ on and off
    def activate(self):  # noqa: D102 - QgsMapTool override
        if self._ready():
            self.final = locks.numbers(self.ws)
            self._warm()
        super().activate()

    def deactivate(self):  # noqa: D102 - QgsMapTool override
        self.cancel()
        self.snap_indicator.setMatch(QgsPointLocator.Match())
        self._hint_now = None
        super().deactivate()
