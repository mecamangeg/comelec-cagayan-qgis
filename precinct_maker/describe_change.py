"""What a change did, in plain words (plan item 6, after the Change Describer idea): the barangay as its undo point
saved it before the change (table ai_undo), compared with the barangay now. quick.run() puts the result in its "done"
message (the message bar and the comment's reply).

  describe(ws, sid) -> "0214A removed (joined 0215A); 0215A: area 4.5 → 10.4 ha, voters 393 → 927, spin-offs 0215B →
                        0215B–0215E, territory description rewritten"      ("" when nothing differs)
  differences(ws, sid) -> [(head, [phrase, ...])]     the same as a list: head is "0214A removed (joined 0215A)",
                        "0213A is now 0217A", "0215A", or several numbers with the same change ("0210A, 0211A")

Territories are matched by their shape first (a change of number keeps the shape), then by number. Words, never field
names: area (hectares), voters, male / female voters, spin-offs, clustered precincts, voting center, type, territory
description, checked on the ground, remarks.
"""
import json

from qgis.core import QgsGeometry

from . import finetune as F
from . import precincts as P
from . import schema
from . import snapshots as S

_txt = F._txt
# field -> its name in the reply (the order of the reply); COVERAGE and REMARKS are said differently (see _phrases)
WORDS = [("TOT_RV", "voters"), ("MALE_REG", "male voters"), ("FEMALE_REG", "female voters"),
         ("SPIN_OFFS", "spin-offs"), ("CP_NO", "clustered precincts"), ("VC_NAME", "voting center"),
         ("PRC_TYPE", "type")]
SKIP = {"fid", "PRC_NO", "COVERAGE", "REMARKS"} | {k for k, _w in WORDS}


def _saved(ws, sid):
    """(barangay key, saved precinct rows) of one undo point; (None, None) when it is gone or unreadable."""
    ds, lyr = S._open(ws.gpkg)
    try:
        f = lyr.GetFeature(int(sid)) if lyr is not None and sid is not None else None
        if f is None:
            return None, None
        data = json.loads(f.GetField("DATA") or "{}")
        return f.GetField("BRGY_KEY"), data.get("precincts")
    except (ValueError, TypeError):
        return None, None
    finally:
        lyr = ds = None


def _value(v):
    return "" if v is None else str(v).strip()


def _spin(text):
    """'0215B, 0215C, 0215D, 0215E' -> '0215B–0215E' (consecutive letters of one number); 'none' when empty."""
    items = P.split_list(text)
    if not items:
        return "none"
    if len(items) >= 3 and len({i[:-1] for i in items}) == 1 and all(len(i) > 1 for i in items):
        letters = [ord(i[-1]) for i in items]
        if letters == list(range(letters[0], letters[0] + len(letters))):
            return f"{items[0]}–{items[-1]}"
    return ", ".join(items)


def _count(v):
    return "not known" if _value(v) == "" else f"{F._int(v):,}"


def _area(a0, a1):
    """'area 4.5 → 10.4 ha'; finer when the change is small (a give of a few houses); '' when it did not change."""
    if abs(a1 - a0) < 1.0:
        return ""
    for fmt in ("{:,.1f}", "{:,.2f}"):
        t0, t1 = fmt.format(a0 / 1e4), fmt.format(a1 / 1e4)
        if t0 != t1:
            return f"area {t0} → {t1} ha"
    return f"area {a0:,.0f} → {a1:,.0f} m²"


def _m2(ws, wkt):
    g = QgsGeometry.fromWkt(wkt) if wkt else QgsGeometry()
    return F._m2(ws, g) if not g.isEmpty() else 0.0


