"""Check a POP (Project of Precincts) file, and read it: the one reader and normaliser every POP feature uses.

Runs without QGIS and without the rest of the package, so an office can check many files from a terminal:

    python3 -I precinct_maker/pop_check.py FILE...        (exit 1 when any file has a FIX FIRST finding)

Nothing here writes a file or touches a map. No voter name is ever read into a result: a cell of a column that looks
like a person's name is not quoted, not listed and not saved (Data Privacy Act, RA 10173): counts only.

The levels are written out in words (never by colour alone): FIX FIRST (a wrong number would be written silently),
PLEASE CHECK (usable, but a person should look), GOOD TO KNOW (nothing to do).
"""
import csv
import datetime
import difflib
import io
import os
import re
import sys
import unicodedata
from collections import OrderedDict

FIELDS = {  # key -> (label, keywords used to guess the column)
    "psgc": ("Barangay PSGC", ["PSGC"]),
    "barangay": ("Barangay", ["BARANGAY", "BRGY", "BGY"]),
    "precinct": ("Established precinct no.", ["ESTABLISHED", "PRECINCT NO", "PRECINCT", "PREC", "EP"]),
    "cluster": ("Clustered precinct no.", ["CLUSTER", "CP NO", "CP"]),
    "voters": ("Registered voters", ["REGISTERED", "VOTERS", "TOTAL", "RV"]),
    "male": ("Male voters", ["MALE"]),
    "female": ("Female voters", ["FEMALE"]),
    "vc": ("Voting center", ["VOTING CENTER", "POLLING", "VC NAME", "VC"]),
}
REQUIRED = ("precinct",)

# Copies of schema.py's patterns (this module imports nothing from the package; a test keeps them equal).
MOTHER_RE = r"^([0-9]{4}A|IP[0-9]+A)$"
ANY_PRECINCT_RE = r"^([0-9]{4}[A-Z]|[0-9]{4}P[0-9]+|IP[0-9]+[A-Z]|SKI[0-9]+[A-Z])$"

SHEETS = (".xlsx", ".xls", ".ods")
MAX_VOTERS = 200      # RA 8189 s.6
SANITY_VOTERS = 1000  # the add-on's own limit: above this is probably a typing error
CAP = 200             # findings of one rule listed one by one; the rest are counted in one last line

# ---------------------------------------------------------------------------------------------------- findings
LEVEL_WORDS = {"fix": "FIX FIRST", "check": "PLEASE CHECK", "note": "GOOD TO KNOW"}
RULE_LEVEL = {   # feature a. One edit here moves a rule between levels.
    "POP-P1": "fix", "POP-P2": "fix", "POP-P3": "fix", "POP-P4": "fix", "POP-P5": "fix", "POP-P6": "fix",
    "POP-P7": "fix",
    "POP-L1": "check", "POP-L2": "check", "POP-L3": "check", "POP-L4": "check", "POP-L5": "check",
    "POP-N1": "note",
}


class Finding:
    """One thing a check found. `where` holds brgy_key, brgy, precinct and rows (file row numbers; the header is
    row 1). `target` says what Show me where opens: 'geometry', 'field', 'tab' or 'file_row'."""
    __slots__ = ("rule", "level", "where", "text", "fix", "target")

    def __init__(self, rule, text, fix="", where=None, target="tab", level=None):
        self.rule = rule
        self.level = level or RULE_LEVEL[rule]
        w = {"brgy_key": "", "brgy": "", "precinct": "", "rows": []}
        w.update(where or {})
        self.where = w
        self.text, self.fix, self.target = text, fix, target

    def rows_text(self):
        return _ranges(self.where.get("rows") or [])

    def __repr__(self):
        return f"Finding({self.rule}, {self.level}, rows={self.rows_text()!r}, {self.text!r})"


def _ranges(rows):
    """[14, 63] -> '14, 63'; [160, 161] -> '160-161'; [] -> ''."""
    rows = sorted(set(int(r) for r in rows if r is not None))
    out, i = [], 0
    while i < len(rows):
        j = i
        while j + 1 < len(rows) and rows[j + 1] == rows[j] + 1:
            j += 1
        out.append(str(rows[i]) if j == i else f"{rows[i]}-{rows[j]}")
        i = j + 1
    return ", ".join(out)


# ---------------------------------------------------------------------------------------------------- reading
_ENC_NAMES = {"utf-8-sig": "UTF-8", "cp1252": "Windows-1252 (cp1252)", "latin-1": "Latin-1", "utf-16": "UTF-16"}


def _read_csv(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    encs = ("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252", "latin-1")
    text = enc = None
    for enc in encs:
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("Cannot read the CSV file's text encoding")
    nonblank = [ln for ln in text.splitlines() if ln.strip()]
    titles = _title_lines(nonblank)                 # "Project of Precincts ... as of 2 July 2026" above the header
    first = nonblank[len(titles)] if len(nonblank) > len(titles) else ""
    delim = max(",;\t|", key=lambda d: (first.count(d), d == ","))   # the separator the header line uses
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim)
    headers, rows, blank, hint, skip = None, [], 0, False, len(titles)
    for cells in reader:
        if headers is None:
            if skip:
                if any(c.strip() for c in cells):
                    skip -= 1
                continue
            if cells:
                headers = [c.strip() for c in cells]
            continue
        if not cells:
            blank += 1
            continue
        row = {h: (cells[i].strip() if i < len(cells) else "") for i, h in enumerate(headers)}
        row["_row"], row["_cells"] = reader.line_num, len(cells)
        rows.append(row)
        if len(headers) == 1 and not hint and any(d in "".join(cells) for d in ";\t|"):
            hint = True
    if len(headers or []) == 1 and (hint or any(d in first for d in ";\t|")):
        hint = True
    return headers or [], rows, {"encoding": _ENC_NAMES.get(enc, enc), "delimiter": delim, "blank_lines": blank,
                                 "single_column_hint": hint, "titles": titles}


def _header_score(cells):
    """How much a line reads as a POP header: a precinct column counts 2, voters 1, a barangay or PSGC 1."""
    m = guess_mapping([c for c in cells if c])
    return ("precinct" in m) * 2 + ("voters" in m) + ("barangay" in m or "psgc" in m)


