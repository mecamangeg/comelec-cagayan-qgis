"""Import a Project of Precincts (POP) table (CSV, XLSX, XLS, ODS) into the precinct layer.

One POP row = one established precinct (mother or spin-off). Rows are rolled up into
the mother/original precinct polygon with the same 4-digit number: spin-off numbers go
to SPIN_OFFS, clustered precinct numbers to CP_NO, voters are summed.
No voter names are read or stored (Data Privacy Act, RA 10173): counts only.

Importing is worked out first, without writing anything (plan_import: what the preview shows, POP-G2), then
written (apply_plan). An update changes only the POP's values on the drawn precincts (voters, spin-offs, clusters,
voting center), final (locked) ones included, and the POP kept in the workspace and the barangays' order in it: never
a shape or a precinct number (the owner's decision of 8 December: the POP wins everywhere).

Importing again keeps the workspace's merges (merge_marks): a number merged into another precinct earlier
stays merged (MERGED_INTO, no voters) while the new POP lists it under the same barangay, no precinct is drawn
on it, and the precinct it went into is still on the map. That precinct takes in the merged numbers' POP data
again, as the merge did (fold): their established precincts become its spin-offs, voters and clusters summed.
"""
import hashlib
import json
import os
import re

from . import pop_table
from .finetune import LETTERS
from .precincts import _txt, _write, brgy_key, mother_number

# The reader, the column guesser and the normalisers live in pop_check (no QGIS needed); re-exported here.
from .pop_check import (FIELDS, REQUIRED, _int, check_rows, guess_mapping, name_key, normalize_brgy,  # noqa: F401
                        normalize_precinct, normalize_psgc, read_table)
from .pop_check import match_barangays as match_barangays_rule


class PopRefused(ValueError):
    """A refusal in our own plain words, shown to the EO as it is: another town's POP, a column to choose, a file that
    cannot be read, the map changed since the preview. Any other error is one nobody planned for: the window and the
    panel then say so in their own plain sentence, never with Python's text."""


def _norm_vc(name):
    """A voting center's name as compared (voting_centers.norm): capitals, single spaces."""
    return re.sub(r"\s+", " ", "" if name is None else str(name)).strip().upper()


MERGE_CLEARED = ("SPIN_OFFS", "CP_NO", "TOT_RV", "MALE_REG", "FEMALE_REG")   # as finetune.merge_precincts clears


def merge_marks(ws, old, records):
    """Which merge marks of the POP being replaced (`old`, a pop_table.Pop) still hold with the new POP rows
    (`records`, by number): ({merged number: survivor}, ["0212A: why it is no longer merged", ...]).
    A mark is kept when the new POP lists the number under the same barangay, no precinct anywhere is drawn on it
    (unsaved edits counted), and the precinct it was merged into is still on the map in that barangay."""
    def same(a, b):   # same barangay: same key (PSGC code, else name), or the same name written another way
        return (pop_table._key(a.get("BRGY_CODE"), a.get("BRGY")) == pop_table._key(b.get("BRGY_CODE"), b.get("BRGY"))
                or normalize_brgy(a.get("BRGY")) == normalize_brgy(b.get("BRGY")) != "")

    drawn = {}
    for f in ws.precincts.getFeatures():   # the edit buffer too
        n = mother_number(f["PRC_NO"])
        if n is not None:
            drawn.setdefault(n, []).append({"BRGY_CODE": brgy_key(f), "BRGY": _txt(f["BRGY"])})
    kept, dropped = {}, []
    for no, r in sorted(old.rows.items()):
        surv = _txt(r.get("MERGED_INTO")).upper()
        if not surv:
            continue
        new, s_rec = records.get(no), records.get(surv)
        if new is None:
            why = "the new POP does not list it"
        elif not same(new, r):
            why = f"the new POP lists it under {new.get('BRGY') or 'another barangay'}"
        elif mother_number(no) in drawn:
            why = "a precinct is drawn on it again"
        elif not any(same(p, new) or same(p, r) for p in drawn.get(mother_number(surv), [])):
            why = f"{surv}, the precinct it was merged into, is no longer on the map"
        elif s_rec is not None and not same(s_rec, new):
            why = f"the new POP lists {surv} under {s_rec.get('BRGY') or 'another barangay'}"
        else:
            kept[no] = surv
            continue
        dropped.append(f"{no}: {why}")
    return kept, dropped


def _fold(groups, survivor, merged, mapping):
    """The survivor's POP values with the merged numbers taken in, as finetune.merge_plan does: the survivor's
    established precincts first, then each merged number's (lowest first), become A, B, C ...; clusters and
    voters summed. None when they would not fit one number (A-Z)."""
    num = survivor[:4]
    gs = [groups[num]] + [groups[m[:4]] for m in sorted(merged)]
    est = [survivor] + sorted(groups[num]["spins"])
    for m in sorted(merged):
        est += [m] + sorted(groups[m[:4]]["spins"])
    if len(est) > len(LETTERS):
        return None
    spin = [f"{num}{LETTERS[i]}" for i in range(1, len(est))]
    cps = sorted({c for g in gs for c in g["cps"]}, key=lambda c: (len(c), c))
    return {"SPIN_OFFS": ", ".join(spin) or None, "CP_NO": ", ".join(cps) or None,
            "TOT_RV": sum(g["rv"] for g in gs) if mapping.get("voters") else None,
            "MALE_REG": sum(g["male"] for g in gs) if mapping.get("male") else None,
            "FEMALE_REG": sum(g["female"] for g in gs) if mapping.get("female") else None}


def _town_guard(ws, path, rows, mapping):
    """Refuse a POP whose barangay codes all belong to another town than the workspace's: its numbers and voters
    would land on this town's barangays (feature c). Only when the POP has a code column and the workspace knows its
    town code (CM_CODE)."""
    from .inputs import town_code
    col = mapping.get("psgc")
    here = town_code((getattr(ws, "meta", None) or {}).get("CM_CODE"))
    if not col or not here:
        return
    towns = {}
    for r in rows:
        c = normalize_psgc(r.get(col, ""))
        if c:
            towns[c[:9]] = towns.get(c[:9], 0) + 1
    if towns and here not in towns:
        other = max(towns, key=towns.get)
        town = (ws.meta.get("CITY_MUN") or "this town").strip()
        raise PopRefused(f"{os.path.basename(path)} is the POP of another town: its barangay codes begin {other}, and "
                         f"this map is {town} ({here}). Nothing was changed. Choose the POP of {town}.")


# ---------------------------------------------------------------------------------------------------- the barangays
class MapBarangays:
    """The map's barangays, for the one matching rule (pop_check.match_barangays: the PSGC code first, a name only for
    a row with no usable code; a code and a name that point to two barangays belong to neither). match() works out
    every pair of a file at once, as the rule's name step needs (a name must be unique on both sides)."""

    def __init__(self, ws):
        self.by_code, self.info, self._map, self._names, self._hits = {}, {}, [], {}, {}
        has_code = "BRGY_CODE" in ws.barangays.fields().names()
        for b in ws.barangays.getFeatures():
            code, name = (_txt(b["BRGY_CODE"]) if has_code else ""), _txt(b["BRGY"])
            self.info[b.id()] = {"BRGY": name, "BRGY_CODE": code, "POP_ORDER": _txt(b["POP_ORDER"])}
            self._map.append((b.id(), code, name))
            if normalize_psgc(code):
                self.by_code.setdefault(normalize_psgc(code), b.id())
            if name_key(name):
                self._names.setdefault(name_key(name), set()).add(b.id())

    def match(self, pairs):
        """Work out these POP (code, name) pairs together (pop_check.match_barangays)."""
        todo = [(_txt(c), _txt(n)) for c, n in pairs]
        self._hits.update(match_barangays_rule(self._map, todo))

    def of(self, code, name):
        """(fid, basis) of the map barangay of this POP code and name. basis: 'code', 'name' (by name, tidied or
        chosen), '' (not on the map: fid None) or 'conflict' (the code and the name point to two map barangays: fid
        None, POP-L5). A pair not given to match() is worked out on its own."""
        pair = (_txt(code), _txt(name))
        if pair not in self._hits:
            self.match([pair])
        fid, how = self._hits[pair]
        return fid, ("name" if how in ("tidied", "manual") else how)

    def of_feature(self, f):
        """The map barangay a precinct of the map is in: its BRGY_CODE, else its BRGY (when one barangay has that
        name)."""
        names = f.fields().names()
        c = normalize_psgc(_txt(f["BRGY_CODE"])) if "BRGY_CODE" in names else None
        if c and c in self.by_code:
            return self.by_code[c]
        hit = self._names.get(name_key(_txt(f["BRGY"])), set())
        return next(iter(hit)) if len(hit) == 1 else None

    def name(self, fid):
        return self.info.get(fid, {}).get("BRGY", "")

    def pointed(self, code, name):
        """The map barangays a POP row's code or name points to, whether or not the matching rule fills them (a code
        and a name that disagree point to both): a barangay the POP has rows for (partial_barangays)."""
        out = set()
        c = normalize_psgc(_txt(code))
        if c and c in self.by_code:
            out.add(self.by_code[c])
        hit = self._names.get(name_key(_txt(name)), set())
        if len(hit) == 1:
            out |= hit
        return out


