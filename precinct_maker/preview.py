"""See the change on the map before approving (plan item 6): a quick.Plan's result, drawn while a window is open.

  view = Preview(canvas, layer)     layer: the precincts layer (the plan's territories are in its CRS)
  view.show(plan) -> bool           draws the plan, replacing what was drawn: territories after the change outlined
                                    in cyan, precincts that disappear hatched in red, land that moves (give) filled in
                                    orange, and each territory's number after the change written on it ("0213A →
                                    0217A" for a change of number). False when the plan has nothing to draw
  view.zoom_if_off_screen()         zooms to the change only when part of it is outside the map view
  view.zoom_to()                    the window's Zoom to: frames the change
  view.clear(restore=False)         removes everything drawn; restore=True also returns to the EO's view from before
                                    any zoom (Cancel)
  view.items                        what is drawn now (the tests read it)
  legend(plan) -> str               what the drawing shows, in words (colour is never the only signal)

Used by the panel's confirmation window, the comment window and Review AI proposals (dock.py).
"""
from qgis.core import QgsCoordinateTransform, QgsGeometry, QgsProject, QgsRectangle
from qgis.gui import QgsMapCanvasItem, QgsRubberBand
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QRectF, Qt
from qgis.PyQt.QtGui import QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen

CYAN = QColor(0, 188, 212)            # the territory after the change
RED = QColor(198, 40, 40)             # a precinct that disappears (hatched)
ORANGE = QColor(230, 81, 0)           # land that moves (give), as Review draws an AI's proposed area
ORANGE_FILL = QColor(255, 152, 0, 120)
TEXT = QColor(0, 77, 64)              # the numbers written on the map, with a white halo


class _Label(QgsMapCanvasItem):
    """A precinct number written on the map at a point (map CRS), with a white halo so it reads on any basemap."""

    def __init__(self, canvas, point, text):
        super().__init__(canvas)
        self.point, self.text = point, text
        self.font = QFont()
        self.font.setBold(True)
        self.font.setPointSize(11)
        m = QFontMetrics(self.font)
        self.w, self.h = m.horizontalAdvance(text) + 8, m.height() + 6
        self.setZValue(1000)
        self.updatePosition()

    def updatePosition(self):  # noqa: N802 - QgsMapCanvasItem override: the map moved
        self.setPos(self.toCanvasCoordinates(self.point))

    def boundingRect(self):  # noqa: N802 - Qt override
        return QRectF(-self.w / 2, -self.h / 2, self.w, self.h)

    def paint(self, painter, *_args):
        path = QPainterPath()
        path.addText(-self.w / 2 + 4, self.h / 2 - 6, self.font, self.text)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.strokePath(path, QPen(QColor(255, 255, 255, 230), 3.5))
        painter.fillPath(path, QBrush(TEXT))


def legend(plan):
    """What the map shows for this plan, in words: '' when nothing is drawn."""
    if plan is None or not (getattr(plan, "preview", None) or getattr(plan, "removed", None)):
        return ""
    after = ", ".join(plan.preview)
    if plan.renamed:
        return (f"On the map: {after} outlined in cyan, each with its number after the change written on it "
                f"({', '.join(f'{a} → {b}' for a, b in plan.renamed.items())}).")
    # a delete with nothing to join (quick._plan_delete_alone) has no territory after: only the precinct that goes
    parts = [f"{after} after the change outlined in cyan"] if after else []
    if plan.removed:
        parts.append(f"{', '.join(plan.removed)}, which disappears, hatched in red" if len(plan.removed) == 1 else
                     f"{', '.join(plan.removed)}, which disappear, hatched in red")
    if plan.moved is not None and not plan.moved.isEmpty():
        parts.append("the land that moves filled in orange")
    return "On the map: " + "; ".join(parts) + "."


class Preview:
    def __init__(self, canvas, layer):
        self.canvas, self.layer = canvas, layer
        self.items, self.box, self._home = [], None, None

    # ---- drawing
    def _to_map(self):
        return QgsCoordinateTransform(self.layer.crs(), self.canvas.mapSettings().destinationCrs(),
                                      QgsProject.instance())

    def _band(self, geom, stroke, width, fill=None, brush=None, dash=False):
        band = QgsRubberBand(self.canvas, geom.type())
        band.setStrokeColor(stroke)
        band.setWidth(width)
        band.setFillColor(fill if fill is not None else QColor(0, 0, 0, 0))
        if brush is not None:
            band.setBrushStyle(brush)
        if dash:
            band.setLineStyle(Qt.PenStyle.DashLine)
        band.setToGeometry(geom, self.layer)
        self.items.append(band)
        return band

    def show(self, plan):
        """Draw `plan` (what was drawn before goes). Returns True when something was drawn."""
        self.clear()
        if plan is None or not getattr(plan, "ok", False) or not (plan.preview or plan.removed):
            return False   # a delete with nothing to join has only the precinct that goes: drawn too (review5 Low 3)
        shapes = []
        for g in plan.removed.values():
            if g is not None and not g.isEmpty():
                self._band(g, RED, 2, fill=QColor(229, 57, 53, 200), brush=Qt.BrushStyle.BDiagPattern, dash=True)
                shapes.append(g)
        if plan.moved is not None and not plan.moved.isEmpty():
            self._band(plan.moved, ORANGE, 2, fill=ORANGE_FILL)
            shapes.append(plan.moved)
        tr = self._to_map()
        old = {b: a for a, b in plan.renamed.items()}
        for no, g in plan.preview.items():
            if g is None or g.isEmpty():
                continue
            self._band(g, CYAN, 3)
            shapes.append(g)
            try:
                p = g.pointOnSurface().asPoint()
                self.items.append(_Label(self.canvas, tr.transform(p), f"{old[no]} → {no}" if no in old else no))
            except Exception:  # noqa: BLE001 - a label helps; the outline is drawn anyway
                pass   # nosec B110
        box = QgsRectangle()
        box.setNull()
        for g in shapes:
            box.combineExtentWith(g.boundingBox())
        try:
            self.box = tr.transformBoundingBox(box) if not box.isNull() else None
        except Exception:  # noqa: BLE001 - QgsCsException: no zooming then; the drawing stays
            self.box = None
        self.canvas.refresh()
        return bool(shapes)

    def clear(self, restore=False):
        scene = self.canvas.scene()
        for item in self.items:
            if not sip.isdeleted(item) and item.scene() is not None:
                scene.removeItem(item)
        self.items, self.box = [], None
        if restore and self._home is not None:
            self.canvas.setExtent(self._home)
            self.canvas.refresh()
        if restore:
            self._home = None

    # ---- the map view
    def off_screen(self):
        """Is part of the drawn change outside the map view?"""
        return self.box is not None and not self.canvas.extent().contains(self.box)

    def zoom_to(self):
        """Frame the drawn change (the EO's view is remembered: clear(restore=True) goes back to it)."""
        if self.box is None:
            return False
        if self._home is None:
            self._home = QgsRectangle(self.canvas.extent())
        box = QgsRectangle(self.box)
        if box.width() == 0 or box.height() == 0:
            box.grow(max(box.width(), box.height(), 1e-4))
        box.scale(1.25)
        self.canvas.setExtent(box)
        self.canvas.refresh()
        return True

    def zoom_if_off_screen(self):
        return self.zoom_to() if self.off_screen() else False
