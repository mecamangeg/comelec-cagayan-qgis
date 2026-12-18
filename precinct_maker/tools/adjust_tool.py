# -*- coding: utf-8 -*-
"""COMELEC Cagayan QGIS - Adjust boundary (1.5.0, docs/adjust-boundary-plan.md): the map tool.

The EO picks a precinct (clicks it, or chooses it in the panel's list); its boundary is outlined and shows its points:
  anchor points   blue squares: dragged, never removed
  bend points     white dots with a blue ring: dragged, or removed (right-click, Remove point; or the Delete key)
  grey            a point next to a locked precinct (it can't move)
A click on a side adds a bend point. While a point is dragged, the new lines follow the mouse (a quick preview: a new
line follows a road where it can). Once the mouse rests (so the drag never stalls on a large precinct), the new lines
are the change itself (where a road does not fit, a straight line), the land the precinct gains is green and the land
it gives is red, every other precinct the drag changes is outlined, and the label by the cursor says how much. On
release the engine (adjust.py) works out the exact change and quick.run does it as one Undo step; a big change is asked
about first (Keep or Undo, decision 2 of the plan). A refused change springs back, its spot is marked for a few
seconds, and one sentence says why.

  tool = AdjustBoundaryTool(canvas, ws, source="button", apply=..., confirm=..., say=..., hint=..., status=...,
                            stop=..., picked=...)
        ws                      the workspace, or a function returning the current one
        apply(plan, source)     carries out the quick plan (the panel: _run_plan); default quick.run
        confirm(plan) -> bool   a big change (plan.args["big"]): Keep (True) or Undo (False); default Keep
        say(text, level)        a message for the EO ("info" / "warning")
        hint(text)              the label by the cursor ("" = the map mode's own words)
        status(text)            the message bar line while dragging ("" = remove it)
        stop()                  leave the tool (Esc, or a right-click away from a point, when no drag is under way)
        picked(number or None)  the picked precinct changed (the panel's mode line and list follow)
  tool.pick(prc) -> bool              pick a precinct (its number, or the feature)
  tool.point_at(map point)            the point under the cursor, or None
  tool.side_at(map point) -> bool     a side of the picked precinct under the cursor (a click adds a bend point there)
  tool.menu_for(point) -> QMenu       its right-click menu (Remove point)
  tool.remove(point) -> result        remove a bend point; tool.cancel() -> bool: Esc during a drag
  tool.state                          "waiting", "dragging" or "working"

It does one thing at a time: waiting, then dragging, then working out and writing, then waiting again. It ignores
presses while working and always ends back at waiting, even after an error. When the precinct layer changes from
elsewhere (Undo, Give land, a reload), or a precinct is locked or unlocked, the points are found again before the next
press.
"""
from qgis.core import QgsFeatureRequest, QgsGeometry, QgsPointXY, QgsRectangle, QgsWkbTypes
from qgis.gui import QgsMapTool, QgsRubberBand, QgsVertexMarker
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QTimer, Qt
from qgis.PyQt.QtGui import QColor, QCursor
from qgis.PyQt.QtWidgets import QMenu

from .. import adjust as A
from .. import locks
from .. import precincts as P
from .. import quick as Q

BLUE = QColor(0, 80, 200)                 # the picked precinct and its points
WHITE = QColor(255, 255, 255)
GREY = QColor(140, 140, 140)              # a point next to a locked precinct
NEW_LINE = QColor(0, 188, 212)            # the new lines while dragging (as the preview's territories after)
GREEN, GREEN_FILL = QColor(27, 120, 50), QColor(46, 160, 67, 110)    # land the precinct gains
RED, RED_FILL = QColor(170, 30, 30), QColor(214, 40, 40, 110)        # land it gives
ORANGE = QColor(230, 81, 0)               # another precinct the drag changes
POINT_PX = 8          # a point is under the cursor within this many pixels
SIDE_PX = 6           # a side is under the cursor within this many pixels
SNAP_PX = 8           # a drop this close to a precinct corner or a road crossing goes onto it
MOVE_PX = 3           # a press and a release closer than this is a click, not a drag
COLOURS_MS = 150      # the land colours are worked out once the mouse rests this long, never while it moves: the full
#                       check behind them takes up to 0.7 s on the hardest precincts, and would stall the drag
MOVING = "Hold still to see what changes. Release to do it; Esc cancels."    # the label while the mouse moves
SPOT_MS = 4000        # a refusal's spot stays marked this long
REFRESH_MS = 100      # a change from elsewhere (Undo, another tool): the points are found again this soon, not at the
#                       next hover (after an Undo from the panel they stayed where the undone drag had put them)
LINE = QgsWkbTypes.GeometryType.LineGeometry
AREA = QgsWkbTypes.GeometryType.PolygonGeometry


