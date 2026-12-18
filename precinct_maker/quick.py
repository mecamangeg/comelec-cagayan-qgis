"""Quick commands: what an Election Officer types - "merge 214A 215A" - done in a second, without waiting for the AI.

  parse(ws, text, element=None, brgy=None) -> Plan or None
        Plan.ok      a quick command; Plan.summary is the preview in plain words, Plan.command its exact form
        Plan.error   a quick command that cannot be done as typed (the reason)
        None         not a quick command: it goes to the AI as a comment
  run(ws, plan, comment_id=None, area=None, source="") -> {"message", "new_issues", "undo_id", "changes"}
        one step: saves the barangay for Undo, makes the change, saves it, rewrites the changed territory
        descriptions, runs the checks, and closes the comment (if any) with what was done. `source` is who or what
        made it, for History: button, command (typed), menu (right-click), approved (an AI proposal), ai
        (snapshots.SOURCES). "changes" says what changed, field by field, in plain words (describe_change): the
        message carries it after "Changes:", and the comment's reply is "Done: <changes>. <check>" (done_reply)
  run_text(ws, text, element=None, comment_id=None, source="ai")    parse + run: the AI's one call
  propose(ws, cid, command, plan_text="")              the AI's proposal as a command: Approve runs it at once
  approve(ws, cid)                                     the panel's Approve: runs the command, gives the proposed area,
                                                       moves the proposed voting-center point; or hands it to the AI
  undo(ws, force=False) -> message                     undo the last command
  renumber_all(ws, plan=None, source="button") -> {...} step 3's Renumber precincts with a POP: the map's numbers
                                                       and the POP table together, saved at once, one Undo step
                                                       (the whole town is saved for Undo); renumber_blocked(ws)
                                                       says why it must wait (POP precincts still to draw)
  plan_for(ws, action, **args) -> Plan                 a ready plan for the panel's buttons (nothing typed)
  area_check(ws, area, to, scope=None) -> {...}        can this area go to that precinct? (an AI area proposal)
  point_check(ws, vc_fid, point) -> {...}              can this voting center move there? (an AI point proposal)
  plan_point(ws, vc_fid, point) -> Plan                a ready plan to move a voting center: run(ws, plan)
  plan_place(ws, name, point) -> Plan                  1.5.0: put one of the POP's voting centers not on the map yet
                                                       at `point`: run(ws, plan); its Undo takes it off again
  plan_add_place(ws, name, kind, point) -> Plan        1.5.0: add a sitio / purok there: run(ws, plan)
  form_begin(ws, role, f) -> step                      1.5.0, EO mode: before the form of a precinct or a sitio opens
                                                       (pending edits saved, the barangay copied); form_changed(ws,
                                                       step), then run(ws, Plan("form", step=step)): what it changed
                                                       is one Undo step, saved at once

Commands (English or Filipino; numbers as 214A, 0214A, 214, "precinct 5"):
  merge 214A 215A | merge 214A into 215A | merge ... keep 215A | pagsamahin ...
        the lowest number stays unless "into"/"keep" names another
  delete 214A [into 215A] | remove | abolish | burahin | alisin | tanggalin
        a precinct cannot just vanish (its voters and land need a precinct): it joins the one named, else the
        neighbour with the longest shared boundary
  renumber 213A to 217A | change 213A to 217A | 213A -> 217A | palitan ...
        change of number; the precinct that had it swaps; POP data follows the numbers
  describe [214A ...] | describe Linao East        territory descriptions (COVERAGE) of those precincts
  checked 214A [note]                              checked on the ground (date in REMARKS)
  give to 217A                                     (panel command box only) draw the area that 217A receives
  lock 215A [note]                                 lock as final: nothing changes it until it is unlocked
  unlock 215A <reason>                             unlock it (the reason is required and kept in the lock log)
  undo | bawiin                                    undo the last command
On a clicked precinct or boundary, "this"/"these" are what was clicked: "delete this", "merge these".

Final (locked) precincts (locks.py, plan #2): a plan that would change one has plan.error saying how to unlock it, and
plan.locked names them; run() checks again (raises locks.Locked), and so do approve(), undo() and area_check(). Only
the EO locks or unlocks: run_text() for the AI and propose() refuse lock and unlock.
Out-of-date proposals (plan #3): propose() keeps basis() - the precincts the command changes, as they are then - with
the comment; approve() compares it and, when they changed since, sends the comment back to the AI (open) instead.
"""
import datetime
import hashlib
import json
import os
import re
import time

from qgis.core import QgsFeature, QgsGeometry, QgsWkbTypes

from . import comments as C
from . import describe_change as DC
from . import finetune as F
from . import locks
from . import pop_table
from . import precincts as P
from . import snapshots as S
from . import validate as V
from . import voting_centers as VCS
from .compat import log_warning, roll_back

_txt = F._txt

VERBS = {
    "undo": r"^\s*(?:undo|bawiin|ibalik)\b",
    "merge": r"\b(?:merge|combine|join|unite|pagsamahin|pagsamahin|isama|pagisahin|i-?merge)\b",
    "delete": r"\b(?:delete|remove|abolish|dissolve|burahin|alisin|tanggalin|buwagin)\b",
    "renumber": r"\b(?:renumber|re-number|change\s+(?:the\s+)?number|palitan\s+ang\s+numero|numero)\b",
    "describe": r"\b(?:describe|coverage|ilarawan)\b",
    "checked": r"\b(?:checked|verified|walked|na-?check|nasuri|sinuri)\b",
    "give": r"\b(?:give|transfer|ibigay|ilipat)\b",
    "lock": r"\block\b",
    "unlock": r"\bunlock\b",
}
VOTES_AT = re.compile(r"\b(?:votes?\s+at|bumoboto\s+sa|boboto\s+sa)\b", re.I)   # "0210A votes at Linao NHS"
VC_LEAD = re.compile(r"\s*(?:(?:precinct|presinto|prc|pct)\.?\s*(?:no\.?\s*)?|#\s*)?(?:\d{1,4}\s*-?\s*[a-z]?|this|it|ito)?"
                     r"\s*[,:]?\s*", re.I)
FIRST = re.compile(r"^\s*(unlock|lock)\b")   # typed first, lock / unlock win: their note or reason may hold any word
ONLY_EO = ("Only the EO locks or unlocks a precinct (right-click it, then Lock as final or Unlock): tell the EO, who "
           "decides")
# words that make a comment a matter of judgement (where exactly?): those go to the AI
FUZZY = (r"\b(?:boundary|line|road|street|st|avenue|highway|creek|river|canal|follow|along|east|west|north|south|"
         r"houses?|purok|sitio|school|across|beyond|near|hangganan|kalsada|daan|ilog|sapa|bahay|silangan|kanluran|"
         r"hilaga|timog)\b")
NUM = re.compile(r"(?<![\w.])(?:(?:precinct|presinto|prc|pct)\.?\s*(?:no\.?\s*)?|#\s*)?(\d{1,4})(?:\s*-?\s*([a-z]))?"
                 r"(?![\w])", re.I)
NUM_PREFIX = re.compile(r"(?:precinct|presinto|prc|pct)\.?\s*(?:no\.?\s*)?$|#\s*$", re.I)
THIS = r"\b(?:this|these|both|it|ito|mga\s+ito|dito|ito\s+at\s+ito)\b"
PRECINCT_KINDS = ("precinct", "shared_boundary", "junction")


class Plan:
    def __init__(self, action, summary="", error="", command="", **args):
        self.action, self.summary, self.error, self.command, self.args = action, summary, error, command, args
        # What the change will look like (plan item 6), filled for merge, delete, renumber, and a give whose area is
        # known (plan_for(ws, "give", to=..., area=...)); the panel draws it and shows it before asking. Nothing here
        # is read by run().
        self.preview = {}     # precinct number after the change -> its territory after (QgsGeometry, layer CRS)
        self.removed = {}     # number -> the territory of a precinct that disappears (merge, delete)
        self.moved = None     # the land that moves to another precinct (give)
        self.renamed = {}     # renumber: number now -> number after
        self.table = []       # [precinct, voters now, voters after] per precinct touched (after None: unknown, or
        #                       the precinct disappears: it is in `removed`)
        self.land = {}        # precinct -> (hectares now, hectares after or None)
        self.headline = ""    # "Merge 0215A into 0214A (Linao East)"
        self.why = ""         # a line under the headline (delete: who takes its voters and land, and why)
        self.warnings = []    # one line each
        self.numbers = []     # "What happens to the numbers", two lines
        self.locked = []   # the final (locked) precincts that stop it (plan.error then says how to unlock them)

    @property
    def ok(self):
        return not self.error

    @property
    def label(self):
        return self.command or self.action

    def __repr__(self):
        return f"Plan({self.action!r}, ok={self.ok}, command={self.command!r}, error={self.error!r})"


# ------------------------------------------------------------------------------------------ parse
def _numbers(ws, text):
    """Precinct numbers in the text, in order: [(as written, mother number '0214A', note)]."""
    out = []
    for m in NUM.finditer(text):
        digits, letter = m.group(1), (m.group(2) or "").upper()
        prefixed = m.group(0)[: m.start(1) - m.start(0)].strip() != ""
        if not (letter or prefixed or len(digits) >= 3):
            continue   # "purok 3", "street 5": not a precinct unless written 5A / precinct 5 / 005
        if letter and not letter.isalpha():
            continue
        mother = f"{int(digits):04d}A"
        note = (f"{int(digits):04d}{letter} is an established precinct of {mother}: using {mother}"
                if letter and letter != "A" else "")
        out.append((m.group(0).strip(), mother, note))
    seen, uniq = set(), []
    for t in out:
        if t[1] not in seen:
            seen.add(t[1])
            uniq.append(t)
    return uniq


def _after(text, words):
    """The precinct number right after one of `words` ("into 215A", "keep 215A", "to 217A")."""
    m = re.search(rf"\b(?:{words})\s+((?:precinct\s+|#\s*)?\d{{1,4}}\s*-?\s*[a-z]?)\b", text, re.I)
    if not m:
        return None
    n = NUM.search(m.group(1))
    return f"{int(n.group(1)):04d}A" if n else None


def _exists(ws, no):
    return any(_txt(f["PRC_NO"]).upper() == no for f in ws.precincts.getFeatures())


def _context(element):
    if element and element.get("kind") in PRECINCT_KINDS:
        return [_txt(t).upper() for t in element.get("targets", []) if _txt(t)]
    return []


def parse(ws, text, element=None, brgy=None, allow_draw=False):
    return _guard(ws, _parse(ws, text, element, brgy, allow_draw))


def _parse(ws, text, element=None, brgy=None, allow_draw=False):
    text = (text or "").strip()
    low = text.lower()
    if not text:
        return None
    first = FIRST.match(low)
    if first:   # "unlock 215A the captain asked to merge it": the reason is not a second command
        return _parse_lock(ws, text, first.group(1), element)
    votes = VOTES_AT.search(text)
    if votes and VC_LEAD.fullmatch(text[:votes.start()]):
        # "0210A votes at Linao National High School": only a precinct number (or "this") before "votes at"; the
        # name may hold any word, so it is read before the other commands. "The houses of 0210A vote at ..." is not
        return _parse_vc(ws, text, votes, element)
    found = [a for a, rx in VERBS.items() if re.search(rx, low)]
    if "delete" in found and "merge" in found:   # "delete 214A, merge it into 215A"
        found.remove("merge")
    if "renumber" not in found and re.search(r"\b(?:change|palitan|rename)\b", low) and \
            re.search(r"\d\s*[a-z]?\s*(?:to|->|=>|→|as|into|sa)\s*(?:precinct\s+)?\d", low):
        found.append("renumber")                  # "change 213A to 217A"
    if not found and re.match(r"^\s*\d{1,4}\s*[a-z]?\s*(?:->|=>|→)\s*\d{1,4}\s*[a-z]?\s*$", low):
        found = ["renumber"]                      # "213A -> 217A"
    if "give" in found and len(found) > 1:
        found.remove("give")
    if len(found) != 1:
        return None
    action = found[0]
    if action == "undo":
        return _plan_undo(ws)
    if action in ("lock", "unlock"):
        return _parse_lock(ws, text, action, element)
    nums = _numbers(ws, text)
    notes = [n for _w, _m, n in nums if n]
    numbers = [m for _w, m, _n in nums]
    ctx = _context(element)
    this = bool(re.search(THIS, low))
    # barangay names (Linao East, Annafunan West ...) are not directions
    plain = low
    for name in sorted((_txt(b["BRGY"]).lower() for b in ws.barangays.getFeatures()), key=len, reverse=True):
        if name:
            plain = plain.replace(name, " ")
    fuzzy = bool(re.search(FUZZY, plain))
    if action == "give":
        if not allow_draw or fuzzy or len(numbers) != 1:
            return None
        if not _exists(ws, numbers[0]):
            return Plan("give", error=f"No precinct {numbers[0]} in this workspace")
        key, name = _brgy_of(ws, numbers[0])
        return Plan("give", f"Draw the area that {numbers[0]} receives (clicks snap to roads; right-click to finish)",
                    command=f"give area to {numbers[0]}", to=numbers[0], key=key, brgy=name)   # = the button
    if action in ("merge", "delete", "renumber") and not numbers and not (this and ctx):
        return None if fuzzy else Plan(action, error=_hint(action))
    if action == "merge":
        keep = _after(text, "into|to|keep|sa|ilagay\\s+sa")
        nums_ = list(numbers)
        if (len(nums_) < 2 or this) and ctx:
            nums_ += [c for c in ctx if c not in nums_]
        return _plan_merge(ws, nums_, keep, notes)
    if action == "delete":
        into = _after(text, "into|to|with|sa")
        target = next((n for n in numbers if n != into), None)
        if target is None and len(ctx) == 1:
            target = ctx[0]
        if target is None:
            return Plan("delete", error="Which precinct? Type its number, e.g. delete 214A" if not ctx else
                        f"You clicked {' and '.join(ctx)}: type which one goes, e.g. delete {ctx[0]}")
        if into is None:
            into = next((n for n in numbers if n != target), None)
        return _plan_delete(ws, target, into, notes)
    if action == "renumber":
        if len(numbers) >= 2:
            src, dst = numbers[0], numbers[1]
        elif len(numbers) == 1 and len(ctx) == 1:
            src, dst = ctx[0], numbers[0]
        else:
            return Plan("renumber", error="Type both numbers, e.g. renumber 213A to 217A")
        return _plan_renumber(ws, src, dst, notes)
    if action == "describe":
        return None if fuzzy else _plan_describe(ws, numbers or ctx, brgy, text)
    if action == "checked":
        targets = numbers or ctx
        if not targets:
            return None if fuzzy else Plan("checked", error="Which precinct? e.g. checked 214A")
        note = re.sub(r"\s+", " ", NUM.sub(" ", re.sub(VERBS["checked"], " ", text, count=1, flags=re.I))).strip()
        while True:   # "checked 216A on the ground: gate is the corner" -> "gate is the corner"
            cut = re.sub(r"^[\s.,:;-]*(?:on\s+the\s+ground|precincts?|this|these|is|was|as|and|ok)\b", "", note,
                         flags=re.I)
            if cut == note:
                break
            note = cut
        note = note.strip(" .,:;-")
        return _plan_checked(ws, targets, note, notes)
    return None


def _hint(action):
    return {"merge": "Which precincts? e.g. merge 214A 215A", "delete": "Which precinct? e.g. delete 214A",
            "renumber": "Type both numbers, e.g. renumber 213A to 217A"}[action]