def _title_lines(lines):
    """The title lines above a CSV's header (1.4.0): _title_count's, of the file's lines."""
    table = []
    for ln in lines[:20]:
        d = max(",;\t|", key=lambda c: (ln.count(c), c == ","))
        table.append([c.strip() for c in next(csv.reader([ln], delimiter=d), [])])
    return list(lines[:_title_count(table)])


def _title_count(table):
    """How many title lines are above the header of a CSV or a spreadsheet (`table`: its first lines, as cells): lines
    with at most two filled cells ("Project of Precincts", "POP report date:,02-Jul-26 10:03 AM"), followed by a line
    that reads as a POP header. 0 when the first line is the header, or when no such header follows (then the first
    line is the header, as before)."""
    for i, cells in enumerate(table[:20]):
        if _header_score(cells) >= 3:
            return i
        if sum(1 for c in cells if c) > 2:
            return 0
    return 0


# ---------------------------------------------------------------------------------------------- the POP's date (1.4.0)
# The PES's decision of 11 December 2026 (3a): every map shows the date of the POP it was made from, when the file
# states it. A date that is not clear is "not stated": the map never prints a guess.
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_YMD = re.compile(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")   # "2026-07-02T10:03:00" too
_DMY_NAME = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?[-\s]+" + _MON + r"[-\s,]+(\d{4}|\d{2})\b", re.I)
_MDY_NAME = re.compile(r"\b" + _MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I)
_NUMERIC = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4}|\d{2})\b")
DATE_WORDS = re.compile(r"DATE|AS OF|GENERATED|PRINTED|REPORT", re.I)
# COMELEC's own heading names the election the POP is for ("NOVEMBER 02, 2026 BARANGAY AND SANGGUNIANG KABATAAN
# ELECTIONS"): election day, never the POP's date
ELECTION_WORDS = re.compile(r"ELECTION|HALALAN|PLEBISCITE|REFERENDUM|(?<![A-Z])(?:B?SKE|NLE)(?![A-Z])", re.I)
# an office's name is no election: "Commission on Elections", "Office of the Election Officer". Only "Election", and on
# one line: "... KABATAAN ELECTIONS / OFFICE OF THE ELECTION OFFICER" still names an election
OFFICE_NAMES = re.compile(r"COMMISSION\s+ON\s+ELECTIONS?|\bELECTION[ \t]+(?:OFFICERS?|OFFICES?|SUPERVISORS?|DIRECTORS?"
                          r"|ASSISTANTS?|AND[ \t]+BARANGAY[ \t]+AFFAIRS)\b", re.I)
# election day on a line of its own, with no word that says so, is known by its date
ELECTION_DAYS = {"2023-10-30", "2025-05-12", "2026-11-02", "2028-05-08"}


def _names_election(text):
    return bool(ELECTION_WORDS.search(OFFICE_NAMES.sub(" ", text)))


def _iso(y, m, d):
    y = int(y)
    y = 2000 + y if y < 100 else y
    try:
        day = datetime.date(y, int(m), int(d))
    except ValueError:
        return None
    return day.isoformat() if 2000 <= y <= 2100 else None


def _dates_in(text):
    """The dates written in `text`, each as the ISO dates it can be read as: one, or two for a numeric date that could
    be day/month or month/day."""
    t = str(text or "")
    out = [_iso(*m.groups()) for m in _YMD.finditer(t)]
    out += [_iso(m.group(3), MONTHS.index(next(x for x in MONTHS if x.lower().startswith(m.group(2).lower()))) + 1,
                 m.group(1)) for m in _DMY_NAME.finditer(t)]
    out += [_iso(m.group(3), MONTHS.index(next(x for x in MONTHS if x.lower().startswith(m.group(1).lower()))) + 1,
                 m.group(2)) for m in _MDY_NAME.finditer(t)]
    for m in _NUMERIC.finditer(t):
        if any(m.start() >= n.start() and m.end() <= n.end() for n in _YMD.finditer(t)):
            continue
        a, b, y = int(m.group(1)), int(m.group(2)), m.group(3)
        if a == b or (a > 12) != (b > 12):
            out.append(_iso(y, b, a) if a > 12 else _iso(y, a, b))
        else:
            out.append((_iso(y, a, b), _iso(y, b, a)))   # 07/02/2026: 7 February or 2 July; never guessed
    out = [d if isinstance(d, tuple) else (d,) for d in out]
    return [d for d in out if all(d)]


def _one_date(found):
    """The one date `found` (_dates_in) gives: one clear date, and no other date that cannot be read as the same day.
    None otherwise: a date that could be read two ways is never left out to keep another."""
    clear = {d[0] for d in found if len(d) == 1}
    return next(iter(clear)) if len(clear) == 1 and all(clear & set(d) for d in found) else None


def parse_date(text):
    """The one date written in `text` as YYYY-MM-DD ("02-Jul-26 10:03 AM", "July 2, 2026", "2 July 2026",
    "2026-07-02", "13/07/2026"); None when there is none, when it could be read two ways (07/02/2026), or when the
    text has two different dates."""
    return _one_date(_dates_in(text))


def date_words(iso):
    """'2026-07-02' -> '2 July 2026' (month names in English whatever the computer's language)."""
    try:
        y, m, d = (int(x) for x in str(iso).split("-"))
        return f"{d} {MONTHS[m - 1]} {y}"
    except (ValueError, IndexError):
        return ""


def _line_dates(line):
    """_dates_in a title line, without election day. One that could also be another day stays where the line names a
    date (DATE, AS OF ...): it may be the POP's, and is then never left out to keep another (_one_date)."""
    named = DATE_WORDS.search(line)
    return [d for d in _dates_in(line) if not (ELECTION_DAYS & set(d) and (len(d) == 1 or not named))]


def _date_from_lines(lines):
    """(date, line) from title lines: lines naming a date (DATE, AS OF, REPORT ...) first; one clear date only. A line
    that names an election gives none (_names_election), unless it says AS OF, and when there is one, a date on a line of
    its own may be election day too: only a line naming a date counts then. A known election day is never the POP's."""
    election = any(_names_election(ln) for ln in lines)
    lines = [ln for ln in lines if not _names_election(ln) or re.search(r"\bAS OF\b", ln, re.I)]
    for pick in (lambda ln: DATE_WORDS.search(ln),) + (() if election else (lambda ln: True,)):
        cand = [ln for ln in lines if pick(ln) and _line_dates(ln)]
        if cand:
            return _one_date([d for ln in cand for d in _line_dates(ln)]), cand[0].strip().strip(",;")
    return None, ""


