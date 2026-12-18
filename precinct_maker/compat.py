"""Small shims so one code base runs on QGIS 3.34+ (PyQt5) and QGIS 4.x (PyQt6).

Rules followed everywhere in COMELEC Cagayan QGIS:
* Qt enums are always written fully scoped (Qt.AlignmentFlag.AlignLeft), which
  both PyQt5 5.15 and PyQt6 accept.
* Fields are created with OGR or memory-layer URIs, or with string_field() below, never with QVariant or
  QMetaType types directly (QVariant.String does not exist in PyQt6, QMetaType fields need QGIS 3.38+).
* Anything newer than QGIS 3.34 is reached through getattr() with a fallback.
"""
from qgis.core import Qgis, QgsTextFormat
from qgis.PyQt.QtGui import QColor, QFont

try:  # PyQt6 / QGIS 4
    from qgis.PyQt.QtGui import QAction, QShortcut  # noqa: F401
except ImportError:  # PyQt5 / QGIS 3
    from qgis.PyQt.QtWidgets import QAction, QShortcut  # noqa: F401

QGIS_INT = Qgis.QGIS_VERSION_INT


def string_field(name, length=0):
    """A text QgsField: with QMetaType on QGIS 3.38+ and 4, with QVariant on 3.34 and 3.36 (which take no other)."""
    from qgis.core import QgsField
    if QGIS_INT >= 33800:
        from qgis.PyQt.QtCore import QMetaType
        return QgsField(name, QMetaType.Type.QString, len=length)
    from qgis.PyQt.QtCore import QVariant
    return QgsField(name, QVariant.String, len=length)


def flush_deleted():
    """Delete now what Qt was asked to delete later. QGIS closes the file of a layer that is gone in such an object
    (its OGR connection pool), and Qt deletes them only when its event loop runs: while the add-on works in one go
    (Start all, a kit), the file stays open, and Windows cannot remove or rename an open file."""
    from qgis.core import QgsApplication
    from qgis.PyQt.QtCore import QEvent
    kind = QEvent.Type.DeferredDelete
    QgsApplication.sendPostedEvents(None, getattr(kind, "value", kind))   # an int on PyQt5, an enum on PyQt6


# ------------------------------------------------------------------ outside text, shown as written
# Text the add-on did not write itself (the AI's words; a number, name or path from a file the EO opened: the POP, a
# CSV, the workspace's fields) is never read as HTML by Qt or QGIS: it never shows a tag as formatting, loads a
# picture or a file (a web address, file://, \\host\share), or makes a link act on a click. Only text the add-on
# writes may be rich text, with every outside value in it escaped.

def bar_text(text):
    """Text for a place that always reads HTML: QGIS's message bar (its text browser reads the title and the text
    as HTML, on QGIS 3.34 and 4.x alike), or an outside value inside the add-on's own rich text. Every '&' and '<' is
    escaped, so the text shows exactly as written: no tag, picture or link in it is ever read."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;")


def as_written(text):
    """Text for a Qt place that guesses its format: a QLabel or QMessageBox left on automatic (QMessageBox.warning
    and its kind), a tooltip, the label of QInputDialog or QProgressDialog. Qt reads such text as HTML when it looks
    like HTML. Text with no '<' or '&' is left as it is (Qt shows it as plain text, as before); other text is escaped
    and marked as rich text, spaces and line breaks kept, so it too shows exactly as written."""
    text = str(text)
    if "<" not in text and "&" not in text:
        return text
    return "<p style='white-space:pre-wrap'>" + bar_text(text) + "</p>"


def log_warning(text):
    """One line in QGIS's log (the COMELEC Cagayan QGIS tab): something went wrong that does not stop the work."""
    from qgis.core import Qgis, QgsMessageLog
    QgsMessageLog.logMessage(log_text(text), "COMELEC Cagayan QGIS", Qgis.MessageLevel.Warning)


def drop_redo(stack):
    """Forget what an undo stack's Redo would put back; Qt has no call for it. A step marked obsolete is pushed: the
    push removes the undone steps, and Qt deletes the obsolete step at once (QgsVectorLayer.destroyEditCommand does
    the same)."""
    if stack is None or not stack.canRedo():
        return
    try:  # PyQt6 / QGIS 4
        from qgis.PyQt.QtGui import QUndoCommand
    except ImportError:  # PyQt5 / QGIS 3
        from qgis.PyQt.QtWidgets import QUndoCommand
    step = QUndoCommand()
    step.setObsolete(True)
    stack.push(step)