def _brgy_of(ws, no):
    f = F.find(ws, no)
    return P.brgy_key(f), _txt(f["BRGY"])


def _merge_text(m):
    surv = _txt(m["survivor"]["PRC_NO"])
    stay = [e for e in m["established"] if e not in m["renamed"]]
    moved = ", ".join(f"{a} becomes {b}" for a, b in m["renamed"].items() if a != b)
    kept = [a for a, b in m["renamed"].items() if a == b]
    tot = m["totals"]["TOT_RV"]
    parts = [f"{surv} keeps its number and takes in {', '.join(m['gone'])}."]
    if m.get("undrawn"):
        parts.append(_undrawn_text(m, surv))
    if m.get("land_only"):
        parts.append(_land_only_text(m, surv))
    parts.append(f"Established precincts: {', '.join(stay + kept)} stay" + (f"; {moved}." if moved else "."))
    if tot is not None and m.get("counted", True):
        each = " + ".join(str(F._int(f["TOT_RV"])) for f in m["feats"] + m.get("undrawn_rows", [])
                          if _txt(f["PRC_NO"]) not in m.get("land_only", ()))
        parts.append(f"Voters: {each} = {tot}.")
    if m["cps"]:
        parts.append(f"Clustered precincts: {', '.join(m['cps'])}.")
    parts.append("Its territory is one piece." if m["parts"] == 1 else
                 f"WARNING: they do not touch, so {surv} would be in {m['parts']} pieces; a precinct should be one "
                 "contiguous territory.")
    return " ".join(parts)


def _undrawn_text(m, surv):
    """The preview's words for POP precincts merged in that have no territory on the map. Their land, if it is now a
    gap, cannot be given to a precinct (Give area takes only other precincts' land, review6 Low 11): drawn again with
    Draw by hand, a precinct takes the barangay's free POP number and its POP values by itself."""
    nos = m["undrawn"]
    one = len(nos) == 1
    return (f"{' and '.join(nos)} {'is' if one else 'are'} not on the map (no territory: deleted, or never drawn): "
            f"only {'its' if one else 'their'} POP voters, established precincts and cluster join {surv}, with no "
            f"land. If {'its' if one else 'their'} land is now a gap, draw {'it' if one else 'them'} again instead "
            f"of this merge (Draw by hand, in Precincts): a precinct drawn there takes a POP number of {m['brgy']} "
            "that no precinct has, with its POP values. Give area cannot fill a gap.")


def _land_only_text(m, surv):
    """The preview's words for drawn precincts merged in whose number is not in the POP (the POP dropped it): their
    land only (beta9 round 4)."""
    nos = m["land_only"]
    one = len(nos) == 1
    typed = [(no, _voters(f)) for no in nos for f in m["others"] if _txt(f["PRC_NO"]) == no and _voters(f)]
    words = (f"{' and '.join(nos)} {'is' if one else 'are'} not in the POP: only {'its' if one else 'their'} land "
             f"joins {surv}, with no voters, established precinct or cluster.")
    if typed and not m.get("typed_said"):   # voters typed by hand: said, as Delete says them (review6 Low 9)
        words += "".join(f" The {v} voters typed on {no} are not the POP's: they are not added to {surv}."
                         for no, v in typed)
    return words


def _plan_merge(ws, numbers, keep, notes, prefix="", typed_said=False):
    if len(numbers) < 2:
        return Plan("merge", error="Name two or more precincts, e.g. merge 214A 215A")
    missing = [n for n in numbers if not _exists(ws, n)]
    if missing:   # a POP precinct deleted by hand may still be merged in by its number (F.merge_plan)
        pop = pop_table.load(ws.gpkg)
        missing = [n for n in missing if n not in pop.rows]
    if missing:
        return Plan("merge", error=f"No precinct {', '.join(missing)} in this workspace")
    try:
        m = F.merge_plan(ws, numbers, keep)
    except ValueError as exc:
        return Plan("merge", error=str(exc))
    m["typed_said"] = typed_said            # Delete's own words already name the typed voters
    surv = _txt(m["survivor"]["PRC_NO"])
    others = " ".join(m["gone"])
    cmd = f"merge {others} into {surv}"
    summary = (prefix + f"Merge {', '.join(m['gone'])} into {surv} ({m['brgy']}). " + _merge_text(m) +
               (" " + " ".join(notes) if notes else ""))
    plan = Plan("merge", summary.strip(), command=cmd, numbers=[surv] + m["gone"], keep=surv,
                key=P.brgy_key(m["survivor"]), brgy=m["brgy"], parts=m["parts"], undrawn=list(m["undrawn"]))
    _show_merge(ws, plan, m, notes)
    return plan


def _voters(f):
    """A precinct's registered voters; None when not known (empty), not 0."""
    return None if _txt(f["TOT_RV"]) == "" else F._int(f["TOT_RV"])


def _ha(ws, g):
    return round(F._m2(ws, g) / 10000.0, 4) if g is not None and not g.isEmpty() else 0.0


def _show_merge(ws, plan, m, notes):
    """What a merge will look like (item 6): the survivor's territory after, the precincts that disappear, voters and
    land before and after, the warnings, and what happens to the numbers in two lines."""
    surv, f0 = _txt(m["survivor"]["PRC_NO"]), m["survivor"]
    others = sorted(m["others"], key=lambda f: _txt(f["PRC_NO"]))
    plan.preview = {surv: QgsGeometry(m["geom"])}
    plan.removed = {_txt(f["PRC_NO"]): QgsGeometry(f.geometry()) for f in others}
    plan.table = [[surv, _voters(f0), m["totals"]["TOT_RV"]]] + [[_txt(f["PRC_NO"]), _voters(f), None]
                                                                  for f in others]
    plan.table += [[r["PRC_NO"], None if _txt(r.get("TOT_RV")) == "" else F._int(r["TOT_RV"]), None]
                   for r in m.get("undrawn_rows", [])]   # not on the map: voters only (the window says "not drawn")
    plan.land = {surv: (_ha(ws, f0.geometry()), _ha(ws, m["geom"]))}
    plan.land.update({_txt(f["PRC_NO"]): (_ha(ws, f.geometry()), None) for f in others})
    plan.headline = f"Merge {', '.join(m['gone'])} into {surv} ({m['brgy']})"
    stay = [e for e in m["established"] if e not in m["renamed"]]
    moved = ", ".join(f"{a} becomes {b}" for a, b in m["renamed"].items() if a != b)
    kept = [a for a, b in m["renamed"].items() if a == b]
    plan.numbers = [f"{surv} keeps its number and takes in {', '.join(m['gone'])}.",
                    f"Established precincts: {', '.join(stay + kept)} stay" + (f"; {moved}." if moved else ".") +
                    (f" Clustered precincts: {', '.join(m['cps'])}." if m["cps"] else "")]
    plan.warnings = ([f"WARNING: they do not touch, so {surv} would be in {m['parts']} pieces; a precinct should be "
                      "one contiguous territory."] if m["parts"] > 1 else []) + (
        [_undrawn_text(m, surv)] if m.get("undrawn") else []) + (
        [_land_only_text(m, surv)] if m.get("land_only") else []) + list(notes)


def _plan_delete(ws, target, into, notes):
    if not _exists(ws, target):
        r = pop_table.load(ws.gpkg).rows.get(target)
        if r is None:
            return Plan("delete", error=f"No precinct {target} in this workspace")
        if into is None:   # already off the map (deleted by hand): its POP voters still need a precinct
            return Plan("delete", error=f"{target} is not on the map, but its voters are still in the POP: name the "
                                        f"precinct that took its land, e.g. delete {target} into <that precinct>")
        p = _plan_merge(ws, [target, into], into, notes, f"{target} is not on the map: its POP voters join {into}. ")
        if p.ok:
            p.action = "delete"
            p.headline = f"Delete {target}: its voters join {into} ({p.args['brgy']})"
        return p
    pop = pop_table.load(ws.gpkg)
    dropped = bool(pop) and bool(pop_table.MOTHER.match(target)) and target not in pop.rows   # land only (round 4)
    if into is None:
        nb = F.neighbours(ws, target)
        if not nb and dropped:   # nothing to join, and no voters left: it may just go (review4 Low 3)
            return _plan_delete_alone(ws, target, notes)
        if not nb:
            return Plan("delete", error=f"{target} has no neighbouring precinct in its barangay to join; a "
                                        "precinct cannot just be deleted (its voters and land need a precinct)")
        if dropped:   # a neighbour the POP still has takes its land (one it dropped too cannot take it in)
            nb = [x for x in nb if x[0] in pop.rows or not pop_table.MOTHER.match(x[0])] or nb
        into, shared = nb[0]
        why = f"its neighbour with the longest shared boundary ({shared} m)"
    else:
        why = "the precinct you named"
    f = F.find(ws, target)
    voters = F._int(f["TOT_RV"])
    typed = _typed_words(f, f"are not added to {into}")   # never in the POP, voters typed by hand (review5 Low 5)
    prefix = (f"{target} is not in the POP: only its land needs a precinct{typed}. It joins {into}, {why}. " if dropped
              else f"{target} cannot just be deleted: its {voters} voters and its land need a precinct. "
              f"It joins {into}, {why}. ")
    p = _plan_merge(ws, [target, into], into, notes, prefix, typed_said=dropped and bool(typed))
    if p.ok:
        p.action = "delete"
        p.headline = f"Delete {target}: it joins {into} ({p.args['brgy']})"
        p.why = prefix.strip()
    return p


def _typed_words(f, fate):
    """A precinct whose number is not in the POP may still carry voters: typed by hand on a precinct the EO drew past
    the POP's numbers (an update clears a dropped number's). Then ", and the 77 voters typed on it are not the POP's:
    they <fate>"; else "" (review5 Low 5)."""
    v = _voters(f)
    return f", and the {v} voters typed on it are not the POP's: they {fate}" if v else ""


def _and_list(nos):
    return " and ".join([", ".join(nos[:-1]), nos[-1]] if len(nos) > 1 else nos)


def alone_words(f, others, pop, drawn=None):
    """What deleting a precinct that has no neighbour to join leaves, said by the preview and by the message
    (`others`: the other precincts drawn in its barangay; `pop`: the stored POP). The POP decides it, not the map
    (review5 Medium 1): the barangay's only precinct, and the POP has no number there: "Ibulo's land now has no
    precinct, as the POP has none there"; the POP still has one to draw there (an amendment renumbered it: 0107A
    gone, 0230A new): "Ibulo's land now has no precinct; the POP's 0230A is still to draw there"; the barangay has
    other precincts: "its land now has no precinct" (alone_advice says how to give it to one). `drawn`: {number:
    barangay} of every precinct on the map; a POP number of this barangay drawn in another one is not still to draw:
    "the POP's 0107A is drawn in Imurung" (review6 Low 10)."""
    brgy, key = _txt(f["BRGY"]), P.brgy_key(f)
    held = set(others)
    away = {n: b for n, b in (drawn or {}).items() if n not in held and n != _txt(f["PRC_NO"]).upper()}
    todo = [f"{n:04d}A" for n in pop.active(key) if f"{n:04d}A" not in held and f"{n:04d}A" not in away]
    there = [f"{n:04d}A" for n in pop.active(key) if f"{n:04d}A" in away]
    still = (f"the POP's {_and_list(todo)} {'is' if len(todo) == 1 else 'are'} still to draw "
             f"{'there' if not others else 'in ' + brgy}") if todo else ""
    if there:
        where = sorted({away[n] for n in there})
        still += ("; " if still else "") + (f"the POP's {_and_list(there)} {'is' if len(there) == 1 else 'are'} drawn "
                                            f"in {_and_list(where)}")
    if others:
        return "its land now has no precinct" + (f"; {still}" if still else "")
    if still:
        return f"{brgy}'s land now has no precinct; {still}"
    return f"{brgy}'s land now has no precinct, as the POP has none there"


def alone_advice(target, brgy, into, done=False, final=False, apart=True, over=False):
    """How to give a deleted precinct's land to a precinct of its barangay instead, with the add-on's own tools: Give
    area, Drag a boundary and Move boundary only move land between precincts, never land that belongs to none; a merge
    brings a precinct the POP does not have with its land only, even across a gap (review5 Medium 2). `apart`: the
    merge would leave its land as a separate piece of `into` (review6 Low 8); not so when the two meet along less
    than a neighbour's 2 m (finetune.neighbours) or one is drawn over the other (`over`), which the advice then says
    (review 8, review 9).
    `done`: the message after the delete (Undo first), else the preview, which an AI proposal's Review shows too: no
    button is named there (review6 Low 7). `final`: `into` is locked, and the merge would refuse until it is unlocked
    (review6 Low 6)."""
    first = "press Undo, then type" if done else "type"
    rather = "" if done else " rather than delete it"
    unlock = f" {into} is final (locked): first {locks.UNLOCK_HOW.format(n=into)}." if final else ""
    joins = ("as a separate piece (they share no boundary)" if apart
             else "in one piece where the two overlap (one is drawn over the other)" if over
             else "joined on where the two meet (they share less than 2 m of boundary)")
    return (f"To give its land to a precinct of {brgy} instead, {first} merge {target} into {into}{rather}: only its "
            f"land joins {into}, {joins}.{unlock}")


def _apart(f, g):
    """Would merging precinct `f` into `g` leave f's land as a separate piece of g? As the merge joins them
    (finetune.merge_plan): the union has more polygon parts than g alone."""
    joined = F._polygons(QgsGeometry.unaryUnion([f.geometry(), g.geometry()]).makeValid())
    return F._parts(joined) > F._parts(F._polygons(g.geometry()))


def _over(f, g):
    """Is precinct `f` drawn over `g`, or g over f: does their land overlap by more than a hair (1% of the smaller)?
    Then the merge joins them in one piece where they overlap, not where their outlines meet."""
    a, b = f.geometry().makeValid(), g.geometry().makeValid()
    small = min(a.area(), b.area())
    return small > 0 and a.intersection(b).area() > 0.01 * small


def _plan_delete_alone(ws, target, notes):
    """Delete a drawn precinct whose number is not in the stored POP and that has no neighbouring precinct in its
    barangay (the POP dropped it, often a barangay's only precinct): it has no voters left and nothing can take its
    land, so it just goes, as Needs your attention advises. One Undo step, as every command (review4 Low 3). Refused
    up front in a barangay built from street blocks, as the run would refuse it (review5 Low 4)."""
    f = F.find(ws, target)
    key, brgy = P.brgy_key(f), _txt(f["BRGY"])
    if F._blocks_of(ws, key):
        return Plan("delete", error=F.blocks_refusal(f))
    every = list(ws.precincts.getFeatures())
    feats = [g for g in every if g.id() != f.id() and P.brgy_key(g) == key]
    others = sorted(_txt(g["PRC_NO"]).upper() for g in feats)
    pop = pop_table.load(ws.gpkg)
    left = alone_words(f, others, pop, {_txt(g["PRC_NO"]).upper(): _txt(g["BRGY"]) for g in every
                                        if _txt(g["PRC_NO"])})
    into, final = None, locks.numbers(ws)
    # the nearest precinct of its barangay that a merge can take it into (Medium 2): a mother number, not final,
    # one the POP has first; a final one only when there is no other, said so (review6 Low 6)
    near = sorted((g for g in feats if P.mother_number(g["PRC_NO"]) is not None),
                  key=lambda g: (_txt(g["PRC_NO"]).upper() in final, _txt(g["PRC_NO"]).upper() not in pop.rows,
                                 f.geometry().distance(g.geometry()), _txt(g["PRC_NO"])))
    apart, over = True, False
    if near:
        into = _txt(near[0]["PRC_NO"])
        apart, over = _apart(f, near[0]), _over(f, near[0])
    into_final = bool(into) and into.upper() in final
    typed = _typed_words(f, "are deleted with it")
    why = (f"{target} is not in the POP and has no neighbouring precinct in its barangay to join, so it is "
           f"deleted{typed}. {left[0].upper() + left[1:]}."
           + (f" {alone_advice(target, brgy, into, final=into_final, apart=apart, over=over)}" if into else ""))
    plan = Plan("delete", why + (" " + " ".join(notes) if notes else ""), command=f"delete {target}",
                numbers=[target], keep=None, alone=True, left=left, into=into, into_final=into_final, apart=apart,
                over=over, key=key, brgy=brgy)
    plan.headline = f"Delete {target} ({brgy})"
    plan.why = why
    plan.removed = {target: QgsGeometry(f.geometry())}
    plan.table = [[target, _voters(f), None]]
    plan.land = {target: (_ha(ws, f.geometry()), None)}
    # true of a number the POP dropped and of one it never had (drawn past its numbers): review5 Low 5
    plan.numbers = [f"{target} is not in the POP: its number goes with it, and no other number changes."]
    plan.warnings = list(notes)
    return plan


