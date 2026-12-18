"""The guided EO screens (1.4.0, phase 3; docs/eo-mode-plan-2026-12-11.md, "What the EO sees").

In EO mode the panel opens on a status card (the town, the kit ID, the POP and its date, the territories checked and
left, what waits) with one button, Next step. The seven steps are screens with one row on top (1.5.0-beta2): back, the
step's title, next, the status card (i) and Clean view (the eye). A step's words fold to one line, About this step.

1. Open my kit: the kit checks (QGIS's version, the add-on's version against the kit's, a kit opened from inside its
   ZIP, a synced or read-only folder), then the Setup page (the mode line, Open workspace).
2. Update from the POP: the POP in use and what waits, Go back to a restore point, then the Voters page (Import POP).
3. Review what changed: one precinct at a time (new in the POP, dropped from it, changed since the kit, a check that
   no longer holds), with From one precinct, From several precincts, Give its land to one precinct, Territory checked.
4. Adjust boundaries: the voting centers to place (folded), then the Draw page. Its tools are the icons at the top.
5. Check: the Check page. 6. Make the atlas: the Maps page. 7. Send back: the return ZIP (returns.py).

The steps with a page of the panel show it under their header: the tab bar is hidden, and a page the add-on opens by
itself (a message's link, Needs your attention) brings its step along (follow_tab). In full mode none of this shows.
"""
import datetime
import hashlib
import json
import os
import re
import shutil
import tempfile
from html import escape

from qgis.core import Qgis, QgsCoordinateTransform, QgsGeometry, QgsProject, QgsSettings
from qgis.gui import QgsRubberBand
from qgis.PyQt.QtCore import QEvent, QSize, Qt, QTimer, QUrl
from qgis.PyQt.QtGui import QColor, QDesktopServices
from qgis.PyQt.QtWidgets import (QAbstractItemView, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel,
                                 QMessageBox, QScrollArea, QSizePolicy, QTableWidgetItem, QVBoxLayout, QWidget)

from . import eo_mode, locks, pop_check, pop_import, pop_table, returns
from . import precincts as P
from . import snapshots as S
from .compat import as_written, bar_text, exec_dialog, plain_box
from .dialogs import FitTable

TITLE = "COMELEC Cagayan QGIS"
STEPS = (("open", "Open my kit"), ("update", "Update from the POP"), ("review", "Review what changed"),
         ("adjust", "Adjust boundaries"), ("check", "Check"), ("atlas", "Make the atlas"), ("send", "Send back"))
KEYS = [k for k, _n in STEPS]
NAMES = [n for _k, n in STEPS]
TAB = {"open": 0, "update": 2, "adjust": 1, "check": 3, "atlas": 4}   # the panel's page a step shows under it
STEP_OF_TAB = {i: KEYS.index(k) for k, i in TAB.items()}
OWN = ("review", "send")                         # the steps with a screen of their own (no page under them)
GUIDE = -2                                       # the Guide page, reached from a help link (not a step)
GUIDE_AT = {"adjust": "adjust", "check": "check", "atlas": "maps"}   # where the Guide explains a step; else "eo-steps"
NEXT_STEP = "precinct_maker/eo_step/"            # + a hash of the map file's path: the step to do next
INTRO = {
    "open": "Open your kit's map file from its own folder. The add-on checks that the kit can be worked on safely "
            "here.",
    "update": "Import POP with your office's POP file or EBAD's: you decide which. You see its date and what will "
              "change before anything is written; a restore point is saved first.",
    "review": "Each precinct the update or your work changed, one at a time. Show it on the map, give a new precinct "
              "its land, give a dropped precinct's land to a neighbour, then mark its territory checked.",
    "adjust": "Choose a barangay, then work with the icons at the top: adjust boundaries (drag a precinct's points; "
              "the neighbour follows), give land, place voting centers, add sitios or puroks. <b>More</b> has Describe "
              "territories. Mark each territory checked when it is right.",
    "check": "Run the checks: gaps, overlaps, precincts outside their barangay, missing descriptions, and the map "
             "against the stored POP. Over 200 voters is a warning only.",
    "atlas": "Every page prints the date of the POP it was made from. In the precinct atlas, a barangay that waits "
             "for a corrected POP prints DRAFT with its own POP date; the final atlas waits for the corrected POP.",
    "send": "One file for the provincial office: your map file, the atlas and the list of what changed since the "
            "kit, in one ZIP in the kit folder. Send that ZIP to the provincial office.",
}
REASON_WORDS = {r: r[0].upper() + r[1:] for r in locks.REASONS}
SHARES = (("A quarter of its land", 0.25), ("A third of its land", 1 / 3), ("Half of its land", 0.5))
MIN_FREE_MB = 300


# ------------------------------------------------------------------------------------------ dialogs (tests replace)
def ask_choice(parent, title, text, buttons):
    """A question with buttons named after the actions, and Cancel. Returns the button's text, or None."""
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    plain_box(box)
    made = [box.addButton(b, QMessageBox.ButtonRole.AcceptRole) for b in buttons]
    cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(made[0] if made else cancel)
    box.setEscapeButton(cancel)
    exec_dialog(box)
    hit = box.clickedButton()
    return next((b for b, m in zip(buttons, made) if m is hit), None)


def pick_kit(parent):
    """The kit's map file, from a file window (the tests replace it)."""
    path, _f = QFileDialog.getOpenFileName(parent, "Open my kit", os.path.expanduser("~"),
                                           "COMELEC Cagayan QGIS map file (*_Precincts.gpkg);;GeoPackage (*.gpkg)")
    return path


def _choose(parent, title, label, items, ok_text):
    from . import dock as D
    return D.choose_item(parent, title, label, items, ok_text)


# ------------------------------------------------------------------------------------------ 1. Open my kit: checks
ZIP_TEMP = (re.compile(r"^temp\d+_.+\.zip$", re.I),   # Windows Explorer opening a file inside a ZIP
            re.compile(r"^7zO", re.I),                 # 7-Zip
            re.compile(r"^rar\$", re.I),               # WinRAR
            re.compile(r"^\.fr-", re.I),               # GNOME's archive manager
            re.compile(r"\.zip$", re.I))               # a folder named like the ZIP itself
SYNCED = re.compile(r"^(onedrive( - .+)?|dropbox|google ?drive|my drive|icloud ?drive)$", re.I)
SYNC_ENV = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")


def _parts(path):
    return [p for p in re.split(r"[\\/]+", path or "") if p]


def _version(v):
    """'1.4.0-beta2' -> (1, 4, 0, 1, 2); a release sorts after its betas; None when not a version."""
    m = re.match(r"^\s*(\d+)\.(\d+)(?:\.(\d+))?(?:-?(alpha|beta|rc)(\d*))?", v or "", re.I)
    if not m:
        return None
    rank = {"alpha": 0, "beta": 1, "rc": 2}.get((m.group(4) or "").lower(), 3)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), rank, int(m.group(5) or 0))


def suggested_folder(town):
    """Where a kit belongs: C:\\COMELEC\\<Town> on Windows, ~/COMELEC/<Town> elsewhere."""
    from .kit import slug
    name = slug(town) if town else "Town"        # as the kit names it: "Peñablanca" -> Penablanca
    return f"C:\\COMELEC\\{name}" if os.name == "nt" else os.path.join(os.path.expanduser("~"), "COMELEC", name)