def _names_date(header):
    """Is this a column of dates (DATE in its name), and not of election days?"""
    return bool(re.search(r"(?<![A-Z])DATE", header.upper())) and not _names_election(header)


def _index_is_of(row, headers, rows):
    """Is an index row about this very file? Its precinct and voter totals, where it gives them, must be the file's: a
    corrected POP put in the folder under the same name must not take the earlier one's date."""
    def total(*words):
        col = next((h for h in row if h and all(w in h.lower() for w in words)), None)
        return parse_int(row.get(col)) if col else None
    voters = guess_mapping(headers).get("voters")
    precincts, people = total("established", "precinct"), total("registered", "voter")
    return (precincts is None or precincts == len(rows)) and \
        (people is None or voters is None or people == sum(_int(r.get(voters)) for r in rows))


def _index_date(path, headers=(), rows=()):
    """(date, text) from an index beside the POP file (_index.csv with a File column and a DATE column, as the
    province's POP folder has: cagayan-precinct/pop/_index.csv), or (None, ""). An index that counts other precincts
    or voters than the file's (_index_is_of) is about another POP of that name: not used."""
    idx = os.path.join(os.path.dirname(os.path.abspath(path)), "_index.csv")
    if os.path.basename(path).lower() == "_index.csv" or not os.path.isfile(idx):
        return None, ""
    try:
        with open(idx, encoding="utf-8-sig", newline="") as fh:
            rdr = csv.DictReader(fh)
            heads = rdr.fieldnames or []
            fcol = next((h for h in heads if h.strip().lower() == "file"), None)
            dcol = next((h for h in heads if _names_date(h)), None)
            if not fcol or not dcol:
                return None, ""
            for r in rdr:
                if (r.get(fcol) or "").strip().lower() == os.path.basename(path).lower():
                    if rows and not _index_is_of(r, headers, rows):
                        return None, ""
                    text = (r.get(dcol) or "").strip()
                    return parse_date(text), text
    except (OSError, UnicodeDecodeError, csv.Error):
        pass
    return None, ""


def pop_date(path, headers=None, rows=None, info=None):
    """The POP's report date (1.4.0, decision 3a): {"date": "2026-07-02" or None, "text": as written, "where": where it
    was read ("" when nowhere)}. Read from, in order:
    - a column with DATE in its name (POP or REPORT in the name first): every filled cell must give the same date;
    - the title lines above the header (never the day of the election the POP is for);
    - an index beside the file (_index.csv: File and a DATE column), when its totals are the file's.
    "date" is None when the file does not state it, or states it unclearly: the map then says "not stated"."""
    if headers is None or rows is None or info is None:
        try:
            headers, rows, info = read_file(path)
        except Exception:  # noqa: BLE001 - no date is not an error
            headers, rows, info = [], [], {}
    cols = [h for h in headers if _names_date(h)]
    cols.sort(key=lambda h: not re.search(r"POP|REPORT", h.upper()))
    for h in cols:
        texts = [str(r.get(h) or "").strip() for r in rows if str(r.get(h) or "").strip()]
        if not texts:
            continue
        dates = {parse_date(t) for t in texts}
        date = next(iter(dates)) if len(dates) == 1 else None
        return {"date": date, "text": texts[0], "where": f"column {h}"}
    date, text = _date_from_lines((info or {}).get("titles") or [])
    if text:
        return {"date": date, "text": text, "where": "title line"}
    date, text = _index_date(path, headers, rows)
    if text:
        return {"date": date, "text": text, "where": "_index.csv"}
    return {"date": None, "text": "", "where": ""}


def _cell_text(v):
    """A spreadsheet cell as text. A date cell as 2026-07-02 (10:03 after it when it has a time), never as Python
    writes QGIS's own date (PyQt6.QtCore.QDateTime(...))."""
    if v is None or str(v) == "NULL":
        return ""
    if hasattr(v, "toPyDateTime"):                       # QDateTime (Qt 5 and Qt 6)
        return v.toString("yyyy-MM-dd" if v.time().msecsSinceStartOfDay() == 0 else "yyyy-MM-dd HH:mm")
    if hasattr(v, "toPyDate"):                           # QDate
        return v.toString("yyyy-MM-dd")
    if hasattr(v, "toPyTime"):                           # QTime
        return v.toString("HH:mm")
    return str(v).strip()


def _read_sheet(path):
    """First sheet of an XLSX / XLS / ODS. The first line is always the header (HEADERS=FORCE): without it an
    all-text sheet is read as Field1, Field2... with the header as a data row. Title lines above the header are
    skipped, as in a CSV (_title_count); the cells GDAL names itself (Field2) are blank ones there."""
    try:
        from qgis.core import QgsApplication, QgsVectorLayer   # lazy: the rest of this module needs no QGIS
        have_qgis = QgsApplication.instance() is not None
    except ImportError:
        have_qgis = False
    if have_qgis:
        lyr = QgsVectorLayer(path + "|option:HEADERS=FORCE", "pop", "ogr")
        if not lyr.isValid():
            raise ValueError("Cannot open the spreadsheet")
        headers = [f.name().strip() for f in lyr.fields()]
        lines = [[_cell_text(v) for v in f.attributes()] for f in lyr.getFeatures()]
    else:
        try:
            from osgeo import gdal
        except ImportError:
            raise ValueError("Cannot open the spreadsheet here: save it as a CSV file and try again")
        gdal.UseExceptions()
        try:
            ds = gdal.OpenEx(path, gdal.OF_VECTOR, open_options=["HEADERS=FORCE"])
        except RuntimeError:
            ds = None
        if ds is None or ds.GetLayerCount() == 0:
            raise ValueError("Cannot open the spreadsheet")
        lay = ds.GetLayer(0)
        headers = [lay.GetLayerDefn().GetFieldDefn(i).GetName().strip()
                   for i in range(lay.GetLayerDefn().GetFieldCount())]
        lines = [[_cell_text(f.GetField(i)) for i in range(len(headers))] for f in lay]
    top = ["" if h == f"Field{i + 1}" else h for i, h in enumerate(headers)]
    n = _title_count([top] + lines[:19])
    titles = []
    if n:
        titles = [t for t in (",".join(c for c in cells if c) for cells in [top] + lines[:n - 1]) if t]
        headers = [c or f"Field{i + 1}" for i, c in enumerate(lines[n - 1])]
    rows = []
    for i, cells in enumerate(lines[n:]):
        r = dict(zip(headers, cells))
        r["_row"], r["_cells"] = n + i + 2, len(headers)
        rows.append(r)
    return headers, rows, {"encoding": None, "delimiter": None, "blank_lines": 0, "single_column_hint": False,
                           "titles": titles}