def _plan_renumber(ws, src, dst, notes):
    if not _exists(ws, src):
        return Plan("renumber", error=f"No precinct {src} in this workspace")
    try:
        f, holder, _pop = F.number_check(ws, src, dst)
    except ValueError as exc:
        return Plan("renumber", error=str(exc))
    if src == dst:
        return Plan("renumber", error=f"{src} already has that number")
    merged = _pop.merged.get(P.mother_number(dst)) if _pop else None
    free = (f" ({dst} is free: it was merged into {merged} earlier, so it brings no POP voters)" if merged
            else f" ({dst} is free)")
    text = (f"{src} becomes {dst}" + (f"; {dst} (the precinct that has that number now) becomes {src}"
                                      if holder is not None else free) +
            ". Their POP data (voters, spin-offs, cluster, voting center) follow the numbers; territory descriptions "
            "that name them are updated." + (" " + " ".join(notes) if notes else ""))
    plan = Plan("renumber", f"Renumber ({_txt(f['BRGY'])}): " + text, command=f"renumber {src} to {dst}",
                src=src, dst=dst, swap=holder is not None, key=P.brgy_key(f), brgy=_txt(f["BRGY"]))
    _show_renumber(plan, f, holder, _pop, merged, notes)
    return plan


def _show_renumber(plan, f, holder, pop, merged, notes):
    """What a change of number will look like (item 6): the same territories with their numbers after the change
    (labels only), and the voters each territory has now and after (the POP data follow the numbers, as
    finetune.change_number does)."""
    a = plan.args
    src, dst = a["src"], a["dst"]

    def voters_of(no, feat):
        if pop:
            return pop.values(no).get("TOT_RV")
        return _voters(feat) if feat is not None else None   # no POP: the data travel with the number
    plan.preview = {dst: QgsGeometry(f.geometry())}
    plan.renamed = {src: dst}
    plan.table = [[f"{src} → {dst}", _voters(f), voters_of(dst, holder) if (pop or holder is not None)
                   else _voters(f)]]
    if holder is not None:
        plan.preview[src] = QgsGeometry(holder.geometry())
        plan.renamed[dst] = src
        plan.table.append([f"{dst} → {src}", _voters(holder), voters_of(src, f)])
    plan.headline = f"Change number: {src} becomes {dst} ({a['brgy']})"
    plan.numbers = [f"{src} becomes {dst}" + (f"; {dst} (the precinct that has that number now) becomes {src}."
                                              if holder is not None else f"; {dst} is free."),
                    "Their POP data (voters, spin-offs, cluster, voting center) follow the numbers; territory "
                    "descriptions that name them are updated."]
    plan.warnings = ([f"{dst} was merged into {merged} earlier, so it brings no POP voters."] if merged else []) + \
        list(notes)


def _show_give(ws, plan, g):
    """What giving an area will look like (item 6), from finetune.give_plan: the receiver's and the donors'
    territories after, the land that moves, and the land before and after (voters stay with the numbers)."""
    to, t = g["to"], g["target"]
    plan.preview = {to: QgsGeometry(g["new"])}
    plan.preview.update({n: QgsGeometry(rest) for n, rest in zip(g["from"], g["changes"].values())})
    plan.moved = F._polygons(QgsGeometry.unaryUnion(g["taken"]).makeValid())
    plan.table = [[to, _voters(t), _voters(t)]] + [[n, _voters(f), _voters(f)] for n, f in zip(g["from"],
                                                                                                 g["donor_feats"])]
    plan.land = {to: (_ha(ws, t.geometry()), _ha(ws, g["new"]))}
    plan.land.update({n: (_ha(ws, g["before"][n]), _ha(ws, plan.preview[n])) for n in g["from"]})
    plan.headline = f"Give land to {to} ({plan.args['brgy']})"
    plan.numbers = [f"{to} takes {g['area_m2']:,} m² from {', '.join(g['from'])}.",
                    "Numbers and voters stay as they are: only the land moves."]
    split = [n for n, k in g["donor_parts"].items() if k > 1] + ([to] if g["parts"] > 1 else [])
    plan.warnings = [f"WARNING: {', '.join(split)} would be in more than one piece; a precinct should be one "
                     "contiguous territory."] if split else []


def _plan_describe(ws, numbers, brgy, text):
    if numbers:
        missing = [n for n in numbers if not _exists(ws, n)]
        if missing:
            return Plan("describe", error=f"No precinct {', '.join(missing)} in this workspace")
        keys = {_brgy_of(ws, n) for n in numbers}
        if len(keys) > 1:
            return Plan("describe", error="Describe the precincts of one barangay at a time")
        (key, name), = keys
        return Plan("describe", f"Rewrite the territory description of {', '.join(numbers)} ({name}) "
                    "from the roads and neighbours around it. Other precincts keep theirs.",
                    command=f"describe {' '.join(numbers)}", only=numbers, key=key, brgy=name)
    names = {_txt(b["BRGY"]).lower(): b for b in ws.barangays.getFeatures()}
    named = next((b for n, b in sorted(names.items(), key=lambda x: -len(x[0])) if n and n in text.lower()), None)
    b = named or (names.get(_txt(brgy).lower()) if brgy else None)
    if b is None:
        return Plan("describe", error="Which precincts or barangay? e.g. describe 215A, or describe Linao East")
    mine = [_txt(f["PRC_NO"]).upper() for f in ws.precincts.getFeatures() if P.brgy_key(f) == P.brgy_key(b)]
    n = len(mine)
    if not n:
        return Plan("describe", error=f"{_txt(b['BRGY'])} has no precincts yet")
    final = locks.numbers(ws)
    kept = sorted(x for x in mine if x in final)   # final (locked) precincts keep their descriptions
    if kept and len(kept) == n:
        plan = Plan("describe", error=f"Every precinct of {_txt(b['BRGY'])} is final (locked): nothing to describe. "
                                      "To change one, right-click it → Unlock.")
        plan.locked = kept
        return plan
    if kept:
        it = "it is" if len(kept) == 1 else "they are"
        return Plan("describe", f"Rewrite the territory descriptions of {n - len(kept)} precincts of "
                    f"{_txt(b['BRGY'])} from the roads and neighbours. Hand corrections in them are replaced. "
                    f"{_and(kept)} keep{'s' if len(kept) == 1 else ''} {'its' if len(kept) == 1 else 'theirs'}: "
                    f"{it} final (locked).", command=f"describe {_txt(b['BRGY'])}",
                    only=[x for x in mine if x not in final], kept=kept, key=P.brgy_key(b), brgy=_txt(b["BRGY"]))
    return Plan("describe", f"Rewrite the territory descriptions of all {n} precincts of {_txt(b['BRGY'])} "
                "from the roads and neighbours. Hand corrections in them are replaced.",
                command=f"describe {_txt(b['BRGY'])}", only=None, key=P.brgy_key(b), brgy=_txt(b["BRGY"]))


def _plan_checked(ws, numbers, note, notes, lock=False):
    missing = [n for n in numbers if not _exists(ws, n)]
    if missing:
        return Plan("checked", error=f"No precinct {', '.join(missing)} in this workspace")
    keys = {_brgy_of(ws, n) for n in numbers}
    if len(keys) > 1:
        return Plan("checked", error="Mark the precincts of one barangay at a time")
    (key, name), = keys
    it = "it" if len(numbers) == 1 else "them"
    return Plan("checked", f"Mark {', '.join(numbers)} ({name}) as checked on the ground today"
                + (f", note: {note}" if note else "") + "." + (" " + " ".join(notes) if notes else "")
                + (f" Then lock {it} as final: commands, buttons and the AI will not change {it}." if lock else ""),
                command=f"checked {' '.join(numbers)}" + (f" {note}" if note else "")
                + (" (and lock as final)" if lock else ""), numbers=numbers, note=note, key=key, brgy=name,
                lock=bool(lock))


def _parse_vc(ws, text, m, element=None):
    """'0210A votes at <voting center>': the precinct before 'votes at', the voting center's name after it (any part
    of it, or of the barangay where it stands, when that fits one voting center)."""
    targets = [n for _w, n, _note in _numbers(ws, text[:m.start()])] or _context(element)
    if len(targets) != 1:
        return Plan("vc", error="Which precinct? One number, e.g. 0210A votes at Linao National High School")
    return _plan_vc(ws, targets[0], text[m.end():].strip(" .:;-'\""))


def _plan_vc(ws, prc, typed, cat=None):
    no = _no(prc)
    if not _exists(ws, no):
        return Plan("vc", error=f"No precinct {no} in this workspace")
    if not typed:
        return Plan("vc", error=f"Which voting center? e.g. {no} votes at Linao National High School")
    cat = cat or VCS.Catalog(ws)
    hits = cat.find(typed)
    if not hits:
        return Plan("vc", error=f"No voting center '{typed}' in this city/municipality (the map and the POP). Check "
                                f"the name, or right-click {no} › Change voting center... to search the list")
    if len(hits) > 1:
        names = [f"{VCS.short(c['name'])} ({c['stands_in'] or VCS.NOT_ON_MAP})" for c in hits[:3]]
        return Plan("vc", error=f"'{typed}' fits {len(hits)} voting centers: {_and(names)}"
                                f"{' ...' if len(hits) > 3 else ''}. Type more of the name")
    return _vc_plan(ws, prc, hits[0]["name"], cat)


def _vc_plan(ws, prc, name, cat=None):
    """Plan: precinct `prc` (number or feature) votes at the voting center `name` (any of the EO's area)."""
    cat = cat or VCS.Catalog(ws)
    no = _no(prc)
    if not _exists(ws, no):
        return Plan("vc", error=f"No precinct {no} in this workspace")
    f = F.find(ws, prc)
    key, brgy = P.brgy_key(f), _txt(f["BRGY"])
    if not cat.known(name):
        return Plan("vc", error=f"{name} is not a voting center of this city/municipality (not on the map, not in the "
                                "POP). Add its point first, where it stands")
    cur = _txt(f["VC_NAME"])
    if VCS.norm(cur) == VCS.norm(name):
        return Plan("vc", error=f"{no} already votes at {cur}")
    pop = cat.pop_vc(no)
    differs = bool(pop) and VCS.norm(pop) != VCS.norm(name)
    where = cat.where(name, key)
    plan = Plan("vc", f"{no} ({brgy}) votes at {name}" + (f" ({where})" if where else "") + ". Its territory and "
                "voters stay as they are." + (f" WARNING: the POP says {pop}." if differs else ""),
                command=f"{no} votes at {name}", numbers=[no], vc=name, was=cur, pop_vc=pop, pop_differs=differs,
                key=key, brgy=brgy)
    plan.headline = f"{no} votes at {VCS.short(name)}"
    plan.why = f"Now: {cur or 'no voting center'}. After: {name}" + (f" ({where})" if where else "") + "."
    if differs:
        plan.warnings.append(pop_warning(no, name, pop))
    elif pop and VCS.norm(cur) != VCS.norm(pop):
        plan.why += " This is the voting center the POP gives it."
    return plan


def pop_warning(no, name, pop):
    """The strong warning when a precinct's voting center would no longer be the POP's (PES, 4 Dec 2026)."""
    return (f"THE MAP AND THE POP WILL DISAGREE. The POP (the official Project of Precincts) says {no} votes at {pop}. "
            f"If {no} votes at {name}, correct the POP and import it again; until then 4 Check warns about it.")


def _plan_undo(ws):
    last = S.last(ws)
    if last is None:
        return Plan("undo", error="Nothing to undo: no command has changed this workspace yet")
    lk = locks.undo_preview(ws, last["id"])
    if lk["conflicts"]:   # a precinct locked as final since that command: Undo would change it
        plan = Plan("undo", error=locks.message(lk["conflicts"], "undo"))
        plan.locked = lk["conflicts"]
        return plan
    warn = (f" WARNING: your changes to {last['brgy']} after '{last['label']}' will also be undone."
            if last["edited_since"] else "")
    gone, back = lk["unlocks"], lk["relocks"]
    lock_note = " ".join(([f"{_and(gone)} will no longer be final (the lock log keeps it)."] if gone else []) +
                         ([f"{_and(back)} will be final (locked) again."] if back else []))
    redo_ok = last["redoable"] and not lk["locks"]   # Redo makes and removes no locks (1.5.0-beta2)
    return Plan("undo", f"Undo '{last['label']}' ({last['brgy']}, {last['created']}): its precincts go back to how "
                f"they were before it.{warn}" + (f" {lock_note}" if lock_note else "") +
                (" Redo can put it back." if redo_ok else ""), command="undo",
                edited_since=last["edited_since"], label=last["label"], brgy=last["brgy"], created=last["created"],
                lock_note=lock_note, redo_ok=redo_ok, town=last["town"])


def _plan_redo(ws):
    """Redo (1.5.0-beta2): put back the step Undo took back last. Refused when it would change a final precinct, as
    any change is."""
    nxt = S.peek_redo(ws)
    if nxt is None:
        return Plan("redo", error="Nothing to redo")
    if not nxt["ok"]:
        return Plan("redo", error=f"'{nxt['label']}' cannot be redone yet: {nxt['why']}.")
    hit = sorted(set(S.redo_changes(ws, nxt["id"])) & set(locks.numbers(ws)))
    if hit:   # a precinct locked as final since that Undo: Redo would change it
        plan = Plan("redo", error=locks.message(hit, "change"))
        plan.locked = hit
        return plan
    return Plan("redo", f"Redo '{nxt['label']}' ({nxt['brgy']}): its precincts go back to how they were before it was "
                "undone.", command="redo", label=nxt["label"], brgy=nxt["brgy"], created=nxt["created"], id=nxt["id"])


def _and(items):
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


# ------------------------------------------------------------------------------------------ final (locked) precincts
def _lead_numbers(text):
    """The precinct numbers right at the start of `text` ("215A 216A the rest"): ([mother numbers], the rest)."""
    out, pos = [], 0
    sep = re.compile(r"[\s,;:&]*(?:(?:and|at)\s+)?", re.I)
    while True:
        m = NUM.match(text, sep.match(text, pos).end())
        if not m:
            break
        digits, letter = m.group(1), (m.group(2) or "").upper()
        prefixed = m.group(0)[: m.start(1) - m.start(0)].strip() != ""
        if not (letter or prefixed or len(digits) >= 3) or (letter and not letter.isalpha()):
            break
        out.append(f"{int(digits):04d}A")
        pos = m.end()
    return list(dict.fromkeys(out)), text[pos:]


