"""The Election Officer's kit (1.3.0-beta8, D25): one finished town workspace made into one kit folder, the same kit as
Cagayan's (cagayan-precinct/scripts/build_eo_kits.py), with nothing that works only on the PES office computer.

    EO_Kit_<Town>/00_HOW_TO_USE_THIS_KIT.pdf           A4, from the template kit_template/howto.html (Qt, no browser)
                  01_<Town>_Town_Map.pdf               A3, one page: barangays, precinct territories, a barangay table
                  02_<Town>_Barangay_Worksheets.pdf    A4, one page per barangay (POP order)
                  <Town>_Precincts.gpkg                a copy of the workspace
                  <Town>_Precincts.qgz                 the QGIS project: relative paths, opens on the town
                  POP_<Town>.csv                       the POP's precinct rows and counting columns only
                  comelec_cagayan_qgis-<version>.zip   this add-on, from its own folder
    EO_Kit_<Town>.zip                                  the whole folder

make_kit() has no widgets: Start all (batch) and the tests call it on the main thread.

Rules kept from the build notes (section 0, PROV-R4, R10, R12, R13):
- Whole or nothing: the folder is made as <kit>.part and the ZIP as <kit>.zip.part; both get their real names only
  when everything is made. Stop (KitStopped) or a failure deletes them. An existing kit folder or ZIP is never
  replaced (KitExists).
- The workspace given is only read (an SQLite backup makes the copy). The EO's open project is never touched: the
  kit's project is a private QgsProject, and nothing here calls recompute_totals or voting_centers.refresh (both
  write into QgsProject.instance()).
- Everything printed comes from the workspace (meta, barangays, POP table, precincts, voting centers, roads) and the
  POP file (its APP rows only). The office line is "Office of the Provincial Election Supervisor, <PROV>". No
  personal name and no document Author on any PDF; the add-on's credit line is not printed.
- Territories whose REMARKS start with TEMPORARY DRAFT (or the older AI DRAFT) are printed as TEMPORARY DRAFT. No
  kit PDF says "AI".
- The maps print on the online satellite basemap when atlas.probe_basemap reaches it; without internet they print
  on a plain background in darker colours, and the report says so. No local mosaic and no Chromium: the how-to is
  drawn by Qt. Ghostscript, when installed, makes the PDFs smaller; without it the imagery prints at a lower dpi.
- Styles go only on memory layers made here (QGIS 4.4.0: a saved style written back onto a live layer corrupts
  memory). The workspace layers of the .qgz are opened here and styled once, as load_workspace styles them.
"""
import datetime
import gc
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import string
import subprocess
import time
import unicodedata
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from qgis.core import (Qgis, QgsApplication, QgsCoordinateTransform, QgsFeature, QgsFeedback, QgsFillSymbol,
                       QgsGeometry, QgsLayoutExporter, QgsLayoutItemMap, QgsLayoutObject, QgsLayoutTable,
                       QgsLineSymbol,
                       QgsPalLayerSettings, QgsProject, QgsProperty, QgsPropertyCollection, QgsRectangle,
                       QgsReferencedRectangle, QgsRuleBasedRenderer, QgsSingleSymbolRenderer, QgsVectorLayer,
                       QgsVectorLayerSimpleLabeling)
from qgis.PyQt.QtCore import QMarginsF, QRectF, QSizeF
from qgis.PyQt.QtGui import (QColor, QFont, QFontDatabase, QPageLayout, QPageSize, QPainter, QPdfWriter,
                             QTextDocument)

from . import basemaps, layouts as L, pop_check, pop_table, precincts, schema, snapshots, styles, workspace
from .compat import flush_deleted, label_property, text_format

# The add-on's visible name and file stem: the BRAND of build notes 1.8, unchanged until the PES decides (question
# 15). The kit's how-to names it because the EO must find that button and that file.
PRODUCT = "COMELEC Cagayan QGIS"
ADDON_STEM = "comelec_cagayan_qgis"
ADDON_ID = "precinct_maker"
HOWTO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kit_template", "howto.html")
HOWTO_PDF = "00_HOW_TO_USE_THIS_KIT.pdf"
TOWN_DPI = 200            # the Cagayan kits' resolutions, with Ghostscript re-encoding the imagery when installed
SHEET_DPI = 150
TOWN_DPI_PLAIN = 150      # without Ghostscript (Windows): lower, so the imagery does not make the PDFs twice as big
SHEET_DPI_PLAIN = 120
DRAFT_PREFIXES = ("TEMPORARY DRAFT", "AI DRAFT")   # REMARKS of a territory not yet adjusted (AI DRAFT: kits of 5 Dec)
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
FONTS = ("Arial", "Liberation Sans", "Helvetica", "DejaVu Sans")   # Windows first; Liberation Sans has Arial's metrics
APP_RE = re.compile(r"^(\d{4})P\d+$")
PAGE_RE = re.compile(rb"/Type\s*/Page(?![s\w])")
OBJ_RE = re.compile(rb"(\d+)\s+\d+\s+obj\b")

# Two looks: on satellite imagery (as the Cagayan kits), and on a plain background when there is no internet.
PALETTES = {
    True: {"brgy": "#ffe600", "label": "#ffffff", "label_buf": "#000000", "territory": "255,255,255,190",
           "own": "0,229,255,255", "own_buf": "#7ff3ff", "dim": "0,0,0,70", "dim_line": "255,255,255,230",
           "major": "255,214,92,255", "minor": "255,255,255,235", "local": "255,255,255,210",
           "path": "255,255,255,190", "road_label": "#ffffff", "road_buf": "#1b1b1b", "background": None,
           "words": "Yellow: barangay boundaries; thin white: precinct territories; magenta: city/municipal boundary; "
                    "gold: main roads; white: other roads.",
           "sheet_words": "Cyan lines: the precinct territories of this barangay."},
    False: {"brgy": "#d98200", "label": "#000000", "label_buf": "#ffffff", "territory": "31,78,140,210",
            "own": "0,110,170,255", "own_buf": "#ffffff", "dim": "0,0,0,18", "dim_line": "110,110,110,255",
            "major": "196,138,0,255", "minor": "105,105,105,255", "local": "150,150,150,255",
            "path": "150,150,150,255", "road_label": "#202020", "road_buf": "#ffffff", "background": "#f6f4ee",
            "words": "Orange: barangay boundaries; thin blue: precinct territories; magenta: city/municipal boundary; "
                     "dark yellow: main roads; grey: other roads.",
            "sheet_words": "Blue lines: the precinct territories of this barangay."},
}
ROAD_CLASS = {"National road": "major", "Provincial road": "major", "City/Municipal road": "minor",
              "Barangay road": "local", "Street": "local", "Alley / Path": "path", "Bridge": "minor"}
MAJOR_NAME = re.compile(r"highway|national road|maharlika|\bnational\b", re.I)


class KitError(Exception):
    """Something the EO must know, in plain words: the text is shown as it is. Nothing was saved."""


class KitExists(KitError):
    """The kit folder or its ZIP is already there: nothing was changed."""


class KitStopped(KitError):
    """The EO pressed Stop. Nothing was saved."""