def match_barangays(ws, groups, brgy_code=None, index=None, pairs=()):
    """Find each POP group's barangay on the map by the add-on's one rule (pop_check.match_barangays, which Check POP
    file and Start a town use too): its PSGC code first (BRGY_CODE); a name only for a row with no usable code. Sets
    g["key"] (the map barangay's fid; "?NAME" when it is not on the map; None when the POP gives no barangay) and
    g["basis"] ('code', 'name', '' or 'conflict': the code and the name point to two map barangays). A conflict
    belongs to neither barangay, as a barangay that is not on the map ("?NAME"): its number is never filled onto a
    precinct, never offered for drawing, and stored under the POP's name with no code and no order, so no precinct
    drawn later takes its number and voters (POP-L5, 1.3.0-beta9 fix); the preview lists it under Needs your
    decision.
    brgy_code (Start a town): row -> the map code of the row's barangay, as its dry run matched it by the same rule,
    or None: then no name is tried. pairs: the file's other (code, name) pairs, matched together with the groups'.
    Returns the MapBarangays index used."""
    index = index or MapBarangays(ws)
    if brgy_code is None:
        index.match([(g.get("row_code", ""), g.get("brgy", "")) for g in groups.values()] + list(pairs))
    for g in groups.values():
        g["key"], g["basis"] = _row_key(index, g.get("row_code", ""), g.get("brgy", ""), brgy_code, g.get("first"))
    return index


def _row_key(index, code, name, brgy_code=None, row=None):
    if brgy_code is not None:
        c = brgy_code(row) if row is not None else None
        fid = index.by_code.get(normalize_psgc(_txt(c))) if c else None
        if fid is not None:
            return fid, "code"
        return ("?" + normalize_brgy(name) if (name or c) else None), ""
    if not _txt(code) and not _txt(name):
        return None, ""
    fid, basis = index.of(code, name)
    if fid is not None and basis != "conflict":
        return fid, basis
    return "?" + normalize_brgy(name), basis   # not on the map, or a conflict: no barangay of the map


# The words Needs your attention (dock.ATTENTION_TEXT, with bold) and the import's preview and report give a POP
# precinct to draw whose barangay is not one of the map's (review4 Low 6): the same words in both places.
UNPLACED_TEXT = {
    "off_map": "{prc}, {brgy}: its barangay is not on the map. Check the barangay's code in the POP (Check POP file... "
               "in 3 Voters).",
    "no_brgy": "{prc}: the POP gives no barangay for this precinct. Add it in the POP (Check POP file... in 3 Voters), "
               "then import it again.",
    "conflict": "{prc}, {brgy}: the barangay is on the map, but the POP's barangay code and name disagree, so no "
                "precinct takes this number. Correct the code or the name in the POP (Check POP file... in 3 Voters), "
                "then import it again.",
}


def unplaced_kind(name, code, names_on_map):
    """Which words (UNPLACED_TEXT) fit a POP precinct whose barangay is not matched to one of the map: "no_brgy" (the
    POP gives no barangay), "conflict" (kept with the POP's name and no code, and that name is exactly one barangay of
    the map: the POP's code and name disagree, POP-L5; a code not on the map is never matched by name) or "off_map".
    name, code: the stored POP row's BRGY (or its code when it has no name) and BRGY_CODE; names_on_map(name_key) ->
    how many barangays of the map have that name. The one rule of Needs your attention and the preview."""
    if not _txt(name):
        return "no_brgy"
    if not _txt(code) and names_on_map(name_key(_txt(name))) == 1:
        return "conflict"
    return "off_map"


# ---------------------------------------------------------------------------------------------------- plan, apply
FIELD_WORDS = {"TOT_RV": "voters", "SPIN_OFFS": "spin-offs", "CP_NO": "clustered numbers", "VC_NAME": "voting center",
               "MALE_REG": "male voters", "FEMALE_REG": "female voters"}


def _same(field, a, b):
    if field == "VC_NAME":
        return _norm_vc(_txt(a)) == _norm_vc(_txt(b))
    return _txt(a) == _txt(b)


def _row_set(rows):
    """POP table rows as compared: the values that are stored (store() skips empty ones), as text."""
    return sorted(json.dumps({k: str(r[k]) for k in pop_table.TEXT_FIELDS + pop_table.INT_FIELDS
                              if r.get(k) not in (None, "")}, sort_keys=True) for r in rows)


def table_digest(pop):
    """One short hash of a stored POP table (pop_table.Pop): the provenance rows are trusted while it matches."""
    return hashlib.sha1("\n".join(_row_set(pop.rows.values())).encode(), usedforsecurity=False).hexdigest()


TRUSTED_MAX = 50   # digests kept in pop_digest: the import's, then one per merge since (Undo goes back through them)


def trusted(meta, pop):
    """True while the POP stored in the workspace (a pop_table.Pop) is still the file's that the information table
    names (pop_file): its digest is the import's, or one a merge or Renumber precincts made from it since
    (follow_merge). Undo of a merge or a Renumber brings back a digest already listed; Undo of an import brings back
    the table and, with it, the record from before the import (put_back_record, review4 Low 7)."""
    return bool(meta.get("pop_file")) and table_digest(pop) in (meta.get("pop_digest") or "").split()


def names_file(meta, pop, path):
    """True when the information table (meta) already names this file for the POP stored in the workspace (a
    pop_table.Pop): the same name and contents, and the stored POP is still the file's (trusted)."""
    return (meta.get("pop_file") == os.path.basename(path) and meta.get("pop_sha256") == file_sha256(path)
            and trusted(meta, pop))


def follow_merge(gpkg, before, still_to_draw=None):
    """After a merge or Renumber precincts rewrote the stored POP (`before`: the pop_table.Pop it replaced): while
    that table was the file's, the new one is too, so step 3 still names the file. Provenance only. Returns True when
    still trusted. still_to_draw (Renumber precincts, review4 Low 7): the POP numbers still to draw now; the numbers
    kept as new against the earlier POP (pop_new) keep only those, since a number renumbered may now be another
    precinct's (a number stays new until it is drawn)."""
    from . import workspace as W
    meta = W.read_meta(gpkg)
    if not trusted(meta, before):
        return False
    digests = (meta.get("pop_digest") or "").split()
    new = table_digest(pop_table.load(gpkg))
    kv = {}
    if new not in digests:
        kv["pop_digest"] = " ".join((digests + [new])[-TRUSTED_MAX:])
    if still_to_draw is not None:
        was = meta.get("pop_new") or ""
        keep = " ".join(n for n in was.split() if n in still_to_draw)
        if keep != was:
            kv["pop_new"] = keep
    if kv:
        W.write_meta(gpkg, **kv)
    return True


# The information table's POP record (provenance only): which file the stored POP came from, and which POP numbers to
# draw are new against the earlier POP. quick._record_file writes it.
# pop_date (1.4.0, decision 3a): the POP's report date as the file states it (YYYY-MM-DD), "" when not stated
# pop_waiting (1.4.0, mixed POP): the barangays that wait for a corrected POP (waiting_record), "" when none
PROVENANCE = ("pop_file", "pop_sha256", "pop_loaded_at", "pop_digest", "pop_new", "pop_date", "pop_waiting")