def roll_back(lyr, stop=True):
    """Drop a layer's unsaved edits for good. When the layer stays ready to edit (`stop` False), QGIS would keep them
    for its Redo, and the panel's Redo would offer an edit that could not be saved, or was refused."""
    done = lyr.rollBack(stop)
    drop_redo(lyr.undoStack())
    return done


def log_text(text):
    """Text for QGIS's Log Messages panel (QgsMessageLog.logMessage). QGIS 3 reads every message there as HTML,
    and a link in it opens on a click; QGIS 4 shows a message as written unless told otherwise."""
    return bar_text(text) if QGIS_INT < 40000 else str(text)


def plain_box(box):
    """A QMessageBox whose text and informative text both show as written: call it after setting them (a box made
    by hand; QMessageBox.warning and its kind take as_written instead)."""
    from qgis.PyQt.QtCore import Qt
    from qgis.PyQt.QtWidgets import QLabel
    box.setTextFormat(Qt.TextFormat.PlainText)
    for name in ("qt_msgbox_label", "qt_msgbox_informativelabel"):   # the same names on Qt 5 and Qt 6
        label = box.findChild(QLabel, name)
        if label is not None:
            label.setTextFormat(Qt.TextFormat.PlainText)
    return box


def exec_dialog(dialog):
    """QDialog.exec() on PyQt6, exec_() fallback on old PyQt5 builds."""
    run = getattr(dialog, "exec", None) or getattr(dialog, "exec_")
    return run()


def layer_filter(kind):
    """Layer filter for QgsMapLayerComboBox: kind = 'PolygonLayer', 'VectorLayer', ..."""
    flt = getattr(getattr(Qgis, "LayerFilter", None), kind, None)
    if flt is None:
        from qgis.core import QgsMapLayerProxyModel
        flt = getattr(QgsMapLayerProxyModel, kind)
    return flt


def no_geometry_flag():
    """QgsFeatureRequest 'no geometry' flag (moved to Qgis.FeatureRequestFlag in 3.36)."""
    flag = getattr(getattr(Qgis, "FeatureRequestFlag", None), "NoGeometry", None)
    if flag is None:
        from qgis.core import QgsFeatureRequest
        flag = QgsFeatureRequest.NoGeometry
    return flag


def set_split_policy(layer, field_name, policy):
    """policy: 'Duplicate', 'DefaultValue', 'UnsetField' or 'GeometryRatio' (QGIS 3.30+)."""
    enum = getattr(Qgis, "FieldDomainSplitPolicy", None)
    idx = layer.fields().indexOf(field_name)
    if enum is None or idx < 0 or not hasattr(layer, "setFieldSplitPolicy"):
        return
    value = getattr(enum, policy, None)
    if value is not None:
        layer.setFieldSplitPolicy(idx, value)


def text_format(size, bold=False, color="#000000", family="Calibri", italic=False,
                buffer_color=None, buffer_size=0.8):
    fmt = QgsTextFormat()
    font = QFont(family)
    font.setBold(bold)
    font.setItalic(italic)
    fmt.setFont(font)
    fmt.setSize(size)
    fmt.setSizeUnit(Qgis.RenderUnit.Points)
    fmt.setColor(QColor(color))
    if buffer_color:
        buf = fmt.buffer()
        buf.setEnabled(True)
        buf.setSize(buffer_size)
        buf.setColor(QColor(buffer_color))
        fmt.setBuffer(buf)
    return fmt


def distance_unit_meters():
    unit = getattr(getattr(Qgis, "DistanceUnit", None), "Meters", None)
    if unit is None:
        from qgis.core import QgsUnitTypes
        unit = QgsUnitTypes.DistanceMeters
    return unit


def label_property(name):
    """Data-defined label property key, e.g. 'Show' (enum moved between versions)."""
    from qgis.core import QgsPalLayerSettings
    holder = getattr(QgsPalLayerSettings, "Property", QgsPalLayerSettings)
    return getattr(holder, name)