def _parse_lock(ws, text, action, element):
    """lock 215A [note] | unlock 215A <reason> | lock this (a clicked precinct)."""
    m = re.search(VERBS[action], text, re.I)
    numbers, rest = _lead_numbers(text[m.end():])
    ctx = _context(element)
    if not numbers and ctx and re.match(r"\s*" + THIS, rest, re.I):
        numbers, rest = ctx, re.sub(r"^\s*" + THIS, "", rest, count=1, flags=re.I)
    if not numbers:
        if re.search(FUZZY, rest.lower()):
            return None          # "lock the boundary along the creek": a comment for the AI
        return Plan(action, error=f"Which precinct? e.g. {action} 215A" +
                    (" and the reason (it is kept in the lock log)" if action == "unlock" else ""))
    words = re.sub(r"\s+", " ", rest).strip(" .,:;-")
    if action == "lock":
        words = re.sub(r"^(?:as\s+)?final\b[\s.,:;-]*", "", words, flags=re.I)
        return _plan_lock(ws, numbers, words)
    words = re.sub(r"^(?:reason|because|dahil|kasi)\b[\s.,:;-]*", "", words, flags=re.I) or ""
    return _plan_unlock(ws, numbers, words)


def _plan_lock(ws, numbers, note):
    missing = [n for n in numbers if not _exists(ws, n)]
    if missing:
        return Plan("lock", error=f"No precinct {', '.join(missing)} in this workspace")
    keys = {_brgy_of(ws, n) for n in numbers}
    if len(keys) > 1:
        return Plan("lock", error="Lock the precincts of one barangay at a time")
    (key, name), = keys
    already = [n for n in numbers if n in locks.numbers(ws)]
    if already:
        return Plan("lock", error=f"{_and(already)} {'is' if len(already) == 1 else 'are'} already final (locked)")
    it = "it" if len(numbers) == 1 else "them"
    return Plan("lock", f"Lock {', '.join(numbers)} ({name}) as final: commands, buttons and the AI will not change "
                f"{it}, and the map shows (final) after the number." + (f" Note: {note}." if note else ""),
                command=f"lock {' '.join(numbers)}" + (f" {note}" if note else ""), numbers=numbers, note=note,
                key=key, brgy=name)


def _plan_unlock(ws, numbers, reason):
    final = locks.locked(ws)
    free = [n for n in numbers if n not in final]
    if free:
        return Plan("unlock", error=f"{_and(free)} {'is' if len(free) == 1 else 'are'} not final (not locked): "
                                    "nothing to unlock")
    keys = {final[n]["BRGY_KEY"] for n in numbers}
    if len(keys) > 1:
        return Plan("unlock", error="Unlock the precincts of one barangay at a time")
    why = next((w for w in (locks.may_unlock(ws, n, reason) for n in numbers) if w), None)
    if why:
        return Plan("unlock", error=f"{why.rstrip('.')}. Type it after the number: unlock {numbers[0]} the captain "
                                    "showed a new boundary")
    name = final[numbers[0]]["BRGY"]
    it = "it" if len(numbers) == 1 else "they"
    return Plan("unlock", f"Unlock {', '.join(numbers)} ({name}): {it} can be changed again. The reason is kept in the "
                f"lock log: {reason}", command=f"unlock {' '.join(numbers)} {reason}", numbers=numbers,
                reason=reason, key=keys.pop(), brgy=name)


TOUCHES = ("merge", "delete", "renumber", "describe", "checked", "give", "make_blocks", "move_blocks", "vc", "adjust")


def _touched(plan):
    """The precincts a plan changes (give: the receiver; its donors are known once the area is drawn)."""
    a = plan.args
    if plan.action in ("merge", "delete", "checked", "vc", "adjust"):
        return list(a.get("numbers") or [])
    if plan.action == "renumber":
        return [a["src"], a["dst"]]
    if plan.action == "describe":
        return list(a.get("only") or [])
    if plan.action == "give":
        return [a["to"]]
    if plan.action == "move_blocks":                       # street blocks (phase 2): the receiver and the donors
        return [a["to"]] + [d for d in a.get("donors") or [] if d]
    if plan.action == "make_blocks":                       # every precinct of the barangay is rebuilt from blocks
        return [r["prc"] for r in (a.get("preview") or {}).get("precincts") or []]
    return []


def _guard(ws, plan, final=None):
    """A plan that would change a final (locked) precinct cannot be done: plan.error says how to unlock it."""
    if plan is None or not plan.ok or plan.action not in TOUCHES:
        return plan
    final = locks.numbers(ws) if final is None else final
    hit = sorted(set(_touched(plan)) & final)
    if hit:
        plan.error, plan.locked = locks.message(hit), hit
    return plan


# ------------------------------------------------------------------------------------------ plans for the buttons
def _no(prc):
    """A precinct's number, given the number or the precinct itself (a feature)."""
    return _txt(prc["PRC_NO"] if isinstance(prc, QgsFeature) else prc).upper()


def plan_for(ws, action, **args):
    """A ready Plan for one of the panel's buttons: run(ws, plan) then carries it out exactly like a typed command
    (saved at once, one Undo step, the checks run). Nothing changes here; plan.error says why it cannot be done.

    A precinct is given as its number or as the precinct the EO clicked (a feature): a clicked precinct is the one
    changed, even when another precinct has the same number (until 4 Check catches it).

      plan_for(ws, "give", to=prc)                         then run(ws, plan, area=polygon in the layer's CRS)
      plan_for(ws, "give", to=prc, area=polygon)           the same, with what it will look like (plan.preview ...)
      plan_for(ws, "renumber", src=prc, dst="0217A")
      plan_for(ws, "describe", brgy="Linao East")          or numbers=["0215A", ...]
      plan_for(ws, "checked", precincts=[prc, ...], note="", lock=False)   lock=True: then lock them as final
      plan_for(ws, "merge", precincts=[prc, ...], keep=None)
      plan_for(ws, "lock", precincts=[prc, ...], note="")
      plan_for(ws, "unlock", precinct=prc, reason="...")   the reason is required (locks.may_unlock)
      plan_for(ws, "undo")
      plan_for(ws, "redo")                                  Redo (1.5.0-beta2): what Undo took back last
      plan_for(ws, "vc", precinct=prc, vc="LINAO NATIONAL HIGH SCHOOL, ...")   any voting center of the EO's area
      plan_for(ws, "make_blocks", brgy="Linao East")        street blocks (phase 2): _plan_blocks
      plan_for(ws, "stop_blocks", brgy="Linao East")
      plan_for(ws, "move_blocks", block_ids=[12, 13], to=prc)
      plan_for(ws, "adjust", plan=outline.plan_move(point, xy))   Adjust boundary (1.5.0): the engine's plan
                                                           (adjust.py); args["big"]: ask Keep or Undo (decision 2)
    A plan that would change a final (locked) precinct has plan.error (how to unlock it) and plan.locked.
    """
    if action in BLOCK_ACTIONS:                            # street blocks (phase 2)
        return _guard(ws, _plan_blocks(ws, action, **args))   # a final precinct stops them too (#2)
    if action == "adjust":                                 # Adjust boundary (1.5.0)
        return _guard(ws, _plan_adjust(ws, args["plan"]))
    clicked = {}
    if action == "give":
        to = args["to"]
        no = _no(to)
        if not _exists(ws, no):
            return Plan("give", error=f"No precinct {no} in this workspace")
        f = F.find(ws, to)
        plan = Plan("give", f"Give the drawn area to {no} ({_txt(f['BRGY'])}): only land of other precincts of "
                    "its barangay is taken, so no gap and no overlap.", command=f"give area to {no}", to=no,
                    key=P.brgy_key(f), brgy=_txt(f["BRGY"]))
        clicked = {"pick": to} if isinstance(to, QgsFeature) else {}
        if args.get("area") is not None:   # the area is known (an AI area proposal): what it will look like
            try:
                _show_give(ws, plan, F.give_plan(ws, args["area"], to))
            except ValueError as exc:
                return Plan("give", error=str(exc))
    elif action == "renumber":
        plan = _plan_renumber(ws, _no(args["src"]), _no(args["dst"]), [])
        clicked = {"pick": args["src"]} if isinstance(args["src"], QgsFeature) else {}
    elif action == "describe":
        plan = _plan_describe(ws, [_no(n) for n in args.get("numbers") or []], args.get("brgy"), "")
    elif action == "checked":
        prcs = list(args["precincts"])
        plan = _plan_checked(ws, [_no(p) for p in prcs], _txt(args.get("note")), [], lock=args.get("lock", False))
        clicked = {"pick": prcs[0]} if len(prcs) == 1 and isinstance(prcs[0], QgsFeature) else {}
    elif action == "merge":
        nos = [_no(p) for p in args["precincts"]]
        twice = sorted({n for n in nos if nos.count(n) > 1})
        if twice:
            return Plan("merge", error=f"Two of these precincts have the same number ({', '.join(twice)}). Give "
                                       "one of them its own number first (Change number), then merge.")
        plan = _plan_merge(ws, nos, _no(args["keep"]) if args.get("keep") else None, [])
    elif action == "lock":
        plan = _plan_lock(ws, list(dict.fromkeys(_no(p) for p in args["precincts"])), _txt(args.get("note")))
    elif action == "unlock":
        plan = _plan_unlock(ws, [_no(args["precinct"])], _txt(args.get("reason")))
    elif action == "undo":
        return _plan_undo(ws)
    elif action == "redo":
        return _plan_redo(ws)
    elif action == "vc":
        plan = _vc_plan(ws, args["precinct"], args["vc"])
        clicked = {"pick": args["precinct"]} if isinstance(args["precinct"], QgsFeature) else {}
    else:
        raise ValueError(f"Unknown action {action!r}")
    if plan.ok:
        plan.args.update(clicked)
    return _guard(ws, plan)


def _picked(ws, a, default):
    """The precinct the EO clicked, read again after run() saved the pending edits (a piece split off but not saved
    yet gets its lasting id then); `default` (its number) when nothing was clicked or it cannot be found."""
    f = a.get("pick")
    if f is None:
        return default
    g = ws.precincts.getFeature(f.id()) if f.id() >= 0 else QgsFeature()
    if g.isValid() and _no(g) == _no(f):
        return g
    geom = f.geometry()
    return next((c for c in ws.precincts.getFeatures(geom.boundingBox())
                 if _no(c) == _no(f) and c.geometry().isGeosEqual(geom)), default)


# ------------------------------------------------------------------------------------------ run
def _issues(ws, brgy):
    return {(i.severity, i.rule, i.precinct or "", i.message) for i in V.run_checks(ws, coverage_brgy=brgy or "")
            if (i.brgy or "") == brgy}


def _save(lyr, stop=False):
    if not lyr.commitChanges(stop):
        raise RuntimeError(f"Saving failed: {'; '.join(lyr.commitErrors())}")
    lyr.reload()                                           # QGIS 4 + GDAL: make sure the save reaches the file


def _retarget(ws, key, mapping, final=()):
    """Territory descriptions that name a precinct by an old number: use the new one (merge, renumber). A final
    (locked) precinct keeps its text: returns the numbers of those that still name an old number."""
    if not mapping:
        return []
    lyr = ws.precincts
    i = lyr.fields().indexOf("COVERAGE")
    rx = re.compile(r"\bprecinct (" + "|".join(re.escape(k) for k in mapping) + r")\b")
    kept = []
    lyr.beginEditCommand("COMELEC Cagayan QGIS: update territory descriptions")
    for f in lyr.getFeatures():
        if P.brgy_key(f) != key:
            continue
        old = _txt(f["COVERAGE"])
        new = rx.sub(lambda m: f"precinct {mapping[m.group(1)]}", old)
        new = re.sub(r"\b(precinct \w+)(, \1)+\b", r"\1", new)   # "precinct 0215A, precinct 0215A"
        if new != old:
            if _txt(f["PRC_NO"]).upper() in final:
                kept.append(_txt(f["PRC_NO"]).upper())
                continue
            lyr.changeAttributeValue(f.id(), i, new[:254])
    lyr.endEditCommand()
    return sorted(set(kept))


def _kept_note(kept):
    """Said after a merge or renumber when a final precinct's description names the old number (it was not changed)."""
    if not kept:
        return ""
    return (f" {_and(kept)} {'is' if len(kept) == 1 else 'are'} final (locked), so "
            f"{'its territory description still names' if len(kept) == 1 else 'their territory descriptions still name'}"
            " the old number.")


def _undo(ws, force=False):
    """Undo the last command, unless that would change a final (locked) precinct (raises locks.Locked). The locks
    that command made go (logged); those it removed come back."""
    top = S.peek(ws)
    held, no_redo = {}, ""
    if top is not None:
        pv = locks.undo_preview(ws, top["id"])
        if pv["conflicts"]:
            raise locks.Locked(pv["conflicts"], "undo")
        held = locks.followed(ws, top["id"])   # read before the Undo, which clears the saved copy
        if pv["locks"]:
            no_redo = S.WHY_LOCKS              # Redo makes and removes no locks (1.5.0-beta2)
    label = S.undo(ws, force=force, no_redo=no_redo)
    if top is not None:
        locks.undone(ws, top["id"], label, signatures=held)
    return label


QUIET = ("checked", "lock")   # change no shape, number or voters: the checks are not run again