def read_file(path):
    """(headers, rows, info). Each row is a dict of str, plus '_row' (its row number in the file, the header being
    row 1) and '_cells' (how many cells the line has)."""
    if os.path.splitext(path)[1].lower() in (".csv", ".txt"):
        return _read_csv(path)
    return _read_sheet(path)


def read_table(path):
    """Return (headers, rows as list of dicts of str)."""
    headers, rows, _info = read_file(path)
    return headers, rows


_SK = re.compile(r"^SK\b")


def guess_mapping(headers):
    norm = {h: re.sub(r"[^A-Z0-9 ]+", " ", h.upper()).strip() for h in headers}
    mapping, used = {}, set()
    for key in ("cluster", "female", "male", "vc", "psgc", "barangay", "precinct", "voters"):
        for kw in FIELDS[key][1]:
            hit = next((h for h in headers if h not in used and not _SK.match(norm[h])
                        and "AS PRINTED" not in norm[h]
                        and (norm[h] == kw or norm[h].startswith(kw + " ") or f" {kw}" in f" {norm[h]} ")), None)
            if hit:
                mapping[key] = hit
                used.add(hit)
                break
    return mapping


def normalize_precinct(text):
    t = re.sub(r"\s+", "", (text or "").upper())
    m = re.match(r"^(\d{1,4})([A-Z])$", t)
    return f"{int(m.group(1)):04d}{m.group(2)}" if m else t


def normalize_brgy(text):
    t = (text or "").upper()
    t = re.sub(r"\(POB\.?\)|POBLACION|\bBRGY\.?|\bBARANGAY\b", " ", t)
    return re.sub(r"[^A-Z0-9]+", "", t)


def _int(text):
    """The whole number in a cell, read as parse_int reads it; 0 when there is none ("12,5", "-3" and "90.5" too: no
    other number is made of them)."""
    return parse_int(text) or 0


_INT_RE = re.compile(r"^(\d+|\d{1,3}(,\d{3})+)(\.0+)?$")


def parse_int(text):
    """A whole number from a cell, or None when it is blank, text, negative or has decimals.
    '1,234' and '185.0' are accepted; '203.5', '-3', 'N/A' and '' are not."""
    t = str(text if text is not None else "").strip()
    if not _INT_RE.match(t):
        return None
    return int(t.split(".")[0].replace(",", ""))


def normalize_psgc(text):
    """'PH' plus 10 digits, or None. Accepts PH0201506019, 0201506019, 201506019 (padded to 10 digits),
    201506019.0 and 'ph 02 015 06 019'. Rejects an empty value, 9 digits after PH, trailing letters and short
    numbers."""
    t = re.sub(r"\s+", "", str(text if text is not None else "").upper())
    ph = t.startswith("PH")
    body = re.sub(r"\.0+$", "", t[2:] if ph else t)
    if not body.isdigit():
        return None
    if ph:
        return "PH" + body if len(body) == 10 else None
    return "PH" + body.zfill(10) if len(body) in (9, 10) else None


def _ascii(text):
    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()