@dataclass
class KitReport:
    town: str
    province: str
    folder: str                      # the kit folder
    zip_path: str                    # EO_Kit_<Town>.zip next to it
    version: str                     # the add-on's version, as in its ZIP
    files: list = field(default_factory=list)       # file names in the folder, sorted
    pages: dict = field(default_factory=dict)       # PDF name -> pages
    sizes: dict = field(default_factory=dict)       # file name -> bytes (and the folder ZIP's name)
    counts: dict = field(default_factory=dict)
    basemap: object = None           # True: printed on satellite imagery; False: no internet; None: no basemap to try
    still_to_draw: list = field(default_factory=list)   # barangays with fewer territories drawn than POP mothers
    not_on_map: list = field(default_factory=list)      # POP barangays with no outline on the map
    notes: list = field(default_factory=list)            # plain sentences for the EO
    seconds: float = 0.0
    compression: str = ""            # "ghostscript" (installed: imagery re-encoded) or "lower dpi"
    kit_id: str = ""                 # 1.4.0: the kit's ID, in its map file (KIT_ID)
    pop_date: str = ""               # 1.4.0: the POP's report date (YYYY-MM-DD), "" when the file does not state it

    def text(self):
        c = self.counts
        drawn = "all drawn" if c.get("drawn") == c.get("mothers") else f"{c.get('drawn', 0)} drawn"
        lines = [f"{self.town}: the kit is in {os.path.basename(self.folder)} (and {os.path.basename(self.zip_path)}, "
                 f"{self.sizes.get(os.path.basename(self.zip_path), 0) / 1e6:.1f} MB), made in {self.seconds:.0f} s.",
                 f"{c.get('barangays', 0)} barangays, {c.get('mothers', 0)} precinct territories ({drawn}"
                 + (f", {c['drafts']} TEMPORARY DRAFT" if c.get("drafts") else "") + "), "
                 f"{c.get('established', 0)} established precincts, {c.get('voters', 0):,} registered voters."]
        return "\n".join(lines + self.notes)


# --------------------------------------------------------------------------------------------- names and words

def slug(name):
    """'Peñablanca' -> 'Penablanca', 'Lal-lo' -> 'Lal_lo', 'Tuguegarao City' -> 'Tuguegarao_City' (the kits' names)."""
    plain = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode("ascii")
    return workspace.safe_name(plain)


def kit_folder(out_dir, town):
    """The usual kit folder of a town: <out_dir>/EO_Kit_<Town>."""
    return os.path.join(out_dir, f"EO_Kit_{slug(town)}")


def long_date(day):
    return f"{MONTHS[day.month - 1]} {day.day}, {day.year}"   # not strftime: %-d fails on Windows, %B follows locale


def office_line(prov):
    """PROV-R10: from the data, never a person."""
    return f"Office of the Provincial Election Supervisor, {prov}" if prov else \
        "Office of the Provincial Election Supervisor"


_FAMILY = []


def font_family():
    """Arial on Windows; on Linux the first of FONTS that is installed, else Qt's default sans."""
    if not _FAMILY:
        try:
            fams = set(QFontDatabase.families())        # Qt 6: static
        except TypeError:
            fams = set(QFontDatabase().families())      # Qt 5
        _FAMILY.append(next((f for f in FONTS if f in fams), QFont().defaultFamily()))
    return _FAMILY[0]


def _fmt(size, bold=False, color="#000000", buffer=None, italic=False):
    return text_format(size, bold=bold, color=color, family=font_family(), buffer_color=buffer, italic=italic)


def _lab(lay, text, x, y, w, h, size, **kw):
    item = L._label(lay, text, x, y, w, h, size, **kw)
    fmt = _fmt(size, bold=kw.get("bold", False), color=kw.get("color", "#000000"), italic=kw.get("italic", False))
    if hasattr(item, "setTextFormat"):
        item.setTextFormat(fmt)
    else:   # pragma: no cover - QGIS before 3.24
        item.setFont(fmt.toQFont())
    return item


def _txt(v):
    return precincts._txt(v)


def _int(v):
    try:
        return int(float(str(v).replace(",", "")))
    except (TypeError, ValueError):
        return 0


def _split(text):
    return [p for p in re.split(r"[,;\s]+", _txt(text)) if p]


def short_vc(name, town, prov):
    """'X ELEMENTARY SCHOOL, CENTRO 1, SANTA PRAXEDES, CAGAYAN' -> 'X ELEMENTARY SCHOOL, CENTRO 1' (the town and the
    province at the end are dropped; they are on every page already)."""
    parts = [p.strip() for p in _txt(name).split(",")]
    t, p = town.upper(), prov.upper()
    bare = re.sub(r"\s+CITY$", "", t)
    tail = {t, bare, f"CITY OF {bare}", p, f"PROVINCE OF {p}"} - {""}
    while len(parts) > 1 and parts[-1].upper() in tail:
        parts.pop()
    return ", ".join(parts)


# --------------------------------------------------------------------------------------------- the add-on ZIP

def addon_folder():
    return os.path.dirname(os.path.abspath(__file__))


def addon_version(folder=None):
    with open(os.path.join(folder or addon_folder(), "metadata.txt"), encoding="utf-8") as fh:
        m = re.search(r"^version=(.+)$", fh.read(), re.M)
    if not m:
        raise KitError("The add-on's metadata.txt has no version line, so its ZIP cannot be named. Reinstall the "
                       "add-on.")
    return m.group(1).strip()


def addon_files(folder=None):
    """The add-on's own files, relative, '/'-separated, sorted: no __pycache__, compiled or hidden files, no tests."""
    folder = folder or addon_folder()
    out = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith(".") and d != "tests")
        for f in sorted(files):
            if f.startswith(".") or f.endswith((".pyc", ".pyo", ".part")) or re.match(r"^test_.*\.py$", f):
                continue
            out.append(os.path.relpath(os.path.join(root, f), folder).replace(os.sep, "/"))
    return sorted(out)