def _phrases(ws, before, after):
    """The fields that differ between two versions of one territory: [phrase], in the reply's order."""
    a0, a1 = before["attrs"], after["attrs"]
    out = []
    if before["wkt"] != after["wkt"]:
        area = _area(_m2(ws, before["wkt"]), _m2(ws, after["wkt"]))
        out.append(area or "boundary moved")
    voters_changed = _value(a0.get("TOT_RV")) != _value(a1.get("TOT_RV"))
    for k, word in WORDS:
        x, y = a0.get(k), a1.get(k)
        if _value(x) == _value(y) or (k in ("MALE_REG", "FEMALE_REG") and voters_changed):
            continue   # male / female follow the total: said only when the total stays
        if k in ("TOT_RV", "MALE_REG", "FEMALE_REG"):
            out.append(f"{word} {_count(x)} → {_count(y)}")
        elif k == "SPIN_OFFS":
            out.append(f"{word} {_spin(x)} → {_spin(y)}")
        else:
            out.append(f"{word} {_value(x) or 'none'} → {_value(y) or 'none'}")
    if _value(a0.get("COVERAGE")) != _value(a1.get("COVERAGE")):
        out.append("territory description rewritten" if _value(a1.get("COVERAGE")) else
                   "territory description removed")
    r0, r1 = _value(a0.get("REMARKS")), _value(a1.get("REMARKS"))
    if r0 != r1:
        if r1.startswith("Checked on the ground") and r1.split(". ")[0] != r0.split(". ")[0]:
            first = r1.split(". ")[0]
            note = first.split(": ", 1)[1] if ": " in first else ""
            out.append("checked on the ground" + (f" ({note})" if note else ""))
        else:
            out.append("remarks updated")
    for k in sorted(set(a0) | set(a1)):
        if k not in SKIP and _value(a0.get(k)) != _value(a1.get(k)):
            out.append(f"{schema.ALIASES.get(k, k).lower()} changed")
    return out


def differences(ws, sid):
    """[(head, [phrase])] between the undo point `sid` (before) and the barangay now; [] when nothing differs or the
    undo point is gone."""
    key, rows = _saved(ws, sid)
    if rows is None:
        return []
    now = [(f, {"attrs": {n: S._plain(f[n]) for n in f.fields().names() if n.lower() != "fid"},
                "wkt": f.geometry().asWkt(9) if f.hasGeometry() else ""}) for f in S._feats(ws, key)]
    before = {_txt(r["attrs"].get("PRC_NO")).upper(): r for r in rows}
    after = {_txt(r["attrs"].get("PRC_NO")).upper(): (f, r) for f, r in now}
    by_shape = {r["wkt"]: no for no, (_f, r) in after.items() if r["wkt"]}
    removed, renamed, changed, used = [], [], [], set()
    for no in sorted(before):
        b = before[no]
        same = by_shape.get(b["wkt"]) if b["wkt"] else None
        if same is not None and same != no and same not in used:
            used.add(same)
            renamed.append((f"{no} is now {same}", _phrases(ws, b, after[same][1])))
        elif no in after and no not in used:
            used.add(no)
            changed.append((no, _phrases(ws, b, after[no][1])))
        else:
            g = QgsGeometry.fromWkt(b["wkt"]) if b["wkt"] else QgsGeometry()
            p = g.pointOnSurface() if not g.isEmpty() else None
            into = next((n for n, (f, _r) in after.items() if p is not None and f.geometry().contains(p)), None)
            removed.append((f"{no} removed" + (f" (joined {into})" if into else ""), []))
    added = [(f"{no} added", []) for no in sorted(after) if no not in used and no not in before]
    groups = {}
    for no, words in changed:   # several precincts with the same change: one line ("territory description ...")
        if words:
            groups.setdefault(tuple(words), []).append(no)
    return removed + renamed + [(", ".join(nos), list(words)) for words, nos in groups.items()] + added


def describe(ws, sid):
    """The differences in one line of plain words ("" when there are none, or they cannot be read)."""
    try:
        diffs = differences(ws, sid)
    except Exception:  # noqa: BLE001 - a description helps; it must never undo or hide a change that was done
        return ""
    return "; ".join(head + (": " + ", ".join(words) if words else "") for head, words in diffs)
