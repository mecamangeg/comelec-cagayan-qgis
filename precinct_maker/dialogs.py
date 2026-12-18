"""Dialogs: POP check and import (verdict, what will change, problems, column mapping), the shared check window, renumbering preview,
text report, choosing a voting center, and the barangay atlas's windows (choose several barangays; Check first; the
question before a DRAFT page; the atlas is ready)."""
import os

from qgis.gui import QgsFileWidget
from qgis.PyQt.QtCore import Qt, QTimer, QUrl
from qgis.PyQt.QtGui import QColor, QDesktopServices
from qgis.PyQt.QtGui import QFont
from qgis.PyQt.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                                 QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
                                 QListWidgetItem, QMessageBox, QPushButton,
                                 QTableWidget, QTableWidgetItem, QTabWidget, QTextBrowser, QTreeWidget,
                                 QTreeWidgetItem, QVBoxLayout, QWidget)

from . import atlas as atlas_mod
from . import pop_check
from . import pop_import
from .compat import as_written, exec_dialog, plain_box
from . import voting_centers as VCS

NONE = "(none)"


# The three levels are always written in words; the colour only helps (never by colour alone).
LEVEL_COLORS = {"fix": ("#b00020", "#fdeaea"), "check": ("#a55a00", "#fff3e0"), "note": ("#1a5fb4", "#e8f1fb")}
STATE_COLORS = {"fix": "#b00020", "check": "#a55a00", "good": "#1b6e2e"}   # banner: CANNOT BE USED YET / CAN BE / GOOD


def where_text(finding):
    """Where a finding is, in the PES's words: the file rows (the header is row 1), else the barangay and precinct."""
    rows = finding.rows_text()
    if rows:
        return ("Rows " if any(c in rows for c in ",-") else "Row ") + rows
    parts = [x for x in (finding.where.get("brgy"), finding.where.get("precinct")) if x]
    return ", ".join(parts) if parts else "Whole file"


class FitTable(QTableWidget):
    """A list in the panel that fits its width, however narrow the EO makes it: its words wrap, and its rows grow with
    them (1.5.0-beta2: on a laptop's panel the lists cut the barangays' names and what was found). `fit` is called once
    the list is filled, and by itself when its width changes."""
    NARROW = 0             # px: a list narrower than this has other columns

    def __init__(self, rows, columns, parent=None):
        super().__init__(rows, columns, parent)
        self.setWordWrap(True)
        self._rows_timer = QTimer(self)           # the rows once more, after a column got another width: Qt narrows
        self._rows_timer.setSingleShot(True)      # the last one a moment after the scroll bar came
        self._rows_timer.setInterval(0)
        self._rows_timer.timeout.connect(self.fit_rows)
        self.horizontalHeader().sectionResized.connect(lambda *_: self._rows_timer.start())

    def narrow(self):
        """By the list's own width, scroll bar included: by the room inside it, other columns could bring the scroll
        bar or take it away, and so change the columns back, for ever."""
        return self.width() < self.NARROW

    def heading(self, col, words, narrow):
        """The heading of a column whose cells are short: on a narrow list on two lines (`narrow`), so that its room goes
        to the other columns. A screen reader says it whole."""
        item = self.horizontalHeaderItem(col)
        item.setText(narrow if self.narrow() else words)
        item.setData(Qt.ItemDataRole.AccessibleTextRole, words)

    def share(self, most):
        """most: {column: the most of the width it takes}. Each gets what its words need, up to that; the column that
        stretches gets the rest."""
        head, width = self.horizontalHeader(), self.viewport().width()
        for col, part in most.items():
            need = max(self.sizeHintForColumn(col), head.sectionSizeHint(col)) + 1
            self.setColumnWidth(col, min(need, int(width * part)))

    def fit(self):
        self.fit_rows()

    def fit_rows(self):
        self.resizeRowsToContents()

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self.fit()


class FindingsTable(QTableWidget):
    """Level / Where / What is wrong / What to do, coloured by level. One table for every check window and for the
    Problems tab of the POP dialog. Each row keeps its finding (finding_at)."""
    HEADERS = ["Level", "Where", "What is wrong", "What to do"]

    def __init__(self, parent=None):
        super().__init__(0, 4, parent)
        self.setHorizontalHeaderLabels(self.HEADERS)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setWordWrap(True)
        self.verticalHeader().setVisible(False)
        hh = self.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.setAccessibleName("Problems found")
        self._findings = []

    def set_findings(self, findings):
        self._findings = list(findings)
        self.clearContents()
        self.setRowCount(len(self._findings))
        for r, f in enumerate(self._findings):
            fg, bg = LEVEL_COLORS[f.level]
            for c, text in enumerate((pop_check.LEVEL_WORDS[f.level], where_text(f), f.text, f.fix)):
                it = QTableWidgetItem(text)
                it.setBackground(QColor(bg))
                it.setForeground(QColor(fg if c == 0 else "#222222"))  # readable on the pale cell in dark themes
                if c == 0:
                    font = QFont()
                    font.setBold(True)
                    it.setFont(font)
                self.setItem(r, c, it)
        self.resizeRowsToContents()

    def finding_at(self, row):
        return self._findings[row] if 0 <= row < len(self._findings) else None

    def current_finding(self):
        return self.finding_at(self.currentRow())

    def level_count(self, level):
        return sum(1 for f in self._findings if f.level == level)