def record_of(meta):
    """The POP record in an information table (workspace.read_meta): its PROVENANCE rows that are there."""
    return {k: meta[k] for k in PROVENANCE if k in meta}


def put_back_record(gpkg, saved):
    """Undo of an Import POP or of Renumber precincts (snapshots.undo): the information table's POP record as it was
    before (`saved`: record_of then), with the POP table it described. Step 3 then names the file that POP came from,
    and Needs your attention keeps the numbers new against the earlier POP as new (review4 Low 7). A row the record
    did not have then is emptied; no row is added for nothing."""
    from . import workspace as W
    rows = record_back(W.read_meta(gpkg), saved)
    if rows:
        W.write_meta(gpkg, **rows)


def record_back(now, saved):
    """The rows put_back_record writes over the information table `now`: {key: text}."""
    return {k: saved.get(k, "") for k in PROVENANCE if k in saved or now.get(k)}


def file_sha256(path):
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return ""


def _digest(ws, rows, mapping, set_order, old, final, index):
    """What a plan was made from: the town's precincts (numbers, data, shapes), the stored POP, the final precincts,
    the barangays' order, the file's rows and the columns chosen. Equal digests give equal plans."""
    from . import snapshots as S
    h = hashlib.sha1(usedforsecurity=False)
    for part in (S.signature(ws, S.TOWN), "\n".join(_row_set(old.rows.values())), sorted(final),
                 sorted((fid, i["BRGY"], i["BRGY_CODE"], i["POP_ORDER"]) for fid, i in index.info.items()),
                 rows, sorted((k, v) for k, v in mapping.items() if v), bool(set_order)):
        h.update(json.dumps(part, sort_keys=True, default=str).encode())
        h.update(b"\0")
    return h.hexdigest()


def ws_info(ws):
    """What the POP check needs to know of the open workspace: its town's code and name, and its barangays."""
    if ws is None:
        return None
    code = (ws.meta.get("CM_CODE") or "").strip()
    brgys = []
    for f in ws.barangays.getFeatures():
        brgys.append((str(f["BRGY_CODE"] or "").strip(), str(f["BRGY"] or "").strip()))
        if not code:
            code = str(f["CM_CODE"] or "").strip() if "CM_CODE" in f.fields().names() else ""
    return {"cm_code": code, "town": ws.citymun, "barangays": brgys}


def _read(path):
    """(headers, rows) of a POP file; PopRefused in plain words when it cannot be read (never Python's text)."""
    name = os.path.basename(path)
    try:
        return read_table(path)
    except (FileNotFoundError, PermissionError, IsADirectoryError) as exc:
        raise PopRefused(f"{name} cannot be opened. Check that it still exists and is not open in another program. "
                         "Nothing was changed.") from exc
    except Exception as exc:  # noqa: BLE001 - pop_check's own words, else one plain sentence
        why = str(exc) if type(exc) is ValueError else "it cannot be read"
        raise PopRefused(f"{name}: {why}. Open it in Excel and save it again as CSV. Nothing was changed.") from exc


def _file_check(ws, path, headers, rows, mapping, brgy_code):
    """Check POP file's FIX FIRST rules (pop_check.check_rows), here too: the window is not the only way to the map.
    A file with any is refused (PopRefused). Start a town (brgy_code) checks without the workspace's barangays: its
    dry run matched them already, by the same rule, the EO's own matches included."""
    if headers is None:
        headers = [h for h in dict.fromkeys(k for r in rows[:1] for k in r) if not str(h).startswith("_")]
    findings, _totals = check_rows(headers, rows, mapping, None if brgy_code is not None else ws_info(ws))
    fix = [f for f in findings if f.level == "fix"]
    if fix:
        n = len(fix)
        raise PopRefused(f"{os.path.basename(path)} cannot be used yet: {n} problem{'s' if n != 1 else ''} to fix "
                         f"first, for example: {fix[0].text} Press Check POP file... to see "
                         f"{'it' if n == 1 else 'them all'}. Nothing was changed.")


