# -*- coding: utf-8 -*-
"""COMELEC Cagayan QGIS - one point at a time (1.5.0-beta2, "every icon saves at once"): the map tools to move a voting
center, and to click where a new point goes.

Move a voting center: in EO mode it takes the place of QGIS's own vertex tool. The EO presses a voting center's point, drags it to its
building and releases: the point moves, it is saved at once, and that is one Undo step (quick.plan_point, then
quick.run). A dashed line shows how far it goes. A place the voting center may not stand in (outside its barangay and
the barangays of the precincts that vote there) is refused on release: one sentence says why and the point springs
back. The tool stays on for the next voting center.

  tool = MoveVotingCenterTool(canvas, ws, source="button", apply=..., say=..., hint=..., stop=...)
        ws                      the workspace, or a function returning the current one (the panel renews it on refresh)
        apply(plan, source)     carries out the quick plan (the panel: _run_plan); default quick.run
        say(text, level)        a message for the EO ("info" / "warning")
        hint(text)              the label by the cursor ("" = the map mode's own words)
        stop()                  leave the tool (Esc, or a right-click, when no drag is under way)
  tool.vc_at(map point)         the voting center under the cursor: (its id, its place in the layer, its name), or None
  tool.start(map point), tool.finish()    press and release (the tests call them)
  tool.state                    "waiting", "dragging" or "working"

Click where a new point goes (a sitio or purok; a voting center that is not on the map yet):
  tool = ClickTool(canvas, clicked, stop)
        clicked(map point)      called once the click is over; a drag is not a click
        stop()                  leave the tool (a right-click)
"""
from qgis.core import QgsGeometry, QgsPointXY, QgsRectangle, QgsWkbTypes
from qgis.gui import QgsMapTool, QgsRubberBand, QgsVertexMarker
from qgis.PyQt import sip
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QCursor

from .. import precincts as P
from .. import quick as Q
from .adjust_tool import BLUE, MOVE_PX, WHITE, _icon

VC_PX = 14            # a voting center is under the cursor within this many pixels (its symbol is about this wide)
LINE = QgsWkbTypes.GeometryType.LineGeometry


def _moved(a, b):
    """Is pixel `b` far enough from pixel `a` for a drag (not a click whose hand shook)?"""
    return abs(b.x() - a.x()) + abs(b.y() - a.y()) >= MOVE_PX


class ClickTool(QgsMapTool):
    """Click where a new point goes. `clicked` runs when the mouse button is up again: a window it opens while the
    button is down would keep the release from QGIS, whose map then takes the button as still pressed."""

    def __init__(self, canvas, clicked, stop):
        super().__init__(canvas)
        self._clicked, self._stop = clicked, stop
        self._press_px = None
        self.setCursor(QCursor(Qt.CursorShape.CrossCursor))

    def canvasPressEvent(self, event):  # noqa: N802 - Qt override
        self._press_px = event.pixelPoint() if event.button() == Qt.MouseButton.LeftButton else None

    def canvasReleaseEvent(self, event):  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.RightButton:
            self._stop()
            return
        px, self._press_px = self._press_px, None
        if event.button() != Qt.MouseButton.LeftButton or px is None or _moved(px, event.pixelPoint()):
            return
        at = QgsPointXY(event.mapPoint())
        QTimer.singleShot(0, lambda: self._clicked(at))

    def deactivate(self):  # noqa: D102 - QgsMapTool override
        self._press_px = None
        super().deactivate()