def _town_of(gpkg, meta):
    return meta.get("CITY_MUN") or os.path.basename(gpkg).replace("_Precincts.gpkg", "").replace("_", " ")


def _writable(folder):
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".write-test-", delete=True):
            pass
        return True
    except OSError:
        return False


def kit_checks(gpkg, qgis_int=None, qgis_text=None, addon=None, env=None, free_mb=None, temp=None):
    """What step 1 checks (Open my kit): [pop_check.Finding] at FIX FIRST, PLEASE CHECK or GOOD TO KNOW, each saying
    what to do. gpkg None: only QGIS's version. The other arguments are for the tests."""
    from . import workspace as W
    from .kit import ADDON_STEM, addon_version
    out = []

    def add(level, where, text, fix):
        out.append(pop_check.Finding("EO-KIT", text, fix, where={"brgy": where}, level=level))
    qi = qgis_int or Qgis.QGIS_VERSION_INT
    qt = qgis_text or Qgis.QGIS_VERSION
    if qi < 33400:
        add("fix", "QGIS", f"This computer has QGIS {qt}. The add-on needs QGIS 3.34 or newer.",
            "Install QGIS 3.34 LTR (or newer), then open the kit again.")
    if not gpkg:
        return out
    meta = W.read_meta(gpkg)
    town = _town_of(gpkg, meta)
    where_to = suggested_folder(town)
    try:
        sources = json.loads(meta.get("KIT_SOURCES") or "{}")
    except ValueError:
        sources = {}
    kit_v = (sources.get("addon_version") if isinstance(sources, dict) else "") or ""
    mine = addon or addon_version()
    a, b = _version(mine), _version(kit_v)
    if a and b and a < b:
        add("fix", "Add-on", f"This kit was made with add-on {kit_v}; this computer has {mine}, an older one.",
            f"Install the add-on that came with the kit ({ADDON_STEM}-{kit_v}.zip in the kit folder): Plugins › "
            "Manage and Install Plugins › Install from ZIP. Then open the kit again.")
    elif a and b and a > b:
        add("note", "Add-on", f"This kit was made with add-on {kit_v}; this computer has {mine}, a newer one.",
            "Nothing to do: it opens the kit as it is.")
    name = os.path.basename(gpkg)
    folder = os.path.dirname(os.path.abspath(gpkg))
    parts = _parts(folder)
    in_zip = "/vsizip/" in gpkg.lower().replace("\\", "/") or any(p.search(x) for x in parts for p in ZIP_TEMP)
    tmp = os.path.normcase(os.path.abspath(temp or tempfile.gettempdir()))
    in_temp = os.path.normcase(os.path.abspath(folder)).startswith(tmp + os.sep)
    if in_zip:
        add("fix", "Folder", "The map file is open from inside the kit's ZIP, in a temporary folder: your work there "
            "can be lost.", f"Unzip the kit to {where_to} (right-click the ZIP › Extract All), then open {name} from "
            "there.")
    elif in_temp:
        add("check", "Folder", f"The kit is in a temporary folder ({folder}), which the computer may empty.",
            f"Move the kit folder to {where_to}, then open it from there.")
    env = os.environ if env is None else env
    synced = any(SYNCED.match(x) for x in parts)
    for k in SYNC_ENV:
        root = env.get(k)
        if root and os.path.normcase(os.path.abspath(folder)).startswith(os.path.normcase(os.path.abspath(root))):
            synced = True
    if synced:
        add("fix", "Folder", "The kit is in a folder that OneDrive (or another sync program) copies while you work. "
            "A map file copied while it is open can be damaged.",
            f"Move the kit folder out of it, to {where_to}, then open it from there.")
    if not _writable(folder):
        add("fix", "Folder", "This folder cannot be written to: your changes cannot be saved.",
            f"Copy the kit folder to {where_to} (a folder of your own), then open it from there.")
    elif not os.access(gpkg, os.W_OK):
        add("fix", "Map file", f"{name} is read-only: your changes cannot be saved.",
            f"Right-click it › Properties › untick Read-only (or copy the kit folder to {where_to}).")
    if free_mb is None:
        try:
            free_mb = shutil.disk_usage(folder).free // (1024 * 1024)
        except OSError:
            free_mb = None
    if free_mb is not None and free_mb < MIN_FREE_MB:
        add("check", "Folder", f"Only {free_mb} MB is free on this drive. Restore points and the atlas need room.",
            "Free some space, or move the kit to a drive with more room.")
    if not meta.get("KIT_ID"):
        add("note", "Map file", "This map file has no kit ID: it was made before 1.4.0, so there is no copy of the kit "
            "as issued.", "Going back to the kit as issued, and the list of what changed since the kit, are not "
            "available for it. Everything else works.")
    return out


def _breakable(text):
    """A path may wrap after each folder (a long path never widens the panel)."""
    return text.replace("\\", "\\\u200b").replace("/", "/\u200b")


def findings_html(findings):
    """Step 1's findings as a list in words: the level, where, what is wrong, what to do (a table is too narrow
    for the panel)."""
    from .dialogs import LEVEL_COLORS
    out = []
    for f in findings:
        color = LEVEL_COLORS[f.level][0]
        out.append(f"<p><b style='color:{color}'>{pop_check.LEVEL_WORDS[f.level]}</b> ({escape(f.where['brgy'])}): "
                   f"{escape(_breakable(f.text))}<br><i>What to do:</i> {escape(_breakable(f.fix))}</p>")
    return "".join(out)


def verdict(findings):
    """(state, words) for the banner of step 1."""
    levels = {f.level for f in findings}
    if "fix" in levels:
        return "fix", "Fix these first, then press Check my kit again."
    if "check" in levels:
        return "check", "Your kit can be used. Please check the points below."
    return "good", "Your kit is ready."


# ------------------------------------------------------------------------------------------ the status card
def status(ws, checks=None):
    """The status card's facts: {"town", "province", "kit_id", "pop", "waiting" [words], "checked", "total",
    "reviewed", "returned_at", "kit_fix" (FIX FIRST rows of the kit check, when given)}."""
    from . import layouts
    from . import workspace as W
    meta = W.read_meta(ws.gpkg)
    st = locks.stages(ws)
    numbers = {(P._txt(f["PRC_NO"]) or "").upper() for f in ws.precincts.getFeatures()} - {""}
    waiting = pop_import.waiting_of(meta)
    return {"town": ws.citymun, "province": (ws.meta or {}).get("PROV", ""), "kit_id": meta.get("KIT_ID") or "",
            "pop": layouts.pop_line(ws, key="\0"),
            "waiting": [pop_import.waiting_text(w) for _k, w in sorted(waiting.items(), key=lambda kv: kv[1]["brgy"])],
            "checked": len([n for n in returns.checked_numbers(ws, st) if n in numbers]), "total": len(numbers),
            "reviewed": len([n for n, s in st.items() if s["current"] and s["stage"] == returns.REVIEWED]),
            "returned_at": meta.get(returns.RETURNED_KEY) or "",
            "kit_fix": len([f for f in (checks or []) if f.level == "fix"])}