def _icon(name):
    """A QgsVertexMarker icon: the Qt5 name on the class (QGIS 3.34), else the scoped enum (QGIS 4)."""
    v = getattr(QgsVertexMarker, name, None)
    return v if v is not None else getattr(QgsVertexMarker.IconType, name)


def gains_text(plan):
    """The label by the cursor: '+1.7 ha from 0118A · −0.2 ha to 0119A' (the picked precinct's change)."""
    if not plan.changes:
        return ""
    me = plan.changes[0]
    bits = []
    if me["gained"] >= A.AREA_EPS:
        bits.append(f"+{A._ha(me['gained'])}" + (f" from {A._and(sorted(me['from']))}" if me["from"] else ""))
    if me["lost"] >= A.AREA_EPS:
        bits.append(f"−{A._ha(me['lost'])}" + (f" to {A._and(sorted(me['to']))}" if me["to"] else ""))
    return " · ".join(bits) or "no land changes hands"


class AdjustBoundaryTool(QgsMapTool):
    """Pick a precinct, then drag its anchor and bend points (docs/adjust-boundary-plan.md)."""

    def __init__(self, canvas, ws, source="button", apply=None, confirm=None, say=None, hint=None, status=None,
                 stop=None, picked=None):
        super().__init__(canvas)
        self._ws = ws
        self.source = source
        self._apply, self._confirm, self._say = apply, confirm, say
        self._hint, self._status, self._stop, self._picked = hint, status, stop, picked
        self.ol = None                # the picked precinct's outline (adjust.Outline)
        self.state = "waiting"
        self.point = None             # the point being dragged
        self.drop = None              # where it would go now (layer CRS, snapped)
        self.result = None            # the last change done (quick.run's result)
        self.last_plan = None         # the last engine plan worked out (tests read it)
        self._press_px = None
        self._moved = False
        self._click = None            # a press away from the points: a click on release (add a bend point, pick)
        self._hovered = None          # the point under the cursor (Delete removes it)
        self._dirty = False           # the layer changed from elsewhere: find the points again
        self._layer = None
        self._sides = []              # the picked precinct's sides that can take a bend point (metres)
        self._items, self._drag_items, self._spots = [], [], []
        self._colours = None          # (drop, plan) of the last land colours
        self._timer = QTimer()
        self._timer.setSingleShot(True)
        self._timer.setInterval(COLOURS_MS)
        self._timer.timeout.connect(self._show_colours)
        self._refresh = QTimer()      # one re-read for a burst of changes (an Undo changes several precincts)
        self._refresh.setSingleShot(True)
        self._refresh.setInterval(REFRESH_MS)
        self._refresh.timeout.connect(self._refresh_points)
        self._hint_now = None
        self._status_now = None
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
        try:
            ws = self.ws
            return ws is not None and ws.precincts is not None and ws.precincts.isValid()
        except (AttributeError, RuntimeError):
            return False

    def _layer_changed(self, *_):
        if self.state != "working":
            self._dirty = True
            self._refresh.start()

    def _refresh_points(self):
        """The layer changed from elsewhere: the points are found again now, while the mouse may be on the panel (a
        drag under way is left alone: the next press finds them)."""
        if self.state == "waiting" and self._dirty and self.isActive() and self._ready():
            self._fresh()

    def _watch(self):
        """Know when the precinct layer changes from elsewhere (Undo, Give land, a reload)."""
        self._unwatch()
        if self._ready():
            self._layer = self.layer
            self._layer.dataChanged.connect(self._layer_changed)

    def _unwatch(self):
        if self._layer is not None and not sip.isdeleted(self._layer):
            try:
                self._layer.dataChanged.disconnect(self._layer_changed)
            except (TypeError, RuntimeError):
                pass
        self._layer = None

    # ------------------------------------------------------------------ picking a precinct
    def pick(self, prc):
        """Pick precinct `prc` (number or feature): its points are found and drawn. False while a drag or a change is
        under way, or when there is no such precinct."""
        if self.state != "waiting" or not self._ready():
            return False
        try:
            ol = A.outline(self.ws, prc)
        except ValueError as exc:
            self._tell(str(exc), "warning")
            return False
        self.ol = ol
        self._dirty = False
        self._draw()
        if not ol.points:
            self._tell(f"{ol.no} is alone in its barangay, or all of it lies on the barangay line: there is nothing "
                       "to adjust.")
        if self._picked is not None:
            self._picked(ol.no)
        return True

    def unpick(self):
        self.ol = None
        self._clear(self._items)
        self._sides = []
        if self._picked is not None:
            self._picked(None)

    def _locks_changed(self):
        """A precinct was locked as final, or unlocked, since the points were found (a lock changes no shape)."""
        return {n.upper() for n in locks.numbers(self.ws)} != self.ol.net.locked

    def _fresh(self):
        """The points again when the layer or the final precincts changed since they were found. True when they were
        found again."""
        if self.ol is None:
            self._dirty = False
            return False
        try:
            # the panel makes a new workspace object on every refresh: the same precinct layer is the same map
            gone = self.ol.ws.precincts.id() != self.layer.id()
            changed = gone or self._dirty or self.ol.stale() or self._locks_changed()
        except RuntimeError:          # the workspace's layer was deleted (a reload, another project)
            gone = changed = True
        if gone:
            self._dirty = False
            self.unpick()
            return True
        if not changed:
            self._dirty = False
            return False
        self._dirty = False
        no = self.ol.no
        try:
            self.ol = A.outline(self.ws, no, previous=self.ol)
        except ValueError:
            self.unpick()
            self._tell(f"Precinct {no} is no longer on the map: click a precinct to adjust.")
            return True
        self._draw()
        return True

    # ------------------------------------------------------------------ drawing
    def _clear(self, items):
        scene = self.canvas().scene()
        for item in items:
            if not sip.isdeleted(item) and item.scene() is not None:
                scene.removeItem(item)
        items.clear()

    def _band(self, items, geom, kind, stroke, width, fill=None, dash=False):
        band = QgsRubberBand(self.canvas(), kind)
        band.setStrokeColor(stroke)
        band.setWidth(width)
        band.setFillColor(fill if fill is not None else QColor(0, 0, 0, 0))
        if dash:
            band.setLineStyle(Qt.PenStyle.DashLine)
        band.setToGeometry(geom, self.layer)
        items.append(band)
        return band

    def _marker(self, items, xy, point=None, grey=False):
        """A point: an anchor point a filled square, a bend point a white dot with a ring; grey when locked."""
        m = QgsVertexMarker(self.canvas())
        m.setCenter(self.toMapCoordinates(self.layer, QgsPointXY(xy)))
        colour = GREY if grey else BLUE
        anchor = point is None or point.kind == "anchor"
        m.setIconType(_icon("ICON_BOX" if anchor else "ICON_CIRCLE"))
        m.setColor(colour)
        m.setFillColor(colour if anchor else WHITE)
        m.setIconSize(12 if anchor else 11)
        m.setPenWidth(2)
        items.append(m)
        return m

    def _draw(self):
        """The picked precinct outlined in a strong colour, and its points."""
        self._clear(self._items)
        self._sides = []
        self._hovered = None          # a point of the outline drawn before
        ol = self.ol
        if ol is None:
            return
        f = self.layer.getFeature(ol.fid)
        if f.isValid() and f.hasGeometry():
            self._band(self._items, f.geometry(), AREA, BLUE, 3)
        for _ri, lab, corners in ol.pieces():
            if lab not in (A.EDGE, A.GAP) and len(corners) >= 2:
                self._sides.append(A._polyline([A._m(v) for v in corners]))
        for p in ol.points:
            self._marker(self._items, p.xy, p, grey=bool(ol.locked(p)))
        self.canvas().update()

    def _mark_spot(self, spot):
        """The spot that caused a refusal, marked for a few seconds."""
        if spot is None:
            return
        m = QgsVertexMarker(self.canvas())
        m.setCenter(self.toMapCoordinates(self.layer, QgsPointXY(spot)))
        m.setIconType(_icon("ICON_X"))
        m.setColor(RED)
        m.setIconSize(18)
        m.setPenWidth(3)
        self._spots.append(m)
        QTimer.singleShot(SPOT_MS, lambda m=m: self._drop_spot(m))

    def _drop_spot(self, m):
        if sip.isdeleted(self):
            return
        if m in self._spots:
            self._spots.remove(m)
            self._clear([m])

    # ------------------------------------------------------------------ what is under the cursor
    def _metres_per_px(self, map_pt):
        ol = self.ol
        p0 = self.toLayerCoordinates(self.layer, map_pt)
        p1 = self.toLayerCoordinates(self.layer, QgsPointXY(map_pt.x() + self.canvas().mapUnitsPerPixel(),
                                                            map_pt.y()))
        return max(A._dist(ol._metres_of(p0), ol._metres_of(p1)), 1e-6)

    def point_at(self, map_pt):
        """The picked precinct's point under the cursor (within POINT_PX pixels), or None."""
        if self.ol is None:
            return None
        tol = POINT_PX * self.canvas().mapUnitsPerPixel()
        best = None
        for p in self.ol.points:
            d = self.toMapCoordinates(self.layer, p.xy).distance(map_pt)
            if d <= tol and (best is None or d < best[0]):
                best = (d, p)
        return best and best[1]

    def side_at(self, map_pt):
        """A side of the picked precinct (not on the barangay line) under the cursor."""
        if self.ol is None or not self._sides:
            return False
        pm = self.ol._metres_of(self.toLayerCoordinates(self.layer, map_pt))
        g = QgsGeometry.fromPointXY(QgsPointXY(*pm))
        tol = SIDE_PX * self._metres_per_px(map_pt)
        return any(s.distance(g) <= tol for s in self._sides)

    def precinct_at(self, map_pt):
        """The precinct under the cursor (a feature), or None."""
        xy = self.toLayerCoordinates(self.layer, map_pt)
        g = QgsGeometry.fromPointXY(xy)
        r = QgsRectangle(xy.x(), xy.y(), xy.x(), xy.y())
        return next((f for f in self.layer.getFeatures(QgsFeatureRequest(r))
                     if f.hasGeometry() and f.geometry().contains(g)), None)

    # ------------------------------------------------------------------ the mouse
    def _lost(self):
        """The workspace is gone (closed, reloaded): a drag under way ends. True when there is nothing to work on."""
        if self._ready():
            return False
        if self.state == "dragging":
            self._end_drag()
        return True

    def canvasMoveEvent(self, event):  # noqa: N802 - Qt override
        if self._lost():
            return
        if self.state == "dragging":
            self._drag_to(event.mapPoint(), event.pixelPoint())
        elif self.state == "waiting":
            self._hover(event.mapPoint())

    def _hover(self, map_pt):
        if self._dirty:
            self._fresh()
        p = self._hovered = self.point_at(map_pt)
        if p is not None:
            locked = self.ol.locked(p)
            self._set_cursor(Qt.CursorShape.ForbiddenCursor if locked else Qt.CursorShape.OpenHandCursor)
            self._tell_hint(self.ol.hint(p))
        elif self.side_at(map_pt):
            self._set_cursor(Qt.CursorShape.CrossCursor)
            self._tell_hint("Click to add a bend point.")
        else:
            self._set_cursor(Qt.CursorShape.ArrowCursor)
            self._tell_hint("")

    def canvasPressEvent(self, event):  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.MiddleButton or self.state == "working" or self._lost():
            return
        if event.button() == Qt.MouseButton.RightButton:
            if self.cancel():
                return
            self._fresh()
            p = self.point_at(event.mapPoint())
            if p is not None:
                menu = self.menu_for(p)
                (getattr(menu, "exec", None) or getattr(menu, "exec_"))(QCursor.pos())   # exec_: older PyQt5
            elif self._stop is not None:
                self._stop()
            return
        if event.button() != Qt.MouseButton.LeftButton or self.state != "waiting":
            return
        if self._fresh():
            self._tell("The map changed: the points were found again.")
        self.start(event.mapPoint(), event.pixelPoint())

    def start(self, map_pt, px=None):
        """A press: on a point, its drag begins (True); elsewhere a click waits for the release."""
        p = self.point_at(map_pt)
        if p is None:
            self._click = QgsPointXY(map_pt)
            return False
        locked = self.ol.locked(p)
        if locked:
            self._tell(locks.message(locked), "warning")
            return False
        self.state, self.point, self.drop, self._moved = "dragging", p, None, False
        self._press_px = px
        self._colours = None
        self._set_cursor(Qt.CursorShape.ClosedHandCursor)
        self._tell_hint("Drag to the new place; Esc cancels.")
        return True

    def _drag_to(self, map_pt, px=None):
        if px is not None and self._press_px is not None and not self._moved:
            if abs(px.x() - self._press_px.x()) + abs(px.y() - self._press_px.y()) < MOVE_PX:
                return
        self._moved = True
        xy = self.toLayerCoordinates(self.layer, map_pt)
        snapped = self.ol.snap(xy, SNAP_PX * self._metres_per_px(map_pt))
        self.drop = snapped or xy
        rested = self._colours is not None and self._colours[0] == self.drop
        self._redraw_drag(self._colours[1] if rested else None)    # another spot's colours would mislead
        if not rested:
            self._tell_hint(MOVING)
            self._tell_status(f"Adjusting {self.ol.no}: hold still to see what changes. Release to do it; Esc cancels.")
            self._timer.start()          # (re)started on every move: the colours come once the mouse rests

    def _redraw_drag(self, plan=None):
        """The new lines and the point where it would go; with `plan` (the last worked out), its land colours and its
        own new lines: the quick preview follows a road the change itself may not (one drag in five on Linao East, up
        to 40 m off), so at rest the lines are what Release does."""
        self._clear(self._drag_items)
        if plan is not None and plan.ok:
            for g, stroke, fill in ((plan.gained, GREEN, GREEN_FILL), (plan.lost, RED, RED_FILL)):
                if g is not None and not g.isEmpty():
                    self._band(self._drag_items, g, AREA, stroke, 1, fill=fill)
            for fid, g in plan.shapes.items():
                if fid != plan.picked:
                    self._band(self._drag_items, g, AREA, ORANGE, 2)
        exact = plan is not None and plan.ok and plan.lines
        for g in (plan.lines if exact else self.ol.preview(self.point, self.drop)):
            self._band(self._drag_items, g, LINE, NEW_LINE, 3, dash=True)
        self._marker(self._drag_items, self.drop, self.point)
        self.canvas().update()

    def _show_colours(self):
        """The land the drag gains and gives, the other precincts it changes, and the label: once the mouse rests."""
        if self.state != "dragging" or self.drop is None:
            return
        plan = self.ol.plan_move(self.point, self.drop)
        self._colours = (QgsPointXY(self.drop), plan)
        self.last_plan = plan
        self._redraw_drag(plan)
        if plan.ok:
            self._tell_hint(gains_text(plan))
            self._tell_status(f"{plan.summary} Release to do it; Esc cancels.")
        else:
            self._tell_hint(f"Can't: {plan.reason}")
            self._tell_status(f"{plan.reason} Esc cancels.")

    def canvasReleaseEvent(self, event):  # noqa: N802 - Qt override
        if event.button() != Qt.MouseButton.LeftButton or self._lost():
            return
        if self.state == "dragging":
            self._drag_to(event.mapPoint(), event.pixelPoint())
            if not self._moved:                    # a click on a point: nothing moves
                self.cancel()
                return
            self.finish()
        elif self.state == "waiting" and self._click is not None:
            at, self._click = self._click, None
            self.click(at)

    def click(self, map_pt):
        """A click away from the points: on a side of the picked precinct, a new bend point; in another precinct, that
        one is picked. Returns the new point, the precinct picked, or None."""
        if self.ol is not None and self.side_at(map_pt):
            xy = self.toLayerCoordinates(self.layer, map_pt)
            b = self.ol.add_bend(xy, SIDE_PX * self._metres_per_px(map_pt))
            if b is not None:
                self._draw()
                self._tell_hint("Bend point added: drag it to bend the side.")
                return b
        f = self.precinct_at(map_pt)
        if f is not None and (self.ol is None or f.id() != self.ol.fid):
            self.pick(f)
            return f
        return None

    def finish(self):
        """Release: the exact change, done (or asked about first, or refused). Returns quick.run's result, or None."""
        self.state = "working"
        self._timer.stop()
        self._set_cursor(Qt.CursorShape.WaitCursor)
        try:
            if self._colours is not None and self._colours[0] == self.drop:
                plan = self._colours[1]
            else:
                plan = self.ol.plan_move(self.point, self.drop)
            self.last_plan = plan
            self._clear(self._drag_items)
            return self._do(plan)
        finally:
            self._end_drag()

    def _do(self, ap):
        """The engine's plan `ap` done through quick.run; a refusal says why and marks the spot."""
        if not ap.ok:
            self._tell(ap.reason, "warning")
            self._mark_spot(ap.spot)
            if ap.reason == A.STALE:
                self._dirty = True
            return None
        qp = Q.plan_for(self.ws, "adjust", plan=ap)
        if not qp.ok:
            self._tell(qp.error, "warning")
            self._mark_spot(QgsPointXY(ap.target[0], ap.target[1]) if ap.target else None)
            return None
        if qp.args.get("big") and self._confirm is not None and not self._confirm(qp):
            self._tell("Nothing changed: the point is back where it was.")
            return None
        if self._apply is not None:
            result = self._apply(qp, self.source)
        else:
            try:
                result = Q.run(self.ws, qp, source=self.source)
            except (ValueError, RuntimeError) as exc:     # e.g. the map changed meanwhile: nothing was written
                self._tell(str(exc), "warning")
                result = None
        self.result = result
        previous = self.ol
        try:     # the points on the sides that did not change stay where they were
            self.ol = A.outline(self.ws, previous.no, previous=previous if result is not None else None)
        except ValueError:
            self.unpick()
            return result
        self._dirty = False
        self._draw()
        return result

    def _end_drag(self):
        if self.ol is not None:
            self.ol.after = None      # a plan not written (a preview, Esc, Undo, a refusal) marks no corner as moved
        self.state, self.point, self.drop = "waiting", None, None
        self._press_px, self._moved, self._colours = None, False, None
        self._timer.stop()
        self._clear(self._drag_items)
        self._set_cursor(Qt.CursorShape.ArrowCursor)
        self._tell_status("")
        self._tell_hint("")
        self.canvas().update()

    # ------------------------------------------------------------------ removing a bend point
    def menu_for(self, point):
        """The right-click menu of a point: Remove point (greyed out for an anchor point, which can't be removed)."""
        menu = QMenu()
        if point.removable:
            act = menu.addAction("Remove point")
            act.triggered.connect(lambda _c=False, p=point: self.remove(p))
        else:
            menu.addAction("Remove point (anchor points can't be removed)").setEnabled(False)
        return menu

    def remove(self, point):
        """Remove a bend point: the line runs straight between the points on either side of it. Returns quick.run's
        result, or None (an added bend point never moved only goes away: nothing is written)."""
        if self.state != "waiting" or self.ol is None or point not in self.ol.points:
            return None
        locked = self.ol.locked(point)
        if locked:
            self._tell(locks.message(locked), "warning")
            return None
        self.state = "working"
        try:
            ap = self.ol.plan_remove(point)
            self.last_plan = ap
            if ap.ok and ap.forget:
                self.ol.forget(point)
                self._draw()
                self._tell("The bend point is taken away; the line does not change.")
                return None
            return self._do(ap)
        finally:
            self._end_drag()

    # ------------------------------------------------------------------ the keyboard; cancel
    def keyPressEvent(self, event):  # noqa: N802 - Qt override
        if event.isAutoRepeat() or self.state == "working":
            return
        if event.key() == Qt.Key.Key_Escape:
            if not self.cancel() and self._stop is not None:
                self._stop()
        elif event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) and self._hovered is not None \
                and self.state == "waiting":
            if not self._fresh():     # found again: the hovered point is gone, nothing is removed
                self.remove(self._hovered)
            self._hovered = None

    def cancel(self):
        """Esc during a drag: the point springs back and nothing changes. True if a drag was under way."""
        if self.state != "dragging":
            return False
        self._end_drag()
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

    def _tell_status(self, text):
        if self._status is not None and text != self._status_now:
            self._status_now = text
            self._status(text)

    # ------------------------------------------------------------------ on and off
    def activate(self):  # noqa: D102 - QgsMapTool override
        self._watch()
        if self.ol is not None and not self._fresh():
            self._draw()
        super().activate()

    def deactivate(self):  # noqa: D102 - QgsMapTool override
        self.cancel()
        self._click = None
        self._refresh.stop()
        self._unwatch()
        self._clear(self._items)
        self._clear(self._spots)
        self._hovered = None
        self._hint_now = self._status_now = None
        super().deactivate()