def plan_import(ws, path, mapping, set_order=True, rows=None, brgy_code=None, headers=None, mixed=None):
    """What importing this POP would do, worked out without writing anything (POP-G2): no edit, no snapshot, no Undo
    step. apply_plan(ws, plan) then writes it. Returns a dict: "records" (the POP table to store), "changes"
    ({precinct fid: {field: new value}}, only the values that differ), "b_changes" (the barangays' POP_ORDER),
    "report" (import_pop's report), "diff" (diff_plan: what the preview lists), "digest" (what the plan was made
    from: quick.import_pop compares it), "first" (no POP stored yet), "nothing" (nothing would change), "resign"
    (the final precincts it changes), "renumbered" (barangays that look renumbered, POP-D7), "partial" (barangays
    with drawn precincts that the POP has no rows for), "older" (this POP's date is before the date of the POP the map
    has: {"file", "map"}, both YYYY-MM-DD; None otherwise, also when either date is not stated), "pop_new" (the
    numbers to draw that are new against the earlier POP; none on a first import) and, with nothing to update, "named"
    (step 3 already names this file: names_file).

    The POP wins everywhere (the owner's decision of 8 December): a final (locked) precinct takes the POP's values too
    (POP-D5), and a drawn number the POP no longer has loses them (POP-D2); neither shape is touched. A number the POP
    puts in another barangay is not filled (POP-D3). Barangays are matched by the add-on's one rule (match_barangays).
    A file without a cluster column leaves the clustered numbers as they are.
    rows, brgy_code: as import_pop (headers: the file's columns, when rows are given). A file Check POP file would
    stop (FIX FIRST), or another town's POP, is refused (PopRefused) before anything is worked out.

    Mixed POP (1.4.0, EO mode; mixed=None: EO mode decides, eo_mode.is_full): a barangay the map cannot take from this
    POP, one it has no rows for ("partial") or one where it looks renumbered, is not asked about: it waits for a
    corrected POP (hold_back). It keeps its rows of the stored POP, each with its own POP_DATE, and its precincts keep
    their values; "waiting" lists it. Every stored row carries the POP_DATE of the file it came from."""
    from . import locks
    if rows is None:
        headers, rows = _read(path)
    for key in REQUIRED:
        if not mapping.get(key):
            raise PopRefused(f"Choose the column for: {FIELDS[key][0]}")
    _town_guard(ws, path, rows, mapping)
    _file_check(ws, path, headers, rows, mapping, brgy_code)
    bcol, scol = mapping.get("barangay") or "", mapping.get("psgc") or ""

    groups, skipped, apps, row_brgys = {}, [], [], []
    for r in rows:
        prc = normalize_precinct(r.get(mapping["precinct"], ""))
        if re.match(r"^\d{4}P\d+$", prc):  # APP precinct (Accessible Polling Place): no territory of its own
            apps.append(prc)
            continue
        m = re.match(r"^(\d{4})([A-Z])$", prc)
        if not m:
            if prc:
                skipped.append(prc)
            continue
        g = groups.setdefault(m.group(1), {"mother": None, "spins": [], "cps": [], "rv": 0, "male": 0,
                                          "female": 0, "vc": "", "brgy": "", "vcs": {}, "rvs": {}, "row_code": "",
                                          "first": None})
        if m.group(2) == "A":
            g["mother"] = prc
        else:
            g["spins"].append(prc)
        cp = r.get(mapping.get("cluster") or "", "")
        if cp and cp not in g["cps"]:
            g["cps"].append(cp)
        rv = _int(r.get(mapping.get("voters") or "", 0))
        g["rv"] += rv
        g["rvs"][prc] = g["rvs"].get(prc, 0) + rv
        g["male"] += _int(r.get(mapping.get("male") or "", 0))
        g["female"] += _int(r.get(mapping.get("female") or "", 0))
        vc = r.get(mapping.get("vc") or "", "")
        if vc and prc not in g["vcs"]:
            g["vcs"][prc] = vc   # each established precinct's own school: a big barangay can have two or more
        b, c = r.get(bcol, "") if bcol else "", r.get(scol, "") if scol else ""
        if g["first"] is None and (b or c):
            g.update(brgy=b, row_code=c, first=r)   # the group's barangay: its first row that names one (Start a
            # town's too: a blank first row no longer hides the barangay a later row names, 1.3.0-beta9 round 4)
        g["brgy"] = g["brgy"] or b
        if b or c or brgy_code:
            row_brgys.append((r, c, b))

    # Barangays: code first, then name (POP-L5: a row whose code and name point to two barangays is not filled, and
    # takes no place in the barangays' order: the order of the others stays as it is)
    index = match_barangays(ws, groups, brgy_code, pairs=[(c, b) for _r, c, b in row_brgys])
    order, named = [], set()          # named: the map barangays this POP has rows for (partial_barangays)
    for r, c, b in row_brgys:
        k, basis = _row_key(index, c, b, brgy_code, r)
        if k is not None and k != "?" and basis != "conflict" and k not in order:
            order.append(k)
        if isinstance(k, int):
            named.add(k)
    for c, b in {(c, b) for _r, c, b in row_brgys}:
        named |= index.pointed(c, b)

    # The territory's voting center is the mother precinct's (else the first established precinct's); a spin-off
    # that votes at another school keeps its own (VC_SPINS), for the door map, the report and 4 Check.
    spins_else = []
    for num, g in groups.items():
        g["vc"] = g["vcs"].get(g["mother"] or "") or next(iter(g["vcs"].values()), "")
        g["vc_spins"] = {p: {"vc": v, "rv": g["rvs"].get(p, 0)} for p, v in sorted(g["vcs"].items())
                         if p != (g["mother"] or f"{num}A") and _norm_vc(v) != _norm_vc(g["vc"])}
        spins_else += [f"{p} votes at {d['vc']} ({g['mother'] or num + 'A'} votes at {g['vc'] or '-'})"
                       for p, d in g["vc_spins"].items()]

    # Keep the POP in the workspace: new precincts then take their barangay's next POP number.
    old = pop_table.load(ws.gpkg)          # the table being replaced: its merge marks are kept where they hold
    file_date = _file_date(path)          # 1.4.0: each stored row's POP_DATE
    listed = len([k for k in order if k in index.info])   # the map's barangays this file puts in order
    order = full_order(order, index, old)
    place = {k: i + 1 for i, k in enumerate(order)}
    cluster = bool(mapping.get("cluster"))  # no cluster column: the clustered numbers are left as they are
    vals, records = {}, []                 # vals: number -> what the POP row and the precinct on it get
    for num, g in sorted(groups.items()):
        fid = g["key"] if isinstance(g.get("key"), int) else None
        b = index.info.get(fid)
        vals[num] = {"SPIN_OFFS": ", ".join(sorted(g["spins"])) or None,
                     "CP_NO": (", ".join(g["cps"]) or None) if cluster else
                     (old.rows.get(f"{num}A") or {}).get("CP_NO"),
                     "TOT_RV": g["rv"] if mapping.get("voters") else None,
                     "MALE_REG": g["male"] if mapping.get("male") else None,
                     "FEMALE_REG": g["female"] if mapping.get("female") else None}
        records.append({
            "PRC_NO": f"{num}A", "BRGY": b["BRGY"] if b else (g["brgy"] or None),
            "BRGY_CODE": (b["BRGY_CODE"] or None) if b else None,
            "POP_ORDER": place.get(g.get("key")),
            **vals[num], "VC_NAME": g["vc"] or None,
            "VC_SPINS": json.dumps(g["vc_spins"], sort_keys=True) if g["vc_spins"] else None,
            "POP_DATE": file_date or None})
    by_no = {r["PRC_NO"]: r for r in records}
    kept, dropped = merge_marks(ws, old, by_no)
    into = {}
    for no, surv in kept.items():
        into.setdefault(surv, []).append(no)
    for surv, merged in sorted(into.items()):
        if surv[:4] not in groups:         # a survivor the POP does not list keeps its own data on the map
            continue
        folded = _fold(groups, surv, merged, mapping)
        if folded is None:
            for no in merged:
                del kept[no]
                dropped.append(f"{no}: {surv} cannot take in that many established precincts (A-Z)")
            continue
        if not cluster:
            folded["CP_NO"] = vals[surv[:4]]["CP_NO"]   # kept as it is, as for every other number
        vals[surv[:4]] = folded
        by_no[surv].update(folded)
    for no, surv in kept.items():          # the same as a merge: no voters, counted in the survivor
        by_no[no].update({k: None for k in MERGE_CLEARED}, MERGED_INTO=surv)

    # The precincts: read only here. The POP wins everywhere (the owner's decision of 8 December, question 8):
    # - a final (locked) precinct takes the POP's values too; its shape and its final mark stay ("final_items");
    # - a drawn number the POP no longer has loses its POP values (voters, spin-offs, clusters, voting center); its
    #   territory stays: the update never deletes, moves or renumbers a shape ("gone", POP-D2). A file with no cluster
    #   column leaves every clustered number alone, a dropped precinct's too;
    # - a number the POP puts in another barangay, or in a barangay that is not on the map, is not filled (POP-D3);
    #   nor is a number whose code and name point to two barangays (POP-L5).
    final = locks.numbers(ws)
    has = set(ws.precincts.fields().names())
    changes, matched, brgy_mismatch, off_map, vc_changed, conflicts = {}, set(), [], [], [], []
    outcomes = []   # (map barangay fid, number, "cleared" | "kept") of the drawn precincts the POP does not fill
    items, final_items, gone, drawn, unchanged = [], [], [], {}, 0
    for f in ws.precincts.getFeatures():
        prc = normalize_precinct(str(f["PRC_NO"] or ""))
        m = re.match(r"^(\d{4})A$", prc)
        if not m:
            continue
        num, here = m.group(1), index.of_feature(f)
        drawn.setdefault(num, []).append(here)
        if num not in groups:
            diff = {k: None for k in pop_table.FILL_FIELDS if k in has and _txt(f[k]) and (cluster or k != "CP_NO")}
            gone.append({"pfid": f.id(), "prc": prc, "brgy": _txt(f["BRGY"]), "fid": here,
                         "voters": _txt(f["TOT_RV"]), "final": prc in final,
                         "fields": {k: (_txt(f[k]), "") for k in diff}})
            outcomes.append((here, prc, "cleared"))
            if diff:
                changes[f.id()] = diff
            continue
        g, v = groups[num], vals[num]
        if g.get("basis") == "conflict":   # POP-L5: which barangay is meant is not known: listed below
            outcomes.append((here, prc, "conflict"))
            continue
        if g.get("key") is not None and g["key"] != here:
            # each with its own reason in the partial-POP question (review5 Low 7)
            outcomes.append((here, prc, "kept" if isinstance(g["key"], int) else "off_map"))
            # Another barangay's number: its voters and voting center are not this precinct's. Copying them counted
            # Ibulo's 303 voters twice (a Baggao EO had typed Ibulo's 0107A on a new Hacienda Intal precinct).
            if isinstance(g["key"], int):
                brgy_mismatch.append(f"{prc}: POP says {g['brgy']}, map says {f['BRGY']}: not filled")
            else:   # a barangay that is not on the map (a code that is not on the map is never matched by name)
                code = normalize_psgc(_txt(g.get("row_code")))
                off_map.append(f"{prc}: the POP's barangay ({g['brgy'] or '-'}{f', {code}' if code else ''}) is "
                               f"not on the map, and the map has it in {f['BRGY']}: not filled")
            continue
        matched.add(num)
        row = {"SPIN_OFFS": v["SPIN_OFFS"]}
        if cluster:
            row["CP_NO"] = v["CP_NO"]
        for k, col in (("TOT_RV", "voters"), ("MALE_REG", "male"), ("FEMALE_REG", "female")):
            if mapping.get(col):
                row[k] = v[k]
        if g["vc"]:                                    # the POP is the official record: it wins
            row["VC_NAME"] = g["vc"]
        diff = {k: new for k, new in row.items() if not _same(k, f[k], new)}
        if not diff:
            unchanged += 1
            continue
        item = {"fid": f.id(), "prc": prc, "brgy": _txt(f["BRGY"]), "key": precinct_key(f),
                "fields": {k: (_txt(f[k]), _txt(new)) for k, new in diff.items()}}
        changes[f.id()] = diff
        (final_items if prc in final else items).append(item)
        if "VC_NAME" in diff and _txt(f["VC_NAME"]):
            vc_changed.append(f"{prc}: {_txt(f['VC_NAME'])} -> {g['vc']}")

    for num, g in sorted(groups.items()):   # every conflict, drawn or not, needs the EO's decision (POP-L5)
        if g.get("basis") == "conflict":
            code_b = index.name(index.by_code.get(normalize_psgc(_txt(g.get("row_code")))))
            conflicts.append(f"{num}A: the POP's barangay code ({code_b or g.get('row_code')}) and name ({g['brgy']}) "
                             "point to two barangays on the map: "
                             + ("not filled" if num in drawn else "no new precinct takes this number")
                             + ". Correct the POP, then import it again.")

    partial = partial_barangays(index, drawn, named)
    partial_effects = {}   # what the update does to the precincts drawn there (review4 Low 4)
    for here, prc, what in outcomes:
        if isinstance(here, int) and index.name(here) in partial:
            partial_effects.setdefault(index.name(here), {"cleared": [], "kept": []}).setdefault(what, []).append(prc)

    b_changes, order_set = {}, 0
    if set_order and listed:
        order_set = listed
        for fid, info in index.info.items():
            if fid in place and info["POP_ORDER"] != str(place[fid]):
                b_changes[fid] = {"POP_ORDER": place[fid]}

    missing = sorted((g["mother"] or f"{num}A") + (f" ({g['brgy']})" if g["brgy"] else "")
                     for num, g in groups.items() if num not in matched and f"{num}A" not in kept)
    to_draw = [(f"{num}A", g) for num, g in sorted(groups.items())   # a conflict is never offered for drawing
               if num not in drawn and f"{num}A" not in kept and g.get("basis") != "conflict"]
    pop_in = {}                                        # map barangay -> the POP's mother numbers there (merges out)
    for num, g in groups.items():
        if isinstance(g.get("key"), int) and f"{num}A" not in kept:
            pop_in.setdefault(g["key"], set()).add(num)
    from . import eo_mode
    from . import workspace as W
    meta = W.read_meta(ws.gpkg) if old else {}
    waiting = []
    if (not eo_mode.is_full() if mixed is None else mixed) and old:
        why = {fid: "partial" for fid in partial_fids(index, drawn, named)}
        why.update({fid: "renumbered" for fid in renumbered_fids(index, drawn, pop_in, len(brgy_mismatch))})
        if why:
            held = hold_back(ws, index, groups, records, old, why, meta.get("pop_date") or "", place, waiting_of(meta))
            records, waiting = held["records"], held["waiting"]
            out = held["precincts"]          # precinct fids in the waiting barangays: the update leaves them alone
            changes = {fid: d for fid, d in changes.items() if fid not in out}
            items = [x for x in items if x["fid"] not in out]
            final_items = [x for x in final_items if x["fid"] not in out]
            gone = [x for x in gone if x["pfid"] not in out]
            to_draw = [(no, g) for no, g in to_draw if g.get("key") not in held["fids"]]
            missing = sorted((g["mother"] or f"{num}A") + (f" ({g['brgy']})" if g["brgy"] else "")
                             for num, g in groups.items() if num not in matched and f"{num}A" not in kept
                             and g.get("key") not in held["fids"])
            partial, partial_effects = [], {}
            off_map += held["dropped"]
    history = plan_history(headers, rows, mapping, groups, drawn, waiting)
    plan = {
        "path": path, "mapping": dict(mapping), "set_order": set_order, "records": records, "changes": changes,
        "b_changes": b_changes, "first": not old, "unchanged": unchanged, "items": items, "final_items": final_items,
        "gone": gone, "cluster_kept": not cluster,
        # a number whose barangay is not one of the map's is not offered for drawing: "kind" says which words fit it
        "to_draw": [{"prc": no, "brgy": (index.name(g["key"]) if isinstance(g.get("key"), int) else g["brgy"]),
                     "fid": g["key"] if isinstance(g.get("key"), int) else None,
                     "kind": None if isinstance(g.get("key"), int) else
                     unplaced_kind(g["brgy"], "", lambda k: len(index._names.get(k, ())))} for no, g in to_draw],
        "brgy_mismatch": brgy_mismatch, "off_map": off_map, "conflicts": conflicts,
        "basis": {"code": sum(1 for g in groups.values() if g.get("basis") == "code"),
                  "name": sum(1 for g in groups.values() if g.get("basis") == "name")},
        "barangays_matched": len({g["key"] for g in groups.values() if isinstance(g.get("key"), int)}),
        # final precincts whose lock follows the update (locks.resign): those changed by it
        "resign": sorted({x["prc"] for x in final_items} | {x["prc"] for x in gone if x["final"] and x["fields"]}),
        "renumbered": [] if waiting else renumbered_barangays(index, drawn, pop_in, len(brgy_mismatch)),
        "partial": partial, "partial_effects": partial_effects, "waiting": waiting, "history": history,
        "older": older_dates(file_date, meta, old),
        "digest": _digest(ws, rows, mapping, set_order, old, final, index),
    }
    # The POP precincts not drawn yet that are new against the earlier POP (an amendment's), with those an earlier
    # update found new and that are still not drawn: Needs your attention gives them the hint to draw them by changing
    # the neighbouring territories or by splitting one mother precinct. The others, a first import's all, are still
    # to draw (beta9 round 4). quick.import_pop records them (pop_new) while the stored POP is the file's.
    was_new = set((meta.get("pop_new") or "").split()) if old and trusted(meta, old) else set()
    plan["pop_new"] = sorted(x["prc"] for x in plan["to_draw"]
                             if old and (x["prc"] not in old.rows or x["prc"] in was_new))
    # a barangay that starts to wait for a corrected POP (its pages print DRAFT), or no longer waits, is a change too
    plan["nothing"] = not changes and not b_changes and _row_set(records) == _row_set(old.rows.values()) \
        and {w["key"] for w in waiting} == set(waiting_of(meta))
    if plan["nothing"]:   # the stored POP is this file's: does step 3 name it already? (else the window offers to)
        plan["named"] = bool(old) and names_file(meta, old, path)
    plan["diff"] = diff_plan(ws, plan, old)
    d = plan["diff"]
    plan["report"] = {
        "rows": len(rows), "mother_precincts_in_pop": len(groups), "pop_stored": len(records),
        "updated_polygons": len(changes),
        "pop_precincts_without_territory": missing, "barangay_mismatch": brgy_mismatch,
        "barangay_not_on_map": off_map,
        "skipped_values": sorted(set(skipped))[:20], "barangay_order_set": order_set,
        "app_precincts": sorted(set(apps)), "merges_kept": len(kept),
        "merges_kept_list": [f"{no} into {surv}" for no, surv in sorted(kept.items())],
        "merges_dropped": sorted(dropped), "vc_changed": sorted(vc_changed), "vc_spins": sorted(spins_else),
        # 1.3.0-beta9: what the update did beyond the ordinary, and what it left for the EO
        "first_import": plan["first"], "nothing": plan["nothing"], "conflicts": conflicts,
        "hand_typed": [f"{h['prc']} ({h['brgy']}): {FIELD_WORDS[h['field']]} {h['old'] or '(blank)'} typed by hand, "
                       f"now {h['new'] or '(blank)'}" for h in d["hand"]],
        "final_changed": [f"{x['prc']} ({x['brgy']}): final (locked); "
                          + "; ".join(f"{FIELD_WORDS[k]} {o or '(blank)'} -> {n or '(blank)'}"
                                      for k, (o, n) in x["fields"].items())
                          + ". Its shape and its final mark stay." for x in final_items],
        "gone": [f"{x['prc']} ({x['brgy']}): no longer in this POP. "
                 + ("Its voters and other POP values are cleared" if x["fields"] else "It has no POP values")
                 + "; its territory stays. Merge it into a neighbour, or delete it." for x in gone],
        "cluster_kept": plan["cluster_kept"],
        "to_draw": {b: nos for b, nos in d["new"].items()}, "pop_new": d["pop_new"],
        "unplaced": [UNPLACED_TEXT[u["kind"]].format(prc=u["prc"], brgy=u["brgy"]) for u in d["unplaced"]],
        "renumbered": d["renumbered"], "partial": d["partial"], "partial_effects": d["partial_effects"],
        "older": d["older"], "matched_by_code": plan["basis"]["code"], "matched_by_name": plan["basis"]["name"],
        "waiting": [waiting_text(w) for w in waiting],
        "history": [history_text(h) for h in history],
    }
    return plan


