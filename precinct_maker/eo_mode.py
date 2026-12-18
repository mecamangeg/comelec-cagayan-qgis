"""EO mode and full mode (1.4.0, docs/eo-mode-plan-2026-12-11.md; the PES's decisions of 11 December 2026).

Every computer is in EO mode unless the provincial office's key file is installed (decision 5, B). In EO mode the
Election Officer changes only:
- precinct boundaries (the shapes; the barangay fields that QGIS fills from the shape follow),
- the territory description (COVERAGE),
- where a voting center stands (its point; nothing else about it),
- sitio and purok points.
Everything from the POP changes only through Import POP (Update from the POP), never by hand.

How it is held:
- The layers the EO never changes (the town boundary, barangays, roads, street blocks) are read-only in QGIS:
  QGIS's own editing tools cannot even start. The add-on's own writes (totals, the POP's order) go to the file
  directly (precincts._write), so they still work.
- The precinct and voting-center layers stay editable (Move boundary is QGIS's own vertex tool), with a guard: an
  edit QGIS's tools make that adds or deletes a feature, or changes a field the EO may not change, is undone at once
  with a plain message. The add-on's own edits are named "COMELEC Cagayan QGIS: ..." and are trusted.
- The attribute forms show every field but the territory description as read-only.

No signature: the key file stops accidents, not someone determined (decision 5). A computer in full mode records, in
every map file it opens, the day it did (mode_log), so the provincial office sees it when the map comes back.
Outside the QGIS desktop (the tests, scripts, qgis_process) the add-on is in full mode: an EO only ever runs the
desktop. Tests choose a mode with set_override().
"""
import datetime
import os

from qgis.core import Qgis, QgsApplication, QgsMessageLog

from .compat import bar_text, drop_redo, log_text

LOG_TAG = "COMELEC Cagayan QGIS"
EDIT_PREFIX = "COMELEC Cagayan QGIS"           # every edit command of the add-on starts with this (trusted)
KEY_NAME = "COMELEC_full_mode.key"
KEY_FOLDER = "precinct_maker"                  # under the QGIS profile folder
KEY_FIRST_LINE = "COMELEC Cagayan QGIS full mode key"
MODE_LOG = "mode_log"                          # the information table's row: the days full mode opened this file
MODE_LOG_KEEP = 60
EO_WORDS = "EO mode"
UNDONE = ("In EO mode {what}. That change was undone. {how}")
HOW = {
    "precincts": "Precincts, their numbers and their POP values change only through Import POP (3 Voters). You can "
                 "move boundaries and write the territory description.",
    "voting_centers": "Voting centers come from the POP. You can move a voting center's point to its building.",
}
READ_ONLY_ROLES = ("aor", "barangays", "roads", "blocks")
GUARDED_ROLES = ("precincts", "voting_centers")
EO_FIELDS = {"precincts": {"COVERAGE"}, "voting_centers": set()}   # typed by the EO; QGIS's auto-filled ones too

_OVERRIDE = None
_GUARDS = {}         # layer id -> (layer, connections)


def notify(text):
    """Tell the EO (the message bar when QGIS's window is there) and log it. Tests replace it."""
    QgsMessageLog.logMessage(log_text(text), LOG_TAG, Qgis.MessageLevel.Warning)
    try:
        from qgis.utils import iface
        if iface is not None and hasattr(iface, "messageBar"):
            iface.messageBar().pushWarning("COMELEC Cagayan QGIS", bar_text(text))
    except Exception:  # noqa: BLE001 - a message never stops the undo
        pass   # nosec B110


# ---------------------------------------------------------------------------------------------------- the mode
def set_override(full):
    """Tests: True (full mode), False (EO mode) or None (decide as usual)."""
    global _OVERRIDE
    _OVERRIDE = full


def key_dir():
    return os.path.join(QgsApplication.qgisSettingsDirPath(), KEY_FOLDER)


def key_path():
    return os.path.join(key_dir(), KEY_NAME)