def run(ws, plan, comment_id=None, area=None, source="", new_comment=False):
    """Carry out a parsed command in one step. Returns {"message", "new_issues", "undo_id", "seconds"}.
    `source`: who or what made the change, kept with its undo point for History (snapshots.SOURCES).
    `comment_id`: the comment it answers, closed as done; Undo puts it back as it was (`new_comment`: it was made
    for this change, so Undo removes it).
    A precinct locked as final (locks.py) is never changed: raises locks.Locked (a ValueError), with how to unlock."""
    t0 = time.time()
    if plan is not None and plan.locked:
        raise locks.Locked(plan.locked, "undo" if plan.action == "undo" else "change")
    if plan is None or not plan.ok:
        raise ValueError(plan.error if plan is not None else "Not a quick command")
    if plan.action == "undo":
        label = _undo(ws, force=True)
        nxt = S.peek_redo(ws)
        msg = f"Undone: {label}." + (" Redo puts it back." if nxt and nxt["ok"] else "")
        if comment_id is not None:
            C.resolve(ws, comment_id, msg, "done")
        return {"message": msg, "new_issues": [], "undo_id": None, "seconds": round(time.time() - t0, 2)}
    if plan.action == "redo":   # the step is done again: the message's Undo takes it back again
        label = S.redo(ws)
        msg = f"Redone: {label}."
        if comment_id is not None:
            C.resolve(ws, comment_id, msg, "done")
        return {"message": msg, "new_issues": [], "undo_id": plan.args.get("id"),
                "seconds": round(time.time() - t0, 2)}
    if plan.action in POINT_STEPS:     # one point moved, placed or added, or a form's change: no precinct command
        return POINT_STEPS[plan.action](ws, plan, comment_id, source)
    a = plan.args
    if plan.action == "unlock":
        # a decision with a reason, kept in the lock log - not an Undo step: Lock as final makes it final again. (Were
        # it one, Undo would lock it again before it could take back the change the EO unlocked it for.)
        for n in a["numbers"]:
            locks.unlock(ws, n, a["reason"])
        one = len(a["numbers"]) == 1
        msg = (f"{', '.join(a['numbers'])} {'is' if one else 'are'} unlocked: {'it' if one else 'they'} can be changed "
               f"again. The reason is kept in the lock log. To make {'it' if one else 'them'} final again: right-click "
               "→ Lock as final.")
        if comment_id is not None:
            C.resolve(ws, comment_id, msg, "done")
        return {"message": msg, "new_issues": [], "undo_id": None, "seconds": round(time.time() - t0, 2)}
    final = locks.numbers(ws)
    locks.check(ws, _touched(plan), final=final)          # a plan made before a lock (a button's, a proposal's)
    lyr = ws.precincts
    was_editing = lyr.isEditable()
    on_map = plan.action != "lock"
    # the EO's pending edits in every workspace layer first (voting centers, roads ... too): an unsaved edit is then
    # never newer than this command, so the panel's one Undo reverses the command first
    for other in list(ws.layers.values()):
        try:
            pending = other.isModified()
        except RuntimeError:                               # a layer removed from the project
            continue
        if pending:
            _save(other)
    if "brgy" not in a:                                    # a plan made without its barangay (safety net)
        f = F.find(ws, _picked(ws, a, a.get("to")))
        a["key"], a["brgy"] = P.brgy_key(f), _txt(f["BRGY"])
    before = _issues(ws, a["brgy"]) if plan.action not in QUIET else set()
    sig0 = S.signature(ws, a["key"])
    comment = None
    if comment_id is not None:
        comment = {"id": comment_id, "before": None if new_comment else C.state(ws, comment_id)}
    sid = S.take(ws, a["key"], plan.label, source, comment)
    try:
        if plan.action in BLOCK_ACTIONS:                   # street blocks (phase 2): make, stop using, move
            done = _run_blocks(ws, plan, sid)
        elif plan.action == "adjust":                      # Adjust boundary (1.5.0)
            done = _run_adjust(ws, plan)
        elif plan.action == "delete" and a.get("alone"):   # nothing to join (review4 Low 3)
            F.delete_alone(ws, a["numbers"][0])
            advice = alone_advice(a["numbers"][0], a["brgy"], a["into"], done=True, final=a.get("into_final"),
                                  apart=a.get("apart", True), over=a.get("over", False)) if a.get("into") else ""
            done = f"Deleted {a['numbers'][0]}: {a['left']}." + (f" {advice}" if advice else "")
        elif plan.action in ("merge", "delete"):
            r = F.merge_precincts(ws, a["numbers"], keep=a["keep"])
            surv = r["survivor"]
            kept = _retarget(ws, a["key"], {g: surv for g in r["merged"]}, final)
            F.describe(ws, a["brgy"], only=[surv])
            f = F.find(ws, surv)
            remarks = (f"{_txt(f['REMARKS'])}").replace(F.REWRITE_NOTE, F.REWRITTEN_NOTE)
            lyr.changeAttributeValue(f.id(), lyr.fields().indexOf("REMARKS"), remarks[:254])
            done = (f"Merged {', '.join(r['merged'])} into {surv}: {surv}" +
                    (f"-{r['spin_offs'][-1][-1]}" if r["spin_offs"] else "") +
                    (f", {r['voters']} voters" if r["voters"] is not None else "") +
                    (f", in {r['parts']} pieces" if r["parts"] > 1 else "") + ". Territory description rewritten." +
                    _kept_note(kept))
        elif plan.action == "renumber":
            r = F.change_number(ws, _picked(ws, a, a["src"]), a["dst"])
            swap = {a["src"]: a["dst"], a["dst"]: a["src"]} if r.get("swapped_with") else {a["src"]: a["dst"]}
            kept = _retarget(ws, a["key"], swap, final)
            done = f"{a['src']} is now {a['dst']}" + (f"; {a['dst']} is now {a['src']}" if r.get("swapped_with")
                                                      else "") + "." + _kept_note(kept)
        elif plan.action == "describe":
            out = F.describe(ws, a["brgy"], only=a["only"])
            kept = a.get("kept") or []
            done = (f"Territory description rewritten: {next(iter(out.values()))}" if len(out) == 1 else
                    f"Territory descriptions rewritten for {len(out)} precincts of {a['brgy']}.") + (
                f" {_and(kept)} kept {'its' if len(kept) == 1 else 'theirs'}: final (locked)." if kept else "")
        elif plan.action == "checked":
            for n in ([_picked(ws, a, a["numbers"][0])] if "pick" in a else a["numbers"]):
                F.mark_checked(ws, n, a["note"])
            done = f"{', '.join(a['numbers'])} marked as checked on the ground."
        elif plan.action == "give":
            if area is None:
                raise ValueError("Draw the area first")
            r = F.give_area(ws, area, _picked(ws, a, a["to"]))
            F.describe(ws, a["brgy"], only=[r["to"]] + r["from"])
            done = (f"{r['area_m2']:,} m² moved to {r['to']} from {', '.join(r['from'])}; their territory descriptions "
                    "were rewritten." + (" Note: a precinct is now in more than one piece."
                                         if r["parts"] > 1 or any(v > 1 for v in r["donor_parts"].values()) else ""))
        elif plan.action == "vc":
            f = F.find(ws, _picked(ws, a, a["numbers"][0]))
            if not lyr.isEditable():
                lyr.startEditing()
            lyr.changeAttributeValue(f.id(), lyr.fields().indexOf("VC_NAME"), a["vc"])
            done = f"{a['numbers'][0]} now votes at {a['vc']}." + (
                f" THE MAP AND THE POP NOW DISAGREE: the POP says {a['pop_vc']}." if a.get("pop_differs") else "")
        elif plan.action == "lock":
            done = ""                                      # locked below, once it is saved as it is now
        else:
            raise ValueError(f"Unknown command {plan.action}")
        if on_map:
            _save(lyr, stop=not was_editing)
        if plan.action in ("merge", "delete", "renumber", "vc"):
            P.recompute_totals(ws, save=True)
        if plan.action == "lock" or a.get("lock"):
            for n in a["numbers"]:
                locks.lock(ws, n, a.get("note", ""), step=sid)
            one = len(a["numbers"]) == 1
            done = (done + " " if done else "") + (
                f"{', '.join(a['numbers'])} {'is' if one else 'are'} final (locked): commands, buttons and the AI will "
                f"not change {'it' if one else 'them'}.")
    except Exception:
        if lyr.isModified():
            roll_back(lyr, not was_editing)
        try:
            locks.undone(ws, sid, log_it=False)               # locks made or removed part-way: as they were
            if S.signature(ws, a["key"]) != sig0:
                S.undo(ws, force=True, keep=False)   # a merge saves part-way: put the barangay back as it was
            else:
                S.drop(ws, sid)          # nothing changed: nothing to undo
        except Exception:  # noqa: BLE001 - keep the first error; the saved copy stays for Undo
            pass   # nosec B110
        raise
    S.finish(ws, sid)
    changes = DC.describe(ws, sid) if on_map else ""   # the barangay before (undo point) and now, in words (item 6)
    new = sorted(_issues(ws, a["brgy"]) - before) if plan.action not in QUIET else []
    errors = [n for n in new if n[0].lower().startswith("err")]
    check = ("Check: nothing new." if not new else
             f"Check: {len(new)} new finding(s), {len(errors)} error(s): " + "; ".join(n[3] for n in new[:3]) +
             ("..." if len(new) > 3 else ""))
    msg = (f"{done}{f' Changes: {changes}.' if changes else ''} {check} (Undo reverses it.)" if on_map
           else f"{done} (Undo reverses it.)")
    if comment_id is not None:
        C.resolve(ws, comment_id, done_reply(changes, check) if changes else msg, "done",
                  detail=f"{done}{f' Changes: {changes}.' if changes else ''} {check}")   # the thread keeps it all
    return {"message": msg, "new_issues": new, "undo_id": sid, "seconds": round(time.time() - t0, 2),
            "changes": changes}


def done_reply(changes, check, room=254):
    """A comment's reply once its change is done (item 6, the Change Describer idea): "Done: " and what changed, field
    by field, then the check; at most `room` characters (the reply field): the check goes first, then the end of the
    changes ("...")."""
    text = f"Done: {changes}. {check}"
    if len(text) <= room:
        return text
    text = f"Done: {changes}."
    return text if len(text) <= room else text[:room - 3].rstrip(" ,;") + "..."


def run_text(ws, text, element=None, comment_id=None, source="ai"):
    """The AI's one call: parse and carry out a command (raises ValueError when it is not one, or cannot be done).
    Lock and unlock are the EO's: refused when the AI calls it (source "ai")."""
    plan = parse(ws, text, element)
    if plan is None:
        raise ValueError(f"Not a quick command: {text!r}")
    if source == "ai" and plan.action in ("lock", "unlock"):
        raise ValueError(ONLY_EO)
    return run(ws, plan, comment_id, source=source)


def basis(ws, numbers=(), vc_fids=()):
    """What a proposal stands on (plan #3): the precincts it changes (numbers) and the voting-center points it moves
    (fids), as they are now, hashed, with the time. Kept with the proposal (comments.propose(basis=...)); approve()
    compares it. Locks do not count: a precinct's hash is its data and shape only."""
    nos = sorted({_no(n) for n in numbers if _no(n)})
    found = {n: [] for n in nos}
    for f in ws.precincts.getFeatures():
        no = _txt(f["PRC_NO"]).upper()
        if no in found:
            found[no].append(locks.signature(f))
    vcs = {str(int(fid)): hashlib.sha1(S._point_wkt(ws, fid).encode(), usedforsecurity=False).hexdigest()
           for fid in vc_fids}
    return json.dumps({"at": f"{datetime.datetime.now():%Y-%m-%d %H:%M}",
                       "precincts": {n: sorted(v) for n, v in found.items()}, "voting_centers": vcs})


def _changed_since(ws, row):
    """What changed since the proposal was made (its BASIS): ([precinct numbers], [voting-center names]), and when it
    was made. ([], [], at) when nothing did, or the proposal has no BASIS (one made by an older add-on)."""
    try:
        b = json.loads(row.get("basis") or "")
    except ValueError:
        return [], [], ""
    if not isinstance(b, dict):
        return [], [], ""
    now = json.loads(basis(ws, list(b.get("precincts") or {}), [int(k) for k in b.get("voting_centers") or {}]))
    prcs = sorted(n for n, h in (b.get("precincts") or {}).items() if sorted(h) != now["precincts"].get(n))
    vcs = []
    for fid, h in (b.get("voting_centers") or {}).items():
        if now["voting_centers"].get(fid) != h:
            vl = ws.layers.get("voting_centers")
            f = vl.getFeature(int(fid)) if vl is not None else QgsFeature()
            vcs.append(f"the voting center {_txt(f['VC_NAME']).split(',')[0]}" if f.isValid() and _txt(f["VC_NAME"])
                       else "the voting center")
    return prcs, vcs, _txt(b.get("at"))


def propose(ws, cid, command, plan_text=""):
    """The AI proposes a quick command for the EO's approval; Approve in the panel carries it out at once. The
    precincts it changes are kept as they are now (BASIS): Approve sends it back if they change meanwhile. A command
    that would change a final (locked) precinct is refused (plan.error says so); lock and unlock are the EO's."""
    plan = parse(ws, command)
    if plan is None or not plan.ok:
        raise ValueError(plan.error if plan is not None else f"Not a quick command: {command!r}")
    if plan.action in ("lock", "unlock"):
        raise ValueError(ONLY_EO)
    C.propose(ws, cid, (plan_text + " " if plan_text else "") + plan.summary, command=plan.command,
              basis=basis(ws, _touched(plan)))
    return plan


def approve(ws, cid):
    """The EO approves a proposal: a quick command is carried out now, a proposed area is given (as the panel's give
    does), a proposed voting-center point is moved: each one Undo step, History "Approved AI proposal". Anything
    else, or an area or point that no longer fits the map (changed since), goes back to the AI.
    Out of date (plan #3): when the precincts (or voting center) it changes were changed after it was proposed,
    nothing is done: the comment goes back to the AI (open) with the reason; the result has "out_of_date": True.
    A proposal that would change a final (locked) precinct raises locks.Locked: nothing is done, it stays proposed."""
    row = next((r for r in C.all_comments(ws) if r["id"] == cid), None)
    if row is None:
        raise ValueError(f"No comment {cid} in this workspace")
    prcs, vcs, at = _changed_since(ws, row)
    if prcs or vcs:
        what = _and(prcs + vcs)
        why = (f"Out of date: {what} changed after this proposal" + (f" (made {at})" if at else "")
               + "; it needs a new plan from the AI.")
        C._set(ws, cid, STATUS="open", REPLY=why[:254])
        C._append(ws, cid, "EO", f"Approve refused. {why}", quiet=True)   # the thread: the AI reads why (#5)
        return {"message": f"This proposal was made before {what} {'was' if len(prcs + vcs) == 1 else 'were'} "
                           "changed, so nothing was changed. The comment is open again for a new plan from the AI.",
                "ran": False, "out_of_date": True}
    kind = (row.get("proposal") or {}).get("type")
    if kind in ("area", "point"):
        prop, area = row["proposal"], None
        try:
            if kind == "area":
                area = QgsGeometry.fromWkt(_txt(prop.get("area_wkt")))
                plan = plan_for(ws, "give", to=area_check(ws, area, prop.get("to") or "")["to"])
            else:
                plan = plan_point(ws, prop.get("vc_fid"), QgsGeometry.fromWkt(_txt(prop.get("point_wkt"))))
            if plan.locked:
                raise locks.Locked(plan.locked)
            if not plan.ok:
                raise ValueError(plan.error)
            r = (run(ws, plan, comment_id=cid, area=area, source="approved") if kind == "area" else
                 _move_point(ws, plan, comment_id=cid, source="approved"))
        except locks.Locked as exc:   # the EO decides: unlock first, or reject (it stays proposed)
            raise locks.Locked(exc.numbers, "approve") from None
        except ValueError as exc:   # run() / _move_point() put everything back: the AI looks again
            C.approve(ws, cid)
            return {"message": f"Approved; the AI will apply it. The proposal no longer fits the map as it is now: "
                               f"{str(exc).rstrip('.')}.", "ran": False}
        return {**r, "ran": True}
    if row["command"]:
        plan = parse(ws, row["command"])
        if plan is not None and plan.locked:
            raise locks.Locked(plan.locked, "approve")
        if plan is None or not plan.ok:
            C.approve(ws, cid)
            return {"message": f"Approved; the AI will apply it ({plan.error if plan else 'needs the AI'}).",
                    "ran": False}
        try:
            r = run(ws, plan, comment_id=cid, source="approved")
        except locks.Locked as exc:
            raise locks.Locked(exc.numbers, "approve") from None
        return {**r, "ran": True}
    C.approve(ws, cid)
    return {"message": "Approved: the AI will apply it.", "ran": False}


def undo(ws, force=False):
    """Undo the last command (refused when it would change a final precinct: locks.Locked)."""
    return f"Undone: {_undo(ws, force=force)}."


# ------------------------------------------------------------------------------------------ renumber the whole town
RENUMBER_LABEL = "renumber precincts (Res. 24-0354)"


