"""The COMELEC Cagayan QGIS panel: five numbered steps and a built-in guide."""
import datetime
import functools
import hashlib
import html
from html import escape as html_escape   # import_pop's report is built in a variable named html
import os
import re
import sqlite3
import time
import traceback

from qgis.core import (Qgis, QgsCoordinateTransform, QgsFeature, QgsFeatureRequest, QgsFeedback, QgsGeometry, QgsMapLayer,
                       QgsMessageLog, QgsPointXY, QgsProject, QgsRectangle, QgsSettings,
                       QgsVectorLayer, QgsWkbTypes)
from qgis.gui import (QgsCollapsibleGroupBox, QgsDockWidget, QgsFieldComboBox, QgsFileWidget, QgsMapLayerComboBox,
                      QgsMapTool,
                      QgsMapToolEmitPoint, QgsMapToolIdentifyFeature, QgsMapToolPan, QgsMapToolZoom, QgsMessageBar,
                      QgsRubberBand)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QEvent, QPoint, QRect, QSize, QStringListModel, Qt, QTimer, QUrl, pyqtSignal
from qgis.PyQt.QtGui import QColor, QCursor, QDesktopServices, QFont, QIcon, QKeySequence, QPalette
from qgis.PyQt.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QCompleter, QDoubleSpinBox,
                                 QFormLayout, QFrame, QGridLayout, QLayout,
                                 QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressBar,
                                 QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStyle,
                                 QStyleOptionButton, QStylePainter, QTabWidget, QTableWidget, QTableWidgetItem,
                                 QTextBrowser, QToolButton, QVBoxLayout, QWidget, QDialog, QInputDialog, QListWidget,
                                 QMenu, QProgressDialog)

from . import (ai_job, atlas, basemaps, comments, eo_mode, eo_steps, finetune, layouts, locks, pop_import, pop_table,
               precincts, quick, returns, schema, snapshots, validate, workspace)
from . import preview   # item 6: the change drawn on the map before approving
from .tools import drag_tool   # drag a boundary (phase 2, #7)
from .tools import adjust_tool  # adjust boundary (1.5.0): anchor and bend points
from .tools import point_tool   # move a voting center (1.5.0-beta2): a drag, saved at once
from .compat import (QShortcut, as_written, bar_text, exec_dialog, layer_filter, log_text, log_warning,
                     no_geometry_flag, plain_box, roll_back)
from .dialogs import (AtlasCheckDialog, AtlasDoneDialog, ChooseBarangaysDialog, FitTable, PopImportDialog,
                      RenumberDialog, ReportDialog, VoteCenterDialog, atlas_question, CLUSTER_KEPT_LINE, DRAW_HINT,
                      NOTHING_LINE, STILL_HINT)
from . import voting_centers
from .inputs import GUESS   # the Setup tab's field guesses, shared with the folder scan (beta8)

HERE = os.path.dirname(__file__)
HELP = os.path.join(HERE, "help", "index.html")
WHATS_NEW = os.path.join(HERE, "help", "whats_new.html")
LOG_TAG = "COMELEC Cagayan QGIS"
SOMETHING_WRONG = "Something went wrong; your work is saved. Undo is available."
UNEXPECTED = []   # the unexpected errors the panel caught (Python details), newest last: for the tests

FIELD_LABELS = [("brgy", "Barangay name *"), ("brgy_code", "Barangay PSGC code"),
                ("citymun", "City/Municipality name *"), ("citymun_code", "City/Mun code"),
                ("prov", "Province"), ("prov_code", "Province code"), ("reg", "Region"), ("reg_code", "Region code")]
# Titles only on every map (the PES's rule, question 3 of 5 Dec 2026): the names saved by 1.2 (eo_name, pes_name)
# are no longer read or written, and are left where they are (not deleted)
SETTING_KEYS = ["eo_title", "pes_title", "office_address", "logo_path", "data_sources"]


def _wrap(text):
    lab = QLabel(text)
    lab.setWordWrap(True)
    lab.setTextFormat(Qt.TextFormat.RichText)
    lab.setOpenExternalLinks(False)
    return lab


def _can_save(gpkg):
    """False when the map file cannot be saved: the file is read-only or its folder cannot be written (SQLite writes
    its journal beside it), as step 1's checks find (eo_steps.kit_checks). QGIS cannot be asked: once one layer of a
    read-only GeoPackage is open, it reports the file's other layers as editable (seen on QGIS 4.4)."""
    if not gpkg:
        return True
    return os.access(gpkg, os.W_OK) and eo_steps._writable(os.path.dirname(os.path.abspath(gpkg)))


def _button(text, slot, tip=""):
    b = WrapButton(text)
    b.clicked.connect(lambda _checked=False: _guarded(slot, b))
    if tip:
        b.setToolTip(tip)
    return b


def pick_key_file(parent):
    """Install a key file: the file chosen, or "" (the tests replace it)."""
    from qgis.PyQt.QtWidgets import QFileDialog
    path, _f = QFileDialog.getOpenFileName(parent, "Install a key file", os.path.expanduser("~"),
                                           "Key file (*.key);;All files (*)")
    return path


def save_key_file(parent):
    """Make a key file: where to save it, or "" (the tests replace it)."""
    from qgis.PyQt.QtWidgets import QFileDialog
    path, _f = QFileDialog.getSaveFileName(parent, "Make a key file for another computer",
                                           os.path.join(os.path.expanduser("~"), eo_mode.KEY_NAME),
                                           "Key file (*.key)")
    return path


# EO mode (1.4.0): the right-click entries the EO keeps; the others change the POP's data, or are the AI's
EO_MENU = ("Give land to a neighbour", "Adjust its boundary", "Describe its territory", "Checked on the ground",
           "Edit attributes")


def _eo_menu(entries):
    return [(text, target) for text, target in entries if text.startswith(EO_MENU)]


def _fill_menu(menu, entries, owner):
    """Right-click entries: (text, action), (text, [entries]) as a submenu (greyed out when empty), (text, None)
    greyed out. Each action runs under the plain-error net."""
    for text, target in entries:
        if isinstance(target, list):
            sub = menu.addMenu(text)
            _fill_menu(sub, target, owner)
            sub.setEnabled(bool(target))
        else:
            act = menu.addAction(text)
            act.setEnabled(target is not None)
            if target is not None:
                act.triggered.connect(lambda _c=False, fn=target: _guarded(fn, owner))


def unexpected(parent=None):
    """An error nobody planned for, inside an except block: one plain sentence for the EO, never QGIS's Python error
    window (Part 3A, 5). The Python details stay behind "Show Details..." and in the log (View > Panels > Log
    Messages, tab COMELEC Cagayan QGIS), for the PES."""
    detail = traceback.format_exc()
    UNEXPECTED.append(detail)
    QgsMessageLog.logMessage(log_text(detail), LOG_TAG, Qgis.MessageLevel.Critical)
    box = QMessageBox(parent)
    box.setWindowTitle(LOG_TAG)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setText(SOMETHING_WRONG)
    box.setInformativeText("If it happens again, tell the PES what you were doing just before. The details below "
                           "are for the PES.")
    box.setDetailedText(detail)
    box.setEscapeButton(box.addButton(QMessageBox.StandardButton.Ok))
    exec_dialog(box)


def _guarded(slot, owner=None):
    """Run a button's action; an unexpected error becomes the plain message, not a Python error window."""
    try:
        return slot()
    except Exception:  # noqa: BLE001 - the last net under every panel button
        parent = owner.window() if owner is not None and not sip.isdeleted(owner) else None
        unexpected(parent)
        return None


def _plain(text):
    """A plan or proposal in the EO's words: no field names (the AI's own text, or a proposal saved by an older
    version, may still say COVERAGE)."""
    text = str(text or "").replace(" (COVERAGE)", "").replace("COVERAGE", "territory description")
    # older plans and proposals said "boundary description": the panel says "territory description" (Part 3A, 4)
    return text.replace("boundary description", "territory description").replace("Boundary description",
                                                                                "Territory description")


def choose_item(parent, title, label, items, ok_text):
    """Choose one item from a list, with the OK button named after the action ("Change number"), never a bare OK
    (Part 3A, 3). Returns (item, ok) like QInputDialog.getItem; the tests replace it."""
    dlg = QInputDialog(parent)
    dlg.setWindowTitle(title)
    dlg.setLabelText(as_written(label))   # it names a precinct from the file: shown as written
    dlg.setComboBoxItems(list(items))
    dlg.setComboBoxEditable(False)
    dlg.setOkButtonText(ok_text)
    dlg.setCancelButtonText("Cancel")
    ok = bool(exec_dialog(dlg))
    return dlg.textValue(), ok


def ask_text(parent, title, label, ok_text, tick="", required=False):
    """One line of text, with the OK button named after the action. Returns (text, ok) like QInputDialog.getText;
    the tests replace it. `tick`: a tick box under the line, unticked ("Also lock it as final"): then returns
    (text, ok, ticked). `required`: the button stays greyed until something is typed (Unlock's reason)."""
    dlg = QInputDialog(parent)
    dlg.setWindowTitle(title)
    dlg.setLabelText(as_written(label))   # it names a precinct from the file: shown as written
    dlg.setInputMode(QInputDialog.InputMode.TextInput)
    dlg.setOkButtonText(ok_text)
    dlg.setCancelButtonText("Cancel")
    box = None
    if tick:
        box = QCheckBox(tick)
        box.setAccessibleName(tick)
        lay = dlg.layout()                      # the label, the line, the buttons: the tick box goes above the buttons
        if lay is not None:
            lay.insertWidget(max(lay.count() - 1, 0), box)
    if required:
        from qgis.PyQt.QtWidgets import QDialogButtonBox
        bb = dlg.findChild(QDialogButtonBox)
        btn = bb.button(QDialogButtonBox.StandardButton.Ok) if bb is not None else None
        if btn is not None:
            btn.setEnabled(False)
            dlg.textValueChanged.connect(lambda t, b=btn: b.setEnabled(bool(t.strip())))
    ok = bool(exec_dialog(dlg))
    if tick:
        return dlg.textValue(), ok, bool(box is not None and box.isChecked())
    return dlg.textValue(), ok


def ask_place(parent, where):
    """A new sitio or purok (1.5.0-beta2, EO mode): its name and its type in one small box. The type follows the name's
    first word ("Purok 5" -> Purok) until it is chosen from the list. Returns (name, type, ok); the tests replace it."""
    from qgis.PyQt.QtWidgets import QDialogButtonBox
    dlg = QDialog(parent)
    dlg.setWindowTitle("Add a sitio / purok")
    name, kind = QLineEdit(), QComboBox()
    name.setAccessibleName("Name of the sitio or purok")
    name.setPlaceholderText("For example: Purok 5, Sitio Centro")
    kind.setAccessibleName("Type")
    kind.addItems(schema.PLACE_TYPES)
    words = {k.split()[0].lower(): k for k in schema.PLACE_TYPES}
    words["village"] = "Subdivision / Village"
    chosen = []
    kind.activated.connect(lambda _i: chosen.append(True))

    def follow(text):
        first = text.strip().split(" ")[0].lower() if text.strip() else ""
        if first in words and not chosen:
            kind.setCurrentText(words[first])
    name.textChanged.connect(follow)
    form = QFormLayout()
    form.addRow("Name", name)
    form.addRow("Type", kind)
    lay = QVBoxLayout(dlg)
    lay.addWidget(QLabel(as_written(f"A new place in {where}, where you clicked.")))
    lay.addLayout(form)
    box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    ok_btn = box.button(QDialogButtonBox.StandardButton.Ok)
    ok_btn.setText("Add it")
    ok_btn.setEnabled(False)
    name.textChanged.connect(lambda t: ok_btn.setEnabled(bool(t.strip())))
    box.accepted.connect(dlg.accept)
    box.rejected.connect(dlg.reject)
    lay.addWidget(box)
    name.setFocus()
    ok = bool(exec_dialog(dlg))
    return name.text().strip(), kind.currentText(), ok


def ask_reason(parent, title, text, ok_text):
    """An optional reason in one short box (Reject... in Review and on a pin, plan #5): the question above it wraps,
    so a long proposal still fits a 1366x768 laptop; the button is named after the action. Enter presses it, Esc
    cancels. Returns (reason, ok) like ask_text; the tests replace it."""
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    lay = QVBoxLayout(dlg)
    question = QLabel(text)
    question.setWordWrap(True)
    question.setTextFormat(Qt.TextFormat.PlainText)
    question.setAccessibleName("Question")
    lay.addWidget(question)
    edit = QLineEdit()
    edit.setAccessibleName("Reason")
    edit.setPlaceholderText("Why? (optional)")
    lay.addWidget(edit)
    row = QHBoxLayout()
    row.addStretch(1)
    do = QPushButton(ok_text)
    do.setDefault(True)
    do.clicked.connect(dlg.accept)
    cancel = QPushButton("Cancel")
    cancel.setAutoDefault(False)
    cancel.clicked.connect(dlg.reject)
    row.addWidget(do)
    row.addWidget(cancel)
    lay.addLayout(row)
    dlg.resize(480, 180)
    ok = bool(exec_dialog(dlg))
    return edit.text().strip(), ok


# one-time tips about the new features (Part 3A, 10): shown until the EO presses "Got it" or uses the feature;
# "Show the tips again" in the Guide tab brings them back (for a training or a trial)
TIPS = {
    # the tool strip (1.5.0-beta2): under the icons, until Got it or the first H
    "strip": ("tools", "<b>New: the tools are icons.</b> Point at one to see what it does. Press <b>H</b> to move the "
                       "map, and <b>H</b> again to go back to your tool."),
    "command": ("command box", "<b>New: type what you want</b>, e.g. <i>merge 214A 215A</i>. The line under the box "
                               "says what will happen before you press the button; <b>?</b> lists every command."),
    "comment": ("comment window", "<b>New: one window.</b> If your text is a clear command, you can do it now; "
                                  "anything else goes to the AI as a comment."),
}
TIPS["pop"] = ("POP check", "<b>New: Check POP file, then see what will change.</b> Check POP file reads a file and "
                            "says GOOD TO USE, CAN BE USED or CANNOT BE USED YET, with the row of each problem. Import "
                            "POP then lists what will change on the map before anything is written: voters, "
                            "spin-offs, voting centers, numbers still to draw. It never moves, adds or deletes a "
                            "precinct, and one Undo takes it back.")
TIPS["atlas"] = ("barangay atlas", "<b>New: the barangay atlas.</b> One PDF with a page for each barangay. "
                                   "<b>Check first</b> lists what each page would get wrong, and changes nothing. "
                                   "<b>Make the atlas</b> checks again, and asks before it prints a page marked DRAFT.")
TIP_GROUP = "precinct_maker/tips/"
# street blocks (phase 2, #8): shown under "<barangay> uses street blocks" the first time a barangay uses them
TIPS["blocks"] = ("street blocks", "<b>New: street blocks.</b> This barangay is cut into blocks along its roads, and "
                                   "each precinct is its blocks joined together. Land now moves in whole blocks (Give "
                                   "land, or Drag a boundary in More), so precincts never get gaps or overlaps.")
# drag a boundary (phase 2, #7): shown under Fine-tune the first time the tool is on, until it is used or Got it
TIPS["drag"] = ("drag a boundary", "<b>New: drag a boundary</b> in three steps: hover a boundary · press and drag · "
                                   "release. The cursor becomes a two-way arrow on the line between two precincts; "
                                   "each street block you pass changes side. Right-click or Esc cancels; Undo "
                                   "reverses it.")
# adjust boundary (1.5.0): shown at the top of step 2 the first time the tool is on, until it is used or Got it
TIPS["adjust"] = ("adjust boundary", "<b>New: Adjust boundary.</b> Pick a precinct; its boundary shows its points. "
                                     "<b>Anchor points</b> (blue squares) can be moved but not removed. <b>Bend "
                                     "points</b> (white dots) bend a side: click a side to add one, right-click one to "
                                     "remove it. Drag a point: green land is gained, red land is given. Undo reverses "
                                     "it.")


def tip_seen(key):
    return QgsSettings().value(TIP_GROUP + key, False, type=bool)


def reset_tips():
    s = QgsSettings()
    for key in TIPS:
        s.remove(TIP_GROUP + key)


class Tip(QFrame):
    """A one-time tip in a light-blue box with a "Got it" button. It waits while Clean view hides the words."""

    def __init__(self, key, parent=None):
        super().__init__(parent)
        self.key = key
        self._wanted, self._quiet = not tip_seen(key), False
        name, text = TIPS[key]
        self.setObjectName("Tip")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet("QFrame#Tip { background: #e8f1fb; border: 1px solid #7aa7d9; border-radius: 3px; } "
                           "QFrame#Tip QLabel { color: #10325a; }")
        self.label = _wrap(text)
        self.label.setAccessibleName(f"Tip: {name}")
        self.got = QPushButton("Got it")
        self.got.setAccessibleName(f"Got it: {name} tip")   # one name per tip, for accessibility tools
        self.got.clicked.connect(self.done)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.addWidget(SpillRow(self.label, self.got))   # Got it under the text on a narrow panel
        if not self._wanted:
            super().setVisible(False)     # a wanted tip shows with its panel: shown here, it would be a window of its
                                          # own, and Qt hides that (setVisible) as it goes into the panel

    def done(self, *_):
        QgsSettings().setValue(TIP_GROUP + self.key, True)
        self.setVisible(False)

    def again(self):
        self.setVisible(not tip_seen(self.key))

    def setVisible(self, on):  # noqa: N802 - Qt override
        self._wanted = bool(on)
        super().setVisible(self._wanted and not self._quiet)

    def set_quiet(self, quiet):
        """Clean view is on (True) or off."""
        self._quiet = quiet
        self.setVisible(self._wanted)


# Needs your attention (the owner's decision of 8 December, question 8): what each entry says, by kind
ATTENTION_BATCH = 10        # rows made at a time: the first ones at once, the next ones as the list is scrolled down
ATTENTION_LINES = 6         # the list is never taller than this many lines of text: past it, it scrolls (the box
                            # sits above every step, so it must not make the panel grow; the owner, 8 December)
def _bold_entry(text):
    """An entry's words from pop_import.UNPLACED_TEXT (the import's preview says them too), with the box's bold."""
    return text.replace("{prc}", "<b>{prc}</b>", 1).replace("Check POP file...", "<b>Check POP file...</b>")


ATTENTION_TEXT = {
    "gone": "<b>{prc}</b>, {brgy}: no longer in the POP. Merge its territory into a neighbour, or delete it.",
    # a barangay that is not one of the map's: the same words as the import's preview (review4 Low 6)
    **{k: _bold_entry(pop_import.UNPLACED_TEXT[k]) for k in ("off_map", "no_brgy", "conflict")},
    "new": "<b>{prc}</b>, {brgy}: new in the POP, no territory yet. Draw it by changing the neighbouring territories, "
           "or by splitting one mother precinct.",
    # a first import's POP precincts, and any the earlier POP had too (the old Still to draw line's words)
    "todraw": "<b>{prc}</b>, {brgy}: still to draw. Draw it in its barangay; a new precinct takes the next POP number "
              "by itself.",
}


class AttentionList(QScrollArea):
    """The entries of Needs your attention: as tall as they are, never taller than ATTENTION_LINES lines of text;
    past that the list scrolls, so the box keeps a fixed, modest height however many entries there are."""

    def __init__(self):
        super().__init__()
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)   # the rows wrap instead
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)   # never taller; less if it must
        self._width = -1

    def cap(self):
        return ATTENTION_LINES * self.fontMetrics().lineSpacing()

    def sizeHint(self):  # noqa: N802 - Qt override
        w, width = self.widget(), self.viewport().width()
        h = 0
        if w is not None:
            h = w.heightForWidth(width) if w.hasHeightForWidth() and width > 0 else w.sizeHint().height()
        return QSize(super().sizeHint().width(), min(self.cap(), max(h, 0)) + 2 * self.frameWidth())

    def minimumSizeHint(self):  # noqa: N802 - Qt override: the width is the rows'; on a short screen two lines do
        least = 2 * self.fontMetrics().lineSpacing() + 2 * self.frameWidth()
        return QSize(super().minimumSizeHint().width(), min(self.sizeHint().height(), least))

    def resizeEvent(self, event):  # noqa: N802 - Qt override: narrower rows are taller
        super().resizeEvent(event)
        if self.viewport().width() != self._width:
            self._width = self.viewport().width()
            self.updateGeometry()

    def eventFilter(self, obj, event):  # noqa: N802 - Qt override
        """The rows laid out again (a row's Show moved beside or under its text as the scroll bar came or went): the
        list's height is asked again, or it would keep the old one."""
        if obj is self.widget() and event.type() == QEvent.Type.LayoutRequest:
            self.updateGeometry()
        return super().eventFilter(obj, event)


class Attention(QFrame):
    """Needs your attention: a box at the top of the panel, above the steps, so it is seen in every step. It lists
    each drawn precinct that is no longer in the POP, each POP precinct whose barangay is not on the map or whose
    code and name disagree, and each POP precinct with no territory yet: new against the earlier POP (the hint to draw
    it by changing the neighbouring territories or by splitting one mother precinct), or still to draw (a first
    import's, in the old Still to draw line's words). Every entry names the precinct and its
    barangay, says what to do, and has its own Show, in a list that scrolls past a few lines. Rows are made only as
    the list is scrolled to them, and kept to be filled again: a refresh with the same entries changes nothing. An
    entry is gone once it is done (drawn, merged or deleted, and saved), and the box is hidden when there is none."""

    def __init__(self, show, parent=None):
        super().__init__(parent)
        self.setObjectName("Attention")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet("QFrame#Attention { background: #fff4df; border: 1px solid #d79b2b; border-radius: 3px; } "
                           "QLabel#AttentionText { color: #4a2f00; } "     # not the Show buttons' own text
                           "QWidget#AttentionRows { background: transparent; }")
        self.setAccessibleName("Needs your attention")
        self._show = show
        self.entries, self._keys, self.shown = [], [], 0
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        self.title = _wrap("")
        self.title.setObjectName("AttentionText")
        lay.addWidget(self.title)
        self.list = AttentionList()
        self.list.setAccessibleName("Needs your attention: the list")
        self.list.viewport().setAutoFillBackground(False)
        inner = QWidget()
        inner.setObjectName("AttentionRows")
        inner.setAutoFillBackground(False)
        self._rows_lay = QVBoxLayout(inner)
        self._rows_lay.setContentsMargins(0, 0, 0, 0)
        self.list.setWidget(inner)
        self.list.verticalScrollBar().valueChanged.connect(self._scrolled)
        lay.addWidget(self.list)
        self.labels, self.buttons, self.rows = [], [], []
        self.setVisible(False)

    def _make_rows(self, upto):
        """Rows 0 .. upto-1 exist: made once, then only filled again."""
        while len(self.rows) < upto:
            i = len(self.rows)
            lab = _wrap("")
            lab.setObjectName("AttentionText")
            btn = _button("Show", lambda i=i: self._show(self.entries[i]), "Go to this precinct, or to its barangay, "
                          "on the map")
            row = SpillRow(lab, btn)
            row.setVisible(False)
            self._rows_lay.addWidget(row)
            self.labels.append(lab)
            self.buttons.append(btn)
            self.rows.append(row)
            self._keys.append(None)

    def _fill_rows(self):
        self._make_rows(self.shown)
        for i, (lab, btn, row) in enumerate(zip(self.labels, self.buttons, self.rows)):
            if i < self.shown:
                e = self.entries[i]
                key = (e["kind"], e["prc"], e["brgy"])
                if self._keys[i] != key:   # a row keeps its text while its entry stays the same
                    self._keys[i] = key
                    lab.setText(ATTENTION_TEXT[e["kind"]].format(prc=html_escape(e["prc"]),
                                                                 brgy=html_escape(e["brgy"] or "(no barangay)")))
                    btn.setAccessibleName(f"Show {e['prc']}")
            if row.isHidden() == (i < self.shown):
                row.setVisible(i < self.shown)
        self._rows_lay.invalidate()        # its height for the width is worked out again: fewer rows, a shorter list
        self.list.updateGeometry()

    def _scrolled(self, value):
        """Near the end of the rows made so far: the next ones, until every entry has its row and its Show."""
        sb = self.list.verticalScrollBar()
        if self.shown < len(self.entries) and value >= sb.maximum() - self.list.fontMetrics().lineSpacing() * 2:
            self.shown = min(len(self.entries), self.shown + ATTENTION_BATCH)
            self._fill_rows()

    def fill(self, entries):
        """Show these entries ([{kind, prc, brgy, ...}], in the order to show them); hidden when there is none."""
        if entries == self.entries:        # the same entries (most refreshes): nothing to do
            self.setVisible(bool(entries))
            return
        self.entries = list(entries)
        n = len(entries)
        self.title.setText(f"<b>Needs your attention ({n})</b>")
        self.shown = min(n, max(self.shown, ATTENTION_BATCH))
        self._fill_rows()
        self.setVisible(bool(n))


class Reflow(QWidget):
    """Buttons in two columns when both fit side by side, in one column when the panel is narrow.

    items: (widget, full_row) pairs; a full_row widget spans the whole row. Nothing is ever squeezed below its
    readable width: the panel's horizontal scroll bar is the last resort, never clipping.
    """

    def __init__(self, items):
        super().__init__()
        self._items = items
        self._hidden = set()          # EO mode (1.4.0): items not shown, and given no place in the grid
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        # the layout must not pin this widget to its two-column minimum, or it could never drop to one column
        self._grid.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._cols = 0
        self._place(2)

    @property
    def columns(self):
        return self._cols

    def hide_items(self, hidden=()):
        """Hide these items and close up the places they leave (EO mode); () shows every item again."""
        self._hidden = set(hidden)
        for w, _full in self._items:
            w.setVisible(w not in self._hidden)
        cols, self._cols = self._cols or 2, 0
        self._place(cols)

    def _shown(self):
        return [(w, full) for w, full in self._items if w not in self._hidden]

    def _two_column_width(self):
        halves = [w.sizeHint().width() for w, full in self._shown() if not full]
        return 2 * max(halves, default=0) + max(self._grid.horizontalSpacing(), 6)

    def _place(self, cols):
        if cols == self._cols:
            return
        self._cols = cols
        for w, _full in self._items:
            self._grid.removeWidget(w)
        r = c = 0
        for w, full in self._shown():
            if full:
                if c:
                    r, c = r + 1, 0
                self._grid.addWidget(w, r, 0, 1, cols)
                r += 1
            else:
                self._grid.addWidget(w, r, c)
                c += 1
                if c == cols:
                    r, c = r + 1, 0
        self._grid.setColumnStretch(0, 1)
        self._grid.setColumnStretch(1, 1 if cols == 2 else 0)
        self.updateGeometry()

    def minimumSizeHint(self):  # noqa: N802 - Qt override: the one-column width
        width = max((w.minimumSizeHint().width() for w, _full in self._shown()), default=0)
        return QSize(width, self._grid.minimumSize().height())

    def sizeHint(self):  # noqa: N802 - Qt override
        return QSize(self._two_column_width(), self._grid.sizeHint().height())

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        self._place(2 if event.size().width() >= self._two_column_width() else 1)
        super().resizeEvent(event)


class SpillRow(QWidget):
    """Widgets on one line, the first one stretching; on a narrow panel the last one moves under the others, right-
    aligned, so nothing is cut off and the panel does not scroll sideways for it. Used for the command box + "?" +
    Run, the barangay list + Zoom to it, and a tip + Got it (at 240 px on screen the one-line rows needed up to 247 px
    where 200 px were visible)."""

    def __init__(self, *widgets):
        super().__init__()
        self._widgets = widgets
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        # as in Reflow: the layout must not pin this widget to the one-line width, or it could never take two lines
        self._grid.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._grid.setColumnStretch(0, 1)
        self._rows = 0
        self._place(1)

    @property
    def rows(self):
        return self._rows

    def _spacing(self):
        return max(self._grid.horizontalSpacing(), 6)

    @staticmethod
    def _min(w):
        return max(w.minimumWidth(), w.minimumSizeHint().width())

    def _one_line_width(self):
        first, *middle, last = self._widgets
        return (self._min(first) + sum(w.sizeHint().width() for w in middle) + self._min(last)
                + self._spacing() * (len(self._widgets) - 1))

    def _place(self, rows):
        if rows == self._rows:
            return
        self._rows = rows
        for w in self._widgets:
            self._grid.removeWidget(w)
        *front, last = self._widgets
        for c, w in enumerate(front):
            if c:
                self._grid.addWidget(w, 0, c, Qt.AlignmentFlag.AlignTop)
            else:
                self._grid.addWidget(w, 0, 0)
        if rows == 1:
            self._grid.addWidget(last, 0, len(front), Qt.AlignmentFlag.AlignTop)
        else:
            self._grid.addWidget(last, 1, 0, 1, len(front), Qt.AlignmentFlag.AlignRight)
        self.updateGeometry()

    def relayout(self):
        """After a label changed (Run reads "Change number", wider than "Run")."""
        self.updateGeometry()
        self._place(1 if self.width() >= self._one_line_width() else 2)

    def minimumSizeHint(self):  # noqa: N802 - Qt override: the two-line width
        *front, last = self._widgets
        first, *middle = front
        width = max(self._min(first) + sum(w.sizeHint().width() for w in middle) + self._spacing() * len(middle),
                    self._min(last))
        return QSize(width, self._grid.minimumSize().height())

    def sizeHint(self):  # noqa: N802 - Qt override
        return QSize(self._one_line_width(), self._grid.sizeHint().height())

    def hasHeightForWidth(self):  # noqa: N802 - Qt override: a wrapped tip text grows taller when narrow
        return self._grid.hasHeightForWidth()

    def heightForWidth(self, width):  # noqa: N802 - Qt override
        return self._grid.heightForWidth(width)

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        self._place(1 if event.size().width() >= self._one_line_width() else 2)
        super().resizeEvent(event)


class WrapCheckBox(QCheckBox):
    """A check box whose text wraps on a narrow panel (Qt's own never wraps, so it was cut off or forced a width).

    text() / accessible name stay the full text (tests and screen readers find it); the indicator is drawn by the
    style and the text by a word-wrapped label beside it; clicking the text toggles the box as usual.
    """

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self._label = QLabel(text, self)
        self._label.setTextFormat(Qt.TextFormat.PlainText)   # as a check box's own text: a barangay's name as written
        self._label.setWordWrap(True)
        self._label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        sp = self.sizePolicy()
        sp.setHeightForWidth(True)
        # a check box may not shrink below its size hint (policy Minimum); on Qt 5 (QGIS 3.34) a wrapping label's hint
        # is its whole line, so the box never wrapped and step 4 needed 321 px: let it shrink to its minimum
        sp.setHorizontalPolicy(QSizePolicy.Policy.Preferred)
        self.setSizePolicy(sp)

    def setText(self, text):  # noqa: N802 - keep the wrapped label in step
        super().setText(text)
        if hasattr(self, "_label"):
            self._label.setText(text)

    def _indent(self):
        st = self.style()
        return (st.pixelMetric(QStyle.PixelMetric.PM_IndicatorWidth, None, self)
                + st.pixelMetric(QStyle.PixelMetric.PM_CheckBoxLabelSpacing, None, self))

    def _box_height(self):
        return max(self.style().pixelMetric(QStyle.PixelMetric.PM_IndicatorHeight, None, self),
                   self.fontMetrics().height())

    def hasHeightForWidth(self):  # noqa: N802 - Qt override
        return True

    def heightForWidth(self, width):  # noqa: N802 - Qt override
        return max(self._box_height(), self._label.heightForWidth(max(width - self._indent(), 40)))

    def sizeHint(self):  # noqa: N802 - Qt override
        s = self._label.sizeHint()
        return QSize(self._indent() + s.width(), max(self._box_height(), s.height()))

    def minimumSizeHint(self):  # noqa: N802 - Qt override
        width = self._indent() + min(self._label.sizeHint().width(), 120)
        return QSize(width, self.heightForWidth(width))

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        x = self._indent()
        self._label.setGeometry(x, 0, max(self.width() - x, 1), self.height())
        self._label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        super().resizeEvent(event)

    def hitButton(self, pos):  # noqa: N802 - Qt override: the wrapped text is clickable too
        return self.rect().contains(pos)

    def paintEvent(self, _event):  # noqa: N802 - Qt override: indicator only; the label paints the text
        painter = QStylePainter(self)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        opt.text = ""
        opt.rect.setHeight(self._box_height())
        painter.drawControl(QStyle.ControlElement.CE_CheckBox, opt)


class WrapButton(QPushButton):
    """A push button whose text wraps onto more lines on a narrow panel (Qt's own never wraps, so a long button
    text forced the whole page wider than the panel).

    text() / accessible name stay the full one-line text (tests and screen readers press it by name); the style draws
    the button and a centred, word-wrapped label draws the text; clicks go to the button.
    """

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self._label = QLabel(text, self)
        self._label.setTextFormat(Qt.TextFormat.PlainText)   # as a button's own text: Undo's change as written
        self._label.setWordWrap(True)
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._label.setForegroundRole(QPalette.ColorRole.ButtonText)
        self._label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        sp = self.sizePolicy()
        sp.setHeightForWidth(True)
        # a push button may not shrink below its size hint (policy Minimum), its whole line: straight in a layout a
        # long one never wrapped and widened the step; as WrapCheckBox, let it shrink to its longest word
        sp.setHorizontalPolicy(QSizePolicy.Policy.Preferred)
        self.setSizePolicy(sp)

    def setText(self, text):  # noqa: N802 - keep the wrapped label in step
        super().setText(text)
        if hasattr(self, "_label"):
            self._label.setText(text)

    def _padding(self):
        """Width and height the style adds around a push button's text."""
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        # probe with wide contents: styles clamp small buttons to a minimum width, which is not padding
        probe = QSize(300, self.fontMetrics().height())
        full = self.style().sizeFromContents(QStyle.ContentsType.CT_PushButton, opt, probe, self)
        return max(full.width() - probe.width(), 8), max(full.height() - probe.height(), 4)

    def hasHeightForWidth(self):  # noqa: N802 - Qt override
        return True

    def heightForWidth(self, width):  # noqa: N802 - Qt override
        pw, ph = self._padding()
        return self._label.heightForWidth(max(width - pw, 20)) + ph

    def sizeHint(self):  # noqa: N802 - Qt override: one line when there is room
        pw, ph = self._padding()
        fm = self.fontMetrics()
        return QSize(fm.horizontalAdvance(self.text()) + pw + 4, fm.height() + ph)

    def minimumSizeHint(self):  # noqa: N802 - Qt override: as narrow as the longest word
        pw, _ph = self._padding()
        longest = max((self.fontMetrics().horizontalAdvance(w) for w in self.text().split()), default=0)
        width = max(longest, 48) + pw
        return QSize(width, self.heightForWidth(width))

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        pw, ph = self._padding()
        self._label.setGeometry(pw // 2, ph // 2, max(self.width() - pw, 1), max(self.height() - ph, 1))
        super().resizeEvent(event)

    def paintEvent(self, _event):  # noqa: N802 - Qt override: the button only; the label paints the text
        painter = QStylePainter(self)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        opt.text = ""
        painter.drawControl(QStyle.ControlElement.CE_PushButton, opt)


# ---------------------------------------------------------------------- the tool strip (1.5.0-beta2)
# Every tool is an icon at the top of the panel, the same in every step (docs/panel-redesign/README.md). QGIS's icons
# are drawn for a light toolbar, so the strip is light whatever the computer's theme.
ICONS = os.path.join(HERE, "icons")
QGIS_ICONS = ":/images/themes/default/"
ICON_PX, CELL_PX = 22, 28                         # EO mode's icons then fit on one row of a 370 px panel
NAMES_SETTING = "precinct_maker/names_under_icons"
STRIP_STYLE = ("QFrame#ToolStrip { background: #f3f5f8; border: 1px solid #c3ccd6; border-radius: 4px; } "
               "QFrame#ToolStrip QToolButton { border: 1px solid transparent; border-radius: 3px; padding: 1px; "
               "color: #1b1b1b; } "
               "QFrame#ToolStrip QToolButton:disabled { color: #8a8a8a; } "
               "QFrame#ToolStrip QToolButton:hover { background: #e2ebf6; border-color: #9bb5d6; } "
               "QFrame#ToolStrip QToolButton:focus { border-color: #2f6db5; } "
               "QFrame#ToolStrip QToolButton:checked { background: #cddff4; border-color: #2f6db5; } "
               "QFrame#ToolStrip QToolButton::menu-indicator { image: none; width: 0px; } "   # their label has the ▾
               "QFrame#ToolSep { color: #c3ccd6; }")


def hint_html(title, words, key=""):
    """What shows on pointing at an icon: its name, its key, what it does. The words may hold a precinct's number or a
    barangay's name from the file: shown as written."""
    key = f" &nbsp;<span style='color:#555555'>key <b>{html.escape(key)}</b></span>" if key else ""
    return f"<b>{html.escape(title)}</b>{key}<br>{html.escape(words)}"


class Flow(QLayout):
    """Widgets left to right, onto the next row where the panel is too narrow for one row (Qt has no such layout)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items = []
        self.setSpacing(0)                        # each icon has its own edge
        self.setContentsMargins(2, 2, 2, 2)

    def addItem(self, item):  # noqa: N802 - Qt override
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, i):  # noqa: N802 - Qt override
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i):  # noqa: N802 - Qt override
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def hasHeightForWidth(self):  # noqa: N802 - Qt override
        return True

    def heightForWidth(self, width):  # noqa: N802 - Qt override
        return self._place(QRect(0, 0, width, 0), move=False)

    def setGeometry(self, rect):  # noqa: N802 - Qt override
        super().setGeometry(rect)
        self._place(rect)

    def minimumSize(self):  # noqa: N802 - Qt override: one icon on each row, the widest
        m, size = self.contentsMargins(), QSize()
        for it in self._items:
            if not it.isEmpty():                  # empty: hidden
                size = size.expandedTo(it.minimumSize())
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def sizeHint(self):  # noqa: N802 - Qt override
        return self.minimumSize()

    def _place(self, rect, move=True):
        """Put every widget in its place (move=False: only work it out). Returns the height they take."""
        r = rect.marginsRemoved(self.contentsMargins())
        x, y, row = r.x(), r.y(), 0
        for it in self._items:
            if it.isEmpty():
                continue
            size = it.sizeHint()
            if row and x + size.width() > r.right() + 1:
                x, y, row = r.x(), y + row, 0
            if move:
                it.setGeometry(QRect(QPoint(x, y), size))
            x, row = x + size.width(), max(row, size.height())
        return y + row - rect.y() + self.contentsMargins().bottom()


class ToolIcon(QToolButton):
    """One tool of the strip. text() is what the button says in full, as the button it took the place of did ("Undo:
    merge 0214A into 0215A"); Qt draws `short`, and only with names under the icons. A press does not mark the icon:
    the tool that is on does (mark)."""

    def __init__(self, icon, name, text, short, press, tool=True):
        super().__init__()
        super().setText(short)
        self.setText(text)
        self.setIcon(QIcon(icon))
        self.setIconSize(QSize(ICON_PX, ICON_PX))
        self.setFixedSize(CELL_PX, CELL_PX)
        self.setAutoRaise(True)
        self.setCheckable(tool)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)   # the Tab key reaches it; a click leaves the keys where they are
        self.setAccessibleName(name)
        self._marking = False
        self.clicked.connect(lambda _c=False: press())
        self.toggled.connect(self._toggled)

    def setText(self, text):  # noqa: N802 - the words in full; what Qt draws stays
        self._words = text

    def text(self):
        return self._words

    def drawn_width(self):
        """How wide the words are that Qt draws (the name under the icon, or the menu button's)."""
        return max(self.fontMetrics().horizontalAdvance(line) for line in super().text().split("\n"))

    def hint(self, title, words, key=""):
        self.setToolTip(hint_html(title, words, key))
        self.setAccessibleDescription(words if self.accessibleName().startswith(title) else f"{title}. {words}")

    def nextCheckState(self):  # noqa: N802 - Qt override: a click does not mark it
        pass

    def mark(self, on):
        self._marking = True
        self.setChecked(on)
        self._marking = False

    def _toggled(self, on):
        """Qt's accessible "Toggle" (screen readers, the GUI tests) marks the icon without a click: a press."""
        if not self._marking:
            self.mark(not on)
            self.click()


class ToolStrip(QFrame):
    """The panel's tools as icons, in one fixed order; `icons` holds them by key."""

    def __init__(self):
        super().__init__()
        self.setObjectName("ToolStrip")
        self.setStyleSheet(STRIP_STYLE)
        self.setPalette(QPalette(QColor("#f3f5f8")))
        self.icons, self._seps = {}, []
        self._flow = Flow(self)

    def add(self, *widgets):
        """The next widgets of the row; "|" is a thin line between two groups of tools."""
        for w in widgets:
            if w == "|":
                w = QFrame()
                w.setObjectName("ToolSep")
                w.setFrameShape(QFrame.Shape.VLine)
                w.setFixedSize(3, CELL_PX)
                self._seps.append(w)
            self._flow.addWidget(w)

    def mark(self, key):
        """Mark the icon of the tool that is on ("" = none of them; "vc": the voting center's, in either mode)."""
        for k, b in self.icons.items():
            if b.isCheckable():
                b.mark(k == key or (key == "vc" and k in ("add_vc", "move_vc")))

    def show_names(self, on):
        """Names under the icons, for anyone who prefers words: a little smaller than the panel's, and every icon as
        wide as the widest name."""
        icons = self.icons.values()
        font = QFont(self.font())
        if on and font.pointSizeF() > 8:          # a font given in pixels has no point size (-1)
            font.setPointSizeF(max(8, font.pointSizeF() * 0.85))
        for b in icons:
            b.setFont(font)
            b.ensurePolished()
            b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon if on else
                                 Qt.ToolButtonStyle.ToolButtonIconOnly)
        cell = QSize(CELL_PX, CELL_PX)
        if on:
            cell = QSize(max(b.drawn_width() for b in icons) + 8, max(b.sizeHint().height() for b in icons))
        for b in icons:
            b.setFixedSize(cell)
        for sep in self._seps:
            sep.setVisible(not on)


class GiveWayLayout(QVBoxLayout):
    """A column whose parts stay whole when it is too short for them: only the parts that scroll (`scrolls`) give way, the
    tallest first. Qt's own layout takes from the tallest part, whichever it is, so words and buttons were cut off."""
    scrolls = ()

    def _make_room(self, parts, height, gap):
        """A chance to change the parts' heights first. parts: [item, widget (None for a layout), height, stretch]."""

    def setGeometry(self, rect):  # noqa: N802 - Qt override
        r = rect.marginsRemoved(self.contentsMargins())
        gap = max(self.spacing(), 0)
        items = [(i, self.itemAt(i)) for i in range(self.count())]
        parts = [[it, it.widget(), it.heightForWidth(r.width()) if it.hasHeightForWidth() else it.minimumSize().height(),
                  self.stretch(i)] for i, it in items if not it.isEmpty()]
        before = [p[2] for p in parts]
        self._make_room(parts, r.height(), gap)
        shown = [p for p in parts if p[2] > 0]
        room = r.height() - gap * max(len(shown) - 1, 0)
        if before == [p[2] for p in parts] and sum(before) <= room:
            super().setGeometry(rect)
            return
        QLayout.setGeometry(self, rect)
        under = [p for p in shown if p[1] is not None and p[1] in self.scrolls]
        room -= sum(p[2] for p in shown if p not in under)
        most = left = max(room, 0)                  # what each part that scrolls may have, so that all fit
        for i, n in enumerate(sorted(p[2] for p in under)):
            most = left // (len(under) - i)
            if n >= most:
                break
            left -= n
        spare = max(room - sum(min(p[2], most) for p in under), 0)     # ... and what is left over goes to the stretch
        y = r.y()
        for p in parts:
            h = p[2]
            if p in under:
                h = min(h, most) + (spare if p[3] else 0)
            p[0].setGeometry(QRect(r.x(), y, r.width(), h))
            y += h + (gap if p in shown else 0)


class PanelLayout(GiveWayLayout):
    """The panel from top to bottom. The icons stay in one place, whichever step shows and whether or not a tool is on:
    the attention list above them (`listed`) has one height for the panel's height, with room kept for the `lines` that
    come and go under the icons, and for the step and the page (`scrolls`). On a screen too short for all of it (an
    EO's 768-pixel laptop) the list, the step and the page give way, never the icons or the lines. In the tightest case
    (a narrow panel, names under the icons, every line showing) the `words` go too, one after the other: the line under
    the title, the title, the barangay count, the one-time tip."""
    listed, lines, words = None, (), ()
    KEEP_LINES = 7         # lines of text kept for "Now: ..." with its frame (what it takes on a laptop's panel)
    KEEP_UNDER = 200       # px kept for the step and the page under it: a few lines of each
    FLOOR = 60             # px: when the step and the page would have less than this each, the words go

    def _make_room(self, parts, height, gap):
        of = {id(p[1]): p for p in parts if p[1] is not None}
        fixed = sum(p[2] + gap for p in parts if p[1] not in (self.listed, *self.lines, *self.scrolls))
        lines = sum(p[2] + gap for p in parts if p[1] in self.lines)
        box = of.get(id(self.listed))
        if box is not None:
            kept = max(lines, self.KEEP_LINES * self.listed.fontMetrics().lineSpacing()) + self.KEEP_UNDER + gap
            box[2] = max(min(box[2], height - fixed - kept), min(box[2], box[0].minimumSize().height()))
        under = [p for p in parts if p[1] in self.scrolls]
        room = height - fixed - lines - (box[2] + gap if box is not None else 0) - gap * (len(under) - 1)
        for w in self.words:
            p = of.get(id(w))
            if p is not None and room < self.FLOOR * len(under):
                room += p[2] + gap
                p[2] = 0


# step 2's groups fold away (U6), and so do a step's words (1.5.0-beta2): the EO's choice per group is a QGIS setting,
# remembered per QGIS profile
GROUP_STATE = "precinct_maker/groups/"
CLEAN_SETTING = "precinct_maker/clean_view"
START_AUTO = "precinct_maker/start_auto"   # W1: Start a town opens by itself when the panel opens with no map
QWIDGETSIZE_MAX = 16777215


def _true(value):
    return value in (True, 1, "1", "true", "True")


class FoldGroup(QgsCollapsibleGroupBox):
    """A group of step 2 that folds away when its title is clicked, and remembers being open or folded (U6).

    A group the EO has never folded or opened follows the work: with fold_when_drawn it folds once the workspace has
    precincts (Points and lines, Basemap), the others stay open; with folded_first it is one line until the EO opens it
    (About this step). Folding by the panel is never saved as the EO's choice. QGIS's own memory of the state is off
    (it is saved only when the panel is destroyed). What is in the group goes into `inner`: QGIS hides and shows a
    group's own children as it folds and opens, and a part shown meanwhile looked out of the folded group.
    """

    def __init__(self, key, title, fold_when_drawn=False, folded_first=False, parent=None):
        super().__init__(title, parent)
        self.key, self.fold_when_drawn, self.folded_first = key, fold_when_drawn, folded_first
        self.inner = QWidget()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.inner)
        self.setObjectName(f"PrecinctMakerGroup_{key}")
        self.setSaveCollapsedState(False)
        self._auto, self._want = False, None
        self.fold_button = self.findChild(QToolButton, "collapseButton") or self.findChild(QToolButton)
        if self.fold_button is not None:   # pressed by name (screen readers, the GUI tests)
            self.fold_button.setAccessibleName(f"Show or hide {title}")
            self.fold_button.setToolTip("Show or hide this group (or click its title)")
        self.collapsedStateChanged.connect(self._toggled)

    @property
    def folded(self):
        """What the EO sees: QGIS gives a folded group a small maximum height."""
        return self.maximumHeight() < QWIDGETSIZE_MAX if self.isVisible() else bool(self._want)

    def _toggled(self, collapsed):
        if self._auto or not self.isVisible():
            return
        self._want = bool(collapsed)          # the EO folded or opened it: remembered, and kept from now on
        QgsSettings().setValue(GROUP_STATE + self.key, bool(collapsed))

    def follow(self, drawn):
        """Fold or open as the EO left it; a group never touched folds once precincts are drawn (fold_when_drawn)."""
        saved = QgsSettings().value(GROUP_STATE + self.key, None)
        want = (_true(saved) if saved not in (None, "") else
                bool(self.folded_first or (drawn and self.fold_when_drawn)))
        self._want = want
        if not self.isVisible():
            if not getattr(self, "_seen", False):
                self.setCollapsed(want)       # QGIS applies it when the group is first shown
            return                            # else when it is shown again (showEvent)
        self._apply()

    def _apply(self):
        # QGIS ignores a fold while the group is hidden (another tab is open): apply it only where it differs, so an
        # opened group does not scroll the page each time the panel refreshes
        if self._want is None or (self.maximumHeight() < QWIDGETSIZE_MAX) == self._want:
            return
        self._auto = True
        try:
            self.setCollapsed(self._want)
        finally:
            self._auto = False

    def showEvent(self, event):  # noqa: N802 - Qt override
        self._auto = True                     # QGIS reports the state on the first show: not the EO's choice
        try:
            super().showEvent(event)
        finally:
            self._auto = False
        self._seen = True
        self._apply()


class VotersList(FitTable):
    """The voters of each barangay (step 3 Voters). On a narrow panel "Spin-off" goes on two lines, so the barangay's
    name has room for its longest word."""
    NARROW = 320           # an EO's laptop has about 250

    def fit(self):
        self.heading(2, "Spin-off", "Spin-\noff")
        super().fit()


class CheckList(FitTable):
    """What 4 Check found. The finding says what is wrong, so it gets the room: on a narrow panel the precinct and the
    barangay go in front of it, as in Needs your attention ("0054A, Annafunan East: ..."), and their columns hide (they
    left the finding 45 px). Each finding's own words are kept in its cell (UserRole)."""
    NARROW = 500           # four columns are too many below it

    def fit(self):
        narrow = self.narrow()
        for row in range(self.rowCount()):
            _severity, brgy, prc, found = (self.item(row, c) for c in range(4))
            if found is None:
                continue                  # still being filled: fit comes again after it
            place = ", ".join(x.text() for x in (prc, brgy) if narrow and x.text())
            words = found.data(Qt.ItemDataRole.UserRole)
            found.setText(f"{place}: {words}" if place else words)
        for col in (1, 2):
            self.setColumnHidden(col, narrow)
        super().fit()


def waiting_proposals(gpkg):
    """How many AI proposals wait for the EO in this workspace file (read only: a workspace without comments is left
    without them); None when the file cannot be read just now."""
    if not gpkg or not os.path.exists(gpkg):
        return 0
    try:
        con = sqlite3.connect(ai_job._uri(gpkg), uri=True, timeout=2)
    except sqlite3.Error:
        return None
    try:
        if not con.execute("select 1 from sqlite_master where type = 'table' and name = ?",
                           (comments.TABLE,)).fetchone():
            return 0
        return int(con.execute(f"select count(*) from {comments.TABLE} where STATUS = 'proposed'").fetchone()[0])   # nosec B608
    except sqlite3.Error:
        return None
    finally:
        con.close()


def pop_stamp(gpkg):
    """A cheap fingerprint of the workspace's POP table and information table (their rows, read with SQLite in about
    2 ms): step 3's POP line is worked out again only when it changes. None when the file cannot be read just now
    (the line is then worked out again)."""
    if not gpkg or not os.path.exists(gpkg):
        return None
    try:
        con = sqlite3.connect(ai_job._uri(gpkg), uri=True, timeout=2)
    except sqlite3.Error:
        return None
    try:
        h = hashlib.sha1(usedforsecurity=False)
        for table in (pop_table.TABLE, workspace.META_TABLE):
            if con.execute("select 1 from sqlite_master where type = 'table' and name = ?", (table,)).fetchone():
                for row in con.execute(f'select * from "{table}"'):   # nosec B608 - a fixed name
                    h.update(repr(row).encode())
            h.update(b"\0")
        return h.hexdigest()
    except sqlite3.Error:
        return None
    finally:
        con.close()


# Review AI proposals with proposals waiting: the proposal pin's amber, and the count in its label (not colour only)
REVIEW_WAITING_STYLE = ("QPushButton { background: #ffd978; border: 1px solid #c98a00; border-radius: 3px; } "
                        "QPushButton:hover { background: #ffcc4d; } QPushButton:pressed { background: #f0b400; } "
                        "QLabel { color: #3d2a00; }")


class AreaTool(QgsMapTool):
    """Click around an area (each click snaps to roads, boundaries, vertices), right-click to finish."""

    def __init__(self, canvas, done):
        super().__init__(canvas)
        self.done, self.pts = done, []
        self.keep = False                 # set by H: the hand takes over for a while, the clicks stay
        self.rb = QgsRubberBand(canvas, QgsWkbTypes.GeometryType.PolygonGeometry)
        self.rb.setColor(QColor(255, 196, 0, 80))
        self.rb.setStrokeColor(QColor(255, 140, 0))
        self.rb.setWidth(2)

    def _pt(self, e):
        m = self.canvas().snappingUtils().snapToMap(e.pos())
        return m.point() if m.isValid() else self.toMapCoordinates(e.pos())

    def _draw(self, extra=None):
        pts = self.pts + ([extra] if extra is not None else [])
        if len(pts) >= 2:
            self.rb.setToGeometry(QgsGeometry.fromPolygonXY([pts]), None)

    def canvasMoveEvent(self, e):  # noqa: N802 - Qt override
        if self.pts:
            self._draw(self._pt(e))

    def canvasReleaseEvent(self, e):  # noqa: N802 - Qt override
        if e.button() == Qt.MouseButton.RightButton:
            pts, self.pts = self.pts, []
            self.rb.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
            if len(pts) >= 3:
                self.done(QgsGeometry.fromPolygonXY([pts]))
        else:
            self.pts.append(self._pt(e))
            self._draw()

    def cancel(self):
        """Esc: drop the clicks so far. True if there were any (the tool stays on); False if nothing was drawn."""
        had = bool(self.pts)
        self.pts = []
        self.rb.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        return had

    def deactivate(self):
        if not self.keep:
            self.cancel()
        self.keep = False
        super().deactivate()


# ---------------------------------------------------------------------- the map mode (Part 3A, 6)
# While a tool that acts on the workspace is on (one the panel started, or QGIS's own split / draw / move / select tool
# on a workspace map), the line under the icons says what is on and what a click does, with Stop; the same words
# follow the cursor on the map. Per mode: (what is on, what a click does); {one} / {many} name the map's things
# ("precinct", "voting centers" ...), {to} the precinct that receives land.
MODES = {
    "select": ("Select {many}", "Click a {one}; Shift-click to add more"),
    "split": ("Split a {one}", "Click from outside the {one}, across it, to outside; right-click to finish"),
    "vertex": ("Move boundary", "Drag a corner or a line; the neighbouring precinct moves with it"),
    "vertex_other": ("Move {many}", "Drag a corner or a point"),
    "add": ("Draw a {one} by hand", "Click its corners; right-click to finish"),
    "add_point": ("Add a {one}", "Click where the {one} is"),
    "add_line": ("Trace a {one}", "Click along it; right-click to finish"),
    "form": ("Edit attributes", "Click a precinct to open its form"),
    "give_draw": ("Give area to a precinct", "Click around the land to move; right-click to finish"),
    "give_pick": ("Give area to a precinct", "Click the precinct that receives the land"),
    "give_to": ("Give land to {to}", "Click around the land {to} receives; right-click to finish"),
    "number": ("Change number", "Click the precinct whose number you want to change"),
    "checked": ("Checked on the ground", "Click the precinct you have checked"),
    "comment": ("Comment for the AI", "Click the place your comment is about"),
    # drag a boundary (phase 2, #7)
    "drag": ("Drag a boundary", "Hover a boundary between two precincts, press and drag into the neighbour, release; "
                                "right-click or Esc cancels"),
    # adjust boundary (1.5.0)
    "adjust": ("Adjust boundary", "Click a precinct, or choose it in the Barangay list"),
    "adjust_of": ("Adjust boundary of {prc}", "Drag a point; click a side to add a bend point; right-click a bend "
                                              "point to remove it"),
    # every icon saves at once (1.5.0-beta2, EO mode)
    "move_vc": ("Move a voting center", "Press a voting center's point and drag it to its building"),
    "sitio": ("Add a sitio / purok", "Click where it is, then type its name"),
}
# the strip's icon that is marked while a mode of the panel's own is on ("vc": the voting center's)
MODE_ICON = {"form": "attrs", "give_draw": "give", "give_pick": "give", "give_to": "give", "number": "number",
             "comment": "comment", "adjust": "adjust", "move_vc": "vc", "sitio": "sitio"}
# ... and QGIS's own tools, by mode and by the map they work on
QGIS_ICON_OF = {("add", "voting_centers"): "vc", ("vertex", "voting_centers"): "vc", ("add", "places"): "sitio"}
# QGIS's own tools, known by their toolbar action: (iface method, mode); split / draw / move need a workspace map
QGIS_MODES = (("actionSplitFeatures", "split"), ("actionAddFeature", "add"), ("actionVertexTool", "vertex"),
              ("actionVertexToolActiveLayer", "vertex"), ("actionSelect", "select"),
              ("actionSelectRectangle", "select"), ("actionSelectPolygon", "select"),
              ("actionSelectFreehand", "select"), ("actionSelectRadius", "select"))
ROLE_SHAPE = {"voting_centers": "point", "places": "point", "roads": "line"}   # the others are areas


def mode_text(key, **names):
    """(what is on, what a click does) for a mode, in the EO's words."""
    on, click = MODES[key]
    return on.format(**names), click.format(**names)


def _same(a, b):
    """The same Qt object (two Python handles for one QGIS action compare equal)."""
    try:
        return a is not None and b is not None and sip.unwrapinstance(a) == sip.unwrapinstance(b)
    except TypeError:   # not a Qt object (e.g. no such toolbar action)
        return False


class ModeLine(QFrame):
    """'Now: Split a precinct. Click from outside ...' with Stop, under the icons while a map mode is on. While H has
    the hand on: 'Now: Hand. ... Press H to go back to Split a precinct.' with Back."""
    STOP = ("Stop", "Stop the map tool", "Leave this mode: the map goes back to moving (Pan). Changes not saved yet "
                                         "stay until you Save or Discard them.")
    BACK = ("Back", "Back to the map tool", "Go back to the tool you were using (or press H)")

    def __init__(self, stop, parent=None):
        super().__init__(parent)
        self.setObjectName("MapMode")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet("QFrame#MapMode { background: #e6f4ea; border: 1px solid #5a9e6f; border-radius: 3px; } "
                           "QFrame#MapMode QLabel { color: #133d22; }")
        self.label = _wrap("")
        self.label.setAccessibleName("Map mode")
        self.label.setMinimumWidth(150)   # readable lines: on a narrow panel Stop goes under the text instead
        self.stop = QPushButton()
        self._button(*self.STOP)
        self.stop.clicked.connect(lambda _c=False: stop())
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.addWidget(SpillRow(self.label, self.stop))   # Stop under the text on a narrow panel
        self.setVisible(False)

    def _button(self, text, name, tip):
        self.stop.setText(text)
        self.stop.setAccessibleName(name)          # distinct from QGIS's own actions, for accessibility tools
        self.stop.setToolTip(tip)

    def show_mode(self, mode, back=""):
        """mode: (what is on, what a click does), or None. back: H has the hand on, and this is what it goes back to."""
        if back:
            self.label.setText("<b>Now: Hand.</b> Drag the map to move it. Press H to go back to "
                               f"{html.escape(back)}.")
        elif mode:
            self.label.setText(f"<b>Now: {html.escape(mode[0])}.</b> {html.escape(mode[1])}.")
        self._button(*(self.BACK if back else self.STOP))
        self.setVisible(bool(mode or back))


class CursorHint(QLabel):
    """What a click does, next to the cursor on the map while a mode is on (Part 3A, 6). A label inside the map, not
    a window of its own: it never takes the focus or a click, and it hides when the cursor leaves the map."""
    OFFSET = (16, 18)

    def __init__(self, canvas):
        self.view = canvas.viewport()
        super().__init__(self.view)
        self.setObjectName("CursorHint")
        self.setTextFormat(Qt.TextFormat.PlainText)   # it names precincts and barangays from the file
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setWordWrap(True)
        self.setMaximumWidth(260)
        self.setStyleSheet("QLabel#CursorHint { background: #fffff0; color: #1b1b1b; border: 1px solid #8a8a8a; "
                           "border-radius: 3px; padding: 2px 5px; }")
        self.hint = ""
        self.hide()
        self.view.installEventFilter(self)

    def set_hint(self, text):
        self.hint = text or ""
        self.setText(self.hint)
        self.adjustSize()
        if not self.hint:
            self.hide()
            return
        pos = self.view.mapFromGlobal(QCursor.pos())
        if self.view.isVisible() and self.view.rect().contains(pos):
            self.place(pos)
        else:
            self.hide()   # shown at the next move of the mouse over the map

    def place(self, pos):
        """Beside the cursor, kept inside the map (to the left / above it near the right / bottom edge)."""
        if not self.hint:
            return
        w, h = self.width(), self.height()
        x, y = pos.x() + self.OFFSET[0], pos.y() + self.OFFSET[1]
        if x + w > self.view.width():
            x = max(0, pos.x() - w - 8)
        if y + h > self.view.height():
            y = max(0, pos.y() - h - 8)
        self.move(x, y)
        self.show()
        self.raise_()

    def eventFilter(self, obj, event):  # noqa: N802 - Qt override (the map's mouse moves)
        t = event.type()
        if t == QEvent.Type.MouseMove:
            p = event.position().toPoint() if hasattr(event, "position") else event.pos()
            self.place(p)
        elif t in (QEvent.Type.Leave, QEvent.Type.Hide):
            self.hide()
        return False

    def remove(self):
        try:
            self.view.removeEventFilter(self)
        except RuntimeError:
            pass
        self.hide()
        self.deleteLater()


class Busy:
    def __enter__(self):
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)

    def __exit__(self, *exc):
        QApplication.restoreOverrideCursor()


# ---------------------------------------------------------------------- quick commands: the live line (U3, U4)
# Every command, with an example (the "?" list, the completer's words, the hints while typing).
COMMANDS = [
    ("merge", "merge 214A 215A", "Merge precincts of one barangay. The lowest number stays; to keep another, "
                                 "type it after <i>into</i>: merge 214A into 215A."),
    ("delete", "delete 214A", "Abolish a precinct. Its voters and land join the neighbour with the longest shared "
                              "boundary, or the one you name: delete 214A into 215A. A precinct whose number is not "
                              "in the POP brings only its land; with no neighbour in its barangay it is removed with "
                              "its land."),
    ("renumber", "renumber 213A to 217A", "Give a precinct another POP number of its barangay. The precinct that "
                                          "had that number takes the old one; the POP data follow the numbers."),
    ("describe", "describe 215A", "Write the territory description of 215A again from the roads and neighbours "
                                  "around it. <i>describe Linao East</i> does every precinct of the barangay."),
    ("checked", "checked 215A gate is the corner", "Mark 215A as checked on the ground today; the words after the "
                                                   "number are kept as a note."),
    ("give to", "give to 217A", "Draw the land that 217A receives: click around it (clicks snap to roads), "
                                "right-click to finish."),
    ("lock", "lock 215A", "Lock 215A as final: commands, buttons and the AI will not change it, and the map shows "
                          "(final) after its number. Undo reverses it."),
    ("unlock", "unlock 215A the captain showed a new boundary", "Unlock a final precinct so it can be changed again. "
                                                                "Say why after the number: the reason is kept in the "
                                                                "lock log."),
    ("undo", "undo", "Undo the last command: its precincts go back to how they were before it."),
]
CONFIRMED = ("merge", "delete", "renumber")   # hard to reverse by hand: shown first, and asked once (Part 3A, 3)
ACTION_LABELS = {"merge": "Merge", "delete": "Delete", "renumber": "Change number", "describe": "Describe",
                 "checked": "Mark checked", "give": "Give land", "undo": "Undo", "lock": "Lock as final",
                 "unlock": "Unlock", "vc": "Change voting center", "adjust": "Keep"}
NOT_A_COMMAND = "Not a command: right-click the place on the map and choose Comment for the AI."


def _search_anywhere(tries=10):
    """The open form's search-as-you-type lists (the voting center) match any part of a name, not only its start:
    'norte' finds every school standing in Linao Norte. Runs once the modal form is up (QTimer)."""
    w = QApplication.activeModalWidget()
    if w is None:
        if tries > 0:
            QTimer.singleShot(50, lambda: _search_anywhere(tries - 1))
        return
    for c in w.findChildren(QCompleter):
        c.setFilterMode(Qt.MatchFlag.MatchContains)


def action_label(plan, named=False):
    """The button that does this command: 'Merge', 'Change number' ...; named=True names a deleted precinct:
    'Delete 0214A'. 'Run' when there is no valid command."""
    if plan is None or not plan.ok:
        return "Run"
    label = ACTION_LABELS.get(plan.action, "Run")
    if named and plan.action == "delete":
        nos = plan.args.get("numbers", [])
        gone = nos if plan.args.get("alone") else nos[1:]   # alone: deleted with nothing to join (review4 Low 3)
        label = f"Delete {', '.join(gone)}" if gone else label
    return label


def short_summary(plan):
    """What a command will do, in a line or two: the start of plan.summary, plus its voters and any warning."""
    text = _plain(plan.summary)
    if plan.action not in ("merge", "delete", "renumber", "undo"):
        return text                                    # describe, checked, give: short already
    parts = re.split(r"(?<=[.!?])\s+", text)
    keep = parts[:2 if plan.action == "delete" else 1]
    for p in parts[len(keep):]:
        if (plan.action == "merge" and p.startswith("Voters:")) or "WARNING" in p or "is an established precinct" in p \
                or "not in the POP: only" in p:
            keep.append(p)
    return " ".join(keep)


def live_message(plan, text, in_comment=False):
    """(kind, message) for the line under a command box: kind 'ok', 'error', 'none' (not a command) or 'hint'."""
    t = (text or "").strip()
    if not t:
        return "hint", ("Type what should change. This line tells you whether it is a command, done at once, or a "
                        "comment for the AI." if in_comment else
                        "Type a command, e.g. merge 214A 215A. Press ? for every command.")
    if plan is None:
        low = t.lower()
        starts = [ex for verb, ex, _w in COMMANDS if verb.startswith(low)]
        if starts and not in_comment:
            return "hint", "Keep typing: " + " or ".join(starts[:2])
        return "none", "This goes to the AI as a comment." if in_comment else NOT_A_COMMAND
    if not plan.ok:
        if in_comment:
            return "error", (f"As a command this cannot be done: {plan.error}. Correct it, or send it to the AI as "
                             "it is.")
        return "error", plan.error
    if in_comment:   # merge, delete and renumber: the window shows the rest under this line (PlanView) and the map
        return "ok", "This is a command: " + short_summary(plan)
    return "ok", short_summary(plan)


class LiveLine(QLabel):
    """The line under a command box: what the typed text will do, in normal text; why it cannot, in red; or a hint,
    in grey. The words differ too, so colour is never the only signal."""
    STYLE = {"ok": "", "error": "color: #c62828;", "none": "color: #555555;", "hint": "color: #555555;"}

    def __init__(self, name="What the command will do"):
        super().__init__()
        self.kind = "hint"
        self.setWordWrap(True)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAccessibleName(name)

    def show_message(self, kind, text):
        self.kind = kind
        self.setStyleSheet(self.STYLE.get(kind, ""))
        self.setText(text)


# ---------------------------------------------------------------------- see the change before approving (item 6)
def _count(v):
    return "not known" if v is None else f"{v:,}"


def _hectares(v):
    return f"{v:,.2f} ha"


class PlanView(QWidget):
    """What a merge, delete, change of number or give will do (plan item 6), from the plan's own fields: a headline,
    a line under it, the voters now and after (and the land, when it changes), one line per warning, "What happens to
    the numbers" in two lines, and what the map shows, in words. The confirmation window shows it whole; the comment
    window shows it under its live line, without the headline (the line already says it)."""
    COLUMNS = ["Precinct", "Voters now", "Voters after", "Land now", "Land after"]

    def __init__(self, headline=True, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.headline = QLabel()
        self.headline.setWordWrap(True)
        self.headline.setTextFormat(Qt.TextFormat.PlainText)
        font = self.headline.font()
        font.setBold(True)
        font.setPointSizeF(font.pointSizeF() * 1.2)
        self.headline.setFont(font)
        self.headline.setVisible(headline)
        self._with_headline = headline
        self.why = QLabel()
        self.why.setWordWrap(True)
        self.why.setTextFormat(Qt.TextFormat.PlainText)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setAccessibleName("Voters now and after the change")
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.warnings = QLabel()
        self.warnings.setWordWrap(True)
        self.warnings.setTextFormat(Qt.TextFormat.PlainText)
        self.warnings.setStyleSheet("color: #b71c1c;")    # the lines say WARNING too: colour is not the only signal
        self.numbers_title = QLabel("<b>What happens to the numbers</b>")
        self.numbers = QLabel()
        self.numbers.setWordWrap(True)
        self.numbers.setTextFormat(Qt.TextFormat.PlainText)
        self.legend = QLabel()
        self.legend.setWordWrap(True)
        self.legend.setTextFormat(Qt.TextFormat.PlainText)
        self.legend.setStyleSheet("color: #555555;")
        for w in (self.headline, self.why, self.table, self.warnings, self.numbers_title, self.numbers, self.legend):
            lay.addWidget(w)
        self.plan = None

    def set_plan(self, plan):
        """Show this plan; hidden when it has nothing to show (not a command, or describe / checked / undo)."""
        self.plan = plan if plan is not None and plan.ok and (plan.table or plan.numbers) else None
        self.setVisible(self.plan is not None)
        if self.plan is None:
            return
        p = self.plan
        self.headline.setText(p.headline or _plain(p.summary).split(". ")[0])
        self.headline.setVisible(self._with_headline)
        self.why.setText(p.why)
        self.why.setVisible(bool(p.why))
        land = bool(p.land)
        rows = self.table_rows()
        self.table.setColumnCount(len(self.COLUMNS) if land else 3)
        self.table.setHorizontalHeaderLabels(self.COLUMNS if land else self.COLUMNS[:3])
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, text in enumerate(row if land else row[:3]):
                item = QTableWidgetItem(text)
                if c:
                    item.setTextAlignment(int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
                self.table.setItem(r, c, item)
        self.table.resizeColumnsToContents()
        h = self.table.horizontalHeader().height() + sum(self.table.rowHeight(r) for r in range(min(len(rows), 6)))
        self.table.setFixedHeight(h + 2 * self.table.frameWidth() + 2)   # up to six rows without scrolling
        self.table.setVisible(bool(rows))
        self.warnings.setText("\n".join(p.warnings))
        self.warnings.setVisible(bool(p.warnings))
        self.numbers.setText("\n".join(p.numbers))
        self.numbers_title.setVisible(bool(p.numbers))
        self.numbers.setVisible(bool(p.numbers))
        self.legend.setText(preview.legend(p))
        self.legend.setVisible(bool(self.legend.text()))

    def table_rows(self):
        """The table as the EO reads it: [precinct, voters now, voters after, land now, land after] (text)."""
        p = self.plan
        if p is None:
            return []
        keep = p.args.get("keep", "")
        bare = set(p.args.get("undrawn") or ())   # POP precincts merged in that have no territory on the map
        alone = p.args.get("alone")               # deleted with nothing to join: its land has no precinct after
        out = []
        for no, now, after in p.table:
            name = no.split(" ")[0]
            gone = name in p.removed or name in bare
            ha = p.land.get(name)
            out.append([no, _count(now), ("deleted" if alone else f"joins {keep}") if gone else _count(after),
                        "not drawn" if name in bare else _hectares(ha[0]) if ha else "",
                        ("" if name in bare else ("no precinct" if alone else f"in {keep}") if gone else
                         _hectares(ha[1]) if ha and ha[1] is not None else "")])
        return out

    def text(self):
        """Everything shown, as plain text (the tests and the on-screen suite read it)."""
        if self.plan is None:
            return ""
        lines = [self.headline.text()] if self._with_headline else []
        lines += [self.why.text()] if self.why.text() else []
        lines += [" | ".join(r) for r in self.table_rows()]
        lines += self.plan.warnings + (["What happens to the numbers:"] + self.plan.numbers if self.plan.numbers
                                       else [])
        return "\n".join(lines + ([self.legend.text()] if self.legend.text() else []))


UNDRAWN_OFFER_MAX = 5   # Renumber's window offers "Merge a precinct that is not drawn..." up to this many missing


def undrawn_choices(ws, pop=None):
    """The POP precincts Renumber waits for that can be merged now: [(number, barangay, voters, [(drawn number,
    voters), ...])], only those whose barangay has a precinct on the map to take them in."""
    pop = pop if pop is not None else pop_table.load(ws.gpkg)
    drawn = {}
    for f in ws.precincts.getFeatures():
        drawn.setdefault(precincts.brgy_key(f), []).append((precincts._txt(f["PRC_NO"]),
                                                            None if f["TOT_RV"] in (None, "") or
                                                            str(f["TOT_RV"]) == "NULL" else int(f["TOT_RV"])))
    out = []
    for no in precincts.pop_undrawn(ws, pop):
        r = pop.rows[no]
        here = sorted(drawn.get(pop_table._key(r.get("BRGY_CODE"), r.get("BRGY")), []))
        if here:
            out.append((no, r.get("BRGY") or "", r.get("TOT_RV"), here))
    return out


class UndrawnMergeDialog(QDialog):
    """Renumber waits for a POP precinct that is not on the map (its territory deleted by hand): merge it into the
    precinct that took its land, so its POP voters are counted there. Two lists: the precinct not drawn, and the
    precinct of its barangay that takes it in. chosen() -> (number, survivor) once accepted."""

    def __init__(self, choices, parent=None):
        super().__init__(parent)
        self.setWindowTitle("COMELEC Cagayan QGIS - Merge a precinct that is not drawn")
        self.choices = choices
        lay = QVBoxLayout(self)
        lay.addWidget(_wrap("A precinct whose territory was deleted still has its voters in the POP. Merge it into the "
                            "precinct that took its land: its voters, established precincts and cluster join that "
                            "precinct. You see the merge before it is done, and Undo reverses it."))
        form = QFormLayout()
        self.gone = QComboBox()
        self.gone.setAccessibleName("Precinct not drawn")
        for no, brgy, voters, _here in choices:
            self.gone.addItem(f"{no}  ({brgy}{f', {voters} voters' if voters not in (None, '') else ''})", no)
        self.into = QComboBox()
        self.into.setAccessibleName("Precinct that takes it in")
        form.addRow("Not drawn:", self.gone)
        form.addRow("Its voters join:", self.into)
        lay.addLayout(form)
        row = QHBoxLayout()
        row.addStretch(1)
        self.ok = QPushButton("Show the merge")
        self.ok.setDefault(True)
        self.ok.clicked.connect(self.accept)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(self.ok)
        row.addWidget(cancel)
        lay.addLayout(row)
        self.gone.currentIndexChanged.connect(self._fill)
        self._fill()

    def _fill(self, *_):
        self.into.clear()
        i = self.gone.currentIndex()
        for no, voters in (self.choices[i][3] if 0 <= i < len(self.choices) else []):
            self.into.addItem(f"{no}  ({voters} voters)" if voters is not None else no, no)

    def chosen(self):
        return self.gone.currentData(), self.into.currentData()


class ConfirmDialog(QDialog):
    """The one question before a merge, a delete or a change of number (Part 3A, 3; plan item 6): what will happen
    (PlanView) while the map shows it, and buttons named after the action: [Merge] [Cancel], with Zoom to on the
    left. Enter presses the action, Esc cancels. Fits a 1366x768 laptop.

    choice after it closes: 'do', 'ai' (the `other` button) or None. Like a QMessageBox for the tests: buttons(),
    text(), informativeText(), clickedButton(), escapeButton(), defaultButton(); and table_rows()."""
    TITLE = "COMELEC Cagayan QGIS"

    def __init__(self, parent, plan, other=None):
        super().__init__(parent)
        self.setWindowTitle(self.TITLE)
        self.plan, self.choice, self._clicked = plan, None, None
        lay = QVBoxLayout(self)
        self.view = PlanView(headline=True)
        self.view.set_plan(plan)
        if self.view.plan is None:                         # a plan without a preview: its summary, as before
            self.view.setVisible(True)
            self.view.headline.setText(_plain(plan.summary))
            self.view.headline.setFont(self.font())
            self.view.headline.setVisible(True)
            for w in (self.view.why, self.view.table, self.view.warnings, self.view.numbers_title,
                      self.view.numbers, self.view.legend):
                w.setVisible(False)
        lay.addWidget(self.view)
        adjust = plan.action == "adjust"     # a big change of Adjust boundary is asked about first (decision 2)
        self.after = QLabel("Keep makes this change; Undo puts the point back where it was." if adjust else
                            "Undo reverses it afterwards." if plan.action != "undo" else "")
        self.after.setWordWrap(True)
        self.after.setVisible(bool(self.after.text()))
        lay.addWidget(self.after)
        lay.addStretch(1)
        row = QHBoxLayout()
        self.zoom_button = QPushButton("Zoom to")
        self.zoom_button.setAccessibleName("Zoom to the change")
        self.zoom_button.setToolTip("Show the whole change on the map")
        self.zoom_button.setAutoDefault(False)
        row.addWidget(self.zoom_button)
        row.addStretch(1)
        self.do_button = QPushButton(action_label(plan, named=True))
        self.alt_button = QPushButton(other) if other else None
        self.cancel_button = QPushButton("Undo" if adjust else "Cancel")
        if adjust:
            self.cancel_button.setAccessibleName("Undo: put the point back")
        for b in self.buttons():
            b.setAutoDefault(False)
            b.clicked.connect(functools.partial(self._press, b))
            row.addWidget(b)
        self.do_button.setDefault(True)
        self.do_button.setFocus()
        lay.addLayout(row)
        self.resize(560, min(max(self.sizeHint().height(), 260), 680))

    def _press(self, button, *_):
        self._clicked = button
        self.choice = "do" if button is self.do_button else ("ai" if button is self.alt_button else None)
        (self.accept if self.choice else self.reject)()

    # ---- as a QMessageBox, for the tests and the on-screen suite
    def buttons(self):
        return [b for b in (self.do_button, self.alt_button, self.cancel_button) if b is not None]

    def text(self):
        return self.view.text() if self.view.plan is not None else self.view.headline.text()

    def informativeText(self):  # noqa: N802 - the QMessageBox name
        return self.after.text()

    def clickedButton(self):  # noqa: N802 - the QMessageBox name
        return self._clicked

    def escapeButton(self):  # noqa: N802 - the QMessageBox name
        return self.cancel_button

    def defaultButton(self):  # noqa: N802 - the QMessageBox name
        return self.do_button

    def table_rows(self):
        return self.view.table_rows()


class WordCompleter(QCompleter):
    """Suggests the word being typed (a command word, a precinct number of the panel's barangay, its name), not the
    whole line: 'merge 0214A 02' offers 0210A ... 0219A. Enter while the list is open, with nothing chosen in it,
    emits `submitted` (Qt would only close the list): Enter always runs the command."""
    submitted = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._words = QStringListModel(self)
        self.setModel(self._words)
        self.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.setFilterMode(Qt.MatchFlag.MatchContains)    # "214" finds 0214A
        self.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)

    def set_words(self, words):
        if list(words) != self._words.stringList():
            self._words.setStringList(list(words))

    def words(self):
        return list(self._words.stringList())

    def splitPath(self, path):  # noqa: N802 - Qt override: match the last word only
        word = path.split(" ")[-1]
        return [word or "\x00"]    # just after a space: no list (nothing contains this)

    def eventFilter(self, obj, event):  # noqa: N802 - Qt override (the completer filters its list's keys)
        # the event first, popup() last: on Qt 5 popup() makes the list the first time, which sends events into this
        # same filter, which asked popup() again (a stack overflow as the panel opened on QGIS 3.34)
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) \
                and obj is self.popup() and not self.popup().currentIndex().isValid():
            self.popup().hide()
            self.submitted.emit()
            return True
        return super().eventFilter(obj, event)

    def pathFromIndex(self, index):  # noqa: N802 - Qt override: replace the last word only
        line = self.widget().text() if self.widget() is not None else ""
        return line[: len(line) - len(line.split(" ")[-1])] + str(index.data())


class CommentDialog(QDialog):
    """One window for a comment on the map (U4). At the top, what was clicked (still highlighted on the map); the
    text box with examples for that kind of place; under it, the live line saying whether the text is a command;
    for a merge, delete or change of number, what it will do (PlanView: voters now and after, the numbers), drawn on
    the map while the window is open (item 6); then [<Action> now] (shown only for a valid command, named after it),
    [Send to the AI] and [Cancel].

    run() returns 'now', 'ai' or None. Tests (and the on-screen suite) drive it like a user: set CommentDialog.HOOK
    to fn(dialog), called instead of showing the window, and use set_text(), about_text(), examples_text(),
    line_text(), button_names() and press(name)."""
    HOOK = None
    TITLE = "Comment for the AI"

    def __init__(self, parent, ws, element, examples):
        super().__init__(parent)
        self.ws, self.element = ws, element
        self.choice, self.plan = None, None
        self.setWindowTitle(self.TITLE)
        self._about = element["label"] if element else "This spot on the map"
        lay = QVBoxLayout(self)
        self.tip = Tip("comment")       # the first time only; closing the window counts as seen
        lay.addWidget(self.tip)
        about = QLabel(f"<b>About:</b> {html.escape(self._about)}")
        about.setWordWrap(True)
        about.setAccessibleName("About")
        lay.addWidget(about)
        cmd, ai = examples
        ex = ([f"<i>{html.escape(cmd)}</i> (a command: done at once)"] if cmd else []) + \
             [f"<i>{html.escape(ai)}</i> (for the AI)"]
        self._examples = QLabel("What should change? For example: " + " or ".join(ex) + ".")
        self._examples.setWordWrap(True)
        self._examples.setAccessibleName("Examples")
        lay.addWidget(self._examples)
        self.edit = QPlainTextEdit()
        self.edit.setAccessibleName("Comment")
        self.edit.setPlaceholderText("What should change here?")
        self.edit.setTabChangesFocus(True)
        lay.addWidget(self.edit, 1)
        self.line = LiveLine("What the comment will do")
        lay.addWidget(self.line)
        # the buttons are made (parented) before the table below, though shown under it: screen readers (AT-SPI) list a
        # window's controls in that order, and a table that fills in while the window is open cut off whatever came
        # after it (the buttons could not be found). Tab goes text -> buttons -> table.
        self.now_button = QPushButton("Run now", self)
        self.now_button.clicked.connect(self._now)
        self.send_button = QPushButton("Send to the AI", self)
        self.send_button.clicked.connect(self._send)
        self.send_button.setDefault(True)
        self.cancel_button = QPushButton("Cancel", self)
        self.cancel_button.clicked.connect(self.reject)
        # a merge, delete or change of number: what it will do, under the line, and drawn on the map (item 6)
        self.view = PlanView(headline=False)
        self.view.setVisible(False)
        lay.addWidget(self.view)
        iface = getattr(parent, "iface", None)
        self.map_view = preview.Preview(iface.mapCanvas(), ws.precincts) if iface is not None and ws else None
        row = QHBoxLayout()
        row.addStretch(1)
        for b in (self.now_button, self.send_button, self.cancel_button):
            b.setAutoDefault(False)
            row.addWidget(b)
        lay.addLayout(row)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(300)
        self._timer.timeout.connect(self.update_line)
        self.edit.textChanged.connect(self._timer.start)
        self.update_line()
        # tall enough from the start for the table a command shows (item 6): the text box gives up the room. A window
        # that grows once shown is not given the room on Wayland/Hyprland: its buttons would be cut off at the bottom.
        self.resize(520, 480)   # fits a 1366x768 laptop
        self.edit.setFocus()

    # ---- what the EO sees
    def text(self):
        return self.edit.toPlainText()

    def about_text(self):
        return self._about

    def examples_text(self):
        return re.sub(r"<[^>]+>", "", self._examples.text())

    def line_text(self):
        return self.line.text()

    def button_names(self):
        return [b.text() for b in (self.now_button, self.send_button, self.cancel_button) if not b.isHidden()]

    def update_line(self):
        """Read the text now (the 300 ms timer calls this as the EO types): the live line and the buttons follow."""
        self._timer.stop()
        text = self.text()
        try:
            plan = quick.parse(self.ws, text, self.element) if text.strip() else None
        except Exception:  # noqa: BLE001 - a command helps; it must never block a comment
            plan = None
        self.plan = plan
        self.line.show_message(*live_message(plan, text, in_comment=True))
        cmd = plan is not None and plan.ok
        if cmd:
            self.now_button.setText(action_label(plan, named=True) + " now")
        self.now_button.setVisible(cmd)
        self.send_button.setEnabled(bool(text.strip()))
        self.view.set_plan(plan if cmd else None)
        if self.map_view is not None:
            try:
                self.map_view.show(plan if cmd else None)
            except Exception:  # noqa: BLE001 - the drawing helps; it must never block a comment
                self.map_view.clear()
        return plan

    def done(self, result):  # noqa: N802 - Qt override: the drawing goes with the window, whatever closes it
        if self.map_view is not None:
            self.map_view.clear()
        super().done(result)

    # ---- what the EO does
    def set_text(self, text):
        self.edit.setPlainText(text)
        self.update_line()

    def press(self, name):
        """Press the shown, enabled button with this text, as a click would. False when there is none."""
        self.update_line()
        b = next((b for b in (self.now_button, self.send_button, self.cancel_button)
                  if b.text() == name and not b.isHidden() and b.isEnabled()), None)
        if b is None:
            return False
        b.click()
        return True

    def _now(self):
        plan = self.update_line()   # the text as it is now, not as it was 300 ms ago
        if plan is not None and plan.ok:
            self.choice = "now"
            self.accept()

    def _send(self):
        if self.text().strip():
            self.choice = "ai"
            self.accept()

    def run(self):
        """Show the window until the EO chooses: 'now', 'ai' or None (Cancel, Esc, closed)."""
        try:
            if CommentDialog.HOOK is not None:
                CommentDialog.HOOK(self)
            else:
                exec_dialog(self)
        finally:
            if self.map_view is not None:
                self.map_view.clear()
        if self.tip.isVisibleTo(self):
            self.tip.done()
        return self.choice


def _when(stamp):
    """'14:05' for today, '2 Dec 14:05' before (the undo store's times, 'YYYY-MM-DD HH:MM:SS')."""
    try:
        d = datetime.datetime.strptime(str(stamp), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return str(stamp or "")
    return f"{d:%H:%M}" if d.date() == datetime.date.today() else f"{d.day} {d:%b %H:%M}"


# ---------------------------------------------------------------------- AI proposals: answers and the reply thread (#5)
def thread_html(entries):
    """A comment's replies, oldest first (comments.thread): '14:05 · The AI: Proposal: ...', '14:07 · You: Rejected:
    ...'. Empty when there are none (a comment of an older add-on, or one nobody answered yet)."""
    if not entries:
        return ""
    who = {"AI": "The AI", "EO": "You"}
    return "<p><b>Replies, oldest first</b></p>" + "".join(
        f"<p>{html.escape(_when(e['at']))} &middot; <b>{who.get(e['who'], 'You')}</b>: "
        f"{html.escape(_plain(e['text']))}</p>" for e in entries)


def comment_html(row, entries):
    """A pin's comment for its thread window: its state in words, what it is about, when, the AI's plan while it
    waits, then every reply (the latest reply alone, for a comment of an older add-on)."""
    t = comments._txt
    word = comments.STATUS_WORDS.get(row["status"], row["status"].upper())
    out = [f"<p><b>{html.escape(word)}</b>: {html.escape(t(row['text']))}</p>"]
    if row.get("label"):
        out.append(f"<p><b>About</b>: {html.escape(row['label'])}</p>")
    out.append(f"<p><b>Written</b>: {html.escape(t(row['created']))}</p>")
    if row.get("plan") and row["status"] in ("proposed", "approved"):
        out.append(f"<p><b>The AI proposes</b>: {html.escape(_plain(row['plan']))}</p>")
    if entries:
        out.append(thread_html(entries))
    elif t(row.get("reply")):
        out.append(f"<p><b>Latest reply</b>: {html.escape(_plain(t(row['reply'])))}</p>")
    return "".join(out)


REJECT_TITLE = "Reject the AI's proposal"


def _about(r):
    """What a proposal is about, in two or three words: its precinct, else its barangay."""
    return comments._txt(r.get("prc")) or comments._txt(r.get("brgy")) or "this comment"


def reject_question(r):
    """The question of Reject... (Review, a pin): what is rejected, what happens, and why a reason helps."""
    plan = _plain(r.get("plan"))
    plan = plan if len(plan) <= 300 else plan[:297].rstrip() + "..."
    return (f"Reject the AI's proposal for {_about(r)}? {plan}\n\nNothing changes on the map; the pin becomes a small "
            "grey dot (closed). The reason is optional: the AI reads it and does not propose the same again.")


def changes_plan(ws, row, text):
    """The EO's own command for an AI proposal (Approve with changes), read like the command box's: None when it is
    not a command. "this"/"these" are what the comment was about. Undo is not an answer, and the command must change
    the comment's own barangay (another barangay: the command box)."""
    if not (text or "").strip():
        return None
    element = {"kind": row.get("kind"), "targets": row.get("targets") or []}
    home = comments._txt(row.get("brgy"))
    try:
        plan = quick.parse(ws, text, element, home or None)
    except Exception as exc:  # noqa: BLE001 - the live line must never break typing
        return quick.Plan("error", error=f"This could not be read as a command ({exc}). Check the numbers")
    if plan is not None and plan.action == "undo":   # with or without something to undo
        return quick.Plan("undo", error="Undo is not an answer to a proposal: press Cancel, then Undo at the top of "
                                        "the panel")
    if plan is None or not plan.ok:
        return plan
    where = plan.args.get("brgy")
    if home and where and where != home:
        return quick.Plan(plan.action, error=f"That changes {where}, not {home} (the barangay of this comment). For "
                                             "another barangay, use the command box")
    return plan


def changes_message(plan, text):
    """(kind, message) for the live line of Approve with changes: as the command box's (U3), but a merge, deletion or
    new number shows all it does, since its button is the one question (Part 3A, 3)."""
    if plan is None:
        kind, msg = live_message(None, text)
        if kind == "none":
            msg = ("Not a command. Type one, e.g. merge 214A into 215A; or press Cancel and use Reject... to tell the "
                   "AI what to do instead.")
        elif kind == "hint" and not (text or "").strip():
            msg = "Type the command to carry out instead of the AI's, e.g. merge 214A into 215A."
        return kind, msg
    kind, msg = live_message(plan, text)
    if kind == "ok" and plan.action in CONFIRMED:
        msg = _plain(plan.summary)
    elif kind == "error" and not msg.endswith((".", "?")):
        msg += "."
    return kind, msg


class ChangesDialog(QDialog):
    """Approve with changes (#5): the AI's command in a box the EO edits (e.g. "into 0214A" -> "into 0215A"), with the
    same live line as the command box (U3), re-read with quick.parse 300 ms after each key. The button is named after
    the action ("Merge", "Change number") and greyed out until the command is valid; pressing it (or Enter) is the
    one question. run() returns the plan to carry out, or None (Cancel, Esc).

    Tests (and the on-screen suite) drive it like a user: set ChangesDialog.HOOK to fn(dialog), called instead of
    showing the window, and use set_text(), text(), line_text(), button_names() and press(name)."""
    HOOK = None
    TITLE = "Approve with changes"

    def __init__(self, parent, ws, row, words=()):
        super().__init__(parent)
        self.ws, self.row = ws, row
        self.plan, self.choice = None, None
        self.setWindowTitle(self.TITLE)
        lay = QVBoxLayout(self)
        cmd = comments._txt(row.get("command"))
        head = QLabel(f"The AI proposes: <b>{html.escape(cmd)}</b>. Change the command, for example the number after "
                      "<i>into</i>. The line under the box says what it will do." if cmd else
                      f"The AI proposes, in words: {html.escape(_plain(row.get('plan'))[:300])}<br>Type the command "
                      "to carry out instead, e.g. <i>merge 214A into 215A</i>.")
        head.setWordWrap(True)
        head.setAccessibleName("What the AI proposes")
        lay.addWidget(head)
        self.edit = QLineEdit(cmd)
        self.edit.setAccessibleName("Command")
        self.edit.setPlaceholderText("merge 214A into 215A")
        self.completer = WordCompleter(self.edit)
        self.completer.set_words(words)
        self.edit.setCompleter(self.completer)
        self.completer.submitted.connect(self._run)
        self.edit.returnPressed.connect(self._run)
        lay.addWidget(self.edit)
        self.line = LiveLine()
        lay.addWidget(self.line)
        lay.addStretch(1)
        row_ = QHBoxLayout()
        row_.addStretch(1)
        self.run_button = QPushButton("Run")
        self.run_button.clicked.connect(self._run)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.reject)
        for b in (self.run_button, self.cancel_button):
            b.setAutoDefault(False)   # Enter in the box runs the command (returnPressed), only when it is valid
            row_.addWidget(b)
        lay.addLayout(row_)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(300)
        self._timer.timeout.connect(self.update_line)
        self.edit.textChanged.connect(lambda _t: self._timer.start())
        self.update_line()
        self.resize(560, 260)   # fits a 1366x768 laptop
        self.edit.setFocus()

    def text(self):
        return self.edit.text()

    def line_text(self):
        return self.line.text()

    def button_names(self):
        return [b.text() for b in (self.run_button, self.cancel_button) if not b.isHidden()]

    def update_line(self):
        """Read the box now (the timer calls this as the EO types): the line and the button follow."""
        self._timer.stop()
        text = self.text()
        plan = changes_plan(self.ws, self.row, text)
        self.plan = plan
        self.line.show_message(*changes_message(plan, text))
        ok = plan is not None and plan.ok
        self.run_button.setText(action_label(plan, named=True) if ok else "Run")
        self.run_button.setEnabled(ok)
        return plan

    def set_text(self, text):
        self.edit.setText(text)
        self.update_line()

    def press(self, name):
        """Press the shown, enabled button with this text, as a click would. False when there is none."""
        self.update_line()
        b = next((b for b in (self.run_button, self.cancel_button)
                  if b.text() == name and not b.isHidden() and b.isEnabled()), None)
        if b is None:
            return False
        b.click()
        return True

    def _run(self):
        plan = self.update_line()   # the text as it is now, not as it was 300 ms ago
        if plan is not None and plan.ok:
            self.choice = "run"
            self.accept()

    def run(self):
        if ChangesDialog.HOOK is not None:
            ChangesDialog.HOOK(self)
        else:
            exec_dialog(self)
        return self.plan if self.choice == "run" else None


class ThreadWindow(QDialog):
    """A pin's comment and its replies, oldest first, from the pin's right-click menu (#5, U5): a reply can be read
    without opening Review. Zoom to and Close."""
    TITLE = "Comment and replies"

    def __init__(self, dock, row):
        super().__init__(dock)
        self.setWindowTitle(self.TITLE)
        lay = QVBoxLayout(self)
        self.browser = QTextBrowser()
        self.browser.setAccessibleName("Comment and replies")
        self.browser.setHtml(comment_html(row, comments.thread(dock.ws, row["id"])))
        lay.addWidget(self.browser)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        zoom = QPushButton("Zoom to")
        zoom.clicked.connect(lambda _c=False: _guarded(lambda: dock._zoom_pin(row), self))
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        for b in (zoom, close):
            b.setAutoDefault(False)
            buttons.addWidget(b)
        lay.addLayout(buttons)
        self.resize(520, 420)   # fits a 1366x768 laptop

    def text(self):
        return self.browser.toPlainText()


class HistoryWindow(QDialog):
    """History (U7): the last changes made by the fine-tune buttons, typed commands, the right-click menu and the AI,
    newest first: when, which barangay, what was done and by what. Undone changes stay in the list, greyed. Not modal,
    so the EO keeps working on the map; it follows every change while it is open. Its Undo button is the panel's
    Undo: the same text, the same question before a saved change is taken back."""
    COLUMNS = ("When", "Barangay", "What was done", "By")

    def __init__(self, dock):
        super().__init__(dock)
        self.dock = dock
        self.setWindowTitle("History of changes")
        self.setModal(False)
        lay = QVBoxLayout(self)
        intro = QLabel("The last 30 changes made by the icons, typed commands, the right-click menu and the AI, newest "
                       "first. Undone changes stay in the list, greyed. Drawing saved with <b>Save</b> on the yellow "
                       "line (split, draw by hand, move boundary, points and lines) is not listed.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.setAccessibleName("List of changes")
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setWordWrap(True)
        head = self.table.horizontalHeader()
        for i in range(len(self.COLUMNS)):
            head.setSectionResizeMode(i, QHeaderView.ResizeMode.Stretch if i == 2
                                      else QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.table)
        self.empty = QLabel("No changes yet in this workspace.")
        lay.addWidget(self.empty)
        row = QHBoxLayout()
        self.undo_btn = WrapButton("Undo")
        # its own name: QGIS's toolbar has an "Undo", and the panel's is "Undo last change"
        self.undo_btn.setAccessibleName("Undo from History")
        self.undo_btn.clicked.connect(lambda _c=False: _guarded(self._undo, self.undo_btn))
        close = WrapButton("Close")
        close.setAccessibleName("Close History")
        close.clicked.connect(self.close)
        row.addWidget(self.undo_btn, 1)
        row.addWidget(close)
        lay.addLayout(row)
        self.resize(640, 420)                      # fits a 1366x768 laptop beside the map

    def _undo(self):
        self.dock.undo()
        self.reload()

    def reload(self):
        ws = self.dock.ws
        rows = snapshots.history(ws) if ws else []
        self.table.setRowCount(len(rows))
        grey = self.palette().color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text)
        for i, r in enumerate(rows):
            what = " ".join(str(r["label"] or "").split())
            what = what[:1].upper() + what[1:]
            if r["undone"]:
                what += f" (undone at {_when(r['undone'])})"
            elif r.get("redone"):                  # Redo (1.5.0-beta2): done again
                what += f" (redone at {_when(r['redone'])})"
            for j, text in enumerate((_when(r["created"]), r["brgy"] or "", what, r["by"])):
                cell = QTableWidgetItem(str(text))
                cell.setData(Qt.ItemDataRole.UserRole, bool(r["undone"]))
                if r["undone"]:
                    cell.setForeground(grey)
                self.table.setItem(i, j, cell)
        self.table.resizeRowsToContents()
        self.empty.setVisible(not rows)
        b = getattr(self.dock, "undo_btn", None)
        if b is not None:
            self.undo_btn.setText(b.text())
            self.undo_btn.setToolTip(b.toolTip())
            self.undo_btn.setEnabled(b.isEnabled())

    def lines(self):
        """What the list shows, row by row, with True for a greyed (undone) row: for the tests."""
        out = []
        for i in range(self.table.rowCount()):
            cells = [self.table.item(i, j) for j in range(self.table.columnCount())]
            out.append(([c.text() if c else "" for c in cells],
                        bool(cells[0] and cells[0].data(Qt.ItemDataRole.UserRole))))
        return out


class AiCompanionDialog(QDialog):
    """AI companion settings (plan 6.1): which AI answers the comments (Hermes, or None: they are saved for the PES
    office), the Hermes program (found automatically; Browse... if not), the time limit and the model. Test the AI
    companion runs the three checks, then a Hermes job that changes nothing, and says what it found in words.
    Saved under precinct_maker/ai_companion/ (QGIS settings of this computer)."""

    def __init__(self, dock):
        super().__init__(dock)
        self.dock, self.run_ = dock, None
        self.tested, self._lines = None, []
        self.setWindowTitle("AI companion")
        lay = QVBoxLayout(self)
        intro = _wrap("On the <b>PES office computer</b>, the AI companion (Hermes) answers each <i>comment for the "
                      "AI</i> in the background, about a minute after <b>Send to the AI</b>, and the questions asked "
                      "in <b>Ask the AI</b>. On other computers the comments and questions are saved in the workspace "
                      "for the PES office. "
                      "<a href='#install-ai-companion'>How to install it</a>")
        intro.linkActivated.connect(lambda _l: (self.dock.show_guide("install-ai-companion"), self.reject()))
        lay.addWidget(intro)
        form = QFormLayout()
        self.agent = QComboBox()
        self.agent.setAccessibleName("Which AI")
        for key, text in ai_job.AGENTS:
            self.agent.addItem(text, key)
        self.agent.setCurrentIndex(max(0, self.agent.findData(ai_job.get("agent"))))
        form.addRow("AI companion", self.agent)
        self.program = QLineEdit(ai_job.get("program"))
        self.program.setAccessibleName("Hermes program")
        found = ai_job.find_program("")
        self.program.setPlaceholderText(f"found by itself: {found}" if found else "not found on this computer")
        browse = QPushButton("Browse...")
        browse.setAccessibleName("Browse for the Hermes program")
        browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.program, 1)
        row.addWidget(browse)
        form.addRow("Hermes program", row)
        self.limit = QSpinBox()
        self.limit.setAccessibleName("Time limit")
        self.limit.setRange(1, 30)
        self.limit.setSuffix(" minutes")
        self._minutes = max(1, round(ai_job.get("timeout_s") / 60))
        self.limit.setValue(self._minutes)
        self.limit.setToolTip("When the AI has not answered by then, it is stopped and the comment stays open")
        form.addRow("Time limit", self.limit)
        self.model = QLineEdit(ai_job.get("model"))
        self.model.setAccessibleName("Model")
        self.model.setPlaceholderText("blank: Hermes' own default")
        form.addRow("Model", self.model)
        # the map knowledge file (Ask the AI, PES 4 Dec 2026): towns, barangays, roads, DepEd schools, published POPs
        from . import knowledge
        self.kpath = QLineEdit(knowledge.path())
        self.kpath.setAccessibleName("Map knowledge file")
        self.kpath.setPlaceholderText("not set: the AI answers from the workspace only")
        self.kpath.setToolTip("Cagayan_Map_Knowledge.gpkg: what the AI looks up when an EO asks about the map")
        kbrowse = QPushButton("Browse...")
        kbrowse.setAccessibleName("Browse for the map knowledge file")
        kbrowse.clicked.connect(lambda _c=False: _guarded(self._browse_knowledge, self))
        kbuild = QPushButton("Build...")
        kbuild.setAccessibleName("Build the map knowledge file")
        kbuild.setToolTip("From the COMELEC QGIS training data folder (Cagayan_Mun, Cagayan_Brgy, Cagayan_Roads, "
                          "phl_schp_deped) and the published POPs: about 10 seconds")
        kbuild.clicked.connect(lambda _c=False: _guarded(self._build_knowledge, self))
        krow = QHBoxLayout()
        krow.addWidget(self.kpath, 1)
        krow.addWidget(kbrowse)
        krow.addWidget(kbuild)
        form.addRow("Map knowledge", krow)
        self.kstatus = QLabel()
        self.kstatus.setTextFormat(Qt.TextFormat.PlainText)   # folders and errors, as written
        self.kstatus.setWordWrap(True)
        self.kstatus.setAccessibleName("Map knowledge status")
        form.addRow("", self.kstatus)
        self.kpath.textChanged.connect(lambda _t: self._knowledge_status())
        self._knowledge_status()
        lay.addLayout(form)
        self.test_button = QPushButton("Test the AI companion")
        self.test_button.clicked.connect(lambda _c=False: _guarded(self.test, self))
        lay.addWidget(self.test_button)
        self.result = QLabel("")
        self.result.setTextFormat(Qt.TextFormat.PlainText)    # Hermes' version and folders, as written
        self.result.setWordWrap(True)
        self.result.setAccessibleName("Test result")
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.result)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        save = QPushButton("Save")
        save.setAccessibleName("Save AI companion settings")
        save.setDefault(True)
        save.clicked.connect(self.save)
        cancel = QPushButton("Cancel")
        cancel.setAccessibleName("Cancel AI companion settings")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(save)
        buttons.addWidget(cancel)
        lay.addLayout(buttons)
        self.resize(560, 440)   # fits a 1366x768 laptop

    def _browse(self):
        from qgis.PyQt.QtWidgets import QFileDialog
        path, _f = QFileDialog.getOpenFileName(self, "Hermes program", os.path.dirname(self.program.text().strip())
                                               or os.path.expanduser("~/.local/bin"))
        if path:
            self.program.setText(path)

    def _knowledge_status(self):
        from . import knowledge
        st = knowledge.status(self.kpath.text().strip())
        self.kstatus.setText(st["message"])
        return st

    def _browse_knowledge(self):
        from qgis.PyQt.QtWidgets import QFileDialog
        start = self.kpath.text().strip() or os.path.expanduser("~")
        path, _f = QFileDialog.getOpenFileName(self, "Map knowledge file", start, "GeoPackage (*.gpkg)")
        if path:
            self.kpath.setText(path)

    def _build_knowledge(self):
        """Build...: the training data folder (the four shapefiles; the published POPs too when they are in it or in
        cagayan-precinct/pop beside it), then where to save the file."""
        from qgis.PyQt.QtWidgets import QFileDialog
        from . import knowledge
        folder = QFileDialog.getExistingDirectory(self, "The COMELEC QGIS training data folder (with Cagayan_Brgy.shp)",
                                                  os.path.expanduser("~"))
        if not folder:
            return
        side = os.path.join(os.path.dirname(os.path.abspath(folder)), "cagayan-precinct")
        start = os.path.join(side if os.path.isdir(side) else os.path.dirname(os.path.abspath(folder)),
                             knowledge.FILE_NAME)
        out, _f = QFileDialog.getSaveFileName(self, "Save the map knowledge file", start, "GeoPackage (*.gpkg)")
        if out:
            self.build_knowledge(folder, out if out.lower().endswith(".gpkg") else out + ".gpkg")

    def build_knowledge(self, folder, out):
        """Build the map knowledge file `out` from the training data `folder`; the path is filled in (Save keeps
        it). Returns True when built."""
        from . import knowledge
        try:
            sources = knowledge.find_shapefiles(folder)
        except ValueError as exc:
            self.kstatus.setText(f"{exc}. Choose the folder of the COMELEC QGIS training data.")
            return False
        if "pop" not in sources:
            pop = os.path.join(os.path.dirname(os.path.abspath(folder)), "cagayan-precinct", "pop")
            if os.path.isfile(os.path.join(pop, knowledge.POP_INDEX)):
                sources["pop"] = pop
        self.kstatus.setText("Building the map knowledge file (about 10 seconds)...")
        QApplication.processEvents()
        try:
            with Busy():
                knowledge.build(out, sources)
        except (ValueError, RuntimeError, OSError) as exc:
            self.kstatus.setText(f"Not built: {exc}")
            return False
        self.kpath.setText(out)
        st = self._knowledge_status()
        if "pop" not in sources:
            self.kstatus.setText(st["message"] + " No published POPs were found: the AI reads each town's POP from "
                                 "the workspace only.")
        return st["ok"]

    def _timeout(self):
        """The time limit in seconds: the setting as it is, unless the minutes were changed here."""
        return self.limit.value() * 60 if self.limit.value() != self._minutes else ai_job.get("timeout_s")

    def save(self):
        agent = self.agent.currentData()
        ai_job.put("agent", agent)
        ai_job.put("program", self.program.text().strip())
        ai_job.put("timeout_s", self._timeout())
        ai_job.put("model", self.model.text().strip())
        from . import knowledge
        knowledge.set_path(self.kpath.text().strip())
        if agent == "hermes":
            ai_job.put("dont_ask", False)   # chosen here on purpose: the "not on this computer" question may come again
        self.accept()

    def result_text(self):
        return self.result.text()

    def _show(self, lines):
        self.result.setText("\n".join(lines))

    def test(self):
        """The three checks (with what was found), then a job that only says hello to the add-on through QGIS."""
        if self.run_ is not None and self.run_.running():
            return
        self.tested = None
        with Busy():
            r = ai_job.find_companion(full=True, program=self.program.text())
        lines = r.lines()
        if not r.ok:
            self.tested = False
            self._show(lines + ["The AI companion is not ready: see Install the AI companion in the Guide."])
            return
        if self.dock.ai.busy():
            self.tested = False
            self._show(lines + ["The AI is working on a comment now: test again when it is done."])
            return
        import tempfile
        folder = self.dock.ws.folder if self.dock.ws else os.path.join(tempfile.gettempdir(), "comelec-cagayan-qgis")
        os.makedirs(folder, exist_ok=True)
        self.run_ = ai_job.TestRun(r.program, self._timeout(), self)
        self.run_.ended.connect(self._tested)
        self._lines = lines + ["Test job running: Hermes says hello to the add-on through QGIS (about a minute)..."]
        self._show(self._lines)
        self.test_button.setEnabled(False)
        self.run_.start(folder, model=self.model.text().strip(), port=r.port)

    def _tested(self, run):
        self.tested = run.ok
        self._lines[-1] = run.message
        self._show(self._lines + (["The AI companion is ready."] if run.ok else []))
        self.test_button.setEnabled(True)

    def done(self, result):  # noqa: N802 - Qt override: a test still running is stopped with the window
        if self.run_ is not None and self.run_.running():
            self.run_.stop()
        super().done(result)


class PrecinctMakerDock(QgsDockWidget):
    mode_changed = pyqtSignal(bool)   # EO mode (1.4.0): True when the computer turned to full mode, False to EO mode

    def __init__(self, iface, parent=None):
        super().__init__("COMELEC Cagayan QGIS", parent)
        self.setObjectName("PrecinctMakerDock")
        self.iface = iface
        self.ws = None
        self.issues = []
        self._last_src = None
        # one Undo: which workspace layers are followed, and the order of their unsaved steps (newest = highest)
        self._watched, self._steps, self._seq = {}, {}, 0
        self._saving = set()                   # workspace layers being saved with changes in them (_before_save)
        # final (locked) precincts (plan #2): their numbers, the layer watched for hand edits, those warned about once
        self._final, self._lock_layer, self._lock_warned = set(), None, set()
        self._edits_timer = QTimer(self)
        self._edits_timer.setSingleShot(True)
        self._edits_timer.setInterval(0)          # once, after the change that set it off has finished
        self._edits_timer.timeout.connect(self._update_edit_state)
        self._message_undos = []                   # (Undo button in a message, the change it undoes) (U7)
        self.history_window = None
        # the AI companion (Hermes, PES office): one job at a time, the others wait (docs/hermes-companion-plan.md 6)
        self.ai = ai_job.Companion(self)
        # each under the plain-error net: they run from Hermes' process and timers, not from a button
        self.ai.started.connect(lambda job: _guarded(lambda: self._ai_started(job), self))
        self.ai.answered.connect(lambda job: _guarded(lambda: self._ai_answered(job), self))
        self.ai.failed.connect(lambda job: _guarded(lambda: self._ai_failed(job), self))
        self.ai.changed.connect(lambda: _guarded(self._ai_changed, self))
        self._ai_items = {}                        # job -> its "The AI is working on ..." message
        self.proposal_band, self.proposal_shown = None, ""   # Review: the proposed area or point on the map
        self.proposal_view, self.proposal_note = None, ""      # Review: a proposed command's result (item 6)
        self.confirm_view = None                               # the confirmation window's drawing, while open
        self._pins_followed = set()                # the pins layers whose changes update Review's count (U6)
        self._review_count_timer = QTimer(self)
        self._review_count_timer.setSingleShot(True)
        self._review_count_timer.setInterval(100)  # once, after a burst of changes
        self._review_count_timer.timeout.connect(lambda: _guarded(self._update_review_count, self))
        self._review_retries = 0                   # the file was busy: looked at again a few times
        self.guide_anchor = "top"
        self.clean = QgsSettings().value(CLEAN_SETTING, False, type=bool)   # Clean view: the words are hidden
        self.help_links = []                       # "How does this step work?" on each page

        body = QWidget()
        outer = PanelLayout(body)
        # the byline takes the theme's text colour (a fixed grey vanished on dark themes)
        title = QLabel("<b style='font-size:14pt'>COMELEC Cagayan QGIS</b><br>"
                       "<b style='font-size:11pt'>by PES Michael Camangeg</b>")
        title.setWordWrap(True)  # the panel can be narrow
        outer.addWidget(title)
        self.status = QLabel()
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setFormat("%v of %m barangays have precincts")
        self.progress.installEventFilter(self)          # shorter text when the panel is too narrow for it
        outer.addWidget(self.progress)
        # Needs your attention: above the steps, so it is seen in every step (the owner's decision of 8 December)
        self.attention = Attention(self.show_attention)
        outer.addWidget(self.attention)
        self._attention_timer = QTimer(self)
        self._attention_timer.setSingleShot(True)
        self._attention_timer.setInterval(0)      # once, after the save that set it off has finished
        self._attention_timer.timeout.connect(lambda: _guarded(self._fill_attention, self))
        # the tools (1.5.0-beta2): the same icons above every step; under them, what is on and what is not saved yet
        self._hand, self._last_tool = False, None          # H: the hand is on because of it; the tool it goes back to
        outer.addWidget(self._tool_strip())
        self.strip_tip = Tip("strip")
        outer.addWidget(self.strip_tip)
        self.mode_line = ModeLine(self._stop_or_back)
        outer.addWidget(self.mode_line)
        outer.addWidget(self._unsaved_line())

        self.tabs = QTabWidget()
        self.tabs.setStyleSheet("QTabBar::tab { padding: 4px 4px; }")
        self.tabs.setUsesScrollButtons(True)              # a narrow panel scrolls the tab bar instead of squeezing
        self.tabs.setElideMode(Qt.TextElideMode.ElideNone)
        self.tabs.addTab(self._scroll(self._setup_tab()), "1 Setup")
        self.tabs.addTab(self._scroll(self._draw_tab()), "2 Draw")
        self.tabs.addTab(self._scroll(self._voters_tab()), "3 Voters")
        self.tabs.addTab(self._scroll(self._check_tab()), "4 Check")
        self.tabs.addTab(self._scroll(self._maps_tab()), "5 Maps")
        self.tabs.addTab(self._scroll(self._guide_tab()), "Guide")   # as the others: its buttons made every step taller
        self.clean_btn = self._clean_icon()               # full mode: beside the tabs; EO mode has one in its step bar
        self.tabs.setCornerWidget(self.clean_btn, Qt.Corner.TopRightCorner)
        # EO mode (1.4.0, phase 3): the status card and the seven steps above the pages, the tab bar hidden
        self.body_layout = outer
        self.eo_steps = eo_steps.StepsPanel(self)
        outer.addWidget(self.eo_steps, 0)
        outer.addWidget(self.tabs, 1)
        outer.listed, outer.scrolls = self.attention, (self.eo_steps, self.tabs)
        outer.lines = (self.strip_tip, self.mode_line, self.unsaved)
        outer.words = (self.status, title, self.progress, self.strip_tip)
        self.tips = (self.strip_tip, self.adjust_tip, self.drag_tip, self.blocks_tip, self.command_tip, self.pop_tip,
                     self.atlas_tip)
        self.tabs.currentChanged.connect(self._edits_changed)   # the Undo label is current whenever step 2 is shown
        self.tabs.currentChanged.connect(lambda i: i == 3 and self._show_gap_width())
        self.tabs.currentChanged.connect(lambda i: _guarded(lambda: self.eo_steps.follow_tab(i), self))
        self.setWidget(body)

        prj = QgsProject.instance()
        prj.readProject.connect(self.refresh)
        prj.cleared.connect(self.refresh)
        prj.layersAdded.connect(self.refresh)
        prj.layersRemoved.connect(self.refresh)
        canvas = iface.mapCanvas()
        if hasattr(canvas, "contextMenuAboutToShow"):     # QGIS 3.16+: right-click menu on the map
            canvas.contextMenuAboutToShow.connect(self._context_menu)
        # H: the hand, and back to the tool (the PES's wish of 18 December). A key of QGIS's window, so it works
        # wherever the keyboard is but in a text box; it is QGIS's again while the panel is closed (showEvent, hideEvent)
        self._h_key = QShortcut(QKeySequence("H"), iface.mainWindow())
        self._h_key.setAutoRepeat(False)
        self._h_key.setEnabled(False)
        self._h_key.activated.connect(lambda: _guarded(self.toggle_hand, self))
        # the map mode (Part 3A, 6): the line under the icons and the hint by the cursor follow the map tool
        self.hint = CursorHint(canvas)
        canvas.mapToolSet.connect(self._map_tool_set)
        canvas.installEventFilter(self)                   # Esc leaves the panel's own map modes
        try:
            iface.currentLayerChanged.connect(self._update_mode)   # QGIS's tools: the mode depends on the map
        except (AttributeError, TypeError):
            pass
        self.apply_mode()
        self.refresh()

    # ------------------------------------------------------------------ layout helpers
    @staticmethod
    def _scroll(widget):
        """Put a step's page in a scroll area that reflows when the panel is resized, so nothing is cut off.

        Labels wrap, drop-down lists may become narrower than their longest entry (the full text is in the tooltip),
        button rows are Reflow widgets, form rows wrap. Only if the panel is narrower than the narrowest readable
        layout does a horizontal scroll bar appear (before, the overflow was silently clipped).
        """
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        sa.setFrameShape(QFrame.Shape.NoFrame)
        sa.setWidget(widget)
        for form in widget.findChildren(QFormLayout):
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        for lab in widget.findChildren(QLabel):
            lab.setWordWrap(True)
        for cb in widget.findChildren(QComboBox):
            cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            cb.setMinimumContentsLength(6)
            cb.currentTextChanged.connect(lambda t, c=cb: c.setToolTip(as_written(t)))   # a name from the file
        return sa

    def _help_link(self, anchor, text="How does this step work?"):
        lab = QLabel(f"<a href='#{anchor}'>{text}</a>")
        lab.linkActivated.connect(lambda _l, a=anchor: self.show_guide(a))
        self.help_links.append(lab)
        return lab

    # ------------------------------------------------------------------ Clean view (1.5.0-beta2)
    def _clean_icon(self):
        """The eye: one in EO mode's step bar, one beside full mode's tabs."""
        b = ToolIcon(os.path.join(ICONS, "clean_view.svg"), "Clean view", "Clean view", "Clean view", self.toggle_clean)
        b.hint("Clean view", "Hides the words and keeps the tools. Press it again to show the words as you left them.")
        return b

    def toggle_clean(self):
        self.clean = not self.clean
        QgsSettings().setValue(CLEAN_SETTING, self.clean)
        self._show_words()

    def _show_words(self):
        """What the mode and Clean view show of the panel's words. Clean view hides the line under the title, the words
        of a step, the barangay's PSGC line, the help links and the tips. The tools, what is on, the warnings, the
        voting centers to place and the barangay lists stay."""
        full, words = eo_mode.is_full(), not self.clean
        self.status.setVisible(words or self.ws is None)      # no map open: it says what to do first
        self.progress.setVisible(full and self.ws is not None)     # a kit has every barangay's precincts
        self.brgy_info.setVisible(words)
        for key in ("method", "commands"):
            self.groups[key].setVisible(full and words)
        for link in self.help_links:              # EO mode: About this step has the step's own link
            link.setVisible(words and (full or self.eo_steps.isAncestorOf(link)))
        for tip in self.tips:
            tip.set_quiet(self.clean)
        self.clean_btn.setVisible(full)
        self.clean_btn.mark(self.clean)
        self.eo_steps.show_words()

    def open_page(self, index):
        """Open a page of the panel from the add-on's own words (a message, Needs your attention, a help link). EO mode:
        its step comes along, also when the page is still the last one used, behind the status card or a step with no
        page (the tabs then report no change)."""
        self.tabs.setCurrentIndex(index)
        self.eo_steps.follow_tab(index)

    def show_guide(self, anchor="top"):
        self.open_page(self.tabs.count() - 1)
        self.guide.scrollToAnchor(anchor)
        self.guide_anchor = anchor
        # asked from the Ask the AI tab (its ?) or a message: this panel may be the tab behind it, or closed
        self.show()
        self.raise_()

    # ------------------------------------------------------------------ EO mode and full mode (1.4.0)
    def _mode_box(self):
        """The mode line on top of 1 Setup, with the key file's buttons (decision 5, B)."""
        box = QGroupBox()
        bv = QVBoxLayout(box)
        self.eo_mode_line = _wrap("")
        self.eo_mode_line.setAccessibleName("EO mode or full mode")
        bv.addWidget(self.eo_mode_line)
        self.key_install_btn = _button("Install a key file...", self.install_key,
                                       "The provincial office's key file turns on full mode on this computer")
        self.key_make_btn = _button("Make a key file for another computer...", self.make_key,
                                    "A key file turns on full mode on the computer it is installed on. Give it only "
                                    "to the provincial office and EBAD's QGIS team")
        self.key_remove_btn = _button("Remove this computer's key", self.remove_key,
                                      "Back to EO mode on this computer")
        for b in (self.key_install_btn, self.key_make_btn, self.key_remove_btn):
            bv.addWidget(b)
        return box

    def apply_mode(self):
        """Show the panel for this computer's mode. EO mode hides what makes towns, changes the POP's data by hand,
        or is the AI's (the plan's list): Start a town and the Setup boxes; Start precincts, Select, Split, Draw by
        hand; street blocks; the command box; Change number, Merge, Lock, Unlock, Drag a boundary; Comment for the AI
        and Review AI proposals; Add voting center, Trace road; Renumber; the expert layouts. So the groups Precincts,
        Fine-tune and Points and lines go (1.5.0-beta2): the tools an EO keeps are the icons at the top. Move boundary
        is under More as "Move boundary (small fixes)" (1.5.0, decision 3 of the Adjust boundary plan)."""
        full = eo_mode.is_full()
        key = eo_mode.installed_key()
        if full:
            office = f" (key from {html_escape(key['office'])})" if key and key.get("office") else ""
            self.eo_mode_line.setText(f"<b>Full mode</b>{office}: every tool is on. Each map file opened in full mode "
                                   "records the day.")
        else:
            self.eo_mode_line.setText("<b>EO mode</b>: you move precinct boundaries, write territory descriptions, "
                                   "place voting centers and add sitios. Precincts, their numbers and voters change "
                                   "only through Update from the POP (step 2).")
        self.key_install_btn.setVisible(not full)
        self.key_make_btn.setVisible(full)
        self.key_remove_btn.setVisible(full and key is not None)
        # the groups of step 2 whose tools an EO keeps are the icons at the top (1.5.0-beta2)
        for w in (self.setup_intro, self.start_group, self.setup_manual, self.groups["precincts"],
                  self.groups["finetune"], self.groups["lines"], self.groups["maps_experts"]):
            w.setVisible(full)
        self._show_words()
        for key, icon in self.strip.icons.items():
            icon.setVisible(key not in (("move_vc", "checked") if full else ("merge", "number", "add_vc", "comment")))
        self.voters_buttons.hide_items(() if full else (self.renumber_btn,))
        for act in (self.drag_act, self.lock_act, self.unlock_act, self.ai_send_all, self.ai_settings_btn,
                    self.move_vc_act):
            act.setVisible(full)
        self.vertex_act.setVisible(not full)
        self.strip.icons["attrs"].hint("Edit attributes", "Click a precinct to type its territory, voting center and "
                                       "remarks." if full else "Click a precinct to see its form, and write its "
                                       "territory description there. The rest comes from the POP.")
        self.vc_more.hint("Voting centers", ("Move a voting center, or place" if full else "Place") +
                          " a voting center of the POP that is not on the map yet.")
        self.more_btn.hint("More", ("Drag a boundary, Describe territories, Checked on the ground, Lock as final, "
                                    "History and the AI companion" if full else "Move boundary (small fixes), Describe "
                                    "territories, Checked on the ground and History") +
                           "; and names under the icons.")
        brgy = self.brgy.currentData() if self.ws else None
        self._blocks_update(self.ws.barangays.getFeature(brgy) if brgy is not None else None)
        self.eo_steps.apply(full)        # EO mode: the status card and the steps; full mode: the tabs

    def _mode_switched(self):
        """The key file changed: the layers and the panel follow at once."""
        full = eo_mode.is_full()
        self.stop_mode(done=True)        # the tool that is on may not be one of this mode's
        if self.ws:
            eo_mode.apply(self.ws)
        self.apply_mode()
        self.mode_changed.emit(full)
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text("Full mode is on." if full else
                                                                          "EO mode is on."))

    def install_key(self):
        path = pick_key_file(self)
        if not path:
            return None
        try:
            key = eo_mode.install_key(path)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(
                str(exc) if isinstance(exc, ValueError) else f"The key file could not be installed: {exc.strerror or exc}"))
            return None
        self._mode_switched()
        return key

    def make_key(self):
        """A key file for another computer (full mode only): the office it is for, then where to save it."""
        if not eo_mode.is_full():
            return None
        office, ok = ask_text(self, "Make a key file", "Which office is this key for? (for example: Provincial "
                              "Election Office of Cagayan). Write the office, never a person's name.", "Next",
                              required=True)
        if not ok or not office.strip():
            return None
        path = save_key_file(self)
        if not path:
            return None
        try:
            eo_mode.make_key(path, office)
        except OSError as exc:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(
                f"The key file could not be saved: {exc.strerror or exc}"))
            return None
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(
            f"Key file saved: {path}. On the other computer: 1 Setup, Install a key file."))
        return path

    def remove_key(self):
        if QMessageBox.question(self, "COMELEC Cagayan QGIS", "Remove this computer's key file? The panel goes back "
                                "to EO mode at once.") != QMessageBox.StandardButton.Yes:
            return False
        eo_mode.remove_key()
        self._mode_switched()
        return True

    # ------------------------------------------------------------------ tab 1: setup
    def _setup_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.addWidget(self._mode_box())
        self.setup_intro = _wrap("Make one <b>workspace</b> (a single GeoPackage file) for your area of "
                                 "responsibility. It copies the barangays of your city/municipality and adds empty "
                                 "layers for precincts, voting centers, sitios/puroks and roads, styled and ready, in "
                                 "EPSG:4326 - WGS 84 as in the COMELEC QGIS Manual.")
        v.addWidget(self.setup_intro)
        v.addWidget(self._help_link("setup"))

        st = QGroupBox()   # Start a town (beta8, W1): the first thing in 1 Setup
        self.start_group = st
        stv = QVBoxLayout(st)
        stv.addWidget(_wrap("<b>Start a town</b>: point me at the folder with your files (barangay map, POP, roads). "
                            "I check them, then make your town's map file with TEMPORARY precinct territories already "
                            "drawn. Fixed rules: no AI, no internet. A provincial office can start every town at once, "
                            "one kit folder per town."))
        self.start_town_btn = _button("Start a town...", self.start_town_clicked,
                                      "Find your files, check them (nothing is changed), then make your town's map "
                                      "file. Or start every town of the province, one kit folder each.")
        stv.addWidget(self.start_town_btn)
        self.start_auto = QCheckBox("Open it by itself")   # short: a check box does not wrap in a 240 px panel
        self.start_auto.setToolTip("Open Start a town by itself when this panel opens and no map is open")
        self.start_auto.setChecked(_true(QgsSettings().value(START_AUTO, True)))
        self.start_auto.toggled.connect(lambda on: QgsSettings().setValue(START_AUTO, bool(on)))
        stv.addWidget(self.start_auto)
        self.area_map_btn = _button("Province or district map...", self.area_map_clicked,
                                    "A map of the province, a legislative district or the region: towns shaded by "
                                    "voters, with precincts and voters, one page per town. One PDF; nothing else is "
                                    "changed.")
        self.area_map_btn.setAccessibleName("Province or district map")
        stv.addWidget(self.area_map_btn)
        # 1.4.0, phase 4: the provincial office opens an EO's returned map, accepts or sends back each barangay
        self.receive_btn = _button("Receive a returned map...", self.receive_return_clicked,
                                   "Open an EO's return ZIP (their Send back): what changed since the kit, barangay "
                                   "by barangay; accept each barangay or send it back with a reason")
        self.receive_btn.setAccessibleName("Receive a returned map")
        stv.addWidget(self.receive_btn)
        v.addWidget(st)

        # today's boxes, folded (W1): for the PES office and for unusual files
        self.setup_manual = FoldGroup("setup_manual", "Choose the files myself", fold_when_drawn=True)
        mv = QVBoxLayout(self.setup_manual.inner)
        g = QGroupBox("New workspace")
        f = QFormLayout(g)
        self.src = QgsMapLayerComboBox()
        self.src.setFilters(layer_filter("PolygonLayer"))
        self.src.layerChanged.connect(self._source_changed)
        f.addRow("Barangay boundaries layer", self.src)
        self.fcombo = {}
        for key, label in FIELD_LABELS:
            cb = QgsFieldComboBox()
            cb.setAllowEmptyFieldName(True)
            cb.fieldChanged.connect(self._fill_towns if key in ("citymun", "prov") else (lambda *_: None))
            self.fcombo[key] = cb
            f.addRow(label, cb)
        self.town = QComboBox()
        self._town_choice, self._filling = None, False  # the town the user picked survives list refills
        self.town.currentIndexChanged.connect(self._town_picked)
        town_label = QLabel("Your city/municipality")  # plain text: a rich-text row label wrapped after "city/"
        bold = town_label.font()
        bold.setBold(True)
        town_label.setFont(bold)
        town_label.setWordWrap(False)
        f.addRow(town_label, self.town)
        self.district = QLineEdit()
        self.district.setPlaceholderText("e.g. 3rd District (optional)")
        f.addRow("District", self.district)
        self.folder = QgsFileWidget()
        self.folder.setStorageMode(QgsFileWidget.StorageMode.GetDirectory)
        self.folder.setFilePath(QgsSettings().value("precinct_maker/last_folder", os.path.expanduser("~")))
        f.addRow("Save in folder", self.folder)
        self.base_choice = QComboBox()
        for key, (title, _u, _z) in basemaps.BASEMAPS.items():
            self.base_choice.addItem(title, key)
        self.base_choice.addItem("No basemap", "")
        f.addRow("Basemap", self.base_choice)
        f.addRow(_button("Create workspace", self.create_workspace))
        mv.addWidget(g)
        v.addWidget(self.setup_manual)
        self.setup_manual.follow(True)   # folded until the EO opens it (then as the EO left it)

        g2 = QGroupBox()   # its title is a wrapping label: a group-box title cannot wrap, and was wider than a 240 px panel
        g2v = QVBoxLayout(g2)   # one column: the file box and its button side by side were wider than a 240 px panel
        g2v.addWidget(_wrap("<b>Open an existing workspace</b>"))
        self.existing = QgsFileWidget()
        self.existing.setFilter("COMELEC Cagayan QGIS workspace (*_Precincts.gpkg);;GeoPackage (*.gpkg)")
        g2v.addWidget(self.existing)
        g2v.addWidget(_button("Open workspace", self.open_workspace))
        g2v.addWidget(_wrap("Got a POP file? Check it before you start."))
        self.setup_check_pop_btn = _button("Check POP file...", self.check_pop,
                                           "Read a POP file and say what is wrong with it. No workspace needed.")
        self.setup_check_pop_btn.setAccessibleName("Check POP file before starting")
        g2v.addWidget(self.setup_check_pop_btn)
        v.addWidget(g2)
        v.addStretch(1)
        self._source_changed(self.src.currentLayer())
        return w

    def _sync_source(self):
        """The layer combo auto-selects newly added layers without a change signal; catch that here."""
        layer = self.src.currentLayer()
        if layer is not self._last_src:
            self._source_changed(layer)

    def _source_changed(self, layer):
        self._last_src = layer
        for key, cb in self.fcombo.items():
            cb.blockSignals(True)
            cb.setLayer(layer)
            cb.setField("")
            if layer is not None:
                names = {f.name().lower(): f.name() for f in layer.fields()}
                for cand in GUESS[key]:
                    if cand.lower() in names:
                        cb.setField(names[cand.lower()])
                        break
            cb.blockSignals(False)
        self._fill_towns()

    def _town_picked(self, *_):
        if not self._filling and self.town.currentData() is not None:
            self._town_choice = self.town.currentData()

    def _fill_towns(self, *_):
        """Refill the town list (layers come and go while a workspace loads) without losing the user's pick."""
        self._filling = True
        try:
            self._fill_towns_now()
        finally:
            self._filling = False
        # QComboBox.findData cannot compare Python tuples: look the pick up ourselves.
        idx = next((i for i in range(self.town.count()) if self.town.itemData(i) == self._town_choice), -1)
        if self._town_choice is not None and idx >= 0:
            self.town.setCurrentIndex(idx)

    def _fill_towns_now(self):
        self.town.clear()
        layer = self.src.currentLayer()
        cm, pv = self.fcombo["citymun"].currentField(), self.fcombo["prov"].currentField()
        if layer is None or not cm:
            return
        pairs = set()
        req = QgsFeatureRequest().setSubsetOfAttributes([cm] + ([pv] if pv else []), layer.fields())
        req.setFlags(no_geometry_flag())
        for f in layer.getFeatures(req):
            pairs.add((str(f[cm] or ""), str(f[pv] or "") if pv else ""))
        for town, prov in sorted(p for p in pairs if p[0] and p[0] != "NULL"):
            self.town.addItem(f"{town} ({prov})" if prov else town, (town, prov))

    def create_workspace(self):
        layer, data = self.src.currentLayer(), self.town.currentData()
        folder = self.folder.filePath()
        if layer is None or not data or not folder:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", "Choose the barangay layer, your city/municipality and a folder.")
            return
        mapping = {k: cb.currentField() for k, cb in self.fcombo.items()}
        if not mapping["brgy"]:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", "Choose the field that holds the barangay name.")
            return
        QgsSettings().setValue("precinct_maker/last_folder", folder)
        try:
            with Busy():
                gpkg = workspace.build_workspace(layer, mapping, data[0], folder, self.district.text().strip(),
                                                 prov_value=data[1] or None)
                self._load(gpkg, self.base_choice.currentData())
        except FileExistsError as exc:
            if QMessageBox.question(self, "COMELEC Cagayan QGIS", as_written(
                f"A workspace already exists:\n{exc}\n\nOpen it instead?")) \
                    == QMessageBox.StandardButton.Yes:
                self._load(str(exc), self.base_choice.currentData())
        except Exception as exc:  # noqa: BLE001 - report every failure to the user
            QMessageBox.critical(self, "COMELEC Cagayan QGIS", as_written(f"Could not create the workspace:\n{exc}"))

    def start_town_clicked(self):
        """1 Setup, Start a town (beta8): the wizard, beside the panel (not modal). Shown again if already open."""
        try:
            from .wizard import StartTownWizard
            old = getattr(self, "start_wizard", None)
            if old is not None and not sip.isdeleted(old) and old.isVisible():
                old.raise_()
                old.activateWindow()
                return old
            self.start_wizard = StartTownWizard(self, open_map=self.open_started_map)
            self.start_wizard.show()
            return self.start_wizard
        except Exception:  # noqa: BLE001 - plain words for the EO, the details in the log
            unexpected(self)
            return None

    def area_map_clicked(self):
        """1 Setup, Province or district map... (beta10, Q13): its window, beside the panel (not modal). Shown again
        if already open."""
        try:
            from .area_dialog import AreaMapDialog
            old = getattr(self, "area_window", None)
            if old is not None and not sip.isdeleted(old) and old.isVisible():
                old.raise_()
                old.activateWindow()
                return old
            self.area_window = AreaMapDialog(self)
            self.area_window.show()
            return self.area_window
        except Exception:  # noqa: BLE001 - plain words for the EO, the details in the log
            unexpected(self)
            return None

    def receive_return_clicked(self):
        """1 Setup, Receive a returned map... (1.4.0, phase 4; full mode): its window, beside the panel (not modal).
        Shown again if already open."""
        try:
            from .returns_dialog import ReturnDialog
            old = getattr(self, "return_window", None)
            if old is not None and not sip.isdeleted(old) and old.isVisible():
                old.raise_()
                old.activateWindow()
                return old
            self.return_window = ReturnDialog(self)
            self.return_window.show()
            return self.return_window
        except Exception:  # noqa: BLE001 - plain words for the office, the details in the log
            unexpected(self)
            return None

    def open_started_map(self, files):
        """The wizard's Open my map: the town's own QGIS project, made with its map file (QGIS first asks to save the
        open project; if the EO cancels, nothing changes). Without the project file, the map file is loaded here."""
        try:
            qgz, gpkg = files.get("qgz"), files.get("gpkg")
            if qgz and os.path.exists(qgz):
                if self.iface.addProject(qgz):
                    self.refresh()
                    self.iface.messageBar().pushSuccess(LOG_TAG, "Your town's map is open. Each territory says "
                                                        "TEMPORARY DRAFT: move its lines in step 2, Draw.")
                    self.open_page(1)
                else:   # the EO kept the open project, or QGIS could not read the file: say where it is
                    self.iface.messageBar().pushInfo(LOG_TAG, bar_text(f"Your town's map was not opened. It is in "
                                                     f"{os.path.dirname(qgz)}: open {os.path.basename(qgz)} with "
                                                     "Project > Open when you are ready."))
                return
            if gpkg and os.path.exists(gpkg):
                with Busy():
                    self._load(gpkg, "google_satellite")
        except Exception:  # noqa: BLE001
            unexpected(self)

    def _start_wizard_once(self):
        """W1: Start a town opens by itself once per session when the panel opens with no workspace and no saved
        project, unless the EO unticked the box under Start a town. Never in an offscreen run (the tests)."""
        if getattr(self, "_start_auto_done", False):
            return
        self._start_auto_done = True
        if not _true(QgsSettings().value(START_AUTO, True)) or QApplication.platformName() in ("offscreen", "minimal"):
            return
        prj = QgsProject.instance()
        if prj.fileName() or workspace.Workspace.from_project(prj) is not None:
            return
        self.start_town_clicked()

    def open_workspace(self):
        path = self.existing.filePath()
        if not path or not os.path.exists(path):
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", "Choose a *_Precincts.gpkg workspace file.")
            return
        try:
            with Busy():
                self._load(path, "google_satellite")
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "COMELEC Cagayan QGIS", as_written(f"Could not open the workspace:\n{exc}"))

    def _load(self, gpkg, basemap_key):
        workspace.check_workspace(gpkg)  # a wrong file fails here, before anything in the project changes
        cur = workspace.Workspace.from_project()
        if cur and cur.gpkg and os.path.normcase(os.path.abspath(cur.gpkg)) != os.path.normcase(os.path.abspath(gpkg)):
            left = returns.unsaved(cur)
            if left:                                 # replacing the map would drop them without a word
                QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(
                    f"The map of {cur.citymun or 'another town'} is open and has unsaved changes ({', '.join(left)}). "
                    "Press Save (or Discard) on the yellow line first, then open the other map again."))
                return
            if QMessageBox.question(self, "COMELEC Cagayan QGIS", as_written(
                f"This project already holds the workspace of "
                f"{cur.citymun or 'another town'}.\n\nReplace it with the one you chose? "
                "(Save your edits first; the old file itself is not deleted.)")) \
                    != QMessageBox.StandardButton.Yes:
                return
            workspace.unload_workspace(cur)
        ws = workspace.load_workspace(gpkg, basemap_key=basemap_key or None)
        for err in getattr(ws, "setup_errors", []):
            self.iface.messageBar().pushWarning("COMELEC Cagayan QGIS", bar_text(
                f"Setup step skipped ({err}). See Log Messages > COMELEC Cagayan QGIS."))
        self.iface.mapCanvas().setDestinationCrs(ws.crs)
        pins = QgsVectorLayer(f"{ws.gpkg}|layername={comments.TABLE}", comments.TITLE, "ogr")
        if pins.isValid() and pins.featureCount() > 0:   # its comments' pins at once (none made: nothing created)
            comments.show(ws, upgrade=False)               # opening never writes to the file
        self.refresh()
        self.zoom_to(ws.aor.extent(), ws.aor.crs())
        prj = QgsProject.instance()
        if not prj.fileName():
            path = os.path.join(os.path.dirname(gpkg), os.path.basename(gpkg).replace("_Precincts.gpkg",
                                                                                     "_PrecinctMap.qgz"))
            if not os.path.exists(path):
                prj.write(path)
        if eo_mode.is_full():
            self.iface.messageBar().pushSuccess("COMELEC Cagayan QGIS", bar_text(
                f"Workspace ready: {ws.citymun}. Next: step 2, Draw."))
            self.open_page(1)
        else:                            # EO mode: the status card says what to do next (eo_steps)
            self.iface.messageBar().pushSuccess("COMELEC Cagayan QGIS", bar_text(
                f"Kit open: {ws.citymun}. The panel's Next step says what to do."))

    # ------------------------------------------------------------------ tab 2: draw
    def _tool_strip(self):
        """The icons at the top (1.5.0-beta2, docs/panel-redesign/README.md), in one fixed order: EO mode shows seven
        tools, full mode ten; then Undo, Redo and More. Each keeps the name its button had, for screen readers and the
        GUI tests. The tools not among them stay as buttons in step 2's groups (full mode), or are under More."""
        strip = self.strip = ToolStrip()
        tools = (   # key, icon, its name read out, what the button says, the name under the icon, what it does, action
            ("hand", "mActionPan", "Hand, move the map", "Hand", "Hand (H)",
             "Move the map: drag it. Press H again to go back to the tool you were using. Holding Space moves the map "
             "too.", self.toggle_hand),
            ("adjust", "adjust_boundary", "Adjust a precinct's boundary", "Adjust boundary", "Adjust",
             "Pick a precinct, then drag the points of its boundary: the neighbours change with it, with no gaps or "
             "overlaps. Done when you release; Undo reverses it.", self.tool_adjust),
            ("give", "mActionReshape", "Give area to a precinct", "Give land", "Give land",
             "Draw around the land (it snaps to roads), then click the precinct that receives it. No gaps, no "
             "overlaps. Saved at once; Undo reverses it.", self.tool_give_area),
            ("merge", "mActionMergeFeatures", "Merge selected precincts", "Merge selected", "Merge",
             "Select two or more precincts of one barangay (2. Select a precinct; Shift-click to add), then press "
             "this. You see what will happen first; Undo reverses it.", self.merge_selected),
            ("number", "mIconFieldInteger", "Change number", "Change number", "Number",
             "Click a precinct to give it another POP number of its barangay; the one that had it swaps; POP data "
             "follows. Saved at once; Undo reverses it.", self.tool_change_number),
            ("move_vc", "voting_center", "Move a voting center", "Move a voting center", "Voting\ncenter",
             "Drag a voting center's point to its building. Its name and its precincts come from the POP and do not "
             "change. Saved at once; Undo reverses it.", self.tool_move_vc),
            ("add_vc", "voting_center", "Add voting center", "Add voting center", "Voting\ncenter",
             "Click where a new voting center stands, then type its name. The small arrow: move one, or place one of "
             "the POP that is not on the map yet.", lambda: self.tool_add("voting_centers")),
            ("sitio", "sitio_purok", "Add sitio / purok", "Add sitio / purok", "Sitio /\npurok",
             "Click where the sitio or purok is, then type its name.", self.tool_sitio),
            ("checked", "mIconSuccess", "Territory checked, click a precinct", "Territory checked", "Checked",
             "Click a precinct whose territory is right, then say why. Step 7 sends it back as checked.",
             lambda: self.eo_steps.pick_checked()),
            ("attrs", "mActionEditTable", "Edit attributes", "Edit attributes", "Edit\nattributes", "",   # apply_mode
             self.tool_identify),
            ("comment", "mMessageLog", "Comment for the AI", "Comment for the AI", "Comment",
             "Click a boundary, precinct, road or voting center and write what should change; the AI makes the edit or "
             "proposes it.", self.tool_comment),
            # the text says what it will undo; the name read out stays the same, and differs from QGIS's own "Undo"
            # (Digitizing toolbar), which undoes only unsaved drawing of the active layer
            ("undo", "mActionUndo", "Undo last change", "Nothing to undo", "Undo", "", self.undo),
            ("redo", "mActionRedo", "Redo last undone change", "Nothing to redo", "Redo", "", self.redo))
        for key, icon, name, text, short, words, slot in tools:
            own = os.path.join(ICONS, icon + ".svg")
            b = strip.icons[key] = ToolIcon(own if os.path.exists(own) else QGIS_ICONS + icon + ".svg", name, text,
                                            short, functools.partial(self._press_icon, key, slot),
                                            tool=key not in ("merge", "undo", "redo"))
            b.hint(text, words, "H" if key == "hand" else "")
        i = strip.icons
        self.adjust_btn, self.give_btn, self.merge_btn = i["adjust"], i["give"], i["merge"]
        self.change_btn, self.comment_btn = i["number"], i["comment"]
        self.add_vc_btn, self.move_vc_btn = i["add_vc"], i["move_vc"]
        self.undo_btn, self.redo_btn = i["undo"], i["redo"]
        # the voting center's small arrow: a button of its own, so screen readers (and the GUI tests) reach both
        self.vc_menu = QMenu(self)
        self.move_vc_act = self.vc_menu.addAction("Move a voting center")
        self.move_vc_act.triggered.connect(lambda _c=False: _guarded(self.tool_move_vc, self))
        self.place_vc_act = self.vc_menu.addAction("Place a voting center...")
        self.place_vc_act.triggered.connect(lambda _c=False: _guarded(lambda: self.eo_steps.place_vc(), self))
        self.vc_menu.aboutToShow.connect(lambda: _guarded(self._fill_vc_menu, self))
        self.vc_more = self._menu_icon("\u25be", "More for voting centers", self.vc_menu)
        vc = QWidget()                             # the icon and its arrow go to a second row together
        row = QHBoxLayout(vc)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        for w in (i["add_vc"], i["move_vc"], self.vc_more):
            row.addWidget(w)
        self.more_btn = self._menu_icon("More \u25be", "More fine-tune actions", self._make_more_menu())
        strip.add(i["hand"], "|", i["adjust"], i["give"], i["merge"], i["number"], "|", vc, i["sitio"], "|",
                  i["checked"], i["attrs"], i["comment"], "|", i["undo"], i["redo"], self.more_btn)
        self.names_act.setChecked(QgsSettings().value(NAMES_SETTING, False, type=bool))
        return strip

    @staticmethod
    def _menu_icon(text, name, menu):
        """A button of the strip that opens a menu. DelayedPopup + clicked -> showMenu, not InstantPopup: a click opens
        the menu at once either way, but Qt's accessible "Show Menu" action does nothing on an InstantPopup button
        (screen readers, the GUI tests)."""
        b = ToolIcon("", name, text, text, lambda: b.showMenu(), tool=False)
        b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        b.setFixedWidth(b.drawn_width() + 6)
        b.setMenu(menu)
        b.setPopupMode(QToolButton.ToolButtonPopupMode.DelayedPopup)
        return b

    def _fill_vc_menu(self):
        n = len(voting_centers.unplaced(self.ws)) if self.ws else 0
        self.place_vc_act.setText(f"Place a voting center... ({n} not on the map yet)" if n else
                                  "Place a voting center... (all are placed)")
        self.place_vc_act.setEnabled(bool(n))

    def _press_icon(self, key, slot):
        """An icon was pressed. With a map tool on, the keys go to the map (Esc, Space; H works everywhere)."""
        _guarded(slot, self.strip)
        if self.strip.icons[key].isCheckable():
            self.iface.mapCanvas().setFocus()

    def _show_names(self, on):
        QgsSettings().setValue(NAMES_SETTING, bool(on))
        self.strip.show_names(on)

    def _unsaved_line(self):
        """'Unsaved changes: Save / Discard', under the icons while QGIS's own drawing tools left something unsaved."""
        self.unsaved = QFrame()
        self.unsaved.setObjectName("UnsavedChanges")
        self.unsaved.setFrameShape(QFrame.Shape.StyledPanel)
        self.unsaved.setStyleSheet("QFrame#UnsavedChanges { background: #fff4ce; border: 1px solid #e0b100; "
                                   "border-radius: 3px; } QLabel#UnsavedLabel { color: #4a3800; }")
        self.unsaved_label = QLabel("<b>Unsaved changes</b>")
        self.unsaved_label.setObjectName("UnsavedLabel")
        self.unsaved_label.setWordWrap(True)
        save = _button("Save", self.save_edits, "Write the unsaved changes to the workspace file")
        discard = _button("Discard", self.discard_edits, "Throw away the changes made since the last save")
        # names read out by accessibility tools: QGIS's own toolbar has a "Save" (the project) too
        save.setAccessibleName("Save unsaved changes")
        discard.setAccessibleName("Discard unsaved changes")
        QVBoxLayout(self.unsaved).addWidget(Reflow([(self.unsaved_label, True), (save, False), (discard, False)]))
        self.unsaved.setVisible(False)
        return self.unsaved

    def _draw_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        # the groups fold away when their title is clicked, and remember it (U6); most-used first
        self.groups = {}
        g0 = self._group("method", "Where to start", fold_when_drawn=True)
        g0v = QVBoxLayout(g0.inner)
        g0v.addWidget(_wrap("<b>Start from the barangay, then split.</b> The first precinct is a copy of the whole "
                            "barangay; split it along streets, rivers and sitio lines until each piece is one mother "
                            "precinct. Precincts then never overlap, leave gaps or cross into another barangay."))
        g0v.addWidget(self._help_link("draw"))
        v.addWidget(g0)
        self.adjust_tip = Tip("adjust")            # adjust boundary (1.5.0): shown when the tool first starts
        self.adjust_tip.setVisible(False)
        v.addWidget(self.adjust_tip)
        g = self._group("barangay", "Barangay")
        grid = QVBoxLayout(g.inner)
        self.brgy = QComboBox()
        self.brgy.currentIndexChanged.connect(self._brgy_changed)
        grid.addWidget(SpillRow(self.brgy, _button("Zoom to it", self.zoom_brgy)))   # Zoom under the list when narrow
        # the whole barangay, or one of its precincts: Zoom to it (and choosing here) zooms to it and highlights it; a
        # precinct is also selected, so QGIS's split tool cuts only it (PES, 4 Dec 2026: Reyes)
        self.prc_pick = QComboBox()
        self.prc_pick.setAccessibleName("Precinct to zoom to")
        self.prc_pick.setToolTip("Zoom to the whole barangay, or to one of its precincts. A precinct is also selected "
                                 "(yellow), so the split tool cuts only that precinct.")
        self.prc_pick.activated.connect(lambda *_: self.zoom_brgy())
        self._picked = None              # the precinct fid the list selected on the map (to clear only its own)
        grid.addWidget(self.prc_pick)
        self.brgy_info = QLabel()
        grid.addWidget(self.brgy_info)
        self._blocks_rows(grid)                    # street blocks (phase 2, #8)
        v.addWidget(g)

        g2 = self._group("precincts", "Precincts")
        self.start_prc_btn = _button("1. Start precincts for this barangay", self.start_brgy,
                                     "Adds one precinct covering the whole barangay, numbered automatically")
        self.select_btn = _button("2. Select a precinct", self.tool_select, "Click the precinct you want to split")
        self.split_btn = _button("3. Split it", self.tool_split,
                                 "Draw a line across the selected precinct; right-click to finish")
        self.draw_hand_btn = _button("Draw by hand", lambda: self.tool_add("precincts"),
                                     "Draw a precinct freehand (new precincts cannot overlap old ones)")
        self.vertex_btn = _button("Move boundary", self.tool_vertex,
                                  "Shared boundaries move together (topological editing is on)")
        self.precinct_buttons = Reflow([
            (self.start_prc_btn, True), (self.select_btn, False), (self.split_btn, False),
            (self.vertex_btn, False), (self.draw_hand_btn, False)])
        QVBoxLayout(g2.inner).addWidget(self.precinct_buttons)
        v.addWidget(g2)

        g5 = self._group("finetune", "Fine-tune")  # a group title cannot wrap: keep it short (panel reflow)
        g5v = QVBoxLayout(g5.inner)
        g6 = self._group("commands", "About commands", fold_when_drawn=True)
        QVBoxLayout(g6.inner).addWidget(_wrap(
            "Type a <b>command</b>, e.g. <i>merge 214A 215A</i>: the line under the box says what it will do before you "
            "run it, and <b>?</b> lists every command. Or adjust by hand, or right-click the map and leave a <b>comment "
            "for the AI</b>."))
        g5v.addWidget(g6)
        self._command_row(g5v)
        self.review_btn = _button("Review AI proposals", self.review_proposals,
                                  "Approve or reject the changes the AI proposes (merges, numbers, boundaries); "
                                  "approving a merge or number change carries it out at once")
        self.review_btn.setAccessibleName("Review AI proposals")
        self._review_waiting = 0
        g5v.addWidget(self.review_btn)
        self.drag_tip = Tip("drag")                # drag a boundary (phase 2, #7): shown when the tool first starts
        self.drag_tip.setVisible(False)
        g5v.addWidget(self.drag_tip)
        self.pin_legend = _wrap(comments.legend_html())   # the comment pins: shape, colour and word (U8)
        self.pin_legend.setAccessibleName("Comment pins legend")
        self.pin_legend.setToolTip("\n".join(f"{x[5]}: {x[6]}" for x in comments.STATUS_STYLE))
        g5v.addWidget(self.pin_legend)
        v.addWidget(g5)

        g3 = self._group("lines", "Points and lines", fold_when_drawn=True)
        self.trace_road_btn = _button("Trace road / street", lambda: self.tool_add("roads"))
        QVBoxLayout(g3.inner).addWidget(self.trace_road_btn)
        v.addWidget(g3)

        g4 = self._group("basemap", "Basemap", fold_when_drawn=True)
        short = {"google_satellite": "Google Satellite", "google_hybrid": "Google Hybrid", "esri_imagery": "Esri Imagery",
                 "namria": "NAMRIA Geoportal", "osm": "OpenStreetMap"}
        items = [(_button(short.get(key, title), lambda _c=False, k=key: self.add_base(k), title), False)
                 for key, (title, _u, _z) in basemaps.BASEMAPS.items()]
        QVBoxLayout(g4.inner).addWidget(Reflow(items + [(_button("Own imagery file...", self.add_local), True)]))
        v.addWidget(g4)
        for grp in self.groups.values():
            grp.follow(False)     # as the EO left them; folding by the work waits for a workspace (refresh)
        v.addStretch(1)
        return w

    def _group(self, key, title, fold_when_drawn=False, folded_first=False):
        grp = FoldGroup(key, title, fold_when_drawn, folded_first)
        self.groups[key] = grp
        return grp

    def _make_more_menu(self):
        """More (U6): the actions that are not icons."""
        self.more_menu = QMenu(self)
        self.more_menu.setObjectName("FineTuneMore")
        self.more_menu.setToolTipsVisible(True)

        def entry(text, slot, tip):
            act = self.more_menu.addAction(text)
            act.setToolTip(tip)
            act.setStatusTip(tip)
            act.triggered.connect(lambda _c=False, fn=slot: _guarded(fn, self))
            return act
        # drag a boundary (phase 2, #7): the line between two precincts, in a barangay built from street blocks
        self.drag_act = entry("Drag a boundary", self.tool_drag,
                              "Hover the line between two precincts, press and drag into the neighbour: each street "
                              "block you pass changes side. Saved when you release; Undo reverses it")
        # EO mode (decision 3 of the Adjust boundary plan): Move boundary leaves Precincts and comes here, for the fixes
        # Adjust boundary is not built for (a hairline gap under 1 m)
        self.vertex_act = entry("Move boundary (small fixes)", self.tool_vertex,
                                "QGIS's own tool: drag a single corner or line, e.g. to close a hairline gap. The "
                                "neighbouring precinct moves with it")
        self.vertex_act.setVisible(False)
        # the same actions as the right-click menu (U5), for the precinct clicked next or the barangay chosen above
        self.describe_act = entry("Describe territories", self.describe_brgy,
                                  "Write each precinct's territory description from the roads around it, for this "
                                  "barangay. Saved at once; Undo reverses it")
        self.checked_act = entry("Checked on the ground", self.tool_checked,
                                 "Click a precinct you have walked; its remarks record the date. Saved at once; Undo "
                                 "reverses it")
        # item #2: a final precinct is refused by commands, buttons, approvals, Undo and the AI (also on right-click)
        self.lock_act = entry("Lock as final", self.tool_lock,
                              "Click a finished precinct: commands, buttons and the AI then leave it as it is. Saved at "
                              "once; Undo reverses it")
        self.unlock_act = entry("Unlock...", self.tool_unlock,
                                "Click a final precinct to change it again; the reason you give is kept with the date")
        self.more_menu.addSeparator()
        self.history_act = entry("History", self.show_history,
                                 "The last changes made by the icons, typed commands, the right-click menu and the AI: "
                                 "when, which barangay, what was done, and by what")
        self.more_menu.addSeparator()
        # the AI companion (Hermes, PES office; plan 3.2, 6.1): every open comment to the AI, and its settings
        self.ai_send_all = entry("Send all open comments to the AI", self.send_all_to_ai,
                                 "The AI companion (Hermes, on the PES office computer) answers every open comment, "
                                 "one after another")
        self.ai_settings_btn = entry("AI companion settings...", self.ai_settings,
                                     "Which AI answers the comments, its time limit and model; test it")
        self.more_menu.addSeparator()
        self.names_act = self.more_menu.addAction("Show names under the icons")
        self.names_act.setToolTip("Words under every icon at the top of the panel, for anyone who prefers them")
        self.names_act.setCheckable(True)
        self.names_act.toggled.connect(self._show_names)
        return self.more_menu

    def _fold_groups(self, drawn):
        for grp in self.groups.values():
            grp.follow(drawn)

    def _update_review_count(self, *_):
        """Review AI proposals says how many wait, and stands out when any do (U6). Called on every refresh and when the
        pins change on disk (a proposal arrived through the AI companion or Hermes)."""
        n = waiting_proposals(self.ws.gpkg) if self.ws else 0
        if n is None:                              # the file is busy just now: keep what is shown, look again soon
            self._review_retries += 1
            if self._review_retries <= 5:
                self._review_count_timer.start()
            return
        self._review_retries = 0
        for lyr in QgsProject.instance().mapLayersByName(comments.TITLE):
            if lyr.id() not in self._pins_followed:
                self._pins_followed.add(lyr.id())
                lyr.dataChanged.connect(self._review_count_timer.start)
        text = f"Review AI proposals ({n})" if n else "Review AI proposals"
        if self.review_btn.text() == text and self._review_waiting == n:
            return
        self._review_waiting = n
        self.review_btn.setText(text)
        self.review_btn.setAccessibleDescription(f"{n} AI proposal{'s' if n != 1 else ''} waiting for you" if n
                                                 else "No AI proposals waiting")
        font = self.review_btn.font()
        font.setBold(bool(n))
        self.review_btn.setFont(font)
        self.review_btn.setStyleSheet(REVIEW_WAITING_STYLE if n else "")
        self.review_btn.updateGeometry()

    def _brgy_changed(self, *_):
        if hasattr(self, "only_one"):
            self._only_one_text()
        if not self.ws or self.brgy.currentData() is None:
            self.brgy_info.setText("")
            self._fill_completer("", [])
            self._blocks_update(None)
            self._fill_pick([])
            return
        f = self.ws.barangays.getFeature(self.brgy.currentData())
        prc = precincts.precincts_in_barangay(self.ws, f)
        nums = ", ".join(sorted(str(p["PRC_NO"] or "?") for p in prc)) or "none yet"
        self.brgy_info.setText(as_written(f"PSGC {f['BRGY_CODE'] or '-'}  |  precincts: {nums}"))
        self._fill_pick(prc)
        self._fill_completer(precincts._txt(f["BRGY"]), [precincts._txt(p["PRC_NO"]) for p in prc])
        self._blocks_update(f)

    def _current_brgy(self):
        if not self.ws or self.brgy.currentData() is None:
            QMessageBox.information(self, "COMELEC Cagayan QGIS", "Create or open a workspace first (step 1).")
            return None
        return self.ws.barangays.getFeature(self.brgy.currentData())

    # ------------------------------------------------------------------ street blocks (phase 2, #8)
    # Self-contained: the Barangay group's street-block lines and their handlers; blocks.py does the work, quick.run
    # saves it as one Undo step (plans make_blocks / stop_blocks).
    def _blocks_rows(self, box):
        """'Make street blocks for this barangay'; in a barangay built from blocks, the line '<barangay> uses street
        blocks' with Turn off (the mode is always visible, with how to leave it), and the one-time tip."""
        self.blocks_make_btn = _button("Make street blocks for this barangay", self.make_blocks,
                                       "Cut this barangay into street blocks along its roads and boundary; each "
                                       "precinct becomes its blocks joined together, so land then moves in whole "
                                       "blocks: no gaps, no overlaps. You see what changes first; Undo reverses it")
        self.blocks_state = _wrap("")
        self.blocks_state.setAccessibleName("Street blocks in this barangay")
        self.blocks_off_btn = _button("Turn off", self.stop_blocks,
                                      "Stop using street blocks in this barangay: its precincts keep the shapes they "
                                      "have now. You are asked first; Undo reverses it")
        self.blocks_off_btn.setAccessibleName("Stop using street blocks")
        self.blocks_line = QFrame()
        self.blocks_line.setObjectName("BlocksMode")
        self.blocks_line.setFrameShape(QFrame.Shape.StyledPanel)
        self.blocks_line.setStyleSheet("QFrame#BlocksMode { background: #eeeeee; border: 1px solid #8a8a8a; "
                                       "border-radius: 3px; } QFrame#BlocksMode QLabel { color: #222222; }")
        QVBoxLayout(self.blocks_line).addWidget(SpillRow(self.blocks_state, self.blocks_off_btn))
        self.blocks_tip = Tip("blocks")
        # in a Reflow row, as the other steps' buttons
        self.blocks_make_row = Reflow([(self.blocks_make_btn, True)])
        for w in (self.blocks_line, self.blocks_tip, self.blocks_make_row):
            box.addWidget(w)
        self.blocks_line.setVisible(False)
        self.blocks_tip.setVisible(False)

    def _blocks_update(self, f):
        """The street-block lines follow the barangay chosen above."""
        if not hasattr(self, "blocks_line"):
            return
        from . import blocks as street_blocks
        try:
            uses = f is not None and bool(self.ws) and street_blocks.uses_blocks(self.ws, f)
        except Exception:  # noqa: BLE001 - a line in the panel must never break it
            uses = False
        name = html.escape(precincts._txt(f["BRGY"])) if f is not None else ""
        self.blocks_state.setText(f"<b>{name} uses street blocks</b>: land moves in whole blocks.")
        full = eo_mode.is_full()                   # EO mode (1.4.0): street blocks are the office's
        self.blocks_line.setVisible(full and uses)
        self.blocks_tip.setVisible(full and uses and not tip_seen("blocks"))
        self.blocks_make_row.setVisible(full and f is not None and not uses)

    def _blocks_ask(self, plan, action, why=""):
        """Show what will happen and ask once; the button names the action. True when the EO goes ahead. `why`: a
        sentence before it (drag a boundary offers to make the blocks)."""
        box = QMessageBox(self)
        box.setWindowTitle("COMELEC Cagayan QGIS")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(f"{why}\n\n{_plain(plan.summary)}" if why else _plain(plan.summary))
        box.setInformativeText("Undo reverses it afterwards.")
        do = box.addButton(action, QMessageBox.ButtonRole.AcceptRole)
        box.setEscapeButton(box.addButton(QMessageBox.StandardButton.Cancel))
        box.setDefaultButton(do)
        plain_box(box)   # the plan names a barangay from the file
        exec_dialog(box)
        return box.clickedButton() is do

    def make_blocks(self, f=None, why=""):
        """Make street blocks for the barangay chosen above, or for `f` (a barangay or one of its precincts: drag a
        boundary's offer, with `why` before the question)."""
        f = f if f is not None else self._current_brgy()
        if f is None:
            return None
        with Busy():
            plan = quick.plan_for(self.ws, "make_blocks", brgy=f)
        if not plan.ok:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(plan.error))
            return None
        if not self._blocks_ask(plan, "Use street blocks", why):
            return None
        return self._run_plan(plan)

    def stop_blocks(self):
        f = self._current_brgy()
        if f is None:
            return None
        plan = quick.plan_for(self.ws, "stop_blocks", brgy=f)
        if not plan.ok:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(plan.error))
            return None
        if not self._blocks_ask(plan, "Stop using blocks"):
            return None
        return self._run_plan(plan)

    def _blocks_explain_vertex(self):
        """Move boundary in a barangay built from street blocks explains instead of starting (the shapes come from
        the blocks). True when it explained."""
        if not self.ws or self.brgy.currentData() is None:
            return False
        from . import blocks as street_blocks
        f = self.ws.barangays.getFeature(self.brgy.currentData())
        if not street_blocks.uses_blocks(self.ws, f):
            return False
        name = precincts._txt(f["BRGY"])
        QMessageBox.information(self, "COMELEC Cagayan QGIS", as_written(
            f"{name} uses street blocks: its precinct shapes come from the blocks, so move blocks instead. Give "
            "land: draw around the blocks to move, then click the precinct that receives them. Or drag the boundary "
            "(More, Drag a boundary). To move a boundary by hand, turn street blocks off first (Barangay group)."))
        return True

    # ------------------------------------------------------------------ drag a boundary (phase 2, #7)
    # Self-contained: the tool is tools/drag_tool.py (adapted from the New Zealand redistricting plugin); a release runs
    # one move_blocks plan through _run_plan (one Undo step, the lock check, the checks, the message with Undo).
    def tool_drag(self, source="button", brgy=None, note=""):
        """Drag a boundary: hover the line between two precincts, press, drag into the neighbour, release. The barangay
        chosen above (or `brgy`, a precinct of the boundary right-clicked) must use street blocks: if it does not, the
        EO is offered to make them first (Make street blocks' own question, one Undo step). `note`: the message shown
        (else how to use it). Returns the tool, or None when it did not start."""
        if not self._need_ws():
            return None
        from . import blocks as street_blocks
        f = brgy
        if f is None and self.brgy.currentData() is not None:
            f = self.ws.barangays.getFeature(self.brgy.currentData())
        if f is not None and not street_blocks.uses_blocks(self.ws, f) and not self._drag_offer(f):
            return None
        canvas = self.iface.mapCanvas()
        self.iface.setActiveLayer(self.ws.precincts)
        self._drag_tool = drag_tool.DragBoundaryTool(
            canvas, lambda: self.ws, source=source, apply=self._drag_apply, offer=self._drag_offer, say=self._drag_say,
            hint=self._drag_hint, status=self._drag_status, stop=self.stop_mode)
        self._set_tool(self._drag_tool, "drag")
        if not tip_seen("drag"):
            self.drag_tip.setVisible(True)
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(
            note or "Hover a boundary between two precincts until "
            "the cursor becomes a two-way arrow, press and drag into the neighbour, "
            "release. Right-click or Esc cancels."))
        return self._drag_tool

    def _boundary_entries(self, a, b):
        """The right-click entries on the boundary between two precincts of one barangay: Merge a and b, Drag this
        boundary. On a barangay line (two barangays) there are none: a precinct lies in one barangay, and the merge
        would only refuse."""
        try:
            fa, fb = finetune.find(self.ws, a), finetune.find(self.ws, b)
        except ValueError:
            return []
        if precincts.brgy_key(fa) != precincts.brgy_key(fb):
            return []
        return [(f"Merge {a} and {b}", lambda: self._menu_merge([a, b])),
                ("Drag this boundary", lambda: self._menu_drag(fa, fb))]

    def _menu_drag(self, fa, fb):
        """Right-click → Drag this boundary: refused at once when a side is final (how to unlock); else the tool, for
        this boundary's barangay."""
        nos = {precincts._txt(f["PRC_NO"]).upper() for f in (fa, fb)}
        hit = sorted(nos & locks.numbers(self.ws))
        if hit:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(locks.message(hit)))
            return None
        a, b = sorted(nos)
        return self.tool_drag(source="menu", brgy=fa, note=f"Press on the boundary between {a} and {b} and drag into "
                              "the neighbour: each street block you pass changes side. Release to apply; right-click "
                              "or Esc cancels.")

    def _drag_offer(self, f):
        """`f`'s barangay has no street blocks: Make street blocks' question, with why first. True when made."""
        name = precincts._txt(f["BRGY"])
        return self.make_blocks(f, why=f"Dragging a boundary moves whole street blocks, and {name} has none yet. "
                                       "Make them first?") is not None

    def _drag_apply(self, plan, source):
        r = self._run_plan(plan, source=source)
        if r is not None:
            self._tip_used(self.drag_tip)
        return r

    def _drag_say(self, text, level="info"):
        """The drag tools' words. A refusal (a final precinct) goes to the message bar, not a window: it comes during a
        mouse press, and a modal window there would swallow the release. Each replaces the one before: QGIS keeps a
        warning until it is closed, and twelve refused drops had piled up as "11 more" (PES, 18 Dec 2026)."""
        self._unsay()
        bar = self.iface.messageBar()
        if level == "warning":
            bar.pushWarning("COMELEC Cagayan QGIS", bar_text(text))
        else:
            bar.pushInfo("COMELEC Cagayan QGIS", bar_text(text))
        self._said = bar.currentItem()

    def _unsay(self):
        """The drag tools' last words leave the message bar (a new message replaces them; a new drag makes them old)."""
        old, self._said = getattr(self, "_said", None), None
        try:
            if old is not None and not sip.isdeleted(old):
                self.iface.messageBar().popWidget(old)
        except (RuntimeError, TypeError):     # closed by the EO meanwhile; or a test's stand-in bar
            pass

    def _drag_hint(self, text):
        """The label by the cursor: the live estimate, or what the cursor is over; else the map mode's words."""
        if getattr(self, "hint", None) is None:
            return
        mode = getattr(getattr(self, "_drag_tool", None), "_pm_mode", None)
        self.hint.set_hint(text or (mode[1] if mode else ""))

    def _drag_status(self, text):
        """One message bar line during a drag, updated as blocks change side; removed on release or cancel."""
        self.drag_line = text
        bar = self.iface.messageBar()
        item = getattr(self, "_drag_msg", None)
        alive = item is not None and not sip.isdeleted(item)
        if not text:
            if alive:
                try:
                    bar.popWidget(item)
                except (RuntimeError, TypeError):
                    pass
            self._drag_msg = None
            return
        if alive:
            item.setText(bar_text(text))
            return
        self._unsay()                                  # a new drag: the last refusal is old news
        self._drag_msg = QgsMessageBar.createMessage("COMELEC Cagayan QGIS", bar_text(text))
        bar.pushWidget(self._drag_msg, Qgis.MessageLevel.Info, 0)

    # ------------------------------------------------------------------ adjust boundary (1.5.0)
    # The tool is tools/adjust_tool.py; a release runs one quick "adjust" plan through _run_plan (one Undo step, the
    # lock check, the checks, the message with Undo). A big change is asked about first: Keep or Undo (decision 2).
    def tool_adjust(self, source="button", prc=None, note=""):
        """Adjust boundary: pick a precinct (`prc`, a number or a feature; else the one chosen in the Barangay list;
        else the EO clicks one), then drag its anchor and bend points. `note`: the message shown (else how to use it).
        Returns the tool, or None when it did not start."""
        if not self._need_ws():
            return None
        canvas = self.iface.mapCanvas()
        self.iface.setActiveLayer(self.ws.precincts)
        self._adjust_tool = adjust_tool.AdjustBoundaryTool(
            canvas, lambda: self.ws, source=source, apply=self._adjust_apply, confirm=self._adjust_confirm,
            say=self._drag_say, hint=self._adjust_hint, status=self._drag_status, stop=self.stop_mode,
            picked=self._adjust_picked)
        self._set_tool(self._adjust_tool, "adjust")
        if prc is None:
            prc = self.prc_pick.currentData()
        if prc is not None:
            self._adjust_tool.pick(prc)
        if not tip_seen("adjust"):
            self.adjust_tip.setVisible(True)
        ol = self._adjust_tool.ol
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(note or (
            f"Adjust boundary of {ol.no}: drag a blue point; click a side to add a bend point; right-click a bend "
            "point to remove it. Esc or Stop ends it." if ol is not None else
            "Adjust boundary: click a precinct, or choose it in the Barangay list. Its points appear: drag them.")))
        return self._adjust_tool

    def _adjusting(self):
        """The Adjust boundary tool is on."""
        tool = getattr(self, "_adjust_tool", None)
        return tool is not None and not sip.isdeleted(tool) and _same(self.iface.mapCanvas().mapTool(), tool)

    def _menu_adjust(self, f):
        """Right-click → Adjust its boundary: the tool, with this precinct picked."""
        return self.tool_adjust(source="menu", prc=f)

    def _adjust_picked(self, no):
        """The tool picked precinct `no` (None: none): the line under the icons and the Barangay list name it."""
        tool = getattr(self, "_adjust_tool", None)
        if tool is None or sip.isdeleted(tool):
            return
        tool._pm_mode = mode_text("adjust_of", prc=no) if no else mode_text("adjust")
        if _same(self.iface.mapCanvas().mapTool(), tool):
            self._update_mode()
        i = self.prc_pick.findData(no) if no else 0
        if i >= 0 and i != self.prc_pick.currentIndex():
            self.prc_pick.blockSignals(True)
            self.prc_pick.setCurrentIndex(i)
            self.prc_pick.blockSignals(False)

    def _adjust_apply(self, plan, source):
        r = self._run_plan(plan, source=source)
        if r is not None:
            self._tip_used(self.adjust_tip)
        return r

    def _adjust_confirm(self, plan):
        """A big change (a voting center or sitio changes precinct, or a precinct gains or loses more than a quarter of
        its land): Keep (True) or Undo (False), with the change on the map."""
        return self._confirm(plan) == "do"

    def _adjust_hint(self, text):
        """The label by the cursor: the land gained and given, or what the cursor is over; else the map mode's words."""
        if getattr(self, "hint", None) is None:
            return
        mode = getattr(getattr(self, "_adjust_tool", None), "_pm_mode", None)
        self.hint.set_hint(text or (mode[1] if mode else ""))

    def zoom_to(self, rect, crs):
        canvas = self.iface.mapCanvas()
        tr = QgsCoordinateTransform(crs, canvas.mapSettings().destinationCrs(), QgsProject.instance())
        r = tr.transformBoundingBox(rect)
        r.scale(1.1)
        canvas.setExtent(r)
        canvas.refresh()

    def _fill_pick(self, prc):
        """The precinct list: Whole barangay, then the barangay's precincts with their voters; the choice is kept while
        the precincts change (a split, a merge) and the chosen one is still there."""
        keep = self.prc_pick.currentData()
        self.prc_pick.blockSignals(True)
        self.prc_pick.clear()
        self.prc_pick.addItem("Whole barangay", None)
        final = locks.numbers(self.ws) if self.ws else set()
        for p in sorted(prc, key=lambda p: precincts._txt(p["PRC_NO"])):
            no = precincts._txt(p["PRC_NO"]) or "?"
            rv = precincts._txt(p["TOT_RV"])
            self.prc_pick.addItem(no + (" (final)" if no.upper() in final else "") + (f"  ·  {rv} voters" if rv else ""),
                                  no)               # the number, not the fid: Undo of a command restores new fids
        i = self.prc_pick.findData(keep) if keep is not None else 0
        self.prc_pick.setCurrentIndex(max(i, 0))
        self.prc_pick.setEnabled(bool(prc))
        self.prc_pick.blockSignals(False)

    def _selection_to_pick(self, *_):
        """A precinct selected on the map (one, of this barangay) shows in the list; the list's own selection gone, the
        list says Whole barangay again."""
        if not self.ws:
            return
        lyr = self.ws.precincts
        sel = [precincts._txt(f["PRC_NO"]) for f in lyr.getFeatures(lyr.selectedFeatureIds())] if \
            lyr.selectedFeatureCount() <= 50 else [None, None]
        i = self.prc_pick.findData(sel[0]) if len(sel) == 1 else -1
        if i < 0 and self.prc_pick.currentData() is not None and self.prc_pick.currentData() in sel:
            return                                  # still selected, with others: keep the choice
        self.prc_pick.blockSignals(True)
        self.prc_pick.setCurrentIndex(max(i, 0))
        self.prc_pick.blockSignals(False)

    def zoom_brgy(self):
        """Zoom to it: the whole barangay, or the precinct chosen under it (also selected, so a split cuts only it)."""
        f = self._current_brgy()
        if not f:
            return
        no = self.prc_pick.currentData()
        lyr = self.ws.precincts
        p = next((x for x in precincts.precincts_in_barangay(self.ws, f) if precincts._txt(x["PRC_NO"]) == no), None) \
            if no else None
        if p is not None and p.hasGeometry():
            self.zoom_to(p.geometry().boundingBox(), self.ws.crs)
            if self._adjusting():                   # adjust boundary (1.5.0): its points, not a yellow selection
                self.iface.mapCanvas().flashGeometries([p.geometry()], self.ws.crs)
                self._adjust_tool.pick(p)
                return
            lyr.selectByIds([p.id()])
            self._picked = p.id()
            self.iface.mapCanvas().flashGeometries([p.geometry()], self.ws.crs)
            no = precincts._txt(p["PRC_NO"])
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(
                f"{no} is selected (yellow): the split tool now "
                f"cuts only {no}. Whole barangay in the list clears it."))
            return
        if self._picked is not None and lyr.selectedFeatureIds() == [self._picked]:
            lyr.removeSelection()                   # the list's own selection only, never one the EO made
        self._picked = None
        self.zoom_to(f.geometry().boundingBox(), self.ws.crs)
        self.iface.mapCanvas().flashGeometries([f.geometry()], self.ws.crs)

    def start_brgy(self):
        f = self._current_brgy()
        if not f:
            return
        try:
            no = precincts.start_from_barangay(self.ws, f)
        except ValueError as exc:
            QMessageBox.information(self, "COMELEC Cagayan QGIS", as_written(str(exc)))
            return
        self.zoom_brgy()
        self.iface.setActiveLayer(self.ws.precincts)
        self._brgy_changed()
        self.iface.messageBar().pushInfo(
            "COMELEC Cagayan QGIS", bar_text(
                f"Precinct {no} covers all of {f['BRGY']}. Now: 2. Select it, 3. Split it along a street."))

    def _edit(self, role):
        """Make the workspace layer for `role` active and editable; None (with a message) when it cannot be."""
        self.refresh()
        if not self.ws:
            QMessageBox.information(self, "COMELEC Cagayan QGIS", "Create or open a workspace first (step 1).")
            return None
        lyr = self.ws.layers.get(role)
        try:
            ok = lyr is not None and lyr.isValid()
        except RuntimeError:  # the layer was removed from the project
            ok = False
        if not ok:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", "That workspace layer is missing from this project. "
                                "Open the workspace again (step 1).")
            return None
        self.iface.setActiveLayer(lyr)
        if not lyr.isEditable() and not (_can_save(self.ws.gpkg) and lyr.startEditing()):
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(
                f"'{lyr.name()}' cannot be edited. The workspace file may be "
                "read-only (for example still inside the ZIP) or open in another program."))
            return None
        return lyr

    def tool_select(self):
        if self._edit("precincts"):
            self.iface.actionSelect().trigger()

    def tool_split(self):
        lyr = self._edit("precincts")
        if not lyr:
            return
        if lyr.selectedFeatureCount() == 0:
            self.iface.messageBar().pushWarning(
                "COMELEC Cagayan QGIS", "Select the precinct to split first (button 2), so only that precinct is cut.")
            self.iface.actionSelect().trigger()
            return
        self.iface.actionSplitFeatures().trigger()
        self.iface.messageBar().pushInfo(
            "COMELEC Cagayan QGIS", "Click from just outside the precinct, across it, to just outside the other side; "
            "right-click to finish. The new part gets the next precinct number (from the POP when it is imported).")

    def tool_identify(self):
        lyr = self._edit("precincts")
        if not lyr:
            return
        from qgis.gui import QgsMapToolIdentifyFeature
        canvas = self.iface.mapCanvas()
        self._form_tool = QgsMapToolIdentifyFeature(canvas, lyr)
        self._form_tool.featureIdentified.connect(self._open_form)
        self._set_tool(self._form_tool, "form")
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", "Click a precinct to open its form (number, territory, "
                                         "voting center ...).")

    def _open_form(self, feature):
        lyr = self.ws.precincts if self.ws else None
        if lyr is None or not feature.isValid():
            return
        self._feature_form(lyr, lyr.getFeature(feature.id()))
        self.iface.mapCanvas().refresh()

    def _feature_form(self, lyr, f, source="button"):
        """QGIS's form of a feature (Edit attributes). Its voting center list is searched by any part of the name
        or barangay, not only the start; a precinct whose voting center then differs from the POP gets the strong
        warning (PES, 4 Dec 2026). In EO mode (1.5.0-beta2) what a precinct's or a sitio's form changes is one Undo
        step, saved at once when it closes; a final precinct is put back as it was. Full mode: as before (the yellow
        line)."""
        step = None
        if not eo_mode.is_full() and self._role(lyr) in ("precincts", "places"):
            try:
                with Busy():
                    step = quick.form_begin(self.ws, self._role(lyr), f)
                    f = lyr.getFeature(step["fid"])        # as it is now that the pending edits are saved
            except (ValueError, RuntimeError) as exc:
                QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(str(exc)))
                return
            except Exception:  # noqa: BLE001 - nothing was changed: say so plainly
                unexpected(self)
                return
        before = precincts._txt(f["VC_NAME"]) if lyr is self.ws.precincts else None
        QTimer.singleShot(0, _search_anywhere)
        self.iface.openFeatureForm(lyr, f, False, True)
        if step is not None:
            if quick.form_changed(self.ws, step):
                self._run_plan(quick.Plan("form", step=step), source=source)
            return
        if before is None:
            return
        g = lyr.getFeature(f.id())
        after = precincts._txt(g["VC_NAME"]) if g.isValid() else before
        if voting_centers.norm(after) == voting_centers.norm(before):
            return
        no = precincts._txt(g["PRC_NO"]).upper()
        pop = voting_centers.Catalog(self.ws).pop_vc(no)
        if pop and voting_centers.norm(pop) != voting_centers.norm(after):
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(
                quick.pop_warning(no, after, pop) + "\n\nTo set it "
                "back: Discard on the yellow line, or Undo."))

    # ------------------------------------------------------------------ fine-tune (by hand, or ask the AI)
    def _say(self, fn, *args):
        """Run a fine-tune action; its message (or error) goes to the user; the map and panel refresh."""
        try:
            msg = fn(*args)
        except (ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(str(exc)))
            return
        except Exception:  # noqa: BLE001 - plain message, never a Python error window (Part 3A, 5)
            unexpected(self)
            return
        if msg:
            self.iface.messageBar().pushSuccess("COMELEC Cagayan QGIS", bar_text(msg))
        self.iface.mapCanvas().refresh()
        self.refresh()

    def _pick_precinct(self, prompt, action, mode=None, icon=""):
        lyr = self._edit("precincts")
        if not lyr:
            return
        canvas = self.iface.mapCanvas()
        self._pick_tool = QgsMapToolIdentifyFeature(canvas, lyr)
        self._pick_tool.featureIdentified.connect(lambda f: self._say(action, lyr.getFeature(f.id())))
        self._set_tool(self._pick_tool, mode or ("Pick a precinct", prompt.rstrip(".")), icon=icon)
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(prompt))

    def _to_layer(self, geom, lyr):
        g = QgsGeometry(geom)
        g.transform(QgsCoordinateTransform(self.iface.mapCanvas().mapSettings().destinationCrs(), lyr.crs(),
                                           QgsProject.instance()))
        return g

    def tool_give_area(self):
        lyr = self._edit("precincts")
        if not lyr:
            return
        canvas = self.iface.mapCanvas()

        def drawn(poly):
            area = self._to_layer(poly, lyr)

            def give(f):
                if self._give(area, f) is not None:
                    canvas.setMapTool(self._area_tool)  # given once: the next clicks draw a new area, not give it again
            self._pick_precinct("Now click the precinct that RECEIVES this area.", give, "give_pick")
        self._area_tool = AreaTool(canvas, drawn)
        self._set_tool(self._area_tool, "give_draw")
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", "Click around the land to move (clicks snap to roads "
                                         "and boundaries); right-click to finish.")

    def _do(self, plan, area=None, source="button"):
        """A fine-tune button's action, done like a typed command: saved at once, one Undo step, then checked.
        Returns the result, or None when it could not be done (the message says why)."""
        if not plan.ok:
            raise ValueError(plan.error)
        return self._run_plan(plan, area=area, source=source)

    def _give(self, area, f):
        return self._do(quick.plan_for(self.ws, "give", to=f), area=area)

    def tool_change_number(self):
        self._pick_precinct("Click the precinct whose number you want to change.", self._ask_number, "number")

    def _ask_number(self, f, source="button"):
        prc = str(f["PRC_NO"])
        pop = pop_table.load(self.ws.gpkg)
        opts = finetune.pop_numbers(self.ws, f, pop)
        if not opts:
            raise ValueError("Import the POP first (step 3): numbers are chosen from the barangay's POP numbers")
        # a number merged away earlier is free again: say so, so the EO knows it brings no POP voters
        items = [f"{n}   (now: {h})" if h else
                 (f"{n}   (free: merged into {pop.merged[precincts.mother_number(n)]} earlier)"
                  if precincts.mother_number(n) in pop.merged else f"{n}   (now: not drawn)") for n, h in opts]
        item, ok = choose_item(self, "Change number", f"New number for {prc}:", items, "Change number")
        new = item.split()[0] if ok and item else ""
        if not new or new.upper() == prc.upper():
            return None
        self._do(quick.plan_for(self.ws, "renumber", src=f, dst=new), source=source)
        return None

    def merge_selected(self):
        lyr = self._edit("precincts")
        if not lyr:
            return
        feats = lyr.selectedFeatures()
        nos = sorted(str(f["PRC_NO"]) for f in feats)
        if len(nos) < 2:
            self.iface.messageBar().pushWarning("COMELEC Cagayan QGIS", "Select two or more precincts of one barangay "
                                                "first (button 2; hold Shift to add).")
            self.iface.actionSelect().trigger()
            return
        plan = quick.plan_for(self.ws, "merge", precincts=feats)
        if not plan.ok:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(plan.error))
            return
        # hard to reverse by hand, so it is shown first, asked once with a button named after the action (as a typed
        # merge); Undo (at the top of the panel) still puts everything back
        if self._confirm(plan) != "do":
            return
        self._run_plan(plan)

    def describe_brgy(self):
        f = self._current_brgy()
        if f is None or not self._edit("precincts"):
            return
        plan = quick.plan_for(self.ws, "describe", brgy=str(f["BRGY"]))
        if not plan.ok:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(plan.error))
            return
        self._run_plan(plan)

    def tool_checked(self):
        self._pick_precinct("Click the precinct you have checked on the ground.", self._checked, "checked")

    def _checked(self, f, source="button"):
        ans = ask_text(self, "Checked on the ground", f"{f['PRC_NO']}: note (optional)", "Mark checked",
                       tick="Also lock it as final")
        note, ok = ans[0], ans[1]
        lock = bool(ans[2]) if len(ans) > 2 else False   # unticked unless the EO ticks it
        if not ok:
            return None
        self._do(quick.plan_for(self.ws, "checked", precincts=[f], note=note.strip(), lock=lock), source=source)
        return None

    # ------------------------------------------------------------------ final (locked) precincts (plan #2)
    def tool_lock(self):
        """Lock as final, from a button or the More menu: click the precinct."""
        self._pick_precinct("Click the precinct to lock as final.", self.lock_precinct,
                            ("Lock as final", "Click the precinct to lock as final"))

    def tool_unlock(self):
        """Unlock, from a button or the More menu: click the final precinct; the reason is asked."""
        self._pick_precinct("Click the final precinct to unlock.", self.unlock_precinct,
                            ("Unlock", "Click the final precinct to unlock"))

    def lock_precinct(self, f, source="button"):
        """Lock as final: done at once, Undo in the message (Part 3A, 3)."""
        self._do(quick.plan_for(self.ws, "lock", precincts=[f]), source=source)
        return None

    def unlock_precinct(self, f, source="button"):
        """Unlock a final precinct: one short box asks why (kept in the lock log with the date; decision D2)."""
        no = str(f["PRC_NO"])
        if no.upper() not in locks.numbers(self.ws):
            raise ValueError(f"{no} is not final (not locked): nothing to unlock")
        ans = ask_text(self, f"Unlock {no}", f"{no} is final (locked). Why unlock it? The reason is kept in the lock "
                       "log with the date.", "Unlock", required=True)
        reason, ok = ans[0], ans[1]
        if not ok:
            return None
        self._do(quick.plan_for(self.ws, "unlock", precinct=f, reason=reason.strip()), source=source)
        return None

    def _watch_locks(self):
        """The final precincts: the map label's list follows the workspace file (locks.sync), and a hand edit of one
        with QGIS's own tools is warned about once (it cannot be blocked cleanly; 4 Check reports it too)."""
        try:
            final = set(filter(None, locks.sync(self.ws).split(",")))
        except Exception:  # noqa: BLE001 - the label helps; it must never break the panel
            QgsMessageLog.logMessage(log_text(traceback.format_exc()), LOG_TAG, Qgis.MessageLevel.Warning)
            final = set()
        if final != self._final:
            self._lock_warned &= final
            self._final = final
        lyr = self.ws.precincts
        if self._lock_layer is not lyr:
            self._unwatch_locks()
            lyr.geometryChanged.connect(self._locked_edit)
            lyr.attributeValueChanged.connect(self._locked_edit)
            self._lock_layer = lyr

    def _unwatch_locks(self):
        old, self._lock_layer = self._lock_layer, None
        if old is None or sip.isdeleted(old):
            return
        for sig in (old.geometryChanged, old.attributeValueChanged):
            try:
                sig.disconnect(self._locked_edit)
            except (TypeError, RuntimeError):
                pass

    def _locked_edit(self, fid, *_):
        """A final precinct was changed by hand (vertex tool, split, its form, a neighbour's shared vertex dragged):
        say so the first time, with how to take it back or to unlock it."""
        if not self._final or fid < 0 or self._lock_layer is None or sip.isdeleted(self._lock_layer):
            return
        saved = QgsFeature()
        if not self._lock_layer.dataProvider().getFeatures(QgsFeatureRequest(fid)).nextFeature(saved):
            return
        no = precincts._txt(saved["PRC_NO"]).upper()   # its number as saved: a renumber by hand counts too
        if no not in self._final or no in self._lock_warned:
            return
        self._lock_warned.add(no)
        self.iface.messageBar().pushWarning(
            "COMELEC Cagayan QGIS", bar_text(
                f"{no} is final (locked), and it is being changed by hand. If that was a slip, "
                f"Undo takes it back (before you save). To change it on purpose, right-click {no} → Unlock first. "
                "4 Check reports a final precinct that changed."))

    def tool_comment(self, text=""):
        """Comment for the AI: click the place. `text`: the comment window opens with it written in (the chat's
        Make this a comment, when the AI named no place the add-on can find)."""
        if not self._need_ws():
            return
        self._comment_text = text if isinstance(text, str) else ""
        canvas = self.iface.mapCanvas()
        self._comment_tool = QgsMapToolEmitPoint(canvas)
        self._comment_tool.canvasClicked.connect(self._comment_at)
        self._set_tool(self._comment_tool, "comment")
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text("Click the place your comment is about." +
                                         (" The AI's suggestion is written in for you." if self._comment_text else "")))

    def comment_with(self, text, about=""):
        """Make this a comment (the chat, Ask the AI): the comment window opens on the place the AI named (a precinct
        number, a barangay, a voting center: knowledge._place), with the change it suggested written in. The EO reads
        it, changes it if needed, and sends it as usual: a pin; the AI proposes; the EO approves. A place the add-on
        cannot find: the EO clicks it on the map first."""
        if not self._need_ws():
            return
        pt = None
        if str(about or "").strip():
            try:
                from . import knowledge
                p = knowledge._place(self.ws, str(about).strip())
                g = QgsGeometry(p.point())
                g.transform(QgsCoordinateTransform(p.crs, self.iface.mapCanvas().mapSettings().destinationCrs(),
                                                   QgsProject.instance()))
                pt = g.asPoint()
            except Exception:  # noqa: BLE001 - not found, or two of that name: the EO clicks the place
                pt = None
        if pt is None:
            self.tool_comment(text)
            return
        self._comment_at(pt, text=text)

    # Examples in the comment window, per kind of place clicked: (a command done at once, or "", a comment for the AI)
    EXAMPLES = {
        "shared_boundary": ("merge these two", "this boundary should follow Rizal Street"),
        "junction": ("", "this corner should be at the intersection"),
        "precinct": ("describe this", "split it along Street 5, or purok 3 belongs to this precinct"),
        "voting_center": ("", "the school is across the road, or the name is wrong"),
        "road": ("", "use this road as the boundary, or this is Rizal Street"),
        "barangay_boundary": ("", "the barangay line here follows the creek"),
        "place": ("", "this purok belongs to 0215A"),
        "barangay": ("", "start the precincts of this barangay from the POP"),
        "place_on_map": ("", "give the houses east of Mallo Street to 0216A"),
    }

    def _comment_at(self, point, _button=None, text=""):
        """Comment on what was clicked, in one window (U4): smart pick finds the element and highlights it while the
        window is open; a clear command can be done at once ("Merge now"), anything else is saved for the AI.
        `text` (or, for a click of the comment tool, the text tool_comment was given): written in the window for the EO
        to read and send."""
        kept = getattr(self, "_comment_text", "") if _button is not None else ""
        pre, self._comment_text = text or kept, ""
        if not self.ws:
            return
        canvas = self.iface.mapCanvas()
        g, tol = self._pick_at(point)
        try:
            el = comments.pick(self.ws, g, tol)
        except Exception:  # noqa: BLE001 - picking helps; it must never block a comment
            el = None
        hl = None
        if el and el["kind"] != "place_on_map":
            hl = QgsRubberBand(canvas, el["geom"].type())
            hl.setColor(QColor(0, 229, 255, 70))
            hl.setStrokeColor(QColor(0, 229, 255))
            hl.setWidth(4)
            hl.setToGeometry(el["geom"], self.ws.precincts)
        dlg = CommentDialog(self, self.ws, el, self.EXAMPLES.get(el["kind"] if el else "place_on_map",
                                                                 self.EXAMPLES["place_on_map"]))
        if pre:
            dlg.set_text(pre)
        try:
            choice = dlg.run()
        finally:
            if hl is not None:
                canvas.scene().removeItem(hl)
        text, plan, about = dlg.text().strip(), dlg.plan, dlg.about_text()
        dlg.deleteLater()
        if choice is None or not text:
            return
        if choice == "now" and plan is not None and plan.ok:
            try:
                cid = comments.add(self.ws, g, text, el)
                comments.show(self.ws)
            except (ValueError, RuntimeError) as exc:
                QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(str(exc)))
                return
            # typed in the comment window: the comment was made for this change, so Undo removes its pin too
            self._run_plan(plan, comment_id=cid, source="command", new_comment=True)
            return
        self._send_comment(g, text, el, about)

    def _pick_at(self, point):
        """A map click (map CRS) in the precincts layer's CRS, and 8 pixels in that layer's units (the pick
        tolerance): the map can be shown in another CRS (metres) than the layer (degrees)."""
        canvas = self.iface.mapCanvas()
        g = self._to_layer(QgsGeometry.fromPointXY(point), self.ws.precincts)
        edge = self._to_layer(QgsGeometry.fromPointXY(QgsPointXY(point.x() + canvas.mapUnitsPerPixel() * 8,
                                                                 point.y())), self.ws.precincts)
        return g, g.distance(edge)

    # ------------------------------------------------------------------ right-click: act where you look (U5)
    MENU_MAX = 10  # entries in a right-click menu at most (plan U5: 8), besides its title; + Change voting center...
    #              (PES, 4 Dec 2026); + Adjust its boundary (the Adjust boundary plan, approved 18 Dec 2026)

    def _context_menu(self, menu, event):
        """Right-click on the map (U5): the actions for what is under the cursor, found by the same smart pick as
        comments. Each one goes the way of its panel button: it saves itself and one Undo reverses it; a merge or a
        new number shows what will happen and asks once. 'Comment for the AI on this...' is always last."""
        if not self.ws:
            return
        pt = event.mapPoint()
        menu.addSeparator()
        full = eo_mode.is_full()
        try:
            if full:
                title, entries = self._menu_entries(pt)
            else:                    # EO mode (1.4.0): no AI pins, and only the EO's own actions
                g, tol = self._pick_at(pt)
                title, entries = self._element_entries(g, tol)
                entries = _eo_menu(entries)
        except Exception:  # noqa: BLE001 - the actions help; they must never break QGIS's own right-click menu
            QgsMessageLog.logMessage(log_text(traceback.format_exc()), LOG_TAG, Qgis.MessageLevel.Warning)
            title, entries = None, []
        if title and (full or entries):
            menu.addAction(title).setEnabled(False)   # what the actions below are about
        _fill_menu(menu, entries, self)
        if not full:
            return
        act = menu.addAction("Comment for the AI on this...")
        act.triggered.connect(lambda _c=False, p=pt: _guarded(lambda: self._comment_at(p), self))

    def _menu_entries(self, point):
        """(title, entries) for the right-click menu at `point` (map CRS); see _fill_menu for the entries. An AI
        comment pin under the cursor comes first; the precinct or boundary under it then moves into a submenu.
        At most MENU_MAX entries, the most used first."""
        g, tol = self._pick_at(point)
        title, entries = self._element_entries(g, tol)
        pin = comments.pin_at(self.ws, g, tol)
        if pin is None:
            return title, entries
        out = self._pin_entries(pin)
        if entries:
            out.append((title, entries))
        return f"AI comment: {comments.STATUS_WORDS.get(pin['status'], pin['status'].upper())}", out

    def _element_entries(self, g, tol):
        """The actions for the element at `g` (precincts layer CRS): a voting center, the boundary between two
        precincts, or the precinct the spot is in (also on a road, a sitio or a barangay line inside it)."""
        el = comments.pick(self.ws, g, tol)
        if el["kind"] == "voting_center":
            vc = min(((f.geometry().distance(g), f.id(), f) for f in self.ws.voting_centers.getFeatures(
                g.buffer(max(tol, 1e-9), 4).boundingBox())), default=None, key=lambda x: x[:2])
            if vc is not None:
                return el["label"], [("Edit attributes", lambda f=vc[2]: self._menu_form("voting_centers", f))]
        if el["kind"] == "shared_boundary":
            a, b = el["targets"]
            return el["label"], self._boundary_entries(a, b)
        f = next((p for p in self.ws.precincts.getFeatures(g.boundingBox()) if p.geometry().contains(g)), None)
        if f is None:
            return None, []
        return (f"Precinct {comments._txt(f['PRC_NO'])} ({comments._txt(f['BRGY'])})", self._precinct_entries(f))

    def _precinct_entries(self, f):
        """A precinct's actions, as its panel buttons do them (the plan's order). A final (locked) precinct's changes
        are greyed out, "(final: unlock first)", and Unlock... takes the place of Lock as final; a final neighbour is
        greyed out in the Merge and Give land lists."""
        near = finetune.neighbours(self.ws, f)   # same barangay, longest shared boundary first
        final = locks.numbers(self.ws)
        if precincts._txt(f["PRC_NO"]).upper() in final:
            off = " (final: unlock first)"
            return [("Change number..." + off, None), ("Merge with a neighbour" + off, None),
                    ("Give land to a neighbour" + off, None), ("Adjust its boundary" + off, None),
                    ("Describe its territory" + off, None),
                    ("Change voting center..." + off, None),
                    ("Checked on the ground..." + off, None),
                    ("Unlock...", lambda: self._say(lambda g: self.unlock_precinct(g, "menu"), f)),
                    ("Edit attributes", lambda: self._menu_form("precincts", f))]
        return [("Change number...", lambda: self._say(lambda g: self._ask_number(g, "menu"), f)),
                ("Merge with a neighbour", [(f"{n}  (shares {m:,} m) (final)", None) if n in final else
                                            (f"{n}  (shares {m:,} m)", lambda n=n: self._menu_merge([f, n]))
                                            for n, m in near]),
                ("Give land to a neighbour", [(f"{n} (final)", None) if n in final else
                                              (n, lambda n=n: self._menu_give(n)) for n, _m in near]),
                ("Adjust its boundary", lambda: self._menu_adjust(f)),
                ("Describe its territory", lambda: self._menu_describe(f)),
                ("Change voting center...", lambda: self.change_voting_center(f)),
                ("Checked on the ground...", lambda: self._say(lambda g: self._checked(g, "menu"), f)),
                ("Lock as final", lambda: self._say(lambda g: self.lock_precinct(g, "menu"), f)),
                ("Edit attributes", lambda: self._menu_form("precincts", f))]

    def _pin_entries(self, pin):
        zoom = ("Zoom to", lambda: self._zoom_pin(pin))
        thread = ("Show comment and replies", lambda: self._show_comment(pin))   # the reply thread (#5)
        if pin["status"] == "proposed":
            return [("Approve...", lambda: self._menu_approve(pin)), ("Reject...", lambda: self._menu_reject(pin)),
                    thread, ("Open in Review AI proposals", lambda: self.review_proposals(select=pin["id"])), zoom]
        return [thread, zoom]

    def _menu_merge(self, prcs):
        """Merge from the right-click menu, like Merge selected: shown first and asked once (Part 3A, 3)."""
        plan = quick.plan_for(self.ws, "merge", precincts=prcs)
        if not plan.ok:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(plan.error))
            return
        if self._confirm(plan) == "do":
            self._run_plan(plan, source="menu")

    def _menu_give(self, no):
        """'Give land to 0214A': draw around the land it receives; done as soon as the drawing is finished."""
        plan = quick.plan_for(self.ws, "give", to=no)
        if not plan.ok:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(plan.error))
            return
        self._give_to(plan, source="menu")

    def _menu_describe(self, f):
        plan = quick.plan_for(self.ws, "describe", numbers=[f])
        if not plan.ok:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(plan.error))
            return
        self._run_plan(plan, source="menu")

    def _menu_form(self, role, f):
        """The feature's form (number, territory, voting center ...), editable like the Edit attributes button."""
        lyr = self._edit(role)
        if lyr is not None:
            self._feature_form(lyr, lyr.getFeature(f.id()), source="menu")
            self.iface.mapCanvas().refresh()

    def change_voting_center(self, f, source="menu"):
        """Right-click a precinct › Change voting center...: search every voting center of the EO's area and choose
        one (PES, 4 Dec 2026). Saved at once, one Undo, in History. One the POP does not give this precinct is asked
        once more, with the strong warning that the map and the POP will disagree."""
        if not self._need_ws():
            return None
        cat = voting_centers.Catalog(self.ws)
        no = precincts._txt(f["PRC_NO"]).upper()
        dlg = VoteCenterDialog(self, no, cat.choices(precincts.brgy_key(f)), precincts._txt(f["VC_NAME"]),
                               cat.pop_vc(no))
        self.vc_dialog = dlg                    # the tests read it
        try:
            if not exec_dialog(dlg) or not dlg.chosen():
                return None
            name = dlg.chosen()
        finally:
            self.vc_dialog = None
        plan = quick.plan_for(self.ws, "vc", precinct=f, vc=name)
        if not plan.ok:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(plan.error))
            return None
        if not self._pop_ok(plan):
            return None
        return self._run_plan(plan, source=source)

    def _pop_ok(self, plan):
        """A voting center the POP does not give the precinct: the strong warning, asked once (Cancel is the
        default). True to go on."""
        if plan.action != "vc" or not plan.args.get("pop_differs"):
            return True
        a = plan.args
        box = QMessageBox(self)
        box.setWindowTitle("COMELEC Cagayan QGIS")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(f"<b>The map and the POP will disagree.</b>")
        box.setInformativeText(as_written(quick.pop_warning(a["numbers"][0], a["vc"], a["pop_vc"])))
        go = box.addButton(f"{a['numbers'][0]} votes at {voting_centers.short(a['vc'])} anyway",
                           QMessageBox.ButtonRole.AcceptRole)
        keep = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep)
        box.setEscapeButton(keep)
        self.pop_warning_box = box               # the tests read it
        try:
            exec_dialog(box)
        finally:
            self.pop_warning_box = None
        return box.clickedButton() is go

    def _proposal_pop_ok(self, command):
        """Approve of an AI proposal "0213A votes at ..." that the POP does not say: the same strong warning first.
        True to go on."""
        plan = quick.parse(self.ws, command) if comments._txt(command) else None
        return plan is None or self._pop_ok(plan)

    def _menu_approve(self, pin):
        """Approve an AI proposal from its pin: what the AI proposes is shown first, and asked once."""
        box = QMessageBox(self)
        box.setWindowTitle("COMELEC Cagayan QGIS")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(f"The AI proposes: {_plain(pin['plan']) or '-'}")
        box.setInformativeText(("Approve carries it out at once; Undo reverses it." if pin["command"] else
                                "Approve sends it back to the AI, which applies it.")
                               + f"\n\nYour comment: {comments._txt(pin['text']) or '-'}")
        do = box.addButton("Approve", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(do)
        plain_box(box)   # the AI's plan and the EO's comment (which may hold the AI's words) show as written
        exec_dialog(box)
        if box.clickedButton() is not do:
            return
        if pin["command"] and not self._proposal_pop_ok(pin["command"]):
            return
        try:
            with Busy():
                res = quick.approve(self.ws, pin["id"])   # History: "Approved AI proposal"
        except (ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(str(exc)))
            return
        if res.get("out_of_date"):   # plan #3: nothing was done; the comment is open again for a new plan
            self._out_of_date(pin, res)
        else:
            self.iface.messageBar().pushSuccess("COMELEC Cagayan QGIS", bar_text(res["message"]))
        self.iface.mapCanvas().refresh()
        self.refresh()

    def _out_of_date(self, r, res):
        """Approve refused (plan #3): the proposal was made before a precinct it changes was changed. Nothing was
        done and the comment is open again; the warning offers to send it straight back to the AI companion."""
        self._ai_message(res["message"], Qgis.MessageLevel.Warning,
                         [("Send to the AI", f"Send the comment about {_about(r)} to the AI again",
                           lambda: self._to_ai([(r["id"], _about(r))]))])

    def _menu_reject(self, pin):
        """Reject an AI proposal from its pin, as Review's Reject...: an optional reason the AI reads."""
        reason, ok = ask_reason(self, REJECT_TITLE, reject_question(pin), "Reject")
        if not ok:
            return
        comments.reject(self.ws, pin["id"], reason)
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text("Proposal rejected: nothing was changed."
                                         + (" The AI reads your reason." if reason else "")))
        self.iface.mapCanvas().refresh()
        self.refresh()

    def _show_comment(self, pin):
        """A pin's comment and every reply, oldest first (#5): the same thread as in Review."""
        exec_dialog(ThreadWindow(self, pin))

    def _zoom_pin(self, pin):
        if pin["lon"] is not None:
            p = QgsGeometry.fromPointXY(QgsPointXY(pin["lon"], pin["lat"]))
            self.zoom_to(p.buffer(0.002, 4).boundingBox(), self.ws.crs)

    def review_proposals(self, select=None):
        """The AI's plans that wait for the EO (#5): Approve, Approve with changes... (their own command runs
        instead), Reject... (an optional reason the AI reads), Not an issue (closed, no change), Zoom to, Close. Under
        the list: the comment, the plan and every reply, oldest first. After the last proposal the window closes
        itself; one message then says what was done, with Undo (U7)."""
        if not self._need_ws():
            return
        rows = comments.proposals(self.ws)
        if not rows:
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", "No AI proposals are waiting for you.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("AI proposals waiting for you")
        lay = QVBoxLayout(dlg)
        lst, info = QListWidget(), QTextBrowser()
        lst.setAccessibleName("AI proposals")
        info.setAccessibleName("The proposal and its replies")
        for r in rows:
            lst.addItem(f"{r['prc'] or r['brgy'] or '-'}: {(r['text'] or '')[:70]}")
        did, ran = [], []   # what was answered here (for the message when the window closes); the changes made
        done_line = QLabel()
        done_line.setWordWrap(True)
        done_line.setTextFormat(Qt.TextFormat.PlainText)
        done_line.setAccessibleName("What was done")
        done_line.hide()

        def show_row(i):
            if 0 <= i < len(rows):
                r = rows[i]
                when = ("<p><i>Approve carries it out at once (Undo reverses it).</i></p>"
                        if r.get("command") else "<p><i>Approve sends it back to the AI, which applies it.</i></p>")
                drawn = self._show_proposal(r)     # the proposed area or point, on the map while selected
                seen = {"area": "<p><i>The orange area on the map is the land the AI proposes to move.</i></p>",
                        "point": "<p><i>The orange dot on the map is the new place the AI proposes for the voting "
                                 "center.</i></p>",
                        "command": f"<p><i>{html.escape(self.proposal_note)}</i></p>"}.get(drawn, "")
                fixed = bool(r.get("area_wkt") or r.get("point_wkt"))   # drawn by the AI: no command to edit
                if fixed:
                    when += ("<p><i>A drawn area or place cannot be changed here: Approve it as it is, or Reject... "
                             "and say what the AI should draw instead.</i></p>")
                changes.setEnabled(not fixed)
                info.setHtml(f"<p><b>Your comment</b> ({html.escape(str(r['created'] or ''))}): "
                             f"{html.escape(r['text'] or '')}</p>"
                             f"<p><b>About</b>: {html.escape(r['label'] or '-')}</p>"
                             f"<p><b>The AI proposes</b>: {html.escape(_plain(r['plan']) or '-')}</p>" + seen + when
                             + thread_html(comments.thread(self.ws, r["id"])))
            else:
                self._clear_proposal()

        def decide(answer):
            i = lst.currentRow()
            if i < 0 or i >= len(rows):
                return
            r = rows[i]
            done = self._review_answer(dlg, r, answer)   # None: nothing was done (Cancel, or the EO was told why)
            if done is None:
                return
            text, res = done
            did.append(text)
            if res is not None and res.get("undo_id") is not None:
                ran.append(res)
            done_line.setText(f"Last answer: {text}")
            done_line.show()
            # The answered row goes, and the next one is shown. Signals are held while it goes: Qt reports the new
            # current row by its number before the removal, which no longer matches `rows`.
            lst.blockSignals(True)
            lst.takeItem(i)
            rows.pop(i)
            lst.setCurrentRow(min(i, len(rows) - 1))
            lst.blockSignals(False)
            if not rows:
                dlg.accept()
                return
            show_row(lst.currentRow())

        def zoom():
            i = lst.currentRow()
            if i >= 0 and rows[i]["lon"] is not None:
                p = QgsGeometry.fromPointXY(QgsPointXY(rows[i]["lon"], rows[i]["lat"]))
                self.zoom_to(p.buffer(0.002, 4).boundingBox(), self.ws.crs)
        btns = QHBoxLayout()
        changes = _button("Approve with changes...", lambda: decide("changes"))
        for b in (_button("Approve", lambda: decide("approve")), changes,
                  _button("Reject...", lambda: decide("reject")), _button("Not an issue", lambda: decide("issue")),
                  _button("Zoom to", zoom), _button("Close", dlg.reject)):
            btns.addWidget(b)
        lst.currentRowChanged.connect(show_row)
        lay.addWidget(lst, 1)
        lay.addWidget(info, 2)
        lay.addWidget(done_line)
        lay.addLayout(btns)
        dlg.resize(680, 600)   # fits a 1366x768 laptop
        lst.setCurrentRow(next((i for i, r in enumerate(rows) if r["id"] == select), 0))   # a pin's right-click
        try:
            exec_dialog(dlg)
        finally:
            self._clear_proposal()
        self.iface.mapCanvas().refresh()
        self.refresh()
        if did:
            self._review_message(did, ran)

    def _review_answer(self, dlg, r, answer):
        """One answer in Review: 'approve', 'changes' (Approve with changes), 'reject' or 'issue' (Not an issue).
        Returns (what was done, in words; the change's result when one was made, else None), or None when nothing
        was done (Cancel, or it could not be done: the EO was told why)."""
        if answer == "approve":
            if not self._proposal_pop_ok(r.get("command")):
                return None
            try:
                with Busy():
                    res = quick.approve(self.ws, r["id"])
            except (ValueError, RuntimeError) as exc:
                QMessageBox.warning(dlg, "COMELEC Cagayan QGIS", as_written(str(exc)))
                return None
            except Exception:  # noqa: BLE001 - quick.run has put the barangay back
                unexpected(dlg)
                return None
            if not res.get("ran"):
                if res.get("out_of_date"):
                    self._out_of_date(r, res)
                return res["message"], None
            self.iface.mapCanvas().refresh()
            self.refresh()
            return f"Approved: {res['message']}", res
        if answer == "changes":
            return self._approve_with_changes(dlg, r)
        if answer == "reject":
            reason, ok = ask_reason(dlg, REJECT_TITLE, reject_question(r), "Reject")
            if not ok:
                return None
            comments.reject(self.ws, r["id"], reason)
            return (f"Rejected the proposal for {_about(r)}" + (f" ({reason})" if reason else "")
                    + "; nothing changed on the map.", None)
        box = QMessageBox(dlg)   # Not an issue: closed for good (no Undo), so asked once (Part 3A, 3)
        box.setWindowTitle("COMELEC Cagayan QGIS")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(f"Close the proposal for {_about(r)} as not an issue?")
        box.setInformativeText("Nothing changes on the map, and the AI does not apply it. The pin becomes a small grey "
                               "square.")
        plain_box(box)   # it names the proposal's precinct or barangay
        do = box.addButton("Not an issue", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(do)
        exec_dialog(box)
        if box.clickedButton() is not do:
            return None
        comments.not_an_issue(self.ws, r["id"])
        return f"The proposal for {_about(r)} is closed as not an issue; nothing changed on the map.", None

    def _approve_with_changes(self, dlg, r):
        """Approve with changes: the EO edits the AI's command (live line, preview), and that command runs instead:
        one Undo step, History "Approved AI proposal"; the comment is done and its thread says "Approved with
        changes: <command> (the AI proposed: <its command>)". Undo puts the proposal back, waiting again."""
        if r.get("area_wkt") or r.get("point_wkt"):
            return None
        home = comments._txt(r.get("brgy"))
        numbers = sorted({comments._txt(f["PRC_NO"]) for f in self.ws.precincts.getFeatures()
                          if home and comments._txt(f["BRGY"]) == home} - {""})
        words = [verb for verb, _ex, _w in COMMANDS if verb not in ("give to", "undo")] + numbers
        plan = ChangesDialog(dlg, self.ws, r, words).run()
        if plan is None or not self._pop_ok(plan):
            return None
        same = plan.command == comments._txt(r.get("command"))   # the AI's own command, unchanged
        rid = None if same else comments.with_changes(self.ws, r["id"], plan.command, r.get("command"))
        try:
            with Busy():
                res = quick.run(self.ws, plan, comment_id=r["id"], source="approved")
        except (ValueError, RuntimeError) as exc:
            comments.drop_reply(self.ws, rid)
            QMessageBox.warning(dlg, "COMELEC Cagayan QGIS", as_written(str(exc)))
            return None
        except Exception:  # noqa: BLE001 - quick.run has put the barangay back
            comments.drop_reply(self.ws, rid)
            unexpected(dlg)
            return None
        self.iface.mapCanvas().refresh()
        self.refresh()
        return (f"Approved: {res['message']}" if same else
                f"Approved with your changes ({plan.command}): {res['message']}"), res

    def _review_message(self, did, ran):
        """The one message after Review: what was answered there, with Undo for the newest change (U7)."""
        text = " ".join(did)
        if len(ran) > 1:
            text += " Undo takes back the newest change first."
        if ran:
            self._push_done({**ran[-1], "message": text})
        else:
            self.iface.messageBar().pushSuccess("COMELEC Cagayan QGIS", bar_text(text))

    def _show_proposal(self, r):
        """Draw a proposal's area (`area_wkt`, land to move) or point (`point_wkt`, a voting center's new place) on the
        map, in the workspace's CRS, while it is selected in Review (plan 6.6); a proposed command, its result (plan
        item 6, _show_command). Returns 'area', 'point', 'command' or ''."""
        self._clear_proposal()
        for key, kind in (("area_wkt", "area"), ("point_wkt", "point")):
            wkt = str(r.get(key) or "").strip()
            g = QgsGeometry.fromWkt(wkt) if wkt else None
            if g is None or g.isNull() or g.isEmpty():
                continue
            band = QgsRubberBand(self.iface.mapCanvas(), g.type())
            band.setStrokeColor(QColor(230, 81, 0))
            band.setWidth(3)
            if kind == "area":
                band.setFillColor(QColor(255, 176, 0, 90))
            else:
                band.setColor(QColor(230, 81, 0))
                try:
                    band.setIcon(QgsRubberBand.IconType.ICON_CIRCLE)
                    band.setIconSize(16)
                except (AttributeError, TypeError):
                    pass
            band.setToGeometry(g, self.ws.precincts)
            self.proposal_band, self.proposal_shown = band, kind
            return kind
        return self._show_command(r)

    def _show_command(self, r):
        """A proposal with a command (merge, delete, renumber): its result drawn as the confirmation window draws it
        (item 6), and said in words (`proposal_note`). Returns 'command', or '' when there is nothing to draw (no
        command, or one that no longer fits the map)."""
        cmd = str(r.get("command") or "").strip()
        if not cmd or not self.ws:
            return ""
        try:
            plan = quick.parse(self.ws, cmd)
            view = self.proposal_view = preview.Preview(self.iface.mapCanvas(), self.ws.precincts)
            if plan is None or not view.show(plan):
                return ""
        except Exception:  # noqa: BLE001 - the drawing helps; Review works without it
            QgsMessageLog.logMessage(log_text(traceback.format_exc()), LOG_TAG, Qgis.MessageLevel.Warning)
            return ""
        self.proposal_shown, self.proposal_note = "command", preview.legend(plan)
        return "command"

    def _clear_proposal(self):
        band = self.proposal_band
        if band is not None and not sip.isdeleted(band):
            self.iface.mapCanvas().scene().removeItem(band)
        if self.proposal_view is not None:
            self.proposal_view.clear()
        self.proposal_band, self.proposal_shown = None, ""
        self.proposal_view, self.proposal_note = None, ""

    # ------------------------------------------------------------------ the AI companion (Hermes, PES office)
    def _ai_mode(self):
        """'off': comments are only saved, as before the AI companion (set to None, or no Hermes on this computer
        and the EO pressed OK once); 'ask': no Hermes here and not asked yet; 'on': Hermes is on this computer."""
        if ai_job.get("agent") != "hermes":
            return "off"
        if ai_job.present(ai_job.find_program()):
            return "on"
        return "off" if ai_job.get("dont_ask") else "ask"

    def _ask_not_here(self, text=ai_job.MSG_ABSENT):
        """The one-time message of an EO laptop (plan 6.3): OK is remembered (not asked again); the PES office
        computer opens the Guide at Install the AI companion."""
        box = QMessageBox(self)
        box.setWindowTitle("COMELEC Cagayan QGIS")
        box.setIcon(QMessageBox.Icon.Information)
        box.setText(text)
        box.setInformativeText("On an EO's computer, press OK: this message does not come again.")
        ok = box.addButton("OK", QMessageBox.ButtonRole.AcceptRole)
        pes = box.addButton(ai_job.PES_BUTTON, QMessageBox.ButtonRole.ActionRole)
        box.setDefaultButton(ok)
        box.setEscapeButton(ok)
        exec_dialog(box)
        if box.clickedButton() is pes:
            self.show_guide("install-ai-companion")
        else:
            ai_job.put("dont_ask", True)

    def _send_comment(self, g, text, el, about):
        """Send to the AI: the comment is always saved first (red pin). With the AI companion on this computer it goes
        to Hermes at once; otherwise it waits for the PES office, exactly as before (plan 6.3)."""
        mode = self._ai_mode()
        if mode != "on":
            saved = []
            self._say(lambda: (saved.append(comments.add(self.ws, g, text, el)), comments.show(self.ws)) and
                      f"Comment saved about {about} (red pin). The AI acts on it; a change that needs your approval "
                      "comes back under Review AI proposals.")
            if mode == "ask" and saved:
                self._ask_not_here()
            return
        try:
            cid = comments.add(self.ws, g, text, el)
            comments.show(self.ws)
            self.iface.mapCanvas().refresh()
            self.refresh()
            self._to_ai([(cid, about)])
        except (ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(str(exc)))
        except Exception:  # noqa: BLE001 - plain message, never a Python error window (Part 3A, 5)
            unexpected(self)

    def _to_ai(self, items):
        """Hand saved comments [(id, about)] to the AI companion after the three checks (plan 6.2) and the unsaved
        drawing check; a refusal says why, and the comments stay open (red pins). True when they were queued."""
        with Busy():
            r = ai_job.find_companion()
        kept = (" Your comment is saved (red pin) and stays open." if len(items) == 1 else
                f" The {len(items)} comments stay open.")
        if not r.ok:
            self._ai_message(r.message + kept, Qgis.MessageLevel.Warning,
                             [("Guide", "Open the Guide: The AI companion", lambda: self.show_guide("ai-companion"))]
                             if "mcp" not in r.problems else [])
            return False
        if self.ws.precincts.isModified():
            self.iface.messageBar().pushWarning("COMELEC Cagayan QGIS", bar_text(ai_job.MSG_UNSAVED + kept))
            return False
        for cid, about in items:
            self.ai.send(self.ws, cid, about)
        return True

    def _open_comment_rows(self):
        if not self.ws or not ai_job.has_comments(self.ws.gpkg):
            return []
        return [r for r in comments.all_comments(self.ws) if r["status"] in ("open", "approved")]

    def send_all_to_ai(self):
        """Send all open comments to the AI (plan 3.2): Hermes answers them one after another."""
        if not self._need_ws():
            return
        rows = [r for r in self._open_comment_rows() if self.ai.find(self.ws.gpkg, r["id"]) is None]
        if not rows:
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", "No open comments to send: every comment has "
                                             "its answer, or is with the AI already.")
            return
        mode = self._ai_mode()
        if mode == "off":
            why = ("The AI companion is set to None (More, then AI companion settings)"
                   if ai_job.get("agent") != "hermes" else "The AI companion (Hermes) is not on this computer")
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(
                f"{why}: the {len(rows)} open comment(s) wait "
                "for the PES office."))
            return
        if mode == "ask":
            self._ask_not_here(ai_job.MSG_ABSENT_ALL)
            return
        label = lambda r: r["label"] or (f"precinct {r['prc']}" if r["prc"] else f"comment {r['id']}")  # noqa: E731
        if self._to_ai([(r["id"], label(r)) for r in rows]) and len(rows) > 1:
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(
                f"{len(rows)} comments went to the AI: it "
                "answers them one after another."))

    def ai_settings(self):
        exec_dialog(AiCompanionDialog(self))

    def _ai_message(self, text, level, buttons=(), seconds=None):
        """A message with buttons [(label, accessible name, action)]; seconds 0 keeps it until it is removed. The
        text shows as written (QGIS's bar reads HTML; these carry the AI's words and the comment's precinct)."""
        item = QgsMessageBar.createMessage("COMELEC Cagayan QGIS", bar_text(text))
        for label, name, fn in buttons:
            b = QPushButton(label)
            b.setAccessibleName(name)
            b.clicked.connect(lambda _c=False, fn=fn: _guarded(fn, self))
            item.layout().addWidget(b)
        self.iface.messageBar().pushWidget(item, level, self.MESSAGE_SECONDS if seconds is None else seconds)
        return item

    def _ai_waiting(self):
        n = self.ai.waiting()
        return f" ({n} comment{'s' if n != 1 else ''} waiting)" if n else ""

    def _ai_started(self, job):
        """Hermes started on a comment: the pin says AI WORKING; this message stays, with Cancel, until it answers."""
        item = self._ai_message(f"The AI is working on your comment about {job.label or f'comment {job.cid}'}…"
                                + self._ai_waiting(), Qgis.MessageLevel.Info,
                                [("Cancel", "Cancel the AI", lambda j=job: self.ai.cancel(j))], seconds=0)
        self._ai_items[job] = (item, f"The AI is working on your comment about {job.label or f'comment {job.cid}'}…")
        self.iface.mapCanvas().refresh()

    def _ai_changed(self):
        for item, text in self._ai_items.values():
            if not sip.isdeleted(item):
                item.setText(bar_text(text + self._ai_waiting()))

    def _ai_clear(self, job):
        item = self._ai_items.pop(job, (None, ""))[0]
        if item is not None and not sip.isdeleted(item):
            try:
                self.iface.messageBar().popWidget(item)
            except (TypeError, RuntimeError):
                pass

    def _ai_here(self, job):
        return self.ws is not None and job.same(self.ws.gpkg, job.cid)

    def _ai_answered(self, job):
        """The comment's STATUS left AI WORKING: a proposal (Review), done (Undo) or rejected (the AI's reason)."""
        self._ai_clear(job)
        reply = _plain(job.reply)
        if job.outcome == "proposed":
            plan = _plain(job.plan) or reply or "see Review AI proposals"
            self._ai_message(f"AI proposal ready: {plan}", Qgis.MessageLevel.Success,
                             [("Review", "Review the AI proposal", lambda j=job: self._review_job(j))], seconds=30)
        elif job.outcome == "done":
            self._push_done({"message": f"The AI did it: {reply or 'done'}",
                             "undo_id": job.undo_id if self._ai_here(job) else None})
        else:
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS",
                                             bar_text(f"The AI could not do it: {reply or 'it gave no reason'}"))
        self.iface.mapCanvas().refresh()
        self.refresh()

    def _review_job(self, job):
        if not self._ai_here(job):
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", "That proposal is in another workspace: open it "
                                             "(step 1), then press Review AI proposals.")
            return
        self.review_proposals(select=job.cid)

    def _ai_failed(self, job):
        """No answer (time limit, Cancel, Hermes stopped or could not start, unsaved drawing): the comment is open
        again, and the message says why, naming the log."""
        self._ai_clear(job)
        if job.outcome == "dropped":
            return                                  # said once, by the job that found the unsaved drawing
        text = job.message
        if job.outcome == "unsaved":
            n = len(job.dropped)
            text += (" The comment stays open" + (f", and so do the {n} that were waiting" if n else "") +
                     ": send again with More, then Send all open comments to the AI.")
            self.iface.messageBar().pushWarning("COMELEC Cagayan QGIS", bar_text(text))
        elif job.outcome == "cancelled":
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(text))
        elif job.log and os.path.exists(job.log):
            self._ai_message(text, Qgis.MessageLevel.Warning,
                             [("Log", "Open the AI's log", lambda p=job.log: QDesktopServices.openUrl(
                                 QUrl.fromLocalFile(p)))], seconds=30)
        else:
            self.iface.messageBar().pushWarning("COMELEC Cagayan QGIS", bar_text(text))
        self.iface.mapCanvas().refresh()
        self.refresh()

    def _reset_stale_ai(self, quiet=False):
        """A workspace opened: comments left AI WORKING by an earlier QGIS session (closed, stopped) go back to open
        or approved, except those a job of this session works on now (plan 6.4). quiet: after an Undo, no message."""
        try:
            if not ai_job.has_working(self.ws.gpkg):
                return
            n = comments.reset_working(self.ws, keep=self.ai.running_ids(self.ws.gpkg))
        except Exception:  # noqa: BLE001 - a clean-up must never block opening a workspace
            QgsMessageLog.logMessage(log_text(traceback.format_exc()), LOG_TAG, Qgis.MessageLevel.Warning)
            return
        if n and not quiet:
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(
                f"{n} comment(s) the AI was working on when QGIS "
                "last closed are open again: send them again when you like."))

    # ------------------------------------------------------------------ quick commands (typed; done in a second)
    def _command_row(self, box):
        """The command box (U3): as the EO types, the line under it says what the command will do (or why it cannot),
        the Run button takes the action's name and is greyed out until the command is valid, and a drop-down
        suggests command words and the precinct numbers of the barangay chosen above. "?" lists every command."""
        self.command_tip = Tip("command")
        box.addWidget(self.command_tip)
        self.command_box = QLineEdit()
        self.command_box.setPlaceholderText("merge 214A 215A")
        self.command_box.setAccessibleName("Command")
        self.command_box.setToolTip("Type a command; the line under the box says what it will do. Enter runs it.")
        self.command_box.setMinimumWidth(100)   # on a narrow panel the Run button wraps first
        self.command_box.returnPressed.connect(self.run_command)
        self.command_completer = WordCompleter(self.command_box)
        self.command_box.setCompleter(self.command_completer)
        self.command_completer.submitted.connect(self.run_command)
        self.command_help = QToolButton()
        self.command_help.setText("?")
        self.command_help.setAccessibleName("All commands")
        self.command_help.setToolTip("Every command, each with an example")
        self.command_help.clicked.connect(lambda _c=False: _guarded(self.show_commands, self))
        self.run_button = _button("Run", self.run_command, "Do the typed command. Merge, delete and renumber ask "
                                  "first; the others are done at once and Undo reverses them.")
        sp = self.run_button.sizePolicy()   # a narrow panel wraps "Change number" instead of squeezing the box
        sp.setHorizontalPolicy(QSizePolicy.Policy.Preferred)
        self.run_button.setSizePolicy(sp)
        self.command_row = SpillRow(self.command_box, self.command_help, self.run_button)
        box.addWidget(self.command_row)
        self.command_line = LiveLine()
        box.addWidget(self.command_line)
        self._command_timer = QTimer(self)
        self._command_timer.setSingleShot(True)
        self._command_timer.setInterval(300)   # read the box once the EO pauses, not at every key
        self._command_timer.timeout.connect(self._live_now)
        self.command_box.textChanged.connect(lambda _t: self._command_timer.start())
        self._fill_completer("", [])
        self._live_now()

    def _parse_command(self, text):
        if not self.ws:
            return None
        brgy = self.brgy.currentText() if self.brgy.currentData() is not None else None
        try:
            return quick.parse(self.ws, text, brgy=brgy, allow_draw=True)
        except Exception as exc:  # noqa: BLE001 - the live line must never break typing
            return quick.Plan("error", error=f"This could not be read as a command ({exc}). Check the numbers, or "
                                             "press ? for examples")

    def _live_now(self):
        """Read the command box now (the 300 ms timer calls this as the EO types): the line under it and the Run
        button follow. Returns the plan (None: not a command)."""
        self._command_timer.stop()
        text = self.command_box.text()
        plan = self._parse_command(text) if text.strip() else None
        kind, msg = live_message(plan, text)
        step = self._edit_step() if plan is not None and plan.action == "undo" else None
        if step is not None:   # typed undo is the Undo button: the newest unsaved step goes first
            kind, msg = "ok", f"Will undo the last unsaved change: {step[1]}"
        if kind == "error" and msg.startswith("No precinct") and self._brgy_numbers:
            mothers = [int(n[:4]) for n in self._brgy_numbers if re.match(r"^\d{4}A$", n)]
            listed = pop_table.ranges(mothers) if mothers else ", ".join(self._brgy_numbers[:12])
            msg += f". Check the number: {self._brgy_name} has {listed}."
        elif kind == "error" and not msg.endswith((".", "?")):
            msg += "."
        self.command_line.show_message(kind, msg)
        ok = plan is not None and (plan.ok or step is not None)
        self.run_button.setText("Undo" if step is not None else action_label(plan))
        self.run_button.setEnabled(ok)
        self.command_row.relayout()
        return plan

    def _fill_completer(self, brgy_name, numbers):
        """The drop-down's words: the command words, the barangay's precinct numbers, and its name."""
        self._brgy_name, self._brgy_numbers = brgy_name, sorted(n for n in numbers if n)
        if hasattr(self, "command_completer"):
            self.command_completer.set_words([verb for verb, _ex, _w in COMMANDS] + self._brgy_numbers +
                                             ([brgy_name] if brgy_name else []))

    def show_commands(self):
        """The "?" next to the command box: every command with an example; clicking an example puts it in the box."""
        self._tip_used(self.command_tip)
        dlg = QDialog(self)
        dlg.setWindowTitle("Commands")
        lay = QVBoxLayout(dlg)
        browser = QTextBrowser()
        browser.setAccessibleName("Commands and examples")
        browser.setOpenLinks(False)
        rows = "".join(f"<p><a href='cmd:{i}'><b>{html.escape(ex)}</b></a><br>{what}</p>"
                       for i, (_verb, ex, what) in enumerate(COMMANDS))
        browser.setHtml("<p>Type one of these in the command box. The line under the box says what it will do before "
                        "you run it. Merge, delete and renumber ask first; the others are done at once, and Undo "
                        "reverses them. Click an example to put it in the box.</p>" + rows +
                        "<p>Numbers may be written 214A, 0214A or 214. Filipino words work too: <i>pagsamahin, "
                        "burahin, palitan, ilarawan, nasuri, ibigay, bawiin</i>.</p>"
                        "<p>Anything else (a boundary that should follow a street, houses that belong elsewhere): "
                        "right-click the place on the map and choose <b>Comment for the AI on this...</b></p>")

        def use(url):
            i = int(url.toString().split(":", 1)[1]) if url.toString().startswith("cmd:") else -1
            if 0 <= i < len(COMMANDS):
                self.command_box.setText(COMMANDS[i][1])
                self.command_box.setFocus()
                self._live_now()
                dlg.accept()
        browser.anchorClicked.connect(use)
        lay.addWidget(browser)
        close = QPushButton("Close")
        close.clicked.connect(dlg.reject)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close)
        lay.addLayout(row)
        dlg.resize(520, 520)   # fits a 1366x768 laptop
        exec_dialog(dlg)

    def _confirm(self, plan, other=None):
        """Show what a command will do and ask once (item 6): a small window with the headline, the voters now and
        after, the warnings and what happens to the numbers, while the map shows the result (drawn by
        preview.Preview). The map zooms to the change only if part of it is off screen; Cancel returns to the EO's
        view. The button names the action ("Merge", "Delete 0214A", "Change number"). Returns 'do', 'ai' (the
        `other` button, e.g. "Send to the AI instead") or None (Cancel)."""
        dlg = ConfirmDialog(self, plan, other)
        view = preview.Preview(self.iface.mapCanvas(), self.ws.precincts) if self.ws else None
        self.confirm_view = view            # what is drawn while the window is open (the tests read it)
        try:
            drawn = False
            if view is not None:
                try:
                    drawn = view.show(plan)
                    if drawn:
                        view.zoom_if_off_screen()
                except Exception:  # noqa: BLE001 - the drawing helps; it must never stop the question
                    QgsMessageLog.logMessage(log_text(traceback.format_exc()), LOG_TAG, Qgis.MessageLevel.Warning)
                    view.clear(restore=True)
                    drawn = False
            dlg.zoom_button.setVisible(drawn)
            if drawn:
                dlg.zoom_button.clicked.connect(lambda _c=False: view.zoom_to())
            exec_dialog(dlg)
        finally:
            if view is not None:
                view.clear(restore=dlg.choice != "do")   # Cancel: back to the EO's view
            self.confirm_view = None
        choice = dlg.choice
        dlg.deleteLater()
        return choice

    def _run_plan(self, plan, comment_id=None, area=None, source="button", new_comment=False):
        """Carry out a plan; `source` says what started it, for History: button, command (typed), menu (right-click)
        (snapshots.SOURCES). The message carries its own Undo button."""
        try:
            with Busy():
                r = quick.run(self.ws, plan, comment_id, area=area, source=source, new_comment=new_comment)
        except (ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(str(exc)))
            return None
        except Exception:  # noqa: BLE001 - quick.run has put the barangay back as it was: say so plainly
            unexpected(self)
            return None
        self._push_done(r)
        self.iface.mapCanvas().refresh()
        self.refresh()
        return r

    MESSAGE_SECONDS = 15   # a message with an Undo button stays this long (QGIS's default is about 5 s)

    def _push_done(self, r):
        """The message of a change, with its own Undo button (U7) while the change is the newest one. Errors found
        by the checks make it a warning. An undo's own message has no Undo."""
        warn = any(n[0].lower().startswith("err") for n in r.get("new_issues") or [])
        bar = self.iface.messageBar()
        sid = r.get("undo_id")
        if sid is None:   # the message shows as written: it carries numbers and names from the files, the AI's words
            (bar.pushWarning if warn else bar.pushSuccess)("COMELEC Cagayan QGIS", bar_text(r["message"]))
            return
        item = QgsMessageBar.createMessage("COMELEC Cagayan QGIS", bar_text(r["message"]))
        btn = QPushButton("Undo")
        # its own name: QGIS's toolbar has an "Undo", and the panel's is "Undo last change"
        btn.setAccessibleName("Undo this change")
        btn.setToolTip("Undo this change: the same as Undo at the top of the panel")
        btn.clicked.connect(lambda _c=False, sid=sid: _guarded(lambda: self._undo_from_message(sid), self))
        item.layout().addWidget(btn)
        self._message_undos = [(b, i) for b, i in self._message_undos if not sip.isdeleted(b)] + [(btn, sid)]
        default = getattr(QgsMessageBar, "defaultMessageTimeout", lambda *_a: 5)
        try:
            seconds = max(self.MESSAGE_SECONDS, int(default(Qgis.MessageLevel.Success)))
        except (TypeError, ValueError):
            seconds = self.MESSAGE_SECONDS
        bar.pushWidget(item, Qgis.MessageLevel.Warning if warn else Qgis.MessageLevel.Success, seconds)

    def _undo_from_message(self, sid):
        """A message's Undo: the panel's Undo, as long as that change is still the newest. After another change it does
        nothing but say so."""
        if not self._need_ws():
            return False
        step = self._edit_step()
        last = snapshots.peek(self.ws)
        if step is not None or last is None or last["id"] != sid:
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", "Something else was changed after that message. "
                                             "Undo at the top of the panel takes back the newest one; History lists "
                                             "the changes.")
            self._update_edit_state()
            return False
        return self.undo()

    def show_history(self):
        """History of changes (U7), not modal: it stays open beside the map and follows every change."""
        if not self._need_ws():
            return
        w = self.history_window
        if w is None or sip.isdeleted(w):
            w = self.history_window = HistoryWindow(self)
        w.reload()
        w.show()
        w.raise_()
        w.activateWindow()

    def run_command(self, text=None):
        """Run the typed command (Run or Enter; `text` types it first). Merge, delete and renumber show what they will
        do and ask once, with the button named after the action; describe, checked and give are done at once, and
        their message says Undo reverses them. Typed undo is the Undo button (unsaved step first; a saved command is
        undone after a question).
        A text that is not a valid command does nothing: the line under the box already says why."""
        if not self._need_ws():
            return
        if isinstance(text, str):
            self.command_box.setText(text)
        plan = self._live_now()
        if plan is not None and plan.action == "undo" and (plan.ok or self._edit_step() is not None):
            # typed undo is the Undo button: unsaved step first, then the last command (asked first); Cancel keeps
            # the command in the box, as for merge
            if self.undo():
                self._clear_command()
            return
        if plan is None or not plan.ok:
            self.command_box.setFocus()
            return
        self._tip_used(self.command_tip)
        if plan.action == "give":
            self._give_to(plan)
            self._clear_command()
            return
        if plan.action in CONFIRMED:
            if self._confirm(plan) != "do":
                return
        if not self._pop_ok(plan):   # "0210A votes at ..." that the POP does not say: the strong warning first
            return
        if self._run_plan(plan, source="command") is not None:
            self._clear_command()

    def _clear_command(self):
        self.command_box.clear()
        self._live_now()

    def _give_to(self, plan, source="command"):
        """'give to 217A': draw the land 217A receives; once drawn it is done at once (Undo reverses it)."""
        lyr = self._edit("precincts")
        if not lyr:
            return
        canvas = self.iface.mapCanvas()

        def drawn(poly):
            # quick.parse's give plan names only the receiver; quick.run also needs its barangay (for Undo and the
            # checks), as the other plans carry it
            try:
                f = finetune.find(self.ws, plan.args["to"])
            except ValueError as exc:
                QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(
                    f"{exc}. Type the command again with a precinct "
                    "of this workspace."))
                return
            plan.args.setdefault("key", precincts.brgy_key(f))
            plan.args.setdefault("brgy", precincts._txt(f["BRGY"]))
            self._run_plan(plan, area=self._to_layer(poly, lyr), source=source)
            self.stop_mode(done=True)   # one area per command
        self._area_tool = AreaTool(canvas, drawn)
        self._set_tool(self._area_tool, "give_to", to=plan.args.get("to", "the precinct"))
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(f"{plan.summary}. It is done as soon as you "
                                         "finish drawing; Undo reverses it."))

    def tool_vertex(self):
        if self._blocks_explain_vertex():          # street blocks (phase 2): move blocks instead
            return
        if self._edit("precincts"):
            self.iface.actionVertexTool().trigger()

    def tool_add(self, role):
        if self._edit(role):
            self.iface.actionAddFeature().trigger()

    def tool_move_vc(self, source="button"):
        """Move a voting center (1.4.0). In EO mode (1.5.0-beta2): press its point, drag it to its building, release; it
        is saved at once, one Undo step (tools/point_tool.py). In full mode, QGIS's vertex tool on the voting centers,
        as before (the yellow line). Returns the tool in EO mode, else None."""
        if not self._edit("voting_centers"):
            return None
        if eo_mode.is_full():
            self.iface.actionVertexTool().trigger()
            return None
        self._point_tool = point_tool.MoveVotingCenterTool(
            self.iface.mapCanvas(), lambda: self.ws, source=source, apply=self._point_apply, say=self._drag_say,
            hint=self._point_hint, stop=self.stop_mode)
        self._set_tool(self._point_tool, "move_vc")
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", "Press a voting center's point, drag it to its "
                                         "building and release: it is saved at once, and Undo reverses it. Esc or Stop "
                                         "ends it.")
        return self._point_tool

    def _point_apply(self, plan, source):
        return self._run_plan(plan, source=source)

    def _point_hint(self, text):
        """The label by the cursor while a voting center is moved: the tool's words, else the map mode's."""
        if getattr(self, "hint", None) is None:
            return
        mode = getattr(getattr(self, "_point_tool", None), "_pm_mode", None)
        self.hint.set_hint(text or (mode[1] if mode else ""))

    def tool_sitio(self, source="button"):
        """Add sitio / purok. In EO mode (1.5.0-beta2): click where it is, then its name and type; it is saved at once,
        one Undo step, and the tool stays on for the next one. In full mode, QGIS's own Add feature tool, as before.
        Returns the tool in EO mode, else None."""
        if eo_mode.is_full():
            self.tool_add("places")
            return None
        if not self._edit("places"):
            return None
        tool = self._sitio_tool = point_tool.ClickTool(
            self.iface.mapCanvas(), stop=self.stop_mode,
            clicked=lambda at, s=source: _guarded(lambda: self._sitio_clicked(at, s), self))
        self._set_tool(tool, "sitio")
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", "Click where the sitio or purok is, then type its "
                                         "name. It is saved at once, and Undo reverses it. Esc or Stop ends it.")
        return tool

    def _sitio_clicked(self, pt, source="button"):
        """Ask the name and type of the sitio / purok at `pt` (map coordinates), then add it: one Undo step, saved at
        once. Returns quick.run's result, or None (cancelled, or refused with the reason)."""
        if not self._need_ws():
            return None
        ws = self.ws
        tr = QgsCoordinateTransform(self.iface.mapCanvas().mapSettings().destinationCrs(), ws.places.crs(),
                                    QgsProject.instance())
        xy = tr.transform(pt)
        b = quick._barangay(ws, at=QgsGeometry.fromPointXY(xy))
        if b is None:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", "That place is outside the town's barangays: click "
                                "inside the area.")
            return None
        name, kind, ok = ask_place(self, precincts._txt(b["BRGY"]))
        if not ok:
            return None
        plan = quick.plan_add_place(ws, name, kind, xy)
        if not plan.ok:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(plan.error))
            return None
        return self._run_plan(plan, source=source)

    # ------------------------------------------------------------------ the map mode (Part 3A, 6)
    def _set_tool(self, tool, key, icon="", **names):
        """Put one of the panel's own map tools on; the line under the icons and the hint by the cursor say what a click
        does, and its icon is marked. key: a MODES key; or (what is on, what a click does), with its icon's key."""
        tool._pm_mode = key if isinstance(key, tuple) else mode_text(key, **names)
        tool._pm_icon = icon or (MODE_ICON.get(key, "") if isinstance(key, str) else "")
        tool._pm_layer = self.ws.precincts if self.ws else None       # the map it works on (_works)
        self.iface.mapCanvas().setMapTool(tool)
        self._update_mode()

    def _works(self, tool):
        """This map tool can be used: it still exists and, for one of the panel's own, so does the map it was started
        on (QGIS's pick tools would otherwise read a layer that is gone, and QGIS would close)."""
        if tool is None or sip.isdeleted(tool):
            return False
        if not getattr(tool, "_pm_mode", None):
            return True
        lyr = getattr(tool, "_pm_layer", None)
        return bool(self.ws) and lyr is not None and not sip.isdeleted(lyr) and _same(lyr, self.ws.precincts)

    def _qgis_mode(self, tool):
        """One of QGIS's own tools on a map of the workspace: (its mode, the map it works on), or ("", "")."""
        role = self._role(self.iface.activeLayer()) if self.ws else ""
        act = tool.action() if role else None
        key = next((k for name, k in QGIS_MODES if _same(act, getattr(self.iface, name, lambda: None)())), "")
        return (key, role) if key else ("", "")

    def _mode_of(self, tool):
        """(what is on, what a click does) for the map tool, or None when it changes nothing on the workspace."""
        if not self._works(tool):
            return None
        own = getattr(tool, "_pm_mode", None)
        if own:
            return own
        key, role = self._qgis_mode(tool)
        if not key:
            return None
        one, many = self.THINGS.get(role, ("thing", "things"))
        if key == "add":
            key = {"point": "add_point", "line": "add_line"}.get(ROLE_SHAPE.get(role), "add")
        elif key == "vertex" and role != "precincts":
            key = "vertex_other"
        return mode_text(key, one=one, many=many)

    def _icon_of(self, tool):
        """The strip's icon this map tool belongs to ("" = none: a button of step 2, More, QGIS's own toolbar)."""
        if not self._works(tool):
            return ""
        if self._is_hand(tool):
            return "hand"
        return getattr(tool, "_pm_icon", "") or QGIS_ICON_OF.get(self._qgis_mode(tool), "")

    def _is_hand(self, tool):
        """QGIS's Pan tool, whoever put it on."""
        if tool is None or sip.isdeleted(tool):
            return False
        return isinstance(tool, QgsMapToolPan) or _same(tool.action(), self.iface.actionPan())

    def _map_tool_set(self, new=None, *_old):
        """The map has another tool: the panel's, QGIS's or another add-on's. H goes back to the last one that was
        neither the hand nor the magnifier."""
        if new is not None and not self._is_hand(new):
            self._hand = False
            if not isinstance(new, QgsMapToolZoom) and new is not self._last_tool:
                self._forget_tool()
                self._last_tool = new
        self._update_mode(tool=new)

    def _forget_tool(self):
        """H has nothing to go back to: another tool was chosen, the last one has done its work, or its map closed."""
        tool, self._last_tool = self._last_tool, None
        if isinstance(tool, AreaTool) and not sip.isdeleted(tool):
            tool.cancel()                 # the clicks it kept while the hand was on

    def toggle_hand(self):
        """H, or the hand's icon: the hand, to move the map; again: back to the tool that was on, as it was (the PES's
        wish of 18 December 2026). Nothing happens in the middle of a drag, or while a change is being written."""
        canvas = self.iface.mapCanvas()
        tool = canvas.mapTool()
        if QApplication.mouseButtons() != Qt.MouseButton.NoButton or getattr(tool, "state", "") == "working":
            return
        if self._is_hand(tool):
            if self._works(self._last_tool):
                canvas.setMapTool(self._last_tool)
            return
        area = tool if isinstance(tool, AreaTool) else None
        if area is not None:
            area.keep = True              # the land drawn so far stays on the map
        self._hand = True
        self.iface.actionPan().trigger()
        if area is not None:
            area.keep = False
        self._tip_used(self.strip_tip)
        self._update_mode()

    def _update_mode(self, *_, tool=None):
        """The line under the icons, the marked icon and the hint by the cursor follow the map tool."""
        if getattr(self, "mode_line", None) is None:
            return
        mode, back, icon = None, "", ""
        try:
            tool = tool if tool is not None else self.iface.mapCanvas().mapTool()
            mode, icon = self._mode_of(tool), self._icon_of(tool)
            if self._hand and icon == "hand" and self._works(self._last_tool):
                back = (self._mode_of(self._last_tool) or ("the tool you were using",))[0]
        except RuntimeError:   # the tool was deleted meanwhile
            pass
        self.mode_line.show_mode(mode, back)
        # the tip gives its place to the Now line and comes back after it: a laptop's screen is too short for both
        self.strip_tip.setVisible(self.mode_line.isHidden() and not tip_seen("strip"))
        self.strip.mark(icon)
        if getattr(self, "hint", None) is not None:
            self.hint.set_hint(mode[1] if mode else "")

    def stop_mode(self, done=False):
        """Stop: back to moving the map (Pan). H still brings the tool back; done=True: it has done its work, or its map
        is closed, so it stays off."""
        canvas = self.iface.mapCanvas()
        tool = canvas.mapTool()
        self._hand = False
        try:
            self.iface.actionPan().trigger()
        except (AttributeError, RuntimeError):
            pass
        if tool is not None and _same(canvas.mapTool(), tool):   # no Pan on the toolbar: just take the tool off
            canvas.unsetMapTool(tool)
        if done:
            self._forget_tool()
        self._update_mode()

    def _stop_or_back(self):
        """The button of the line under the icons: Stop, or Back while H has the hand on."""
        if self._hand:
            self.toggle_hand()
        else:
            self.stop_mode()

    def _tools_follow_map(self):
        """On every refresh: a tool of the panel goes with the map it was started on."""
        if self._last_tool is not None and not self._works(self._last_tool):
            self._forget_tool()
        tool = self.iface.mapCanvas().mapTool()
        if tool is not None and not sip.isdeleted(tool) and not self._works(tool):
            self.stop_mode(done=True)
        self._update_mode()

    def _escape(self):
        """Esc on the map in one of the panel's own modes: first drops the clicks of an area being drawn, then leaves
        the mode. QGIS's own tools keep their Esc (it cancels the line being drawn). True if Esc was used here."""
        tool = self.iface.mapCanvas().mapTool()
        if tool is None or not getattr(tool, "_pm_mode", None):
            return False
        if isinstance(tool, (adjust_tool.AdjustBoundaryTool, point_tool.MoveVotingCenterTool)) \
                and tool.state == "working":
            return True                   # a change being written: Esc waits (the tool ends back at waiting)
        if isinstance(tool, (AreaTool, drag_tool.DragBoundaryTool, adjust_tool.AdjustBoundaryTool,
                             point_tool.MoveVotingCenterTool)) and tool.cancel():
            return True                   # drag: phase 2, #7; adjust boundary: 1.5.0; a voting center: 1.5.0-beta2
        self.stop_mode()
        return True

    # ------------------------------------------------------------------ one Undo; unsaved changes: Save, Discard
    THINGS = {"precincts": ("precinct", "precincts"), "voting_centers": ("voting center", "voting centers"),
              "places": ("sitio / purok", "sitios / puroks"), "roads": ("road", "roads"),
              "barangays": ("barangay", "barangays"), "aor": ("town boundary", "town boundary"),
              "blocks": ("street block", "street blocks")}
    PREFIX = "COMELEC Cagayan QGIS: "

    def _role(self, lyr):
        return next((r for r, l in (self.ws.layers.items() if self.ws else ()) if l is lyr), "")

    def _plain_step(self, lyr, text):
        """An unsaved step in plain words: QGIS names them 'Features split', 'Moved vertex', 'Feature added' ..."""
        one, many = self.THINGS.get(self._role(lyr), ("thing", "map"))
        if text.startswith(self.PREFIX):
            return text[len(self.PREFIX):]
        t = text.lower()
        if "split" in t:
            return f"split of a {one}"
        if "vert" in t or "reshape" in t or "moved" in t or "move " in t:
            return "boundary change" if one == "precinct" else f"moved {one}"
        if "delet" in t:
            return f"deleted {one}"
        if "add" in t and "part" not in t and "ring" not in t:
            return f"new {one}"
        if "attribute" in t:
            return f"changed details of a {one}"
        return f"last change to the {many}"

    def _edit_step(self):
        """The newest unsaved step of any workspace layer: (layer, step in plain words), or None."""
        if not self.ws:
            return None
        act = self.iface.activeLayer()
        act_id = act.id() if isinstance(act, QgsMapLayer) and not sip.isdeleted(act) else None
        best = None
        for i, lyr in enumerate(self.ws.layers.values()):
            try:
                stack = lyr.undoStack()
                if stack is None or not stack.canUndo():
                    continue
                steps = self._steps.get(lyr.id(), [])
                # newest first; a step made before the panel followed this layer counts as old; then the active layer
                rank = (steps[-1] if len(steps) == stack.index() and steps else 0, lyr.id() == act_id, -i)
                text = stack.undoText()
            except RuntimeError:   # the layer was removed from the project
                continue
            if best is None or rank > best[0]:
                best = (rank, lyr, text)
        return (best[1], self._plain_step(best[1], best[2])) if best else None

    def undo(self):
        """One Undo for everything. First the newest unsaved step of a workspace layer (drawing; as Ctrl+Z on the
        map); when nothing is unsaved, the last saved step (asked first only when Redo cannot put it back). True when
        something was undone."""
        if not self._need_ws():
            return False
        step = self._edit_step()
        if step is not None:
            lyr, what = step
            lyr.undoStack().undo()
            self.iface.mapCanvas().refresh()
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(f"Undone: {what}."))
            self._update_edit_state()
            return True
        plan = quick.plan_for(self.ws, "undo")
        if not plan.ok:
            if plan.locked:   # Undo would change a final (locked) precinct: say which, and how to unlock it
                self.iface.messageBar().pushWarning("COMELEC Cagayan QGIS", bar_text(plan.error))
            else:
                self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", "Nothing to undo.")
            self._update_edit_state()
            return False
        # no question when Redo can take the Undo back (the PES's decision 2, 18 December 2026); still asked for a
        # whole-town step, edits made since, and a step Redo cannot take back yet
        if (plan.args.get("redo_ok") and not plan.args["edited_since"]) or self._ask_undo(plan):
            if self._run_plan(plan) is None:
                return False
            # Undo of the AI companion's change puts its comment back as it was then, AI WORKING: with no job on it
            # any more, it is open again
            self._reset_stale_ai(quiet=True)
            return True
        return False

    def _ask_undo(self, plan):
        """An Undo that Redo cannot take back: say what goes back, and what else, then ask."""
        a = plan.args
        text = (f"Undo '{a['label']}'?\n\nThe precincts of {a['brgy']} and their POP data go back to how they were "
                f"before it ({a['created']}).")
        if a["edited_since"]:
            text += f"\n\nYour changes to {a['brgy']} after '{a['label']}' will also be undone."
        if a.get("lock_note"):
            text += f"\n\n{a['lock_note']}"
        box = QMessageBox(self)
        box.setWindowTitle("COMELEC Cagayan QGIS")
        box.setIcon(QMessageBox.Icon.Warning if a["edited_since"] else QMessageBox.Icon.Question)
        box.setText(text)
        plain_box(box)   # the change's words and its barangay, as written
        yes = box.addButton("Undo", QMessageBox.ButtonRole.AcceptRole)
        box.setEscapeButton(box.addButton(QMessageBox.StandardButton.Cancel))
        box.setDefaultButton(yes)
        exec_dialog(box)
        return box.clickedButton() is yes

    def _redo_edit_step(self):
        """A workspace layer whose unsaved drawing Undo took back (QGIS's own redo): (layer, step in plain words), or
        None. The active layer first."""
        if not self.ws:
            return None
        act = self.iface.activeLayer()
        act_id = act.id() if isinstance(act, QgsMapLayer) and not sip.isdeleted(act) else None
        best = None
        for i, lyr in enumerate(self.ws.layers.values()):
            try:
                stack = lyr.undoStack()
                if stack is None or not stack.canRedo():
                    continue
                rank, text = (lyr.id() == act_id, -i), stack.redoText()
            except RuntimeError:   # the layer was removed from the project
                continue
            if best is None or rank > best[0]:
                best = (rank, lyr, text)
        return (best[1], self._plain_step(best[1], best[2])) if best else None

    def redo(self):
        """Redo (1.5.0-beta2): first QGIS's own redo of unsaved drawing that Undo took back (as Ctrl+Shift+Z on the
        map), else the last change Undo took back: put back at once, without a question (it can be undone again).
        True when something was redone."""
        if not self._need_ws():
            return False
        step = self._redo_edit_step()
        if step is not None:
            lyr, what = step
            lyr.undoStack().redo()
            self.iface.mapCanvas().refresh()
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(f"Redone: {what}."))
            self._update_edit_state()
            return True
        plan = quick.plan_for(self.ws, "redo")
        if not plan.ok:   # nothing to redo, a step that cannot be redone yet, or a final precinct in the way
            (self.iface.messageBar().pushWarning if plan.locked else self.iface.messageBar().pushInfo)(
                "COMELEC Cagayan QGIS", bar_text(plan.error))
            self._update_edit_state()
            return False
        return self._run_plan(plan) is not None

    def _before_save(self, lyr, *_):
        """This workspace layer is about to be saved: does the save write anything (Redo ends then: _after_save)?"""
        changed = lyr.isModified() and not snapshots.writing()
        (self._saving.add if changed else self._saving.discard)(lyr.id())

    def _after_save(self, lid, *_):
        """Anything else saved ends Redo (build plan): QGIS's own drawing, a tool that saves; not Undo's or
        Redo's own saves (snapshots.own_writes)."""
        if lid in self._saving:
            self._saving.discard(lid)
            try:
                snapshots.end_redo(self.ws)
            except Exception as exc:  # noqa: BLE001 - Redo then refuses on its own check (full_signature)
                log_warning(f"Redo could not be ended after a save: {exc}")

    def save_edits(self):
        if not self.ws:
            return
        failed = []
        for role, lyr in self.ws.layers.items():
            # The precinct layer stays editable after saving: the tool in use (split, select ...) keeps working.
            if lyr.isEditable() and not lyr.commitChanges(role != "precincts"):
                failed.append(f"{lyr.name()}: {'; '.join(lyr.commitErrors())}")
        if failed:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(
                "Some changes could not be written to the workspace "
                "file:\n" + "\n".join(failed) + "\n\nClose any other program that has the file open "
                "and check that it is not read-only, then press Save again."))
        else:
            self.iface.messageBar().pushSuccess("COMELEC Cagayan QGIS", "All edits saved to the workspace.")
        self.refresh()

    def discard_edits(self):
        """The 'Unsaved changes' line: throw away what the drawing tools changed since the last save."""
        if not self.ws:
            return
        pending = [r for r, lyr in self.ws.layers.items() if lyr.isModified()]
        if pending:
            things = " and ".join(self.THINGS.get(r, ("", r))[1] for r in pending)
            box = QMessageBox(self)
            box.setWindowTitle("COMELEC Cagayan QGIS")
            box.setIcon(QMessageBox.Icon.Warning)
            box.setText(f"Discard the unsaved changes to the {things}?\n\nThey are not in the workspace file yet "
                        "and cannot be brought back. Fine-tune actions and commands were saved already and stay.")
            yes = box.addButton("Discard", QMessageBox.ButtonRole.DestructiveRole)
            box.setEscapeButton(box.addButton(QMessageBox.StandardButton.Cancel))
            box.setDefaultButton(box.escapeButton())
            exec_dialog(box)
            if box.clickedButton() is not yes:
                return
            for role, lyr in self.ws.layers.items():
                if lyr.isEditable():
                    roll_back(lyr, role != "precincts")   # the precinct layer stays editable, as after Save
            self.iface.mapCanvas().refresh()
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(
                f"Unsaved changes to the {things} discarded."))
        self.refresh()

    def _watch(self):
        """Follow the workspace layers' unsaved changes, for the Undo label and the 'Unsaved changes' line."""
        want = {lyr.id(): lyr for lyr in self.ws.layers.values()} if self.ws else {}
        for lid in [i for i in self._watched if i not in want]:
            self._unwatch(lid)
        for lid, lyr in want.items():
            if lid in self._watched:
                continue
            conns = [(lyr, name, self._edits_changed) for name in ("layerModified", "editCommandEnded",
                                                                     "afterCommitChanges", "afterRollBack",
                                                                     "editingStarted", "editingStopped")]
            conns.append((lyr.undoStack(), "indexChanged", functools.partial(self._stack_moved, lid)))
            conns.append((lyr, "beforeCommitChanges", functools.partial(self._before_save, lyr)))   # Redo ends ...
            conns.append((lyr, "afterCommitChanges", functools.partial(self._after_save, lid)))     # ... at a save
            if lyr is self.ws.precincts:            # a precinct selected on the map shows in the Barangay group's list
                conns.append((lyr, "selectionChanged", self._selection_to_pick))
                # a precinct drawn, merged or deleted and saved, even with QGIS's own Save: Needs your attention
                conns.append((lyr, "afterCommitChanges", self._attention_timer.start))
            for obj, name, slot in conns:
                getattr(obj, name).connect(slot)
            self._watched[lid] = conns

    def _unwatch(self, lid):
        for obj, name, slot in self._watched.pop(lid, []):
            if sip.isdeleted(obj):      # gone with its layer, and its connections with it (touching it would crash)
                continue
            try:
                getattr(obj, name).disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._steps.pop(lid, None)

    def _stack_moved(self, lid, index):
        """Number each unsaved step as it is made, so Undo knows the newest one across all workspace layers."""
        steps = self._steps.setdefault(lid, [])
        del steps[index:]                       # undone (or saved, or discarded) steps drop off
        while len(steps) < index:
            self._seq += 1
            steps.append(self._seq)
        self._edits_changed()

    def _edits_changed(self, *_):
        self._edits_timer.start()

    def _update_redo(self):
        """The Redo button says what it will put back, or why it cannot (1.5.0-beta2)."""
        text, title, words = "Nothing to redo", "Redo", "Undo has taken nothing back since the last change."
        enabled = False
        try:
            step = self._redo_edit_step()
            nxt = None if step or not self.ws else snapshots.peek_redo(self.ws)
        except Exception:  # noqa: BLE001 - the label helps; it must never break the panel
            step = nxt = None
            text, words, enabled = "Redo", "Redo what Undo took back.", True
        if step:
            text, title = f"Redo: {self._short(step[1])}", f"Redo: {step[1]}"
            words = "An unsaved change that Undo took back. As Ctrl+Shift+Z on the map does."
            enabled = True
        elif nxt:
            text, title, enabled = f"Redo: {self._short(nxt['label'])}", f"Redo: {nxt['label']}", nxt["ok"]
            words = (f"Puts it back in {nxt['brgy']}: Undo took it back. Saved at once, and Undo can take it back again."
                     if enabled else f"It cannot be redone yet: {nxt['why']}.")
        self.redo_btn.setText(text)
        self.redo_btn.hint(title, words)
        self.redo_btn.setEnabled(enabled)

    def _update_edit_state(self):
        """The Undo button says what it will undo; the 'Unsaved changes' line shows while anything is unsaved."""
        if not hasattr(self, "undo_btn"):
            return
        pending = []
        for role, lyr in (self.ws.layers.items() if self.ws else ()):
            try:
                if lyr.isModified():
                    pending.append(self.THINGS.get(role, ("", role))[1])
            except RuntimeError:
                continue
        self.unsaved.setVisible(bool(pending))
        if pending:
            self.unsaved_label.setText(f"<b>Unsaved changes</b> to the {' and '.join(pending)}: not in the "
                                       "workspace file yet.")
        text, title, words = "Nothing to undo", "Undo", "There is no change to undo."
        enabled = False
        try:
            step = self._edit_step()
            last = None if step or not self.ws else snapshots.peek(self.ws)
        except Exception:  # noqa: BLE001 - the label helps; it must never break the panel
            step = last = None
            text, words, enabled = "Undo", "Undo the last change.", True
        if step:
            text, title = f"Undo: {self._short(step[1])}", f"Undo: {step[1]}"
            words = "An unsaved change. Drawing is undone one step at a time, as Ctrl+Z on the map does."
            enabled = True
        elif last:
            text, title = f"Undo: {self._short(last['label'])}", f"Undo: {last['label']}"
            words = (f"Puts the precincts of {last['brgy']} back as they were before it ({last['created']}). " +
                     ("It changed the whole town, so you are asked first." if last["town"] else
                      "You are asked first when Redo cannot put it back."))
            enabled = True
        self.undo_btn.setText(text)
        self.undo_btn.hint(title, words)
        self.undo_btn.setEnabled(enabled)
        self._update_redo()
        # a message's Undo works only while its change is the newest one (U7)
        newest = last["id"] if last and not step else None
        self._message_undos = [(b, i) for b, i in self._message_undos if not sip.isdeleted(b)]
        for b, i in self._message_undos:
            b.setEnabled(i == newest)
            b.setToolTip("Undo this change: the same as Undo at the top of the panel" if i == newest else
                         "Something else was changed after this: use Undo at the top of the panel")
        w = self.history_window
        if w is not None and not sip.isdeleted(w) and w.isVisible():
            try:
                w.reload()
            except Exception:  # noqa: BLE001 - History helps; it must never break the panel
                pass   # nosec B110

    @staticmethod
    def _short(text, n=40):
        text = " ".join(str(text or "").split())
        return text if len(text) <= n else text[:n - 1].rstrip() + "…"

    def add_base(self, key):
        lyr = basemaps.add_basemap(key)
        if lyr is None:
            self.iface.messageBar().pushWarning("COMELEC Cagayan QGIS", "That basemap could not be loaded (internet?).")

    def add_local(self):
        from qgis.PyQt.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(self, "Imagery", "", "Images (*.tif *.tiff *.mbtiles *.ecw *.jp2 *.vrt)")
        if path and basemaps.add_local_imagery(path) is None:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", "QGIS cannot open that file.")

    # ------------------------------------------------------------------ tab 3: voters
    def _voters_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.addWidget(_wrap("Bring in the <b>Project of Precincts (POP)</b>: established and clustered precinct "
                          "numbers and registered voters. Spin-off precincts (B, C ...) are rolled into their "
                          "mother precinct's territory. Then number the precincts per Min. Res. No. 24-0354."))
        v.addWidget(self._help_link("voters"))
        self.pop_tip = Tip("pop")
        v.addWidget(self.pop_tip)
        self.check_pop_btn = _button("Check POP file...", self.check_pop,
                                     "Read a POP file and say what is wrong with it, row by row. Changes nothing.")
        self.check_pop_btn.setAccessibleName("Check POP file")
        self.renumber_btn = _button("Renumber precincts...", self.renumber)
        self.voters_buttons = Reflow([(self.check_pop_btn, True),
                                      (_button("Import POP (CSV / Excel)...", self.import_pop), False),
                                      (self.renumber_btn, False),
                                      (_button("Recompute barangay and voting center totals", self.totals), True)])
        v.addWidget(self.voters_buttons)
        self.pop_status = _wrap("")
        self.pop_status.setAccessibleName("POP in this town")
        v.addWidget(self.pop_status)
        self._pop_sha = (None, None, "")   # (path, mtime, sha256) of the last POP file looked at
        self._pop_cache = (None, None, {}, False)   # ((gpkg, pop_stamp), pop, meta, trusted): _pop_state
        self.summary = VotersList(0, 4)
        self.summary.setHorizontalHeaderLabels(["Barangay", "Mother", "Spin-off", "Voters"])
        self.summary.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        hh = self.summary.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.summary.verticalHeader().setVisible(False)
        self.summary.setAccessibleName("Voters per barangay")
        self.summary.setToolTip("Double-click a barangay to draw in it (step 2).")
        self.summary.cellDoubleClicked.connect(
            lambda row, _col: _guarded(lambda: self.draw_in_summary_row(row), self.summary))
        v.addWidget(self.summary, 1)
        v.addWidget(_wrap("<i>(double-click a barangay to draw in it)</i>"))
        return w

    def _go_draw(self, fid):
        """Select barangay `fid` in step 2 (Draw), open step 2 and zoom to it."""
        i = self.brgy.findData(fid)
        if i < 0:
            return False
        self.brgy.setCurrentIndex(i)
        self.open_page(1)
        self.zoom_brgy()
        return True

    def draw_in_summary_row(self, row):
        """A double-click on a barangay of the voters table: that barangay in step 2, zoomed to."""
        it = self.summary.item(row, 0)
        if self.ws and it is not None and it.data(Qt.ItemDataRole.UserRole) is not None:
            self._go_draw(it.data(Qt.ItemDataRole.UserRole))

    def _pop_state(self):
        """(pop, meta, trusted) for step 3: the POP kept in the workspace (pop_table.Pop), its information rows
        (workspace.read_meta) and whether that POP is still the named file's (pop_import.trusted). Read again only when
        the POP table or the information table changed (pop_stamp): reading them through QGIS on every panel refresh
        cost about 80 ms (1.3.0-beta9 review). The Pop is shared: read it, never change it."""
        key = (self.ws.gpkg, pop_stamp(self.ws.gpkg))
        if key[1] is None or self._pop_cache[0] != key:
            pop = pop_table.load(self.ws.gpkg)
            meta = workspace.read_meta(self.ws.gpkg) if pop else {}
            self._pop_cache = (key, pop, meta, bool(pop) and pop_import.trusted(meta, pop))
        return self._pop_cache[1:]

    def _attention(self, pop, order, fresh=()):
        """The entries of Needs your attention, in the order shown: the drawn precincts no longer in the POP, the POP
        precincts whose barangay is not on the map, then the POP precincts with no territory yet, each kind in the
        barangays' order. [{kind: gone | off_map | no_brgy | conflict | new | todraw, prc, brgy, fid: the barangay's,
        pfid: the precinct's}]. no_brgy: the POP gives no barangay for it. conflict: the POP's barangay code and name
        disagree (its name is on the map). new: a number to
        draw that is new against the earlier POP (`fresh`: the information table's pop_new while the POP is the file's);
        todraw: any other number to draw (a first import's: beta9 round 4).
        Worked out on every refresh in one pass over the precincts' numbers and barangays (no shapes are read); the
        POP comes from _pop_state."""
        lyr = self.ws.precincts
        names = [n for n in ("PRC_NO", "BRGY", "BRGY_CODE") if n in lyr.fields().names()]
        req = QgsFeatureRequest().setFlags(QgsFeatureRequest.Flag.NoGeometry).setSubsetOfAttributes(names,
                                                                                                   lyr.fields())
        rank = {precincts.brgy_key(b): (i, b.id(), precincts._txt(b["BRGY"])) for i, b in enumerate(order)}
        last = len(rank)
        in_pop = {no.upper() for no in pop.rows}
        drawn, gone = set(), []
        by_name = {}

        def names_on_map(k):   # how many barangays of the map have this name (read once, only when needed)
            if not by_name:
                for b in order:
                    by_name.setdefault(pop_import.name_key(precincts._txt(b["BRGY"])), []).append(b)
                by_name.setdefault(None, [])
            return len(by_name.get(k, ()))
        for f in lyr.getFeatures(req):
            no = precincts._txt(f["PRC_NO"]).upper()
            drawn.add(no)
            if pop_table.MOTHER.match(no) and no not in in_pop:
                i, fid, name = rank.get(precincts._txt(f["BRGY_CODE"]) if "BRGY_CODE" in names else "", None) or \
                    rank.get(precincts._txt(f["BRGY"]), (last, None, precincts._txt(f["BRGY"])))
                gone.append(((i, no), {"kind": "gone", "prc": no, "brgy": name, "fid": fid, "pfid": f.id()}))
        new, off = [], []
        for no, r in pop.rows.items():
            if not pop_table.MOTHER.match(no) or r.get("MERGED_INTO") or no.upper() in drawn:
                continue
            hit = rank.get(pop_table._key(r.get("BRGY_CODE"), r.get("BRGY")))
            name = hit[2] if hit else (precincts._txt(r.get("BRGY")) or precincts._txt(r.get("BRGY_CODE")))
            if hit:
                kind = "new" if no in fresh else "todraw"
            else:   # not one of the map's barangays: the import's preview words it by the same rule (review4 Low 6)
                kind = pop_import.unplaced_kind(name, r.get("BRGY_CODE"), names_on_map)
            (new if hit else off).append(((hit[0] if hit else last, no),
                                          {"kind": kind, "prc": no, "brgy": name,
                                           "fid": hit[1] if hit else None, "pfid": None}))
        return [e for _k, e in sorted(gone, key=lambda x: x[0]) + sorted(off, key=lambda x: (x[1]["brgy"], x[0][1]))
                + sorted(new, key=lambda x: x[0])]

    def _fill_attention(self, order=None, state=None):
        """Needs your attention, brought up to date (on each refresh, and after a save of the precinct layer). `state`:
        _pop_state() already read by this refresh (its fingerprint is read once per refresh)."""
        if not self.ws:
            self.attention.fill([])
            return
        pop, meta, trusted = self._pop_state() if state is None else state
        fresh = set((meta.get("pop_new") or "").split()) if trusted else set()
        self.attention.fill(self._attention(pop, precincts.barangay_order(self.ws) if order is None else order, fresh)
                            if pop else [])

    def show_attention(self, entry):
        """Show, on an entry of Needs your attention: the barangay in step 2 (Draw), and the precinct itself when it is
        drawn; a barangay that is not on the map, or whose code and name disagree in the POP: step 3, where Check POP
        file shows the POP's row."""
        if not self._need_ws():
            return
        bar = self.iface.messageBar()
        if entry["kind"] == "no_brgy":
            self.open_page(2)
            bar.pushInfo("COMELEC Cagayan QGIS", bar_text(
                f"{entry['prc']}: the POP gives no barangay for this precinct. Add it "
                "in the POP, then import it again. Press Check POP file... to see the POP's rows."))
            return
        if entry["kind"] == "off_map":
            self.open_page(2)
            bar.pushInfo("COMELEC Cagayan QGIS", bar_text(
                f"{entry['prc']}: its barangay ({entry['brgy']}) is not on the map. "
                "Press Check POP file... to see the barangay's code in the POP."))
            return
        if entry["kind"] == "conflict":
            self.open_page(2)
            bar.pushInfo("COMELEC Cagayan QGIS", bar_text(
                f"{entry['prc']}: {entry['brgy']} is on the map, but the POP's "
                "barangay code and name for this precinct disagree. Correct the code or the name in the POP, "
                "then import it again. Press Check POP file... to see the row."))
            return
        if entry["fid"] is not None:
            self._go_draw(entry["fid"])
        else:
            self.open_page(1)
        if entry["kind"] == "gone":
            p = self.ws.precincts.getFeature(entry["pfid"]) if entry["pfid"] is not None else None
            if p is not None and p.isValid() and p.hasGeometry():
                self.zoom_to(p.geometry().boundingBox(), self.ws.crs)
                self.ws.precincts.selectByIds([p.id()])
                self.iface.mapCanvas().flashGeometries([p.geometry()], self.ws.crs)
            bar.pushInfo("COMELEC Cagayan QGIS", bar_text(
                f"{entry['prc']} ({entry['brgy']}) is no longer in the POP. Merge its "
                "territory into a neighbour, or delete it."))
        elif entry["kind"] == "todraw":
            bar.pushInfo("COMELEC Cagayan QGIS", bar_text(
                f"{entry['prc']} ({entry['brgy']}): still to draw. Draw it here; a "
                "new precinct takes the next POP number by itself."))
        else:
            bar.pushInfo("COMELEC Cagayan QGIS", bar_text(
                f"{entry['prc']} ({entry['brgy']}) is new in the POP and has no "
                "territory yet. Draw it here by changing the neighbouring territories, or by splitting one "
                "mother precinct: a new precinct takes the next POP number by itself."))

    def _file_sha(self, path):
        """The sha256 of a POP file, read again only when the file changed (the panel refreshes often)."""
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return ""
        if self._pop_sha[:2] != (path, mtime):
            self._pop_sha = (path, mtime, pop_import.file_sha256(path))
        return self._pop_sha[2]

    def _fill_pop_status(self, order=None):
        """Step 3's status line (the POP in this town, and which file it came from while that is still true), and
        Needs your attention at the top of the panel."""
        if not self.ws:
            self._fill_attention()
            self.pop_status.setText("")
            return
        pop, meta, trusted = self._pop_state()
        self._fill_attention(order, (pop, meta, trusted))
        if not pop:
            self.pop_status.setText("No POP in this town yet. Press <b>Check POP file...</b>, then <b>Import POP</b>.")
            return
        rows = [r for no, r in pop.rows.items() if pop_table.MOTHER.match(no) and not r.get("MERGED_INTO")]
        spins = sum(len(precincts.split_list(r.get("SPIN_OFFS"))) for r in rows)
        voters = sum(int(r.get("TOT_RV") or 0) for r in rows)
        line = (f"POP in this town: {len(rows) + spins:,} precincts ({len(rows):,} mother), {voters:,} voters")
        if trusted:   # the file's POP still: as imported, or with merges made since (pop_import.trusted)
            when = ""
            try:
                d = datetime.datetime.fromisoformat(meta.get("pop_loaded_at") or "")
                when = f" ({d.day} {d.strftime('%b %Y')})"
            except ValueError:
                pass
            line += f", from {html_escape(meta['pop_file'])}{when}"
            last = QgsSettings().value("precinct_maker/last_pop", "") or ""
            if last and os.path.basename(last) == meta["pop_file"] and os.path.exists(last) and \
                    meta.get("pop_sha256") and self._file_sha(last) != meta["pop_sha256"]:
                line += ". <b>The file has changed since</b>: press <b>Import POP</b> to see what is new"
        self.pop_status.setText(line + ".")

    def _need_ws(self):
        if not self.ws:
            QMessageBox.information(self, "COMELEC Cagayan QGIS", "Create or open a workspace first (step 1).")
        return self.ws

    def check_pop(self):
        """Check a POP file: no workspace needed (with one open, its town and barangays are checked too). Reads the
        file and the workspace's names only; the map, the POP table and the Undo list stay as they are."""
        self._tip_used(self.pop_tip)
        ws = self.ws
        dlg = PopImportDialog(self, ws.folder if ws else "", ws=ws, check_only=True)
        last = QgsSettings().value("precinct_maker/last_pop", "")
        if last and os.path.exists(last):
            dlg.set_path(last)
        exec_dialog(dlg)
        if dlg.path() and os.path.exists(dlg.path()):
            QgsSettings().setValue("precinct_maker/last_pop", dlg.path())

    def import_pop(self):
        """Import POP: the window checks the file and shows what will change (nothing is written); the button named
        after the action updates the map from the POP as one Undo step (quick.import_pop, with the preview the EO
        saw: a map changed since then is not updated)."""
        if not self._need_ws():
            return
        self._tip_used(self.pop_tip)
        dlg = PopImportDialog(self, self.ws.folder, ws=self.ws)
        last = QgsSettings().value("precinct_maker/last_pop", "")
        if last and os.path.exists(last):
            dlg.set_path(last)  # the file used last time, checked and previewed, ready to import again
        if not exec_dialog(dlg):
            return
        QgsSettings().setValue("precinct_maker/last_pop", dlg.path())
        try:
            with Busy():   # one Undo step: every precinct and the POP as they were (quick.import_pop)
                rep = quick.import_pop(self.ws, dlg.path(), dlg.mapping(), set_order=dlg.use_order.isChecked(),
                                       plan=dlg.plan(), renumbered_ok=dlg.renumbered_ok, partial_ok=dlg.partial_ok,
                                       older_ok=dlg.older_ok)
        except pop_import.PopRefused as exc:   # our own words: the map changed since the preview, another town's POP
            QMessageBox.information(self, "COMELEC Cagayan QGIS", as_written(str(exc)))
            return
        except Exception:  # noqa: BLE001 - rolled back (quick.import_pop); one plain sentence, never Python's text
            unexpected(self)
            self.refresh()
            return
        if rep.get("nothing"):
            self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", bar_text(NOTHING_LINE + (
                f" Step 3 now names {os.path.basename(dlg.path())}." if rep.get("recorded") else "")))
            self.refresh()
            return
        first = rep.get("first_import")
        to_draw = rep.get("to_draw") or {}
        n_new = sum(len(v) for v in to_draw.values())
        decide = [f"{m}. The POP puts this number in another barangay." for m in rep.get("barangay_mismatch") or []] + \
            [f"{m}." for m in rep.get("barangay_not_on_map") or []] + (rep.get("conflicts") or []) + \
            (rep.get("unplaced") or [])   # numbers whose barangay is not on the map: the box's words (review4 Low 6)
        hand, final, gone = rep.get("hand_typed") or [], rep.get("final_changed") or [], rep.get("gone") or []
        html = (f"<h3>{'POP imported' if first else 'POP updated'}</h3><p>{rep['rows']} rows, "
                f"{rep['mother_precincts_in_pop']} mother precincts. <b>{rep['updated_polygons']}</b> precinct "
                "territories updated. No boundary was touched: no precinct was moved, added, deleted or renumbered."
                "</p>")
        if final:
            html += (f"<p><b>Final (locked): the POP's values written ({len(final)})</b>. Their shapes and final marks "
                     "stay; 4 Check does not count this as a change by hand.</p><ul>"
                     + "".join(f"<li>{html_escape(m)}</li>" for m in final) + "</ul>")
        if gone:
            html += (f"<p><b>No longer in the POP ({len(gone)})</b>: listed under Needs your attention at the top of the "
                     "panel until each is merged or deleted.</p><ul>"
                     + "".join(f"<li>{html_escape(m)}</li>" for m in gone) + "</ul>")
        fresh = set(rep.get("pop_new") or ())
        for title, hint, part in (("New in the POP, no territory yet", DRAW_HINT, True),
                                  ("Still to draw", STILL_HINT, False)):
            got = {b: [n for n in nos if (n in fresh) == part] for b, nos in sorted(to_draw.items())}
            got = {b: nos for b, nos in got.items() if nos}
            n = sum(len(v) for v in got.values())
            if n:
                html += (f"<p><b>{title} ({n})</b>: {html_escape(hint)} They are listed under Needs your attention "
                         "until they are drawn.</p><ul>"
                         + "".join(f"<li>{html_escape(b)}: {html_escape(', '.join(nos))}</li>"
                                   for b, nos in got.items()) + "</ul>")
        if decide:
            html += (f"<p><b>Needs your decision ({len(decide)})</b>: nothing was changed for these.</p><ul>"
                     + "".join(f"<li>{html_escape(m)}</li>" for m in decide) + "</ul>")
        if hand:
            html += (f"<p><b>Typed by hand, replaced by the POP ({len(hand)})</b>. Undo brings them back.</p><ul>"
                     + "".join(f"<li>{html_escape(m)}</li>" for m in hand) + "</ul>")
        if rep.get("cluster_kept"):
            html += f"<p>{html_escape(CLUSTER_KEPT_LINE)}</p>"
        if rep.get("renumbered"):
            html += (f"<p><b>This POP looks renumbered</b> in {html_escape(', '.join(rep['renumbered']))}, and you "
                     "chose to update the map from it. Nothing was renumbered on the map.</p>")
        if rep.get("partial"):
            eff = (rep.get("partial_effects") or {}).values()
            where = [t for t, ks in (("No longer in the POP", ("cleared",)), ("Needs your decision",
                                                                             tuple(pop_import.KEPT_WHY)))
                     if any(e.get(k) for e in eff for k in ks)] or ["No longer in the POP"]
            html += (f"<p><b>{html_escape(pop_import.partial_words(rep['partial']))}</b> You chose to update the map "
                     f"from it: the precincts drawn there are listed above, under {' and '.join(where)}.</p>")
        kept = rep.get("merges_kept") or 0
        if kept:
            html += (f"<p>Kept {kept} merged number{'s' if kept != 1 else ''} as merged "
                     f"({html_escape(', '.join(rep['merges_kept_list']))}): their voters stay counted in the precinct "
                     "they were merged into.</p>")
        if rep.get("merges_dropped"):
            html += ("<p>These merged numbers count as POP precincts again, with the POP's voters:</p><ul>"
                     + "".join(f"<li>{html_escape(m)}</li>" for m in rep["merges_dropped"]) + "</ul>")
        if rep.get("vc_changed"):
            n = len(rep["vc_changed"])
            html += (f"<p>Voting center changed to the POP's for {n} precinct{'s' if n != 1 else ''} (the POP is the "
                     "official record).</p>")
        if rep.get("app_precincts"):
            html += (f"<p>{len(rep['app_precincts'])} APP precincts (Accessible Polling Places) need no territory of "
                     "their own.</p>")
        if rep["skipped_values"]:
            html += "<p>Not recognized as precinct numbers: " + html_escape(", ".join(rep["skipped_values"])) + "</p>"
        html += ("<p>Undo (at the top of the panel) reverses this import: every precinct, the POP and the final marks "
                 "as they were.</p>")
        exec_dialog(ReportDialog("COMELEC Cagayan QGIS - POP import", html, self))
        if rep.get("undo_id") is not None:
            n = rep["updated_polygons"]
            msg = (f"{'POP imported' if first else 'POP updated'}: {n} precinct{'s' if n != 1 else ''} "
                   f"{'filled' if first else 'changed'}")
            if n_new:
                names = sorted(to_draw)
                k = len(fresh)   # new against the earlier POP; the others are still to draw (beta9 round 4)
                what = ", ".join(([f"{k} new precinct{'s' if k != 1 else ''} to draw"] if k else [])
                                 + ([f"{n_new - k} still to draw"] if n_new - k else []))
                msg += f", {what} ({', '.join(names[:3])}{' ...' if len(names) > 3 else ''})"
            msg += "."
            if gone:
                msg += f" {len(gone)} no longer in the POP."
            if decide:
                msg += f" {len(decide)} need{'s' if len(decide) == 1 else ''} your decision."
            msg += " No boundary was touched."
            self._push_done({"message": msg, "undo_id": rep["undo_id"], "new_issues": []})
        self.refresh()

    def renumber(self):
        """Renumber precincts. With a POP, the POP kept in the workspace is renumbered too, both are saved at once and
        the panel's one Undo takes both back (quick.renumber_all); it waits until every POP precinct is drawn.
        Without a POP, the new numbers are unsaved edits: Save on the yellow line keeps them, Undo takes them back."""
        if not self._need_ws():
            return
        pop = pop_table.load(self.ws.gpkg)
        if pop:
            why = quick.renumber_blocked(self.ws, pop)
            if why:
                choices = undrawn_choices(self.ws, pop)
                # A deleted precinct is rare; many missing means the drawing is not finished: then only the reason,
                # never an invitation to merge precincts that are still to draw
                if not choices or len(precincts.pop_undrawn(self.ws, pop)) > UNDRAWN_OFFER_MAX:
                    QMessageBox.information(self, "COMELEC Cagayan QGIS", as_written(why))
                    return
                box = QMessageBox(self)
                box.setWindowTitle("COMELEC Cagayan QGIS")
                box.setIcon(QMessageBox.Icon.Information)
                box.setText(why)
                plain_box(box)   # it names precincts from the POP
                merge = box.addButton("Merge a precinct that is not drawn...", QMessageBox.ButtonRole.ActionRole)
                box.addButton(QMessageBox.StandardButton.Ok)
                box.setEscapeButton(QMessageBox.StandardButton.Ok)
                exec_dialog(box)
                if box.clickedButton() is merge:
                    self.merge_undrawn(choices)
                return
            if QMessageBox.question(
                    self, "COMELEC Cagayan QGIS",
                    "This workspace numbers precincts from the POP: each barangay keeps its POP numbers.\n\n"
                    "Renumber only when the number of precincts differs from the POP (new or dissolved precincts). "
                    "Continue?") != QMessageBox.StandardButton.Yes:
                return
        plan = precincts.propose_renumbering(self.ws)
        if not plan:
            QMessageBox.information(self, "COMELEC Cagayan QGIS", "There are no precincts to number yet.")
            return
        note = ("The POP kept in this workspace follows the new numbers. Both are saved at once; Undo (at the top of "
                "the panel) puts the old numbers back." if pop else "")
        if not exec_dialog(RenumberDialog(plan, self, note)):
            return
        if pop:
            try:
                with Busy():
                    r = quick.renumber_all(self.ws, plan, source="button")
            except (ValueError, RuntimeError) as exc:
                QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(str(exc)))
                return
            except Exception:  # noqa: BLE001 - renumber_all has put the town back as it was: say so plainly
                unexpected(self)
                return
            self._push_done(r)
            self.iface.mapCanvas().refresh()
        else:
            n = precincts.apply_renumbering(self.ws, plan)
            self.iface.messageBar().pushSuccess(
                "COMELEC Cagayan QGIS", bar_text(
                    f"{n} precincts renumbered. Review them, then press Save on the yellow line."))
        self.refresh()

    def merge_undrawn(self, choices=None):
        """From Renumber's refusal: merge a POP precinct whose territory was deleted into the precinct that took its
        land (its POP voters join it). Shown first and asked once, like every merge; one Undo step."""
        if not self._need_ws():
            return
        choices = undrawn_choices(self.ws) if choices is None else choices
        if not choices:
            return
        dlg = UndrawnMergeDialog(choices, self)
        if not exec_dialog(dlg):
            return
        gone, into = dlg.chosen()
        plan = quick.plan_for(self.ws, "merge", precincts=[gone, into], keep=into)
        if not plan.ok:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(plan.error))
            return
        if self._confirm(plan) == "do":
            self._run_plan(plan)

    def totals(self):
        if not self._need_ws():
            return
        with Busy():
            precincts.recompute_totals(self.ws)
        self.refresh()
        self.iface.messageBar().pushSuccess("COMELEC Cagayan QGIS", "Totals updated (TOT_PRC, TOT_M_PRC, TOT_D_PRC, TOT_RV ...).")

    def _fill_summary(self):
        rows, order = [], []
        if self.ws:
            order = precincts.barangay_order(self.ws)
            for b in order:
                rows.append((b.id(), (str(b["BRGY"] or ""), b["TOT_M_PRC"], b["TOT_D_PRC"], b["TOT_RV"])))
        self.summary.setRowCount(len(rows))
        for r, (fid, vals) in enumerate(rows):
            for c, val in enumerate(vals):
                it = QTableWidgetItem("" if val in (None, "") or str(val) == "NULL" else str(val))
                if c == 0:
                    it.setData(Qt.ItemDataRole.UserRole, fid)   # the double-click goes to this barangay
                    it.setToolTip(as_written(f"{val}. Double-click to draw in it (step 2)."))
                self.summary.setItem(r, c, it)
        self.summary.fit()
        self._fill_pop_status(order)

    # ------------------------------------------------------------------ tab 4: check
    def _check_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.addWidget(_wrap("Check the map against the rules before printing. Every finding shows its legal basis. "
                          "Double-click a finding to go to it on the map."))
        v.addWidget(self._help_link("check"))
        f = QFormLayout()
        self.max_voters = QSpinBox()
        self.max_voters.setRange(0, 5000)
        self.max_voters.setValue(200)
        self.max_voters.setToolTip("RA 8189 s.6: no more than 200 voters per established precinct")
        f.addRow("Max voters per established precinct", self.max_voters)
        self.max_cp = QSpinBox()
        self.max_cp.setRange(0, 10000)
        self.max_cp.setSpecialValueText("not checked")
        self.max_cp.setToolTip("Set the limit from the clustering resolution of the coming election")
        f.addRow("Max voters per clustered precinct", self.max_cp)
        self.tol = QSpinBox()
        self.tol.setRange(0, 10000)
        self.tol.setValue(25)
        self.tol.setSuffix(" m²")
        f.addRow("Ignore gaps/slivers smaller than", self.tol)
        # QGIS's own coverage check (item #4): thin gaps and slivers along shared boundaries, by their width
        self.gap_width = QDoubleSpinBox()
        self.gap_width.setRange(0.1, 10.0)
        self.gap_width.setDecimals(1)
        self.gap_width.setSingleStep(0.5)
        self.gap_width.setValue(validate.GAP_WIDTH_M)
        self.gap_width.setSuffix(" m")
        self.gap_width.setAccessibleName("Hairline gap width")
        self.gap_width.setToolTip("Thin gaps and slivers along the boundary between two precincts, the leftovers of "
                                  "hand edits. Each one is a finding that zooms to the exact spot.")
        self.gap_width_label = QLabel("Find hairline gaps along boundaries narrower than")
        f.addRow(self.gap_width_label, self.gap_width)
        self._show_gap_width()
        self.list_unmapped = WrapCheckBox("List every barangay that has no precinct yet")
        self.list_unmapped.setToolTip("Leave off while mapping is in progress; turn on for the final check")
        f.addRow(self.list_unmapped)
        v.addLayout(f)
        v.addWidget(Reflow([(_button("Run checks", self.run_checks), False),
                            (_button("Save report (HTML)", self.save_report), False)]))
        self.cards = QLabel()
        v.addWidget(self.cards)
        self.results = CheckList(0, 4)
        self.results.setHorizontalHeaderLabels(["Severity", "Barangay", "Precinct", "Finding"])
        self.results.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.results.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        hh = self.results.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.results.verticalHeader().setVisible(False)
        self.results.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.results.cellDoubleClicked.connect(self._goto_issue)
        v.addWidget(self.results, 1)
        return w

    def _show_gap_width(self):
        """Step 4's hairline-gap box only where QGIS has the coverage check behind it: not on QGIS 3.34, where the
        report says it was not checked. Asked again when step 4 is shown, as Processing may come after the panel."""
        has = validate.coverage_algorithm() is not None
        self.gap_width.setVisible(has)
        self.gap_width_label.setVisible(has)

    def _check_settings(self):
        return {"max_voters": self.max_voters.value(), "max_cp_voters": self.max_cp.value(),
                "gap_width_m": self.gap_width.value()}

    def run_checks(self):
        if not self._need_ws():
            return
        try:
            with Busy():
                precincts.recompute_totals(self.ws)
                self.issues = validate.run_checks(self.ws, max_voters=self.max_voters.value(),
                                                  max_cp_voters=self.max_cp.value(), gap_tol_m2=self.tol.value(),
                                                  outside_tol_m2=self.tol.value(),
                                                  list_unmapped=self.list_unmapped.isChecked(),
                                                  gap_width_m=self.gap_width.value())
                validate.issues_layer(self.ws, self.issues)
        except Exception as exc:  # noqa: BLE001 - report, never a Python error box
            QMessageBox.critical(self, "COMELEC Cagayan QGIS", as_written(f"The checks stopped:\n{exc}"))
            return
        s = validate.summary(self.issues)
        self.cards.setText(f"<b style='color:#c62828'>{s['Error']} errors</b> &nbsp; "
                           f"<b style='color:#ef6c00'>{s['Warning']} warnings</b> &nbsp; "
                           f"<span style='color:#1565c0'>{s['Info']} notes</span>"
                           + ("" if self.issues else " &nbsp; The map passes every check."))
        self.results.setRowCount(len(self.issues))
        for r, i in enumerate(self.issues):
            for c, val in enumerate((i.severity, i.brgy, i.precinct, i.message)):
                it = QTableWidgetItem(val or "")
                it.setToolTip(as_written(f"{i.message}\n\nBasis: {i.reference}"))
                if c == 0:
                    it.setForeground(validate.SEVERITY_COLORS[i.severity])
                    f = QFont()
                    f.setBold(True)
                    it.setFont(f)
                elif c == 3:
                    it.setData(Qt.ItemDataRole.UserRole, it.text())
                self.results.setItem(r, c, it)
        self.results.fit()
        self.refresh()

    def _goto_issue(self, row, _col):
        if not self.ws or row >= len(self.issues):
            return
        self._show_geometry(self.issues[row].geometry)

    def _show_geometry(self, g):
        """Zoom to a place on the map and flash it: the one Show me where of every check window."""
        if not self.ws or g is None or g.isEmpty():
            return
        rect = g.boundingBox()
        if rect.width() == 0:
            rect.grow(0.002)
        elif rect.width() < 0.0005 and rect.height() < 0.0005:   # a short hairline gap: show some land around it
            c = rect.center()
            rect = QgsRectangle(c.x() - 0.00025, c.y() - 0.00025, c.x() + 0.00025, c.y() + 0.00025)
        self.zoom_to(rect, self.ws.crs)
        self.iface.mapCanvas().flashGeometries([g], self.ws.crs)

    def save_report(self):
        if not self._need_ws():
            return
        if not self.issues:
            self.run_checks()
        path = os.path.join(self.ws.folder, f"{workspace.safe_name(self.ws.citymun)}_check_report.html")
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(validate.html_report(self.ws, self.issues, self._check_settings()))
        except OSError as exc:
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", as_written(f"Could not save the report:\n{exc}"))
            return
        self.iface.messageBar().pushSuccess("COMELEC Cagayan QGIS", bar_text(f"Report saved: {path}"))
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    # ------------------------------------------------------------------ tab 5: maps
    def _maps_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.addWidget(_wrap("Make the <b>barangay atlas</b>: one PDF with a page for each barangay, with its map, "
                          "precinct table, voting centers and signing lines."))
        v.addWidget(self._help_link("maps"))
        self.atlas_tip = Tip("atlas")
        v.addWidget(self.atlas_tip)
        v.addWidget(self._atlas_box())
        g = QGroupBox("Names on the map")
        f = QFormLayout(g)
        f.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.sets = {}
        # titles only (question 3): each page prints the title over a line to sign by hand, never a typed name
        for key, label, ph, tip in (
                ("eo_title", "Prepared by", "Election Officer", "The title printed under the first signing line"),
                ("pes_title", "Noted by", "Provincial Election Supervisor",
                 "The title printed under the second signing line"),
                ("office_address", "Office address", "Office of the Election Officer, ...", ""),
                ("data_sources", "Data sources", "COMELEC POP 2025; LGU barangay boundaries; ...", "")):
            le = QLineEdit()
            le.setPlaceholderText(ph)
            le.setAccessibleName(label)
            if tip:
                le.setToolTip(tip)
            self.sets[key] = le
            f.addRow(label, le)
        f.addRow(_wrap("Titles only: each page has a line to sign by hand. No name is printed (the PES's rule)."))
        self.logo = QgsFileWidget()
        self.logo.setFilter("Images (*.png *.jpg *.svg)")
        f.addRow("Logo (optional)", self.logo)
        v.addWidget(g)

        # the layouts of 1.2 move, unchanged, into a folded group (feature plan, section 4): the atlas comes first
        # (the plan's "Other maps and layouts (for experts)" did not fit a 306 px panel: a group title never wraps)
        exp = self._group("maps_experts", "Other maps (for experts)", fold_when_drawn=True)
        ev = QVBoxLayout(exp.inner)
        ev.setContentsMargins(4, 4, 4, 4)
        ev.addWidget(_wrap("Make the print layouts. They stay editable in <i>Project › Layout Manager</i>, so you "
                           "can still adjust them by hand as taught in Chapter 7 of the manual."))
        g2 = QGroupBox("Layouts")
        f = QFormLayout(g2)
        f.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)   # in the folded group: label above its list when narrow
        self.mk = {k: WrapCheckBox(t) for k, t in (("barangay", "Barangay precinct maps (one per barangay)"),
                                               ("brgymap", "Chapter 7 barangay maps (one per barangay)"),
                                               ("precinct", "Precinct door maps (one per precinct)"),
                                               ("overview", "City/municipal precinct map"))}
        for key, cb in self.mk.items():
            cb.setChecked(key != "brgymap")   # the manual's barangay map is extra: tick it when you need it
            f.addRow(cb)
        self.mk["brgymap"].setToolTip("The atlas built by hand in Chapter 7 of the COMELEC QGIS Manual: 'BARANGAY MAP "
                                      "OF ...', the barangay outlined in orange and its neighbours in grey, roads, "
                                      "voting centers, a coordinate grid, north arrow, scale bar, legend and location "
                                      "map. Every barangay gets a page, with or without precincts")
        self.paper = QComboBox()
        self.paper.addItems(list(layouts.PAPERS))
        self.paper.setCurrentText("A3")
        f.addRow("Barangay map paper", self.paper)
        self.paper_brgymap = QComboBox()
        self.paper_brgymap.addItems(list(layouts.PAPERS))
        self.paper_brgymap.setCurrentText("A2")   # the manual: A2 landscape
        self.paper_brgymap.setAccessibleName("Chapter 7 map paper")
        f.addRow("Chapter 7 map paper", self.paper_brgymap)
        self.paper_overview = QComboBox()
        self.paper_overview.addItems(list(layouts.PAPERS))
        self.paper_overview.setCurrentText("A2")
        f.addRow("City/municipal map paper", self.paper_overview)
        # "Show the basemap under the precincts" (with_base) is in the atlas box and applies to these maps too
        self.only_done = WrapCheckBox("Only barangays that already have precincts")
        self.only_done.setChecked(True)
        f.addRow(self.only_done)
        self.only_one = WrapCheckBox("Only the barangay chosen in 2 Draw")
        self.only_one.setToolTip("Barangay maps and door maps of that one barangay only: quick to print again after "
                                 "a change. The city/municipal map is always the whole area")
        self.only_one.setEnabled(False)
        f.addRow(self.only_one)
        ev.addWidget(g2)
        ev.addWidget(Reflow([(_button("Create layouts", self.make_layouts), False),
                             (_button("Open layout designer", self.open_designer), False),
                             (_button("Export PDFs", self.export_pdfs), True)]))
        v.addWidget(exp)
        exp.follow(False)    # as the EO left it; folding by the work waits for a workspace (refresh)
        v.addStretch(1)
        return w

    # ------------------------------------------------------------------ step 5: the barangay atlas (1.3.0-beta7)
    def _atlas_box(self):
        g = QGroupBox("Barangay atlas")
        f = QFormLayout(g)
        f.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.atlas_map = QComboBox()
        self.atlas_map.addItem(atlas.MAP_TITLE, "precinct")
        self.atlas_map.addItem(f"{atlas.MAPS['ch7']} (as in the manual)", "ch7")
        self.atlas_map.setAccessibleName("Map for the atlas")
        self.atlas_map.setToolTip("The map printed on every page: the Barangay precinct map (the precincts with their "
                                  "numbers and table), or the GIS manual's Chapter 7 barangay map (the barangay, its "
                                  "roads and voting centers, no precincts; every barangay gets a page)")
        self.atlas_map.currentIndexChanged.connect(self._atlas_map_chosen)
        f.addRow("Map", self.atlas_map)
        self.atlas_where = QComboBox()
        self.atlas_where.setAccessibleName("Barangays in the atlas")
        self.atlas_where.setToolTip("All barangays, one, or several. On the precinct map, barangays with no precincts "
                                    "drawn yet get no page")
        self.atlas_where.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.atlas_where.setMinimumContentsLength(12)
        self.atlas_where.activated.connect(self._atlas_where_chosen)
        self.atlas_some, self._atlas_where_prev = [], 0
        f.addRow("Where", self.atlas_where)
        self.atlas_paper = QComboBox()
        for paper in layouts.PAPERS:
            self.atlas_paper.addItem("A3 (recommended)" if paper == "A3" else paper, paper)
        self.atlas_paper.setCurrentIndex(self.atlas_paper.findData("A3"))
        self.atlas_paper.setAccessibleName("Atlas paper")
        f.addRow("Paper", self.atlas_paper)
        self.with_base = WrapCheckBox("Show the basemap under the precincts")
        self.with_base.setChecked(True)
        self.with_base.setToolTip("The basemap of step 2 (satellite or street map) under the precincts. It needs the "
                                  "internet while the atlas is made")
        f.addRow(self.with_base)
        self.atlas_each = WrapCheckBox("Also one PDF for each barangay")
        self.atlas_each.setToolTip("Besides the atlas, one PDF per barangay in a folder of its own (for sending one "
                                   "barangay's map)")
        f.addRow(self.atlas_each)
        self.atlas_check_btn = _button("Check first", self.check_atlas,
                                       "List what each page would get wrong or leave empty, in a window beside the "
                                       "map. Changes no precinct and no POP (only the barangay totals are brought up "
                                       "to date)")
        self.atlas_make_btn = _button("Make the atlas", self.make_atlas,
                                      "Make one PDF with a page for each barangay chosen under Where, in the town "
                                      "folder's maps\\atlas. It checks first, and asks before a page is marked DRAFT. "
                                      "Your map and any expert layout are not changed")
        self.atlas_check_btn.setAccessibleName("Check first")
        self.atlas_make_btn.setAccessibleName("Make the atlas")
        f.addRow(Reflow([(self.atlas_check_btn, False), (self.atlas_make_btn, False)]))
        self.atlas_status = QLabel("")
        self.atlas_status.setWordWrap(True)
        self.atlas_status.setAccessibleName("Atlas status")
        f.addRow(self.atlas_status)
        self.atlas_plan, self.atlas_check_window, self._atlas_checked = None, None, None
        for sig in (self.atlas_paper.currentIndexChanged, self.atlas_where.currentIndexChanged, self.with_base.toggled,
                    self.atlas_map.currentIndexChanged):
            sig.connect(self._atlas_stale_check)
        return g

    def _atlas_map_chosen(self, _index=None):
        """The map changed: the paper recommended for it is marked and chosen (A3 for the precinct map, A2 for the
        Chapter 7 map, as in the manual), and the Where list counts its pages."""
        want = atlas.PAPER_FOR[self.atlas_map.currentData() or "precinct"]
        for i in range(self.atlas_paper.count()):
            paper = self.atlas_paper.itemData(i)
            self.atlas_paper.setItemText(i, f"{paper} (recommended)" if paper == want else paper)
        self.atlas_paper.setCurrentIndex(self.atlas_paper.findData(want))
        self._fill_atlas_scope()

    def _fill_atlas_scope(self):
        """The Where list (called from refresh): All barangays (n), each barangay with its precinct count in POP order,
        the several chosen, and Choose several barangays... The selection stays where the EO left it."""
        rows = atlas.barangays(self.ws) if self.ws else []
        ch7 = (self.atlas_map.currentData() or "precinct") == "ch7"
        n = len(rows) if ch7 else sum(1 for r in rows if r["precincts"])
        keys = {r["key"] for r in rows}
        self.atlas_some = [k for k in self.atlas_some if k in keys]
        items = [(f"All barangays ({n})", "all:")]
        if self.atlas_some:
            items.append((f"Several: {len(self.atlas_some)} barangays", "some:"))
        for r in rows:
            k = r["precincts"]
            items.append((f"{r['name']}: " + (f"{k} precinct{'s' if k != 1 else ''}" if k else "no precincts drawn yet"),
                          "one:" + r["key"]))
        items.append(("Choose several barangays...", "pick:"))
        if [(t, d) for t, d in items] == [(self.atlas_where.itemText(i), self.atlas_where.itemData(i))
                                          for i in range(self.atlas_where.count())]:
            return
        cur = self.atlas_where.currentData()
        self.atlas_where.blockSignals(True)
        self.atlas_where.clear()
        for text, data in items:
            self.atlas_where.addItem(text, data)
        i = self.atlas_where.findData(cur) if cur and cur != "pick:" else -1
        self.atlas_where.setCurrentIndex(max(i, 0))
        self._atlas_where_prev = self.atlas_where.currentIndex()
        self.atlas_where.blockSignals(False)

    def _atlas_where_chosen(self, index):
        data = self.atlas_where.itemData(index)
        if data != "pick:":
            self._atlas_where_prev = index
            return
        dlg = ChooseBarangaysDialog(atlas.barangays(self.ws) if self.ws else [], self.atlas_some, self)
        if exec_dialog(dlg) and dlg.keys():
            self.atlas_some = dlg.keys()
            self._fill_atlas_scope()
            self.atlas_where.setCurrentIndex(self.atlas_where.findData("some:"))
            self._atlas_where_prev = self.atlas_where.currentIndex()
        else:
            self.atlas_where.setCurrentIndex(min(self._atlas_where_prev, self.atlas_where.count() - 1))

    def _atlas_scope(self):
        kind, _sep, key = (self.atlas_where.currentData() or "all:").partition(":")
        if kind == "one":
            return "one", [key]
        if kind == "some":
            return "some", list(self.atlas_some)
        return "all", []

    def atlas_settings(self):
        s = self.map_settings()
        s["atlas_map"] = self.atlas_map.currentData() or "precinct"
        s["paper"] = self.atlas_paper.currentData() or atlas.PAPER_FOR[s["atlas_map"]]
        return s

    # ---- Check first (feature b, phase 2)
    def _atlas_stamp(self):
        """What a check depends on: the scope, the paper, the basemap and logo, and the map (the workspace file's time
        and its layers' edits). When it changes, the status line turns grey: Make the atlas checks again anyway."""
        ws = self.ws
        if not ws:
            return None
        times = tuple(os.path.getmtime(p) if os.path.exists(p) else 0 for p in (ws.gpkg, ws.gpkg + "-wal"))
        edits = tuple((lyr.featureCount(), lyr.undoStack().index() if lyr.undoStack() else 0, lyr.isModified())
                      for lyr in ws.layers.values() if lyr is not None)
        s = self.atlas_settings()
        return repr((ws.gpkg, self._atlas_scope(), s.get("atlas_map"), s.get("paper"), s.get("basemap"),
                     s.get("logo_path"), times, edits))

    def _atlas_mark(self, text):
        """The status line after a check or a make; it stays until the map, the scope or the settings change."""
        self.atlas_status.setStyleSheet("")
        self.atlas_status.setText(as_written(text))
        self._atlas_checked = self._atlas_stamp()

    def _atlas_stale_check(self, *_):
        if self._atlas_checked is not None and self._atlas_stamp() != self._atlas_checked:
            self._atlas_checked = None
            self.atlas_status.setStyleSheet("QLabel { color: #808080; }")
            self.atlas_status.setText("Out of date: press Check first again.")

    def _atlas_plan(self):
        """Check first's plan of the step 5 box as it is now (atlas.plan_atlas: the totals are refreshed, nothing else
        is written). The basemap probe can wait up to 5 s for a tile, so the mouse shows it is busy."""
        kind, keys = self._atlas_scope()
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            plan = atlas.plan_atlas(self.ws, self.atlas_settings(), kind, keys)
        finally:
            QApplication.restoreOverrideCursor()
        self.atlas_plan = plan
        self._atlas_mark(f"Checked {time.strftime('%H:%M')}: {plan.status()}")
        win = self.atlas_check_window             # an open check window shows the newest check (Make checks too)
        if win is not None and not sip.isdeleted(win) and win.isVisible() and win.plan is not plan:
            win.set_plan(plan)
        return plan

    def check_atlas(self, plan=None):
        """Check first: the window beside the map (not modal) with every row; the panel shows only the counts."""
        if not self._need_ws():
            return None
        self._save_settings()
        self._tip_used(self.atlas_tip)
        win = self.atlas_check_window
        if win is None or sip.isdeleted(win):
            win = AtlasCheckDialog(self, run_check=self._atlas_plan, on_show=self._atlas_goto,
                                   on_action=lambda _w: self.make_atlas(), on_basemap=self._atlas_no_base)
            self.atlas_check_window = win
        if plan is None:
            win.refresh()
        else:
            win.set_plan(plan)
        win.show()
        win.raise_()
        win.activateWindow()
        return win

    def _atlas_goto(self, finding):
        """Show me where of the check window: the precinct, voting center or barangay of the row."""
        self._show_geometry(getattr(finding, "geometry", None))

    def _atlas_no_base(self, leave_out):
        """'Leave the basemap out of this atlas' in the check window: the step 5 tick, so the EO sees it."""
        self.with_base.setChecked(not leave_out)

    def make_atlas(self):
        """Make the atlas: check first (the same plan_atlas); when a page has a FIX FIRST row, ask: Go and fix it (the
        check window opens), Leave it out, or Make it marked DRAFT. Then print, with Stop."""
        if not self._need_ws():
            return None
        self._save_settings()
        self._tip_used(self.atlas_tip)
        kind, keys = self._atlas_scope()
        s = self.atlas_settings()
        plan = self._atlas_plan()
        if plan.blocked_text:
            QMessageBox.information(self, "Barangay atlas", as_written(plan.blocked_text))
            return None
        mode = "clean"
        if plan.fix_pages():
            mode = atlas_question(self, plan)
            if mode == "fix":
                self.check_atlas(plan)
                return None
        base_ok = plan.basemap_ok                 # the tile was just tried: Make does not wait for it a second time
        fb = QgsFeedback()
        dlg = QProgressDialog(self)
        dlg.setWindowTitle("Making the atlas")
        dlg.setCancelButtonText("Stop")
        dlg.setRange(0, 100)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.canceled.connect(fb.cancel)
        head = f"{self.ws.citymun} - {atlas.MAPS[plan.map]}, {s['paper']}."
        dlg.setLabelText(as_written(f"{head}\nGetting the pages ready..."))
        dlg.show()
        QApplication.processEvents()
        t0 = time.time()

        def on_page(i, n, name):
            pct, spent = fb.progress(), time.time() - t0
            left = ""
            if pct >= 5:
                rest = spent * (100 - pct) / pct
                left = ("Less than a minute left." if rest < 45 else "About 1 minute left." if rest < 90
                        else f"About {round(rest / 60)} minutes left.")
            dlg.setLabelText(as_written(f"{head}\nBarangay {i} of {n}: {name}\n{left}"))
            QApplication.processEvents()

        def progressed(pct):
            dlg.setValue(int(pct))
            QApplication.processEvents()
        fb.progressChanged.connect(progressed)
        try:
            res = atlas.make_atlas(self.ws, s, kind, keys, mode=mode, per_barangay=self.atlas_each.isChecked(),
                                   feedback=fb, on_page=on_page, probe=lambda _p, _w: base_ok)
        except atlas.AtlasStopped as exc:
            dlg.close()
            self._atlas_mark(f"Stopped at {time.strftime('%H:%M')}: no file was saved.")
            QMessageBox.information(self, "Atlas stopped", as_written(
                f"Stopped at barangay {exc.done} of {exc.total}. No file was saved and your map is unchanged. Press "
                "Make the atlas to start again."))
            return None
        except atlas.AtlasError as exc:
            dlg.close()
            QMessageBox.information(self, "Barangay atlas", as_written(str(exc)))
            return None
        finally:
            dlg.close()
        try:                                     # Send back (1.4.0) tells an atlas older than the last change
            returns.note_atlas(self.ws, res.path)
        except Exception:  # noqa: BLE001 - a record never stops the atlas
            QgsMessageLog.logMessage(log_text(traceback.format_exc()), LOG_TAG, Qgis.MessageLevel.Warning)
        # no file name here: a name has no spaces to wrap at, and would widen the panel (the done window shows it)
        draft = f", {len(res.draft_names)} marked DRAFT" if res.draft_names else ""
        self._atlas_mark(f"Made at {time.strftime('%H:%M')}: {res.pages} page{'s' if res.pages != 1 else ''}{draft}, "
                         f"saved in {os.path.join('maps', 'atlas')}.")
        done = AtlasDoneDialog(res, self.ws.folder, self)
        done.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        done.show()
        self.atlas_done_window = done
        return res

    def map_settings(self):
        s = {k: le.text().strip() for k, le in self.sets.items()}
        s["logo_path"] = self.logo.filePath()
        s.update(paper=self.paper.currentText(), overview_paper=self.paper_overview.currentText(),
                 brgymap_paper=self.paper_brgymap.currentText(), precinct_paper="A4",
                 basemap=self.with_base.isChecked(), only_with_precincts=self.only_done.isChecked(),
                 only_brgy=self._only_brgy_key() if self.only_one.isChecked() else "")
        return s

    def _only_brgy_key(self):
        """The barangay chosen in 2 Draw, as the maps' atlases match it: its PSGC code, else its name."""
        if not self.ws or self.brgy.currentData() is None:
            return ""
        f = self.ws.barangays.getFeature(self.brgy.currentData())
        return precincts._txt(f["BRGY_CODE"]) or precincts._txt(f["BRGY"])

    def _only_one_text(self):
        name = ""
        if self.ws and self.brgy.currentData() is not None:
            name = precincts._txt(self.ws.barangays.getFeature(self.brgy.currentData())["BRGY"])
        self.only_one.setText(f"Only {name} (chosen in 2 Draw)" if name else "Only the barangay chosen in 2 Draw")
        self.only_one.setEnabled(bool(name))

    def _save_settings(self):
        prj, qs = QgsProject.instance(), QgsSettings()
        s = self.map_settings()
        for key in SETTING_KEYS:
            prj.writeEntry("precinct_maker", key, s.get(key, ""))
            if s.get(key):
                qs.setValue(f"precinct_maker/{key}", s[key])

    def _load_settings(self):
        prj, qs = QgsProject.instance(), QgsSettings()
        for key in SETTING_KEYS:
            val, ok = prj.readEntry("precinct_maker", key, "")
            val = val if ok and val else qs.value(f"precinct_maker/{key}", "")
            if key == "logo_path":
                self.logo.setFilePath(val or "")
            elif key in self.sets:
                self.sets[key].setText(val or "")

    def make_layouts(self):
        if not self._need_ws():
            return
        which = [k for k, cb in self.mk.items() if cb.isChecked()]
        if not which:
            QMessageBox.information(self, "COMELEC Cagayan QGIS", "Tick at least one kind of map under Layouts.")
            return False
        self._save_settings()
        try:
            with Busy():
                self.made = layouts.build_all(self.ws, self.map_settings(), which)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "COMELEC Cagayan QGIS", as_written(f"Could not create the layouts:\n{exc}"))
            return False
        self.iface.messageBar().pushSuccess(
            "COMELEC Cagayan QGIS", bar_text(
                f"{len(self.made)} layout(s) created. Open the designer to preview, or export PDFs."))
        return True

    def open_designer(self):
        if not self._need_ws():
            return
        mgr = QgsProject.instance().layoutManager()

        def first():   # the first ticked kind that exists, else any of the add-on's layouts
            keys = [k for k, cb in self.mk.items() if cb.isChecked()] + list(layouts.NAMES)
            return next((mgr.layoutByName(layouts.NAMES[k]) for k in keys if mgr.layoutByName(layouts.NAMES[k])), None)
        lay = first()
        if lay is None:
            if not self.make_layouts():
                return
            lay = first()
        if lay is not None:
            self.iface.openLayoutDesigner(lay)

    def export_pdfs(self):
        if not self._need_ws():
            return
        if not self.make_layouts():
            return
        out = os.path.join(self.ws.folder, "maps")
        done, empty = [], []
        mgr = QgsProject.instance().layoutManager()
        try:
            with Busy():
                for key in [k for k, cb in self.mk.items() if cb.isChecked()]:
                    lay = mgr.layoutByName(layouts.NAMES[key])
                    if lay.atlas().enabled() and lay.atlas().updateFeatures() == 0:
                        empty.append(key)  # an atlas with no pages: nothing drawn yet for these maps
                        continue
                    files = layouts.export_layout(lay, os.path.join(out, key))
                    done.append(f"{len(files)} {key} map(s)")
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "COMELEC Cagayan QGIS", as_written(f"Export stopped:\n{exc}"))
            return
        if not done:
            if self.only_one.isChecked() and self.only_one.isEnabled():
                why = ("the barangay chosen in 2 Draw has no precincts yet. Draw them first, or untick 'Only ... "
                       "(chosen in 2 Draw)'.")
            else:
                why = ("no barangay has precincts. Draw precincts first (step 2), or untick 'Only barangays that "
                       "already have precincts'.")
            QMessageBox.information(self, "COMELEC Cagayan QGIS", as_written("Nothing to export yet: " + why))
            return
        skipped = f" (no {' or '.join(empty)} maps yet: no precincts drawn)" if empty else ""
        self.iface.messageBar().pushSuccess("COMELEC Cagayan QGIS", bar_text(
            "Exported " + ", ".join(done) + f" to {out}{skipped}"))
        QDesktopServices.openUrl(QUrl.fromLocalFile(out))

    # ------------------------------------------------------------------ guide
    def _guide_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.addWidget(Reflow([
            (_button("What's new", lambda: self.show_whats_new(force=True),
                     "What changed in this version of the add-on"), False),
            (_button("Show the tips again", self.show_tips_again,
                     "Show the short tips about the new features again, e.g. before a training or a trial"), False)]))
        self.guide = QTextBrowser()
        self.guide.setOpenExternalLinks(True)
        self.guide.setStyleSheet("QTextBrowser { background: #ffffff; color: #1b1b1b; }")
        self.guide.setSource(QUrl.fromLocalFile(HELP))
        v.addWidget(self.guide, 1)
        return w

    # ------------------------------------------------------------------ teach in place (Part 3A, 10)
    def hideEvent(self, event):  # noqa: N802 - Qt override
        super().hideEvent(event)
        self._h_key.setEnabled(not self.isHidden())        # closed; not only behind another panel's tab

    def showEvent(self, event):  # noqa: N802 - Qt override
        super().showEvent(event)
        self._h_key.setEnabled(True)
        if not getattr(self, "_whats_new_checked", False):   # once per QGIS session, after the panel is up
            self._whats_new_checked = True
            QTimer.singleShot(0, self._whats_new_once)

    def _whats_new_once(self):
        shown = None
        try:
            shown = self.show_whats_new()
        except Exception:  # noqa: BLE001 - a welcome must never break the panel
            QgsMessageLog.logMessage(log_text(traceback.format_exc()), LOG_TAG, Qgis.MessageLevel.Warning)
        if shown is None:   # one window at a time: after an update, What's new first (it names Start a town)
            try:
                self._start_wizard_once()
            except Exception:  # noqa: BLE001
                QgsMessageLog.logMessage(log_text(traceback.format_exc()), LOG_TAG, Qgis.MessageLevel.Warning)

    def show_whats_new(self, force=False):
        """The "What's new" window: once after each update (the version is remembered), or on request (Guide tab).
        Not modal: the EO can read it beside the panel. Returns the window, or None when not shown."""
        settings = QgsSettings()
        if not force and settings.value("precinct_maker/whats_new_seen", "") == workspace.PLUGIN_VERSION:
            return None
        settings.setValue("precinct_maker/whats_new_seen", workspace.PLUGIN_VERSION)
        if not os.path.exists(WHATS_NEW):
            return None
        old = getattr(self, "whats_new_window", None)
        if old is not None and not sip.isdeleted(old):
            old.close()
        dlg = QDialog(self)
        dlg.setWindowTitle(f"What's new in COMELEC Cagayan QGIS {workspace.PLUGIN_VERSION}")
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        lay = QVBoxLayout(dlg)
        text = QTextBrowser()
        text.setOpenExternalLinks(True)
        text.setStyleSheet("QTextBrowser { background: #ffffff; color: #1b1b1b; }")
        text.setSource(QUrl.fromLocalFile(WHATS_NEW))
        lay.addWidget(text, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        close = QPushButton("Close")
        close.setAccessibleName("Close What's new")
        close.clicked.connect(dlg.close)
        row.addWidget(close)
        lay.addLayout(row)
        dlg.resize(600, 560)   # fits a 1366x768 laptop
        dlg.show()
        self.whats_new_window = dlg
        return dlg

    def show_tips_again(self):
        """The tips, and step 2's groups as on a new computer (U6): every tester of a shared laptop starts alike. Clean
        view is off: it hides the tips."""
        if self.clean:
            self.toggle_clean()
        reset_tips()
        for tip in (self.strip_tip, self.command_tip, self.pop_tip, self.atlas_tip):
            tip.again()
        self._update_mode()                        # the first one waits while a tool is on
        QgsSettings().remove(GROUP_STATE.rstrip("/"))
        self._fold_groups(bool(self.ws and self.ws.precincts.featureCount() > 0))
        self._brgy_changed()                        # the street-blocks tip, where a barangay uses them (phase 2)
        self.iface.messageBar().pushInfo("COMELEC Cagayan QGIS", "The tips show again, and the groups open and fold as "
                                         "on a new computer.")

    @staticmethod
    def _tip_used(tip):
        """The EO used the feature: its tip has done its job."""
        if not tip_seen(tip.key):
            tip.done()

    # ------------------------------------------------------------------ state
    def refresh(self, *_):
        self._sync_source()
        ws = workspace.Workspace.from_project()
        changed = (ws is None) != (self.ws is None) or (ws and self.ws and ws.gpkg != self.ws.gpkg)
        self.ws = ws if ws and ws.is_complete() else None
        if changed:
            self.issues = []
            self.results.setRowCount(0)
            self.cards.setText("")
            if self.ws is not None:
                self._reset_stale_ai()
        for i in range(1, 5):
            self.tabs.setTabEnabled(i, self.ws is not None)
        for key, icon in self.strip.icons.items():     # the hand and More work without a map
            if key not in ("hand", "undo", "redo"):
                icon.setEnabled(self.ws is not None)
        self.vc_more.setEnabled(self.ws is not None)
        self._show_words()
        self._watch()
        self._update_edit_state()
        self._update_review_count()
        if not self.ws:
            self.status.setText("No workspace in this project. Start with <b>1 Setup</b>." if eo_mode.is_full() else
                                "No kit open.")
            self.attention.fill([])
            self._tools_follow_map()
            self.eo_steps.refresh(changed)
            return
        workspace.activate(self.ws)
        self._watch_locks()
        p = precincts.progress(self.ws)
        self._fold_groups(p["precincts"] > 0)   # Points and lines, Basemap fold away once precincts are drawn (U6)
        pop_line = (f" (POP: {p['pop_drawn']} of {p['pop_precincts']} drawn)" if p.get("pop_precincts") else "")
        town, prov = html.escape(str(self.ws.citymun)), html.escape(str(self.ws.meta.get("PROV", "")))
        self.status.setText(f"<b>{town}</b>, {prov}: {p['precincts']} precincts"
                            f"{pop_line}, {p['voting_centers']} voting centers")
        self.progress.setMaximum(max(p["barangays"], 1))
        self.progress.setValue(p["barangays_done"])
        if changed or self.brgy.count() != p["barangays"]:
            cur = self.brgy.currentData()
            self.brgy.blockSignals(True)
            self.brgy.clear()
            for b in precincts.barangay_order(self.ws):
                self.brgy.addItem(str(b["BRGY"]), b.id())
            if cur is not None and self.brgy.findData(cur) >= 0:
                self.brgy.setCurrentIndex(self.brgy.findData(cur))
            self.brgy.blockSignals(False)
            self._load_settings()
        self._brgy_changed()
        self._fill_summary()
        self._fill_atlas_scope()
        self._atlas_stale_check()
        self._tools_follow_map()   # a map opened or closed: QGIS's tools on its layers are modes, or no longer
        self.eo_steps.refresh(changed)   # EO mode: the status card or the step follows

    def closeEvent(self, event):  # noqa: N802 - Qt override
        if self.ws:
            self._save_settings()
        super().closeEvent(event)

    def eventFilter(self, obj, event):  # noqa: N802 - Qt override
        if (event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape
                and obj is self.iface.mapCanvas() and self._escape()):
            return True
        if obj is getattr(self, "progress", None) and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            full = f"{self.progress.value()} of {self.progress.maximum()} barangays have precincts"
            fits = self.progress.fontMetrics().horizontalAdvance(full) + 24 <= self.progress.width()
            self.progress.setFormat("%v of %m barangays have precincts" if fits else "%v / %m barangays")
        return super().eventFilter(obj, event)

    def cleanup(self):
        self._h_key.setEnabled(False)          # a key of QGIS's window, not of the panel: it goes with the add-on
        self._h_key.deleteLater()
        try:
            self.iface.mapCanvas().contextMenuAboutToShow.disconnect(self._context_menu)
        except (TypeError, RuntimeError, AttributeError):
            pass
        # no Hermes keeps running behind an unloaded add-on: stopped, and its comment open again (no messages now)
        self.ai.blockSignals(True)
        try:
            self.ai.stop_all()
        except Exception:  # noqa: BLE001
            QgsMessageLog.logMessage(log_text(traceback.format_exc()), LOG_TAG, Qgis.MessageLevel.Warning)
        self._clear_proposal()
        canvas = self.iface.mapCanvas()
        for sig, slot in ((canvas.mapToolSet, self._map_tool_set),
                          (getattr(self.iface, "currentLayerChanged", None), self._update_mode)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError, AttributeError):
                pass
        try:
            canvas.removeEventFilter(self)
        except RuntimeError:
            pass
        if getattr(self, "hint", None) is not None:
            self.hint.remove()   # it lives in the map, not in the panel: take it off before an update
            self.hint = None
        self._edits_timer.stop()
        if self.history_window is not None and not sip.isdeleted(self.history_window):
            self.history_window.close()
        for lid in list(self._watched):
            self._unwatch(lid)
        self._unwatch_locks()
        prj = QgsProject.instance()
        for sig in (prj.readProject, prj.cleared, prj.layersAdded, prj.layersRemoved):
            try:
                sig.disconnect(self.refresh)
            except (TypeError, RuntimeError):
                pass