def read_key(path):
    """{'office': ..., 'issued': ...} for a key file, or None when the file is not one."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            lines = [ln.strip() for ln in fh.read(4096).splitlines()]
    except (OSError, UnicodeDecodeError):
        return None
    if not lines or lines[0] != KEY_FIRST_LINE:
        return None
    out = {"office": "", "issued": ""}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        if k.strip().lower() in out:
            out[k.strip().lower()] = v.strip()
    return out


def installed_key():
    return read_key(key_path())


def desktop():
    """True inside the QGIS desktop application (where an EO works); False in tests, scripts and qgis_process."""
    try:
        return QgsApplication.platform() == "desktop"
    except Exception:  # noqa: BLE001
        return False


def is_full():
    if _OVERRIDE is not None:
        return bool(_OVERRIDE)
    if not desktop():
        return True
    return installed_key() is not None


def describe():
    """The panel's mode line."""
    if not is_full():
        return EO_WORDS
    key = installed_key()
    if key and key.get("office"):
        return f"Full mode (key from {key['office']})"
    return "Full mode"


def make_key(path, office, day=None):
    """Write a key file for another computer (full mode only). Returns the path."""
    day = day or datetime.date.today()
    office = " ".join(str(office or "").split())
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"{KEY_FIRST_LINE}\noffice: {office}\nissued: {day:%Y-%m-%d}\n")
    return path