def renumber_blocked(ws, pop=None):
    """Why Renumber precincts cannot run now in a workspace with a POP (plain words), or None when it can."""
    pop = pop if pop is not None else pop_table.load(ws.gpkg)
    undrawn = P.pop_undrawn(ws, pop) if pop else []
    if not undrawn:
        return None
    nums = pop_table.ranges([P.mother_number(n) for n in undrawn]).split(", ")
    listed = ", ".join(nums[:6]) + (" ..." if len(nums) > 6 else "")
    return (f"This workspace numbers precincts from the POP: each barangay keeps its POP numbers, and a new precinct "
            f"takes the next one of its barangay.\n\nRenumber precincts only once every POP precinct has its "
            f"territory. {len(undrawn)} of them are not drawn yet: {listed}. Renumbering now would give the drawn "
            "precincts numbers that the POP gives to the precincts still to draw.\n\n"
            f"A precinct whose territory was deleted (its land is now part of other precincts) still has its voters "
            f"in the POP: merge it into the precinct that took its land, e.g. type merge {undrawn[0]} into <that "
            "precinct>. Its voters then join that precinct, and Renumber can go on.")


def renumber_all(ws, plan=None, source="button"):
    """Renumber precincts (Min. Res. No. 24-0354) in a workspace with a POP: the map's numbers AND the POP kept in
    the workspace, so the two still match. Saved at once, one Undo step: the whole town (every precinct and the
    POP table) is saved for Undo first, and Undo puts both back. Merged-away numbers leave the POP table (no precinct
    may then sit on a number still marked merged). `plan`: the one the EO saw in the preview; the numbering is
    worked out again after pending edits are saved, and must be the same. Refused (ValueError) while POP precincts
    are still to draw. Returns {"changed", "merged_dropped", "message", "undo_id"}."""
    pop = pop_table.load(ws.gpkg)
    why = renumber_blocked(ws, pop)
    if why:
        raise ValueError(why)
    lyr = ws.precincts
    was_editing = lyr.isEditable()
    for other in list(ws.layers.values()):   # pending edits first, as for every command: Undo then takes back this
        try:
            pending = other.isModified()
        except RuntimeError:                  # a layer removed from the project
            continue
        if pending:
            _save(other)
    fresh = P.propose_renumbering(ws)         # saving gives new precincts their lasting ids: plan on those
    if plan is not None and [(r["old"], r["new"], r["new_spin"]) for r in plan] != \
            [(r["old"], r["new"], r["new_spin"]) for r in fresh]:
        raise ValueError("The precincts changed since the preview. Press Renumber precincts again.")
    rows = [dict(r) for r in pop.rows.values()]
    new_rows = P.renumbered_pop(rows, fresh)
    changed = sum(1 for r in fresh if r["changed"])
    dropped = sorted(r["PRC_NO"] for r in rows if r.get("MERGED_INTO"))
    if not changed and not dropped:
        return {"changed": 0, "merged_dropped": [], "undo_id": None,
                "message": "Nothing to renumber: the numbers already follow the barangay order."}
    sig0 = S.signature(ws, S.TOWN)
    from . import pop_import
    from . import workspace as W
    record0 = pop_import.record_of(W.read_meta(ws.gpkg))   # the record its Undo puts back (review4 Low 7)
    sid = S.take(ws, S.TOWN, RENUMBER_LABEL, source)
    try:
        P.apply_renumbering(ws, fresh)
        _save(lyr, stop=not was_editing)
        pop_table.store(ws.gpkg, new_rows)
    except Exception:
        if lyr.isModified():
            roll_back(lyr, not was_editing)
        try:
            if S.signature(ws, S.TOWN) != sig0:
                S.undo(ws, force=True, keep=False)   # saved part-way: put the town (and its POP) back as it was
            else:
                S.drop(ws, sid)                      # nothing changed: nothing to undo
        except Exception:  # noqa: BLE001 - keep the first error; the saved copy stays for Undo
            pass   # nosec B110
        raise
    S.finish(ws, sid)
    try:   # provenance only: the renumbered POP is still the file's, so step 3 keeps its name (review4 Low 7)
        pop_import.follow_merge(ws.gpkg, pop, still_to_draw=set(P.pop_undrawn(ws)))
        S.add_part(ws, sid, "pop_record", record0)
    except Exception as exc:  # noqa: BLE001 - never fails a renumbering
        log_warning(f"The record of the POP's file could not follow the new numbers: {exc}")
    msg = (f"{changed} precincts renumbered and saved. The POP kept in the workspace follows the new numbers"
           if changed else "No precinct number changed. The POP kept in the workspace was saved")
    if dropped:
        msg += (f"; {len(dropped)} merged-away number{'s' if len(dropped) != 1 else ''} "
                f"({', '.join(dropped[:5])}{' ...' if len(dropped) > 5 else ''}) left it, as consecutive numbers "
                "leave no gaps")
    return {"changed": changed, "merged_dropped": dropped, "undo_id": sid,
            "message": msg + ". (Undo reverses it.)"}


IMPORT_LABEL = "import POP"


IMPORT_CHANGED = "The map changed since you looked at the preview. Press Import POP again."


def renumbered_stop(names):
    """The refusal when a POP looks renumbered and the EO has not confirmed the update (question 9, 8 December)."""
    from . import pop_import
    return pop_import.renumbered_stop(names)


def import_pop(ws, path, mapping, set_order=True, source="button", plan=None, renumbered_ok=False,
               partial_ok=False, older_ok=False):
    """Import POP (pop_import.plan_import, then apply_plan) as one Undo step: the whole town (every precinct, the POP
    table and the barangays' order in the POP) is saved for Undo first, as Renumber does, and Undo puts all of it
    back. The POP wins everywhere (the owner's decision of 8 December): a final (locked) precinct takes the POP's values
    too, and its lock follows (locks.follow), so 4 Check does not call that a change by hand; Undo puts the lock back.
    The update is worked out first, on the map as it is, unsaved edits included, and nothing is written, not even
    those edits, when it is refused or there is nothing to update (then only the information table may record the
    file, below: "recorded" says it did):
    - the file has a FIX FIRST problem, or is another town's POP (plan_import refuses it: pop_import.PopRefused);
    - `plan`, the preview the EO saw, is not what the update would do now (IMPORT_CHANGED);
    - the POP looks renumbered and the EO did not confirm it (renumbered_ok; question 9: renumbered_stop);
    - the POP has no rows for barangays that have drawn precincts, and the EO did not confirm it (partial_ok; the
      owner's decision of 8 December, afternoon: pop_import.partial_stop);
    - the POP is older than the one the map has, and the EO did not confirm it (older_ok, 1.4.0:
      pop_import.older_stop). It is asked even when nothing else would change: the maps would print the older date.
      The window asks each of these questions with Cancel as its default, before anything is written;
    - nothing would change ("undo_id" None, no Undo step).
    Its Undo puts back the information table's POP record from before it, with the POP table (pop_import.
    put_back_record): step 3 names the earlier file again, and numbers new against the POP before that stay new
    (review4 Low 7).
    Then pending edits are saved (so Undo takes back this import, not them), the update is worked out again (new
    precincts get their fids when saved) and must still be the same. After an import, the workspace's information table
    records the file (_record_file: pop_file, pop_sha256, pop_loaded_at, pop_digest; trusted while it lists the stored
    table's digest, pop_import.trusted; a merge adds its own). With nothing to update the stored POP is the file's, so
    the table records it too when it does not already (after Undo of a later update, beta9 round 3), and the stored
    rows take the date it states. Returns the report, with "undo_id"."""
    from . import pop_import
    lyr = ws.precincts
    was_editing = lyr.isEditable()
    fresh = pop_import.plan_import(ws, path, mapping, set_order=set_order)   # refuses a bad file or another town's
    if plan is not None and plan.get("digest") != fresh["digest"]:
        raise pop_import.PopRefused(IMPORT_CHANGED)
    if fresh["older"] and not older_ok:
        raise pop_import.PopRefused(pop_import.older_stop(fresh["older"]))
    if fresh["nothing"]:
        rep = dict(fresh["report"])
        rep["undo_id"] = None
        rep["recorded"] = _record_file(ws, path, only_if_new=True, new=fresh["pop_new"],   # the stored POP is this
                                       waiting=fresh.get("waiting"))
        try:                                             # file's (after Undo of a later update): step 3 names it
            pop_table.set_dates(ws.gpkg, fresh["records"])   # 1.4.0: each row's POP_DATE is this file's too
        except Exception as exc:  # noqa: BLE001 - provenance only, as _record_file: the stored POP itself stays
            log_warning(f"The stored POP's date could not be updated: {exc}")
        return rep
    if fresh["renumbered"] and not renumbered_ok:
        raise pop_import.PopRefused(renumbered_stop(fresh["renumbered"]))
    if fresh["partial"] and not partial_ok:
        raise pop_import.PopRefused(pop_import.partial_stop(fresh["partial"]))
    pending = []
    for other in list(ws.layers.values()):
        try:
            if other.isModified():
                pending.append(other)
        except RuntimeError:
            continue
    if pending:
        for other in pending:   # pending edits first: Undo then takes back this import, not them
            _save(other)
        again = pop_import.plan_import(ws, path, mapping, set_order=set_order)
        if again["digest"] != fresh["digest"]:
            raise pop_import.PopRefused(IMPORT_CHANGED)
        fresh = again
    held = locks.as_locked(ws, fresh["resign"])   # the final precincts it changes; those as locked: the lock follows
    from . import workspace as W
    rep_point = _restore_point_before_update(ws)
    record0 = pop_import.record_of(W.read_meta(ws.gpkg))   # the record its Undo puts back (review4 Low 7)
    sig0 = S.signature(ws, S.TOWN)
    pop0 = [dict(r) for r in pop_table.load(ws.gpkg).rows.values()]
    order0 = S._order(ws)
    sid = S.take(ws, S.TOWN, IMPORT_LABEL, source, lock_signatures=held)
    try:
        rep = pop_import.apply_plan(ws, fresh)
        for layer in (lyr, ws.barangays):
            if layer.isModified():
                _save(layer, stop=not was_editing if layer is lyr else False)
        P.recompute_totals(ws, save=True)
        rep["history"] = pop_import.apply_history(ws, fresh)   # 1.4.0: the POP's own history (EBAD's columns)
        if held:   # the locks follow; the update's Undo step keeps how it left each final precinct
            after = locks.follow(ws, held)
            S.add_part(ws, sid, "lock_signatures", {no: dict(h, after=after.get(no, "")) for no, h in held.items()})
    except Exception:
        if lyr.isModified():
            roll_back(lyr, not was_editing)
        if ws.barangays.isModified():
            roll_back(ws.barangays, False)       # the order not yet saved (the layer stays as it was: editing or not)
        try:
            locks.put_back_signatures(ws, held)
            if S.signature(ws, S.TOWN) != sig0 or S._order(ws) != order0 or \
                    [dict(r) for r in pop_table.load(ws.gpkg).rows.values()] != pop0:
                S.undo(ws, force=True, keep=False)   # saved part-way: the town, its POP and the order as they were
            else:
                S.drop(ws, sid)
        except Exception:  # noqa: BLE001 - keep the first error; the saved copy stays for Undo
            pass   # nosec B110
        raise
    S.finish(ws, sid)
    S.add_part(ws, sid, "pop_record", record0)   # Undo: the earlier file is named again, its new numbers still new
    rep["undo_id"] = sid
    rep["restore_point"] = rep_point
    rep["locks_followed"] = sorted(no for no, h in held.items() if h["follow"])
    _record_file(ws, path, new=fresh["pop_new"], waiting=fresh.get("waiting"))
    return rep


def _restore_point_before_update(ws):
    """EO mode (1.4.0): "a restore point is saved, and then the map is updated": a copy of the map file before a POP
    update (snapshots.take_restore_point). A copy that cannot be made never stops the update (its Undo step still holds
    the town): the EO is told. Returns the copy's path, or None (full mode, or no copy)."""
    from . import eo_mode
    if eo_mode.is_full():
        return None
    try:
        return S.take_restore_point(ws, "before the POP update")
    except Exception as exc:  # noqa: BLE001 - the update goes on
        eo_mode.notify(f"No restore point could be made before the POP update ({exc}). Undo can still take the update "
                       "back. Check that the disk is not full.")
        return None


def _record_file(ws, path, only_if_new=False, new=(), waiting=None):
    """The information table records that the stored POP is this file's (pop_file, pop_sha256, pop_loaded_at,
    pop_digest), so step 3 names it, and which POP precincts to draw are new against the earlier POP (pop_new: the
    plan's "pop_new"; Needs your attention gives only those the amendment's hint). Provenance only: a workspace that
    cannot take it still has its POP.
    only_if_new (nothing to update): written only when the table does not already name this file for the stored POP,
    e.g. after Undo of a later update; the same file imported twice changes nothing, its date included. Returns True
    when it wrote the record. waiting (1.4.0, mixed POP): the plan's barangays that wait for a corrected POP
    (pop_waiting)."""
    from . import pop_import
    from . import workspace as W
    try:
        pop, sha = pop_table.load(ws.gpkg), pop_import.file_sha256(path)
        if only_if_new and pop_import.names_file(W.read_meta(ws.gpkg), pop, path):
            return False
        from . import pop_check
        W.write_meta(ws.gpkg, pop_file=os.path.basename(path), pop_sha256=sha,
                     pop_loaded_at=datetime.datetime.now().isoformat(timespec="seconds"),
                     pop_digest=pop_import.table_digest(pop), pop_new=" ".join(new or ()),
                     pop_date=pop_check.pop_date(path)["date"] or "",   # 1.4.0: the date the maps print
                     pop_waiting=pop_import.waiting_record(waiting))     # 1.4.0: the barangays that wait
        return True
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------------------------------------ the AI's areas and points
OUTSIDE_M2, OUTSIDE_SHARE = 25.0, 0.05   # an area may overshoot its barangay by this much (drawn along a boundary)
TOUCH_M = 1.0                            # ... and must come this close to the precinct that receives it
KEEP_M2 = 25.0                           # a precinct left with less land than this is emptied: that is a merge
DIRECTIONS = {"N": "north", "NE": "north-east", "E": "east", "SE": "south-east", "S": "south", "SW": "south-west",
              "W": "west", "NW": "north-west"}


def _metric(ws, g):
    g = QgsGeometry(g)
    g.transform(F._metric(ws))
    return g


def _barangay(ws, key=None, at=None):
    """The barangay with this key, or the one that contains the point `at` (None when there is none)."""
    for b in ws.barangays.getFeatures():
        if (key is not None and P.brgy_key(b) == key) or (at is not None and b.geometry().contains(at)):
            return b
    return None


def _mother(ws, prc):
    """'216A', '0216a', 216, '0216B' (a spin-off: its mother) -> '0216A'; anything else as written."""
    nums = _numbers(ws, _no(prc))
    return nums[0][1] if nums else _no(prc)


