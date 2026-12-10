"""Start a town: the wizard window (1.3.0-beta8, docs/start-a-town-wizard-2026-12-05.md, sections 2, 3, 8 and 11).

One window, six screens: 1 Your files, 2 Your town, 3 Check my files (the dry run), 4 Ready to make, 5 Making it,
6 Done. One town ("Make my town map": batch.start_town) or every town of a province (Start all, D25: batch.start_all,
one kit folder per town, the same kit as Cagayan's).

- No AI: this module never imports chat, ai_job, companion, knowledge or chat_panel, directly or through dock.py.
  The files are read by inputs.py (the scan and the dry run) and made by batch.py, by fixed rules.
- Main thread only (QGIS layers are not thread-safe): every long step reports progress, the progress callback lets
  Qt draw and handle the Stop button (QApplication.processEvents), and Stop is a flag that cancelled() returns.
- Build notes section 4: PROV-R4 (nothing is written in the data folder; never overwrite), PROV-R5 (Start all asks
  once, "Start the N towns"), PROV-R11 (messages name the town and say what to do; no Python error window; buttons
  named after the action), PROV-R15 (two files of one kind: the EO chooses with "Use this one").
- An unexpected error is logged with its traceback (QGIS log, tab COMELEC Cagayan QGIS) and shown as one plain
  sentence in the window, as dock.unexpected does.

The dock opens it beside the panel, not modal: w = StartTownWizard(self, open_map=...); w.show().
"""
import csv
import html
import io
import os
import re
import time
import traceback

from qgis.core import Qgis, QgsMessageLog, QgsSettings
from qgis.PyQt.QtCore import Qt, QTimer, QUrl
from qgis.PyQt.QtGui import QColor, QDesktopServices, QFont, QTextOption
from qgis.PyQt.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup, QComboBox, QDialog,
                                 QDialogButtonBox, QFileDialog, QFrame, QGridLayout, QGroupBox, QHBoxLayout,
                                 QHeaderView, QLabel, QLineEdit, QListWidget, QMessageBox, QProgressBar, QPushButton,
                                 QRadioButton, QScrollArea, QSizePolicy, QStackedWidget, QTableWidget,
                                 QTableWidgetItem, QTextBrowser, QToolButton, QVBoxLayout, QWidget)

from . import batch, districts, inputs, kit
from .compat import as_written, exec_dialog, log_text, plain_box
from .dialogs import STATE_COLORS, Banner, FindingsTable
from .pop_check import LEVEL_WORDS

LOG_TAG = "COMELEC Cagayan QGIS"
START_FOLDER = "precinct_maker/start_folder"   # the data folder last used
START_OUT = "precinct_maker/start_out"         # the folder the town folders (or the kits folder) were last saved in
SCREENS = ("Your files", "Your town", "Check my files", "Ready to make", "Making it", "Done")
FILES, TOWN, CHECK, READY, MAKING, DONE = range(len(SCREENS))
LEVELS = ("fix", "check", "note")
RESULT_WORDS = {"fix": "FIX FIRST", "check": "CAN BE USED", "good": "GOOD TO USE"}
STALE = "A file changed after the check, so I checked again."
NOTHING_MADE = "Nothing has been made yet. Your files were not changed."
DISTRICT_HINT = "Printed on the town's maps. You can change it later in 1 Setup."
LOG_WORDS = "The details are in the QGIS log (View > Panels > Log Messages, tab COMELEC Cagayan QGIS)."
INTRO = ("I will make your town's map file and draw TEMPORARY precinct territories. You change them later in 2 Draw. "
         "Fixed rules do this: no AI, no internet, and nothing leaves this computer. Your files are only read, never "
         "changed.")
KIT_WORDS = ("one kit folder per town, the same kit as Cagayan's: how-to PDF, town map PDF, barangay worksheets PDF, "
             "map file, QGIS project, the town's POP, the add-on, and a ZIP of the folder.")
MAP_FILTER = "Map files (*.shp *.gpkg *.geojson *.json *.kml *.kmz *.gml *.tab *.fgb *.sqlite);;All files (*)"
POP_FILTER = "Tables (*.csv *.txt *.tsv *.xlsx *.xls *.ods);;All files (*)"
# "My files are in different folders...": one picker per kind (the files are still recognised by what is inside)
KINDS = (("barangays", "Barangay map", MAP_FILTER), ("pop", "POP files", POP_FILTER),
         ("roads", "Roads (optional)", MAP_FILTER), ("schools", "Schools (optional)", MAP_FILTER))
ROLE_ORDER = ("barangays", "pop", "roads", "schools", "towns", "provinces", "regions")
OPTIONAL = {"roads", "schools", "towns", "provinces", "regions"}


# ----------------------------------------------------------------------------------------------------- small helpers
def _log(detail):
    QgsMessageLog.logMessage(log_text(detail), LOG_TAG, Qgis.MessageLevel.Critical)


def _n(n, one, many=None):
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def _names(names, k=5):
    names = [str(x) for x in names if x]
    if len(names) <= k:
        return ", ".join(names)
    return ", ".join(names[:k]) + f" and {len(names) - k:,} more"


def breakable(text):
    """A path or file name that a wrapping label can break (after / \\ _ and -): a long path never widens the window."""
    return re.sub(r"([/\\_-])", "\\1\u200b", str(text or ""))


def _size_text(size):
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{max(1, round(size / 1024)):,} KB"


def _folder_name(name):
    """A town or province name as a folder name that Windows accepts."""
    return re.sub(r'[<>:"/\\|?*]+', " ", name or "").strip(" .") or "Town"


def free_folder(folder, taken):
    """'<folder> (2)', '(3)'...: the first that does not exist or holds none of the town's files (taken(path) False)."""
    for k in range(2, 1000):
        cand = f"{folder} ({k})"
        if not os.path.exists(cand) or not taken(cand):
            return cand
    return f"{folder} ({int(time.time())})"


def _existing(folder):
    """The folder, or its nearest parent that exists (a file dialog's first folder)."""
    folder = folder or os.path.expanduser("~")
    while folder and not os.path.isdir(folder) and os.path.dirname(folder) != folder:
        folder = os.path.dirname(folder)
    return folder if os.path.isdir(folder) else os.path.expanduser("~")


def label(text="", rich=False, wrap=True):
    lab = QLabel(text)
    lab.setWordWrap(wrap)
    lab.setTextFormat(Qt.TextFormat.RichText if rich else Qt.TextFormat.PlainText)
    lab.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    return lab


def button(text, slot=None, name=None):
    b = QPushButton(text)
    b.setAutoDefault(False)
    b.setAccessibleName(name or text)
    if slot is not None:
        b.clicked.connect(lambda _c=False: slot())
    return b


def _scroll_page(inner):
    """A screen: its widgets in a scroll area that scrolls up and down only (labels wrap; nothing is cut off)."""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    area.setWidget(inner)
    return area


def _table(headers):
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    t.setWordWrap(True)
    t.verticalHeader().setVisible(False)
    t.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    t.setMinimumHeight(110)
    return fit_rows(t)


def fit_rows(table):
    """Rows as tall as their wrapped text, again whenever a column's width changes (the window is resized, a scroll bar
    comes or goes)."""
    busy = [False]

    def refit(*_a):
        if not busy[0]:
            busy[0] = True
            try:
                table.resizeRowsToContents()
            finally:
                busy[0] = False
    table.horizontalHeader().sectionResized.connect(refit)
    return table


