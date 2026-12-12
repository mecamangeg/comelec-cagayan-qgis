"""Receive a returned map... (1.4.0, phase 4): the provincial office's window, beside the panel (full mode; 1 Setup,
under Start a town).

The office chooses the EO's return ZIP (made by Send back, step 7 of EO mode) and the folder of its kits (Start all's
folder, with Kits_index.csv). Open the return unpacks it beside the ZIP with the office's own kit as issued
(returns.receive) and opens its map file here. The window then lists the barangays: what changed since the kit, how
many precincts the EO checked, and the office's decision. Show on map draws the kit's outlines (red, dashed) and the
EO's (blue). Accept records Province accepted (EBAD accepted on EBAD's computer) for every precinct of the barangay;
Send back... asks why, for the EO. Make the reply for the EO writes the decisions to a CSV beside the return. Nothing
in the EO's ZIP changes."""

import os

from qgis.core import QgsGeometry, QgsSettings
from qgis.gui import QgsRubberBand
from qgis.PyQt.QtCore import Qt, QUrl
from qgis.PyQt.QtGui import QColor, QDesktopServices
from qgis.PyQt.QtWidgets import (QAbstractItemView, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QHeaderView,
                                 QLineEdit, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
                                 QWidget)

from . import pop_check, returns
from .compat import as_written
from .wizard import START_OUT, label

TITLE = "Receive a returned map"              # the window's title
ASK_TITLE = "COMELEC Cagayan QGIS"             # its questions and messages, as the add-on's others
RETURN_DIR = "precinct_maker/return_dir"      # the folder the last return ZIP was chosen in
RETURN_KITS = "precinct_maker/return_kits"    # the folder of the office's kits (default: Start all's folder)
HEADERS = ["Barangay", "What changed", "Checked by the EO", "Decision"]


def _named(widget, name, tip=""):
    widget.setAccessibleName(name)
    if tip:
        widget.setToolTip(as_written(tip))
    return widget


def _button(text, slot, name=None, tip=""):
    b = _named(QPushButton(text), name or text, tip)
    b.setAutoDefault(False)
    b.clicked.connect(slot)
    return b


def summary_text(res, rows, n_kinds):
    """The return in plain words (a plain-text label): town, kit, when it was sent back, POP, atlas, full-mode use,
    whether the kit as issued was found, a newer kit, and the decisions so far."""
    m = res["manifest"]
    lines = [f"{m.get('town') or 'The town'}: kit {m.get('kit_id') or '(no kit ID)'}"
             + (f", issued {m['kit_version']}" if m.get("kit_version") else "")
             + f". Sent back {m.get('returned_at') or '(day not stated)'}"
             + (f" with the add-on {m['addon_version']}" if m.get("addon_version") else "") + "."]
    if m.get("pop_file") or m.get("pop_date"):
        day = pop_check.date_words(m["pop_date"]) if m.get("pop_date") else "date not stated in the file"
        lines.append(f"POP: {m.get('pop_file') or '(file not named)'}, {day}.")
    if m.get("atlas"):
        state = {True: "made after the last change", False: "OLDER than the map: ask the EO for a new atlas",
                 None: "not known whether it shows the last change"}[m.get("atlas_current")]
        lines.append(f"Atlas: {m['atlas']} ({state}).")
    else:
        lines.append("No atlas in the return: ask the EO to make the atlas (step 6) and send back again.")
    if res["mode_log"]:
        lines.append("Full mode was used on this map before it came back: " + "; ".join(res["mode_log"][-5:]) + ".")
    else:
        lines.append("Full mode was never used on this map before it came back.")
    if res["kit"]:
        lines.append("What changed is compared with the office's own kit as issued.")
    else:
        lines.append("THE KIT AS ISSUED WAS NOT FOUND in the kits folder, so what changed cannot be shown. Choose the "
                     "folder of the kits (with Kits_index.csv, or EO_Kit_" + (m.get("town") or "<Town>")
                     + ") and press Open the return again.")
    if res.get("newer"):
        lines.append(f"A newer kit of this town was issued on {res['newer']['issued']} ({res['newer']['kit_id']}): "
                     "this return is of an older kit.")
    lines.append(f"{len(rows)} barangays: {n_kinds['accepted']} accepted, {n_kinds['sent back']} sent back, "
                 f"{n_kinds['']} to decide" + (f", {n_kinds['replaced']} replaced" if n_kinds["replaced"] else "")
                 + ".")
    return "\n".join(lines)