def area_check(ws, area, to, scope=None):
    """Can `area` (a polygon in the layer's CRS) be given to precinct `to`? The checks of an AI area proposal, and of
    its Approve; nothing changes. The area must lie in the barangay of `to` (and in `scope`, the names of the
    barangays the comment is about, when given), touch `to`, and take land of at least one other precinct of that
    barangay without emptying any (that is a merge), and none of them may be final (locked). Returns {"to", "brgy",
    "key", "from", "taken": {prc: m2}, "area_m2"}; raises ValueError with the reason (locks.Locked for a final one)."""
    if area is None or area.isNull() or area.isEmpty() or area.type() != QgsWkbTypes.GeometryType.PolygonGeometry:
        raise ValueError("The area must be a polygon (WKT POLYGON or MULTIPOLYGON, in the layer's coordinates)")
    area = F._polygons(area.makeValid())
    if area.isEmpty():
        raise ValueError("The area is not a valid polygon")
    no = _mother(ws, to)
    if not no:
        raise ValueError("Which precinct receives the area? Give its number, e.g. 0217A")
    if not _exists(ws, no):
        raise ValueError(f"No precinct {no} in this workspace")
    target = F.find(ws, no)
    key, name = P.brgy_key(target), _txt(target["BRGY"])
    if scope and name not in scope:
        raise ValueError(f"{no} is a precinct of {name}, not of {' or '.join(sorted(scope))} (the barangay of this "
                         "comment): a comment changes its own barangay only")
    b = _barangay(ws, key=key)
    if b is not None:
        size = F._m2(ws, area)
        rest = F._polygons(area.difference(b.geometry()).makeValid())
        outside = F._m2(ws, rest) if not rest.isEmpty() else 0.0
        if outside > max(OUTSIDE_M2, OUTSIDE_SHARE * size):
            raise ValueError(f"{outside:,.0f} m² of the area lies outside {name}: draw it inside the barangay. A "
                             "precinct takes land of its own barangay only; moving a barangay boundary needs its "
                             "technical description or a plebiscite (RA 7160)")
    gap = _metric(ws, area).distance(_metric(ws, target.geometry()))
    if gap > TOUCH_M:
        raise ValueError(f"The area does not touch {no} (it is {gap:,.0f} m away): {no} would be in two pieces. "
                         f"Draw the area against the boundary of {no}")
    taken = {}
    for f in ws.precincts.getFeatures(area.boundingBox()):
        if f.id() == target.id() or P.brgy_key(f) != key or not f.geometry().intersects(area):
            continue
        piece = F._polygons(f.geometry().intersection(area).makeValid())
        m2 = F._m2(ws, piece) if not piece.isEmpty() else 0.0
        if m2 < 1.0:
            continue
        prc = _txt(f["PRC_NO"])
        rest = F._polygons(f.geometry().difference(area).makeValid())
        if rest.isEmpty() or F._m2(ws, rest) < KEEP_M2:
            raise ValueError(f"That would leave {prc} with no territory: propose a merge instead (merge {prc} into "
                             f"{no})")
        taken[prc] = taken.get(prc, 0.0) + m2
    if not taken:
        raise ValueError(f"The area does not cover land of any other precinct of {name}: nothing would move to {no}")
    locks.check(ws, [no] + list(taken))     # the receiver and every precinct that gives land: none may be final
    return {"to": no, "brgy": name, "key": key, "from": sorted(taken),
            "taken": {p: round(m) for p, m in sorted(taken.items())}, "area_m2": round(sum(taken.values()))}


def point_check(ws, vc_fid, point):
    """Can voting center `vc_fid` (its feature id) move to `point` (layer CRS)? The new place must be in the barangay
    the voting center is in now, or in a barangay whose precincts vote there (by name), and at least 1 m from where
    it is. Nothing changes. Returns {"fid", "name", "short", "label", "brgy", "key", "moved_m", "direction",
    "point_wkt"}; raises ValueError with the reason."""
    vl = ws.layers.get("voting_centers")
    try:
        fid = int(vc_fid)
    except (TypeError, ValueError):
        raise ValueError(f"{vc_fid!r} is not a voting center: give its feature id (a whole number)") from None
    f = vl.getFeature(fid) if vl is not None else QgsFeature()
    if not f.isValid():
        raise ValueError(f"No voting center {fid} in this workspace (it may have been deleted)")
    if (point is None or point.isNull() or point.isEmpty() or point.type() != QgsWkbTypes.GeometryType.PointGeometry
            or (point.isMultipart() and len(point.asMultiPoint()) != 1)):
        raise ValueError("The new place must be one point (WKT POINT, in the layer's coordinates)")
    p = QgsGeometry.fromPointXY(point.asMultiPoint()[0] if point.isMultipart() else point.asPoint())
    name = _txt(f["VC_NAME"])
    short = name.split(",")[0].strip() or f"number {fid}"
    allowed = {}
    here = _barangay(ws, at=f.geometry()) if f.hasGeometry() else None
    if here is not None:
        allowed[P.brgy_key(here)] = _txt(here["BRGY"])
    if name:
        for g in ws.precincts.getFeatures():
            if _txt(g["VC_NAME"]).upper() == name.upper():
                allowed.setdefault(P.brgy_key(g), _txt(g["BRGY"]))
    dest = _barangay(ws, at=p)
    if dest is None:
        raise ValueError("The new place is outside the barangays of this city/municipality")
    if allowed and P.brgy_key(dest) not in allowed:
        names = " or ".join(sorted(set(allowed.values())))
        raise ValueError(f"The new place is in {_txt(dest['BRGY'])}: the voting center {short} stays in {names} (its "
                         "barangay, or the barangay of the precincts that vote there)")
    moved, direction = 0.0, ""
    if f.hasGeometry():
        a, b = _metric(ws, f.geometry()), _metric(ws, p)
        moved = a.distance(b)
        if moved < 1.0:
            raise ValueError(f"The new place is where {short} already is (less than 1 m away)")
        direction = DIRECTIONS[F._dir(a.asPoint(), b.asPoint())]
    return {"fid": fid, "name": name, "short": short, "label": f"move voting center {short}",
            "brgy": _txt(dest["BRGY"]), "key": P.brgy_key(dest), "moved_m": round(moved, 1), "direction": direction,
            "point_wkt": p.asWkt(9)}


def plan_point(ws, vc_fid, point):
    """A ready plan to move a voting center to `point` (an approved AI point proposal): _move_point(ws, plan) does it
    as one Undo step. plan.error says why it cannot be done."""
    try:
        i = point_check(ws, vc_fid, point)
    except ValueError as exc:
        return Plan("move_vc", error=str(exc))
    return Plan("move_vc", f"Move the voting center {i['short']} {i['moved_m']:,.0f} m {i['direction']}, inside "
                f"{i['brgy']}. Its precincts keep it as their voting center.", command=i["label"], vc_fid=i["fid"],
                point_wkt=i["point_wkt"], short=i["short"], moved_m=i["moved_m"], direction=i["direction"],
                key=i["key"], brgy=i["brgy"])


def _move_vc(ws, a):
    """Move one voting center's point and save it (the voting-center layer is left as it was: editing or not)."""
    vl = ws.voting_centers
    was = vl.isEditable()
    if not was and not vl.startEditing():
        raise RuntimeError("The voting centers layer cannot be edited (read-only file?)")
    try:
        vl.beginEditCommand(f"COMELEC Cagayan QGIS: move voting center {a['short']}")
        ok = vl.changeGeometry(a["vc_fid"], QgsGeometry.fromWkt(a["point_wkt"]))
        vl.endEditCommand()
        if not ok:
            raise ValueError(f"The voting center {a['short']} could not be moved (was it deleted?)")
        _save(vl, stop=not was)
    except Exception:
        if vl.isEditable() and (vl.isModified() or not was):
            roll_back(vl, not was)
        raise
    return f"Voting center {a['short']} moved {a['moved_m']:,.0f} m {a['direction']}."

def _move_point(ws, plan, comment_id=None, source="approved"):
    """Carry out a plan_point() plan in one step, as run() does a command: the EO's pending edits are saved first, the
    undo point holds the barangay and the voting center's point, the point moves and is saved, the checks run, and
    the comment (if any) is closed with what was done. Returns what run() returns."""
    t0 = time.time()
    if plan is None or not plan.ok:
        raise ValueError(plan.error if plan is not None else "Nothing to move")
    a = plan.args
    b = _begin(ws, a["key"], a["brgy"], vc_fids=[a["vc_fid"]], comment_id=comment_id)
    return _step(ws, b, plan.label, lambda: _move_vc(ws, a), source, t0=t0)


# ------------------------------------------------------------------------------------------ one point, or a form
# (1.5.0-beta2, "every icon saves at once": docs/panel-redesign/build-plan.md). Moving a voting center, placing one
# of the POP's, adding a sitio / purok, and what the EO types in a form: each is one Undo step, saved at once.
def _begin(ws, key, brgy, vc_fids=(), place_fids=(), comment_id=None):
    """Before such a step: the EO's pending edits in every workspace layer are saved (an unsaved edit is never newer
    than the step), then the barangay as it is: its copy for Undo, its findings, its signature."""
    for other in list(ws.layers.values()):
        try:
            pending = other.isModified()
        except RuntimeError:                               # a layer removed from the project
            continue
        if pending:
            _save(other)
    comment = {"id": comment_id, "before": C.state(ws, comment_id)} if comment_id is not None else None
    vcs, places = list(vc_fids), list(place_fids)
    return {"key": key, "brgy": brgy, "vcs": vcs, "places": places, "comment_id": comment_id,
            "issues": _issues(ws, brgy), "sig": S.signature(ws, key, vcs, places),
            "copy": S.copy_before(ws, key, comment, vcs, None, places)}


def _step(ws, b, label, do, source="", role=None, t0=None):
    """One step begun with _begin(): do() makes and saves the change and returns its sentence; the checks run; the
    comment (if any) is closed with what was done. `role`: do() adds a point to that layer (a placed voting center,
    an added sitio): Undo takes it off again. A step that fails is put back as it was. Returns what run() returns."""
    t0 = time.time() if t0 is None else t0
    lyr = ws.layers.get(role) if role else None
    ids = set(lyr.allFeatureIds()) if lyr is not None else set()

    def added():
        return [{"fid": i, "absent": True} for i in sorted(set(lyr.allFeatureIds()) - ids)] if lyr is not None else []
    sid = S.take(ws, b["key"], label, source, before=b["copy"])
    try:
        done = do()
        if added():
            S.add_part(ws, sid, role, added())
    except Exception:
        try:
            if added():
                S.add_part(ws, sid, role, added())
            if added() or S.signature(ws, b["key"], b["vcs"], b["places"]) != b["sig"]:
                S.undo(ws, force=True, keep=False)         # saved part-way: put it back as it was
            else:
                S.drop(ws, sid)                            # nothing changed: nothing to undo
        except Exception:  # noqa: BLE001 - keep the first error; the saved copy stays for Undo
            pass   # nosec B110
        raise
    S.finish(ws, sid)
    new = sorted(_issues(ws, b["brgy"]) - b["issues"])
    errors = [n for n in new if n[0].lower().startswith("err")]
    check = ("Check: nothing new." if not new else
             f"Check: {len(new)} new finding(s), {len(errors)} error(s): " + "; ".join(n[3] for n in new[:3]) +
             ("..." if len(new) > 3 else ""))
    msg = f"{done} {check} (Undo reverses it.)"
    if b["comment_id"] is not None:
        C.resolve(ws, b["comment_id"], msg, "done")
    return {"message": msg, "new_issues": new, "undo_id": sid, "seconds": round(time.time() - t0, 2)}


def plan_place(ws, name, point):
    """A ready plan to put the POP's voting center `name`, which has no point yet, at `point` (a QgsPointXY in the
    layer's CRS): run(ws, plan) does it as one Undo step (Undo takes it off the map). plan.error says why not."""
    try:
        pop_name, b = VCS.check_place(ws, name, point)
    except ValueError as exc:
        return Plan("place_vc", error=str(exc))
    return Plan("place_vc", f"Place the voting center {pop_name} in {_txt(b['BRGY'])}.",
                command=f"place voting center {pop_name.split(',')[0].strip()}", name=pop_name,
                point_wkt=QgsGeometry.fromPointXY(point).asWkt(9), key=P.brgy_key(b), brgy=_txt(b["BRGY"]))


def _place_point(ws, plan, comment_id=None, source=""):
    a = plan.args
    b = _begin(ws, a["key"], a["brgy"], comment_id=comment_id)

    def do():
        VCS.place(ws, a["name"], QgsGeometry.fromWkt(a["point_wkt"]).asPoint())
        P.recompute_totals(ws, save=True)                  # its own counts: the precincts that vote there
        return f"{a['name']} placed. Move a voting center moves it again."
    return _step(ws, b, plan.label, do, source, role="voting_centers")


def plan_add_place(ws, name, kind, point):
    """A ready plan to add a sitio / purok (or zone, subdivision, landmark: schema.PLACE_TYPES) named `name` at `point`
    (a QgsPointXY in the layer's CRS): run(ws, plan) does it as one Undo step. plan.error says why not."""
    from . import schema
    name, kind = _txt(name), _txt(kind)
    g = QgsGeometry.fromPointXY(point)
    b = _barangay(ws, at=g)
    if not name:
        return Plan("add_place", error="Type the name of the sitio or purok")
    if kind not in schema.PLACE_TYPES:
        return Plan("add_place", error=f"{kind or 'Nothing'} is not a type of place: choose one of the list")
    if b is None:
        return Plan("add_place", error="That place is outside the town's barangays: click inside the area")
    return Plan("add_place", f"Add {name} ({kind}) in {_txt(b['BRGY'])}.", command=f"add {kind.split(' /')[0].lower()} "
                f"{name}", name=name, kind=kind, point_wkt=g.asWkt(9), key=P.brgy_key(b), brgy=_txt(b["BRGY"]),
                b_fid=b.id())


def _add_place(ws, a):
    """Add one sitio / purok and save it (the layer is left as it was: editing or not)."""
    lyr = ws.layers["places"]
    was = lyr.isEditable()
    if not was and not lyr.startEditing():
        raise RuntimeError("The sitios / puroks layer cannot be edited (read-only file?)")
    b = ws.barangays.getFeature(a["b_fid"])
    f = QgsFeature(lyr.fields())
    for k in ("BRGY", "BRGY_CODE"):
        if lyr.fields().indexOf(k) >= 0 and b.isValid() and b.fields().indexOf(k) >= 0:
            f[k] = b[k]
    f["NAME"], f["TYPE"] = a["name"], a["kind"]
    f.setGeometry(QgsGeometry.fromWkt(a["point_wkt"]))
    try:
        lyr.beginEditCommand(f"COMELEC Cagayan QGIS: add {a['name']}")
        ok = lyr.addFeature(f)
        lyr.endEditCommand()
        if not ok:
            raise RuntimeError(f"{a['name']} could not be added")
        _save(lyr, stop=not was)
    except Exception:
        if lyr.isEditable() and (lyr.isModified() or not was):
            roll_back(lyr, not was)
        raise
    return f"{a['name']} ({a['kind']}) added in {a['brgy']}."


def _add_place_point(ws, plan, comment_id=None, source=""):
    a = plan.args
    b = _begin(ws, a["key"], a["brgy"], comment_id=comment_id)
    return _step(ws, b, plan.label, lambda: _add_place(ws, a), source, role="places")


def _lasting(lyr, f):
    """`f` once its layer is saved: a point drawn with QGIS's own tool and not saved yet gets its lasting id then."""
    if f.id() >= 0:
        return f
    had, row = set(lyr.allFeatureIds()), S._row(f)
    _save(lyr)
    new = [lyr.getFeature(i) for i in set(lyr.allFeatureIds()) - had]
    found = next((g for g in new if S._row(g) == row), None) or (new[0] if len(new) == 1 else None)
    if found is None:
        raise ValueError("That point was only just saved. Open its form again.")
    return found


def form_begin(ws, role, f):
    """EO mode, before the form of `f` opens (role "precincts": a precinct; "places": a sitio or purok): the pending
    edits are saved and the barangay is copied. Nothing is written for Undo yet: a form closed without a change leaves
    what can be redone as it was. Returns the step for form_changed() and run(ws, Plan("form", step=...)); its "fid" is
    the feature to open the form on (a point not saved yet has a new id now)."""
    f = _lasting(ws.layers[role], f)
    key = P.brgy_key(f)
    if role == "places" and f.hasGeometry():               # an older sitio may have no barangay in its fields
        b = _barangay(ws, at=f.geometry())
        key = P.brgy_key(b) if b is not None and not key else key
    b = _barangay(ws, key=key)
    name = _txt(f["PRC_NO"]).upper() if role == "precincts" else _txt(f["NAME"])
    step = _begin(ws, key, _txt(b["BRGY"]) if b is not None else key, place_fids=[f.id()] if role == "places" else ())
    step.update(role=role, fid=f.id(), name=name, kind=_txt(f["TYPE"]) if role == "places" else "precinct",
                was={n: S._plain(f[n]) for n in f.fields().names()})
    return step