def full_order(order, index, old):
    """The barangays in the POP's order, with no two in one place: the file's own order (`order`: its barangays, as map
    fids or as keys of barangays that are not on the map), and each other barangay of the map that already has a place
    (one the file leaves out: it waits for a corrected POP, or keeps its precincts as drawn) put back after the barangay
    it follows now. So a file with the rest of the town in the same order changes nobody's place. The place now: the
    map's POP_ORDER, else the stored POP's (`old`)."""
    stored = {}                       # {barangay key, or "?NAME" (_row_key) of one not on the map: its place}
    for r in old.rows.values():
        if r.get("POP_ORDER"):
            k = pop_table._key(r.get("BRGY_CODE"), r.get("BRGY"))
            stored.setdefault(k if r.get("BRGY_CODE") else "?" + normalize_brgy(r.get("BRGY")), int(r["POP_ORDER"]))
            stored.setdefault(k, int(r["POP_ORDER"]))
    now = {k: stored[k] for k in order if not isinstance(k, int) and k in stored}
    for fid, info in index.info.items():
        n = info["POP_ORDER"] if info["POP_ORDER"].isdigit() else \
            stored.get(pop_table._key(info["BRGY_CODE"], info["BRGY"]))
        if n:
            now[fid] = int(n)
    out = list(order)
    for fid in sorted((k for k in now if k not in order), key=lambda k: (now[k], index.name(k).casefold(), k)):
        before = [k for k in out if k in now and now[k] <= now[fid]]
        out.insert(out.index(max(before, key=lambda k: (now[k], out.index(k)))) + 1 if before else 0, fid)
    return out