def write_addon_zip(dst_folder, folder=None):
    """<dst_folder>/comelec_cagayan_qgis-<version>.zip, laid out as dist/'s: one top folder precinct_maker/."""
    folder = folder or addon_folder()
    path = os.path.join(dst_folder, f"{ADDON_STEM}-{addon_version(folder)}.zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
        for rel in addon_files(folder):
            z.write(os.path.join(folder, *rel.split("/")), f"{ADDON_ID}/{rel}")
    return path


# --------------------------------------------------------------------------------------------- files on disk

def _copy_gpkg(src, dst):
    """A consistent copy of the workspace, unsaved journal included (SQLite backup), as one file."""
    try:
        s = sqlite3.connect(Path(src).resolve().as_uri() + "?mode=ro", uri=True)
        d = sqlite3.connect(dst)
        try:
            s.backup(d)
        finally:
            d.close()
            s.close()
    except sqlite3.Error:     # e.g. a WAL file in a read-only folder: copy the files, SQLite replays the journal
        shutil.copyfile(src, dst)
        if os.path.exists(src + "-wal"):
            shutil.copyfile(src + "-wal", dst + "-wal")
    con = sqlite3.connect(dst)
    try:
        con.execute("PRAGMA journal_mode=DELETE")
    finally:
        con.close()


def close_gpkg(path, tries=40):
    """Fold the journal back into the GeoPackage once QGIS has let it go, so the kit holds one self-contained file.
    True when no journal is left."""
    for _ in range(tries):
        try:
            con = sqlite3.connect(path, timeout=2)
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            con.execute("PRAGMA journal_mode=DELETE")
            con.close()
            break
        except sqlite3.OperationalError:
            QgsApplication.processEvents()
            time.sleep(0.1)
    for p in (path + "-wal", path + "-shm"):
        if os.path.exists(p) and os.path.getsize(p) == 0:
            _remove(p)
    return not any(os.path.exists(p) for p in (path + "-wal", path + "-shm"))


def _remove(path, tries=20):
    """Delete a file or folder, trying again while Windows still holds it (QGIS lets go of a layer's file once the
    objects it deletes later are deleted); True when gone."""
    for _ in range(tries):
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.exists(path):
                os.remove(path)
            return True
        except OSError:
            gc.collect()
            flush_deleted()
            QgsApplication.processEvents()
            time.sleep(0.1)
    return not os.path.exists(path)


def _rename(src, dst, tries=40):
    for i in range(tries):
        try:
            os.rename(src, dst)
            return
        except OSError:
            if i == tries - 1:
                raise
            gc.collect()
            flush_deleted()
            QgsApplication.processEvents()
            time.sleep(0.15)


POP_DATE_COLUMN = "POP report date"     # 1.4.0 (decision 3a): every kit's POP_<Town>.csv states its date


def write_pop_csv(src, dst, pop, pop_date=""):
    """POP_<Town>.csv: the POP file's precinct rows with only the columns the add-on reads (pop_check.guess_mapping),
    in the file's own order and headings; title lines, totals and every other column are left out, so no name in
    the POP file is ever copied (build notes, section 0). Returns (APP rows [(precinct, voters, cluster)], note or
    ''). Without a readable POP file, the table is written from the POP stored in the workspace.
    pop_date (1.4.0): the POP's report date (YYYY-MM-DD), written on every row in a last column, "POP report date"
    ("2 July 2026", the form Excel keeps when the file is saved again); empty when not known."""
    import csv
    apps, note = [], ""
    when = pop_check.date_words(pop_date) if pop_date else ""
    try:
        if not src:
            raise ValueError("no POP file")
        headers, rows = pop_check.read_table(src)
        mapping = pop_check.guess_mapping(headers)
        if not mapping.get("precinct"):
            raise ValueError("no precinct column")
        keep = [h for h in headers if h in mapping.values()]
        any_prc = re.compile(pop_check.ANY_PRECINCT_RE)
        out = []
        for r in rows:
            prc = pop_check.normalize_precinct(r.get(mapping["precinct"], ""))
            if not any_prc.match(prc):
                continue
            out.append([r.get(h, "") for h in keep])
            if APP_RE.match(prc):
                apps.append((prc, pop_check._int(r.get(mapping.get("voters") or "", 0)),
                             _txt(r.get(mapping.get("cluster") or "", ""))))
        if not out:
            raise ValueError("no precinct rows")
        with open(dst, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(keep + [POP_DATE_COLUMN])
            w.writerows(row + [when] for row in out)
        return apps, note
    except Exception:  # noqa: BLE001 - any unreadable file: the workspace's own POP stands in
        note = (f"The POP file could not be read, so {os.path.basename(dst)} was written from the POP kept in the map "
                "file (mother precincts with their spin-offs; no APP rows).")
    with open(dst, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["Barangay", "Barangay PSGC", "Established Precinct No.", "Spin-off Precincts",
                    "Clustered Precinct No.", "Registered Voters", "Voting Center", POP_DATE_COLUMN])
        for no in sorted(pop.rows):
            r = pop.rows[no]
            if not r.get("MERGED_INTO"):
                w.writerow([r.get("BRGY") or "", r.get("BRGY_CODE") or "", no, r.get("SPIN_OFFS") or "",
                            r.get("CP_NO") or "", r.get("TOT_RV") if r.get("TOT_RV") is not None else "",
                            r.get("VC_NAME") or "", when])
    return apps, note


# --------------------------------------------------------------------------------------------- what the kit prints

def town_data(ws, pop, apps, town, prov):
    """Per barangay, in POP order (precincts.barangay_order), what the town map and the worksheets print; the POP
    mother precincts of each; the town's totals. Only the POP's own counts: nothing is recounted on the map."""
    from . import voting_centers as VC
    by_key, mother_of = {}, {}
    for no, r in pop.rows.items():
        if r.get("MERGED_INTO") or not pop_table.MOTHER.match(no):
            continue
        k = pop_table._key(r.get("BRGY_CODE"), r.get("BRGY"))
        by_key.setdefault(k, []).append(r)
        mother_of[no[:4]] = k
    app_by = {}
    for prc, rv, cp in apps:
        if prc[:4] in mother_of:
            app_by.setdefault(prc[:4], []).append((prc, rv, cp))
    drawn, drafts = {}, {}
    for f in ws.precincts.getFeatures():
        if _txt(f["PRC_NO"]):
            k = precincts.brgy_key(f)
            drawn[k] = drawn.get(k, 0) + 1
            if _txt(f["REMARKS"]).upper().startswith(DRAFT_PREFIXES):
                drafts[k] = drafts.get(k, 0) + 1
    placed = {VC.norm(f["VC_NAME"]) for f in ws.voting_centers.getFeatures() if _txt(f["VC_NAME"])}
    brgys, mothers, seen = [], [], set()
    for ordinal, b in enumerate(precincts.barangay_order(ws), start=1):
        k = precincts.brgy_key(b)
        seen.add(k)
        rows = sorted(by_key.get(k, []), key=lambda r: r["PRC_NO"])
        vcs, cps, est, rv = [], [], 0, 0
        for r in rows:
            for name in [r.get("VC_NAME")] + [d["vc"] for _s, d in sorted(VC.spins_of(r).items())]:
                if _txt(name) and VC.norm(name) not in [VC.norm(v) for v in vcs]:
                    vcs.append(_txt(name))
            mapps = app_by.get(r["PRC_NO"][:4], [])
            spins = _split(r.get("SPIN_OFFS"))
            for c in _split(r.get("CP_NO")) + [a[2] for a in mapps if a[2]]:
                if c not in cps:
                    cps.append(c)
            est += 1 + len(spins) + len(mapps)
            rv += _int(r.get("TOT_RV")) + sum(a[1] for a in mapps)
            others = ", ".join(spins) + (" · APP " + ", ".join(f"{a[0]} ({a[1]})" for a in mapps) if mapps else "")
            vc_i = next((i for i, v in enumerate(vcs, start=1) if VC.norm(v) == VC.norm(r.get("VC_NAME"))), None)
            mothers.append({"BKEY": k, "ORD": ordinal, "PRC_NO": r["PRC_NO"], "OTHERS": others.strip(" ·"),
                            "CP_NO": ", ".join(_split(r.get("CP_NO"))), "RV": _int(r.get("TOT_RV")),
                            "VC": str(vc_i) if vc_i else ""})
        nums = [int(r["PRC_NO"][:4]) for r in rows]
        vc_list = " · ".join(f"({i}) {short_vc(v, town, prov)}" + ("" if VC.norm(v) in placed else
                                                                     " [not yet on the map]")
                             for i, v in enumerate(vcs, start=1))
        brgys.append({"BRGY": _txt(b["BRGY"]) or k, "BKEY": k, "BRGY_CODE": _txt(b["BRGY_CODE"]) or None,
                      "ORD": ordinal,
                      "N_MOTHER": len(rows), "RANGE": pop_table.ranges(nums) if nums else "", "N_EST": est,
                      "N_CP": len(cps), "RV": rv, "VC_LIST": vc_list or "none in the POP",
                      "N_DRAFT": drafts.get(k, 0), "N_DRAWN": drawn.get(k, 0), "CPS": cps,
                      "geometry": b.geometry() if b.hasGeometry() else None})
    counts = {"barangays": len(brgys), "mothers": sum(b["N_MOTHER"] for b in brgys),
              "drawn": sum(b["N_DRAWN"] for b in brgys), "drafts": sum(b["N_DRAFT"] for b in brgys),
              "established": sum(b["N_EST"] for b in brgys), "voters": sum(b["RV"] for b in brgys),
              "clustered": len({c for b in brgys for c in b["CPS"]}),
              "app": sum(len(v) for v in app_by.values()),
              "voting_centers_placed": ws.voting_centers.featureCount()}
    still = [b["BRGY"] for b in brgys if b["N_DRAWN"] < b["N_MOTHER"]]
    missing = sorted({pop.names.get(k, k) for k in by_key if k not in seen})
    return brgys, mothers, counts, still, missing


def _memory(uri, name, feats):
    lyr = QgsVectorLayer(uri, name, "memory")
    multi = uri.startswith("Multi")
    out = []
    for attrs, geom in feats:
        f = QgsFeature(lyr.fields())
        if geom is not None:
            g = QgsGeometry(geom)
            if multi:
                g.convertToMultiType()
            f.setGeometry(g)
        f.setAttributes(attrs)
        out.append(f)
    lyr.dataProvider().addFeatures(out)
    lyr.updateExtents()
    return lyr


def print_layers(ws, brgys, mothers, pal):
    """The PDFs' own layers, in memory and styled here (never the workspace's): town barangays, worksheet barangays
    (the atlas coverage), POP mother precincts (the table), territories (town / sheet), roads, voting centers, AOR."""
    crs = ws.crs.authid()
    bf = ("field=BRGY:string&field=BKEY:string&field=BRGY_CODE:string&field=ORD:integer&field=N_MOTHER:integer"
          "&field=RANGE:string&field=N_EST:integer&field=N_CP:integer&field=RV:integer&field=VC_LIST:string"
          "&field=N_DRAFT:integer&field=N_DRAWN:integer")
    names = ("BRGY", "BKEY", "BRGY_CODE", "ORD", "N_MOTHER", "RANGE", "N_EST", "N_CP", "RV", "VC_LIST", "N_DRAFT",
             "N_DRAWN")
    rows = [([b[n] for n in names], b["geometry"]) for b in brgys if b["geometry"] is not None]
    t_lyr = _memory(f"MultiPolygon?crs={crs}&{bf}", "Barangays (town map)", rows)
    s_lyr = _memory(f"MultiPolygon?crs={crs}&{bf}", "Barangays (worksheets)", rows)
    m_lyr = _memory("None?field=BKEY:string&field=ORD:integer&field=PRC_NO:string&field=OTHERS:string"
                    "&field=CP_NO:string&field=RV:integer&field=VC:string", "POP mother precincts",
                    [([m[n] for n in ("BKEY", "ORD", "PRC_NO", "OTHERS", "CP_NO", "RV", "VC")], None) for m in mothers])
    prc = [([_txt(f["PRC_NO"]), precincts.brgy_key(f)], f.geometry()) for f in ws.precincts.getFeatures()
           if _txt(f["PRC_NO"]) and f.hasGeometry()]
    pf = f"MultiPolygon?crs={crs}&field=PRC_NO:string&field=BKEY:string"
    pt_lyr = _memory(pf, "Precinct territories (town map)", prc)
    ps_lyr = _memory(pf, "Precinct territories (worksheets)", prc)
    roads = []
    for f in ws.roads.getFeatures():
        if not f.hasGeometry():
            continue
        name = _txt(f["NAME"]) or None
        cls = ROAD_CLASS.get(_txt(f["TYPE"]), "major" if name and MAJOR_NAME.search(name) else "other")
        roads.append(([name, cls], f.geometry()))
    r_lyr = _memory(f"MultiLineString?crs={crs}&field=name:string&field=cls:string", "Roads", roads)
    vcs = [([_txt(f["VC_NAME"]), _txt(f["VC_NATURE"]) or None, _txt(f["BRGY"]), _txt(f["BRGY_CODE"]) or None],
            f.geometry()) for f in ws.voting_centers.getFeatures() if f.hasGeometry()]
    v_lyr = _memory(f"Point?crs={crs}&field=VC_NAME:string&field=VC_NATURE:string&field=BRGY:string"
                    "&field=BRGY_CODE:string", "Voting centers", vcs)
    a_lyr = _memory(f"MultiPolygon?crs={crs}&field=CITY_MUN:string", "City/Municipality boundary",
                    [([""], f.geometry()) for f in ws.aor.getFeatures()])
    _style_town(t_lyr, pal)
    _style_sheet(s_lyr, pal)
    _style_territories(pt_lyr, ps_lyr, pal)
    _style_roads(r_lyr, pal)
    styles.style_voting_centers(v_lyr)
    styles.style_aor(a_lyr)
    return {"town": t_lyr, "sheet": s_lyr, "mothers": m_lyr, "prc_town": pt_lyr, "prc_sheet": ps_lyr,
            "roads": r_lyr, "vcs": v_lyr, "aor": a_lyr}


def _style_town(lyr, pal):
    lyr.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple(
        {"style": "no", "outline_color": pal["brgy"], "outline_width": "0.45"})))
    expr = ('"ORD" || \'. \' || "BRGY" || \'\\n\' || "N_MOTHER" || '
            'if("N_MOTHER" = 1, \' precinct\', \' precincts\')')
    styles._label(lyr, expr, _fmt(6.5, bold=True, color=pal["label"], buffer=pal["label_buf"]),
                  placement=Qgis.LabelPlacement.OverPoint, priority=8)