def form_changed(ws, step):
    """Did the form change anything? (its edit waits in the layer: form_begin saved the others)"""
    return bool(ws.layers[step["role"]].isModified())


def _form_done(ws, plan, comment_id=None, source=""):
    """The form closed with a change: saved as one Undo step (Plan("form", step=form_begin()'s)). A final (locked)
    precinct is put back as it was: raises locks.Locked, with how to unlock."""
    step = plan.args["step"]
    lyr, role = ws.layers[step["role"]], step["role"]
    f = lyr.getFeature(step["fid"])
    now = {n: S._plain(f[n]) for n in f.fields().names()} if f.isValid() else {}
    changed = sorted(k for k in now if now.get(k) != step["was"].get(k) and k.lower() != "fid")
    if role == "precincts":
        try:
            locks.check(ws, [step["name"]])
        except locks.Locked:
            roll_back(lyr, False)
            raise
    if role == "precincts" and changed == ["COVERAGE"]:
        label, done = f"edit the territory of {step['name']}", f"The territory of {step['name']} is saved."
    else:
        what = f"{step['kind'].lower()} {step['name']}".strip() if role == "places" else step["name"]
        what = what or "this point"
        label, done = f"edit {what}'s form", f"The changes to {what} are saved."

    def do():
        try:
            _save(lyr)                                     # the precincts layer stays editable: the tool in use goes on
        except Exception:
            roll_back(lyr, False)
            raise
        return done
    return _step(ws, step, label, do, source)


POINT_STEPS = {"move_vc": _move_point, "place_vc": _place_point, "add_place": _add_place_point, "form": _form_done}


# ------------------------------------------------------------------------------------------ street blocks (phase 2)
# A barangay built from street blocks (blocks.py): make them, stop using them, move blocks (the drag tool, #7). Each is
# a plan like the others: run() saves the barangay (its precincts AND blocks) for Undo, does it, saves, checks.
BLOCK_ACTIONS = ("make_blocks", "stop_blocks", "move_blocks")


def _pct(v):
    return f"{v:+.1f} %".replace("+0.0 %", "0.0 %").replace("-0.0 %", "0.0 %")


def _plan_blocks(ws, action, **args):
    from collections import Counter

    from . import blocks as B
    if action == "move_blocks":
        to = args.get("to")
        no = _no(to) if to is not None else ""
        if not no or not _exists(ws, no):
            return Plan(action, error=f"No precinct {no or '(none given)'} in this workspace")
        f = F.find(ws, to)
        key, name = P.brgy_key(f), _txt(f["BRGY"])
        if not B.uses_blocks(ws, key):
            return Plan(action, error=f"{name} does not use street blocks: make them first (Barangay group, Make "
                                      "street blocks for this barangay)")
        try:
            ids = sorted({int(i) for i in args.get("block_ids") or []})
        except (TypeError, ValueError):
            return Plan(action, error="Give the street blocks by their numbers (whole numbers)")
        feats = {int(b["BLOCK_ID"]): b for b in B._feats(ws, key, geometry=False) if _txt(b["BLOCK_ID"])}
        missing = [i for i in ids if i not in feats]
        if not ids or missing:
            return Plan(action, error=f"No street block {', '.join(map(str, missing))} in {name}" if missing else
                        "Which street blocks? Give their numbers")
        moving = [i for i in ids if _no(feats[i]["PRC_NO"]) != no]
        if not moving:
            return Plan(action, error=f"{'That street block is' if len(ids) == 1 else 'Those street blocks are'} in "
                                      f"{no} already")
        donors = sorted({_no(feats[i]["PRC_NO"]) for i in moving})
        left = Counter(_no(b["PRC_NO"]) for b in feats.values())
        for i in moving:
            left[_no(feats[i]["PRC_NO"])] -= 1
        empty = [d for d in donors if d and left[d] <= 0]
        if empty:
            return Plan(action, error=f"That would leave {empty[0]} with no street blocks: use Merge precincts instead")
        n = len(moving)
        plan = Plan(action, f"Move {n} street block{'s' if n > 1 else ''} to {no} ({name}) from "
                    f"{', '.join(d for d in donors if d) or 'no precinct'}; both shapes follow the blocks, so no gap "
                    "and no overlap.", command=f"move street block{'s' if n > 1 else ''} "
                    f"{', '.join(map(str, moving))} to {no}", block_ids=moving, to=no, key=key, brgy=name,
                    donors=donors)
        if isinstance(to, QgsFeature):
            plan.args["pick"] = to
        return plan
    try:
        key, name, b = B._brgy(ws, args.get("brgy"))
    except ValueError as exc:
        return Plan(action, error=str(exc))
    if action == "stop_blocks":
        if not B.uses_blocks(ws, key):
            return Plan(action, error=f"{name} does not use street blocks")
        n = B.summary(ws, key)["blocks"]
        return Plan(action, f"Stop using street blocks in {name}: its precincts keep the shapes they have now, and its "
                    f"{n} street blocks are deleted. Undo brings them back.",
                    command=f"stop using street blocks in {name}", key=key, brgy=name, blocks=n)
    if B.uses_blocks(ws, key):
        return Plan(action, error=f"{name} uses street blocks already")
    if not any(P.brgy_key(f) == key for f in ws.precincts.getFeatures()):
        return Plan(action, error=f"{name} has no precincts yet: start them first (1. Start precincts for this "
                                  "barangay), then make its street blocks")
    try:
        p = B.preview(ws, key)
    except ValueError as exc:
        return Plan(action, error=str(exc))
    changes = ", ".join(f"{r['prc']} {_pct(r['change_pct'])}" for r in p["precincts"])
    cut = (f" {p['cut']} block{'s' if p['cut'] != 1 else ''} crossed by a precinct boundary "
           f"{'are' if p['cut'] != 1 else 'is'} cut along it." if p["cut"] else "")
    many = p["filled"] != 1
    gap = (f" {p['filled']} block{'s' if many else ''} in no precinct (a gap) join{'' if many else 's'} "
           "the neighbouring precinct." if p["filled"] else "")
    summary = (f"Cut {name} into {p['blocks']} street blocks along its roads and its boundary. Each block joins the "
               f"precinct holding most of it, and each precinct becomes its blocks joined together, so land then moves "
               f"in whole blocks: no gap, no overlap.{cut}{gap} Land per precinct: {changes} (largest change "
               f"{p['max_change_pct']:.1f} %). Voters stay as they are.")
    return Plan(action, summary, command=f"make street blocks for {name}", key=key, brgy=name, preview=p)


def _run_blocks(ws, plan, sid):
    """The street-block part of run(): returns what was done, in the EO's words."""
    from . import blocks as B
    a = plan.args
    if plan.action == "make_blocks":
        B.ensure_layer(ws)
        S.add_blocks_part(ws, sid)      # Undo of this entry removes the blocks again
        r = B.make(ws, a["key"], plan=a.get("preview"))
        return (f"{a['brgy']} now uses street blocks: {r['blocks']} blocks; each precinct is its blocks joined "
                f"together (largest change in land {r['max_change_pct']:.1f} %).")
    if plan.action == "stop_blocks":
        F._layer(ws)                    # the precincts keep their shapes; run() saves them as after every command
        n = B.stop_using(ws, a["key"])
        return f"{a['brgy']} no longer uses street blocks: its precincts keep their shapes; {n} street blocks removed."
    r = B.move_blocks(ws, a["block_ids"], _picked(ws, a, a["to"]))
    F.describe(ws, a["brgy"], only=[r["to"]] + r["from"])
    n = r["blocks"]
    return (f"{n} street block{'s' if n > 1 else ''} ({r['area_m2']:,} m²) moved to {r['to']} from "
            f"{', '.join(r['from'])}; their territory descriptions were rewritten." +
            (" Note: a precinct is now in more than one piece." if r["parts"] > 1 or
             any(v > 1 for v in r["donor_parts"].values()) else ""))


# ------------------------------------------------------------------------------------------ Adjust boundary (1.5.0)
# The engine (adjust.py) works out a drag of an anchor or bend point, or a bend point's removal, and changes nothing;
# this is the change itself: one step of run(), saved for Undo, named "COMELEC Cagayan QGIS: adjust boundary of
# 0117A" (so EO mode trusts it), the territory descriptions of the precincts touched rewritten, the checks run. In a
# barangay of street blocks the land moves in whole blocks (docs/adjust-boundary-plan.md, "Street-block barangays").
def _plan_adjust(ws, ap):
    """A ready plan from the engine's plan `ap` (adjust.Plan). What it will look like is filled as for Give land
    (preview, land, moved, table, warnings): the question asked before a big change (args["big"]) shows it."""
    from . import adjust as A
    from . import blocks as B
    if not ap.ok:
        return Plan("adjust", error=ap.reason)
    if ap.forget or not ap.shapes:
        return Plan("adjust", error="Nothing changes on the map: the bend point is only taken away.")
    lyr = ws.precincts
    me = lyr.getFeature(ap.picked) if ap.picked is not None else QgsFeature()
    if not me.isValid():
        return Plan("adjust", error=A.STALE)
    key, name, no = P.brgy_key(me), _txt(me["BRGY"]), _no(me)
    plan = Plan("adjust", ap.summary, command=ap.label, key=key, brgy=name, numbers=list(ap.touched), adjust=ap,
                pick=me, big=ap.big)
    plan.headline = f"Adjust boundary of {no} ({name})"
    feats = {fid: lyr.getFeature(fid) for fid in ap.shapes}
    plan.table = [[ap.numbers[fid], _voters(f), _voters(f)] for fid, f in feats.items() if f.isValid()]
    if B.uses_blocks(ws, key):
        return _plan_adjust_blocks(ws, plan, ap)
    plan.preview = {ap.numbers[fid]: QgsGeometry(g) for fid, g in ap.shapes.items()}
    plan.land = {ap.numbers[fid]: (_ha(ws, ap.before[fid]), _ha(ws, g)) for fid, g in ap.shapes.items()}
    plan.moved = QgsGeometry.unaryUnion([ap.shapes[fid].symDifference(ap.before[fid]) for fid in ap.shapes])
    plan.warnings = [f"The {what} {nm} moves from {a} to {b}." for what, nm, a, b in ap.points]
    plan.numbers = [ap.summary, "Numbers and voters stay as they are: only the land moves."]
    return plan


def _plan_adjust_blocks(ws, plan, ap):
    """Street blocks: each block of the precincts touched goes to the precinct whose new shape holds its middle
    (args["blocks"]: {block fid: number}); run() then rebuilds those precincts from their blocks."""
    from collections import Counter

    from . import adjust as A
    from . import blocks as B
    a = plan.args
    touched = set(a["numbers"])
    new = [(ap.numbers[fid], g) for fid, g in ap.shapes.items()]
    count, moves, moving = Counter(), {}, []
    for b in B._feats(ws, a["key"]):
        now = _no(b["PRC_NO"])
        count[now] += 1
        if now not in touched or not b.hasGeometry():
            continue
        mid = b.geometry().pointOnSurface()
        to = next((n for n, g in new if g.contains(mid)), now)
        if to != now:
            moves[b.id()] = to
            moving.append((b, now, to))
    if not moves:
        return Plan("adjust", error=f"{a['brgy']} uses street blocks: land moves in whole blocks, and this change "
                                    "reaches the middle of no block. Drag the point past the middle of each block that "
                                    "should change precinct.")
    for _b, frm, to in moving:
        count[frm] -= 1
        count[to] += 1
    empty = sorted(n for n in touched if count[n] <= 0)
    if empty:
        return Plan("adjust", error=f"That would leave {empty[0]} with no street blocks: use Merge precincts instead.")
    a["blocks"] = moves
    a["block_ids"] = sorted(int(b["BLOCK_ID"]) for b, _f, _t in moving if _txt(b["BLOCK_ID"]))
    # only the precincts whose blocks move change: the others keep their shape and their territory description,
    # which the EO may have corrected by hand
    a["numbers"] = sorted({frm for _b, frm, _t in moving} | {to for _b, _f, to in moving})
    pieces = [(b.geometry(), frm, to) for b, frm, to in moving]
    plan.moved = QgsGeometry.unaryUnion([g for g, _f, _t in pieces])
    groups = Counter((frm, to) for _g, frm, to in pieces)
    n = len(moving)
    me = ap.numbers[ap.picked]
    size = A._ha(F._m2(ws, plan.moved))
    if n == 1:
        (frm, to), = groups
        plan.summary = f"Adjusted {me}: 1 street block ({size}) changes precinct, from {frm} to {to}."
    else:
        plan.summary = (f"Adjusted {me}: {n} street blocks ({size}) change precinct: " +
                        "; ".join(f"{k} from {frm} to {to}" for (frm, to), k in sorted(groups.items())) + ".")
    plan.summary += " The boundary follows the edges of the blocks."
    points = A.points_in(ws, pieces, ws.precincts.crs())
    plan.warnings = [f"The {what} {nm} moves from {frm} to {to}." for what, nm, frm, to in points]
    # the land before and after, and whether it is big (decision 2), from the blocks that move, not the engine's line
    gain, loss = Counter(), Counter()
    for g, frm, to in pieces:
        m2 = F._m2(ws, g)
        loss[frm] += m2
        gain[to] += m2
    feats = {_no(f): f for f in ws.precincts.getFeatures() if P.brgy_key(f) == a["key"]}
    plan.land, big = {}, bool(points)
    for n in a["numbers"]:
        m2 = F._m2(ws, feats[n].geometry())
        plan.land[n] = (round(m2 / 10000.0, 4), round((m2 + gain[n] - loss[n]) / 10000.0, 4))
        big = big or max(gain[n], loss[n]) > A.BIG_SHARE * max(m2, 1.0)
    a["big"] = big
    plan.table = [row for row in plan.table if row[0] in a["numbers"]]
    plan.numbers = [plan.summary, "Numbers and voters stay as they are: only the land moves."]
    return plan


def _run_adjust(ws, plan):
    """The Adjust boundary part of run(): returns what was done, in the EO's words. Refused (ValueError, nothing
    written) when a precinct it changes is no longer as the plan found it."""
    from . import adjust as A
    from . import blocks as B
    a = plan.args
    ap = a["adjust"]
    lyr = ws.precincts
    for fid, g in ap.before.items():
        f = lyr.getFeature(fid)
        if not f.isValid() or not f.hasGeometry() or f.geometry().asWkb() != g.asWkb():
            raise ValueError(A.STALE)
    if a.get("blocks"):
        B._write(ws, f"{len(a['blocks'])} street block(s): {ap.label}", prc=a["blocks"])
        F._layer(ws)
        B.rebuild(ws, a["key"], only=set(a["numbers"]))
    else:
        F._layer(ws)
        lyr.beginEditCommand(f"COMELEC Cagayan QGIS: {ap.label}")
        for fid, g in ap.shapes.items():
            lyr.changeGeometry(fid, g)
        lyr.endEditCommand()
    F.describe(ws, a["brgy"], only=a["numbers"])
    return f"{plan.summary} Territory descriptions rewritten."