def partial_fids(index, drawn, named):
    """partial_barangays' barangays, as map fids."""
    here = {fid for fids in drawn.values() for fid in fids if isinstance(fid, int)}
    return sorted(here - named)


def partial_barangays(index, drawn, named):
    """The barangays of the map that have drawn precincts and for which this POP has no row at all (`named`: those
    its rows point to, by code or by name). Such a POP may be only part of the town's: updating from it clears the
    POP values of every precinct drawn there, so the update asks first (the owner's decision of 8 December,
    afternoon, beta9 round 4). drawn: {number: [map barangay fid of each precinct drawn with it]}. Names, sorted.
    What it does to each precinct drawn there is plan_import's "partial_effects" (partial_effects words it)."""
    return sorted((index.name(fid) for fid in partial_fids(index, drawn, named)), key=lambda n: (n.casefold(), n))


def few_names(names, few=5):
    """'A, B and C'; past `few` names, the first few then 'and N more'."""
    names = list(names)
    if len(names) > few:
        return f"{', '.join(names[:few])} and {len(names) - few} more"
    return f"{', '.join(names[:-1])} and {names[-1]}" if len(names) > 1 else "".join(names)


def partial_words(names):
    """The partial POP question's first sentence: 'This POP has no rows for 3 barangays on the map (A, B and C).'"""
    n = len(names)
    return f"This POP has no rows for {n} barangay{'s' if n != 1 else ''} on the map ({few_names(names)})."


def partial_effects(effects):
    """What an update from a POP that leaves barangays out does to the precincts drawn there, in plain sentences
    (review4 Low 4). effects: plan_import's "partial_effects", {barangay: {"cleared": [numbers this POP does not
    have: their POP values are cleared], "kept": [numbers it puts in another barangay of the map], and, when there
    are any, "off_map": [numbers it puts in a barangay that is not on the map], "conflict": [numbers whose barangay
    code and name in it point to two barangays]}}; the last three are not filled and keep their values, each said
    with its own reason (review5 Low 7). Only the sentences that apply; [] when none does."""
    out = []
    for what in ("cleared", *KEPT_WHY):
        nos = sorted(n for e in effects.values() for n in e.get(what, ()))
        if not nos:
            continue
        one = len(nos) == 1
        if what == "cleared":
            out.append(f"{few_names(nos)} {'loses its' if one else 'lose their'} voters and other POP values, as "
                       f"this POP does not have {'its number' if one else 'their numbers'}; "
                       f"{'its territory stays' if one else 'their territories stay'}, and "
                       f"{'it is' if one else 'they are'} listed under Needs your attention. Undo brings them back.")
        else:
            out.append(f"{few_names(nos)} {'is' if one else 'are'} not filled and {'keeps its' if one else 'keep their'}"
                       f" values, as {KEPT_WHY[what].format(its='its' if one else 'their')}; "
                       f"{'it is' if one else 'they are'} listed under Needs your decision.")
    return out


# Why a precinct drawn in a barangay the POP leaves out is not filled (partial_effects): the three cases
KEPT_WHY = {"kept": "this POP puts {its} number in another barangay",
            "off_map": "this POP puts {its} number in a barangay that is not on the map",
            "conflict": "this POP's barangay code and name for {its} number point to two barangays on the map"}


def renumbered_stop(names):
    """The refusal when a POP looks renumbered and the EO has not confirmed the update (question 9, 8 December)."""
    return (f"This POP looks renumbered in {', '.join(names)}. Nothing was changed. Check the POP first. To update the "
            "map from it all the same, press Import POP again and answer Update the map.")


def partial_stop(names):
    """The refusal when a POP has no rows for barangays with drawn precincts and the EO has not confirmed the update
    (the owner's decision of 8 December, afternoon)."""
    return (f"{partial_words(names)} It may be only part of the town's POP. Nothing was changed. To update the map "
            "from it all the same, press Import POP again and answer Update the map.")


def older_dates(file_date, meta, old):
    """{"file", "map"} (YYYY-MM-DD) when the POP file's date is before the date of the POP the map has: the one the
    information table records, else the latest of the stored rows. None otherwise: the same day, a later one, a first
    import, or a date that is not stated (nothing to compare)."""
    now = (meta.get("pop_date") or max((r.get("POP_DATE") or "" for r in old.rows.values()), default="")) if old else ""
    return {"file": file_date, "map": now} if file_date and now and file_date < now else None


def older_words(older):
    """The older POP question's first sentence, with both dates."""
    from . import pop_check
    return (f"This POP is older than the one the map has: it is dated {pop_check.date_words(older['file'])}, and the "
            f"map has the POP of {pop_check.date_words(older['map'])}.")


def older_stop(older):
    """The refusal when a POP is older than the one the map has and the EO has not confirmed the update."""
    return (f"{older_words(older)} Nothing was changed. To use the older POP all the same, press Import POP again and "
            "answer Use the older POP.")


RENUMBERED_MIN = 2   # POP-D7 (8 December): see renumbered_barangays


def renumbered_barangays(index, drawn, pop_in, moved):
    """renumbered_fids, as the barangays' names (sorted)."""
    return sorted(index.name(fid) for fid in renumbered_fids(index, drawn, pop_in, moved))


def renumbered_fids(index, drawn, pop_in, moved):
    """The barangays where the POP looks renumbered (POP-D7; the EO must confirm such an update, question 9).
    A barangay looks renumbered when at least RENUMBERED_MIN (2) of its drawn mother numbers are no longer its numbers
    in the POP, at least 2 of the POP's numbers for it are not drawn in it, and the lost ones are at least half of
    its drawn numbers. Why 2 and a half: in the 29 Cagayan POPs a barangay has 3 mother precincts at the median (820
    barangays: 106 have 1, 234 have 2, 178 have 3, 114 have 4, 188 have 5 to 23), so an ordinary barangay renumbered
    loses 2 or more; one number dropped and one added is an ordinary amendment, and must not stop the update; the half
    keeps a big barangay's few new precincts (2 of 15) ordinary. The old rule (10 and 10) fitted 24 barangays of 820.
    A POP renumbered from one barangay onwards (a precinct put in, every later number one up) moves one number into
    the barangay before each: so 2 or more numbers that the POP puts in another barangay (`moved`) count too, and
    every barangay with such a number is named.
    drawn: {number: [map barangay fid of each precinct drawn with it]}; pop_in: {fid: the POP's numbers there}."""
    out = set()
    here = {}
    for num, fids in drawn.items():
        for fid in fids:
            if isinstance(fid, int):
                here.setdefault(fid, set()).add(num)
    for fid in set(here) | set(pop_in):
        d, p = here.get(fid, set()), pop_in.get(fid, set())
        lost, gained = d - p, p - d
        if len(lost) >= RENUMBERED_MIN and len(gained) >= RENUMBERED_MIN and 2 * len(lost) >= len(d):
            out.add(fid)
    if moved >= RENUMBERED_MIN:
        for fid, nums in here.items():
            if any(fid2 != fid for n in nums for fid2 in pop_in if n in pop_in[fid2]):
                out.add(fid)
    return sorted(out)