def _when(stamp):
    try:
        d = datetime.datetime.strptime(stamp[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        return stamp
    return f"{d.day} {d:%b %Y}, {d:%H:%M}"


def card_html(s):
    """The status card in words."""
    lines = [f"<b style='font-size:12pt'>{escape(s['town'] or '')}</b>"
             + (f", {escape(s['province'])}" if s.get("province") else ""),
             f"Kit: {escape(s['kit_id'])}" if s["kit_id"] else "Kit: no kit ID (made before 1.4.0)",
             escape(s["pop"]) if s["pop"] else "POP: none imported yet",
             f"Territories checked: <b>{s['checked']} of {s['total']}</b>"
             + (f" ({s['total'] - s['checked']} left)" if s["total"] > s["checked"] else " (all)")]
    lines += [f"<span style='color:#a55a00'>{escape(w)}</span>" for w in s["waiting"]]
    if s.get("kit_fix"):
        lines.append(f"<span style='color:#b00020'><b>Kit check: {s['kit_fix']} thing"
                     f"{'s' if s['kit_fix'] != 1 else ''} to fix first</b> (step 1)</span>")
    if s["returned_at"]:
        lines.append(f"Sent back: {escape(_when(s['returned_at']))}")
    return "<br>".join(lines)


# ------------------------------------------------------------------------------------------ 3. Review what changed
def review_items(ws):
    """The precincts to review, by barangay and number: [{"prc", "brgy", "key", "kind" ("new": in the POP, not drawn;
    "dropped": drawn, no longer in the POP; "changed": changed since the kit as issued; "recheck": changed since its
    territory was checked), "what", "rv_then", "rv_now", "stage", "old" / "new" (QgsGeometry or None),
    "merged_into"}]. A barangay that waits for a corrected POP has none (it keeps its earlier POP)."""
    from . import finetune
    from . import workspace as W
    pop = pop_table.load(ws.gpkg)
    waiting = pop_import.waiting_of(W.read_meta(ws.gpkg))
    st = locks.stages(ws)
    items, seen = [], set()
    feats = {}
    for f in ws.precincts.getFeatures():
        feats.setdefault((P._txt(f["PRC_NO"]) or "").upper(), f)

    def add(no, brgy, key, kind, what, rv_then=None, rv_now=None, old=None, new=None, merged=""):
        seen.add(no)
        items.append({"prc": no, "brgy": brgy, "key": key, "kind": kind, "what": what, "rv_then": rv_then,
                      "rv_now": rv_now, "stage": returns.stage_words(st.get(no)), "old": old, "new": new,
                      "merged_into": merged})
    for no in P.pop_undrawn(ws, pop):
        r = pop.rows[no]
        key = pop_table._key(r.get("BRGY_CODE"), r.get("BRGY"))
        if key not in waiting:
            add(no, r.get("BRGY") or "", key, "new", "new in the POP: not drawn yet", rv_now=r.get("TOT_RV"))
    if pop:
        for no, f in feats.items():
            key = P.brgy_key(f)
            if not no or key in waiting or finetune._pop_row(pop, no) is not None:
                continue
            into = (pop.rows.get(no) or {}).get("MERGED_INTO") or ""
            add(no, P._txt(f["BRGY"]), key, "dropped",
                f"merged into {into} in the POP" if into else "dropped from the POP",
                rv_then=P._txt(f["TOT_RV"]) or None, new=QgsGeometry(f.geometry()), merged=into)
    for r in returns.changes(ws) or []:
        if not r["prc"] or r["prc"] in seen or r["new"] is None:
            continue
        add(r["prc"], r["brgy"], r["key"], "changed", returns.describe(r), r["rv_then"], r["rv_now"], r["old"],
            r["new"])
    for no, s in st.items():
        if no in seen or s["current"] or no not in feats:
            continue
        f = feats[no]
        add(no, P._txt(f["BRGY"]), P.brgy_key(f), "recheck", f"changed since its territory was checked ({s['day']})",
            rv_now=P._txt(f["TOT_RV"]) or None, new=QgsGeometry(f.geometry()))
    items.sort(key=lambda i: (i["brgy"], i["prc"]))
    return items


def short_stage(words):
    """returns.stage_words in a few words, for a narrow list: 'Checked (adjusted)', 'EO reviewed', 'Check again',
    'Not checked', 'Final'."""
    if words.startswith("check again"):
        return "Check again"
    if words.startswith(locks.CHECKED):
        return "Checked" + words[len(locks.CHECKED):].split(",")[0]
    if words.startswith(returns.REVIEWED):
        return returns.REVIEWED
    if words.startswith(locks.FINAL):
        return locks.FINAL
    return "Not checked"


def _undoable(ws, key, label, fn):
    """A Review action as one Undo step (the panel's Undo and History take it back)."""
    sid = S.take(ws, key, label, "button")
    try:
        out = fn()
    except Exception:
        S.drop(ws, sid)
        raise
    S.finish(ws, sid)
    return out


def new_from_one(ws, new_no, src_no, share=None):
    """From one precinct (or the first piece of From several precincts), as one Undo step. Returns finetune's
    result."""
    from . import finetune
    src = finetune.find(ws, src_no)
    return _undoable(ws, P.brgy_key(src), f"New precinct {new_no} from {P._txt(src['PRC_NO'])}",
                     lambda: finetune.from_one(ws, new_no, src_no, share=share))


def dropped_to_one(ws, gone_no, to_no):
    """Give a dropped precinct's land to one precinct, as one Undo step."""
    from . import finetune
    gone = finetune.find(ws, gone_no)
    return _undoable(ws, P.brgy_key(gone), f"{P._txt(gone['PRC_NO'])}'s land to {to_no}",
                     lambda: finetune.land_to_one(ws, gone_no, to_no))


def _drawn_in(ws, key, but=""):
    out = []
    for f in ws.precincts.getFeatures():
        no = (P._txt(f["PRC_NO"]) or "").upper()
        if no and no != but and P.brgy_key(f) == key:
            out.append((no, P._txt(f["TOT_RV"])))
    return sorted(set(out))


def _label(no, rv):
    return f"{no} ({rv} voters)" if rv not in (None, "") else no


# ------------------------------------------------------------------------------------------ the panel
class Fitted(QFrame):
    """What a step and the status card scroll: as tall as it needs at the panel's width. A layout's own least height
    counts wrapped words and buttons at their narrowest; a scroll area takes it, and showed a scroll bar over empty
    space."""

    def minimumSizeHint(self):
        return QSize(super().minimumSizeHint().width(), 0)


class FitScroll(QScrollArea):
    """A step's words and its part: as tall as they need at the panel's width, and able to shrink to a few lines with a
    scroll bar. A short screen (an EO's 768-pixel laptop) then scrolls the step instead of making QGIS taller than the
    screen, which cut the buttons off (GUI s64c: the panel at least 775 px tall, QGIS 941 px in an 803 px window). A
    plain scroll area's size hint ignores wrapped words."""
    SHRINK = 70          # px: the least it keeps when the screen is short (about three lines)

    def __init__(self, widget):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setWidget(widget)

    def sizeHint(self):
        w = self.widget()
        hint = w.sizeHint()
        width = self.viewport().width()
        h = w.heightForWidth(width) if width > 0 and w.hasHeightForWidth() else -1
        return QSize(hint.width(), (h if h >= 0 else hint.height()) + 2 * self.frameWidth())

    def minimumSizeHint(self):
        return QSize(super().minimumSizeHint().width(), min(self.SHRINK, self.sizeHint().height()))

    def eventFilter(self, obj, event):
        if obj is self.widget() and event.type() == QEvent.Type.LayoutRequest:
            self.updateGeometry()      # its words changed: the panel lays the step out again
        return super().eventFilter(obj, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self.updateGeometry()      # another width: other line breaks


class ReviewList(FitTable):
    """The review list: it fills the step's height, but asks for only a few rows, so on a short screen the buttons under
    it stay in sight (a table's own size hint, about 200 px, pushed them out of the step). What changed, the column that
    says what to do, gets the most room, with the barangay above its words. The other two take what their words need, up
    to a share of the width, then wrap ("Checked (referred to the province)" left What changed a few letters wide)."""
    ROWS = 4
    NARROW = 330

    def fit(self):
        self.heading(0, "Precinct", "Pre-\ncinct")
        self.share({0: 0.3, 2: 0.29})
        super().fit()

    def sizeHint(self):
        s = super().sizeHint()
        return QSize(s.width(), self.horizontalHeader().sizeHint().height() + self.ROWS *
                     self.verticalHeader().defaultSectionSize() + 2 * self.frameWidth())


class StepsPanel(QWidget):
    """The status card and the seven steps (EO mode), above the panel's pages."""

    def __init__(self, dock):
        super().__init__(dock)
        from .dock import QGIS_ICONS, GiveWayLayout, Reflow, ToolIcon, _button, _guarded, _wrap
        from .dialogs import Banner
        self.dock = dock
        self.step = -1                          # -1: the status card; GUIDE: the Guide page; else the step's index
        self._before = -1                       # where the Guide's back goes: the step the EO came from, or the card
        self._switching = False
        self._checks, self._checks_for = [], None
        self._items = []
        self._bands = []
        self._place_tool = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._refresh_now)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)

        # the status card
        self.card = Fitted()
        self.card.setFrameShape(QFrame.Shape.StyledPanel)
        cv = QVBoxLayout(self.card)
        self.card_text = _wrap("")
        self.card_text.setAccessibleName("Status card")
        self.card_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        cv.addWidget(self.card_text)
        self.next_btn = _button("Next step", self.next_from_card, "Go on with the step to do next")
        self.next_btn.setAccessibleName("Next step")
        f = self.next_btn.font()
        f.setBold(True)
        self.next_btn.setFont(f)
        cv.addWidget(self.next_btn)
        cv.addWidget(_wrap("<b>The steps</b>"))
        self.step_btns = []
        for i, (_k, name) in enumerate(STEPS):
            b = _button(f"{i + 1} {name}", lambda _c=False, n=i: self.show_step(n))
            b.setAccessibleName(f"Step {i + 1}, {name}")
            self.step_btns.append((b, False))
        cv.addWidget(Reflow(self.step_btns))
        cv.addWidget(self.dock._help_link("top", "How does the panel work? (Guide)"))
        cv.addStretch(1)
        self.card_area = self.dock._scroll(self.card)    # a short or narrow panel scrolls the card
        lay.addWidget(self.card_area, 1)

        # a step: one row with back, its title, next, the status card and Clean view; its words, folded; its own part
        self.frame = QWidget()
        fv = GiveWayLayout(self.frame)
        fv.setContentsMargins(0, 0, 0, 0)

        def icon(name, spoken, text, press):
            return ToolIcon(f"{QGIS_ICONS}{name}.svg", spoken, text, text, lambda: _guarded(press, dock), tool=False)
        self.back_btn = icon("mActionArrowLeft", "Previous step", "Back", self.back)
        self.header = QLabel()
        self.header.setWordWrap(True)
        self.header.setAccessibleName("Step title")
        self.fwd_btn = icon("mActionArrowRight", "Continue to the next step", "Next", self.forward)
        self.card_btn = icon("mActionPropertiesWidget", "Status card", "Status", self.show_card)
        self.card_btn.hint("Status card", "Your town, the kit and its POP, what is checked and what waits, and all seven "
                           "steps.")
        self.clean_btn = dock._clean_icon()
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(1)
        for w in (self.back_btn, self.header, self.fwd_btn, self.card_btn, self.clean_btn):
            bar.addWidget(w, 1 if w is self.header else 0)
        fv.addLayout(bar)
        self.about = dock._group("about", "About this step", folded_first=True)
        self.intro = _wrap("")
        self.intro.setAccessibleName("What this step does")
        link = QLabel("<a href='#'>How does this step work? (Guide)</a>")
        link.setWordWrap(True)
        link.linkActivated.connect(lambda _l: dock.show_guide(
            GUIDE_AT.get(KEYS[self.step] if self.step >= 0 else "", "eo-steps")))
        av = QVBoxLayout(self.about.inner)
        av.addWidget(self.intro)
        av.addWidget(link)
        body = Fitted()
        bv = QVBoxLayout(body)
        bv.setContentsMargins(0, 0, 0, 0)
        bv.addWidget(self.about)
        self.page_box = QVBoxLayout()           # each step's own part; only the step's is shown
        self.page_box.setContentsMargins(0, 0, 0, 0)
        bv.addLayout(self.page_box, 1)
        self.body_area = FitScroll(body)        # the words and the part scroll; the row above them stays whole
        fv.addWidget(self.body_area, 1)
        fv.scrolls = (self.body_area,)
        self.page = {}

        # 1 Open my kit
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        self.kit_banner = Banner()
        self.kit_banner.setAccessibleName("Kit check")
        v.addWidget(self.kit_banner)
        self.kit_list = _wrap("")
        self.kit_list.setAccessibleName("Kit check findings")
        v.addWidget(self.kit_list)
        self.open_btn = _button("Open my kit...", self.open_kit, "Open the kit's map file (<Town>_Precincts.gpkg) "
                                "from the kit folder")
        self.open_btn.setAccessibleName("Open my kit")
        self.recheck_btn = _button("Check my kit again", self.run_kit_checks)
        v.addWidget(Reflow([(self.open_btn, False), (self.recheck_btn, False)]))
        self._add_page("open", w)

        # 2 Update from the POP
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        self.pop_text = _wrap("")
        self.pop_text.setAccessibleName("POP in use")
        v.addWidget(self.pop_text)
        self.restore_btn = _button("Go back to a restore point...", self.go_back,
                                   "Back to the map as it was: before the last POP update, at an earlier save, or "
                                   "the kit as issued. The map as it is now is kept as a restore point first")
        self.restore_btn.setAccessibleName("Go back to a restore point")
        v.addWidget(self.restore_btn)
        self._add_page("update", w)

        # 3 Review what changed
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        self.review_count = _wrap("")
        self.review_count.setAccessibleName("Precincts to review")
        v.addWidget(self.review_count)
        self.review = ReviewList(0, 3)
        self.review.setHorizontalHeaderLabels(["Precinct", "What changed", "Territory"])
        self.review.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.review.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.review.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.review.verticalHeader().setVisible(False)
        hh = self.review.horizontalHeader()
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)     # the others: ReviewList.fit
        self.review.setAccessibleName("Review list")
        self.review.itemSelectionChanged.connect(self._review_selected)
        self.review.cellDoubleClicked.connect(lambda *_: self.show_item())
        v.addWidget(self.review, 1)
        self.show_btn = _button("Show on the map", self.show_item, "Zoom to it: the kit's outline in red, dashed; "
                                "the map's in blue")
        self.show_btn.setAccessibleName("Show this precinct on the map")
        self.from_one_btn = _button("From one precinct...", self.from_one,
                                    "Cut the new precinct out of one precinct, sized by voters, along the streets")
        self.from_one_btn.setAccessibleName("From one precinct")
        self.from_several_btn = _button("From several precincts...", self.from_several,
                                        "Give the new precinct a first piece of one precinct; then Give land from the "
                                        "others (step 4)")
        self.from_several_btn.setAccessibleName("From several precincts")
        self.give_one_btn = _button("Give its land to one precinct...", self.give_to_one,
                                    "The dropped precinct's land goes to one precinct of its barangay; no voters move")
        self.give_one_btn.setAccessibleName("Give its land to one precinct")
        self.checked_btn = _button("Territory checked...", self.mark_item_checked,
                                   "Record that this territory is right, and why")
        self.checked_btn.setAccessibleName("Territory checked")
        self.next_item_btn = _button("Next precinct", self.next_item)
        self.next_item_btn.setAccessibleName("Next precinct to review")
        v.addWidget(Reflow([(self.show_btn, False), (self.from_one_btn, False), (self.from_several_btn, False),
                            (self.give_one_btn, False), (self.checked_btn, False), (self.next_item_btn, False)]))
        self._add_page("review", w)

        # 4 Adjust boundaries: its tools are the icons at the top; here, the voting centers with no point yet
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        self.unplaced = dock._group("unplaced", "Voting centers to place", folded_first=True)
        uv = QVBoxLayout(self.unplaced.inner)
        self.unplaced_text = _wrap("")
        self.unplaced_text.setAccessibleName("Voting centers not placed yet")
        uv.addWidget(self.unplaced_text)
        self.place_btn = _button("Place a voting center...", self.place_vc,
                                 "A voting center of the POP with no point on the map: choose it, then click where it "
                                 "stands")
        self.place_btn.setAccessibleName("Place a voting center")
        uv.addWidget(Reflow([(self.place_btn, True)]))
        v.addWidget(self.unplaced)
        self._add_page("adjust", w)

        for key in ("check", "atlas"):
            self._add_page(key, QWidget())

        # 7 Send back
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        self.send_text = _wrap("")
        self.send_text.setAccessibleName("What will be sent back")
        v.addWidget(self.send_text)
        self.send_btn = _button("Send back", self.send_back, "Make <Town>_return_<date>.zip in the kit folder: the map "
                                "file, the atlas and the list of changes")
        self.send_btn.setAccessibleName("Send back")
        self.send_result = _wrap("")
        self.send_result.setAccessibleName("Sent back")
        self.folder_btn = _button("Open the kit folder", self.open_folder)
        self.folder_btn.setAccessibleName("Open the kit folder")
        v.addWidget(Reflow([(self.send_btn, False), (self.folder_btn, False)]))
        v.addWidget(self.send_result)
        v.addStretch(1)
        self._add_page("send", w)
        self._add_page("guide", QWidget())
        lay.addWidget(self.frame, 1)
        self.frame.setVisible(False)
        for fold in (self.about, self.unplaced):
            fold.follow(False)                  # as the EO left them; one line until then

    def _add_page(self, key, w):
        w.setVisible(False)
        self.page_box.addWidget(w, 1 if key in OWN else 0)
        self.page[key] = w

    def _show_page(self, key):
        """Show one step's own part, the others hidden: the steps' header is as tall as this step's part (a stacked
        widget sized it by the tallest, and lost the wrapped words' height for the panel's width)."""
        for k, w in self.page.items():
            w.setVisible(k == key)

    # ---------------------------------------------------------------- showing
    def active(self):
        return not eo_mode.is_full()

    def apply(self, full):
        """The panel's mode: EO mode shows the card and the steps, with the tab bar hidden; full mode the tabs."""
        d = self.dock
        d.tabs.tabBar().setVisible(full)
        self.setVisible(not full)
        if full:
            self._clear_bands()
            d.tabs.setVisible(True)
            self._stretch(False)
        else:
            self.show_card()

    def show_words(self):
        """Clean view (dock._show_words): About this step is hidden, and the eye is marked. The Guide page has no words
        of its own either."""
        self.about.setVisible(self.step != GUIDE and not self.dock.clean)
        self.clean_btn.mark(self.dock.clean)

    def _stretch(self, own):
        lay = getattr(self.dock, "body_layout", None)
        if lay is not None:
            lay.setStretchFactor(self, 1 if own else 0)
            lay.setStretchFactor(self.dock.tabs, 0 if own else 1)

    def _remember(self, i):
        ws = self.dock.ws
        if ws is not None and 0 <= i < len(STEPS):
            QgsSettings().setValue(NEXT_STEP + hashlib.sha1(os.path.abspath(ws.gpkg).encode(),
                                                            usedforsecurity=False).hexdigest()[:16], i)

    def next_index(self):
        """The step to do next: 1 Open my kit with no kit open or a kit check to fix first, else where the EO left off
        on this map file (never back to 1 once the kit is open and its check holds)."""
        ws = self.dock.ws
        if ws is None or any(f.level == "fix" for f in self._kit_checks()):
            return 0
        v = QgsSettings().value(NEXT_STEP + hashlib.sha1(os.path.abspath(ws.gpkg).encode(),
                                                         usedforsecurity=False).hexdigest()[:16], 1)
        try:
            return min(max(int(v), 1), len(STEPS) - 1)
        except (TypeError, ValueError):
            return 1

    def show_card(self):
        self.step = -1
        self._clear_bands()
        self.frame.setVisible(False)
        self.card_area.setVisible(True)
        self.dock.tabs.setVisible(False)
        self._stretch(True)
        self.fill_card()

    def fill_card(self):
        ws = self.dock.ws
        if ws is None:
            self.card_text.setText("<b>No kit open.</b><br>Start with step 1: open your kit's map file "
                                   "(&lt;Town&gt;_Precincts.gpkg) from the kit folder.")
        else:
            try:
                self.card_text.setText(card_html(status(ws, self._kit_checks())))
            except Exception as exc:  # noqa: BLE001 - the card never stops the panel
                self.card_text.setText(f"<b>{escape(ws.citymun or '')}</b><br>The status could not be read: "
                                       f"{escape(str(exc))}")
        i = self.next_index()
        self.next_btn.setText(f"Next step: {i + 1} {STEPS[i][1]}")

    def show_step(self, i, remember=True):
        """Step i (0-6), or GUIDE."""
        d = self.dock
        if i != GUIDE and i > 0 and d.ws is None:
            QMessageBox.information(d, TITLE, "Open your kit first (step 1).")
            i = 0
        self._clear_bands()
        if i == GUIDE and self.step != GUIDE:
            self._before = self.step
        self.step = i
        self.card_area.setVisible(False)
        self.frame.setVisible(True)
        key = "guide" if i == GUIDE else KEYS[i]
        if i == GUIDE:
            self.header.setText("<b>Guide</b>")
        else:
            self.header.setText(f"<b>Step {int(i) + 1} of {len(STEPS)}: {NAMES[i]}</b>")
            self.intro.setText(INTRO[key])
            if remember:
                self._remember(i)
        to = self._before if i == GUIDE else i - 1
        self.back_btn.hint("Back", f"Step {to + 1}: {NAMES[to]}." if to >= 0 else
                           "The status card." if i == GUIDE else "This is the first step.")
        self.back_btn.setEnabled(i == GUIDE or i > 0)
        last = i == len(STEPS) - 1
        self.fwd_btn.hint("Next", "This is the last step." if last else "Go back to your step first." if i == GUIDE
                          else f"Step {i + 2}: {NAMES[i + 1]}.")
        self.fwd_btn.setEnabled(i != GUIDE and not last)
        self.show_words()
        self._show_page(key)
        tab = d.tabs.count() - 1 if i == GUIDE else TAB.get(key)
        own = tab is None
        self._stretch(own)
        if tab is not None:
            self._switching = True
            try:
                d.tabs.setCurrentIndex(tab)
            finally:
                self._switching = False
        d.tabs.setVisible(not own)
        # under a page (stretch 0) it is as tall as its words need at the panel's width. Never the policy Maximum: that
        # is the height at its preferred width, and a narrow panel cut the title's last line off
        self.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Expanding if own else QSizePolicy.Policy.Preferred)
        self.fill_step()

    def follow_tab(self, index):
        """A page of the panel was opened by the add-on itself (a message, Needs your attention, a help link): its
        step comes along."""
        if self._switching or not self.active():
            return
        if index == self.dock.tabs.count() - 1:
            if self.step != GUIDE:
                self.show_step(GUIDE)
            return
        step = STEP_OF_TAB.get(index)
        if self.dock.ws is None:          # the map was closed: the tabs disabled moved the page (the card follows)
            return
        if step is not None and (self.step < 0 or TAB.get(KEYS[self.step]) != index):
            self.show_step(step)

    def next_from_card(self):
        self.show_step(self.next_index())

    def back(self):
        """The step before this one; from the Guide, where the EO came from."""
        if self.step == GUIDE and self._before < 0:
            self.show_card()
        elif self.step == GUIDE:
            self.show_step(self._before)
        elif self.step > 0:
            self.show_step(self.step - 1)

    def forward(self):
        if 0 <= self.step < len(STEPS) - 1:
            self._remember(self.step + 1)
            self.show_step(self.step + 1)

    def refresh(self, changed=False):
        """The panel was refreshed (a map opened, saved or changed): the card and the step follow, once."""
        if not self.active():
            return
        if changed:
            self._checks_for = None
            self.show_card()
            return
        self._timer.start()

    def _refresh_now(self):
        if not self.active():
            return
        if self.step == -1:
            self.fill_card()
        elif self.step >= 0:
            self.fill_step(light=True)

    def fill_step(self, light=False):
        key = KEYS[self.step] if self.step >= 0 else ""
        try:
            if key == "open":
                if not light:
                    self.run_kit_checks()
            elif key == "update":
                self._fill_update()
            elif key == "review":
                self._fill_review()
            elif key == "adjust":
                self._fill_adjust()
            elif key == "send":
                self._fill_send()
        except Exception:  # noqa: BLE001 - a step's words never stop the panel
            from .dock import unexpected
            unexpected(self.dock)

    # ---------------------------------------------------------------- 1. Open my kit
    def _kit_checks(self):
        ws = self.dock.ws
        gpkg = ws.gpkg if ws else None
        if self._checks_for != gpkg:
            self._checks, self._checks_for = kit_checks(gpkg), gpkg
        return self._checks

    def run_kit_checks(self):
        self._checks_for = None
        found = self._kit_checks()
        state, words = verdict(found)
        if self.dock.ws is None:
            state, words = "check", ("No kit open yet: press Open my kit and choose <Town>_Precincts.gpkg in the "
                                     "kit folder.")
        self.kit_banner.set_state(state, words)
        self.kit_list.setText(findings_html(found))
        self.kit_list.setVisible(bool(found))
        return found

    def open_kit(self):
        path = pick_kit(self.dock)
        if not path:
            return None
        self.dock.existing.setFilePath(path)
        self.dock.open_workspace()
        if self.dock.ws is not None:
            self.show_step(0)
        return self.dock.ws

    # ---------------------------------------------------------------- 2. Update from the POP
    def _fill_update(self):
        from . import layouts
        ws = self.dock.ws
        if ws is None:
            return
        from . import workspace as W
        waiting = pop_import.waiting_of(W.read_meta(ws.gpkg))
        line = layouts.pop_line(ws, key="\0")
        pts = len([p for p in S.restore_points(ws) if p["label"] != "as issued"])
        issued = S.as_issued(ws)
        text = [f"<b>In use:</b> {escape(line) if line else 'no POP imported yet'}"]
        text += [f"<span style='color:#a55a00'>{escape(pop_import.waiting_text(w))}</span>"
                 for _k, w in sorted(waiting.items(), key=lambda kv: kv[1]["brgy"])]
        text.append(f"Restore points: {pts}" + (", and the kit as issued" if issued else ""))
        self.pop_text.setText("<br>".join(text))

    def go_back(self):
        d = self.dock
        ws = d.ws
        if ws is None:
            return None
        pts = S.restore_points(ws)
        if not pts:
            QMessageBox.information(d, TITLE, "No restore point yet. One is saved before each POP update, and while "
                                    "you work (at most every 2 minutes, when you save).")
            return None
        labels = [("The kit as issued" if p["label"] == "as issued" else
                   f"{p['label'][0].upper()}{p['label'][1:]}, {p['created']:%d %b %Y %H:%M}") for p in pts]
        choice, ok = _choose(d, "Go back to a restore point", "Back to which map? The map as it is now is kept as a "
                             "restore point first, so you can come back to it.", labels, "Go back")
        if not ok or choice not in labels:
            return None
        p = pts[labels.index(choice)]
        if returns.unsaved(ws) and ask_choice(d, TITLE, "Your unsaved changes are dropped when you go back.",
                                              ["Go back anyway"]) is None:
            return None
        try:
            S.restore(ws, p["path"])
        except (ValueError, OSError, RuntimeError) as exc:
            QMessageBox.warning(d, TITLE, as_written(f"Could not go back: {exc}"))
            return None
        d.iface.messageBar().pushSuccess(TITLE, bar_text(f"Back to: {choice}. The map as it was is kept as a restore "
                                                         "point (before going back)."))
        d.iface.mapCanvas().refresh()
        d.refresh()
        return p["path"]

    # ---------------------------------------------------------------- 3. Review what changed
    def _fill_review(self):
        ws = self.dock.ws
        if ws is None:
            return
        keep = self.current_item()
        self._items = review_items(ws)
        r = self.review
        r.blockSignals(True)
        r.setRowCount(len(self._items))
        for row, it in enumerate(self._items):
            voters = (f"{it['rv_then']} → {it['rv_now']}" if it["rv_then"] not in (None, "") and
                      it["rv_now"] not in (None, "") and str(it["rv_then"]) != str(it["rv_now"])
                      else str(it["rv_now"] if it["rv_now"] not in (None, "") else it["rv_then"] or ""))
            what = it["what"] if not voters or "voters" in it["what"] else f"{it['what']}; {voters} voters"
            for c, text in enumerate((str(it["prc"]), f"{it['brgy']}\n{what}", short_stage(it["stage"]))):
                cell = QTableWidgetItem(text)
                cell.setToolTip(as_written(it["stage"] if c == 2 else text))
                if c == 2 and it["stage"].startswith(("Territory checked", returns.REVIEWED, locks.FINAL)):
                    cell.setForeground(QColor("#1b6e2e"))
                r.setItem(row, c, cell)
        r.fit()
        r.blockSignals(False)
        done = len([i for i in self._items if i["stage"].startswith(("Territory checked", returns.REVIEWED,
                                                                     locks.FINAL))])
        self.review_count.setText(f"{len(self._items)} precinct{'s' if len(self._items) != 1 else ''} to review; "
                                  f"{done} checked." if self._items else
                                  "Nothing to review: no precinct changed since the kit, and every check holds.")
        if keep is not None:
            self.select(keep["prc"])
        self._review_selected()

    def current_item(self):
        row = self.review.currentRow()
        return self._items[row] if 0 <= row < len(self._items) else None

    def select(self, prc):
        for row, it in enumerate(self._items):
            if it["prc"] == prc:
                self.review.selectRow(row)
                self.review.setCurrentCell(row, 0)
                return True
        return False

    def _review_selected(self):
        it = self.current_item()
        kind = it["kind"] if it else ""
        self.show_btn.setEnabled(it is not None)
        self.from_one_btn.setEnabled(kind == "new")
        self.from_several_btn.setEnabled(kind == "new")
        self.give_one_btn.setEnabled(kind == "dropped")
        self.checked_btn.setEnabled(kind in ("changed", "recheck"))
        self.next_item_btn.setEnabled(len(self._items) > 1)

    def next_item(self):
        if not self._items:
            return None
        row = (self.review.currentRow() + 1) % len(self._items)
        self.review.selectRow(row)
        self.review.setCurrentCell(row, 0)
        self.show_item()
        return self._items[row]["prc"]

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
        ws = self.dock.ws
        b = QgsRubberBand(self.dock.iface.mapCanvas(), g.type())
        b.setToGeometry(g, ws.crs)
        b.setColor(QColor(color))
        b.setFillColor(QColor(0, 0, 0, 0))
        b.setWidth(3)
        if dashed:
            b.setLineStyle(Qt.PenStyle.DashLine)
        b.show()
        self._bands.append(b)

    def show_item(self):
        """Zoom to the precinct under review: the kit's outline red and dashed, the map's blue; a new precinct not
        drawn yet: its barangay."""
        it = self.current_item()
        d = self.dock
        if it is None or d.ws is None:
            return None
        self._clear_bands()
        shapes = [g for g in (it["old"], it["new"]) if g is not None and not g.isEmpty()]
        if not shapes:
            b = next((b for b in d.ws.barangays.getFeatures() if P.brgy_key(b) == it["key"]), None)
            if b is not None and b.hasGeometry():
                shapes = [QgsGeometry(b.geometry())]
                self._band(shapes[0], "#a55a00", dashed=True)
        if it["old"] is not None and not it["old"].isEmpty():
            self._band(it["old"], "#c62828", dashed=True)
        if it["new"] is not None and not it["new"].isEmpty():
            self._band(it["new"], "#1565c0")
        if not shapes:
            return None
        rect = QgsGeometry.unaryUnion(shapes).boundingBox()
        d.zoom_to(rect, d.ws.crs)
        return it["prc"]

    def _after(self, msg, prc=None):
        d = self.dock
        d.iface.messageBar().pushSuccess(TITLE, bar_text(msg))
        d.iface.mapCanvas().refresh()
        d.refresh()
        self._fill_review()
        if prc:
            self.select(prc)
            self.show_item()

    def from_one(self, share_ask=False):
        it, d = self.current_item(), self.dock
        if it is None or it["kind"] != "new":
            return None
        srcs = _drawn_in(d.ws, it["key"])
        if not srcs:
            QMessageBox.information(d, TITLE, as_written(f"{it['brgy']} has no precinct on the map to take {it['prc']} "
                                                         "from."))
            return None
        items = [_label(n, rv) for n, rv in srcs]
        what = (f"{it['prc']} ({it['rv_now']} voters) is new in the POP. Which precinct gives "
                + ("it a first piece of its land?" if share_ask else "it its land? The land is shared by voters, "
                   "along the streets."))
        choice, ok = _choose(d, "From several precincts" if share_ask else "From one precinct", what, items,
                             "Next" if share_ask else "Cut it out")
        if not ok or choice not in items:
            return None
        src = srcs[items.index(choice)][0]
        share = None
        if share_ask:
            names = [n for n, _s in SHARES]
            part, ok = _choose(d, "From several precincts", f"How much of {src}'s land is {it['prc']}'s first piece? "
                               "Then give it land from the other precincts (step 4, Give land).", names, "Cut it out")
            if not ok or part not in names:
                return None
            share = dict(SHARES)[part]
        try:
            r = new_from_one(d.ws, it["prc"], src, share=share)
        except (ValueError, RuntimeError) as exc:
            QMessageBox.warning(d, TITLE, as_written(str(exc)))
            return None
        if r.get("whole"):
            msg = f"{it['prc']} takes the whole territory of {src}."
        elif share_ask:
            msg = (f"{it['prc']} has its first piece from {src} ({r['share_pct']}% of the land). Now give it land from "
                   "the other precincts: step 4, Give land.")
        else:
            msg = f"{it['prc']} cut out of {src}: {r['share_pct']}% of the land, by voters."
        self._after(msg + " Check it on the map, then press Territory checked. Undo takes it back.", it["prc"])
        return r

    def from_several(self):
        return self.from_one(share_ask=True)

    def give_to_one(self):
        it, d = self.current_item(), self.dock
        if it is None or it["kind"] != "dropped":
            return None
        pop = pop_table.load(d.ws.gpkg)
        targets = [(n, rv) for n, rv in _drawn_in(d.ws, it["key"], but=it["prc"]) if n in pop.rows]
        if not targets:
            QMessageBox.information(d, TITLE, as_written(f"{it['brgy']} has no other precinct of the POP on the map to "
                                                         f"take {it['prc']}'s land."))
            return None
        targets.sort(key=lambda t: t[0] != it["merged_into"])     # the POP's own choice first
        items = [_label(n, rv) for n, rv in targets]
        choice, ok = _choose(d, "Give its land to one precinct", f"{it['prc']} is {it['what']}. Which precinct takes "
                             "its land? No voters move.", items, "Give the land")
        if not ok or choice not in items:
            return None
        to = targets[items.index(choice)][0]
        try:
            dropped_to_one(d.ws, it["prc"], to)
        except (ValueError, RuntimeError) as exc:
            QMessageBox.warning(d, TITLE, as_written(str(exc)))
            return None
        self._after(f"{it['prc']}'s land went to {to}. Check {to} on the map, then press Territory checked. Undo takes "
                    "it back.", to)
        return to

    def ask_reason(self, no):
        names = [REASON_WORDS[r] for r in locks.REASONS]
        choice, ok = _choose(self.dock, "Territory checked", f"{no}: why is its territory checked?", names,
                             "Mark checked")
        if not ok or choice not in names:
            return None
        return locks.REASONS[names.index(choice)]

    def mark_item_checked(self):
        it = self.current_item()
        if it is None or it["kind"] not in ("changed", "recheck"):
            return None
        reason = self.ask_reason(it["prc"])
        if reason is None:
            return None
        return self._mark(it["prc"], reason, review=True)

    def _mark(self, no, reason, review=False):
        d = self.dock
        try:
            locks.set_stage(d.ws, no, locks.CHECKED, reason=reason)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(d, TITLE, as_written(str(exc)))
            return None
        d.iface.messageBar().pushSuccess(TITLE, bar_text(f"{no}: territory checked ({reason})."))
        if review:
            self._fill_review()
            nxt = next((i for i in self._items if not i["stage"].startswith(("Territory checked", returns.REVIEWED,
                                                                             locks.FINAL))), None)
            if nxt is not None:
                self.select(nxt["prc"])
        else:
            self._refresh_now()          # the card, or the step that shows: the icon works in every step
        return reason

    # ---------------------------------------------------------------- 4. Adjust boundaries
    def _fill_adjust(self):
        from . import voting_centers
        ws = self.dock.ws
        if ws is None:
            return
        try:
            left = voting_centers.unplaced(ws)
        except Exception:  # noqa: BLE001 - only a count
            left = []
        self.place_btn.setEnabled(bool(left))
        self.unplaced.setTitle(f"Voting centers to place: {len(left)}" if left else "Voting centers: all placed")
        names = escape("\n".join(f"• {v['name']}" for v in left))             # the POP's spelling: shown as written
        self.unplaced_text.setText(names.replace("\n", "<br>") if left else
                                   "Every voting center of the POP has its point on the map.")

    def pick_checked(self):
        """The icon Territory checked (dock._tool_strip): click a precinct whose territory is right, then say why."""
        d = self.dock
        if d.ws is None:
            return
        d._pick_precinct("Click the precinct whose territory is right.", self._checked_clicked,
                         ("Territory checked", "Click a precinct whose territory is right"), icon="checked")

    def _checked_clicked(self, f):
        no = (P._txt(f["PRC_NO"]) or "").upper()
        reason = self.ask_reason(no)
        if reason is None:
            return None
        self._mark(no, reason)
        return None

    def place_vc(self):
        from . import voting_centers
        from .tools import point_tool
        d = self.dock
        if d.ws is None:
            return None
        left = voting_centers.unplaced(d.ws)
        if not left:
            self._fill_adjust()
            return None
        if d._edit("voting_centers") is None:              # a read-only file, a missing layer: said before the choice
            return None
        items = [f"{v['name']} ({', '.join(v['precincts'])}; {v['voters']} voters)" for v in left]
        choice, ok = _choose(d, "Place a voting center", "Which voting center? Then click where it stands on the map.",
                             items, "Next")
        if not ok or choice not in items:
            return None
        name = left[items.index(choice)]["name"]
        tool = self._place_tool = point_tool.ClickTool(d.iface.mapCanvas(), stop=d.stop_mode,
                                                       clicked=lambda pt, n=name: self._place_clicked(n, pt))
        d._set_tool(tool, ("Place a voting center", f"Click where {name} stands"), icon="vc")
        d.iface.messageBar().pushInfo(TITLE, bar_text(f"Click where {name} stands."))
        return name

    def _place_clicked(self, name, pt):
        from .dock import _guarded
        return _guarded(lambda: self._place_at(name, pt), self.dock)

    def _place_at(self, name, pt):
        """Place voting center `name` at `pt` (map coordinates): one Undo step, saved at once (1.5.0-beta2): Undo takes
        it off the map again."""
        from . import quick
        d = self.dock
        canvas = d.iface.mapCanvas()
        tr = QgsCoordinateTransform(canvas.mapSettings().destinationCrs(), d.ws.voting_centers.crs(),
                                    QgsProject.instance())
        plan = quick.plan_place(d.ws, name, tr.transform(pt))
        if not plan.ok:
            QMessageBox.warning(d, TITLE, as_written(plan.error))
            return None
        if d._run_plan(plan, source="button") is None:
            return None
        d.stop_mode(done=True)
        self._fill_adjust()
        return name

    # ---------------------------------------------------------------- 7. Send back
    def _fill_send(self):
        ws = self.dock.ws
        if ws is None:
            return
        rows = returns.changes(ws)
        atl = returns.newest_atlas(ws)
        s = status(ws)
        lines = [f"Changes since the kit: {len(rows)}" if rows is not None else
                 "No copy of the kit as issued: the list of changes cannot be made here." +
                 (" The provincial office compares your map with its own copy of the kit." if s["kit_id"] else ""),
                 f"Territories checked: {s['checked']} of {s['total']}"]
        if atl is None:
            lines.append("<span style='color:#a55a00'>Atlas: none yet. Step 6 makes it.</span>")
        else:
            old = (" <span style='color:#a55a00'>(made before your last change)</span>"
                   if atl["current"] is False else "")
            lines.append(f"Atlas: {escape(os.path.basename(atl['path']))}, made {atl['made']:%d %b %Y %H:%M}{old}")
        if s["returned_at"]:
            lines.append(f"Last sent back: {escape(_when(s['returned_at']))}")
        self.send_text.setText("<br>".join(lines))

    def send_back(self):
        d = self.dock
        ws = d.ws
        if ws is None:
            return None
        if returns.unsaved(ws):
            if ask_choice(d, TITLE, "You have unsaved changes. Save them, then send back?", ["Save and send back"]) \
                    is None:
                return None
            d.save_edits()
            if returns.unsaved(ws):
                return None
        atl = returns.newest_atlas(ws)
        with_atlas = True
        if atl is None or atl["current"] is False:
            text = ("No atlas has been made yet." if atl is None else
                    f"The atlas ({os.path.basename(atl['path'])}) was made before your last change.")
            first = "Make the atlas first" if atl is None else "Make the atlas again first"
            other = "Send back without the atlas" if atl is None else "Send back this atlas"
            ans = ask_choice(d, TITLE, text + " The provincial office needs the atlas of the map you send.",
                             [first, other])
            if ans is None:
                return None
            if ans == first:
                self.show_step(KEYS.index("atlas"))
                return None
            with_atlas = atl is not None
        try:
            res = returns.make_return(ws, with_atlas=with_atlas)
        except (ValueError, OSError, RuntimeError) as exc:
            QMessageBox.warning(d, TITLE, as_written(f"Could not send back: {exc}"))
            return None
        name = escape(os.path.basename(res["path"]))     # the town's name is in it
        self.send_result.setText(f"<b>Made {name}</b> in the kit folder. Send it to the provincial office (email, "
                                 "USB or the shared drive)." + (f" {len(res['reviewed'])} checked territories moved "
                                                                "to EO reviewed." if res["reviewed"] else ""))
        d.iface.messageBar().pushSuccess(TITLE, bar_text(f"Sent back: {res['path']}"))
        d.refresh()
        self._fill_send()
        return res

    def open_folder(self):
        ws = self.dock.ws
        if ws is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(ws.folder))