class MoveVotingCenterTool(QgsMapTool):
    """Press a voting center, drag it to its building, release (docs/panel-redesign/build-plan.md, phase 2)."""

    def __init__(self, canvas, ws, source="button", apply=None, say=None, hint=None, stop=None):
        super().__init__(canvas)
        self._ws = ws
        self.source = source
        self._apply, self._say, self._hint, self._stop = apply, say, hint, stop
        self.state = "waiting"
        self.fid, self.name, self.origin, self.drop = None, "", None, None   # the voting center dragged, its places
        self.result = None            # the last move done (quick.run's result)
        self.last_plan = None         # the last plan (tests read it)
        self._press_px, self._moved = None, False
        self._items = []
        self._hint_now = None
        self.cursor_shape = None
        self._set_cursor(Qt.CursorShape.ArrowCursor)

    # ------------------------------------------------------------------ the workspace
    @property
    def ws(self):
        return self._ws() if callable(self._ws) else self._ws

    @property
    def layer(self):
        return self.ws.voting_centers

    def _ready(self):
        try:
            ws = self.ws
            return ws is not None and ws.voting_centers is not None and ws.voting_centers.isValid()
        except (AttributeError, RuntimeError):
            return False

    # ------------------------------------------------------------------ what is under the cursor
    def vc_at(self, map_pt):
        """The nearest voting center within VC_PX pixels of the cursor: (id, place in the layer, short name), or
        None."""
        tol = VC_PX * self.canvas().mapUnitsPerPixel()
        r = self.toLayerCoordinates(self.layer, QgsRectangle(map_pt.x() - tol, map_pt.y() - tol,
                                                             map_pt.x() + tol, map_pt.y() + tol))
        best = None
        for f in self.layer.getFeatures(r):
            if not f.hasGeometry():
                continue
            xy = f.geometry().asPoint()
            d = self.toMapCoordinates(self.layer, xy).distance(map_pt)
            if d <= tol and (best is None or d < best[0]):
                best = (d, f.id(), QgsPointXY(xy), P._txt(f["VC_NAME"]).split(",")[0].strip())
        return best and best[1:]

    # ------------------------------------------------------------------ drawing
    def _clear(self):
        scene = self.canvas().scene()
        for item in self._items:
            if not sip.isdeleted(item) and item.scene() is not None:
                scene.removeItem(item)
        self._items = []

    def _draw(self):
        """Where the voting center would go: a dashed line from where it is, and a point at the cursor."""
        self._clear()
        band = QgsRubberBand(self.canvas(), LINE)
        band.setStrokeColor(BLUE)
        band.setWidth(2)
        band.setLineStyle(Qt.PenStyle.DashLine)
        band.setToGeometry(QgsGeometry.fromPolylineXY([self.origin, self.drop]), self.layer)
        self._items.append(band)
        m = QgsVertexMarker(self.canvas())
        m.setCenter(self.toMapCoordinates(self.layer, self.drop))
        m.setIconType(_icon("ICON_CIRCLE"))
        m.setColor(BLUE)
        m.setFillColor(WHITE)
        m.setIconSize(14)
        m.setPenWidth(3)
        self._items.append(m)
        self.canvas().update()

    def _distance(self):
        """How far the drop is from where the voting center is now, in metres."""
        a, b = (Q._metric(self.ws, QgsGeometry.fromPointXY(p)) for p in (self.origin, self.drop))
        return a.distance(b)

    # ------------------------------------------------------------------ the mouse
    def _lost(self):
        """The workspace is gone (closed, reloaded): a drag under way ends. True when there is nothing to work on."""
        if self._ready():
            return False
        self._end()
        return True

    def canvasMoveEvent(self, event):  # noqa: N802 - Qt override
        if self._lost():
            return
        if self.state == "dragging":
            self._drag_to(event.mapPoint(), event.pixelPoint())
        elif self.state == "waiting":
            vc = self.vc_at(event.mapPoint())
            self._set_cursor(Qt.CursorShape.OpenHandCursor if vc else Qt.CursorShape.ArrowCursor)
            self._tell_hint(f"Drag {vc[2] or 'this voting center'} to its building." if vc else "")

    def canvasPressEvent(self, event):  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.MiddleButton or self.state == "working" or self._lost():
            return
        if event.button() == Qt.MouseButton.RightButton:
            if not self.cancel() and self._stop is not None:
                self._stop()
            return
        if event.button() == Qt.MouseButton.LeftButton and self.state == "waiting":
            self.start(event.mapPoint(), event.pixelPoint())

    def start(self, map_pt, px=None):
        """A press: on a voting center, its drag begins (True)."""
        vc = self.vc_at(map_pt)
        if vc is None:
            self._tell("Press on a voting center's point, then drag it to its building.")
            return False
        self.fid, self.origin, self.name = vc
        self.state, self.drop, self._moved, self._press_px = "dragging", QgsPointXY(self.origin), False, px
        self._set_cursor(Qt.CursorShape.ClosedHandCursor)
        self._tell_hint("Drag to the building; Esc cancels.")
        return True

    def _drag_to(self, map_pt, px=None):
        if px is not None and self._press_px is not None and not self._moved and not _moved(self._press_px, px):
            return
        self._moved = True
        self.drop = self.toLayerCoordinates(self.layer, map_pt)
        self._draw()
        self._tell_hint(f"{self._distance():,.0f} m from where it was. Release to put it here; Esc cancels.")

    def canvasReleaseEvent(self, event):  # noqa: N802 - Qt override
        if event.button() != Qt.MouseButton.LeftButton or self.state != "dragging" or self._lost():
            return
        self._drag_to(event.mapPoint(), event.pixelPoint())
        if not self._moved:                        # a click on a voting center: nothing moves
            self.cancel()
            return
        self.finish()

    def finish(self):
        """Release: the voting center moves to the drop, saved as one Undo step, or the refusal says why and it springs
        back. Returns quick.run's result, or None."""
        self.state = "working"
        self._set_cursor(Qt.CursorShape.WaitCursor)
        self._clear()
        try:
            plan = self.last_plan = Q.plan_point(self.ws, self.fid, QgsGeometry.fromPointXY(self.drop))
            if not plan.ok:
                self._tell(plan.error, "warning")
                return None
            if self._apply is not None:
                self.result = self._apply(plan, self.source)
            else:
                try:
                    self.result = Q.run(self.ws, plan, source=self.source)
                except (ValueError, RuntimeError) as exc:     # nothing was moved: say why
                    self._tell(str(exc), "warning")
                    self.result = None
            return self.result
        finally:
            self._end()

    def _end(self):
        """Back to waiting: nothing is dragged and nothing is drawn."""
        self.state, self.fid, self.origin, self.drop = "waiting", None, None, None
        self._press_px, self._moved = None, False
        self._clear()
        self._set_cursor(Qt.CursorShape.ArrowCursor)
        self._tell_hint("")
        self.canvas().update()

    # ------------------------------------------------------------------ the keyboard; cancel
    def keyPressEvent(self, event):  # noqa: N802 - Qt override
        if event.key() == Qt.Key.Key_Escape and not event.isAutoRepeat() and self.state != "working":
            if not self.cancel() and self._stop is not None:
                self._stop()

    def cancel(self):
        """Esc or a right-click during a drag: the point springs back and nothing changes. True if one was under
        way."""
        if self.state != "dragging":
            return False
        self._end()
        return True

    # ------------------------------------------------------------------ talking to the EO
    def _set_cursor(self, shape):
        if shape != self.cursor_shape:
            self.cursor_shape = shape
            self.setCursor(QCursor(shape))

    def _tell(self, text, level="info"):
        if self._say is not None:
            self._say(text, level)

    def _tell_hint(self, text):
        if self._hint is not None and text != self._hint_now:
            self._hint_now = text
            self._hint(text)

    def deactivate(self):  # noqa: D102 - QgsMapTool override
        if self.state == "dragging":
            self._end()
        self._clear()
        self._hint_now = None
        super().deactivate()