# Mixed POP (1.4.0): why a barangay waits for a corrected POP, in the EO's words
WAITING_WHY = {"partial": "this POP has no rows for it",
               "renumbered": "this POP looks renumbered there",
               "taken": "this POP gives its numbers to a barangay that waits"}


def _file_date(path):
    """The POP file's report date (pop_check.pop_date), "" when it states none or cannot be read again."""
    try:
        from . import pop_check
        return pop_check.pop_date(path)["date"] or "" if path and os.path.exists(path) else ""
    except Exception:  # noqa: BLE001 - no date is not an error
        return ""


def hold_back(ws, index, groups, records, old, why, old_date, place, was=None):
    """Mixed POP: the barangays of `why` ({map fid: "partial" | "renumbered"}) wait for a corrected POP. Each keeps its rows
    of the stored POP (`old`, a pop_table.Pop), with their own POP_DATE (else `old_date`, the date the information table
    records; for a barangay that waits already, `was`: waiting_of, the date it waits with, which may be "not stated":
    never the later POP's), and the new POP's rows for it are left out; only its place in the barangays' order is the
    new one (`place`: {fid: POP_ORDER}, full_order), so that no two barangays have the same. A number the new POP gives
    another barangay of the map while a waiting one keeps it makes that barangay wait too ("taken"), until no number is
    held twice; such a number in a barangay that is not on the map is left out of the new rows ("dropped"). Returns
    {"records", "waiting": [{"brgy", "key", "fid", "why", "pop_date", "numbers"}], "fids", "precincts" (the precinct
    fids drawn there), "dropped"}."""
    def key_of(fid):
        info = index.info.get(fid, {})
        return pop_table._key(info.get("BRGY_CODE") or None, info.get("BRGY"))

    rec_fid = {f"{num}A": g.get("key") for num, g in groups.items()}
    why = dict(why)
    while True:
        keys = {key_of(fid): fid for fid in why}
        kept_old = [r for r in old.rows.values() if pop_table._key(r.get("BRGY_CODE"), r.get("BRGY")) in keys]
        held = {r["PRC_NO"] for r in kept_old}
        new = [r for r in records if rec_fid.get(r["PRC_NO"]) not in why]
        more = {rec_fid[r["PRC_NO"]] for r in new if r["PRC_NO"] in held and isinstance(rec_fid.get(r["PRC_NO"]), int)}
        if not more:
            break
        why.update({fid: "taken" for fid in more})
    clash = [r for r in new if r["PRC_NO"] in held]
    dropped = [f"{r['PRC_NO']}: this POP puts it in {r.get('BRGY') or '-'}, which is not on the map, while a barangay "
               "that waits for a corrected POP keeps it: not stored" for r in clash]
    new = [r for r in new if r["PRC_NO"] not in held]
    dated = {k: (was or {})[k].get("pop_date") or "" if k in (was or {}) else old_date for k in keys}
    kept = [dict(r, POP_DATE=r.get("POP_DATE") or dated[pop_table._key(r.get("BRGY_CODE"), r.get("BRGY"))] or None,
                 POP_ORDER=place.get(
        keys[pop_table._key(r.get("BRGY_CODE"), r.get("BRGY"))], r.get("POP_ORDER"))) for r in kept_old]
    precincts = {f.id() for f in ws.precincts.getFeatures() if index.of_feature(f) in why}
    waiting = []
    for fid, w in sorted(why.items(), key=lambda kv: (index.name(kv[0]).casefold(), kv[0])):
        mine = [r for r in kept if pop_table._key(r.get("BRGY_CODE"), r.get("BRGY")) == key_of(fid)]
        dates = [r["POP_DATE"] for r in mine if r.get("POP_DATE")]
        waiting.append({"brgy": index.name(fid), "key": key_of(fid), "fid": fid, "why": w,
                        "pop_date": max(set(dates), key=dates.count) if dates else (dated[key_of(fid)] or ""),
                        "numbers": sorted(r["PRC_NO"] for r in mine)})
    return {"records": new + kept, "waiting": waiting, "fids": set(why), "precincts": precincts, "dropped": dropped}


def waiting_text(w):
    """One waiting barangay in the EO's words (the import's report and preview)."""
    from . import pop_check
    date = pop_check.date_words(w.get("pop_date") or "")
    keeps = f"the POP of {date}" if date else "its earlier POP (date not stated)"
    return (f"{w['brgy']} waits for a corrected POP: {WAITING_WHY.get(w['why'], w['why'])}. It keeps {keeps} until "
            "then; its pages print DRAFT, and the final atlas waits for it.")


# POP history (1.4.0, 12.2: EBAD may add these columns): read by the column's name, whatever its case or spacing
HISTORY_COLUMNS = {"RENUMBERED_FROM": "renumbered", "SPLIT_FROM": "split", "MERGED_INTO": "merged"}


def _history_columns(headers):
    """{kind: column} of the history columns the file has (RENUMBERED_FROM, SPLIT_FROM, MERGED_INTO, any case)."""
    out = {}
    for h in headers or ():
        k = re.sub(r"[^A-Z0-9]+", "_", str(h).upper()).strip("_")
        if k in HISTORY_COLUMNS:
            out.setdefault(HISTORY_COLUMNS[k], h)
    return out


def plan_history(headers, rows, mapping, groups, drawn, waiting=()):
    """What the POP's own history says to do with the territories (1.4.0), when the file has history columns:
    - a new mother precinct RENUMBERED_FROM a drawn number the POP dropped takes that territory whole (from_one);
    - a spin-off (NNNNB...) RENUMBERED_FROM a drawn number the POP dropped: that precinct was merged into NNNNA, which
      takes its land (land_to_one);
    - a new mother precinct SPLIT_FROM a drawn precinct of the POP is cut out of it, sized by voters (from_one);
    - a row MERGED_INTO a drawn precinct, whose own mother number is drawn and dropped by the POP: that land goes to
      the precinct named (land_to_one).
    Without history columns, the EO chooses (Needs your attention: from one precinct, or from several). A barangay that
    waits for a corrected POP gets nothing. Returns [{"do": "from_one" | "land_to_one", "new"/"gone", "from"/"to",
    "why"}], each number once."""
    cols = _history_columns(headers)
    if not cols:
        return []
    held = {n for w in waiting for n in w.get("numbers", ())}
    drawn_nos = {f"{n}A" for n in drawn}
    in_pop = {f"{n}A" for n in groups}
    out, used = [], set()

    def num(v):
        v = normalize_precinct(_txt(v))
        return v if re.match(r"^\d{4}[A-Z]$", v) else ""

    for r in rows:
        no = num(r.get(mapping.get("precinct") or "", ""))
        if not no:
            continue
        mother = f"{no[:4]}A"
        for kind, col in cols.items():
            v = num(r.get(col, ""))
            if not v or v in held or no in held:
                continue
            vm = f"{v[:4]}A"
            if kind == "renumbered" and vm in drawn_nos and vm not in in_pop:
                if no == mother and mother not in drawn_nos:
                    out.append({"do": "from_one", "new": mother, "from": vm, "why": f"{mother} was {vm}"})
                elif no != mother and mother in drawn_nos:
                    out.append({"do": "land_to_one", "gone": vm, "to": mother, "why": f"{vm} became {no}"})
            elif kind == "split" and no == mother and mother not in drawn_nos and vm in drawn_nos and vm in in_pop:
                out.append({"do": "from_one", "new": mother, "from": vm, "why": f"{mother} was split from {vm}"})
            elif kind == "merged" and mother in drawn_nos and mother not in in_pop and vm in drawn_nos:
                out.append({"do": "land_to_one", "gone": mother, "to": vm, "why": f"{mother} was merged into {vm}"})
    keep = []
    for h in out:                        # each number once: the first the file gives
        nos = {h.get("new"), h.get("gone")} - {None}
        if nos & used:
            continue
        used |= nos
        keep.append(h)
    return keep