def install_key(src):
    """Copy a key file into this computer's QGIS profile. Returns its details; raises ValueError when the file is not
    a key file. Full mode starts at once (the panel applies it again)."""
    key = read_key(src)
    if key is None:
        raise ValueError("That file is not a COMELEC Cagayan QGIS key file.")
    os.makedirs(key_dir(), exist_ok=True)
    with open(src, encoding="utf-8-sig") as fh:
        text = fh.read()
    with open(key_path(), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return key


def remove_key():
    """Back to EO mode on this computer (at once). True when a key was removed."""
    try:
        os.remove(key_path())
        return True
    except FileNotFoundError:
        return False


def log_full_use(gpkg, day=None):
    """Full mode opened this map file: record the day once (the information table's mode_log). Returns the line
    written, or None (EO mode, already recorded today, or the file cannot take it)."""
    if not is_full() or not desktop() and _OVERRIDE is None:
        return None
    from . import workspace as W
    day = day or datetime.date.today()
    key = installed_key() or {}
    line = f"{day:%Y-%m-%d} full mode" + (f" ({key['office']})" if key.get("office") else "")
    try:
        old = (W.read_meta(gpkg).get(MODE_LOG) or "").splitlines()
    except Exception:  # noqa: BLE001
        return None
    if any(ln.startswith(f"{day:%Y-%m-%d} ") for ln in old):
        return None
    try:
        W.write_meta(gpkg, **{MODE_LOG: "\n".join((old + [line])[-MODE_LOG_KEEP:])})
    except Exception:  # noqa: BLE001 - provenance only
        return None
    return line


# ---------------------------------------------------------------------------------------------------- the layers
def trusted(text):
    return str(text or "").startswith(EDIT_PREFIX)


def allowed_fields(layer, role):
    """The fields an EO edit may change on a guarded layer: the EO's own, plus those QGIS fills from the shape."""
    out = set(EO_FIELDS.get(role, set()))
    fields = layer.fields()
    for i in range(fields.count()):
        try:
            if layer.defaultValueDefinition(i).applyOnUpdate():
                out.add(fields.at(i).name())
        except AttributeError:
            pass
    return out


def apply(ws):
    """Put the workspace's layers in the computer's mode. Called whenever a workspace is activated."""
    full = is_full()
    for role in READ_ONLY_ROLES:
        lyr = ws.layers.get(role)
        if lyr is None:
            continue
        try:
            if not full and lyr.isEditable():
                lyr.commitChanges() if lyr.isModified() else lyr.rollBack()
            lyr.setReadOnly(not full)
        except RuntimeError:
            continue
    for role in GUARDED_ROLES:
        lyr = ws.layers.get(role)
        if lyr is None:
            continue
        if full:
            detach(lyr)
        else:
            attach(lyr, role)
            _forms_read_only(lyr, role)
    if full:
        _forms_as_configured(ws)
        log_full_use(ws.gpkg)


def _forms_as_configured(ws):
    """Full mode: the forms as forms.py makes them (a project saved in EO mode, or the key just installed)."""
    from . import forms
    for role in GUARDED_ROLES:
        lyr = ws.layers.get(role)
        if lyr is None:
            continue
        cfg = lyr.editFormConfig()
        for i in range(lyr.fields().count()):
            cfg.setReadOnly(i, False)
        lyr.setEditFormConfig(cfg)
    try:
        forms.configure_precincts(ws.precincts, ws.meta)
        forms.configure_voting_centers(ws.voting_centers, ws.meta)
    except Exception:  # noqa: BLE001 - a form's look never stops opening the map
        pass   # nosec B110


def _forms_read_only(layer, role):
    keep = EO_FIELDS.get(role, set())
    cfg = layer.editFormConfig()
    for i in range(layer.fields().count()):
        if layer.fields().at(i).name() not in keep:
            cfg.setReadOnly(i, True)
    layer.setEditFormConfig(cfg)


def attach(layer, role):
    """The EO-mode guard on a precinct or voting-center layer (once per layer)."""
    if layer.id() in _GUARDS:
        return
    state = {"text": None, "bad": None, "undoing": False}

    def started(text):
        state["text"], state["bad"] = text, None

    def bad(what, rank=1):
        """Note what the edit did wrong; a feature added or deleted (rank 2) is named before a field (rank 1), as the
        number guard changes a new precinct's number before QGIS reports the feature added."""
        if state["undoing"] or trusted(state["text"]) or state["text"] is None:
            return
        if state["bad"] is None or rank > state["bad"][0]:
            state["bad"] = (rank, what)

    def added(_fid):
        bad("new precincts come only from the POP" if role == "precincts" else
            "new voting centers come only from the POP", 2)

    def deleted(_fid):
        bad("precincts are removed only by the POP" if role == "precincts" else
            "voting centers are removed only by the POP", 2)

    def changed(_fid, idx, _value):
        try:
            name = layer.fields().at(idx).name()
        except Exception:  # noqa: BLE001
            name = ""
        if name not in allowed_fields(layer, role):
            bad(f"{name or 'that field'} is not changed by hand")

    def ended():
        what, text = state["bad"], state["text"]
        state["text"], state["bad"] = None, None
        if what is None:
            return
        what = what[1]
        stack = layer.undoStack()
        index = stack.index()
        from qgis.PyQt.QtCore import QTimer
        QTimer.singleShot(0, lambda: _undo(layer, stack, index, text, what, role, state))

    def destroyed():
        state["text"], state["bad"] = None, None

    conns = [(layer.editCommandStarted, started), (layer.featureAdded, added), (layer.featureDeleted, deleted),
             (layer.attributeValueChanged, changed), (layer.editCommandEnded, ended),
             (layer.editCommandDestroyed, destroyed)]
    for sig, slot in conns:
        sig.connect(slot)
    layer.willBeDeleted.connect(lambda lid=layer.id(): _GUARDS.pop(lid, None))
    _GUARDS[layer.id()] = (layer, conns)


def _undo(layer, stack, index, text, what, role, state):
    """Undo the EO's last edit when nothing came after it; tell the EO why."""
    try:
        if not layer.isEditable() or stack.index() != index or index <= 0:
            return
        cmd = stack.command(index - 1)
        if cmd is None or cmd.text() != text:
            return
        state["undoing"] = True
        try:
            stack.undo()
            drop_redo(stack)    # nor can Redo put it back (QGIS's Ctrl+Shift+Z, the panel's Redo)
        finally:
            state["undoing"] = False
    except RuntimeError:          # the layer is gone
        return
    notify(UNDONE.format(what=what, how=HOW.get(role, "")).strip())


def detach(layer=None):
    """Take the guard off (one layer, or all): full mode, or the add-on unloaded."""
    for lid in [layer.id()] if layer is not None else list(_GUARDS):
        hook = _GUARDS.pop(lid, None)
        if hook is None:
            continue
        lyr, conns = hook
        for sig, slot in conns:
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass


def guarded(layer):
    return layer is not None and layer.id() in _GUARDS