def name_key(text, step=1):
    """The name key of PROV-R3. Step 1: casefold, drop accents, "Barangay"/"Brgy" and punctuation ("Poblacion" is
    kept); numbers are compared as numbers (020 = 20). Step 2 also drops one trailing bracket and spells out STA./STO.
    Roman numerals are never converted."""
    t = _ascii(text).casefold()
    if step >= 2:
        t = re.sub(r"\s*\([^()]*\)\s*$", "", t)
        t = re.sub(r"\bsta\b\.?", " santa ", t)
        t = re.sub(r"\bsto\b\.?", " santo ", t)
    t = re.sub(r"\b(barangay|brgy|bgy)\b\.?", " ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    t = re.sub(r"\b0+(\d)", r"\1", t)
    return t.replace(" ", "")


def match_barangays(map_brgys, pop_brgys, manual=None):
    """THE rule that finds a POP barangay on the map. Import POP, Check POP file and Start a town all use it, and no
    other (1.3.0-beta9; PROV-R2, PROV-R3, POP-L5).

    map_brgys: [(id, code, name)], the town's barangays on the map (code: a PSGC code in any form, or "").
    pop_brgys: [(code, name)], the POP's barangays as its rows give them. manual: {POP name: map id}, chosen in Start a
    town's Match the barangays box. Returns {(code, name): (map id or None, how)}:
      'code'      its PSGC code is on the map (the code is the key, PROV-R2), and its name names no other barangay;
      'conflict'  its code is on the map, but its name names exactly one other barangay of the map: it belongs to
                  neither, and the EO corrects the POP (POP-L5); the id is None;
      'manual'    chosen in the Match the barangays box;
      'name'      no usable code: by name, PROV-R3 step 1 (only when exactly one barangay on each side has the key);
      'tidied'    the same, after step 2 (a trailing bracket dropped, STA. read as Santa);
      ''          not on the map (id None): a name that matches no barangay, or more than one; or a code that is not
                  on the map. Such a code is never rescued by name onto a barangay that has a code of its own (PROV-R3);
                  only a map barangay with no code at all (a map made without codes) may take it by its name."""
    manual = manual or {}
    by_code, coded, ids = {}, set(), set()
    names = {1: {}, 2: {}}
    for bid, code, name in map_brgys:
        ids.add(bid)
        c = normalize_psgc(code)
        if c:
            by_code.setdefault(c, bid)
            coded.add(bid)
        for step in (1, 2):
            k = name_key(name, step)
            if k:
                names[step].setdefault(k, set()).add(bid)
    out, todo = {}, []
    for code, name in dict.fromkeys(pop_brgys):
        c = normalize_psgc(code)
        if c and c in by_code:
            bid, other = by_code[c], names[1].get(name_key(name, 1), set())
            out[(code, name)] = (None, "conflict") if len(other) == 1 and bid not in other else (bid, "code")
        else:
            todo.append((code, name, c))
    for code, name, c in list(todo):
        m = manual.get(name) or manual.get(name_key(name))
        if m is not None and (normalize_psgc(m) or m) in ids:
            out[(code, name)] = (normalize_psgc(m) or m, "manual")
            todo.remove((code, name, c))
    for step, how in ((1, "name"), (2, "tidied")):
        in_pop = {}
        for _code, name, _c in todo:
            in_pop.setdefault(name_key(name, step), set()).add(name_key(name, 1))
        for code, name, c in list(todo):
            k = name_key(name, step)
            hit = names[step].get(k, set()) if k else set()
            if len(hit) == 1 and len(in_pop.get(k, ())) == 1:
                bid = next(iter(hit))
                if not c or bid not in coded:        # a code not on the map: only onto a barangay without a code
                    out[(code, name)] = (bid, how)
                    todo.remove((code, name, c))
    for code, name, _c in todo:
        out[(code, name)] = (None, "")
    return out


def psgc_level(code):
    """'region', 'province', 'town', 'barangay' or None, from the trailing zeros of a PSGC code."""
    c = normalize_psgc(code)
    if not c:
        return None
    d = c[2:]
    if d[7:] != "000":
        return "barangay"
    if d[5:7] != "00":
        return "town"
    if d[2:5] != "000":
        return "province"
    return "region"


# ---------------------------------------------------------------------------------------------------- checking
_EST = re.compile(r"^\d{4}[A-Z]$")
_APP = re.compile(r"^\d{4}P\d+$")
_IPSKI = re.compile(r"^(IP\d+[A-Z]|SKI\d+[A-Z])$")
_GARBLED = re.compile("Ã[¡-¿‘-„†-•…‰‹›ˆ˜™"
                      "ŒœŠšŽžŸ]|�")
_NAMEY = re.compile(r"\b(NAME|NAMES|SURNAME|FULLNAME|FIRSTNAME|LASTNAME|MIDDLENAME)\b")
_PSGC_FORM = re.compile(r"^PH\d{10}$")


def _namey(header):
    return bool(_NAMEY.search(re.sub(r"[^A-Z0-9 ]+", " ", header.upper())))


def _quote(value, header=""):
    """A cell's text inside a message, never from a column that looks like a person's name, and never long."""
    if _namey(header):
        return "a value (not shown)"
    v = (value or "").strip()
    if not v:
        return "blank"
    if not (len(v) <= 12 and re.fullmatch(r"[0-9A-Za-z.,/-]+", v) and not v.isalpha()):
        return "a word (not shown)"   # a word could be a person's name
    return f'"{v}"'


def check_rows(headers, rows, mapping, ws_info=None, info=None):
    """The rules of feature a over a read table. Returns (findings, totals)."""
    info = info or {}
    findings, counts, more = [], {}, {}
    label = {k: v[0] for k, v in FIELDS.items()}

    def add(rule, text, fix="", rows_=(), brgy="", precinct="", brgy_key="", target=None, level=None):
        counts[rule] = counts.get(rule, 0) + 1
        if counts[rule] > CAP:
            more[rule] = more.get(rule, 0) + 1
            return
        findings.append(Finding(rule, text, fix, {"brgy_key": brgy_key, "brgy": brgy, "precinct": precinct,
                                                  "rows": sorted(set(rows_))},
                                target or ("file_row" if rows_ else "tab"), level))

    cols = {k: mapping.get(k) for k in FIELDS if mapping.get(k) in headers}
    pcol, bcol, scol, vcol_, ccol, cvc = (cols.get(k) for k in ("precinct", "barangay", "psgc", "voters",
                                                                "cluster", "vc"))
    sexes = [(k, cols[k]) for k in ("male", "female") if k in cols]
    totals = {"rows": 0, "voters": 0, "est_rows": 0, "est_voters": 0, "mother_rows": 0, "app_rows": 0,
              "app_voters": 0, "ipski_rows": 0, "barangays": 0, "voters_without_app": 0, "blank_rows": 0}

    # --- POP-P2: columns
    if not rows and not headers:
        return findings, totals
    seen_h = {}
    for h in headers:
        if h:
            seen_h[h.casefold()] = seen_h.get(h.casefold(), 0) + 1
    for hk, n in seen_h.items():
        if n > 1:
            add("POP-P2", f'Two columns are both called "{next(h for h in headers if h.casefold() == hk)}".',
                "Rename one of them in Excel, then check again.", target="field")
    if not pcol:
        add("POP-P2", f"Choose the column for: {label['precinct']}", "Choose it in the Columns tab.", target="field")
    if not bcol and not scol:
        add("POP-P2", f"Choose the column for: {label['barangay']} (or {label['psgc']})",
            "Choose it in the Columns tab.", target="field")
    if not vcol_:
        add("POP-P2", f"Choose the column for: {label['voters']}", "Choose it in the Columns tab.", target="field")
    if not pcol:
        return _finish(findings, counts, more, totals, headers, cols, info, [], set(), {})

    # --- the rows
    est = OrderedDict()       # number "0210A" -> rows
    groups = OrderedDict()    # "0085" -> {"letters": set, "rows": [], "brgy": "", "key": ""}
    cl_b, cl_v = {}, {}       # cluster -> {barangay keys}, {voting centers}
    brgys = OrderedDict()     # barangay key -> display name
    pairs = OrderedDict()     # (psgc or "", name) -> first row: the POP's barangays, for POP-L5 (match_barangays)
    prefixes = OrderedDict()  # PSGC town prefix -> first row
    normalised, garbled, noprec = [], {}, 0
    body_cols = [h for h in headers if h and not _namey(h)]
    expected_cells = len(headers)
    for r in rows:
        n = r.get("_row")
        if not any((v or "") for k, v in r.items() if k not in ("_row", "_cells")):
            totals["blank_rows"] += 1
            continue
        totals["rows"] += 1
        if r.get("_cells") is not None and r["_cells"] != expected_cells and info.get("delimiter"):
            add("POP-L3", f"This row has {r['_cells']} cells; the header has {expected_cells}.",
                "Check the row in Excel: a cell may be missing or have a stray separator.", [n])
        for h in body_cols:   # garbled letters, never in a name column
            if _GARBLED.search(r.get(h, "") or ""):
                garbled.setdefault(h, []).append(n)
        raw_p = r.get(pcol, "")
        prc = normalize_precinct(raw_p)
        bname = r.get(bcol, "").strip() if bcol else ""
        praw = r.get(scol, "").strip() if scol else ""
        psgc = normalize_psgc(praw) if praw else None
        bkey = psgc or normalize_brgy(bname)
        if psgc:
            prefixes.setdefault(psgc[:9], n)
        if praw and not psgc:
            add("POP-L3", f"The PSGC cell holds {_quote(praw, scol)}, not a PSGC code (PH and 10 digits).",
                "Check the code in the Barangay PSGC column.", [n], bname, prc)
        is_est, is_app = bool(_EST.match(prc)), bool(_APP.match(prc))
        if _IPSKI.match(prc):
            totals["ipski_rows"] += 1
            add("POP-L3", f"{prc} is an IP or SKI number. It is not imported.", "Nothing to do if that is right.",
                [n], bname, prc)
            continue
        if not (is_est or is_app):
            vtxt = r.get(vcol_, "") if vcol_ else ""
            if prc:
                add("POP-P3", f"The precinct cell holds {_quote(raw_p, pcol)}, not a precinct number.",
                    "Use four digits and a letter, such as 0012A, or 0005P1 for an APP.", [n], bname, "",
                    bkey)
            elif vtxt.strip():
                add("POP-P3", "This row has voters but no precinct number.", "Type the precinct number.",
                    [n], bname, "", bkey)
            else:
                noprec += 1
            continue
        if raw_p.strip() != prc:
            normalised.append((raw_p.strip(), prc))
        if (bcol or scol) and not bname and not praw:
            add("POP-P6", f"{prc} has no barangay and no PSGC code.", "Fill in the barangay of this row.",
                [n], "", prc)
        if bkey and bkey not in brgys:
            brgys[bkey] = bname
        if psgc or bname:
            pairs.setdefault((psgc or "", bname), n)
        voters = None
        if vcol_:
            voters = parse_int(r.get(vcol_, ""))
            if voters is None:
                add("POP-P5", f"{label['voters']} is {_quote(r.get(vcol_, ''), vcol_)} on {prc}.",
                    "Type the number (0 if none).", [n], bname, prc, bkey)
        if (ccol and not r.get(ccol, "").strip()) :
            add("POP-L3", f"{prc} has no clustered precinct number.", "Check the row against the POP.",
                [n], bname, prc, bkey)
        if cvc and not r.get(cvc, "").strip():
            add("POP-L3", f"{prc} has no voting center.", "Check the row against the POP.", [n], bname, prc, bkey)
        if is_app:
            totals["app_rows"] += 1
            totals["app_voters"] += voters or 0
            continue
        for k, col in sexes:   # blank is allowed; anything else that is not a whole number counts as 0
            sex = r.get(col, "")
            if sex.strip() and parse_int(sex) is None:
                add("POP-L3", f"{label[k]} is {_quote(sex, col)} on {prc}: not a whole number, so it counts as 0.",
                    "Type the number, or leave the cell blank.", [n], bname, prc, bkey)
        totals["est_rows"] += 1
        totals["est_voters"] += voters or 0
        if prc.endswith("A"):
            totals["mother_rows"] += 1
        est.setdefault(prc, []).append(n)
        g = groups.setdefault(prc[:4], {"letters": set(), "rows": [], "brgy": bname, "key": bkey})
        g["letters"].add(prc[4])
        g["rows"].append(n)
        if ccol and r.get(ccol, "").strip():
            cl_b.setdefault(r[ccol].strip(), set()).add(bkey)
            if cvc:
                cl_v.setdefault(r[ccol].strip(), set()).add(re.sub(r"\s+", " ", r.get(cvc, "")).strip().upper())
        if voters is not None:
            if voters > MAX_VOTERS:
                add("POP-L1", f"{prc} has {voters:,} voters. The limit is {MAX_VOTERS} per established precinct "
                    "(RA 8189 s.6). The POP's figure is used.", "Check it with the Provincial office.",
                    [n], bname, prc, bkey)
            if voters == 0:
                add("POP-L3", f"{prc} has 0 voters.", "Check the row against the POP.", [n], bname, prc, bkey)
            elif voters > SANITY_VOTERS:
                add("POP-L3", f"{prc} has {voters:,} voters: probably a typing error.",
                    "Check the row against the POP.", [n], bname, prc, bkey)

    for prc, rws in est.items():                                                        # POP-P4
        if len(rws) > 1:
            add("POP-P4", f"{prc} is listed {'twice' if len(rws) == 2 else f'{len(rws)} times'}: its voters "
                "would be counted twice.", "Delete the extra row.", rws, groups[prc[:4]]["brgy"], prc,
                groups[prc[:4]]["key"])
    for num, g in groups.items():                                                       # POP-L2
        letters = sorted(g["letters"])
        if "A" not in g["letters"]:
            add("POP-L2", f"{num}{letters[0]} is listed, but there is no {num}A.",
                "A spin-off needs its mother precinct (A). Check the POP.", g["rows"], g["brgy"], num + letters[0],
                g["key"])
            continue
        top = letters[-1]
        gap = [c for c in map(chr, range(ord("A"), ord(top))) if c not in g["letters"]]
        if gap:
            add("POP-L2", f"No {', '.join(num + c for c in gap)} in {g['brgy'] or 'this barangay'}, but "
                f"{num}{top} is listed.", "A spin-off letter is missing. Check the POP.", g["rows"], g["brgy"],
                num + top, g["key"])
    for cp in cl_b:                                                                     # POP-L3: clusters
        if len(cl_b[cp]) > 1:
            add("POP-L3", f"Cluster {cp} is spread over {len(cl_b[cp])} barangays.", "Check the cluster number.")
        if len(cl_v.get(cp, ())) > 1:
            add("POP-L3", f"Cluster {cp} is spread over {len(cl_v[cp])} voting centers.",
                "Check the cluster number.")
    if not (totals["est_rows"] + totals["app_rows"]):                                   # POP-P1: no data rows
        add("POP-P1", "No precinct rows in the file: no established or APP precinct number. Importing it would "
            "empty the POP table.", "Fill in the precinct numbers and voters, then check again.")
    for h, rws in garbled.items():                                                      # POP-L4
        add("POP-L4", f"Garbled letters in column \"{h}\" ({len(rws)} rows), for example a Ñ shown as Ã‘.",
            "Save the file as UTF-8 (CSV UTF-8) and check again.", rws)

    # --- POP-P7 and POP-L5: the file against the town
    names = {normalize_brgy(b): b for b in brgys.values() if b}
    if len(prefixes) > 1:
        add("POP-P7", f"This file holds more than one town: {', '.join(sorted(prefixes))}.",
            "Use one town's POP in each file.", [prefixes[p] for p in prefixes])
    town_bad = len(prefixes) > 1
    if ws_info:
        cm = (ws_info.get("cm_code") or "").upper().strip()[:9]
        if prefixes and cm and len(prefixes) == 1 and next(iter(prefixes)) != cm:
            town_bad = True
            add("POP-P7", f"This POP is for {next(iter(prefixes))}. Your workspace is "
                f"{ws_info.get('town') or 'another town'} ({cm}).",
                "Choose this town's POP, or open the workspace of the town in the POP.")
        mapb = {normalize_brgy(n): (normalize_psgc(c), n) for c, n in ws_info.get("barangays") or []}
        if not prefixes and names and mapb:
            hit = sum(1 for k in names if k in mapb)
            if hit * 2 < len(names):
                town_bad = True
                add("POP-P7", f"Only {hit} of the file's {len(names)} barangay names are on the map.",
                    "This may be another town's POP. Choose this town's POP.")
        if not town_bad and mapb:
            _l5(add, ws_info.get("barangays") or [], pairs)
    totals["barangays"] = len(brgys)
    totals["voters"] = totals["est_voters"] + totals["app_voters"]
    totals["voters_without_app"] = totals["est_voters"]
    return _finish(findings, counts, more, totals, headers, cols, info, normalised, set(prefixes), noprec)


def _l5(add, map_brgys, pairs):
    """POP-L5: the file's barangays against the map's, by the one rule Import POP and Start a town use
    (match_barangays). map_brgys: [(code, name)]; pairs: {(code, name): first row}."""
    ids = [(i, c, n) for i, (c, n) in enumerate(map_brgys)]
    hits = match_barangays(ids, list(pairs))
    by_code = {normalize_psgc(c): i for i, c, _n in ids if normalize_psgc(c)}
    by_name = {}
    for i, _c, n in ids:
        for step in (1, 2):
            by_name.setdefault((step, name_key(n, step)), set()).add(i)
    seen, told = set(), set()
    for (code, name), n in pairs.items():
        bid, how = hits[(code, name)]
        if bid is not None:
            seen.add(bid)
            continue
        if how == "conflict":
            seen |= {by_code[code]} | by_name.get((1, name_key(name, 1)), set())
            add("POP-L5", f"The code {code} and the name {name} point to two barangays on the map "
                f"({map_brgys[by_code[code]][1]} and {map_brgys[next(iter(by_name[(1, name_key(name, 1))]))][1]}). "
                "That row is not filled.", "Check the code and the name in the POP.", [n], name, "", code)
            continue
        key = code or name_key(name)
        if key in told:
            continue
        told.add(key)
        same = [by_name.get((s, name_key(name, s)), set()) for s in (1, 2)] if name else []
        same = next((x for x in same if len(x) == 1), set())
        if code and same:          # a code that is not on the map; the name is a barangay with another code
            i = next(iter(same))
            seen.add(i)
            add("POP-L5", f"{name} ({code}) is in the POP, but its code is not on the map. The map has {map_brgys[i][1]} "
                f"with the code {map_brgys[i][0]}. That row is not filled.", "Check the code in the POP.", [n], name,
                "", code)
            continue
        shown = name or code
        keys = {name_key(nm, 2): nm for _i, _c, nm in ids}
        close = difflib.get_close_matches(name_key(name, 2), list(keys), 1, 0.6) if name else []
        add("POP-L5", f"{shown} is in the POP but not on the map."
            + (f" The closest name on the map is {keys[close[0]]}." if close else ""),
            "Check the spelling in the POP, or the barangay on the map.", [], shown, "", key, target="tab")
    for i, code, name in ids:
        if i not in seen:
            add("POP-L5", f"{name} is on the map but not in this POP.", "Check that the POP lists it.",
                [], name, "", normalize_psgc(code) or "", target="geometry")


def _finish(findings, counts, more, totals, headers, cols, info, normalised, prefixes, noprec):
    for rule, n in more.items():
        findings.append(Finding(rule, f"And {n} more of the same kind.", "Fix the ones listed, then check again."))
    # --- POP-N1: good to know
    if totals["rows"] or totals["est_rows"]:
        t = totals
        line = (f"{t['rows']:,} rows: {t['est_rows']:,} established precincts "
                f"({t['mother_rows']:,} mother), {t['barangays']:,} barangays, {t['est_voters']:,} voters.")
        if t["app_rows"]:
            line += (f" {t['app_rows']:,} APP rows with {t['app_voters']:,} voters are not imported: "
                     f"{t['est_voters']:,} + {t['app_voters']:,} = {t['est_voters'] + t['app_voters']:,} voters "
                     "with them.")
        findings.append(Finding("POP-N1", line, "", target="tab"))
        findings.append(Finding("POP-N1", "Barangays are matched by their PSGC code." if cols.get("psgc")
                                else "Barangays are matched by name.", "", target="tab"))
    if info.get("encoding"):
        findings.append(Finding("POP-N1", f"The file was read as {info['encoding']}.", "", target="tab"))
    used = set(cols.values())
    unused = [h for h in headers if h and h not in used and not _namey(h)]
    names = [h for h in headers if h and h not in used and _namey(h)]
    if unused:
        findings.append(Finding("POP-N1", f"Columns not used: {', '.join(unused)}.", "", target="tab"))
    if names:
        findings.append(Finding("POP-N1", f"{len(names)} column(s) look like a person's name. They are ignored: "
                                "the add-on counts voters and never reads names.", "", target="tab"))
    if normalised:
        ex = ", ".join(f"{a} -> {b}" for a, b in normalised[:3])
        findings.append(Finding("POP-N1", f"{len(normalised)} precinct number(s) were tidied ({ex}).", "",
                                target="tab"))
    if totals["blank_rows"] or noprec:
        findings.append(Finding("POP-N1", f"{totals['blank_rows'] + noprec} blank or barangay-only row(s) were "
                                "skipped.", "", target="tab"))
    return findings, totals


def _verdict(findings):
    n_fix = sum(1 for f in findings if f.level == "fix")
    n_check = sum(1 for f in findings if f.level == "check")
    if n_fix:
        return "CANNOT BE USED YET - %d to fix first" % n_fix, "fix"
    if n_check:
        return "CAN BE USED - %d to check" % n_check, "check"
    return "GOOD TO USE", "good"


def check_file(path, mapping=None, ws_info=None):
    """Check one POP file. ws_info = {'cm_code': 'PH0201501', 'town': 'Abulug', 'barangays': [(code, name)]} adds
    the rules that need the workspace. Returns {'verdict': words, 'state': 'good' | 'check' | 'fix', 'findings':
    [Finding], 'totals': {...}, 'mapping': {...}, 'headers': [...]}. Writes nothing."""
    ext = os.path.splitext(path)[1].lower()
    bad = lambda text, fix: {"verdict": _verdict([Finding("POP-P1", text, fix)])[0], "state": "fix",  # noqa: E731
                             "findings": [Finding("POP-P1", text, fix)], "totals": {}, "mapping": {},
                             "headers": []}
    if ext not in (".csv", ".txt") + SHEETS:
        return bad(f"{os.path.basename(path)} is not a table (CSV or Excel).",
                   "Choose the POP as a CSV or Excel file. A PDF must be turned into one first.")
    try:
        headers, rows, info = read_file(path)
    except FileNotFoundError:
        return bad("The file cannot be opened.", "Check that it still exists and is not open in another program.")
    except (PermissionError, IsADirectoryError):
        return bad("The file cannot be opened.", "Check that it is not open in another program and that you may "
                   "read it.")
    except (OSError, ValueError, csv.Error):
        return bad("The file cannot be read.", "Open it in Excel and save it again as CSV.")
    if not headers or not rows:
        return bad("The file has no data rows." if headers else "The file is empty.",
                   "Choose the file that holds the POP.")
    if len(headers) == 1 and info.get("single_column_hint"):
        return bad("The file has one column, but its lines hold semicolons, tabs or bars.",
                   "Save it again as a comma-separated CSV.")
    mapping = dict(mapping) if mapping is not None else guess_mapping(headers)
    findings, totals = check_rows(headers, rows, mapping, ws_info, info)
    verdict, state = _verdict(findings)
    order = {"fix": 0, "check": 1, "note": 2}
    findings.sort(key=lambda f: order[f.level])
    return {"verdict": verdict, "state": state, "findings": findings, "totals": totals, "mapping": mapping,
            "headers": headers}


# ---------------------------------------------------------------------------------------------------- output
def report_csv(result, source=""):
    """The problem list as CSV text. It holds levels, rows, precinct numbers, barangay names and our own sentences:
    never a cell of a voter-name column."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["Level", "Rule", "Row", "Barangay", "Precinct", "What is wrong", "What to do"])
    for f in result["findings"]:
        w.writerow([LEVEL_WORDS[f.level], f.rule, f.rows_text(), f.where.get("brgy", ""),
                    f.where.get("precinct", ""), f.text, f.fix])
    return out.getvalue()


TEMPLATE_HEADER = ["Barangay", "Established Precinct No.", "Clustered Precinct No.", "Registered Voters",
                   "Voting Center", "Barangay PSGC"]


def template_csv(barangays=None):
    """A blank POP sheet: the header, and one barangay-only row each when the barangays [(code, name)] are known."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(TEMPLATE_HEADER)
    for code, name in barangays or []:
        w.writerow([name, "", "", "", "", code or ""])
    return out.getvalue()


def _short(path):
    return os.path.basename(path)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "-h" in argv or "--help" in argv:
        argv = []
    ws_info = None
    if "--town" in argv:
        i = argv.index("--town")
        ws_info = {"cm_code": argv[i + 1], "town": argv[i + 1], "barangays": []}
        del argv[i:i + 2]
    if not argv:
        print("Usage: python3 -I pop_check.py [--town PH0201501] FILE...\nChecks POP files. Exit 1 when a file "
              "CANNOT BE USED YET.")
        return 2
    n_fix = n_check = n_good = 0
    width = max(len(_short(p)) for p in argv)
    for p in argv:
        res = check_file(p, ws_info=ws_info)
        t = res["totals"]
        words = {"fix": "CANNOT BE USED YET", "check": "CAN BE USED", "good": "GOOD TO USE"}[res["state"]]
        k = sum(1 for f in res["findings"] if f.level == ("fix" if res["state"] == "fix" else "check"))
        extra = "" if res["state"] == "good" else f"   {k} to {'fix first' if res['state'] == 'fix' else 'check'}"
        print(f"{_short(p):<{width}}  {words:<19}{t.get('rows', 0):>6} rows{extra}")
        for f in res["findings"]:
            if f.level != "note":
                where = (f"row{'s' if len(f.where['rows']) > 1 else ''} {f.rows_text()}" if f.where["rows"] else "file")
                print(f"  {where:<14} {f.where.get('precinct', ''):<6} {LEVEL_WORDS[f.level]}: {f.text}")
        n_fix += res["state"] == "fix"
        n_check += res["state"] == "check"
        n_good += res["state"] == "good"
    print(f"{len(argv)} files: {n_fix} cannot be used yet, {n_check} with something to check, {n_good} good to use")
    return 1 if n_fix else 0


if __name__ == "__main__":
    sys.exit(main())
