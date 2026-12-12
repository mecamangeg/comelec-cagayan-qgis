"""Province or district map... (1.3.0-beta10, Q13): a window beside the panel that makes the map of a province, of
one legislative district or of a region: towns shaded by registered voters, each with its precincts and voters, a
table, then one page per town (area_maps). It reads the data folder (barangay map, POP) and, if given, the folder of
the town folders for the Drawn column. It writes one PDF and nothing else."""

import os
import traceback

from qgis.core import Qgis, QgsMessageLog, QgsSettings
from qgis.PyQt.QtCore import Qt, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import (QApplication, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLineEdit,
                                 QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget)

from . import area_maps, inputs, layouts
from .compat import as_written, exec_dialog, log_text, plain_box
from .dialogs import STATE_COLORS, Banner, FindingsTable
from .wizard import START_FOLDER, START_OUT, FoldersDialog, _existing, label

LOG_TAG = "COMELEC Cagayan QGIS"
AREA_OUT = "precinct_maker/area_out"       # the folder the last province or district map was saved in
AREA_PAPER = "precinct_maker/area_paper"
PAPERS = ("A2", "A3", "A1")                # A2 first: the recommended size (Q13)
LOG_WORDS = "The details are in the QGIS log (View > Panels > Log Messages, tab COMELEC Cagayan QGIS)."


def _named(widget, name, tip=""):
    widget.setAccessibleName(name)
    if tip:
        widget.setToolTip(as_written(tip))
    return widget