def detail_text(e):
    """One barangay in plain words: its decision, what changed, and each precinct's stage."""
    if e["stage"]:
        head = f"{e['brgy']}: {e['stage']} on {e['day']}" + (f" by {e['who']}" if e["who"] else "") \
            + (f" ({e['reason']})" if e["reason"] else "") + "."
    else:
        head = f"{e['brgy']}: not decided yet."
    lines = [head]
    if e["changes"]:
        lines.append("What changed since the kit:")
        lines += [f"  {r['prc'] or r['vc']}: {returns.describe(r)}" for r in e["changes"]]
    else:
        lines.append("No change since the kit (or the kit as issued was not found).")
    if e["precincts"]:
        lines.append("The precincts: " + ", ".join(f"{no} {returns.stage_words(e['stages'].get(no))}"
                                                   for no in e["precincts"]) + ".")
    else:
        lines.append("No precinct on the map.")
    return "\n".join(lines)


class ReturnDialog(QDialog):
    """Choose the return and the kits folder, Open the return, then decide barangay by barangay."""

    def __init__(self, dock, zip_path=None, kits=None):
        super().__init__(dock, Qt.WindowType.Window)
        self.dock = dock
        self.setWindowTitle(TITLE)
        self.setModal(False)
        self.res, self.items, self._bands = None, [], []
        s = QgsSettings()
        lay = QVBoxLayout(self)
        lay.addWidget(label("Open an EO's returned map (the ZIP their Send back made) to see what changed since the "
                            "kit, barangay by barangay, then accept each barangay or send it back with a reason. The "
                            "return is unpacked beside the ZIP; the ZIP itself does not change."))
        form = QFormLayout()
        self.zip_edit = QLineEdit(zip_path or "")
        _named(self.zip_edit, "Return ZIP", "The ZIP the EO sent back (<Town>_return_<date>.zip)")
        form.addRow("Return ZIP", self._row(self.zip_edit, self.choose_zip, "Choose the return ZIP"))
        self.kits_edit = QLineEdit(kits if kits is not None else
                                   (s.value(RETURN_KITS, "") or s.value(START_OUT, "") or ""))
        _named(self.kits_edit, "Kits folder", "The folder of the office's kits: Start all's folder, with "
               "Kits_index.csv, or the folder with EO_Kit_<Town>")
        form.addRow("Kits folder", self._row(self.kits_edit, self.choose_kits, "Choose the kits folder"))
        lay.addLayout(form)
        self.open_btn = _button("Open the return", lambda: self._guard(self.open_return), tip=(
            "Unpack the return beside its ZIP with the office's kit as issued, and open its map here"))
        lay.addWidget(self.open_btn)
        self.summary = label()                  # plain text: the town, kit and POP names come from the EO's file
        _named(self.summary, "About this return")
        lay.addWidget(self.summary)
        self.table = _named(QTableWidget(0, len(HEADERS)), "Barangays of the return")
        self.table.setHorizontalHeaderLabels(HEADERS)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(lambda: self._guard(self._selected))
        lay.addWidget(self.table, 1)
        self.detail = label()                   # plain text, as the summary
        _named(self.detail, "The barangay chosen")
        lay.addWidget(self.detail)
        row = QHBoxLayout()
        self.show_btn = _button("Show on map", lambda: self._guard(self.show_on_map), "Show the barangay on the map",
                                "Zoom to the barangay: the kit's outlines red and dashed, the EO's blue")
        self.accept_btn = _button("Accept", lambda: self._guard(self.accept_barangay), "Accept the barangay",
                                  "Every precinct of the barangay: Province accepted (EBAD accepted on EBAD's "
                                  "computer)")
        self.back_btn = _button("Send back...", lambda: self._guard(self.send_back_barangay), "Send back the barangay",
                                "Every precinct of the barangay: Sent back, with the reason the EO reads in the reply")
        for b in (self.show_btn, self.accept_btn, self.back_btn):
            row.addWidget(b)
        lay.addLayout(row)
        self.replace_btn = _button("Mark replaced by the newer kit", lambda: self._guard(self.mark_replaced),
                                   tip="Every precinct of this return: Replaced, by the newer kit of the town")
        self.replace_btn.setVisible(False)
        lay.addWidget(self.replace_btn)
        bottom = QHBoxLayout()
        self.reply_btn = _button("Make the reply for the EO", lambda: self._guard(self.make_reply), tip=(
            "A CSV beside the return: each barangay's decision and reason, for the EO"))
        self.folder_btn = _button("Open the folder", lambda: self._guard(self.open_folder), tip=(
            "The folder the return was unpacked in"))
        close = _button("Close", self.close, "Close the window")
        for b in (self.reply_btn, self.folder_btn, close):
            bottom.addWidget(b)
        lay.addLayout(bottom)
        self.resize(620, 640)
        self._enable()

    def _row(self, edit, slot, name):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(edit, 1)
        h.addWidget(_button("Choose...", lambda: self._guard(slot), name))
        return w

    def _guard(self, fn):
        try:
            return fn()
        except Exception:  # noqa: BLE001 - one plain sentence; the details in the log
            from .dock import unexpected
            unexpected(self)
            return None

    def _enable(self):
        e = self.current()
        ok = self.res is not None and self._ws() is not None
        for b in (self.show_btn, self.accept_btn, self.back_btn):
            b.setEnabled(ok and e is not None)
        self.reply_btn.setEnabled(ok)
        self.folder_btn.setEnabled(self.res is not None)

    def _ws(self):
        """The open workspace, when it is this return's map file."""
        ws = self.dock.ws
        if ws is None or self.res is None or not ws.gpkg:
            return None
        same = os.path.normcase(os.path.abspath(ws.gpkg)) == os.path.normcase(os.path.abspath(self.res["gpkg"]))
        return ws if same else None

    # ------------------------------------------------------------------ choosing
    def choose_zip(self):
        start = os.path.dirname(self.zip_edit.text()) or QgsSettings().value(RETURN_DIR, "") or ""
        path, _f = QFileDialog.getOpenFileName(self, "Choose the return ZIP", start, "Return ZIP (*.zip)")
        if path:
            self.zip_edit.setText(path)
            QgsSettings().setValue(RETURN_DIR, os.path.dirname(path))
        return path

    def choose_kits(self):
        path = QFileDialog.getExistingDirectory(self, "Choose the kits folder", self.kits_edit.text() or "")
        if path:
            self.kits_edit.setText(path)
        return path

    # ------------------------------------------------------------------ opening
    def open_return(self):
        """Unpack the return (returns.receive) and open its map file in this QGIS. Returns receive's result, or
        None."""
        from .dock import Busy
        path = self.zip_edit.text().strip()
        if not path or not os.path.isfile(path):
            QMessageBox.warning(self, ASK_TITLE, "Choose the return ZIP first (Choose...).")
            return None
        kits = self.kits_edit.text().strip()
        if kits:
            QgsSettings().setValue(RETURN_KITS, kits)
        try:
            with Busy():
                res = returns.receive(path, kits=[kits] if kits else [])
        except returns.ReturnError as exc:
            QMessageBox.warning(self, ASK_TITLE, as_written(str(exc)))
            return None
        self.res = res
        if self._ws() is None:            # its map is not open yet (opened again: the map stays as it is)
            with Busy():
                self.dock._load(res["gpkg"], "google_satellite")
        if self._ws() is None:
            QMessageBox.information(self, ASK_TITLE, as_written(
                f"The return was unpacked in {res['folder']}, but its map was not opened here (the open map was "
                "kept). Press Open the return again to open it."))
        self.fill()
        return res

    def fill(self, keep=None):
        """The summary and the list, from the map as it is now."""
        self._clear_bands()
        if self.res is None:
            return
        ws = self._ws()
        if ws is None:
            self.items = []
            self.table.setRowCount(0)
            self.summary.setText("The map open in QGIS is not this return. Press Open the return to open it again.")
            self.detail.setText("")
            self._enable()
            return
        rows = returns.changes(ws) if self.res["kit"] else None
        self.items = returns.by_barangay(ws, rows or [])
        kinds = {"accepted": 0, "sent back": 0, "replaced": 0, "": 0}
        for e in self.items:
            kinds[e["decision"]] += 1
        self.summary.setText(summary_text(self.res, self.items, kinds))
        self.replace_btn.setVisible(bool(self.res.get("newer")))
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.items))
        for i, e in enumerate(self.items):
            n = len(e["changes"])
            cells = [e["brgy"], f"{n} change{'s' if n != 1 else ''}" if n else "no change",
                     f"{len(e['eo_checked'])} of {len(e['precincts'])}", e["decision"] or "to decide"]
            for c, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if c == 3 and e["decision"]:
                    item.setForeground(QColor("#1b5e20" if e["decision"] == "accepted" else "#b71c1c"))
                self.table.setItem(i, c, item)
        self.table.blockSignals(False)
        pick = next((i for i, e in enumerate(self.items) if e["key"] == keep), None)
        if pick is None:
            pick = next((i for i, e in enumerate(self.items) if not e["decision"]), 0 if self.items else None)
        if pick is not None:
            self.table.selectRow(pick)
        self._selected()

    def current(self):
        model = self.table.selectionModel()
        rows = model.selectedRows() if model is not None else []
        i = rows[0].row() if rows else -1
        return self.items[i] if 0 <= i < len(self.items) else None

    def select(self, brgy):
        """Choose a barangay in the list by its name (or key). Returns True when found."""
        for i, e in enumerate(self.items):
            if brgy in (e["brgy"], e["key"]):
                self.table.selectRow(i)
                return True
        return False

    def _selected(self):
        e = self.current()
        self.detail.setText(detail_text(e) if e is not None else "")
        self._enable()

    # ------------------------------------------------------------------ the map
    def _clear_bands(self):
        canvas = self.dock.iface.mapCanvas()
        for b in self._bands:
            try:
                b.reset()
                canvas.scene().removeItem(b)
            except (RuntimeError, AttributeError):
                pass
        self._bands = []

    def _band(self, g, color, dashed=False):
        ws = self._ws()
        b = QgsRubberBand(self.dock.iface.mapCanvas(), g.type())
        b.setToGeometry(g, ws.crs)
        b.setColor(QColor(color))
        b.setFillColor(QColor(0, 0, 0, 0))
        b.setWidth(3)
        if dashed:
            b.setLineStyle(Qt.PenStyle.DashLine)
        b.show()
        self._bands.append(b)

    def show_on_map(self):
        """Zoom to the chosen barangay; each change: the kit's outline red and dashed, the EO's blue. Returns the
        barangay's key, or None."""
        from . import precincts as P
        ws, e = self._ws(), self.current()
        if ws is None or e is None:
            return None
        self._clear_bands()
        shapes = []
        b = next((b for b in ws.barangays.getFeatures() if P.brgy_key(b) == e["key"]), None)
        if b is not None and b.hasGeometry():
            shapes.append(QgsGeometry(b.geometry()))
            self._band(shapes[-1], "#a55a00", dashed=True)
        for r in e["changes"]:
            for g, color, dashed in ((r["old"], "#c62828", True), (r["new"], "#1565c0", False)):
                if g is not None and not g.isEmpty():
                    shapes.append(g)
                    self._band(g, color, dashed)
        if not shapes:
            return None
        self.dock.zoom_to(QgsGeometry.unaryUnion(shapes).boundingBox(), ws.crs)
        return e["key"]

    # ------------------------------------------------------------------ deciding
    def accept_barangay(self):
        """Accept the chosen barangay: Province accepted (EBAD accepted on EBAD's computer). Asks first when the EO
        did not check every precinct of it. Returns the numbers, or None."""
        ws, e = self._ws(), self.current()
        if ws is None or e is None:
            return None
        left = [no for no in e["precincts"] if no not in e["eo_checked"]]
        if left and QMessageBox.question(self, ASK_TITLE, as_written(
                f"The EO did not check {len(left)} of the {len(e['precincts'])} precincts of {e['brgy']} "
                f"({', '.join(left[:8])}{', ...' if len(left) > 8 else ''}). Accept {e['brgy']} all the same?")) \
                != QMessageBox.StandardButton.Yes:
            return None
        numbers = returns.decide(ws, e["key"], returns.office_stage())
        self.fill(keep=e["key"])
        self._next_open(e["key"])
        return numbers

    def send_back_barangay(self):
        """Send the chosen barangay back, with the reason the EO reads in the reply. Returns the numbers, or None."""
        from . import dock as D
        ws, e = self._ws(), self.current()
        if ws is None or e is None:
            return None
        reason, ok = D.ask_text(self, "Send back a barangay", f"Why is {e['brgy']} sent back? The EO reads this in the reply.",
                                "Send back", required=True)
        if not ok or not reason.strip():
            return None
        numbers = returns.decide(ws, e["key"], returns.SENT_BACK, reason=reason)
        self.fill(keep=e["key"])
        self._next_open(e["key"])
        return numbers

    def _next_open(self, after):
        """After a decision: the next barangay still to decide, if any."""
        keys = [x["key"] for x in self.items]
        start = keys.index(after) + 1 if after in keys else 0
        for i in list(range(start, len(self.items))) + list(range(0, start)):
            if not self.items[i]["decision"]:
                self.table.selectRow(i)
                return

    def mark_replaced(self):
        ws = self._ws()
        newer = (self.res or {}).get("newer")
        if ws is None or not newer:
            return None
        if QMessageBox.question(self, ASK_TITLE, as_written(
                f"Mark every precinct of this return Replaced, by the newer kit {newer['kit_id']} (issued "
                f"{newer['issued']})?")) != QMessageBox.StandardButton.Yes:
            return None
        numbers = returns.replace_all(ws, newer["kit_id"])
        self.fill()
        return numbers

    # ------------------------------------------------------------------ the reply
    def make_reply(self):
        ws = self._ws()
        if ws is None:
            return None
        res = returns.make_reply(ws, folder=self.res["folder"])
        left = f" {res['open']} barangays are not decided yet: the reply says so." if res["open"] else ""
        QMessageBox.information(self, ASK_TITLE, as_written(
            f"The reply is saved: {res['path']}. {res['accepted']} accepted, {res['sent_back']} sent back.{left} "
            "Send it to the EO with the barangays to fix."))
        return res

    def open_folder(self):
        if self.res is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.res["folder"]))

    def closeEvent(self, event):
        self._clear_bands()
        super().closeEvent(event)