class Banner(QLabel):
    """The verdict in words and colour: one or two lines above a table."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWordWrap(True)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAccessibleName("Verdict")
        self.set_state("", "")

    def set_state(self, state, text):
        color = STATE_COLORS.get(state, "#444444")
        self.setStyleSheet(f"QLabel {{ color: {color}; font-weight: bold; padding: 4px; "
                           f"border: 1px solid {color}; border-radius: 3px; }}")
        self.setText(text)


def _write_text(path, text):
    """Write a whole file or none: `.part`, then the rename (never a half-written list)."""
    part = path + ".part"
    with open(part, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write(text)
    os.replace(part, path)


class CheckWindow(QDialog):
    """The one check window: a non-modal tool window with the banner, the findings table, Show me where, Check again,
    Save list... and ONE action button named by the caller (`action_text`; None for no action). Enter means Close
    while any FIX FIRST row exists. Subclasses (or the caller) give `run_check()` -> {'verdict', 'state', 'findings'}
    and may give `list_text(result)` for Save list... and `on_show(finding)` for Show me where."""

    def __init__(self, title, parent=None, action_text=None, on_action=None, on_show=None, run_check=None):
        super().__init__(parent, Qt.WindowType.Tool | Qt.WindowType.WindowTitleHint | Qt.WindowType.WindowCloseButtonHint)
        self.setWindowTitle(title)
        self.setModal(False)
        self._on_action, self._on_show, self._run = on_action, on_show, run_check
        self.check_result = None
        lay = QVBoxLayout(self)
        self.banner = Banner()
        lay.addWidget(self.banner)
        self.table = FindingsTable()
        self.table.itemSelectionChanged.connect(self._selection_changed)
        lay.addWidget(self.table, 1)
        row = QHBoxLayout()
        self.show_btn = QPushButton("Show me where")
        self.show_btn.setAccessibleName("Show me where")
        self.show_btn.clicked.connect(self.show_where)
        self.again_btn = QPushButton("Check again")
        self.again_btn.setAccessibleName("Check again")
        self.again_btn.clicked.connect(self.refresh)
        self.save_btn = QPushButton("Save list...")
        self.save_btn.setAccessibleName("Save the list")
        self.save_btn.clicked.connect(self.save_list)
        for b in (self.show_btn, self.again_btn, self.save_btn):
            b.setAutoDefault(False)
            row.addWidget(b)
        row.addStretch(1)
        self.action_btn = QPushButton(action_text or "")
        self.action_btn.setAccessibleName(action_text or "Action")
        self.action_btn.setVisible(bool(action_text))
        self.action_btn.clicked.connect(self._action)
        self.close_btn = QPushButton("Close")
        self.close_btn.setAccessibleName("Close")
        self.close_btn.clicked.connect(self.close)
        row.addWidget(self.action_btn)
        row.addWidget(self.close_btn)
        lay.addLayout(row)
        self.resize(720, 460)
        self.show_btn.setEnabled(False)

    # -- to override
    def run_check(self):
        return self._run() if self._run else {"verdict": "", "state": "good", "findings": []}

    def list_text(self, result):
        return pop_check.report_csv(result)

    def action_enabled(self, result):
        return result["state"] != "fix"

    # -- behaviour
    def refresh(self, *_):
        self.set_result(self.run_check())

    def set_result(self, result):
        self.check_result = result
        self.banner.set_state(result["state"], result["verdict"])
        self.table.set_findings(result["findings"])
        fixing = result["state"] == "fix"
        self.action_btn.setEnabled(self.action_enabled(result))
        # Enter closes while anything must be fixed first; otherwise it does the action
        has_action = not self.action_btn.isHidden()
        self.close_btn.setDefault(fixing or not has_action)
        self.action_btn.setDefault(not fixing and has_action)
        self._selection_changed()

    def _selection_changed(self):
        f = self.table.current_finding()
        self.show_btn.setEnabled(bool(f and self._on_show and f.target in ("geometry", "field", "tab")))

    def show_where(self, *_):
        f = self.table.current_finding()
        if f and self._on_show:
            self._on_show(f)

    def _action(self, *_):
        if self._on_action:
            self._on_action(self)

    def save_list(self, path=None):
        if self.check_result is None:
            return None
        if not path:
            path, _ = QFileDialog.getSaveFileName(self, "Save the list", "list.csv", "CSV (*.csv)")
        if not path:
            return None
        try:
            _write_text(path, self.list_text(self.check_result))
        except OSError:   # never Python's text ("[Errno 13] ...")
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", SAVE_FAILED.format(what="list"))
            return None
        return path


_ws_info = pop_import.ws_info   # what the POP check needs to know of the open workspace


def _plural(n, one, many):
    return f"{n} {one if n == 1 else many}"


SAVE_FAILED = ("The {what} could not be saved there: the folder may be read-only, full, or the file open in another "
               "program. Choose another folder and try again.")
UPDATE_TEXT = "Update the map from this POP"
NOT_YET_TEXT = "Import POP (not yet)"
NOTHING_TEXT = "Nothing to update"
NOTHING_LINE = "Nothing to update: the map already has this POP."
NOTHING_USE_TEXT = "Nothing to update: use this file"
NOTHING_USE_LINE = ("Step 3 names another file, or none: press Nothing to update: use this file, and step 3 names this "
                    "one. Nothing on the map changes.")
NEVER_LINE = ("The POP changes voters, spin-offs, clustered numbers and voting centers, final (locked) precincts "
              "included. It never moves, adds, deletes or renumbers a precinct on the map.")
CLUSTER_KEPT_LINE = ("This file has no column for clustered precinct numbers: the clustered numbers on the map are left "
                     "as they are.")
DRAW_HINT = "Draw each one by changing the neighbouring territories, or by splitting one mother precinct."
GONE_HINT = "Merge its territory into a neighbour, or delete it."
STILL_HINT = "Draw each one in its barangay: a new precinct takes the next POP number by itself."
RENUMBERED_TEXT = ("This POP looks renumbered in {names}: the precinct numbers on the map and in this POP do not "
                   "agree there.\n\nIf you update the map from it, each precinct takes the voters of the POP's "
                   "precinct with its number, which may be another place's. Nothing on the map is renumbered.\n\n"
                   "Check the POP first. Update the map from it anyway?")
RENUMBERED_YES = "Update the map"
PARTIAL_TEXT = "{words} It may be only part of the town's POP.\n\nIf you update the map from it: {effects}\n\nUpdate anyway?"
# when what happens to each precinct is not known (a plan made before review4 Low 4): both cases, in general words
PARTIAL_GENERAL = ("each precinct drawn in {them} whose number this POP does not have loses its voters and other POP "
                   "values; its territory stays, and it is listed under Needs your attention. One whose number this "
                   "POP puts in another barangay is not filled and keeps its values. Undo brings them back.")

OLDER_TEXT = ("{words}\n\n{effects}\n\nCheck that this is the file you want. Use the older POP anyway?")
OLDER_EFFECTS = ("If you use it, the map goes back to the older POP's voters, spin-offs, clustered numbers and voting "
                 "centers, and the maps show its date. Undo brings the newer ones back.")
OLDER_WAITING = " {words} for a corrected POP, and {keep} the one on the map."
OLDER_NOTHING = "Both have the same voters and precincts, so only the date changes: the maps will show the older one."
OLDER_YES = "Use the older POP"


def _blank(v):
    return v if v not in (None, "") else "(blank)"


def _fields(fields):
    return "; ".join(f"{pop_import.FIELD_WORDS[k]} {_blank(o)} -> {_blank(n)}" for k, (o, n) in fields.items())


def change_groups(diff):
    """The preview's groups, in order: [(title, [lines], open)]. Each title carries its count; the groups that need the
    EO's eye are open, the rest folded. Plain words only (no field names)."""
    out = []
    if diff.get("older"):
        out.append(("This POP is older than the one the map has",
                    [f"{pop_import.older_words(diff['older'])} You are asked before it is used. Check that this is the "
                     "file you want."], True))
    if diff["renumbered"]:
        out.append((f"This POP looks renumbered ({_plural(len(diff['renumbered']), 'barangay', 'barangays')})",
                    [f"{b}: the precinct numbers on the map and in this POP do not agree. Nothing is renumbered on "
                     "the map. You are asked before the map is updated. Check the POP; Renumber precincts... is in "
                     "this step." for b in diff["renumbered"]], True))
    if diff.get("partial"):
        eff = diff.get("partial_effects") or {}
        out.append((f"This POP has no rows for {_plural(len(diff['partial']), 'barangay', 'barangays')} on the map",
                    [f"{b}: " + (" ".join(pop_import.partial_effects({b: eff[b]})) if b in eff else
                                 PARTIAL_GENERAL.format(them="it")) +
                     " It may be only part of the town's POP: you are asked before the map is updated."
                     for b in diff["partial"]], True))
    if diff.get("waiting"):                      # EO mode (1.4.0, mixed POP)
        out.append((f"Left as they are: {_plural(len(diff['waiting']), 'barangay waits', 'barangays wait')} for a "
                    "corrected POP", [pop_import.waiting_text(w) for w in diff["waiting"]], True))
    rows = [f"{r['prc']}   {r['brgy']}   {_blank(r['old'])} -> {_blank(r['new'])}" for r in diff["voters"]]
    if diff["first"]:
        out.append((f"New precincts: they take the POP's voters ({len(rows)})", rows, True))
    else:
        out.append((f"Voters change ({len(rows)})", rows, True))
    # to draw: new against the earlier POP (an amendment's: the hint to draw them), or still to draw (a first
    # import's, or numbers the earlier POP had too)
    fresh = set(diff.get("pop_new", []))
    new = {b: [n for n in nos if n in fresh] for b, nos in diff["new"].items()}
    still = {b: [n for n in nos if n not in fresh] for b, nos in diff["new"].items()}
    new, still = ({b: nos for b, nos in d.items() if nos} for d in (new, still))
    n_new, n_still = sum(len(v) for v in new.values()), sum(len(v) for v in still.values())
    if not diff["first"]:
        out.append((f"New in the POP: draw them ({n_new})", [f"{b}: {', '.join(nos)}" for b, nos in sorted(new.items())]
                    + ([DRAW_HINT + " Needs your attention, at the top of the panel, keeps them until they are drawn."]
                       if n_new else []), True))
    if diff["first"] or n_still:
        out.append((f"Still to draw ({n_still})", [f"{b}: {', '.join(nos)}" for b, nos in sorted(still.items())]
                    + ([STILL_HINT + " Needs your attention, at the top of the panel, keeps them until they are drawn."]
                       if n_still else []), True))
    out.append((f"Final (locked): the POP's values change, the shape stays ({len(diff['final'])})",
                [f"{x['prc']}   {x['brgy']}   {_fields(x['fields'])}. It stays final." for x in diff["final"]], True))
    out.append((f"No longer in the POP: values cleared, territory stays ({len(diff['gone'])})",
                [f"{g['prc']}   {g['brgy']}   " + (f"{_fields(g['fields'])}. " if g["fields"] else "")
                 + GONE_HINT for g in diff["gone"]], True))
    decide = [f"{m}. The POP puts this number in another barangay." for m in diff["moved"]]
    decide += [f"{m}." for m in diff.get("off_map", [])]
    decide += list(diff["conflicts"])
    decide += [pop_import.UNPLACED_TEXT[u["kind"]].format(prc=u["prc"], brgy=u["brgy"])   # Needs your attention's
               for u in diff.get("unplaced", [])]                                         # words (review4 Low 6)
    out.append((f"Needs your decision ({len(decide)}): nothing is changed for these", decide, True))
    out.append((f"Typed by hand, will be replaced ({len(diff['hand'])})",
                [f"{r['prc']}   {r['brgy']}   {pop_import.FIELD_WORDS[r['field']]} {_blank(r['old'])} (typed) -> "
                 f"{_blank(r['new'])}" for r in diff["hand"]], False))
    for key, title in (("vc", "Voting center changes"), ("spins", "Spin-offs"), ("clusters", "Clustered numbers"),
                       ("sex", "Male and female voters")):
        if key == "sex" and not diff[key]:
            continue
        lines = [f"{r['prc']}   {r['brgy']}   {_blank(r['old'])} -> {_blank(r['new'])}" for r in diff[key]]
        if key == "clusters" and diff.get("cluster_kept"):
            out.append((f"{title}: kept as they are (no cluster column)", [CLUSTER_KEPT_LINE], True))
            continue
        out.append((f"{title} ({len(diff[key])})", lines, False))
    out.append((f"Nothing changes ({_plural(diff['same'], 'precinct', 'precincts')})", [], False))
    return out