def _style_sheet(lyr, pal):
    root = QgsRuleBasedRenderer.Rule(None)
    root.appendChild(QgsRuleBasedRenderer.Rule(QgsFillSymbol.createSimple(
        {"style": "no", "outline_color": pal["brgy"], "outline_width": "1.1"}), 0, 0, "@atlas_featureid = $id",
        "This barangay"))
    root.appendChild(QgsRuleBasedRenderer.Rule(QgsFillSymbol.createSimple(
        {"color": pal["dim"], "outline_color": pal["dim_line"], "outline_width": "0.35"}), 0, 0, "ELSE",
        "Neighbouring barangays"))
    lyr.setRenderer(QgsRuleBasedRenderer(root))
    styles._label(lyr, "if(@atlas_featureid = $id, '', \"BRGY\")",
                  _fmt(7, bold=True, color=pal["label"], buffer=pal["label_buf"]),
                  placement=Qgis.LabelPlacement.OverPoint, priority=5)


def _style_territories(town, sheet, pal):
    """Thin lines on the town map; on a barangay page its own territories outlined and numbered."""
    town.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple(
        {"style": "no", "outline_color": pal["territory"], "outline_width": "0.12"})))
    town.setLabelsEnabled(False)
    mine = "\"BKEY\" = attribute(@atlas_feature, 'BKEY')"
    root = QgsRuleBasedRenderer.Rule(None)
    root.appendChild(QgsRuleBasedRenderer.Rule(QgsFillSymbol.createSimple(
        {"style": "no", "outline_color": pal["own"], "outline_width": "0.5"}), 0, 0, mine, "This barangay"))
    sheet.setRenderer(QgsRuleBasedRenderer(root))
    pal_s = QgsPalLayerSettings()
    pal_s.isExpression = True
    pal_s.fieldName = f"if({mine}, \"PRC_NO\", '')"
    pal_s.placement = Qgis.LabelPlacement.OverPoint
    pal_s.setFormat(_fmt(8.5, bold=True, color="#000000", buffer=pal["own_buf"]))
    # every number must print, even on a small map of 20+ territories: overlap rather than drop, smaller text there
    pal_s.placementSettings().setOverlapHandling(Qgis.LabelOverlapHandling.AllowOverlapIfRequired)
    props = QgsPropertyCollection()
    props.setProperty(label_property("Size"), QgsProperty.fromExpression(
        "if(attribute(@atlas_feature, 'N_MOTHER') > 12, 6.5, 8.5)"))
    pal_s.setDataDefinedProperties(props)
    sheet.setLabeling(QgsVectorLayerSimpleLabeling(pal_s))
    sheet.setLabelsEnabled(True)


def _style_roads(lyr, pal):
    root = QgsRuleBasedRenderer.Rule(None)
    for expr, key, width, dash, max_scale in (
            ("\"cls\" = 'major'", "major", "0.9", None, 0),
            ("\"cls\" = 'minor'", "minor", "0.55", None, 0),
            ("\"cls\" = 'other'", "minor", "0.35", None, 0),
            ("\"cls\" = 'local'", "local", "0.35", None, 60000),
            ("\"cls\" = 'path'", "path", "0.3", "dash", 40000)):
        props = {"line_color": pal[key], "line_width": width}
        if dash:
            props["line_style"] = dash
        root.appendChild(QgsRuleBasedRenderer.Rule(QgsLineSymbol.createSimple(props), 0, max_scale, expr))
    lyr.setRenderer(QgsRuleBasedRenderer(root))
    pal_r = QgsPalLayerSettings()
    pal_r.fieldName = "name"
    pal_r.placement = Qgis.LabelPlacement.Curved
    pal_r.setFormat(_fmt(6.5, bold=True, color=pal["road_label"], buffer=pal["road_buf"]))
    props = QgsPropertyCollection()
    props.setProperty(label_property("Show"), QgsProperty.fromExpression(
        "\"name\" IS NOT NULL AND (\"cls\" = 'major' OR @map_scale < 30000)"))
    pal_r.setDataDefinedProperties(props)
    lyr.setLabeling(QgsVectorLayerSimpleLabeling(pal_r))
    lyr.setLabelsEnabled(True)


# --------------------------------------------------------------------------------------------- layouts