def _write_text(path, text):
    """A whole file or none (a .part, then the rename)."""
    part = path + ".part"
    with open(part, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write(text)
    os.replace(part, path)


def checks_csv(checks):
    """Save this list: every town's rows of the dry run in one CSV (TownCheck.report_csv, its header once). Levels,
    rule ids, files, rows, barangays, precinct numbers and the check's own sentences: no voter name (PROV-R8)."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    header = False
    for tc in checks:
        rows = list(csv.reader(io.StringIO(tc.report_csv())))
        if not rows:
            continue
        if not header:
            w.writerow(rows[0])
            header = True
        w.writerows(rows[1:])
    return out.getvalue()


# ------------------------------------------------------------------------------------------------- the small windows
class FoldersDialog(QDialog):
    """"My files are in different folders...": one picker per kind of file. Each may be a file or a folder; the files
    are still recognised by what is inside them, so a wrong slot does no harm."""

    def __init__(self, parent=None, paths=None):
        super().__init__(parent)
        self.setWindowTitle("Start a town - my files are in different folders")
        paths = paths or {}
        lay = QVBoxLayout(self)
        lay.addWidget(label("Choose where each kind of file is: a file, or the folder that holds it. You can leave a "
                            "box empty when the file is in the main folder."))
        grid = QGridLayout()
        self.edits = {}
        for r, (kind, text, flt) in enumerate(KINDS):
            grid.addWidget(QLabel(text), r, 0)
            ed = QLineEdit(paths.get(kind, ""))
            ed.setAccessibleName(text)
            ed.setPlaceholderText("In the main folder")
            self.edits[kind] = ed
            grid.addWidget(ed, r, 1)
            pick_file = button("File...", lambda e=ed, f=flt, t=text: self._file(e, f, t), f"Choose the {text} file")
            grid.addWidget(pick_file, r, 2)
            grid.addWidget(button("Folder...", lambda e=ed, t=text: self._folder(e, t), f"Choose the {text} folder"),
                           r, 3)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Look at these files")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(640, 240)

    def _file(self, edit, flt, text):
        path, _ = QFileDialog.getOpenFileName(self, text, edit.text() or os.path.expanduser("~"), flt)
        if path:
            edit.setText(path)

    def _folder(self, edit, text):
        path = QFileDialog.getExistingDirectory(self, text, edit.text() or os.path.expanduser("~"))
        if path:
            edit.setText(path)

    def paths(self):
        """{kind: path} of the boxes that are filled."""
        return {k: os.path.expanduser(e.text().strip()) for k, e in self.edits.items() if e.text().strip()}


class MatchDialog(QDialog):
    """Match the barangays: each POP barangay left over by the name steps (PROV-R3) with a list of the town's map
    barangays, the closest one chosen first (inputs.suggest; never applied by itself)."""
    NOT_ON_MAP = "(not on the map: no territory)"

    def __init__(self, tc, parent=None):
        super().__init__(parent)
        self.tc = tc
        self.setWindowTitle(f"Match the barangays of {tc.name}")
        lay = QVBoxLayout(self)
        lay.addWidget(label(f"These barangays of the POP of {tc.name} have no barangay code, and their names do not "
                            "match one barangay of the map. Choose the barangay of the map that each one is. Leave "
                            "it as not on the map when it is a new barangay: its precincts are kept, with no "
                            "territory."))
        inner = QWidget()
        grid = QGridLayout(inner)
        self.combos = {}
        brgys = sorted(tc.barangays, key=lambda b: (b[1] or "").casefold())
        for r, u in enumerate(tc.unmatched):
            rows = u.get("rows") or []
            where = f" (POP row{'s' if len(rows) != 1 else ''} {_names(rows, 4)})" if rows else ""
            grid.addWidget(label(f"{u['name']}{where}"), r, 0)
            cb = QComboBox()
            cb.setAccessibleName(f"Map barangay for {u['name']}")
            cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            cb.setMinimumContentsLength(18)
            cb.addItem(self.NOT_ON_MAP, "")
            for code, name in brgys:
                cb.addItem(f"{name} ({code})", code)
            sug = u.get("suggest") or inputs.suggest(tc.barangays, u["name"])
            if sug:
                i = cb.findData(sug[0])
                if i >= 0:
                    cb.setCurrentIndex(i)
            self.combos[u["name"]] = cb
            grid.addWidget(cb, r, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.setRowStretch(len(tc.unmatched), 1)
        lay.addWidget(_scroll_page(inner), 1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Use these matches and check again")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(640, 420)

    def choices(self):
        """{POP name: map barangay code} of the names given a barangay of the map."""
        return {name: cb.currentData() for name, cb in self.combos.items() if cb.currentData()}


# ------------------------------------------------------------------------------------------------------- the wizard
class StartTownWizard(QDialog):
    """Start a town (beta8). open_map(files): screen 6's "Open my map" with the result's files {gpkg, qgz, report}
    (hidden when None). folder: the data folder to start with (default: the last one used). out_dir: the folder to
    save in (default ~/Documents/COMELEC/<Town>, or .../<Province> kits for Start all, under the folder last used).
    kit_probe: Start all's online-basemap test (batch.start_all(probe=...); a test passes one that answers None)."""

    def __init__(self, parent=None, open_map=None, folder=None, out_dir=None, kit_probe=None):
        super().__init__(parent)
        self.open_map, self.kit_probe = open_map, kit_probe
        self._out_given = os.path.abspath(os.path.expanduser(out_dir)) if out_dir else ""
        self.scan = None            # inputs.Scan of screen 1
        self.extra = {}             # {kind: path} of "My files are in different folders..."
        self.tc = None              # the dry run of the town (one-town mode)
        self.checks = {}            # {town code: TownCheck} (Start all)
        self.result = None          # batch.start_town's or batch.start_all's answer
        self.errors = []            # unexpected errors caught here (their tracebacks; also in the QGIS log)
        self._busy = self._making = self._stop_asked = self._close_when_free = False
        self._check_key = None      # what the check on screen 3 was made for
        self._check_stopped = False
        self._out_key = None        # what the folder of screen 4 was filled for
        self._ready_ok = False
        self._skipped_town = False  # screen 2 skipped: the folder holds one town
        self._level = "fix"
        self._all_seen = 0
        self._all_t0 = 0.0
        self._shown_once = False
        self._auto_dist = ""       # the District box's text when this window put it there (Question 14)
        self.setWindowTitle("Start a town")
        self.setModal(False)
        self.setSizeGripEnabled(True)

        lay = QVBoxLayout(self)
        head = QHBoxLayout()
        self.title_label = QLabel(SCREENS[0])
        f = QFont(self.title_label.font())
        f.setBold(True)
        f.setPointSizeF(f.pointSizeF() * 1.2 if f.pointSizeF() > 0 else 11)
        self.title_label.setFont(f)
        head.addWidget(self.title_label, 1)
        self.step_label = QLabel("1 of 6")
        self.step_label.setAccessibleName("Screen number")
        head.addWidget(self.step_label, 0, Qt.AlignmentFlag.AlignRight)
        lay.addLayout(head)

        self.stack = QStackedWidget()
        self.pages = []
        for build in (self._files_page, self._town_page, self._check_page, self._ready_page, self._making_page,
                      self._done_page):
            inner = QWidget()
            build(inner)
            page = _scroll_page(inner)
            self.pages.append(page)
            self.stack.addWidget(page)
        lay.addWidget(self.stack, 1)

        self.busy_box = QWidget()
        bl = QHBoxLayout(self.busy_box)
        bl.setContentsMargins(0, 0, 0, 0)
        self.busy_label = label("")
        self.busy_label.setAccessibleName("Progress")
        bl.addWidget(self.busy_label, 1)
        self.busy_bar = QProgressBar()
        self.busy_bar.setRange(0, 100)
        self.busy_bar.setTextVisible(False)
        self.busy_bar.setMaximumWidth(160)
        bl.addWidget(self.busy_bar)
        self.stop_btn = button("Stop", self.stop)
        bl.addWidget(self.stop_btn)
        self.busy_box.setVisible(False)
        lay.addWidget(self.busy_box)

        self.message_label = label("")
        self.message_label.setAccessibleName("Message")
        self.message_label.setVisible(False)
        lay.addWidget(self.message_label)

        nav = QHBoxLayout()
        self.back_btn = button("< Back", self._guard(self.go_back, "going back"), "Back")
        nav.addWidget(self.back_btn)
        nav.addStretch(1)
        self.open_folder_btn = button("Open the folder", self._guard(self.open_folder, "opening the folder"))
        self.open_report_btn = button("Open the report", self._guard(self.open_report, "opening the report"))
        self.cancel_btn = button("Cancel", self.reject)
        self.close_btn = button("Close", self.accept)
        self.next_btn = button("Next >", self._guard(self.go_next, "going to the next screen"), "Next")
        self.make_btn = button("Make my town map", self._guard(self.make, "making the town"))
        self.open_map_btn = button("Open my map", self._guard(self.open_my_map, "opening your map"))
        for b in (self.open_folder_btn, self.open_report_btn, self.cancel_btn, self.close_btn, self.next_btn,
                  self.make_btn, self.open_map_btn):
            nav.addWidget(b)
        lay.addLayout(nav)
        self.resize(760, 560)

        start = folder if folder is not None else (QgsSettings().value(START_FOLDER, "") or "")
        self.folder_edit.setText(str(start or ""))
        self._go(FILES)

    # =========================================================================================== screen 1: Your files
    def _files_page(self, w):
        v = QVBoxLayout(w)
        self.intro_label = label(INTRO)
        v.addWidget(self.intro_label)
        v.addWidget(QLabel("Folder with your files:"))
        row = QHBoxLayout()
        self.folder_edit = QLineEdit()
        self.folder_edit.setAccessibleName("Folder with your files")
        self.folder_edit.setPlaceholderText("Choose the folder with your barangay map and POP files")
        self.folder_edit.returnPressed.connect(self._guard(self.scan_now, "looking at your files"))
        row.addWidget(self.folder_edit, 1)
        self.browse_btn = button("Browse...", self._guard(self.browse_folder, "choosing the folder"),
                                 "Browse for the folder with your files")
        row.addWidget(self.browse_btn)
        self.rescan_btn = button("Look again", self._guard(self.scan_now, "looking at your files"),
                                 "Look at the folder again")
        row.addWidget(self.rescan_btn)
        v.addLayout(row)
        self.found_view = QTextBrowser()
        self.found_view.setAccessibleName("What I found")
        self.found_view.setOpenLinks(False)
        self.found_view.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.found_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.found_view.setMinimumHeight(120)
        v.addWidget(self.found_view, 1)
        self.conflict_box = QGroupBox("Two files of one kind: choose the one to use")
        self.conflict_lay = QVBoxLayout(self.conflict_box)
        self.conflict_box.setVisible(False)
        self.conflict_groups = []   # [(group dict, {path: radio})]
        v.addWidget(self.conflict_box)
        self.other_folders_btn = button("My files are in different folders...",
                                        self._guard(self.choose_other_folders, "choosing the folders"))
        self.other_folders_btn.setFlat(True)
        self.other_folders_btn.setStyleSheet("QPushButton { color: palette(link); text-decoration: underline; "
                                             "text-align: left; border: none; padding: 2px; }")
        self.other_folders_btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        v.addWidget(self.other_folders_btn)
        self.extra_label = label("")
        self.extra_label.setVisible(False)
        v.addWidget(self.extra_label)
        self.files_status = label("")
        self.files_status.setAccessibleName("What is missing")
        v.addWidget(self.files_status)

    def browse_folder(self):
        start = self.folder_edit.text().strip() or os.path.expanduser("~")
        path = QFileDialog.getExistingDirectory(self, "Folder with your files", start)
        if path:
            self.folder_edit.setText(path)
            self.scan_now()

    def choose_other_folders(self):
        dlg = FoldersDialog(self, self.extra)
        if exec_dialog(dlg):
            self.extra = dlg.paths()
            self.scan_now()

    def set_folder(self, folder, extra=None):
        """Screen 1 without clicks: the folder (and the other folders, {kind: path}) set, then looked at."""
        self.folder_edit.setText(folder or "")
        if extra is not None:
            self.extra = dict(extra)
        return self.scan_now()

    def scan_now(self):
        """Look at the folder (and the other folders): inputs.scan_folder, with progress and Stop."""
        if self._busy:
            return None
        folder = os.path.expanduser(self.folder_edit.text().strip())
        self.say("")
        if folder and not os.path.isdir(folder):
            self._set_scan(None)
            self._files_say(f"I cannot find the folder {breakable(folder)}. Choose it with Browse.")
            return None
        if not folder and not self.extra:
            self._set_scan(None)
            self._files_say("Choose the folder with your files: Browse...", bad=False)
            return None
        extra = [p for p in self.extra.values() if p]
        missing = [p for p in extra if not os.path.exists(p)]
        if missing:
            self._set_scan(None)
            self._files_say(f"I cannot find {breakable(missing[0])}. Choose it again with My files are in different "
                            "folders...")
            return None
        self._set_scan(None)
        where = os.path.basename(folder.rstrip("/\\")) or folder or "your folders"
        scan = self._run(lambda: inputs.scan_folder(folder, extra_paths=extra, progress=self._scan_progress,
                                                    cancelled=self.cancelled),
                         f"Looking at the files in {where}...")
        if scan is None:
            return None
        if folder and not scan.stopped:
            QgsSettings().setValue(START_FOLDER, folder)
        self._set_scan(scan)
        return scan

    def _scan_progress(self, fraction, text):
        self._progress(fraction, text)

    def _files_say(self, text, bad=True):
        self.files_status.setText(text)
        self.files_status.setStyleSheet(f"color: {STATE_COLORS['fix']};" if bad and text else "")

    def _set_scan(self, scan):
        self.scan = scan
        self._forget_check()
        self._show_found()
        self._fill_provinces()
        self._sync()

    def _show_found(self):
        while self.conflict_lay.count():
            it = self.conflict_lay.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        self.conflict_groups = []
        self.conflict_box.setVisible(False)
        self.extra_label.setVisible(bool(self.extra))
        if self.extra:
            self.extra_label.setText("Also looking in: " + "; ".join(breakable(p) for p in self.extra.values()))
        scan = self.scan
        if scan is None:
            self.found_view.setHtml("")
            self._files_say("")
            return
        self.found_view.setHtml(found_html(scan))
        self._fill_conflicts(scan)
        ok, why = scan.ready()
        if scan.stopped:
            self._files_say("The search was stopped before the end. Press Look again to look at the whole folder.")
        elif not ok:
            self._files_say(why)
        else:
            n = sum(1 for t in scan.towns.values() if t.has_pop)
            self._files_say(f"I found a barangay map and the POP of {_n(n, 'town')}. Press Next.", bad=False)

    def _fill_conflicts(self, scan):
        groups = {}
        for c in scan.conflicts:
            key = (c["role"], tuple(c["paths"]))
            g = groups.setdefault(key, {"role": c["role"], "paths": c["paths"], "files": c["files"],
                                        "default": c["default"], "towns": [], "codes": []})
            g["towns"].append(c["town_name"])
            g["codes"].append(c["town"])
        for g in groups.values():
            box = QWidget()
            gl = QGridLayout(box)
            gl.setContentsMargins(0, 4, 0, 4)
            what = inputs.ROLES.get(g["role"], g["role"]).lower()
            towns = g["towns"][0] if len(g["towns"]) == 1 else _n(len(g["towns"]), "town")
            gl.addWidget(label(f"There are {len(g['paths'])} {what} files for {towns}. I never choose quietly: "
                               "choose the one to use."), 0, 0, 1, 2)
            chosen = scan.pick(g["role"], g["codes"][0], [it for it in scan.items if it.path in g["paths"]
                                                           and it.role == g["role"]])
            chosen = chosen.path if chosen is not None else g["default"]
            group = QButtonGroup(box)
            radios = {}
            for r, (path, (name, size, day)) in enumerate(zip(g["paths"], g["files"]), start=1):
                rb = QRadioButton("Use this one")
                rb.setAccessibleName(f"Use this one: {name}")
                rb.setChecked(os.path.abspath(path) == os.path.abspath(chosen))
                group.addButton(rb)
                rb.toggled.connect(lambda on, p=path, grp=g: on and self._guard(lambda: self.use_file(grp, p),
                                                                                "choosing the file")())
                radios[path] = rb
                gl.addWidget(rb, r, 0)
                gl.addWidget(label(f"{breakable(name)}: {_size_text(size)}, {day}"), r, 1)
            gl.setColumnStretch(1, 1)
            self.conflict_lay.addWidget(box)
            self.conflict_groups.append((g, radios))
        self.conflict_box.setVisible(bool(groups))

    def use_file(self, group, path):
        """"Use this one" (PROV-R15): this file for the towns of the group."""
        if self.scan is None:
            return
        for code in group["codes"]:
            self.scan.use(group["role"], path, code)
        self._forget_check()
        self._sync()

    # ============================================================================================ screen 2: Your town
    def _town_page(self, w):
        v = QVBoxLayout(w)
        v.addWidget(label("Which town is this map for?"))
        grid = QGridLayout()
        grid.addWidget(QLabel("Province"), 0, 0)
        self.prov_combo = QComboBox()
        self.prov_combo.setAccessibleName("Province")
        self.prov_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.prov_combo.setMinimumContentsLength(20)
        self.prov_combo.currentIndexChanged.connect(lambda _i: self._guard(self._province_changed, "choosing the "
                                                                                                    "province")())
        grid.addWidget(self.prov_combo, 0, 1)
        grid.addWidget(QLabel("Town"), 1, 0)
        self.town_combo = QComboBox()
        self.town_combo.setAccessibleName("Town")
        self.town_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.town_combo.setMinimumContentsLength(20)
        self.town_combo.currentIndexChanged.connect(lambda _i: self._guard(self._town_changed, "choosing the town")())
        grid.addWidget(self.town_combo, 1, 1)
        grid.setColumnStretch(1, 1)
        v.addLayout(grid)
        self.town_summary = label("")
        self.town_summary.setAccessibleName("The town's POP")
        v.addWidget(self.town_summary)
        self.mode_one = QRadioButton("This town")
        self.mode_one.setChecked(True)
        self.mode_all = QRadioButton("Every town of the province (Start all)")
        self.mode_group = QButtonGroup(w)
        self.mode_group.addButton(self.mode_one)
        self.mode_group.addButton(self.mode_all)
        self.mode_one.toggled.connect(lambda _on: self._guard(self._mode_changed, "choosing what to make")())
        v.addWidget(self.mode_one)
        v.addWidget(self.mode_all)
        self.mode_all_label = label("")
        self.mode_all_label.setContentsMargins(22, 0, 0, 0)
        v.addWidget(self.mode_all_label)
        self.more_btn = QToolButton()
        self.more_btn.setText("More choices")
        self.more_btn.setAccessibleName("More choices")
        self.more_btn.setCheckable(True)
        self.more_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.more_btn.setArrowType(Qt.ArrowType.RightArrow)
        self.more_btn.setAutoRaise(True)
        self.more_btn.toggled.connect(self._fold_more)
        v.addWidget(self.more_btn)
        self.more_box = QWidget()
        ml = QGridLayout(self.more_box)
        ml.setContentsMargins(22, 0, 0, 0)
        ml.addWidget(QLabel("District"), 0, 0)
        self.district_edit = QLineEdit()
        self.district_edit.setAccessibleName("District")
        self.district_edit.setPlaceholderText("For example: 1st District (you can leave it empty)")
        ml.addWidget(self.district_edit, 0, 1)
        self.district_hint = label(DISTRICT_HINT)
        ml.addWidget(self.district_hint, 1, 1)
        ml.setColumnStretch(1, 1)
        self.more_box.setVisible(False)
        v.addWidget(self.more_box)
        v.addStretch(1)

    def _fold_more(self, on):
        self.more_btn.setArrowType(Qt.ArrowType.DownArrow if on else Qt.ArrowType.RightArrow)
        self.more_box.setVisible(bool(on) and self.mode == "one")

    def _fill_provinces(self):
        self.prov_combo.blockSignals(True)
        self.prov_combo.clear()
        if self.scan is not None:
            provs = self.scan.provinces()
            with_pop = {p: sum(1 for t in self.scan.towns_of(p) if t.has_pop) for p in provs}
            for code, name in sorted(provs.items(), key=lambda x: (x[1] or "").casefold()):
                self.prov_combo.addItem(name or code, code)
            if provs:
                best = max(provs, key=lambda p: (with_pop[p], len(self.scan.towns_of(p))))
                self.prov_combo.setCurrentIndex(max(0, self.prov_combo.findData(best)))
        self.prov_combo.blockSignals(False)
        self._fill_towns()

    def _fill_towns(self):
        self.town_combo.blockSignals(True)
        self.town_combo.clear()
        first = -1
        for i, t in enumerate(self.scan.towns_of(self.prov) if self.scan is not None and self.prov else []):
            self.town_combo.addItem(t.label(), t.code)
            item = self.town_combo.model().item(i)
            if not t.has_pop:
                item.setEnabled(False)       # grey, and cannot be chosen from the list
                item.setForeground(QColor("#808080"))
                item.setToolTip(as_written(f"No POP file of {t.name} yet. Add it to the folder, then press Look "
                                           "again."))   # the town's name, from the map, as written
            elif first < 0:
                first = i
        self.town_combo.setCurrentIndex(first if first >= 0 else (0 if self.town_combo.count() else -1))
        self.town_combo.blockSignals(False)
        self._town_changed()

    @property
    def prov(self):
        return self.prov_combo.currentData() or ""

    @property
    def town(self):
        """The chosen inputs.Town, or None."""
        code = self.town_combo.currentData()
        return self.scan.towns.get(code) if self.scan is not None and code else None

    @property
    def mode(self):
        """'one' (this town) or 'all' (Start all)."""
        return "all" if self.mode_all.isChecked() and not self._skipped_town else "one"

    def set_mode(self, mode):
        (self.mode_all if mode == "all" else self.mode_one).setChecked(True)

    def choose_town(self, code):
        """Screen 2 without clicks: the town with this code (any form), in its province."""
        t = self.scan.towns.get(code) if self.scan is not None else None
        if t is None:
            return False
        i = self.prov_combo.findData(t.prov_code)
        if i >= 0 and i != self.prov_combo.currentIndex():
            self.prov_combo.setCurrentIndex(i)
        j = self.town_combo.findData(t.code)
        if j >= 0:
            self.town_combo.setCurrentIndex(j)
        return j >= 0

    def _province_changed(self):
        self._fill_towns()
        self._forget_check()

    def _town_changed(self):
        self._forget_check()
        self._show_town()
        self._auto_district()
        self._sync()

    def _auto_district(self):
        """Question 14: the town's legislative district from Wikipedia's list, put in the District box unless the EO
        typed one there (a typed district is never replaced)."""
        t = self.town if self.scan is not None else None
        now = self.district_edit.text().strip()
        if now and now != self._auto_dist:
            return
        dist = districts.town_district(t.code) if t is not None else ""
        self._auto_dist = dist
        self.district_edit.setText(dist)
        if t is not None and districts.is_split(t.code):
            self.district_hint.setText(f"{t.name} is in {districts.split_count(t.code)} legislative districts: each "
                                       "barangay gets its own, from Wikipedia's list. Type a district here only to "
                                       "print it for the whole town.")
        elif dist:
            self.district_hint.setText(f"From Wikipedia's list of legislative districts: check it. {DISTRICT_HINT}")
        else:
            self.district_hint.setText(DISTRICT_HINT)

    def _mode_changed(self):
        self._forget_check()
        self._show_town()
        self._fold_more(self.more_btn.isChecked())
        self._sync()

    def _province_name(self):
        return self.prov_combo.currentText() or "the province"

    def _show_town(self):
        pname = self._province_name()
        self.mode_all.setText(f"Every town of {pname} (Start all)")
        self.mode_all_label.setText(f"Start all makes {KIT_WORDS}")
        self.more_btn.setVisible(self.mode == "one")
        if self.scan is None:
            self.town_summary.setText("")
            return
        if self.mode == "all":
            towns = self.scan.towns_of(self.prov)
            n_pop = sum(1 for t in towns if t.has_pop)
            self.town_summary.setText(
                f"{pname}: {_n(len(towns), 'town')} on the map, {n_pop:,} with a POP file. I will check every town "
                "first. A town with something to fix first is skipped and listed; the others are made, each in its "
                "own kit folder.")
            return
        t = self.town
        if t is None:
            self.town_summary.setText("Choose a town.")
            return
        if not t.has_pop:
            self.town_summary.setText(f"{t.name} has no POP file yet, so it cannot be made. Add its POP (CSV or "
                                      "Excel) to the folder, then press Look again on screen 1, or choose another "
                                      "town.")
            return
        s = t.pop_stats or {}
        self.town_summary.setText(
            f"In its POP: {_n(s.get('barangays', 0), 'barangay')}, {_n(s.get('precincts', 0), 'precinct')} "
            f"({s.get('mothers', 0):,} mother), {s.get('voters', 0):,} registered voters.\n"
            f"I will draw {s.get('mothers', 0):,} temporary territor{'y' if s.get('mothers', 0) == 1 else 'ies'}, "
            "one per mother precinct. Spin-offs share their mother's territory.")

    # ===================================================================================== screen 3: Check my files
    def _check_page(self, w):
        v = QVBoxLayout(w)
        self.check_banner = Banner()
        v.addWidget(self.check_banner)
        self.check_note = label(NOTHING_MADE)
        v.addWidget(self.check_note)
        self.stale_label = label(STALE)
        self.stale_label.setStyleSheet(f"color: {STATE_COLORS['check']}; font-weight: bold;")
        self.stale_label.setVisible(False)
        v.addWidget(self.stale_label)
        self.towns_table = _table(["Town", "Result", "Fix first", "To check", "Good to know"])
        self.towns_table.setAccessibleName("Towns checked")
        hh = self.towns_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c in range(1, 5):
            hh.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        self.towns_table.itemSelectionChanged.connect(self._guard(self._town_row_changed, "showing the town"))
        self.towns_table.setVisible(False)
        v.addWidget(self.towns_table, 2)
        self.town_findings_label = label("")
        self.town_findings_label.setVisible(False)
        v.addWidget(self.town_findings_label)
        lv = QHBoxLayout()
        self.level_btns = {}
        self.level_group = QButtonGroup(w)
        self.level_group.setExclusive(True)
        for level in LEVELS:
            b = button(LEVEL_WORDS[level], self._guard(lambda lv_=level: self.show_level(lv_), "showing the rows"))
            b.setCheckable(True)
            self.level_group.addButton(b)
            self.level_btns[level] = b
            lv.addWidget(b)
        lv.addStretch(1)
        v.addLayout(lv)
        self.findings_table = fit_rows(FindingsTable())
        self.findings_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.findings_table.setMinimumHeight(110)
        v.addWidget(self.findings_table, 3)
        self.plan_label = label("", rich=True)
        self.plan_label.setAccessibleName("How the temporary territories will be made")
        v.addWidget(self.plan_label)
        row = QHBoxLayout()
        self.save_list_btn = button("Save this list", self._guard(self.save_list, "saving the list"))
        self.check_again_btn = button("Check again", self._guard(lambda: self.run_check(), "checking your files"))
        self.match_btn = button("Match the barangays...", self._guard(self.match_barangays, "matching the barangays"))
        self.match_btn.setVisible(False)
        for b in (self.save_list_btn, self.check_again_btn, self.match_btn):
            row.addWidget(b)
        row.addStretch(1)
        v.addLayout(row)

    def _selection_key(self):
        if self.scan is None:
            return None
        return (id(self.scan), self.mode, self.prov if self.mode == "all" else (self.town.code if self.town else ""))

    def _forget_check(self):
        self.tc, self.checks, self._check_key = None, {}, None

    def _check_out_dir(self):
        """The folder the check tests for writing (W-F11, W-F12): the one screen 4 will offer."""
        return self.out_folder() or self.default_out()

    def _checked(self):
        """The TownChecks of the last check (one, or the province's)."""
        if self.mode == "one":
            return [self.tc] if self.tc is not None else []
        return list(self.checks.values())

    def _stamp(self):
        tcs = self._checked()
        return tcs[0].stamp if tcs else None

    def is_stale(self):
        """True when a file changed after the check (inputs.is_stale)."""
        st = self._stamp()
        return bool(self.scan is not None and st and inputs.is_stale(self.scan, st))

    def _enter_check(self):
        if self._check_key != self._selection_key() or self._check_stopped or not self._checked():
            self.run_check()
        elif self.is_stale():
            self.run_check(stale=True)
        else:
            self._show_check()

    def _planner(self, scan, code7, tc):
        self._progress(None, f"Working out the temporary territories of {tc.name}...")
        return batch.planner(scan, code7, tc)

    def run_check(self, stale=False):
        """The dry run: inputs.check_town (one town) or inputs.check_province (Start all), with batch.planner (W-N7,
        the same code as Make). Nothing is written."""
        if self._busy or self.scan is None:
            return None
        self._forget_check()
        self._check_stopped = False
        self.stale_label.setVisible(bool(stale))
        out = self._check_out_dir()
        if self.mode == "one":
            t = self.town
            if t is None:
                return None
            tc = self._run(lambda: inputs.check_town(self.scan, t.code, out_dir=out, planner=self._planner),
                           f"Checking the files of {t.name}...")
            if tc is not None and self._stop_asked:
                self._check_stopped = True
            elif tc is not None:
                self.tc = tc
        else:
            prov = self.prov
            res = self._run(lambda: inputs.check_province(self.scan, prov, out_dir=out, planner=self._planner,
                                                          progress=self._progress, cancelled=self.cancelled),
                            f"Checking every town of {self._province_name()}...")
            if res is not None and (self._stop_asked or len(res) < len(self.scan.towns_of(prov))):
                self._check_stopped = True
            elif res is not None:
                self.checks = dict(res)
        if self._checked():
            self._check_key = self._selection_key()
        self._show_check()
        self._sync()
        return self.tc if self.mode == "one" else self.checks

    def _show_check(self):
        all_mode = self.mode == "all"
        self.towns_table.setVisible(all_mode)
        self.town_findings_label.setVisible(all_mode)
        self.save_list_btn.setEnabled(bool(self._checked()))
        if self._check_stopped or not self._checked():
            what = self.town.name if (not all_mode and self.town) else self._province_name()
            self.check_banner.set_state("fix", f"The check of {what} was stopped before the end. Press Check again."
                                        if self._check_stopped else f"The check of {what} could not be made. Press "
                                        "Check again.")
            self.towns_table.setRowCount(0)
            self._set_findings([], None)
            return
        if not all_mode:
            state, text = self.tc.verdict()
            self.check_banner.set_state(state, f"{self.tc.name}: {text}")
            self._set_findings(self.tc.findings, self.tc)
            return
        tcs = list(self.checks.values())
        ok = [tc for tc in tcs if tc.can_make]
        fix = len(tcs) - len(ok)
        pname = self._province_name()
        if not ok:
            self.check_banner.set_state("fix", f"{pname}: NO TOWN CAN BE MADE YET - {fix} of {len(tcs)} towns have "
                                        "something to fix first.")
        elif fix:
            self.check_banner.set_state("check", f"{pname}: {len(ok)} OF {len(tcs)} TOWNS CAN BE MADE - {fix} "
                                        f"{'has' if fix == 1 else 'have'} something to fix first and will be skipped.")
        else:
            n_chk = sum(1 for tc in tcs if tc.counts()["check"])
            self.check_banner.set_state("check" if n_chk else "good", f"{pname}: ALL {len(tcs)} TOWNS CAN BE MADE"
                                        + (f" - {n_chk} with something to check." if n_chk else "."))
        self.towns_table.blockSignals(True)
        self.towns_table.setRowCount(len(tcs))
        for r, tc in enumerate(tcs):
            state, _text = tc.verdict()
            c = tc.counts()
            for col, text in enumerate((tc.name, RESULT_WORDS[state], str(c["fix"]), str(c["check"]),
                                        str(c["note"]))):
                it = QTableWidgetItem(text)
                it.setData(Qt.ItemDataRole.UserRole, tc.code)
                if col == 1:
                    it.setForeground(QColor(STATE_COLORS[state]))
                    font = QFont()
                    font.setBold(True)
                    it.setFont(font)
                self.towns_table.setItem(r, col, it)
        self.towns_table.resizeRowsToContents()
        self.towns_table.blockSignals(False)
        if tcs:
            first = next((r for r, tc in enumerate(tcs) if not tc.can_make), 0)
            self.towns_table.selectRow(first)
            self._town_row_changed()

    def _town_row_changed(self):
        tc = self.selected_check()
        if tc is None:
            return
        state, text = tc.verdict()
        self.town_findings_label.setText(f"{tc.name}: {text}")
        self._set_findings(tc.findings, tc)

    def selected_check(self):
        """The TownCheck whose rows are shown (one town: its check; Start all: the selected town's)."""
        if self.mode == "one":
            return self.tc
        r = self.towns_table.currentRow()
        it = self.towns_table.item(r, 0) if r >= 0 else None
        return self.checks.get(it.data(Qt.ItemDataRole.UserRole)) if it is not None else None

    def _set_findings(self, findings, tc):
        self._shown = list(findings)
        for level, b in self.level_btns.items():
            b.setText(f"{LEVEL_WORDS[level]} ({sum(1 for f in self._shown if f.level == level)})")
        first = next((lv for lv in LEVELS if any(f.level == lv for f in self._shown)), "fix")
        self.show_level(first)
        self.plan_label.setText(plan_html(tc) if tc is not None else "")
        self.match_btn.setVisible(bool(tc is not None and tc.unmatched))
        if tc is not None and tc.unmatched:
            self.match_btn.setText(f"Match the barangays ({len(tc.unmatched)})...")

    def show_level(self, level):
        """FIX FIRST / PLEASE CHECK / GOOD TO KNOW: the rows of one level in the table."""
        self._level = level
        for lv, b in self.level_btns.items():
            b.setChecked(lv == level)
        self.findings_table.set_findings([f for f in getattr(self, "_shown", []) if f.level == level])

    def save_list(self, path=None):
        """Save this list: the check's rows as a CSV for the provincial office (every town's, for Start all)."""
        tcs = self._checked()
        if not tcs:
            return None
        if not path:
            name = f"Check_{kit.slug(tcs[0].name if len(tcs) == 1 else self._province_name())}.csv"
            start = os.path.join(_existing(self._check_out_dir()), name)
            path, _ = QFileDialog.getSaveFileName(self, "Save this list", start, "CSV (*.csv)")
        if not path:
            return None
        try:
            _write_text(path, checks_csv(tcs))
        except OSError as exc:
            self.say(f"The list could not be saved in {breakable(os.path.dirname(path))} ({exc.strerror or exc}). "
                     "Choose another folder and press Save this list again.", error=True)
            return None
        self.say(f"The list is saved: {breakable(path)}")
        return path

    def match_barangays(self):
        tc = self.selected_check()
        if tc is None or not tc.unmatched:
            return
        dlg = MatchDialog(tc, self)
        if exec_dialog(dlg):
            self.apply_matches(tc, dlg.choices())

    def apply_matches(self, tc, choices):
        """The Match box's OK: each POP name is that map barangay (scan.match), then that town is checked again."""
        for name, code in choices.items():
            self.scan.match(tc.code, name, code)
        if self.mode == "one":
            return self.run_check()
        new = self._run(lambda: inputs.check_town(self.scan, tc.code, out_dir=self._check_out_dir(),
                                                  planner=self._planner), f"Checking the files of {tc.name}...")
        if new is not None:
            self.checks[tc.code] = new
        self._show_check()
        self._sync()
        return new

    # ====================================================================================== screen 4: Ready to make
    def _ready_page(self, w):
        v = QVBoxLayout(w)
        v.addWidget(QLabel("Save in:"))
        row = QHBoxLayout()
        self.out_edit = QLineEdit()
        self.out_edit.setAccessibleName("Save in")
        self.out_edit.editingFinished.connect(self._guard(self.update_ready, "checking the folder"))
        row.addWidget(self.out_edit, 1)
        self.out_browse_btn = button("Browse...", self._guard(self.browse_out, "choosing the folder"),
                                     "Browse for the folder to save in")
        row.addWidget(self.out_browse_btn)
        v.addLayout(row)
        self.ready_label = label("", rich=True)
        self.ready_label.setAccessibleName("What I will make")
        v.addWidget(self.ready_label)
        self.ready_status = label("")
        self.ready_status.setAccessibleName("Why I cannot make it here")
        self.ready_status.setStyleSheet(f"color: {STATE_COLORS['fix']};")
        v.addWidget(self.ready_status)
        self.use_free_btn = button("Use a new folder", self._guard(self.use_free_folder, "choosing the folder"))
        self.use_free_btn.setVisible(False)
        self.use_free_btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        v.addWidget(self.use_free_btn)
        v.addStretch(1)
        self._free = ""

    def default_out(self):
        """The folder screen 4 offers: the one given to the window, else ~/Documents/COMELEC/<Town> (one town) or
        ~/Documents/COMELEC/<Province> kits (Start all), under the folder last used."""
        if self._out_given:
            return self._out_given
        base = QgsSettings().value(START_OUT, "") or os.path.join(os.path.expanduser("~"), "Documents", "COMELEC")
        if self.mode == "all":
            return os.path.join(base, f"{_folder_name(self._province_name())} kits")
        t = self.town
        return os.path.join(base, _folder_name(t.name if t else "Town"))

    def out_folder(self):
        text = self.out_edit.text().strip()
        return os.path.abspath(os.path.expanduser(text)) if text else ""

    def browse_out(self):
        path = QFileDialog.getExistingDirectory(self, "Save in", _existing(self.out_folder() or self.default_out()))
        if path:
            self.out_edit.setText(path)
            self.update_ready()

    def set_out_folder(self, folder):
        """Screen 4 without clicks: the folder to save in."""
        self.out_edit.setText(folder)
        return self.update_ready()

    def use_free_folder(self):
        if self._free:
            self.set_out_folder(self._free)

    def update_ready(self):
        """Screen 4: what will be made, and whether the folder can take it (never overwrite: PROV-R4; W-F11, W-F12)."""
        folder = self.out_folder()
        self._ready_ok, self._free = False, ""
        self.use_free_btn.setVisible(False)
        why = []
        if not folder:
            why.append("Choose the folder to save in.")
        else:
            found = []
            names = [tc.name for tc in self._checked()] or ["Town"]
            found.extend(inputs.output_checks(folder, max(names, key=len)))   # W-F11, W-F12, as the dry run
            why += [f"{f.text} {f.fix}".strip() for f in found]
        if self.mode == "one":
            tc = self.tc
            if tc is None:
                self.ready_label.setText("")
                self.ready_status.setText("Go back to Check my files first.")
                self._sync()
                return False
            if folder:
                there = batch.already_there(tc, folder)
                if there:
                    self._free = free_folder(folder, lambda p: batch.already_there(tc, p) is not None)
                    why.append(f"{there} is already in {breakable(folder)}. I never overwrite a map file. Choose "
                               f"another folder, or use a new one: {breakable(os.path.basename(self._free))}.")
            self.ready_label.setText(ready_one_html(tc, self.district_edit.text().strip()))
            self.make_btn.setText("Make my town map")
        else:
            plan = self.all_plan(folder)
            self.ready_label.setText(ready_all_html(plan, self._province_name(), folder))
            n = len(plan["make"])
            self.make_btn.setText(f"Start the {n} town{'s' if n != 1 else ''}")
            if not n:
                why.append("No town is left to make in this folder: each one has something to fix first or is "
                           "already made. Choose another folder, or go back and fix the files.")
        self._ready_ok = not why
        self.ready_status.setText("\n".join(why))
        self.ready_status.setVisible(bool(why))
        if self._free:
            self.use_free_btn.setText(f"Use the new folder {os.path.basename(self._free)}")
            self.use_free_btn.setVisible(True)
        self._sync()
        return self._ready_ok

    def all_plan(self, folder):
        """Start all: {'make', 'fix', 'made'}: the TownChecks to make, to skip (something to fix first), and those
        whose kit is already in the folder."""
        out = {"make": [], "fix": [], "made": []}
        for tc in self.checks.values():
            kf = kit.kit_folder(folder, tc.name) if folder else ""
            if kf and (os.path.exists(kf) or os.path.exists(kf + ".zip")):
                out["made"].append(tc)
            elif not tc.can_make:
                out["fix"].append(tc)
            else:
                out["make"].append(tc)
        return out

    # ========================================================================================== screen 5: Making it
    def _making_page(self, w):
        v = QVBoxLayout(w)
        self.making_title = label("")
        f = QFont(self.making_title.font())
        f.setBold(True)
        self.making_title.setFont(f)
        v.addWidget(self.making_title)
        self.steps_box = QWidget()
        sl = QVBoxLayout(self.steps_box)
        sl.setContentsMargins(8, 0, 0, 0)
        self.step_labels = []
        for _s in batch.STEPS:
            lab = label("", rich=True)
            self.step_labels.append(lab)
            sl.addWidget(lab)
        v.addWidget(self.steps_box)
        self.all_box = QWidget()
        al = QVBoxLayout(self.all_box)
        al.setContentsMargins(0, 0, 0, 0)
        self.all_town_label = label("")
        self.all_town_label.setAccessibleName("Town being made")
        al.addWidget(self.all_town_label)
        self.all_step_label = label("")
        al.addWidget(self.all_step_label)
        al.addWidget(QLabel("Finished:"))
        self.finished_list = QListWidget()
        self.finished_list.setAccessibleName("Towns finished")
        self.finished_list.setWordWrap(True)
        self.finished_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.finished_list.setMinimumHeight(100)
        al.addWidget(self.finished_list, 1)
        v.addWidget(self.all_box, 1)
        self.making_note = label("Nothing is sent anywhere. No AI is used. You can press Stop at any time: the town "
                                 "being made then leaves nothing behind.")
        v.addWidget(self.making_note)
        v.addStretch(0)

    def _show_steps(self, step, text=""):
        for i, lab in enumerate(self.step_labels):
            mark = "[done]" if i < step else ("[....]" if i == step else "[&nbsp;&nbsp;&nbsp;&nbsp;]")
            words = html.escape(text if i == step and text else batch.STEPS[i])
            lab.setText(f"<tt>{mark}</tt>&nbsp;&nbsp;{words}")

    def _make_progress(self, step, text):
        self._show_steps(step, text)
        self._progress((step + 0.5) / len(batch.STEPS), text)

    def _all_progress(self, i, n, town, text):
        self.all_town_label.setText(f"Town {i + 1} of {n}: {town}")
        self.all_step_label.setText(text)
        if i != self._all_seen:
            self._all_seen = i
            self._refresh_finished()
        self._progress(i / max(1, n), f"Town {i + 1} of {n}: {town}. {text}")

    def _refresh_finished(self, rows=None):
        """The towns finished so far, from Start_report.csv (rewritten by Start all after each town)."""
        if rows is None:
            path = os.path.join(self.out_folder(), batch.REPORT_CSV)
            try:
                if os.path.getmtime(path) < self._all_t0 - 1:
                    return
                with open(path, encoding="utf-8-sig", newline="") as fh:
                    rows = list(csv.DictReader(fh))
            except (OSError, csv.Error):
                return
        self.finished_list.clear()
        for r in rows:
            why = f": {r.get('Why')}" if r.get("Why") else ""
            self.finished_list.addItem(f"{r.get('Town', '')}: {r.get('Result', '')}{why}")

    # =============================================================================================== screen 6: Done
    def _done_page(self, w):
        v = QVBoxLayout(w)
        self.done_title = label("")
        f = QFont(self.done_title.font())
        f.setBold(True)
        f.setPointSizeF(f.pointSizeF() * 1.15 if f.pointSizeF() > 0 else 10)
        self.done_title.setFont(f)
        v.addWidget(self.done_title)
        self.done_counts = label("")
        self.done_counts.setAccessibleName("What was made")
        v.addWidget(self.done_counts)
        self.done_vcs = label("")
        v.addWidget(self.done_vcs)
        self.done_still = label("")
        v.addWidget(self.done_still)
        self.done_table = _table(["Town", "Result", "Why"])
        self.done_table.setAccessibleName("Towns")
        hh = self.done_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        v.addWidget(self.done_table, 1)
        self.done_next = label("", rich=True)
        self.done_next.setAccessibleName("What to do next")
        v.addWidget(self.done_next)
        v.addStretch(0)

    def _show_done(self):
        res = self.result or {}
        if self.mode == "one":
            self.done_table.setVisible(False)
            self.done_title.setText(f"{res.get('town', '')} is ready.")
            self.done_counts.setText(
                f"{_n(res.get('barangays', 0), 'barangay')}, {res.get('territories', 0):,} TEMPORARY "
                f"territor{'y' if res.get('territories', 0) == 1 else 'ies'}, {_n(self.done_precincts(), 'precinct')}.")
            placed, todo = len(res.get("placed", [])), len(res.get("to_place", []))
            self.done_vcs.setText(f"{_n(placed, 'voting center')} placed; {todo:,} to place yourself.")
            still = res.get("still_to_draw") or []
            self.done_still.setVisible(bool(still))
            self.done_still.setText("Still to draw (draw these yourself in 2 Draw): " + "; ".join(
                f"{s.get('name', '')} ({s.get('numbers', '')})" for s in still))
            self.done_next.setText(
                "<b>What to do next:</b><ol style='margin-top:2px'>"
                "<li>Open the map. Each territory says TEMPORARY DRAFT.</li>"
                "<li>In 2 Draw, move the lines to the real streets, creeks and sitio lines.</li>"
                "<li>Run 4 Check, then make your maps in 5 Maps.</li></ol>")
            return
        rows = res.get("towns", [])
        self.done_title.setText("Start all is done." if not res.get("stopped") else
                                "Start all was stopped. The towns made before Stop are kept.")
        self.done_counts.setText(f"{res.get('made', 0):,} made, {res.get('skipped', 0):,} skipped, "
                                 f"{res.get('failed', 0):,} not made.")
        self.done_vcs.setText(f"The list of every town is in {batch.REPORT_CSV}.")
        self.done_still.setVisible(False)
        self.done_table.setVisible(True)
        self.done_table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, key in enumerate(("Town", "Result", "Why")):
                self.done_table.setItem(r, c, QTableWidgetItem(str(row.get(key, ""))))
        self.done_table.resizeRowsToContents()
        self.done_next.setText(
            "<b>What to do next:</b><ol style='margin-top:2px'>"
            "<li>Give each EO the kit folder of their town (EO_Kit_&lt;Town&gt;) or its ZIP.</li>"
            "<li>A skipped town: fix its files, then press Start all again. Towns already made are kept as they "
            "are.</li></ol>")

    def done_precincts(self):
        """Screen 6's precincts: every established precinct of the POP (mothers and spin-offs), as screens 2 and 4
        count them (batch's result["precincts"]; the dry run's count when the result has none)."""
        got = (self.result or {}).get("precincts")
        if got:
            return got
        return ((self.tc.pop_totals or {}).get("est_rows") if self.tc is not None else None) or 0

    def open_folder(self):
        folder = self.out_folder()
        if folder and os.path.isdir(folder):
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def open_report(self):
        path = (self.result or {}).get("report")
        if path and os.path.exists(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def open_my_map(self):
        files = (self.result or {}).get("files")
        if self.open_map is not None and files:
            self.open_map(dict(files))
        self.accept()

    # ===================================================================================================== moving
    def _go(self, page):
        self.stack.setCurrentIndex(page)
        self.title_label.setText(SCREENS[page])
        self.step_label.setText(f"{page + 1} of {len(SCREENS)}")
        self.setWindowTitle(f"Start a town - {page + 1} of {len(SCREENS)}")
        self.say("")
        if page != CHECK:
            self.stale_label.setVisible(False)
        self._sync()

    def go_next(self):
        p = self.stack.currentIndex()
        if self._busy or not self.next_btn.isEnabled():
            return
        if p == FILES:
            towns = list(self.scan.towns.values())
            self._skipped_town = len(towns) == 1 and towns[0].has_pop
            if self._skipped_town:
                self.choose_town(towns[0].code)
                self._go(CHECK)
                self._enter_check()
            else:
                self._go(TOWN)
                self._show_town()
                self._sync()
        elif p == TOWN:
            self._go(CHECK)
            self._enter_check()
        elif p == CHECK:
            if self.is_stale():
                self.run_check(stale=True)
                return
            self._go(READY)
            key = self._selection_key()
            if self._out_key != key or not self.out_edit.text().strip():
                self.out_edit.setText(self.default_out())
                self._out_key = key
            self.update_ready()

    def go_back(self):
        p = self.stack.currentIndex()
        if self._busy:
            return
        if p == TOWN:
            self._go(FILES)
        elif p == CHECK:
            self._go(FILES if self._skipped_town else TOWN)
        elif p == READY:
            self._go(CHECK)
            self._show_check()
            self._sync()

    def make(self):
        """Screen 4's "Make my town map" / "Start the N towns": the check again if a file changed, then screen 5."""
        if self._busy or self.stack.currentIndex() != READY:
            return None
        if self.is_stale():
            self._go(CHECK)
            self.run_check(stale=True)
            return None
        if not self.update_ready():
            return None
        folder = self.out_folder()
        if not self._out_given:
            QgsSettings().setValue(START_OUT, os.path.dirname(folder))
        if self.mode == "one":
            return self._make_one(folder)
        return self._make_all(folder)

    def _make_one(self, folder):
        tc = self.tc
        self._go(MAKING)
        self.making_title.setText(f"Making the map of {tc.name}...")
        self.steps_box.setVisible(True)
        self.all_box.setVisible(False)
        self._show_steps(0, "")
        self.result = None
        try:
            res = self._run(lambda: batch.start_town(tc, folder, progress=self._make_progress,
                                                     cancelled=self.cancelled,
                                                     district=self.district_edit.text().strip()),
                            f"Making the map of {tc.name}...", making=True, catch=False)
        except batch.StartStopped:
            self._back_to_ready("Stopped. Nothing was saved.")
            return None
        except batch.StartError as exc:      # StartExists too: its message as it is
            self._back_to_ready(str(exc))
            return None
        except Exception:  # noqa: BLE001 - plain words for the EO, the details in the log
            self._caught()
            self._back_to_ready(f"Something went wrong while making {tc.name}. Nothing was saved. {LOG_WORDS}")
            return None
        self.result = res
        self._show_steps(len(batch.STEPS), "")
        self._go(DONE)
        self._show_done()
        self._sync()
        return res

    def _make_all(self, folder):
        self._go(MAKING)
        self.making_title.setText(f"Making the kits of {self._province_name()}...")
        self.steps_box.setVisible(False)
        self.all_box.setVisible(True)
        self.finished_list.clear()
        self.all_town_label.setText("")
        self.all_step_label.setText("")
        self._all_seen, self._all_t0 = 0, time.time()
        self.result = None
        codes = list(self.checks)
        try:
            res = self._run(lambda: batch.start_all(self.scan, self.prov, folder, checks=self.checks,
                                                    progress=self._all_progress, cancelled=self.cancelled,
                                                    probe=self.kit_probe, codes=codes),
                            f"Making the kits of {self._province_name()}...", making=True, catch=False)
        except Exception:  # noqa: BLE001 - plain words for the EO, the details in the log
            self._caught()
            self._back_to_ready(f"Something went wrong while making the kits of {self._province_name()}. The towns "
                                f"listed in {batch.REPORT_CSV} as Made are whole. {LOG_WORDS}")
            return None
        self.result = res
        self._refresh_finished(res.get("towns", []))
        self._go(DONE)
        self._show_done()
        self._sync()
        return res

    def _back_to_ready(self, text):
        self._go(READY)
        self.update_ready()
        self.say(text, error=True)

    # =================================================================================== busy, Stop, close, errors
    def _run(self, fn, text, making=False, catch=True):
        """Run a long step on the main thread: progress shown, Stop on, the rest of the window off. With catch, an
        unexpected error is logged and said in one sentence (returns None)."""
        self._busy, self._making, self._stop_asked = True, making, False
        self.busy_label.setText(text)
        self.busy_bar.setRange(0, 100)
        self.busy_bar.setValue(0)
        self.stop_btn.setEnabled(True)
        self.busy_box.setVisible(True)
        self._sync()
        QApplication.processEvents()
        try:
            return fn()
        except Exception:  # noqa: BLE001 - see catch
            if not catch:
                raise
            self._caught()
            self.say(f"Something went wrong while {text[0].lower() + text[1:].rstrip('.')}. Nothing was made and "
                     f"your files were not changed. {LOG_WORDS}", error=True)
            return None
        finally:
            self._busy = self._making = False
            self.busy_box.setVisible(False)
            self._sync()
            if self._close_when_free:
                self._close_when_free = False
                QTimer.singleShot(0, lambda: QDialog.reject(self))

    def _progress(self, fraction, text):
        if fraction is None:
            self.busy_bar.setRange(0, 0)
        else:
            self.busy_bar.setRange(0, 100)
            self.busy_bar.setValue(max(0, min(100, int(fraction * 100))))
        if text and not self._stop_asked:
            self.busy_label.setText(text)
        QApplication.processEvents()

    def cancelled(self):
        return self._stop_asked

    def stop(self):
        """Stop: the long step ends at its next stopping point (between files, towns or barangays)."""
        if self._busy:
            self._stop_asked = True
            self.stop_btn.setEnabled(False)
            self.busy_label.setText("Stopping...")

    def ask_stop(self):
        """Closing while a town is being made: Stop first? True = stop and close."""
        box = QMessageBox(self)
        box.setWindowTitle(LOG_TAG)
        box.setIcon(QMessageBox.Icon.Question)
        what = self.tc.name if self.mode == "one" and self.tc else f"The kits of {self._province_name()}"
        box.setText(f"{what} {'is' if self.mode == 'one' else 'are'} being made. Stop, then close this window? The "
                    "town being made leaves nothing behind.")
        plain_box(box)   # the town's or province's name, as written
        yes = box.addButton("Stop and close", QMessageBox.ButtonRole.AcceptRole)
        no = box.addButton("Keep making", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(no)
        box.setEscapeButton(no)
        exec_dialog(box)
        return box.clickedButton() is yes

    def reject(self):
        """Cancel, Escape and the window's close button. While a step runs it is stopped first (making asks)."""
        if self._busy:
            if self._making and not self.ask_stop():
                return
            self.stop()
            self._close_when_free = True
            return
        super().reject()

    def accept(self):
        if self._busy:
            return
        super().accept()

    def say(self, text, error=False):
        """The message line above the buttons (empty: hidden)."""
        self.message_label.setText(text or "")
        self.message_label.setStyleSheet(f"color: {STATE_COLORS['fix']};" if error else "")
        self.message_label.setVisible(bool(text))

    def _caught(self):
        detail = traceback.format_exc()
        self.errors.append(detail)
        _log(detail)

    def _guard(self, fn, what):
        """A button's action under the plain-error net: a traceback goes to the log, one sentence to the window."""
        def run(*_a):
            try:
                return fn()
            except Exception:  # noqa: BLE001 - the last net under every button of the wizard
                self._caught()
                self.say(f"Something went wrong while {what}. Your files were not changed. {LOG_WORDS}", error=True)
                return None
        return run

    def _can_next(self):
        p = self.stack.currentIndex()
        if p == FILES:
            return bool(self.scan is not None and not self.scan.stopped and self.scan.ready()[0])
        if p == TOWN:
            if self.scan is None:
                return False
            if self.mode == "all":
                return any(t.has_pop for t in self.scan.towns_of(self.prov))
            return bool(self.town is not None and self.town.has_pop)
        if p == CHECK:
            if self._check_stopped:
                return False
            if self.mode == "one":
                return bool(self.tc is not None and self.tc.can_make)
            return any(tc.can_make for tc in self.checks.values())
        return False

    def _sync(self):
        """The buttons of the screen shown: which are there, which are on, and the text of Next."""
        p = self.stack.currentIndex()
        busy = self._busy
        self.back_btn.setVisible(p in (TOWN, CHECK, READY))
        self.back_btn.setEnabled(not busy)
        self.cancel_btn.setVisible(p not in (MAKING, DONE))
        self.next_btn.setVisible(p in (FILES, TOWN, CHECK))
        self.next_btn.setEnabled(not busy and self._can_next())
        n_check = self.tc.counts()["check"] if p == CHECK and self.mode == "one" and self.tc is not None else 0
        self.next_btn.setText(f"Next ({n_check} to check) >" if n_check else "Next >")
        self.make_btn.setVisible(p == READY)
        self.make_btn.setEnabled(not busy and self._ready_ok)
        self.close_btn.setVisible(p == DONE)
        self.open_folder_btn.setVisible(p == DONE)
        self.open_report_btn.setVisible(p == DONE and self.mode == "all")
        self.open_map_btn.setVisible(p == DONE and self.mode == "one" and self.open_map is not None)
        self.stop_btn.setVisible(busy)
        for i, page in enumerate(self.pages):
            page.widget().setEnabled(not busy or i == MAKING)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._shown_once:
            self._shown_once = True
            if self.folder_edit.text().strip() and self.scan is None:
                QTimer.singleShot(0, self._auto_scan)

    def _auto_scan(self):
        """The folder given (or last used) is looked at as soon as the window shows."""
        if not self._busy and self.scan is None and self.isVisible() and self.stack.currentIndex() == FILES:
            self._guard(self.scan_now, "looking at your files")()


# ----------------------------------------------------------------------------------------------- words of the screens
def found_html(scan):
    """Screen 1's "I found:" and "Not used:", each file with its proof (Item.evidence)."""
    esc = html.escape
    out = ["<p style='margin:0'><b>I found:</b></p><ul style='margin-top:2px; margin-bottom:4px'>"]
    any_found = False
    for role in ROLE_ORDER:
        items = scan.of_role(role)
        if not items:
            if role in ("barangays", "pop", "roads"):
                miss = {"barangays": "Barangay map: not found", "pop": "POP files: not found",
                        "roads": "Roads: not found (optional: without them the territories are straight cuts)"}[role]
                out.append(f"<li>[&nbsp;&nbsp;] {esc(miss)}</li>")
            continue
        any_found = True
        what = inputs.ROLES.get(role, role)
        opt = " (optional)" if role in OPTIONAL else ""
        if role == "pop" and len(items) > 3:
            one_each = all(len(it.towns) == 1 for it in items)
            names = _names([it.name for it in items], 4)
            out.append(f"<li>[x] <b>POP files</b>: {len(items):,}{', one per town' if one_each else ''} "
                       f"({esc(names)})</li>")
            continue
        for it in items:
            out.append(f"<li>[x] <b>{esc(what)}</b>{opt}: {esc(it.name)}, {esc(it.evidence)}</li>")
    out.append("</ul>")
    no_codes = [] if scan.of_role("barangays") else scan.of_role("barangay_names")
    notes = list(scan.problems) + [p for it in scan.of_role("broken") + no_codes for p in it.problems]
    if notes:
        out.append("<p style='margin:0'><b>Please look at:</b></p><ul style='margin-top:2px; margin-bottom:4px'>")
        out += [f"<li>{esc(f.text)} {esc(f.fix)}</li>" for f in notes]
        out.append("</ul>")
    unused = [(it.name, it.evidence or inputs.ROLES.get(it.role, "")) for it in scan.items
              if it.role in ("barangay_names", "broken")]
    unused += [(os.path.basename(p), why) for p, why in scan.unused]
    if unused:
        shown = unused[:12]
        text = "; ".join(f"{esc(n)} ({esc(w)})" for n, w in shown)
        if len(unused) > len(shown):
            text += f"; and {len(unused) - len(shown):,} more"
        out.append(f"<p style='margin-top:4px'><b>Not used:</b> {text}</p>")
    if not any_found and not unused:
        out = ["<p>I found no map, POP or other file in this folder.</p>"]
    return "".join(out)


def plan_html(tc):
    """W-N7 on screen 3: how the temporary territories will be made, barangay by barangay (from the planner)."""
    if tc is None:
        return ""
    head = "<b>How the temporary territories will be made:</b>"
    if not tc.plan:
        if not tc.can_make:
            return f"{head} worked out once nothing is left to fix first."
        return f"{head} not worked out (see the rows above)."
    counts = {}
    for way in tc.plan.values():
        counts[way] = counts.get(way, 0) + 1
    rows = []
    for way in ("streets", "straight", "islands", "whole", "none"):
        n = counts.get(way, 0)
        if n:
            rows.append(f"<tr><td align='right'>{n:,}</td><td>&nbsp;barangay{'s' if n != 1 else ''}&nbsp;&nbsp;</td>"
                        f"<td>{html.escape(inputs.WAYS[way])}</td></tr>")
    return f"{head}<table cellspacing='0' cellpadding='1'>{''.join(rows)}</table>"


def _territories(tc):
    """The temporary territories the check expects: one per mother precinct of each barangay that will be drawn."""
    if tc.plan:
        return sum(tc.mothers.get(c, 0) for c, w in tc.plan.items() if w != "none")
    return sum(tc.mothers.values())


def ready_one_html(tc, district=""):
    files = batch.town_files(tc)
    what = {"gpkg": "your town's map file", "qgz": "the QGIS project that shows it",
            "report": "what I found and what I made"}
    rows = "".join(f"<tr><td>{html.escape(breakable(files[k]))}&nbsp;&nbsp;</td><td>{what[k]}</td></tr>"
                   for k in ("gpkg", "qgz", "report"))
    n_check = tc.counts()["check"]
    pt = tc.pop_totals or {}
    terr = _territories(tc)
    text = (f"<p style='margin-bottom:2px'><b>I will make:</b></p><table cellspacing='0' cellpadding='1'>{rows}</table>"
            f"<p>{_n(len(tc.barangays), 'barangay')}, {terr:,} temporary territor{'y' if terr == 1 else 'ies'}, POP of "
            f"{_n(pt.get('est_rows', 0), 'precinct')}."
            + (f" {_n(n_check, 'thing')} to check stay{'s' if n_check == 1 else ''} listed in 4 Check." if n_check
               else "")
            + (f" District: {html.escape(district)}." if district else "")
            + f"</p><p>This takes about {max(1, round(tc.estimate_s or 0)):,} seconds. Nothing is overwritten.</p>")
    return text


def ready_all_html(plan, pname, folder):
    esc = html.escape
    make, fix, made = plan["make"], plan["fix"], plan["made"]
    parts = [f"<p>I will make <b>{_n(len(make), 'kit folder')}</b> (EO_Kit_&lt;Town&gt;), one per town of "
             f"{esc(pname)}: {esc(_names([tc.name for tc in make], 8)) or 'none'}.</p>",
             f"<p>Each kit folder holds the {esc(KIT_WORDS.split(': ', 1)[1])}</p>"]
    if fix:
        parts.append(f"<p>I will skip {len(fix):,} with something to fix first: "
                     f"{esc(_names([tc.name for tc in fix], 8))}.</p>")
    else:
        parts.append("<p>I will skip 0 with something to fix first.</p>")
    if made:
        parts.append(f"<p>{len(made):,} already made in this folder (kept as they are): "
                     f"{esc(_names([tc.name for tc in made], 8))}.</p>")
    else:
        parts.append("<p>0 already made.</p>")
    secs = sum((tc.estimate_s or 0) + 30 for tc in make)
    parts.append(f"<p>{esc(batch.REPORT_CSV)} lists every town. This takes about {max(1, round(secs / 60)):,} "
                 "minute(s) (guess). You can press Stop at any time: the towns made before it are kept.</p>")
    return "".join(parts)