def history_text(h):
    """One history step in the EO's words (the preview and the report)."""
    if h["do"] == "from_one":
        return f"{h['new']} gets its territory from {h['from']} ({h['why']}, the POP says)."
    return f"{h['gone']} gives its land to {h['to']} ({h['why']}, the POP says)."


def apply_history(ws, plan):
    """Do the POP's history steps (plan_history) after the update, each as the add-on's own edit (finetune.from_one,
    land_to_one). A step that cannot be done is left to the EO, with why. Returns {"done": [text], "left": [text]}."""
    from . import finetune, locks
    done, left = [], []
    for h in plan.get("history") or ():
        try:
            if h["do"] == "from_one":
                finetune.from_one(ws, h["new"], h["from"])
            else:
                finetune.land_to_one(ws, h["gone"], h["to"])
            done.append(history_text(h))
        except (ValueError, locks.Locked) as exc:
            left.append(f"{history_text(h)[:-1]}: not done, {exc}")
    return {"done": done, "left": left}


def waiting_of(meta):
    """The barangays that wait for a corrected POP, as the information table records them (pop_waiting, written with
    the POP record by quick._record_file): {barangay key: {"brgy", "why", "pop_date"}}; {} when none."""
    try:
        data = json.loads(meta.get("pop_waiting") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def waiting_record(waiting):
    """plan_import's "waiting" as the information table keeps it (pop_waiting): "" when none."""
    if not waiting:
        return ""
    return json.dumps({w["key"]: {"brgy": w["brgy"], "why": w["why"], "pop_date": w["pop_date"]} for w in waiting},
                      sort_keys=True)


def precinct_key(f):
    """A precinct's barangay key, as the POP table keys its rows (pop_table._key)."""
    names = f.fields().names()
    return pop_table._key(f["BRGY_CODE"] if "BRGY_CODE" in names else None, f["BRGY"])


def diff_plan(ws, plan, old_pop):
    """What the preview lists ("What will change on the map"), from a plan and the POP stored before it:
    "voters", "spins", "clusters", "vc", "sex": [{prc, brgy, old, new}] (old to new); "hand": the values typed by
    hand that the POP replaces, [{prc, brgy, field, old, new}]: a value that is neither the stored POP's nor the new
    one, on a precinct the last import filled (its stored row is of the same barangay; never on a first import);
    "final": the final (locked) precincts that take the POP's values, [{prc, brgy, fields}]; "gone": the drawn
    numbers the POP no longer has, whose POP values are cleared, [{prc, brgy, voters, fields}]; "new": {barangay:
    [numbers to draw]}; "unplaced": the numbers not drawn whose barangay is not one of the map's, [{prc, brgy, kind}]
    (kind: unplaced_kind, as Needs your attention words them); "moved", "off_map", "conflicts": not filled, the EO
    decides; "renumbered": barangays that look renumbered (POP-D7); "older": plan_import's; "cluster_kept": the file
    has no cluster column; "changed" (precincts that change), "same" (drawn POP precincts that stay as they are),
    "first" and "nothing"."""
    out = {k: [] for k in ("voters", "spins", "clusters", "vc", "sex", "hand")}
    group = {"TOT_RV": "voters", "SPIN_OFFS": "spins", "CP_NO": "clusters", "VC_NAME": "vc", "MALE_REG": "sex",
             "FEMALE_REG": "sex"}
    first = not old_pop
    for it in plan["items"]:
        was = old_pop.rows.get(it["prc"]) or {}
        filled = bool(was) and pop_table._key(was.get("BRGY_CODE"), was.get("BRGY")) == it.get("key")
        for k, (cur, new) in it["fields"].items():
            row = {"prc": it["prc"], "brgy": it["brgy"], "field": k, "old": cur, "new": new}
            if not first and filled and cur and not _same(k, cur, was.get(k)):
                out["hand"].append(row)            # neither the stored POP's value nor the new one: typed by hand
            else:
                out[group[k]].append(row)
    new, unplaced = {}, []
    for x in plan["to_draw"]:
        if x.get("kind"):   # its barangay is not one of the map's: nothing to draw yet (review4 Low 6)
            unplaced.append({"prc": x["prc"], "brgy": x["brgy"] or "", "kind": x["kind"]})
            continue
        new.setdefault(x["brgy"] or "(no barangay)", []).append(x["prc"])
    out["new"], out["unplaced"] = new, unplaced
    out["gone"] = [{"prc": x["prc"], "brgy": x["brgy"], "voters": x["voters"], "fields": x["fields"]}
                   for x in plan["gone"]]
    out["final"] = [{"prc": x["prc"], "brgy": x["brgy"], "fields": x["fields"]} for x in plan["final_items"]]
    out["moved"] = list(plan["brgy_mismatch"])
    out["off_map"] = list(plan.get("off_map", []))
    out["conflicts"] = list(plan["conflicts"])
    out["renumbered"] = list(plan.get("renumbered", []))
    out["partial"] = list(plan.get("partial", []))
    out["older"] = dict(plan["older"]) if plan.get("older") else None
    out["partial_effects"] = {b: {k: list(v) for k, v in e.items()} for b, e in plan.get("partial_effects", {}).items()}
    out["pop_new"] = list(plan.get("pop_new", []))
    out["waiting"] = [dict(w) for w in plan.get("waiting", [])]
    out["history"] = [dict(h) for h in plan.get("history", [])]
    out["cluster_kept"] = plan.get("cluster_kept", False)
    out["changed"] = len(plan["changes"])
    out["same"] = plan.get("unchanged", 0)
    out["first"], out["nothing"] = first, plan.get("nothing", False)
    return out


def apply_plan(ws, plan):
    """Write a plan (plan_import): the POP table, then the changed values of the precincts (final ones included) and
    the barangays' order. Never a shape or a number (POP-G1). Returns the report. quick.import_pop wraps it in one Undo
    step and makes the final precincts' locks follow it."""
    pop_table.store(ws.gpkg, plan["records"])
    if plan["changes"]:
        _write(ws.precincts, plan["changes"])
    if plan["b_changes"]:
        _write(ws.barangays, plan["b_changes"])
    return dict(plan["report"])


def import_pop(ws, path, mapping, set_order=True, rows=None, brgy_code=None, headers=None, renumbered_ok=False,
               partial_ok=False, older_ok=False):
    """Apply a POP file to the workspace: apply_plan(ws, plan_import(...)). Returns a report dict; "merges_kept"
    counts the merged numbers kept as merged ("merges_kept_list": "0212A into 0211A" ...), "merges_dropped" says
    which merges no longer hold, and why.

    rows: the file's rows to use, as pop_check reads them (Start a town passes the chosen town's rows of a POP that
    holds several towns); None reads the whole file.
    brgy_code: row -> the map barangay code of that POP row, or None when it is not on the map (Start a town's
    matching: codes first, names only for a row without a code, PROV-R3). Given, barangays are joined by code and a
    row the function gives None keeps its voters with no territory; None matches them by code, then by name.
    A POP whose barangay codes all belong to another town than the workspace's (CM_CODE) is refused before anything
    is written. So is one that looks renumbered (POP-D7) or has no rows for barangays with drawn precincts (the
    owner's decision of 8 December, afternoon), or is older than the POP the map has (1.4.0), unless renumbered_ok /
    partial_ok / older_ok say the EO confirmed it: the EO answers these questions in the Import POP window
    (quick.import_pop). Start a town and Start all import into a workspace with nothing drawn yet and no POP, where
    none of them can arise."""
    plan = plan_import(ws, path, mapping, set_order, rows=rows, brgy_code=brgy_code, headers=headers)
    if plan["older"] and not older_ok:
        raise PopRefused(older_stop(plan["older"]))
    if plan["renumbered"] and not renumbered_ok:
        raise PopRefused(renumbered_stop(plan["renumbered"]))
    if plan["partial"] and not partial_ok:
        raise PopRefused(partial_stop(plan["partial"]))
    return apply_plan(ws, plan)