def framed_extent(rect, w, h, margin=0.04):
    """rect grown by margin and to the frame's shape, so the map item starts with the right aspect ratio."""
    rect = QgsRectangle(rect)
    rect.grow(max(rect.width(), rect.height()) * margin)
    want = w / h
    if rect.width() / max(rect.height(), 1e-9) < want:
        d = (rect.height() * want - rect.width()) / 2
        rect.setXMinimum(rect.xMinimum() - d)
        rect.setXMaximum(rect.xMaximum() + d)
    else:
        d = (rect.width() / want - rect.height()) / 2
        rect.setYMinimum(rect.yMinimum() - d)
        rect.setYMaximum(rect.yMaximum() + d)
    return rect


def _dd(item, name, expr):
    """Data-defined position/size, evaluated per atlas page (a smaller map for a long precinct table)."""
    holder = getattr(QgsLayoutObject, "DataDefinedProperty", QgsLayoutObject)
    prop = getattr(holder, name)
    item.dataDefinedProperties().setProperty(prop, QgsProperty.fromExpression(expr))
    item.refreshDataDefinedProperty(prop)


def _white_box(lay, x, y, w, h):
    return L._box(lay, x, y, w, h, fill="255,255,255,225", stroke="#555555", width=0.2)


def _scalebar(lay, m, x, y, w, h, size):
    sb = L._scalebar(lay, m, x, y, w, h, font=size)
    if hasattr(sb, "setTextFormat"):
        sb.setTextFormat(_fmt(size))
    return sb


def _table_fonts(tab, head, body):
    if hasattr(tab, "setContentTextFormat"):
        tab.setHeaderTextFormat(_fmt(head, bold=True))
        tab.setContentTextFormat(_fmt(body))


def _map_background(m, pal):
    if pal["background"]:
        m.setBackgroundEnabled(True)
        m.setBackgroundColor(QColor(pal["background"]))


def kit_sources(meta, pop_csv, day):
    """What a kit is made from (1.4.0): (pop date YYYY-MM-DD or "", the KIT_SOURCES dict). The POP's date is the one
    recorded when it was imported, else the one its file states (pop_check.pop_date: a DATE column, title lines, an
    _index.csv beside it)."""
    have = pop_csv and os.path.isfile(pop_csv)
    name = os.path.basename(pop_csv) if pop_csv else (meta.get("pop_file") or "")
    same = bool(name) and name == meta.get("pop_file")
    date = (meta.get("pop_date") if same else "") or (pop_check.pop_date(pop_csv)["date"] if have else "") or ""
    sha = (meta.get("pop_sha256") if same else "") or ""
    if not sha and have:
        with open(pop_csv, "rb") as fh:
            sha = hashlib.sha256(fh.read()).hexdigest()
    return date, {"boundaries": meta.get("SOURCE") or "", "map_file_created": meta.get("CREATED") or "",
                  "pop_file": name, "pop_date": date, "pop_sha256": sha,
                  "roads": meta.get("ROADS_SOURCE") or "", "roads_date": meta.get("ROADS_DATE") or "",
                  "addon_version": addon_version(), "issued": f"{day:%Y-%m-%d}"}


def sources_text(ctx, imagery):
    pop = ""
    if "pop_date" in ctx:                  # 1.4.0 (decision 3a): the POP's date on every map
        pop = (f" of {pop_check.date_words(ctx['pop_date'])}" if ctx["pop_date"]
               else " (POP date not stated in the file)")
    return (f"Sources: precinct targets, the COMELEC Project of Precincts (POP){pop}; barangay boundaries as supplied to the "
            "office (indicative, not official); roads and voting center positions as recorded in the town's map file "
            "(approximate; many roads unnamed)" + ("; imagery © Google" if imagery else
                                                   "; no satellite imagery (no internet when the kit was made)")
            + f". Map projection {ctx['projection']}. Prepared {ctx['prepared']} by the {ctx['office']}.")


def town_layout(project, ws, ctx, lyrs, base, pal):
    lay = L._new_layout(project, "Kit - town map", "A3", landscape=True, transient=True)
    W, H = 420, 297
    L._box(lay, 4, 4, W - 8, H - 8, fill="255,255,255,0", width=0.6)
    crs = ws.measure_crs
    tr = QgsCoordinateTransform(ws.crs, crs, project)
    mx, my, mw, mh = 8, 8, 284, H - 16
    ext = framed_extent(tr.transformBoundingBox(ws.aor.extent()), mw, mh)
    layers = [lyrs["town"], lyrs["prc_town"], lyrs["roads"], lyrs["aor"]] + ([base] if base else [])
    m = L._map(lay, mx, my, mw, mh, layers, crs, "town_map", ext)
    _map_background(m, pal)
    _white_box(lay, mx + mw - 17, my + 3, 14, 17)
    L._north_arrow(lay, m, mx + mw - 15.5, my + 4, 11)
    _white_box(lay, mx + 3, my + mh - 16, 96, 13)
    _scalebar(lay, m, mx + 5, my + mh - 14.5, 90, 10, 7)

    x, w = 298, 114
    esc = L._esc
    _lab(lay, "Republic of the Philippines", x, 8, w, 5, 8, align="center")
    _lab(lay, "COMMISSION ON ELECTIONS", x, 12.5, w, 7, 13, bold=True, align="center")
    _lab(lay, esc(ctx["office"]), x, 19.5, w, 5, 8, align="center")
    _lab(lay, esc(ctx["town"]).upper(), x, 27, w, 10, 18, bold=True, align="center")
    _lab(lay, esc(ctx["where"]), x, 37, w, 5, 8.5, align="center")
    drafts = ctx["counts"]["drafts"]
    _lab(lay, "BARANGAYS AND " + ("TEMPORARY DRAFT " if drafts else "") + "PRECINCT TERRITORIES", x, 42.5, w, 9,
         10.5, bold=True, align="center")
    L._box(lay, x, 52, w, 11, fill="255,236,236,255", stroke="#c00000", width=0.4)
    _lab(lay, "WORKING MAP – FOR PRECINCT APPORTIONMENT\nNot an official precinct map", x, 52.8, w, 10, 8,
         bold=True, align="center", color="#c00000")
    c = ctx["counts"]
    drawn = "all drawn" if c["drawn"] == c["mothers"] else f"{c['drawn']} drawn"
    _lab(lay, f"{c['barangays']} barangays · {c['mothers']} precinct territories (mother precincts): {drawn}"
              + (f", {drafts} temporary drafts" if drafts else "") + "\n"
              f"{c['established']} established precincts · {c['clustered']} clustered precincts · "
              f"{c['voters']:,} registered voters", x, 64.5, w, 10, 8, align="center")
    n = max(1, c["barangays"])
    font = 6.0 if n <= 48 else max(4.0, 6.0 * 48 / n)    # one page for the long lists of other provinces' towns
    cols = [("No.", '"ORD"', 7), ("Barangay", '"BRGY"', 44), ("Territories", '"N_MOTHER"', 11),
            ("POP mother precincts", '"RANGE"', 32), ("Voters", "format_number(\"RV\", 0)", 13)]
    widths = L._fit([cw for _h, _e, cw in cols], w, margin=0.5)
    tab = L._table(lay, lyrs["town"], [(h, e, wd) for (h, e, _), wd in zip(cols, widths)], x, 76, w, H - 76 - 36,
                   sort_expr='"ORD"', font=font)
    tab.setCellMargin(0.5)
    _table_fonts(tab, font, font)
    words = ("Each barangay is divided into as many territories as it has mother precincts in the POP. "
             + ("Territories marked TEMPORARY DRAFT are a starting point, sized to the POP and not to where the voters "
                "live, for the Election Officer to adjust; " if drafts else "")
             + "spin-off and APP precincts share their mother precinct's territory (RA 8189 s.6). "
             + pal["words"] + " ")
    _lab(lay, esc(words + sources_text(ctx, base is not None)), x, H - 34, w, 26, 6, color="#333333")
    return lay