class AreaMapDialog(QDialog):
    """Look at the data folder, choose the province, district or region, Check first, Make the PDF, Open the PDF.
    Long steps run on the main thread with progress and Stop, as in Start a town."""

    def __init__(self, parent=None, folder=None, kits_folder=None, out_folder=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle("Province or district map")
        self.setModal(False)
        self.scan = self.plan = self.result = None
        self.errors = []
        self.extra = {}             # {kind: path} of "My files are in different folders..."
        self._busy = self._stop_asked = False
        self._browse_btns = []      # each row's Browse... (_row): off while a step runs
        s = QgsSettings()
        lay = QVBoxLayout(self)
        lay.addWidget(label("A map of your province, of one legislative district, or of the region: the towns shaded "
                             "by registered voters, each with its precincts and voters, a table, then one page per "
                             "town. Boundaries are indicative. It reads your files and writes one PDF; nothing else "
                             "is changed."))
        form = QFormLayout()
        self.folder_edit = QLineEdit(folder if folder is not None else (s.value(START_FOLDER, "") or ""))
        _named(self.folder_edit, "Data folder", "The folder with the barangay map and the POP files")
        self.look_btn = _named(QPushButton("Look"), "Look at the data folder",
                               "Find the barangay map and the POP files in the folder (nothing is changed)")
        self.look_btn.clicked.connect(lambda: self._guard(self.look, "looking at the folder"))
        form.addRow("Data folder", self._row(self.folder_edit, "Folder with your files", self.look_btn))
        self.other_btn = _named(QPushButton("My files are in different folders..."),
                                "My files are in different folders",
                                "Choose where the barangay map or the POP files are, when they are not in the data "
                                "folder")
        self.other_btn.clicked.connect(lambda: self._guard(self.choose_other_folders, "choosing the folders"))
        form.addRow("", self.other_btn)
        self.found_label = label()
        self.found_label.setAccessibleName("What was found")
        form.addRow("", self.found_label)
        self.scope = _named(QComboBox(), "Map of", "The province, a legislative district, or the region")
        self.scope.currentIndexChanged.connect(self._changed)
        form.addRow("Map of", self.scope)
        kits = kits_folder if kits_folder is not None else (s.value(START_OUT, "") or "")
        self.kits_edit = QLineEdit(kits)
        _named(self.kits_edit, "Precincts drawn in",
               "Optional: the folder of the town folders. The table's Drawn column counts the precincts drawn in "
               "each town's map file. Empty: Drawn shows '-'.")
        self.kits_edit.textChanged.connect(self._changed)
        form.addRow("Drawn in (optional)", self._row(self.kits_edit, "Folder of the town folders"))
        self.paper = _named(QComboBox(), "Paper",
                            "A2 is recommended. A3 and A1 print the same pages, smaller or larger.")
        self.paper.addItems([p for p in PAPERS if p in layouts.PAPERS])
        self.paper.setItemText(0, "A2 (recommended)")
        old = s.value(AREA_PAPER, "A2") or "A2"
        self.paper.setCurrentIndex(max(0, list(PAPERS).index(old) if old in PAPERS else 0))
        self.paper.currentIndexChanged.connect(self._changed)
        form.addRow("Paper", self.paper)
        out = out_folder if out_folder is not None else (
            s.value(AREA_OUT, "") or os.path.join(os.path.expanduser("~"), "Documents", "COMELEC", "Maps"))
        self.out_edit = QLineEdit(out)
        _named(self.out_edit, "Save in", "The folder the PDF is saved in")
        form.addRow("Save in", self._row(self.out_edit, "Save in"))
        lay.addLayout(form)

        self.banner = Banner()
        lay.addWidget(self.banner)
        self.table = FindingsTable()
        lay.addWidget(self.table, 1)
        self.busy_box = QWidget()
        bb = QHBoxLayout(self.busy_box)
        bb.setContentsMargins(0, 0, 0, 0)
        self.busy_label = label()
        self.busy_bar = QProgressBar()
        self.stop_btn = _named(QPushButton("Stop"), "Stop")
        self.stop_btn.clicked.connect(self.stop)
        bb.addWidget(self.busy_label, 1)
        bb.addWidget(self.busy_bar, 1)
        bb.addWidget(self.stop_btn)
        self.busy_box.setVisible(False)
        lay.addWidget(self.busy_box)
        self.message_label = label()
        self.message_label.setAccessibleName("Message")
        self.message_label.setVisible(False)
        lay.addWidget(self.message_label)
        row = QHBoxLayout()
        self.check_btn = _named(QPushButton("Check first"), "Check the province or district map first",
                                "See what the map would print and what is missing (nothing is made)")
        self.check_btn.clicked.connect(lambda: self._guard(self.check_first, "checking the map"))
        self.make_btn = _named(QPushButton("Make the PDF"), "Make the province or district map PDF")
        self.make_btn.clicked.connect(lambda: self._guard(self.make_pdf, "making the map"))
        self.open_btn = _named(QPushButton("Open the PDF"), "Open the province or district map PDF")
        self.open_btn.clicked.connect(self.open_pdf)
        self.close_btn = _named(QPushButton("Close"), "Close")
        self.close_btn.clicked.connect(self.close)
        for b in (self.check_btn, self.make_btn, self.open_btn):
            row.addWidget(b)
        row.addStretch(1)
        row.addWidget(self.close_btn)
        lay.addLayout(row)
        self.resize(760, 640)
        self._sync()

    # ------------------------------------------------------------------------------------------------ the parts
    def _row(self, edit, title, extra=None):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(edit, 1)
        browse = _named(QPushButton("Browse..."), f"Browse: {title}")
        browse.clicked.connect(lambda: self._browse(edit, title))
        self._browse_btns.append(browse)
        h.addWidget(browse)
        if extra is not None:
            h.addWidget(extra)
        return w

    def _browse(self, edit, title):
        path = QFileDialog.getExistingDirectory(self, title, _existing(edit.text().strip()))
        if path:
            edit.setText(path)

    def _folder(self, edit):
        text = edit.text().strip()
        return os.path.abspath(os.path.expanduser(text)) if text else ""

    def chosen(self):
        """(kind, key) of the Map of box, or None. The box keeps 'kind|key' (key: 'PH02015|3rd ...' for a district)."""
        data = self.scope.currentData()
        return tuple(data.split("|", 1)) if data else None

    def settings(self):
        return {"paper": PAPERS[self.paper.currentIndex()]}

    def _sync(self):
        free = not self._busy
        for w in (self.folder_edit, self.look_btn, self.other_btn, self.kits_edit, self.paper, self.out_edit,
                  *self._browse_btns):
            w.setEnabled(free)
        self.scope.setEnabled(free and self.scope.count() > 0)
        self.check_btn.setEnabled(free and self.chosen() is not None)
        self.make_btn.setEnabled(free and self.chosen() is not None)
        self.open_btn.setEnabled(free and bool(self.result) and os.path.exists(self.result.path))
        self.close_btn.setEnabled(free)

    def _changed(self, *_a):
        """A new choice: the last check no longer holds."""
        self.plan = None
        self.table.set_findings([])
        self.banner.set_state("", "")
        self._sync()

    def say(self, text, error=False):
        self.message_label.setText(text or "")
        self.message_label.setStyleSheet(f"color: {STATE_COLORS['fix']};" if error else "")
        self.message_label.setVisible(bool(text))

    def _caught(self):
        detail = traceback.format_exc()
        self.errors.append(detail)
        QgsMessageLog.logMessage(log_text(detail), LOG_TAG, Qgis.MessageLevel.Critical)

    def _guard(self, fn, what):
        """A button's action under the plain-error net: an AreaError is said as it is; anything else goes to the log
        and one sentence to the window."""
        try:
            return fn()
        except area_maps.AreaError as e:
            self.say(str(e), error=True)
        except Exception:  # noqa: BLE001 - the last net under every button of the window
            self._caught()
            self.say(f"Something went wrong while {what}. Nothing was made and your files were not changed. "
                     f"{LOG_WORDS}", error=True)
        return None

    def _run(self, fn, text):
        """A long step on the main thread: progress shown, Stop on, the rest of the window off."""
        self._busy, self._stop_asked = True, False
        self.say("")
        self.busy_label.setText(text)
        self.busy_bar.setRange(0, 0)
        self.stop_btn.setEnabled(True)
        self.busy_box.setVisible(True)
        self._sync()
        QApplication.processEvents()
        try:
            return fn()
        finally:
            self._busy = False
            self.busy_box.setVisible(False)
            self._sync()

    def _scan_progress(self, fraction, text):
        if fraction is None:
            self.busy_bar.setRange(0, 0)
        else:
            self.busy_bar.setRange(0, 100)
            self.busy_bar.setValue(max(0, min(100, int(fraction * 100))))
        if text and not self._stop_asked:
            self.busy_label.setText(text)
        QApplication.processEvents()

    def _town_progress(self, i, n, name):
        self._scan_progress(i / n if n else None, f"Reading {name} ({i + 1} of {n})...")

    def _writing(self):
        """The PDF itself is being written: QGIS cannot stop that part, so Stop is off and the window says so."""
        self.stop_btn.setEnabled(False)
        self._scan_progress(None, "Writing the PDF (this part cannot be stopped)...")

    def cancelled(self):
        return self._stop_asked

    def stop(self):
        if self._busy and self.stop_btn.isEnabled():
            self._stop_asked = True
            self.stop_btn.setEnabled(False)
            self.busy_label.setText("Stopping...")

    def closeEvent(self, event):
        if self._busy:          # a long step is running: Stop first, the window stays
            self.stop()
            event.ignore()
            return
        super().closeEvent(event)

    # ------------------------------------------------------------------------------------------------ the buttons
    def choose_other_folders(self):
        dlg = FoldersDialog(self, self.extra)
        dlg.setWindowTitle("Province or district map - my files are in different folders")
        if exec_dialog(dlg):
            self.extra = dlg.paths()
            return self.look()
        return None

    def set_folder(self, folder, extra=None):
        """Without clicks: the folder (and the other folders, {kind: path}) set, then looked at."""
        self.folder_edit.setText(folder or "")
        if extra is not None:
            self.extra = dict(extra)
        return self.look()

    def look(self):
        """Look: inputs.scan_folder, then the Map of box lists what the folder can map."""
        folder = self._folder(self.folder_edit)
        extra = [p for p in self.extra.values() if p]
        if (folder and not os.path.isdir(folder)) or not (folder or extra):
            self.say("Choose the folder with your files (the barangay map and the POP files), then press Look.",
                     error=True)
            return None
        missing = [p for p in extra if not os.path.exists(p)]
        if missing:
            self.say(f"I cannot find {missing[0]}. Choose it again with My files are in different folders...",
                     error=True)
            return None
        scan = self._run(lambda: inputs.scan_folder(folder, extra_paths=extra, progress=self._scan_progress,
                                                    cancelled=self.cancelled),
                         "Looking at your files...")
        if scan is None:
            return None
        if getattr(scan, "stopped", False):
            self.say("Stopped. Press Look again to look at the whole folder.")
            return None
        if folder:
            QgsSettings().setValue(START_FOLDER, folder)
        self.scan, self.result = scan, None
        old = self.chosen()
        self.scope.blockSignals(True)
        self.scope.clear()
        for kind, key, label in area_maps.scopes(scan):
            word = {"province": "Province", "district": "District", "region": "Region"}[kind]
            self.scope.addItem(f"{word}: {label}", f"{kind}|{key}")
        if old is not None:
            i = self.scope.findData("|".join(old))
            if i >= 0:
                self.scope.setCurrentIndex(i)
        self.scope.blockSignals(False)
        self._changed()
        n_towns = sum(1 for t in scan.towns.values() if t.maps)
        n_pop = sum(1 for t in scan.towns.values() if t.maps and t.pops)
        if not self.scope.count():
            self.found_label.setText("No barangay map with PSGC codes was found in the folder: nothing to map yet.")
        else:
            self.found_label.setText(f"Found {n_towns} town{'s' if n_towns != 1 else ''} on the barangay map, "
                                     f"{n_pop} with POP. Choose what to map, then press Check first.")
        return scan

    def check_first(self):
        """Check first: area_maps.plan_area. Changes nothing anywhere."""
        if self.scan is None or self.chosen() is None:
            self.say("Press Look first.", error=True)
            return None
        kind, key = self.chosen()
        plan = self._run(lambda: area_maps.plan_area(self.scan, kind, key, self.settings(),
                                                     self._folder(self.kits_edit) or None, self._town_progress,
                                                     self.cancelled),
                         "Checking the map...")
        self.plan = plan
        state, words = plan.verdict()
        self.banner.set_state(state, words)
        self.table.set_findings(plan.findings)
        self._sync()
        return plan

    def make_pdf(self):
        """Make the PDF. A town with no POP (FIX FIRST): ask before making it marked DRAFT."""
        if self.scan is None or self.chosen() is None:
            self.say("Press Look first.", error=True)
            return None
        plan = self.plan or self.check_first()
        if plan is None:
            return None
        if plan.blocked_text:
            self.say(plan.blocked_text, error=True)
            return None
        mode = "clean"
        if plan.fix_units():
            if not self.ask_draft(plan):
                return None
            mode = "draft"
        out = self._folder(self.out_edit)
        if not out:
            self.say("Choose the folder to save the map in.", error=True)
            return None
        os.makedirs(out, exist_ok=True)
        kind, key = self.chosen()
        res = self._run(lambda: area_maps.make_area(self.scan, kind, key, self.settings(),
                                                    self._folder(self.kits_edit) or None, mode, out,
                                                    progress=self._town_progress, cancelled=self.cancelled,
                                                    writing=self._writing),
                        "Making the map...")
        self.result = res
        s = QgsSettings()
        s.setValue(AREA_OUT, out)
        s.setValue(AREA_PAPER, self.settings()["paper"])
        draft = f", marked DRAFT ({', '.join(res.draft_names)} without POP)" if res.draft_names else ""
        renamed = (f" A file of that name was open or locked, so it was saved as {os.path.basename(res.path)}."
                   if res.renamed else "")
        self.banner.set_state("check" if res.draft_names else "good",
                              f"Made: {res.pages} page{'s' if res.pages != 1 else ''}{draft}, saved in {out}.{renamed}")
        self._sync()
        return res

    def ask_draft(self, plan):
        """FIX FIRST: Make it marked DRAFT, or Cancel (the default)."""
        bad = plan.fix_units()
        names = ", ".join(u.name for u in bad)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("No POP yet")
        box.setText(f"{len(bad)} {'town has' if len(bad) == 1 else 'towns have'} no POP yet: {names}.")
        box.setInformativeText("The map can be made now, marked DRAFT in red on the first page and on those towns' "
                               "pages, with _DRAFT in the file name. Do not hand out a DRAFT map as final.")
        plain_box(box)
        draft = box.addButton("Make it marked DRAFT", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)
        exec_dialog(box)
        return box.clickedButton() is draft

    def open_pdf(self):
        if self.result and os.path.exists(self.result.path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.result.path))