def renumbered_box(parent, names):
    """Question 9 (8 December): the plain question before an update from a POP that looks renumbered. Cancel is the
    default (Enter and Esc both cancel); RENUMBERED_YES updates the map."""
    box = QMessageBox(parent)
    box.setWindowTitle("COMELEC Cagayan QGIS")
    box.setIcon(QMessageBox.Icon.Warning)
    box.setText(RENUMBERED_TEXT.format(names=", ".join(names)))
    plain_box(box)   # barangay names from the POP, as written
    yes = box.addButton(RENUMBERED_YES, QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    yes.setAccessibleName(RENUMBERED_YES)
    return box, yes


def confirm_renumbered(parent, names):
    """True only when the EO answers Update the map."""
    box, yes = renumbered_box(parent, names)
    exec_dialog(box)
    return box.clickedButton() is yes


def partial_box(parent, names, effects=None):
    """The owner's decision of 8 December (afternoon): the plain question before an update from a POP that has no rows
    for barangays with drawn precincts. Cancel is the default (Enter and Esc both cancel); RENUMBERED_YES ("Update the
    map") updates it. effects: the plan's "partial_effects", what happens to each precinct drawn there (cleared, or
    not filled and kept: review4 Low 4); None words both cases in general."""
    box = QMessageBox(parent)
    box.setWindowTitle("COMELEC Cagayan QGIS")
    box.setIcon(QMessageBox.Icon.Warning)
    said = " ".join(pop_import.partial_effects(effects or {})) or PARTIAL_GENERAL.format(
        them="this barangay" if len(names) == 1 else "these barangays")
    box.setText(PARTIAL_TEXT.format(words=pop_import.partial_words(names), effects=said))
    plain_box(box)   # barangay names and precinct numbers from the POP, as written
    yes = box.addButton(RENUMBERED_YES, QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    yes.setAccessibleName(RENUMBERED_YES)
    return box, yes


def confirm_partial(parent, names, effects=None):
    """True only when the EO answers Update the map."""
    box, yes = partial_box(parent, names, effects=effects)
    exec_dialog(box)
    return box.clickedButton() is yes


def older_box(parent, older, nothing=False, waiting=0):
    """1.4.0: the plain question before a POP that is older than the one the map has (older: the plan's "older", both
    dates) is used. Cancel is the default (Enter and Esc both cancel); OLDER_YES uses it. nothing: the plan changes
    nothing but the date. waiting: how many barangays would wait for a corrected POP."""
    box = QMessageBox(parent)
    box.setWindowTitle("COMELEC Cagayan QGIS")
    box.setIcon(QMessageBox.Icon.Warning)
    box.setText(OLDER_TEXT.format(words=pop_import.older_words(older),
                                  effects=OLDER_NOTHING if nothing else
                                  OLDER_EFFECTS + (OLDER_WAITING.format(
                                      words=_plural(waiting, "barangay would wait", "barangays would wait"),
                                      keep="keeps" if waiting == 1 else "keep") if waiting else "")))
    plain_box(box)
    yes = box.addButton(OLDER_YES, QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    yes.setAccessibleName(OLDER_YES)
    return box, yes


def confirm_older(parent, older, nothing=False, waiting=0):
    """True only when the EO answers Use the older POP."""
    box, yes = older_box(parent, older, nothing=nothing, waiting=waiting)
    exec_dialog(box)
    return box.clickedButton() is yes


def date_text(found):
    """The POP date line of the import window (1.4.0): the date as read and where, or why the maps will say "not
    stated". found: pop_check.pop_date's answer."""
    where = {"title line": "the title line", "_index.csv": "_index.csv beside the file"}.get(
        found["where"], found["where"].replace("column ", "the column ", 1))
    if found["date"]:
        return (f"POP date: {pop_check.date_words(found['date'])} (from {where}). The maps will show it.")
    if found["text"]:
        return (f"POP date: \"{found['text']}\" in {where} is not clear (it could be read two ways, or has two dates). "
                "The maps will say the POP date is not stated.")
    return ("POP date: not stated in the file. The maps will say so, with the day it was imported. A column with "
            "DATE in its name (for example \"POP report date\") gives the date.")


class PopImportDialog(QDialog):
    """Check a POP file, and (not check_only) show what importing it would change, then import it. The banner says
    GOOD TO USE / CAN BE USED - n to check / CANNOT BE USED YET - n to fix first. With a workspace, the tab "What
    will change on the map" lists the preview (pop_import.plan_import: read only), and the action button is named
    after the action: Import (first import), Update the map from this POP, Nothing to update (off: step 3 already
    names this file), Nothing to update: use this file (on: the map has this POP, but step 3 names another file or
    none, e.g. after Undo of a later update; it records the file and nothing else), or Import POP (not yet) while a
    FIX FIRST finding exists. Nothing is written here; plan() is the preview the EO saw."""

    def __init__(self, parent=None, start_dir="", ws=None, check_only=False):
        super().__init__(parent)
        self.check_only = check_only
        self.ws = ws
        self.ws_info = _ws_info(ws)
        self.start_dir = start_dir
        self.check_result = None
        self._plan = None
        self.plan_error = ""
        self.renumbered_ok = False
        self.partial_ok = False
        self.older_ok = False
        self.setWindowTitle("COMELEC Cagayan QGIS - Check POP file" if check_only else
                            "COMELEC Cagayan QGIS - Import Project of Precincts (POP)")
        self.resize(760, 560)
        lay = QVBoxLayout(self)
        intro = QLabel(
            "Choose the POP file (CSV, Excel or LibreOffice). One row per established precinct. "
            "Spin-off precincts (0001B, 0001C ...) are added to their mother precinct's territory. "
            "Only numbers are read: no voter names (Data Privacy Act)."
            + (" Checking changes nothing on your map." if check_only else ""))
        intro.setWordWrap(True)
        lay.addWidget(intro)
        top = QHBoxLayout()
        self.file = QgsFileWidget()
        self.file.setFilter("Tables (*.csv *.txt *.xlsx *.xls *.ods)")
        if start_dir:
            self.file.setDefaultRoot(start_dir)
        self.file.fileChanged.connect(self._load)
        top.addWidget(self.file, 1)
        self.again = QPushButton("Check again")
        self.again.setAccessibleName("Check the file again")
        self.again.setAutoDefault(False)
        self.again.clicked.connect(lambda _c=False: self._check())
        top.addWidget(self.again)
        lay.addLayout(top)
        self.banner = Banner()
        lay.addWidget(self.banner)
        self.date_line = QLabel("")              # 1.4.0 (decision 3a): the POP's date as read, before anything is written
        self.date_line.setWordWrap(True)
        self.date_line.setTextFormat(Qt.TextFormat.PlainText)
        self.date_line.setAccessibleName("POP date")
        lay.addWidget(self.date_line)
        self.tabs = QTabWidget()
        self.changes = None
        if ws is not None and not check_only:
            self.changes = QTreeWidget()
            self.changes.setHeaderHidden(True)
            self.changes.setColumnCount(1)
            self.changes.setWordWrap(True)
            self.changes.setAccessibleName("What will change on the map")
            self.tabs.addTab(self.changes, "What will change on the map")
        self.table = FindingsTable()
        self.problems_index = self.tabs.addTab(self.table, "Problems in the file")
        cols = QWidget()
        cl = QVBoxLayout(cols)
        form = QFormLayout()
        self.combos = {}
        for key, (label, _kw) in pop_import.FIELDS.items():
            cb = QComboBox()
            cb.setAccessibleName(label)
            cb.currentTextChanged.connect(self._combo_changed)
            self.combos[key] = cb
            form.addRow(label + (" *" if key in pop_import.REQUIRED else ""), cb)
        cl.addLayout(form)
        self.preview = QTableWidget()
        self.preview.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        cl.addWidget(QLabel("Preview (first rows):"))
        cl.addWidget(self.preview, 1)
        self.columns_index = self.tabs.addTab(cols, "Columns")
        lay.addWidget(self.tabs, 1)
        self.use_order = QCheckBox("Use the POP's barangay order (recommended)")
        self.use_order.setAccessibleName("Use the POP's barangay order for numbering")
        self.use_order.setToolTip("Renumber precincts then follows the POP's order of barangays.")
        self.use_order.setChecked(True)
        self.use_order.toggled.connect(lambda _on: self._make_plan())
        if not check_only:
            never = QLabel(NEVER_LINE)
            never.setWordWrap(True)
            lay.addWidget(never)
            lay.addWidget(self.use_order)
        else:
            self.use_order.setVisible(False)
        row = QHBoxLayout()
        self.save = QPushButton("Save problem list...")
        self.save.setAccessibleName("Save the problem list")
        self.save.setAutoDefault(False)
        self.save.clicked.connect(lambda _c=False: self.save_problem_list())
        row.addWidget(self.save)
        self.blank = QPushButton("Save a blank POP sheet...")
        self.blank.setAccessibleName("Save a blank POP sheet")
        self.blank.setToolTip("A CSV with the POP's columns" + (" and one row for each barangay of this town"
                                                               if ws is not None else "") + ", to fill in Excel.")
        self.blank.setAutoDefault(False)
        self.blank.clicked.connect(lambda _c=False: self.save_blank_sheet())
        row.addWidget(self.blank)
        row.addStretch(1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        self.ok = bb.button(QDialogButtonBox.StandardButton.Ok)
        self.ok.setText("Import")
        self.ok.setAccessibleName("Import")
        self.ok.setEnabled(False)
        cancel = self.cancel = bb.button(QDialogButtonBox.StandardButton.Cancel)
        if check_only:
            self.ok.setVisible(False)
            cancel.setText("Close")
        row.addWidget(bb)
        lay.addLayout(row)
        self._filling = False
        self._clear()

    # ------------------------------------------------------------------ state
    def _clear(self):
        self.check_result = None
        self._plan, self.plan_error = None, ""
        self.table.set_findings([])
        self.tabs.setTabText(self.problems_index, "Problems in the file")
        if self.changes is not None:
            self.changes.clear()
        self.banner.set_state("", "Choose a POP file. It is checked as soon as you choose it.")
        self.date_line.setText("")
        self._set_action("Import", False)
        self.save.setEnabled(False)

    def _set_action(self, text, on):
        self.ok.setText(text)
        self.ok.setAccessibleName(text)
        self.ok.setEnabled(on and not self.check_only)

    def _load(self, path):
        self._filling = True
        try:
            try:
                headers, rows = pop_check.read_table(path)
            except Exception:  # noqa: BLE001 - the check below says it in words
                headers, rows = [], []
            guess = pop_check.guess_mapping(headers)
            for key, cb in self.combos.items():
                cb.clear()
                cb.addItems([NONE] + headers)
                if key in guess:
                    cb.setCurrentText(guess[key])
            self.preview.clear()
            self.preview.setColumnCount(len(headers))
            self.preview.setHorizontalHeaderLabels(headers)
            self.preview.setRowCount(min(8, len(rows)))
            for r, row in enumerate(rows[:8]):
                for c, h in enumerate(headers):
                    self.preview.setItem(r, c, QTableWidgetItem(row.get(h, "")))
        finally:
            self._filling = False
        self._check(switch=True)

    def _combo_changed(self, *_):
        if not self._filling and self.path():
            self._check()

    def _check(self, switch=False):
        path = self.path()
        if not path:
            self._clear()
            return
        try:
            res = pop_check.check_file(path, self.mapping(), self.ws_info)
        except Exception as exc:  # noqa: BLE001 - never a Python error window: say it in words
            f = pop_check.Finding("POP-P1", "The file could not be checked.", "Open it in Excel and save it again as "
                                  "CSV.")
            res = {"verdict": "CANNOT BE USED YET - 1 to fix first", "state": "fix", "findings": [f], "totals": {},
                   "mapping": {}, "headers": []}
        self.check_result = res
        self.date_line.setText(date_text(pop_check.pop_date(path)) if res.get("headers") else "")
        findings = res["findings"]
        self.table.set_findings(findings)
        n_fix = sum(1 for f in findings if f.level == "fix")
        n_check = sum(1 for f in findings if f.level == "check")
        self.tabs.setTabText(self.problems_index, f"Problems in the file ({n_fix + n_check})")
        self.save.setEnabled(True)
        self._make_plan(n_fix, n_check)
        if switch:
            missing = [k for k in pop_import.REQUIRED if k not in res.get("mapping", {})] if res["headers"] else []
            if missing:
                self.tabs.setCurrentIndex(self.columns_index)
            elif res["state"] == "fix" or self.changes is None or self._plan is None:
                self.tabs.setCurrentIndex(self.problems_index)
            else:
                self.tabs.setCurrentIndex(self.tabs.indexOf(self.changes))

    def _make_plan(self, n_fix=None, n_check=None):
        """The preview (read only): what importing would change, and the action button's name and state."""
        res = self.check_result
        if res is None:
            return
        if n_fix is None:
            n_fix = sum(1 for f in res["findings"] if f.level == "fix")
            n_check = sum(1 for f in res["findings"] if f.level == "check")
        self._plan, self.plan_error = None, ""
        if self.changes is not None:
            self.changes.clear()
        if res["state"] != "fix" and self.ws is not None and not self.check_only:
            try:
                self._plan = pop_import.plan_import(self.ws, self.path(), self.mapping(),
                                                    set_order=self.use_order.isChecked())
            except pop_import.PopRefused as exc:   # our own words (another town's POP, a column to choose)
                self.plan_error = str(exc)
            except Exception:  # noqa: BLE001 - never a Python error window
                self.plan_error = "What will change could not be worked out. Check the file, then press Check again."
        if self._plan is not None:
            self._fill_changes(self._plan["diff"])
        if self.check_only:
            self._set_action("Import", False)         # hidden: Check POP file only reads
        elif res["state"] == "fix" or self.plan_error:
            self._set_action(NOT_YET_TEXT, False)
        elif self._plan is None:
            self._set_action("Import", True)          # no workspace given: the caller imports
        elif self._plan["nothing"]:
            named = self._plan.get("named", True)
            self._set_action(NOTHING_TEXT if named else NOTHING_USE_TEXT, not named)
        else:
            self._set_action("Import" if self._plan["first"] else UPDATE_TEXT, True)
        state = "fix" if self.plan_error else res["state"]
        self.banner.set_state(state, self.banner_text(res, n_fix, n_check, self._plan, self.plan_error,
                                                      self.ws_info))
        acting = self.ok.isEnabled()
        self.cancel.setDefault(not acting)
        self.ok.setDefault(acting)

    def _fill_changes(self, diff):
        t = self.changes
        t.clear()
        for title, lines, opened in change_groups(diff):
            top = QTreeWidgetItem([title])
            font = QFont()
            font.setBold(True)
            top.setFont(0, font)
            t.addTopLevelItem(top)
            for line in lines:
                QTreeWidgetItem(top, [line])
            top.setExpanded(opened and bool(lines))

    @staticmethod
    def banner_text(res, n_fix, n_check, plan=None, plan_error="", ws_info=None):
        t = res.get("totals") or {}
        text = res["verdict"] + "."
        if res["state"] == "fix" and n_check:
            text += f" {n_check} to check."
        if t.get("rows"):
            text += (f"\n{t['rows']:,} rows, {_plural(t.get('barangays', 0), 'barangay', 'barangays')}, "
                     f"{t.get('voters', 0):,} registered voters.")
        if plan is not None and ws_info:
            code, town = (ws_info.get("cm_code") or "").strip(), ws_info.get("town") or "this town"
            by = "their PSGC code" if plan["basis"]["code"] >= plan["basis"]["name"] else "their name"
            text += (f"\nTown: {town}{f' ({code})' if code else ''}. Barangays matched by {by}: "
                     f"{plan['barangays_matched']} of {len(ws_info.get('barangays') or [])}.")
            if plan["nothing"]:
                text += "\n" + NOTHING_LINE + ("" if plan.get("named", True) else " " + NOTHING_USE_LINE)
            if plan.get("cluster_kept") and not plan["nothing"]:
                text += "\n" + CLUSTER_KEPT_LINE
            if plan.get("older"):
                text += f"\n{pop_import.older_words(plan['older'])} You are asked before it is used."
            if plan.get("renumbered"):
                text += (f"\nThis POP looks renumbered in {', '.join(plan['renumbered'])}: you are asked before the map "
                         "is updated.")
            if plan.get("waiting"):
                text += (f"\n{_plural(len(plan['waiting']), 'barangay waits', 'barangays wait')} for a corrected POP: "
                         "this one has no rows there, or looks renumbered. The map stays as it is there, and those "
                         "pages print DRAFT.")
            if plan.get("partial"):
                text += (f"\n{pop_import.partial_words(plan['partial'])} It may be only part of the town's POP: you are "
                         "asked before the map is updated.")
        if plan_error:
            text += "\n" + plan_error
        if res["state"] == "fix":
            text += "\nFix them in Excel, save the file, then press Check again. Nothing on your map has changed."
        else:
            text += "\nNothing on your map has changed."
        return text

    def plan(self):
        """The preview the EO saw (pop_import.plan_import), or None (no workspace, or the file cannot be used)."""
        return self._plan

    def accept(self):
        """The action button. A POP that looks renumbered asks first (question 9, 8 December), and so does a POP that
        has no rows for barangays with drawn precincts (8 December, afternoon); when both apply, both questions come,
        one after the other. A POP older than the one the map has asks first of all (1.4.0), in EO mode too, and also
        when only its date is new. Cancel, the default of each, leaves this window open and nothing is written.
        older_ok, renumbered_ok and partial_ok then say the EO confirmed them."""
        p = self._plan
        older = p.get("older") if p is not None and not self.check_only else None
        if older and not confirm_older(self, older, nothing=bool(p.get("nothing")),
                                       waiting=len(p.get("waiting") or ())):
            return
        if not self.check_only and p is not None and not p.get("nothing"):
            if p.get("renumbered") and not confirm_renumbered(self, p["renumbered"]):
                return
            if p.get("partial") and not confirm_partial(self, p["partial"], effects=p.get("partial_effects")):
                return
            self.renumbered_ok, self.partial_ok = bool(p.get("renumbered")), bool(p.get("partial"))
        self.older_ok = bool(older)
        super().accept()

    def save_problem_list(self, path=None):
        """Save the list of findings as CSV: levels, rows, precinct numbers, our own sentences; no voter name."""
        if self.check_result is None:
            return None
        if not path:
            base = os.path.splitext(os.path.basename(self.path()))[0] + "_problems.csv"
            start = os.path.join(os.path.dirname(self.path()), base)
            path, _ = QFileDialog.getSaveFileName(self, "Save problem list", start, "CSV (*.csv)")
        if not path:
            return None
        try:
            _write_text(path, pop_check.report_csv(self.check_result, self.path()))
        except OSError:   # never Python's text ("[Errno 13] ...")
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", SAVE_FAILED.format(what="list"))
            return None
        return path

    def save_blank_sheet(self, path=None):
        """Save a blank POP sheet (CSV for Excel): the POP's columns, and one row per barangay of the open town with
        its name and PSGC code. Fill in the precinct numbers and voters, then check it."""
        town = (self.ws_info or {}).get("town") or ""
        if not path:
            folder = self.start_dir or (os.path.dirname(self.path()) if self.path() else "")
            name = f"POP_{town.replace(' ', '_')}_blank.csv" if town else "POP_blank.csv"
            path, _ = QFileDialog.getSaveFileName(self, "Save a blank POP sheet", os.path.join(folder, name),
                                                  "CSV (*.csv)")
        if not path:
            return None
        try:
            _write_text(path, pop_check.template_csv((self.ws_info or {}).get("barangays")))
        except OSError:   # never Python's text
            QMessageBox.warning(self, "COMELEC Cagayan QGIS", SAVE_FAILED.format(what="sheet"))
            return None
        return path

    def set_path(self, path):
        """Fill in a file and load it (setFilePath alone does not always signal)."""
        self.file.blockSignals(True)
        self.file.setFilePath(path)
        self.file.blockSignals(False)
        self._load(path)

    def path(self):
        return self.file.filePath()

    def mapping(self):
        return {k: cb.currentText() for k, cb in self.combos.items() if cb.currentText() not in ("", NONE)}


class RenumberDialog(QDialog):
    def __init__(self, plan, parent=None, note=""):
        """`note`: one more line under the explanation (with a POP: the POP table follows, Undo takes it back)."""
        super().__init__(parent)
        self.setWindowTitle("COMELEC Cagayan QGIS - Renumber precincts (Min. Res. No. 24-0354)")
        self.resize(720, 520)
        lay = QVBoxLayout(self)
        changed = sum(1 for r in plan if r["changed"])
        info = QLabel(
            "Proposed numbering: the first barangay (in POP order) starts with <b>0001A</b>; mother/original "
            "precincts follow consecutively across the city/municipality; spin-offs keep their mother's number "
            f"(B, C ...). <b>{changed}</b> of {len(plan)} precincts change (highlighted). Renumbering of established "
            "precincts needs the proper COMELEC authority. Apply only when authorized." + (f" {note}" if note else ""))
        info.setWordWrap(True)
        lay.addWidget(info)
        t = QTableWidget(len(plan), 5)
        t.setHorizontalHeaderLabels(["Barangay", "Current", "New", "Spin-offs now", "Spin-offs after"])
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for r, row in enumerate(plan):
            for c, key in enumerate(("brgy", "old", "new", "old_spin", "new_spin")):
                it = QTableWidgetItem(row[key] or "")
                if row["changed"]:
                    it.setBackground(QColor("#fff3c4"))
                    it.setForeground(QColor("#1b1b1b"))  # readable on the yellow in dark themes too
                t.setItem(r, c, it)
        lay.addWidget(t, 1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Apply | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(self.accept)
        bb.button(QDialogButtonBox.StandardButton.Apply).setEnabled(changed > 0)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)


class ReportDialog(QDialog):
    def __init__(self, title, html, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(640, 480)
        lay = QVBoxLayout(self)
        tb = QTextBrowser()
        tb.setOpenExternalLinks(True)
        tb.setHtml(html)
        lay.addWidget(tb)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        bb.button(QDialogButtonBox.StandardButton.Close).clicked.connect(self.accept)
        lay.addWidget(bb)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)


class VoteCenterDialog(QDialog):
    """Choose the voting center of a precinct from every voting center of the EO's area (PES, 4 Dec 2026): a search
    box (any part of the name or of the barangay where it stands; every word must fit), then a list with where each
    one stands and how many precincts and voters already vote there. The precinct's own barangay comes first; a POP
    voting center with no point yet says so. chosen() is the name after OK (or None)."""

    COLUMNS = ("Voting center", "Stands in", "Precincts", "Voters")

    def __init__(self, parent, precinct, choices, current="", pop_vc=""):
        super().__init__(parent)
        self.setWindowTitle(f"COMELEC Cagayan QGIS - voting center of {precinct}")
        self.resize(760, 520)
        self._choices = choices
        lay = QVBoxLayout(self)
        intro = QLabel(f"<b>Voting center of precinct {html_escape(precinct)}</b><br>Now: "
                       f"{html_escape(current or 'none')}"
                       + (f"<br>The POP says: {html_escape(pop_vc)}" if pop_vc else "")
                       + "<br>Every voting center of the city/municipality is listed; this barangay's own first.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search: any part of the name or of the barangay, e.g. linao norte, central")
        self.search.setAccessibleName("Search the voting centers")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        lay.addWidget(self.search)
        t = self.table = QTableWidget(len(choices), len(self.COLUMNS))
        t.setHorizontalHeaderLabels(self.COLUMNS)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        t.verticalHeader().setVisible(False)
        bold = QFont(t.font())
        bold.setBold(True)
        italic = QFont(t.font())
        italic.setItalic(True)
        for r, c in enumerate(choices):
            where = c["stands_in"] if c["on_map"] else VCS.NOT_ON_MAP
            cells = (c["name"], where, ", ".join(c["precincts"]) or "-", f"{c['voters']:,}" if c["voters"] else "-")
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setToolTip(as_written(text))   # a name from the file
                if c["own"] and col == 0:
                    item.setFont(bold)
                if col == 1 and not c["on_map"]:
                    item.setFont(italic)
                t.setItem(r, col, item)
            if VCS.norm(c["name"]) == VCS.norm(current):
                t.selectRow(r)
        h = t.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3):
            h.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        t.itemDoubleClicked.connect(lambda _i: self._ok())
        lay.addWidget(t, 1)
        self.count = QLabel()
        lay.addWidget(self.count)
        bb = self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                             QDialogButtonBox.StandardButton.Cancel)
        self.ok_button = bb.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText("Choose")
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        t.itemSelectionChanged.connect(self._enable)
        lay.addWidget(bb)
        self._filter("")
        self.search.setFocus()

    def _filter(self, text):
        words = [w for w in VCS.norm(text).replace(",", " ").split(" ") if w]
        shown = 0
        for r, c in enumerate(self._choices):
            hay = VCS.norm(f"{c['name']} {c['stands_in'] if c['on_map'] else VCS.NOT_ON_MAP}")
            hide = not all(w in hay for w in words)
            self.table.setRowHidden(r, hide)
            shown += not hide
        self.count.setText(f"{shown} of {len(self._choices)} voting centers")
        sel = self.table.selectionModel().selectedRows()
        if not sel or self.table.isRowHidden(sel[0].row()):   # the first one shown is ready to choose
            first = next((r for r in range(len(self._choices)) if not self.table.isRowHidden(r)), None)
            self.table.clearSelection()
            if first is not None:
                self.table.selectRow(first)
        self._enable()

    def _enable(self):
        rows = self.table.selectionModel().selectedRows()
        self.ok_button.setEnabled(bool(rows) and not self.table.isRowHidden(rows[0].row()))

    def _ok(self):
        if self.ok_button.isEnabled():
            self.accept()

    def chosen(self):
        rows = self.table.selectionModel().selectedRows()
        return self._choices[rows[0].row()]["name"] if rows else None

    def select_text(self, text):
        """Type into the search box (the tests do)."""
        self.search.setText(text)


def html_escape(text):
    from html import escape
    return escape("" if text is None else str(text))


# --------------------------------------------------------------------------------------------- the barangay atlas

class ChooseBarangaysDialog(QDialog):
    """Where > Choose several barangays...: a ticked list in POP order with each barangay's precinct count. keys()
    gives the ticked barangays' keys in that order."""

    def __init__(self, rows, chosen=(), parent=None):
        super().__init__(parent)
        self.setWindowTitle("Choose barangays for the atlas")
        lay = QVBoxLayout(self)
        lab = QLabel("Tick the barangays to put in the atlas. A barangay with no precincts drawn yet gets no page.")
        lab.setWordWrap(True)
        lay.addWidget(lab)
        self.list = QListWidget()
        self.list.setAccessibleName("Barangays to put in the atlas")
        chosen = set(chosen)
        for r in rows:
            k = r["precincts"]
            item = QListWidgetItem(f"{r['name']}: " + (f"{k} precinct{'s' if k != 1 else ''}" if k
                                                       else "no precincts drawn yet"))
            item.setData(Qt.ItemDataRole.UserRole, r["key"])
            item.setData(Qt.ItemDataRole.UserRole + 1, bool(k))
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if r["key"] in chosen else Qt.CheckState.Unchecked)
            self.list.addItem(item)
        lay.addWidget(self.list, 1)
        row = QHBoxLayout()
        for text, fn in (("Tick all with precincts", self._tick_drawn), ("Untick all", self._untick)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        self.count = QLabel("")
        lay.addWidget(self.count)
        buttons = QDialogButtonBox()
        self.ok = buttons.addButton("Use these barangays", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        self.list.itemChanged.connect(self._changed)
        self._changed()
        self.resize(420, 520)

    def _items(self):
        return [self.list.item(i) for i in range(self.list.count())]

    def _tick_drawn(self):
        for it in self._items():
            it.setCheckState(Qt.CheckState.Checked if it.data(Qt.ItemDataRole.UserRole + 1) else Qt.CheckState.Unchecked)

    def _untick(self):
        for it in self._items():
            it.setCheckState(Qt.CheckState.Unchecked)

    def _changed(self, *_):
        n = len(self.keys())
        self.count.setText(f"{n} barangay{'s' if n != 1 else ''} chosen.")
        self.ok.setEnabled(n > 0)

    def keys(self):
        return [it.data(Qt.ItemDataRole.UserRole) for it in self._items() if it.checkState() == Qt.CheckState.Checked]


def _size_text(n):
    mb = n / 1e6
    return f"{max(1, round(n / 1e3))} KB" if mb < 1 else f"{mb:.1f} MB" if mb < 10 else f"{round(mb)} MB"


def _time_text(seconds):
    return f"{max(1, round(seconds))} s" if seconds < 90 else f"{round(seconds / 60)} min"


def _names(names, limit=8):
    """'A, B and C', or the first `limit` and 'and n more'."""
    names = list(names)
    if len(names) > limit:
        return ", ".join(names[:limit]) + f" and {len(names) - limit} more"
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def atlas_scope_text(plan):
    """'all 49 barangays', 'Centro 10 (Pob.)', '3 barangays': the last part of the check window's first line."""
    n = len(plan.pages)
    if plan.kind == "all":
        if n == 1:
            return "all barangays: 1 has precincts" if plan.map == "precinct" else "1 barangay"
        return f"all {n} barangays"
    if n == 1:
        return plan.pages[0][1]
    return f"{n} barangays" if n else f"{len(plan.keys)} barangay{'s' if len(plan.keys) != 1 else ''} chosen"


class AtlasCheckDialog(CheckWindow):
    """Check first (feature b): what each page of the atlas would get wrong or leave empty, before anything is printed.
    A window beside the map, so the map stays usable; the panel shows only the counts. GOOD TO KNOW rows stay hidden
    behind Show the notes. The caller gives run_check() -> AtlasPlan (the panel's status line follows it),
    on_show(finding), on_action(window) for Make the atlas and on_basemap(leave_out) for the basemap tick."""

    def __init__(self, parent=None, run_check=None, on_show=None, on_action=None, on_basemap=None):
        super().__init__("Check before printing", parent, action_text="Make the atlas", on_action=on_action,
                         on_show=on_show)
        self._plan_fn, self._on_basemap = run_check, on_basemap
        self.plan, self._notes_shown, self._base_left_out = None, False, False
        lay = self.layout()
        self.header = QLabel("")
        self.header.setWordWrap(True)
        self.header.setAccessibleName("What is checked")
        lay.insertWidget(0, self.header)
        self.no_base = QCheckBox("Leave the basemap out of this atlas")
        self.no_base.setToolTip("Untick 'Show the basemap under the precincts' in step 5: the pages print without the "
                                "satellite or street map")
        self.no_base.clicked.connect(self._basemap_clicked)
        lay.insertWidget(lay.indexOf(self.table) + 1, self.no_base)
        notes = QHBoxLayout()
        self.notes_line = QLabel("")
        self.notes_line.setWordWrap(True)
        self.notes_btn = QPushButton("Show the notes")
        self.notes_btn.setAccessibleName("Show the notes")
        self.notes_btn.setAutoDefault(False)
        self.notes_btn.clicked.connect(self._toggle_notes)
        notes.addWidget(self.notes_line, 1)
        notes.addWidget(self.notes_btn)
        lay.insertLayout(lay.indexOf(self.no_base) + 1, notes)
        self.resize(900, 520)

    def refresh(self, *_):
        """Check again: a new plan from the caller (the totals are refreshed; nothing else is written)."""
        if self._plan_fn:
            self.set_plan(self._plan_fn())

    def set_plan(self, plan):
        self.plan = plan
        if plan.settings.get("basemap", True):
            self._base_left_out = False
        self.header.setText(as_written(f"{plan.town}  |  {atlas_mod.MAPS[plan.map]}  |  {plan.paper}  |  "
                                       f"{atlas_scope_text(plan)}"))
        self._show()

    def _show(self):
        plan = self.plan
        state, words = plan.verdict()
        notes = [f for f in plan.findings if f.level == "note"]
        rows = [f for f in plan.findings if self._notes_shown or f.level != "note"]
        self.set_result({"state": state, "verdict": words, "findings": rows, "plan": plan})
        k = len(notes)
        if self._notes_shown:
            self.notes_line.setText(f"GOOD TO KNOW: {k} note{'s' if k != 1 else ''} shown.")
        else:
            self.notes_line.setText(f"GOOD TO KNOW: {k} more note{'s' if k != 1 else ''} (hidden)." if k else "")
        self.notes_btn.setText("Hide the notes" if self._notes_shown else "Show the notes")
        self.notes_btn.setVisible(bool(k))
        offline = any(f.rule == "ATL-C5" for f in plan.findings)
        self.no_base.setChecked(self._base_left_out)
        self.no_base.setVisible(offline or self._base_left_out)

    def _toggle_notes(self, *_):
        self._notes_shown = not self._notes_shown
        if self.plan is not None:
            self._show()

    def _basemap_clicked(self, checked):
        self._base_left_out = bool(checked)
        if self._on_basemap:
            self._on_basemap(bool(checked))
        self.refresh()

    def list_text(self, result):
        return atlas_mod.list_csv(result["plan"])     # every row, the notes too

    def action_enabled(self, result):
        return result["plan"].ready

    def _selection_changed(self):
        f = self.table.current_finding()
        self.show_btn.setEnabled(bool(f and self._on_show and getattr(f, "geometry", None) is not None))


ATLAS_DRAFT_NOTE = ("A DRAFT page has a red DRAFT - NOT FINAL band above its map, and the file name ends in _DRAFT.")


def atlas_question_box(parent, plan):
    """The question of Make the atlas when a page has a FIX FIRST row. Go and fix it is the default and the answer to
    Esc; Leave it out is greyed when nothing would be left, or when the problem is the whole town's (no POP).
    Returns (box, {'fix': button, 'without': button, 'draft': button})."""
    bad = plan.fix_pages()
    n, k = len(plan.pages), len(bad)
    rest = n - k
    first = {}
    for f in plan.findings:
        if f.level == "fix":
            first.setdefault(f.where["brgy_key"], f)
    if plan.town_fix:
        why = next((f.text for f in plan.findings if f.rule == "ATL-F4"), "")
        text = f"No page can print as a final map yet:\n\n    {why}"
    else:
        head = ("1 barangay cannot print as a final map yet:" if k == 1 else
                f"{k} barangays cannot print as final maps yet:")
        lines = []
        for key, name in bad[:8]:
            more = sum(1 for f in plan.findings if f.level == "fix" and f.where["brgy_key"] == key) - 1
            lines.append(f"    {name}   {first[key].text}"
                         + (f" (and {more} more problem{'s' if more != 1 else ''})" if more > 0 else ""))
        if k > 8:
            lines.append(f"    and {k - 8} more (press Check first to see them all).")
        tail = ("" if not rest else "The other barangay is ready." if rest == 1 else
                f"The other {rest} barangays are ready.")
        text = head + "\n\n" + "\n".join(lines) + ("\n\n" + tail if tail else "")
    box = QMessageBox(parent)
    box.setWindowTitle("Make the atlas")
    box.setIcon(QMessageBox.Icon.Warning)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    box.setInformativeText(ATLAS_DRAFT_NOTE)
    it = "it" if k == 1 and not plan.town_fix else "them"
    fix = box.addButton(f"Go and fix {it}", QMessageBox.ButtonRole.RejectRole)
    without = box.addButton(f"Leave {it} out ({rest} barangay{'s' if rest != 1 else ''})",
                            QMessageBox.ButtonRole.ActionRole)
    draft = box.addButton(f"Make {it} marked DRAFT ({n} barangay{'s' if n != 1 else ''})",
                          QMessageBox.ButtonRole.AcceptRole)
    if plan.town_fix or not rest:
        without.setEnabled(False)
        without.setToolTip("Nothing would be left to print" if not rest else
                           "The problem is the whole town's: every page would be left out")
    for b, name in ((fix, "Go and fix it"), (without, "Leave it out"), (draft, "Make it marked DRAFT")):
        b.setAccessibleName(name)
    box.setDefaultButton(fix)
    box.setEscapeButton(fix)
    return box, {"fix": fix, "without": without, "draft": draft}


def atlas_question(parent, plan):
    """Ask, and return 'fix' (Go and fix it, or Esc), 'without' (Leave it out) or 'draft'. The tests replace it."""
    box, buttons = atlas_question_box(parent, plan)
    exec_dialog(box)
    clicked = box.clickedButton()
    return next((mode for mode, b in buttons.items() if b is clicked and b.isEnabled()), "fix")


class AtlasDoneDialog(QDialog):
    """The atlas is ready: the file with its pages, size and time; the barangays printed and left out; where it is
    saved. Open the folder / Close / Open the PDF. Not modal: the EO can look at the map beside it."""

    def __init__(self, result, town_folder, parent=None):
        super().__init__(parent)
        self.result = result
        self.setWindowTitle("The atlas is ready")
        lay = QVBoxLayout(self)
        n = len(result.barangays)
        pages = f"{result.pages} page{'s' if result.pages != 1 else ''}"
        lines = [f"<b>{html_escape(os.path.basename(result.path))}</b> &nbsp; ({pages}, {_size_text(result.bytes)}, "
                 f"{_time_text(result.seconds)})", ""]
        final = n - len(result.draft_names)
        lines.append(f"{final} barangay{'s are' if final != 1 else ' is'} final.")
        if result.draft_names:
            k = len(result.draft_names)
            lines.append(f"{k} barangay{'s are' if k != 1 else ' is'} marked DRAFT: "
                         f"{html_escape(_names(result.draft_names))}.")
        if result.fixed_out:
            k = len(result.fixed_out)
            lines.append(f"{k} barangay{'s' if k != 1 else ''} left out to fix first: "
                         f"{html_escape(_names(result.fixed_out))}.")
        if result.pages > n:
            lines.append(f"{result.pages - n} more page{'s' if result.pages - n != 1 else ''}: a precinct table that "
                         "does not fit on one page continues on the next.")
        if result.left_out:
            k = len(result.left_out)
            lines.append(f"{k} barangay{'s' if k != 1 else ''} left out, with no precincts drawn yet: "
                         f"{html_escape(', '.join(result.left_out))}.")
        if result.renamed:
            lines.append(f"<b>{html_escape(os.path.basename(result.wanted_path))}</b> is open in another program (or "
                         "read-only), so this one is saved with (2) in its name. Close the old one and delete it when "
                         "you no longer need it.")
        if result.each_folder:
            lines.append(f"Also one PDF for each barangay ({len(result.each_files)}), in "
                         f"{html_escape(self._short(result.each_folder, town_folder))}.")
        lines += ["", f"Saved in {html_escape(self._short(os.path.dirname(result.path), town_folder))}"]
        if result.draft_names:
            lines.append(f"Fix {html_escape(_names(result.draft_names))}, press Make the atlas again, and the DRAFT "
                         "mark goes.")
        elif result.fixed_out:
            lines.append(f"Fix {html_escape(_names(result.fixed_out))}, press Make the atlas again, and "
                         f"{'it is' if len(result.fixed_out) == 1 else 'they are'} printed too.")
        text = QLabel("<br>".join(lines))
        text.setWordWrap(True)
        text.setTextFormat(Qt.TextFormat.RichText)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(text)
        row = QHBoxLayout()
        folder = QPushButton("Open the folder")
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(result.path))))
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        self.open_pdf = QPushButton("Open the PDF")
        self.open_pdf.clicked.connect(self._open_pdf)
        self.open_pdf.setDefault(True)
        row.addWidget(folder)
        row.addStretch(1)
        row.addWidget(close)
        row.addWidget(self.open_pdf)
        lay.addLayout(row)
        self.resize(560, self.sizeHint().height())

    @staticmethod
    def _short(path, town_folder):
        """The folder as the EO knows it: from the town folder's name down (Abulug_Precincts/maps/atlas)."""
        base = os.path.dirname(os.path.abspath(town_folder))
        p = os.path.abspath(path)
        return os.path.relpath(p, base) if p.startswith(base + os.sep) else p

    def _open_pdf(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(self.result.path))
        self.close()