def sheet_layout(project, ws, ctx, lyrs, base, pal):
    lay = L._new_layout(project, "Kit - barangay worksheets", "A4", landscape=False, transient=True)
    W, H = 210, 297
    esc = L._esc
    n_brgy = ctx["counts"]["barangays"]
    L._box(lay, 4, 4, W - 8, H - 8, fill="255,255,255,0", width=0.5)
    _lab(lay, f"Republic of the Philippines · COMMISSION ON ELECTIONS · {esc(ctx['office'])}", 8, 6.5, 194, 5, 7,
         align="center")
    _lab(lay, "WORKING MAP – FOR PRECINCT APPORTIONMENT (not an official precinct map)", 8, 10.5, 194, 5, 7,
         bold=True, align="center", color="#c00000")
    _lab(lay, "BARANGAY [% upper(\"BRGY\") %]", 8, 16, 140, 9, 15, bold=True)
    _lab(lay, f"[% \"ORD\" %] of {n_brgy} (POP order)\n{esc(ctx['town'])}"
              + (f" · {esc(ctx['district'])}" if ctx["district"] else ""), 120, 16.5, 82, 9, 7.5, align="right")
    L._box(lay, 8, 27, 194, 13, fill="255,248,200,255", stroke="#b08900", width=0.35)
    _lab(lay, "[% CASE WHEN \"N_MOTHER\" = 0 THEN 'No precinct of the POP in this barangay' "
              "WHEN \"N_MOTHER\" = 1 THEN 'One precinct territory: ' || \"RANGE\" || ' (the whole barangay)' "
              "WHEN \"N_DRAFT\" > 0 THEN \"N_MOTHER\" || ' precinct territories, TEMPORARY DRAFT (adjust the lines): ' "
              "|| \"RANGE\" ELSE \"N_MOTHER\" || ' precinct territories: ' || \"RANGE\" END %]",
         10, 27.8, 190, 6, 10.5, bold=True)
    _lab(lay, "[% \"N_EST\" %] established precincts · [% \"N_CP\" %] clustered precincts · "
              "[% format_number(\"RV\", 0) %] registered voters (Project of Precincts)", 10, 33.6, 190, 5.5, 8)
    crs = ws.measure_crs
    tr = QgsCoordinateTransform(ws.crs, crs, project)
    # Up to 12 precincts fit under a 140 mm map; each further row takes ROW mm from the map (down to 70 mm).
    mx, my, mw, mh, row = 8, 42, 194, 140, 6.0
    extra = f"min(70, max(0, \"N_MOTHER\" - 12) * {row})"
    layers = [lyrs["vcs"], lyrs["prc_sheet"], lyrs["sheet"], lyrs["roads"], lyrs["aor"]] + ([base] if base else [])
    m = L._map(lay, mx, my, mw, mh, layers, crs, "sheet_map",
               framed_extent(tr.transformBoundingBox(ws.aor.extent()), mw, mh))
    _map_background(m, pal)
    m.setAtlasDriven(True)
    m.setAtlasScalingMode(QgsLayoutItemMap.AtlasScalingMode.Auto)
    m.setAtlasMargin(0.15)
    _dd(m, "ItemHeight", f"{mh} - {extra}")
    _white_box(lay, mx + mw - 13, my + 2, 11, 14)
    L._north_arrow(lay, m, mx + mw - 12, my + 3, 9)
    # Below the map, so it never covers the barangay: voting centers on the left, scale bar on the right.
    vcl = _lab(lay, "Voting center (VC): [% \"VC_LIST\" %]", 8, my + mh + 1.5, 124, 9, 6.8)
    _dd(vcl, "PositionY", f"{my + mh + 1.5} - {extra}")
    sb = _scalebar(lay, m, 136, my + mh + 1.5, 64, 8, 6.5)
    _dd(sb, "PositionY", f"{my + mh + 1.5} - {extra}")
    cols = [("Precinct", '"PRC_NO"', 15), ("Spin-offs / APP", '"OTHERS"', 30), ("Cluster", '"CP_NO"', 14),
            ("Voters", '"RV"', 12), ("VC", '"VC"', 8),
            ("Territory: sitios / puroks / streets (check the lines, write here)", "''", 115)]
    widths = L._fit([cw for _h, _e, cw in cols], 194, margin=1.4)
    ty = my + mh + 11.5
    tab = L._table(lay, lyrs["mothers"], [(h, e, wd) for (h, e, _), wd in zip(cols, widths)], 8, ty, 194, 270 - ty,
                   feature_filter="\"BKEY\" = attribute(@atlas_feature, 'BKEY')", sort_expr='"PRC_NO"')
    tab.setCellMargin(1.4)
    tab.setHeaderMode(QgsLayoutTable.HeaderMode.AllFrames)
    tab.setEmptyTableMessage("No precinct of the POP in this barangay")
    _table_fonts(tab, 6.8, 7.5)
    frame = tab.frame(0)
    _dd(frame, "PositionY", f"{ty} - {extra}")
    _dd(frame, "ItemHeight", f"{270 - ty} + {extra}")
    words = (pal["sheet_words"] + " Where they are marked TEMPORARY DRAFT they are sized to the POP, not to where the "
             "voters live. Redraw a line where a precinct's voters really live, and write each precinct's sitios, "
             "puroks or streets in the table. Spin-off and APP precincts share their mother precinct's territory "
             "(RA 8189 s.6). ")
    _lab(lay, esc(words + sources_text(ctx, base is not None)), 8, 272, 120, 19, 5.5, color="#333333")
    _lab(lay, "Election Officer:\n\n______________________________\nSignature over printed name     Date",
         132, 273, 70, 18, 7)
    atlas = lay.atlas()
    atlas.setCoverageLayer(lyrs["sheet"])
    atlas.setEnabled(True)
    atlas.setSortFeatures(True)
    atlas.setSortExpression('"ORD"')
    atlas.setPageNameExpression('"BRGY"')
    return lay


def pdf_pages(path):
    """Pages of a PDF: its distinct page objects. A georeferenced QGIS export repeats a page object in an appended
    update, so the page dictionaries alone would count it twice."""
    with open(path, "rb") as fh:
        data = fh.read()
    seen = set()
    for m in PAGE_RE.finditer(data):
        objs = list(OBJ_RE.finditer(data, max(0, m.start() - 4096), m.start()))
        seen.add(objs[-1].group(1) if objs else m.start())
    return len(seen)


def ghostscript():
    """Ghostscript's program when it is installed (optional: it only makes the PDFs smaller), else None."""
    for exe in ("gs", "gswin64c", "gswin32c"):
        found = shutil.which(exe)
        if found:
            return found
    return None


def compress_pdf(path, gs):
    """Re-encode the imagery's JPEGs with Ghostscript (about a third of the size; the text stays text). The PDF is
    replaced only by a smaller one; any failure keeps it as it is. True when replaced."""
    out = path + ".gs.pdf"
    hide = {"creationflags": 0x08000000} if os.name == "nt" else {}   # CREATE_NO_WINDOW: no console flashes up
    try:
        subprocess.run([gs, "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.6",
                        "-dPassThroughJPEGImages=false", "-dDownsampleColorImages=false",
                        "-dAutoFilterColorImages=false", "-dColorImageFilter=/DCTEncode", f"-sOutputFile={out}", path],
                       check=True, capture_output=True, timeout=1800, **hide)   # nosec B603 - a fixed argument list, no shell
        if 0 < os.path.getsize(out) < os.path.getsize(path):
            os.replace(out, path)
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    _remove(out)
    return False


def _export(lay, path, dpi, feedback=None):
    res, err = L.export_atlas_pdf(lay, path, dpi, feedback)
    if res == QgsLayoutExporter.ExportResult.Canceled:
        raise KitStopped("Stopped. Nothing was saved.")
    if res != QgsLayoutExporter.ExportResult.Success or not os.path.exists(path):
        raise KitError(f"{os.path.basename(path)} could not be made" + (f" ({err})" if err else "") +
                       ". Nothing was saved. Check that the disk is not full, then make the kit again.")


def howto_pdf(path, ctx, imagery, addon_name, version):
    """The how-to page from kit_template/howto.html, drawn by Qt (QTextDocument on a QPdfWriter): A4, no page
    numbers, no Author."""
    c = ctx["counts"]
    drafts = c["drafts"]
    values = {
        "town": ctx["town"], "office": ctx["office"], "where": ctx["where"], "slug": ctx["slug"],
        "n_brgy": c["barangays"], "n_mother": c["mothers"], "n_est": c["established"], "rv": f"{c['voters']:,}",
        "drawn": ("all drawn" if c["drawn"] == c["mothers"] else f"{c['drawn']} drawn")
        + (f", {drafts} temporary drafts" if drafts else ""),
        "draft_sentence": ("The territories marked <b>TEMPORARY DRAFT</b> were drawn by the add-on as a starting "
                           "point, sized to each precinct's share of the POP voters." if drafts else
                           "The territories on the map are the ones drawn so far in the map file."),
        "background": "on satellite imagery" if imagery else "on a plain background",
        "addon": addon_name, "product": PRODUCT, "version": version, "prepared": ctx["prepared"],
        "font": font_family(),
        "imagery": ("Satellite imagery on the maps © Google." if imagery else
                    "The maps were printed without satellite imagery (no internet when the kit was made)."),
    }
    raw = {"draft_sentence"}   # our own markup; every other value is text
    with open(HOWTO, encoding="utf-8") as fh:
        page = string.Template(fh.read()).substitute(
            {k: (str(v) if k in raw else html.escape(str(v), quote=False)) for k, v in values.items()})
    writer = QPdfWriter(path)
    writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    writer.setPageMargins(QMarginsF(13, 9, 13, 8), QPageLayout.Unit.Millimeter)
    writer.setResolution(300)
    writer.setTitle(f"How to use this kit: {ctx['town']}")
    writer.setCreator("")
    doc = QTextDocument()
    doc.documentLayout().setPaintDevice(writer)
    doc.setDefaultFont(QFont(font_family(), 9))
    doc.setDocumentMargin(0)
    doc.setHtml(page)
    size = QSizeF(writer.width(), writer.height())
    doc.setPageSize(size)
    painter = QPainter(writer)
    try:
        for i in range(doc.pageCount()):
            if i:
                writer.newPage()
            painter.save()
            painter.translate(0, -i * size.height())
            doc.drawContents(painter, QRectF(0, i * size.height(), size.width(), size.height()))
            painter.restore()
    finally:
        painter.end()
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise KitError(f"{HOWTO_PDF} could not be made. Nothing was saved. Check that the disk is not full.")
    return doc.pageCount()


# --------------------------------------------------------------------------------------------- the project (.qgz)

def write_project(project, layers, gpkg, qgz, town):
    """The kit's QGIS project, as load_workspace would set it up but in `project` (never the EO's): the workspace
    layers with their roles, aliases, styles and forms, snapping, the basemaps, a default view on the town. Paths
    relative. Returns (Workspace, setup problems)."""
    from . import blocks, forms
    root = project.layerTreeRoot()
    group = root.insertGroup(0, f"{PRODUCT}: {town}")
    for role, lyr in layers.items():
        lyr.setCustomProperty(workspace.ROLE_KEY, role)
        project.addMapLayer(lyr, False)
        group.addLayer(lyr)
    ws = workspace.Workspace(dict(layers), gpkg)
    for lyr in ws.layers.values():
        for name, alias in schema.ALIASES.items():
            i = lyr.fields().indexOf(name)
            if i >= 0:
                lyr.setFieldAlias(i, alias)
    project.setCrs(ws.crs)
    project.setEllipsoid("EPSG:7030")
    problems = []
    steps = [("street blocks", lambda: blocks.has_table(gpkg) and blocks.add_to_project(ws, blocks.open_layer(gpkg),
                                                                                         project)),
             ("styles", lambda: styles.apply_all(ws)), ("forms", lambda: forms.configure_all(ws)),
             ("snapping", lambda: workspace.configure_editing(project, ws))]
    for key in ("google_satellite", "esri_imagery", "namria"):
        steps.append((f"basemap {key}", lambda key=key: _add_basemap(project, key)))
    for name, step in steps:
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - a cosmetic step: the project still opens; the report says so
            problems.append(f"{name}: {exc}")
    project.setTitle(f"{PRODUCT}: {town} (precinct apportionment kit)")
    # A project saved without a map window has no view: QGIS would open it blank, zoomed nowhere (the kits once did).
    view = QgsRectangle(ws.aor.extent())
    view.grow(max(view.width(), view.height()) * 0.03)
    project.viewSettings().setDefaultViewExtent(QgsReferencedRectangle(view, ws.crs))
    project.viewSettings().setPresetFullExtent(QgsReferencedRectangle(view, ws.crs))   # "Zoom Full" = the town
    storage = getattr(getattr(Qgis, "FilePathType", None), "Relative", None)
    if storage is not None and hasattr(project, "setFilePathStorage"):
        project.setFilePathStorage(storage)
    else:   # pragma: no cover - QGIS before 3.22
        project.writeEntryBool("Paths", "/Absolute", False)
    if not project.write(qgz):
        raise KitError(f"The QGIS project {os.path.basename(qgz)} could not be written ({project.error()}). Nothing "
                       "was saved.")
    return ws, problems


def _add_basemap(project, key):
    lyr = basemaps.add_basemap(key, project)
    if lyr is not None and key != "google_satellite":
        node = project.layerTreeRoot().findLayer(lyr.id())
        if node is not None:
            node.setItemVisibilityChecked(False)


# --------------------------------------------------------------------------------------------- make_kit

class _Steps:
    """progress(text, percent) and Stop between and inside the steps."""

    def __init__(self, progress, cancelled):
        self.progress, self.cancelled = progress, cancelled

    def at(self, text, pct):
        self.stop_if_asked()
        if self.progress is not None:
            self.progress(text, float(pct))

    def stop_if_asked(self):
        if self.cancelled is not None and self.cancelled():
            raise KitStopped("Stopped. Nothing was saved.")

    def feedback(self, text, start, span, pages):
        """A QgsFeedback for one atlas export: its progress mapped to [start, start + span] and Stop passed on."""
        fb = QgsFeedback()

        def changed(p):
            done = min(pages, int(p * pages / 100.0) + 1) if pages else 0
            if self.progress is not None:
                self.progress(f"{text}: {done} of {pages}", start + span * p / 100.0)
            if self.cancelled is not None and self.cancelled():
                fb.cancel()
        fb.progressChanged.connect(changed)
        fb._keep = changed     # the slot lives as long as the feedback
        return fb


def make_kit(gpkg, pop_csv, kit_dir, progress=None, cancelled=None, probe=None, day=None):
    """Make the kit of the town workspace `gpkg` in the folder `kit_dir` (usually kit_folder(out_dir, town)), and
    `kit_dir`.zip next to it. pop_csv: the town's POP file (its APP rows are counted; its precinct rows become
    POP_<Town>.csv), or None. progress(text, percent) and cancelled() -> bool are optional. probe(project, ws) ->
    True/False/None tests the online basemap (default atlas.probe_basemap). Returns a KitReport; raises KitExists,
    KitStopped or KitError (plain words). Stop or a failure leaves nothing behind; the workspace is only read."""
    from . import atlas
    t0 = time.time()
    steps = _Steps(progress, cancelled)
    day = day or datetime.date.today()
    gpkg = os.path.abspath(gpkg)
    final = os.path.abspath(kit_dir)
    parent, name = os.path.dirname(final), os.path.basename(final)
    zpath = final + ".zip"
    if not os.path.isfile(gpkg):
        raise KitError(f"The map file {os.path.basename(gpkg)} was not found. Nothing was made.")
    if os.path.exists(final) or os.path.exists(zpath):
        there = name if os.path.exists(final) else os.path.basename(zpath)
        raise KitExists(f"A kit is already there: {there} in {parent}. Nothing was changed. Move or rename it, or "
                        "choose another folder, then make the kit again.")
    try:
        os.makedirs(parent, exist_ok=True)
    except OSError as exc:
        raise KitError(f"The kit cannot be saved in {parent}: {exc.strerror or exc}. Choose a folder on this computer "
                       "that is not read-only.") from None
    tmp, ztmp = final + ".part", zpath + ".part"
    for p in (tmp, ztmp):
        _remove(p)
    project = lay = None
    try:
        steps.at("Copying the map file", 1)
        os.makedirs(tmp)
        meta = workspace.read_meta(gpkg)
        town = meta.get("CITY_MUN") or os.path.basename(gpkg).replace("_Precincts.gpkg", "")
        prov, district = meta.get("PROV") or "", meta.get("DIST") or ""
        s = slug(town)
        kit_gpkg = os.path.join(tmp, f"{s}_Precincts.gpkg")
        _copy_gpkg(gpkg, kit_gpkg)
        pop = pop_table.load(kit_gpkg)
        pop_date, sources = kit_sources(meta, pop_csv, day)
        apps, pop_note = write_pop_csv(pop_csv, os.path.join(tmp, f"POP_{s}.csv"), pop, pop_date)
        report = KitReport(town=town, province=prov, folder=final, zip_path=zpath, version=addon_version())
        # 1.4.0: the kit's ID, edition (the day it is issued) and sources; the record of full-mode use starts empty
        report.kit_id, report.pop_date = f"{s.upper()}-{day:%Y%m%d}-{uuid.uuid4().hex[:6].upper()}", pop_date
        kit_meta = {"KIT_ID": report.kit_id, "KIT_VERSION": f"{day:%Y-%m-%d}",
                    "KIT_SOURCES": json.dumps(sources, ensure_ascii=False, sort_keys=True), "mode_log": "",
                    # a kit made from a map that was sent back, or that the office received: a new kit, not that one
                    snapshots.RETURNED_KEY: "", snapshots.RECEIVED_KEY: ""}
        if pop_date and sources["pop_file"] == meta.get("pop_file"):
            kit_meta["pop_date"] = pop_date      # imported before 1.4.0: the kit's maps print the date too
        workspace.write_meta(kit_gpkg, **kit_meta)
        if pop_note:
            report.notes.append(pop_note)
        if not pop:
            report.notes.append("The map file has no POP: import the POP (step 3) before making the kit, or the "
                                "worksheets have no precincts to print.")

        steps.at("Writing the QGIS project", 6)
        try:
            layers = workspace.check_workspace(kit_gpkg)
        except RuntimeError as exc:
            raise KitError(f"{exc} Nothing was made.") from None
        project = QgsProject()
        ws, problems = write_project(project, layers, kit_gpkg, os.path.join(tmp, f"{s}_Precincts.qgz"), town)
        report.notes += [f"The QGIS project was saved without its {p.split(':')[0]} ({p.split(':', 1)[1].strip()})."
                         for p in problems]
        brgys, mothers, counts, report.still_to_draw, report.not_on_map = town_data(ws, pop, apps, town, prov)
        report.counts = counts
        if not brgys:
            raise KitError(f"The map file of {town} has no barangays, so there is nothing to print. Nothing was made.")

        steps.at("Checking the internet for the satellite background", 10)
        try:
            ok = (probe or atlas.probe_basemap)(project, ws)
        except Exception:  # noqa: BLE001 - a probe error is no internet
            ok = False
        report.basemap = ok
        base = L._basemap(project) if ok else None
        imagery = base is not None
        if ok is False:
            report.notes.append("No internet: the maps were printed without the satellite background (on a plain "
                                "background). Make the kit again when the computer is online to have the imagery.")
        elif ok is None:
            report.notes.append("The maps were printed without a satellite background (no online basemap to use).")
        pal = PALETTES[imagery]
        gs = ghostscript()
        town_dpi, sheet_dpi = (TOWN_DPI, SHEET_DPI) if gs else (TOWN_DPI_PLAIN, SHEET_DPI_PLAIN)
        report.compression = "ghostscript" if gs else "lower dpi"
        zone = ws.measure_crs.description() or ws.measure_crs.authid()
        where = " · ".join(p for p in (district, f"Province of {prov}" if prov else "") if p)
        ctx = {"town": town, "slug": s, "office": office_line(prov), "district": district, "where": where,
               "prepared": long_date(day), "projection": zone, "counts": counts, "pop_date": pop_date}
        project.setTitle(f"{town}: precinct apportionment kit")   # the PDFs' Title (the .qgz is already saved)
        lyrs = print_layers(ws, brgys, mothers, pal)
        for lyr in lyrs.values():   # after the .qgz is written: the kit's project carries none of these
            project.addMapLayer(lyr, False)

        town_pdf = os.path.join(tmp, f"01_{s}_Town_Map.pdf")
        steps.at("Printing the town map", 14)
        lay = town_layout(project, ws, ctx, lyrs, base, pal)
        _export(lay, town_pdf, town_dpi)
        lay = None
        steps.at("Printing the barangay worksheets", 30)
        sheets_pdf = os.path.join(tmp, f"02_{s}_Barangay_Worksheets.pdf")
        lay = sheet_layout(project, ws, ctx, lyrs, base, pal)
        _export(lay, sheets_pdf, sheet_dpi, steps.feedback("Printing the barangay worksheets", 30, 50, len(brgys)))
        lay = None
        if gs and imagery:
            steps.at("Making the PDFs smaller", 80)
            for pdf in (town_pdf, sheets_pdf):
                compress_pdf(pdf, gs)
                steps.stop_if_asked()

        steps.at("Writing the how-to page", 86)
        addon_name = f"{ADDON_STEM}-{report.version}.zip"
        howto_pdf(os.path.join(tmp, HOWTO_PDF), ctx, imagery, addon_name, report.version)
        steps.at("Packing the add-on", 88)
        write_addon_zip(tmp)

        steps.at("Closing the map file", 90)
        project.clear()
        del ws, layers, lyrs, base
        project = None
        gc.collect()
        QgsApplication.processEvents()
        if not close_gpkg(kit_gpkg):
            raise KitError(f"The map file copy {os.path.basename(kit_gpkg)} is still in use, so the kit cannot be "
                           "finished. Nothing was saved. Close other programs using it and make the kit again.")
        try:
            snapshots.mark_as_issued(kit_gpkg)   # last: what the kit's map holds as it is issued
        except OSError as exc:
            raise KitError(f"{exc} Nothing was saved.") from None

        steps.at("Packing the kit", 92)
        report.files = sorted(os.listdir(tmp))
        with zipfile.ZipFile(ztmp, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
            for f in report.files:
                steps.stop_if_asked()
                z.write(os.path.join(tmp, f), f"{name}/{f}")
        steps.stop_if_asked()
        for f in report.files:
            report.sizes[f] = os.path.getsize(os.path.join(tmp, f))
            if f.lower().endswith(".pdf"):
                report.pages[f] = pdf_pages(os.path.join(tmp, f))
        try:
            _rename(tmp, final)
        except OSError as exc:
            raise KitError(f"The kit folder could not get its name {name} ({exc.strerror or exc}). Nothing was saved. "
                           "Close any window showing the folder and make the kit again.") from None
        try:
            _rename(ztmp, zpath)
        except OSError as exc:
            _remove(final)
            raise KitError(f"{os.path.basename(zpath)} could not be saved ({exc.strerror or exc}). Nothing was saved. "
                           "Make the kit again.") from None
        report.sizes[os.path.basename(zpath)] = os.path.getsize(zpath)
        if report.pages.get(f"02_{s}_Barangay_Worksheets.pdf", 0) > len(brgys):
            report.notes.append("Some barangays have more precincts than fit on one worksheet: their table continues "
                                "on the next page.")
        if report.pages.get(f"01_{s}_Town_Map.pdf", 1) > 1:
            report.notes.append("The town's barangay table continues on a second page of the town map.")
        if report.still_to_draw:
            report.notes.append("Fewer territories drawn than the POP's mother precincts in "
                                f"{len(report.still_to_draw)} "
                                f"barangays: {', '.join(report.still_to_draw)}.")
        if report.not_on_map:
            report.notes.append(f"POP barangays not on the map (no page): {', '.join(report.not_on_map)}.")
        report.seconds = time.time() - t0
        return report
    except BaseException:
        lay = None              # a layout goes before its project
        if project is not None:
            project.clear()
            project = None
        gc.collect()
        QgsApplication.processEvents()
        for p in (ztmp, tmp):
            _remove(p)
        raise
