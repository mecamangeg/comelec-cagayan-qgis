"""Print layouts for COMELEC precinct maps.

* Barangay precinct map (atlas, one page per barangay), modelled on the COMELEC QGIS
  Manual Ch. 7 layout: title, north arrow, double-box scale bar in metres, scale and CRS
  text, legend, location map, logo, Election Officer block. Adds the precinct table.
* Barangay map (atlas, one page per barangay) exactly as the manual's Ch. 7 builds it by hand
  ("BARANGAY MAP OF ..."): A2 landscape, the barangay outlined in orange and its neighbours
  greyed, roads and voting centers styled as in Module I, a zebra-framed coordinate grid in
  degrees and minutes, map background #f0f6f6, and the Module IV items.
* Individual precinct map (atlas, one page per precinct) for posting at the door of the
  polling place (RA 8189 s.4), with the territory described in streets/blocks/sitios.
* City/municipal precinct map (BP 881 s.151): the whole area, its precincts, streets
  and polling places, with a barangay summary table.
"""
import os

from qgis.core import (QgsApplication, QgsExpression, QgsFillSymbol, QgsLayoutExporter, QgsLayoutFrame,
                       QgsLayoutItemAttributeTable, QgsLayoutItemLabel, QgsLayoutItemLegend, QgsLayoutItemMap,
                       QgsLayoutItemPage,
                       QgsLayoutItemPicture, QgsLayoutItemScaleBar, QgsLayoutMeasurement, QgsLayoutMultiFrame,
                       QgsLayoutPoint, QgsLayoutSize, QgsLayoutTable, QgsLayoutTableColumn, QgsMapLayerStyle,
                       QgsPrintLayout, QgsProject, QgsRectangle, QgsRenderContext, QgsRuleBasedRenderer, Qgis)
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor

from .compat import distance_unit_meters, no_geometry_flag, text_format
from .styles import ATLAS_BRGY_KEY, BRGY_KEY, HIGHLIGHT

NAMES = {"barangay": "COMELEC Cagayan QGIS - Barangay precinct maps",
         "brgymap": "COMELEC Cagayan QGIS - Barangay maps (manual Chapter 7)",
         "precinct": "COMELEC Cagayan QGIS - Individual precinct maps (polling place door)",
         "overview": "COMELEC Cagayan QGIS - City-Municipal precinct map"}
PAPERS = {"A4": (297, 210), "A3": (420, 297), "A2": (594, 420), "A1": (841, 594)}
MM = Qgis.LayoutUnit.Millimeters if hasattr(Qgis, "LayoutUnit") else 0
NORTH_ARROW = ":/images/north_arrows/layout_default_north_arrow.svg"
GRID_STEPS_MIN = (0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60)   # grid intervals in minutes: one decimal labels them


# --------------------------------------------------------------------------- item helpers

def _move(item, x, y, w, h):
    item.attemptMove(QgsLayoutPoint(x, y, MM))
    item.attemptResize(QgsLayoutSize(w, h, MM))


# Question 16 (the PES, 10 Dec: "smaller map"): a barangay with LONG_TABLE precincts or more prints its precinct table
# under the map, as wide as the map, and the map is made shorter by what the table needs. In Tuguegarao City every
# barangay of 9 precincts or fewer fits its table beside the map, some of 10 do not, and every one of 13 or more ran
# on to a second or third page. Sizes are millimetres on A3 and scale with the paper.
LONG_TABLE = 10
ROW_MM = 4.6            # one precinct row on one line (6.5 pt text with its margins), with room for a few that wrap
UNDER_HEAD_MM = 14.0    # the space above the map's bottom edge, the table's title and its column headings
MIN_MAP_MM = 120.0      # the map is never shorter
MAX_UNDER = 24          # the most precincts the table under the map holds on one page (25 rows fit at A3); a barangay
                        # with more gets the shortest map and a table that continues on the next pages (Check first
                        # says so)


def long_table_expression():
    """True on a page whose barangay prints its precinct table under the map: the drawn mother precincts the totals
    count (TOT_M_PRC, as the table lists them), read from the atlas feature so it works in a table's filter too."""
    return f"coalesce(attribute(@atlas_feature, 'TOT_M_PRC'), 0) >= {LONG_TABLE}"


def _data_defined(item, name, expr):
    """A position, size or other property of a layout item evaluated on each atlas page."""
    from qgis.core import QgsLayoutObject, QgsProperty
    prop = getattr(getattr(QgsLayoutObject, "DataDefinedProperty", QgsLayoutObject), name)
    item.dataDefinedProperties().setProperty(prop, QgsProperty.fromExpression(expr))
    item.refreshDataDefinedProperty(prop)


def _most_precincts(ws):
    """The most precincts (TOT_M_PRC) of any barangay of the town."""
    from qgis.core import QgsFeatureRequest
    req = QgsFeatureRequest().setFlags(no_geometry_flag()).setSubsetOfAttributes(["TOT_M_PRC"], ws.barangays.fields())
    return max((int(f["TOT_M_PRC"] or 0) for f in ws.barangays.getFeatures(req)), default=0)


def _shown_when(item, expr):
    """The item prints only on the pages where expr is true (it stays in the layout, so the designer shows it)."""
    _data_defined(item, "ExcludeFromExports", f"NOT ({expr})")


def _label(layout, text, x, y, w, h, size, bold=False, align="left", valign="top", color="#000000",
           italic=False, item_id=None):
    lab = QgsLayoutItemLabel(layout)
    lab.setText(text)
    fmt = text_format(size, bold=bold, color=color, italic=italic)
    if hasattr(lab, "setTextFormat"):
        lab.setTextFormat(fmt)
    else:
        lab.setFont(fmt.toQFont())
    lab.setHAlign({"left": Qt.AlignmentFlag.AlignLeft, "center": Qt.AlignmentFlag.AlignHCenter,
                   "right": Qt.AlignmentFlag.AlignRight}[align])
    lab.setVAlign({"top": Qt.AlignmentFlag.AlignTop, "middle": Qt.AlignmentFlag.AlignVCenter,
                   "bottom": Qt.AlignmentFlag.AlignBottom}[valign])
    lab.setMarginX(1)
    lab.setMarginY(0.5)
    layout.addLayoutItem(lab)
    _move(lab, x, y, w, h)
    if item_id:
        lab.setId(item_id)
    return lab


def _box(layout, x, y, w, h, fill="255,255,255,255", stroke="#000000", width=0.35):
    from qgis.core import QgsLayoutItemShape
    shape = QgsLayoutItemShape(layout)
    shape.setShapeType(QgsLayoutItemShape.Shape.Rectangle)
    shape.setSymbol(QgsFillSymbol.createSimple({"color": fill, "outline_color": stroke, "outline_width": str(width)}))
    layout.addLayoutItem(shape)
    _move(shape, x, y, w, h)
    return shape


def _map(layout, x, y, w, h, layers, crs, item_id, extent=None):
    m = QgsLayoutItemMap(layout)
    m.setId(item_id)
    layout.addLayoutItem(m)
    _move(m, x, y, w, h)
    m.setCrs(crs)
    m.setLayers(layers)
    m.setKeepLayerSet(True)
    if extent is not None:
        # Start with an extent shaped like the frame: an atlas keeps the shape of the previous
        # extent, and a mismatched default shape would shrink the map frame on every page.
        m.zoomToExtent(extent)
    m.setFrameEnabled(True)
    m.setFrameStrokeWidth(QgsLayoutMeasurement(0.5, MM))
    return m


def _north_arrow(layout, map_item, x, y, size, svg=None):
    pic = QgsLayoutItemPicture(layout)
    pic.setPicturePath(svg or NORTH_ARROW)
    pic.setLinkedMap(map_item)
    try:
        pic.setSvgFillColor(QColor("#0a54f2"))  # manual Ch.7: north arrow fill #0a54f2
    except AttributeError:
        pass
    layout.addLayoutItem(pic)
    _move(pic, x, y, size, size)
    return pic


def _scalebar(layout, map_item, x, y, w, h, font=8):
    sb = QgsLayoutItemScaleBar(layout)
    sb.setStyle("Double Box")  # as in the manual
    sb.setLinkedMap(map_item)
    sb.setUnits(distance_unit_meters())
    sb.setUnitLabel("m")
    sb.setMapUnitsPerScaleBarUnit(1)
    if hasattr(sb, "setTextFormat"):
        sb.setTextFormat(text_format(font))
    layout.addLayoutItem(sb)
    sb.applyDefaultSize()  # resets segment counts, so set them afterwards
    sb.setNumberOfSegments(2)
    sb.setNumberOfSegmentsLeft(2)  # manual Ch.7: 2 left, 2 right
    # Fit width: segments follow the map scale on every atlas page instead of a fixed length.
    mode = getattr(getattr(Qgis, "ScaleBarSegmentSizeMode", None), "FitWidth", None)  # QGIS 3.40+
    if mode is None:
        from qgis.core import QgsScaleBarSettings
        mode = QgsScaleBarSettings.SegmentSizeFitWidth  # QGIS 3.34
    sb.setSegmentSizeMode(mode)
    sb.setMinimumBarWidth(w * 0.45)
    sb.setMaximumBarWidth(w * 0.9)
    if hasattr(sb, "refreshSegmentMillimeters"):
        sb.refreshSegmentMillimeters()
    sb.resizeToMinimumWidth()
    sb.attemptMove(QgsLayoutPoint(x, y, MM))
    return sb


def _under(sb, gap=0.0):
    """Top of the free space under a scale bar. Its box is taller than what it draws, but the drawn bar
    reaches below a fixed offset at some fonts, so read its real minimum height (mm)."""
    try:
        h = sb.minimumSize().height()
    except (AttributeError, TypeError):  # pragma: no cover
        h = sb.sizeWithUnits().height()
    return sb.positionWithUnits().y() + h + gap


def _legend(layout, map_item, layers, x, y, w, h, title="LEGEND", font=8, columns=2, title_font=None):
    leg = QgsLayoutItemLegend(layout)
    leg.setTitle(title)
    leg.setColumnCount(columns)
    leg.setEqualColumnWidth(True)
    leg.setLinkedMap(map_item)
    sync = getattr(getattr(Qgis, "LegendSyncMode", None), "Manual", None)
    if sync is not None and hasattr(leg, "setSyncMode"):  # QGIS 4
        leg.setSyncMode(sync)
    else:  # QGIS 3.34
        leg.setAutoUpdateModel(False)
    root = leg.model().rootGroup()
    root.removeAllChildren()
    for lyr in layers:
        node = root.addLayer(lyr)
        try:  # the rule labels say what each symbol is; the layer title only costs space
            from qgis.core import QgsLegendRenderer, QgsLegendStyle
            QgsLegendRenderer.setNodeLegendStyle(node, QgsLegendStyle.Style.Hidden)
        except (ImportError, AttributeError):
            pass
    try:
        leg.setLegendFilterByMapEnabled(True)  # manual: show only items inside linked map
    except AttributeError:
        pass
    try:
        from qgis.core import QgsLegendStyle
        leg.rstyle(QgsLegendStyle.Style.Title).setTextFormat(
            text_format(font + 4 if title_font is None else title_font, bold=True))
        for st in (QgsLegendStyle.Style.Subgroup, QgsLegendStyle.Style.SymbolLabel):
            leg.rstyle(st).setTextFormat(text_format(font))
    except Exception:  # noqa: BLE001 - legend styling API differs between versions
        pass   # nosec B110
    leg.setResizeToContents(False)
    layout.addLayoutItem(leg)
    _move(leg, x, y, w, h)
    leg.setFrameEnabled(False)
    return leg


def _table(layout, layer, columns, x, y, w, h, feature_filter=None, sort_expr=None, font=7, k=1.0):
    """columns: [(heading, expression, width_mm)]. Expressions use coalesce() so empty cells print blank. k scales
    the cell margins and grid lines with the paper, as font does, so a table on A4 is the A3 one made smaller and
    holds the same rows (with margins of a fixed size, A4 rows were a tenth taller and long tables ran on)."""
    table = QgsLayoutItemAttributeTable.create(layout)
    layout.addMultiFrame(table)
    table.setVectorLayer(layer)
    cols = []
    for head, expr, width in columns:
        col = QgsLayoutTableColumn(head)
        col.setAttribute(expr)
        col.setWidth(width)
        cols.append(col)
    table.setColumns(cols)
    if sort_expr:
        try:
            sc = QgsLayoutTableColumn()
            sc.setAttribute(sort_expr)
            sc.setSortOrder(Qt.SortOrder.AscendingOrder)
            table.setSortColumns([sc])
        except (AttributeError, TypeError):
            pass
    if feature_filter:
        table.setFilterFeatures(True)
        table.setFeatureFilter(feature_filter)
    table.setMaximumNumberOfFeatures(1000)
    table.setCellMargin(0.8 * k)
    table.setGridStrokeWidth(table.gridStrokeWidth() * k)
    table.setWrapBehavior(QgsLayoutTable.WrapBehavior.WrapText)
    if hasattr(table, "setContentTextFormat"):
        table.setHeaderTextFormat(text_format(font, bold=True))
        table.setContentTextFormat(text_format(font))
    table.setEmptyTableBehavior(QgsLayoutTable.EmptyTableMode.ShowMessage)
    table.setEmptyTableMessage("No precincts drawn yet")
    # A long table continues in the same place on extra pages instead of being cut off.
    table.setResizeMode(QgsLayoutMultiFrame.ResizeMode.RepeatUntilFinished)
    frame = QgsLayoutFrame(layout, table)
    _move(frame, x, y, w, h)
    table.addFrame(frame)
    return table


def _fit(widths, total, margin=0.8):
    """Scale column widths so columns + cell margins fill exactly `total` mm."""
    usable = total - 2 * margin * len(widths) - 1
    k = usable / float(sum(widths))
    return [wd * k for wd in widths]


def _locator_style(layer):
    """Style XML for the location map: the atlas barangay in red, the others light grey (read from a copy of the
    layer, see _style_xml)."""
    def apply(copy):
        root = QgsRuleBasedRenderer.Rule(None)
        root.appendChild(QgsRuleBasedRenderer.Rule(
            QgsFillSymbol.createSimple({"color": "#fe0303", "outline_style": "no"}), 0, 0,  # manual: #fe0303, no stroke
            f"@atlas_featureid IS NOT NULL AND ({HIGHLIGHT})", "Location"))
        root.appendChild(QgsRuleBasedRenderer.Rule(
            QgsFillSymbol.createSimple({"color": "#e8e8e8", "outline_color": "#9a9a9a", "outline_width": "0.15"}),
            0, 0, "ELSE", "Other barangays"))
        copy.setRenderer(QgsRuleBasedRenderer(root))
        copy.setLabelsEnabled(False)
    return _style_xml(layer, apply)


def _remove(project, name):
    mgr = project.layoutManager()
    old = mgr.layoutByName(name)
    if old:
        mgr.removeLayout(old)


def _new_layout(project, name, paper, landscape=True, transient=False):
    """A new print layout. transient=True (the barangay atlas, ATL-S2): it is never added to the project's layout list,
    so a layout of the same name, edited by an expert, is never replaced; the caller holds it until its export returns."""
    if not transient:
        _remove(project, name)
    layout = QgsPrintLayout(project)
    layout.initializeDefaults()
    layout.setName(name)
    orient = QgsLayoutItemPage.Orientation.Landscape if landscape else QgsLayoutItemPage.Orientation.Portrait
    layout.pageCollection().page(0).setPageSize(paper, orient)
    if not transient:
        project.layoutManager().addLayout(layout)
    return layout


def _basemap(project):
    for lyr in project.layerTreeRoot().checkedLayers():
        if lyr.customProperty("precinct_maker/basemap"):
            return lyr
    for lyr in project.mapLayers().values():
        if lyr.customProperty("precinct_maker/basemap"):
            return lyr
    return None


def _esc(text):
    return (text or "").replace("[%", "[ %")


def _header(layout, ws, s, x, y, w, scale):
    """Republic / COMMISSION ON ELECTIONS / office lines, with the optional logo on the left."""
    logo = s.get("logo_path") or ""
    if logo and os.path.exists(logo):
        pic = QgsLayoutItemPicture(layout)
        pic.setPicturePath(logo)
        layout.addLayoutItem(pic)
        _move(pic, x, y, 22 * scale, 22 * scale)
    m = ws.meta
    _label(layout, "Republic of the Philippines", x, y, w, 5 * scale, 10 * scale, align="center")
    _label(layout, "COMMISSION ON ELECTIONS", x, y + 4.5 * scale, w, 8 * scale, 16 * scale, bold=True,
           align="center")
    office = f"Office of the Election Officer, {_esc(m.get('CITY_MUN', ''))}, {_esc(m.get('PROV', ''))}"
    if m.get("DIST"):
        office += f" ({_esc(m.get('DIST'))})"
    _label(layout, office, x, y + 12 * scale, w, 6 * scale, 10 * scale, align="center")


SIGN_LINE = "____________________"


def _signatures(layout, s, x, y, w, scale, font=8):
    """Titles only, over a line to sign by hand (the PES's rule, question 3 of 5 Dec 2026): no personal name is ever
    printed. Names saved by 1.2 (eo_name, pes_name) are ignored, not deleted."""
    half = w / 2
    prep = f"Prepared by:\n\n\n{SIGN_LINE}\n{_esc(s.get('eo_title') or 'Election Officer')}"
    noted = f"Noted by:\n\n\n{SIGN_LINE}\n{_esc(s.get('pes_title') or 'Provincial Election Supervisor')}"
    _label(layout, prep, x, y, half - 2, 24 * scale, font * scale)
    _label(layout, noted, x + half, y, half - 2, 24 * scale, font * scale)


def _meta(ws):
    from . import workspace
    try:
        return workspace.read_meta(ws.gpkg) if ws is not None else {}
    except Exception:  # noqa: BLE001 - a footnote never stops a map
        return {}


WAITING_EACH = 3                       # up to this many waiting barangays are named with a line each
WAITING_ROOM = 280                     # more: this many characters of names, so the footnote's last lines still print


def _waiting_lines(waiting):
    """The barangays that wait for a corrected POP ({key: pop_import's record}), for the whole town's line: one each
    while they are few; else together, by the POP they keep ('15 barangays keep the POP of 1 May 2026 and wait for a
    corrected POP: Alinunu, Bagu ...')."""
    from . import pop_check
    rows = sorted(waiting.values(), key=lambda w: w["brgy"])
    if len(rows) <= WAITING_EACH:
        return [waiting_line(w) for w in rows]
    by_date, out, room = {}, [], WAITING_ROOM
    for w in rows:
        by_date.setdefault(w.get("pop_date") or "", []).append(w["brgy"])
    for day, names in sorted(by_date.items()):
        shown = []
        for name in names:
            room -= len(name) + 2
            if room < 0:
                break
            shown.append(name)
        left = len(names) - len(shown)
        date = pop_check.date_words(day)
        one = len(names) == 1
        out.append(f"{len(names)} barangay{'' if one else 's'} keep{'s' if one else ''} "
                   + (f"the POP of {date}" if date else "an earlier POP, date not stated,")
                   + f" and wait{'s' if one else ''} for a corrected POP"
                   + (f": {', '.join(shown)}" + (f" and {left} more" if left else "") if shown else ""))
    return out


def pop_line(ws, key=None):
    """The POP the map was made from (1.4.0, decision 3a): 'POP of 2 July 2026 (POP_Abulug.csv)', or 'POP date not
    stated in the file (POP_Abulug.csv, imported 5 December 2026)'; '' when no POP file is recorded.
    Mixed POP (phase 2): the barangays that wait for a corrected POP follow, each with its own POP ('Linao East: POP of
    1 May 2026, waits for a corrected POP'), or together when they are many (_waiting_lines). key: one barangay's page:
    its own line when it waits, else the town's."""
    from . import pop_check, pop_import
    meta = _meta(ws)
    name = (meta.get("pop_file") or "").strip()
    if not name:
        return ""
    date = pop_check.date_words(meta.get("pop_date") or "")
    if date:
        line = f"POP of {date} ({name})"
    else:
        loaded = pop_check.date_words((meta.get("pop_loaded_at") or "")[:10])
        line = f"POP date not stated in the file ({name}" + (f", imported {loaded})" if loaded else ")")
    waiting = pop_import.waiting_of(meta)
    if key is not None:
        return waiting_line(waiting[key]) if key in waiting else line
    return "; ".join([line] + _waiting_lines(waiting))


def waiting_line(w):
    """One barangay that waits for a corrected POP, as the maps name its POP."""
    from . import pop_check
    date = pop_check.date_words(w.get("pop_date") or "")
    return f"{w['brgy']}: " + (f"POP of {date}" if date else "earlier POP, date not stated") + \
        ", waits for a corrected POP"


# the key a page's barangay is known by (precincts.brgy_key): its PSGC code, else its name; atlas pages of barangays
# and of precincts both have the two fields
PAGE_KEY = ("coalesce(nullif(trim(to_string(attribute(@atlas_feature, 'BRGY_CODE'))), ''), "
            "trim(to_string(attribute(@atlas_feature, 'BRGY'))))")


def _pop_text(ws, per_page=False):
    """The POP part of the Data sources line. On the pages of an atlas (per_page), with barangays that wait for a
    corrected POP, an expression: each page names its own barangay's POP, the others the town's."""
    from . import pop_import
    line = pop_line(ws)
    waiting = pop_import.waiting_of(_meta(ws)) if per_page and line else {}
    if not waiting:
        return _esc(line)
    town = pop_line(ws, key="")           # a page of a barangay that does not wait: the town's POP only
    pairs = ", ".join(f"{QgsExpression.quotedString(k)}, {QgsExpression.quotedString(waiting_line(w))}"
                      for k, w in sorted(waiting.items()))
    return f"[% coalesce(map_get(map({pairs}), {PAGE_KEY}), {QgsExpression.quotedString(town)}) %]"


def _footnote(s, legal, ws=None, per_page=False):
    src = s.get("data_sources") or "Barangay boundaries: PSA/NAMRIA (COD-AB); imagery: Google; precincts: COMELEC"
    pop = _pop_text(ws, per_page)
    addr = s.get("office_address") or ""
    return (f"{_esc(addr)}\nData sources: {_esc(src)}{'; ' + pop if pop else ''}\n{legal}\n"
            "Precinct territories are for the assignment of voters only and do not settle political or "
            "administrative boundaries. Generated [%format_date(now(), 'MMMM d, yyyy')%] with COMELEC Cagayan QGIS.")


# --------------------------------------------------------------------------- layouts

def barangay_layout(ws, s, project=None, measure=False):
    """The Barangay precinct maps (atlas). measure=True leaves out every item that does not set where the main map
    and the precinct tables are or how big: Check first seeks each page of that copy (atlas._measure_pages), since a
    seek refreshes every item of a layout."""
    project = project or QgsProject.instance()
    deco = not measure
    paper = s.get("paper", "A3")
    W, H = PAPERS[paper]
    k = W / 420.0  # design at A3, scale to other papers
    lay = _new_layout(project, NAMES["barangay"], paper, transient=bool(s.get("transient")))
    mgn = 8 * k
    right_w = 118 * k
    map_w = W - 3 * mgn - right_w
    rx = mgn * 2 + map_w

    if deco:
        _box(lay, mgn / 2, mgn / 2, W - mgn, H - mgn, fill="255,255,255,0", width=0.6)
        _header(lay, ws, s, mgn, mgn, map_w, k)
        _label(lay, "PRECINCT MAP OF BARANGAY [% upper(\"BRGY\") %]", mgn, mgn + 18 * k, map_w, 12 * k, 22 * k,
               bold=True, align="center", valign="middle")

    layers = [ws.voting_centers, ws.places, ws.roads, ws.precincts, ws.barangays, ws.aor]
    base = _basemap(project) if s.get("basemap", True) else None
    top = mgn + 32 * k
    if s.get("draft_keys"):        # the barangay atlas: room for the DRAFT band above the map, never over it
        if deco:
            _draft_mark(lay, s["draft_keys"], mgn, top, map_w, 8 * k, k)
        top += 10 * k
    main = _map(lay, mgn, top, map_w, H - mgn - top, layers + ([base] if base else []),
                ws.crs, "main_map", ws.aor.extent())
    main.setAtlasDriven(True)
    main.setAtlasScalingMode(QgsLayoutItemMap.AtlasScalingMode.Auto)
    main.setAtlasMargin(0.08)

    y = mgn
    if deco:
        _label(lay, "[% upper(\"BRGY\") %]", rx, y, right_w, 9 * k, 16 * k, bold=True, align="center")
        _label(lay, f"{_esc(ws.meta.get('CITY_MUN', ''))}, {_esc(ws.meta.get('PROV', ''))}", rx, y + 9 * k, right_w,
               6 * k, 10 * k, align="center")
        _label(lay, "PSGC: [% coalesce(\"BRGY_CODE\", '-') %]   |   Precincts: [% coalesce(\"TOT_M_PRC\", 0) %] "
                    "mother, [% coalesce(\"TOT_D_PRC\", 0) %] spin-off   |   Clustered: [% coalesce(\"TOT_CPS\", 0) %]"
                    "   |   Registered voters: [% format_number(coalesce(\"TOT_RV\", 0), 0) %]",
               rx, y + 16 * k, right_w, 10 * k, 7.5 * k, align="center")
    y += 28 * k

    loc_h = 50 * k
    if deco:
        locator = _map(lay, rx, y, right_w, loc_h, [ws.barangays, ws.aor], ws.crs, "location_map")
        locator.setKeepLayerStyles(True)
        locator.setLayerStyleOverrides({ws.barangays.id(): _locator_style(ws.barangays)})
        ext = QgsRectangle(ws.aor.extent())
        ext.scale(1.08)
        locator.zoomToExtent(ext)
        _label(lay, "LOCATION MAP", rx + 1.5 * k, y + 1 * k, 40 * k, 6 * k, 9 * k, bold=True)
    y += loc_h + 3 * k

    if deco:
        _north_arrow(lay, main, rx, y, 16 * k)
    sb = _scalebar(lay, main, rx + 20 * k, y + 1 * k, right_w - 20 * k, 10 * k, font=7 * k)
    sy = _under(sb)       # the scale bar's real height places the legend and the table below it
    if deco:
        _label(lay, "SCALE 1:[% format_number(item_variables('main_map')['map_scale'], 0) %]",
               rx + 20 * k, sy, right_w - 20 * k, 5 * k, 8 * k)
        _label(lay, "Coordinate Reference System: [% item_variables('main_map')['map_crs'] %] - "
                    "[% item_variables('main_map')['map_crs_description'] %]",
               rx + 20 * k, sy + 4.5 * k, right_w - 20 * k, 5 * k, 7 * k)
    else:
        sb.setLinkedMap(None)   # measured; it need not follow the map on every page
    y = max(y + 21 * k, sy + 10 * k)

    leg_h = 42 * k  # title + 5 rows of 2: the symbols one barangay normally shows
    if deco:
        _legend(lay, main, [ws.precincts, ws.voting_centers, ws.barangays, ws.places, ws.roads], rx, y, right_w,
                leg_h, font=7.5 * k)
    y += leg_h + 2 * k

    foot_h = 46 * k  # signatures, then up to 7 footnote lines
    tbl_h = H - mgn - foot_h - y - 2 * k
    # Territory descriptions run to ten lines each, so they stay on the precinct (door) maps; here they
    # pushed all but two precincts onto extra pages.
    heads = ["Precinct", "Spin-offs", "Clustered", "Voters", "Voting center"]
    exprs = ['"PRC_NO"', "coalesce(\"SPIN_OFFS\", '')", "coalesce(\"CP_NO\", '')",
             "coalesce(to_string(\"TOT_RV\"), '')", "coalesce(\"VC_NAME\", '')"]
    shares = [13, 19, 14, 10, 62]
    # Question 16: a barangay with LONG_TABLE precincts or more prints its table under a smaller map, as wide as the
    # map, so each voting center stays on one line and the table fits the page; the others keep it in this column.
    long_ = long_table_expression()
    side = _table(lay, ws.precincts, list(zip(heads, exprs, _fit(shares, right_w, 0.8 * k))), rx, y + 5.5 * k,
                  right_w, tbl_h - 5.5 * k, feature_filter=f"NOT ({long_}) AND {BRGY_KEY} = {ATLAS_BRGY_KEY}",
                  sort_expr='"PRC_NO"', font=6.5 * k, k=k)
    _shown_when(side.frame(0), f"NOT ({long_})")
    if deco:
        _shown_when(_label(lay, "PRECINCTS IN THIS BARANGAY", rx, y, right_w, 5 * k, 9 * k, bold=True),
                    f"NOT ({long_})")
        _shown_when(_label(lay, "PRECINCTS IN THIS BARANGAY: in the table under the map.", rx, y, right_w, 5 * k,
                           9 * k, bold=True), long_)

    full_h = H - mgn - top
    rows = "coalesce(attribute(@atlas_feature, 'TOT_M_PRC'), 0)"
    many = f"{rows} > {MAX_UNDER}"
    # 10 to MAX_UNDER precincts: the map is shorter by what the table needs, and the table's one frame follows it.
    # More: the shortest map, and a table of fixed size that continues on extra pages in frames the same size (QGIS
    # copies a frame's size into the next, so that table's frame is never resized page by page).
    shrink = (f"(CASE WHEN {many} THEN {full_h - MIN_MAP_MM * k:.2f} WHEN {long_} THEN {UNDER_HEAD_MM * k:.2f} + "
              f"{rows} * {ROW_MM * k:.2f} ELSE 0 END)")
    _data_defined(main, "ItemHeight", f"{full_h:.2f} - {shrink}")
    room = f"max({UNDER_HEAD_MM * k + ROW_MM * k:.2f}, {shrink})"      # under the map; only shown when there
    under_y = f"{top + full_h:.2f} - {room}"
    columns = list(zip(heads, exprs, _fit(shares, map_w, 0.8 * k)))
    # Each table is refreshed on every page, so a town gets only the ones its barangays need (the totals are counted
    # before a layout is made: build_all and plan_atlas recompute them first).
    most = _most_precincts(ws)
    under_tables = []
    if most >= LONG_TABLE:
        under = _table(lay, ws.precincts, columns, mgn, top + full_h - 14 * k, map_w, 14 * k,
                       feature_filter=f"({long_}) AND NOT ({many}) AND {BRGY_KEY} = {ATLAS_BRGY_KEY}",
                       sort_expr='"PRC_NO"', font=6.5 * k, k=k)
        _data_defined(under.frame(0), "PositionY", f"{under_y} + {7.5 * k:.2f}")
        _data_defined(under.frame(0), "ItemHeight", f"{room} - {7.5 * k:.2f}")
        under_tables.append(under)
    if most > MAX_UNDER:
        big_y = top + MIN_MAP_MM * k + 7.5 * k
        under_tables.append(_table(lay, ws.precincts, columns, mgn, big_y, map_w, top + full_h - big_y,
                                   feature_filter=f"({many}) AND {BRGY_KEY} = {ATLAS_BRGY_KEY}", sort_expr='"PRC_NO"',
                                   font=6.5 * k, k=k))
    for t in under_tables:          # empty on the pages where the other table, or the one beside the map, is used
        t.setEmptyTableBehavior(QgsLayoutTable.EmptyTableMode.HideTable)
        t.setHeaderMode(QgsLayoutTable.HeaderMode.AllFrames)
    if deco:
        under_head = _label(lay, "PRECINCTS IN THIS BARANGAY", mgn, top + full_h - 20 * k, map_w, 5 * k, 9 * k,
                            bold=True)
        _data_defined(under_head, "PositionY", f"{under_y} + {2 * k:.2f}")
        _shown_when(under_head, long_)
        fy = H - mgn - foot_h
        _signatures(lay, s, rx, fy, right_w, k)
        _label(lay, _footnote(s, "Prepared pursuant to Sec. 4, R.A. No. 8189 and Sec. 151, B.P. Blg. 881.", ws,
                              per_page=True),
               rx, fy + 25 * k, right_w, foot_h - 25 * k, 6 * k, color="#333333")

    atlas = lay.atlas()
    atlas.setCoverageLayer(ws.barangays)
    atlas.setEnabled(True)
    atlas.setPageNameExpression('"BRGY"')
    atlas.setSortFeatures(True)
    atlas.setSortExpression("lpad(to_string(coalesce(\"POP_ORDER\", 999999)), 7, '0') || upper(\"BRGY\")")
    _atlas_filter(atlas, 'coalesce("TOT_M_PRC", 0) > 0' if s.get("only_with_precincts", True) else "",  # not mapped
                  _one_barangay(s))                                                   # yet: skipped
    atlas.setFilenameExpression("'Precinct_Map_Brgy_' || regexp_replace(\"BRGY\", '[^A-Za-z0-9]+', '_')")
    return lay



DRAFT_TEXT = "DRAFT - NOT FINAL"
DRAFT_VAR = "pm_draft"
ALL_PAGES = "*"


def draft_expression():
    """True on a page marked DRAFT: the layout variable @pm_draft holds the barangay keys joined by '|', or '*' for
    every page (a problem of the whole town, such as no POP)."""
    return (f"coalesce(@{DRAFT_VAR}, '') = '{ALL_PAGES}' OR "
            f"array_contains(string_to_array(coalesce(@{DRAFT_VAR}, ''), '|'), to_string({ATLAS_BRGY_KEY}))")


def _draft_mark(layout, keys, x, y, w, h, k):
    """The red DRAFT band (section 1.6): white bold DRAFT - NOT FINAL on red, shown only on the pages whose barangay
    is in @pm_draft, so the clean pages of the same PDF stay clean. The keys are set as the layout variable."""
    from qgis.core import QgsExpressionContextUtils, QgsLayoutObject, QgsProperty
    QgsExpressionContextUtils.setLayoutVariable(layout, DRAFT_VAR, "|".join(str(k_) for k_ in keys))
    lab = _label(layout, f"[% CASE WHEN {draft_expression()} THEN '{DRAFT_TEXT}' ELSE '' END %]", x, y, w, h,
                 14 * k, bold=True, align="center", valign="middle", color="#ffffff")
    lab.setBackgroundEnabled(True)
    lab.setBackgroundColor(QColor("#c62828"))
    lab.setId("draft_mark")
    lab.dataDefinedProperties().setProperty(QgsLayoutObject.DataDefinedProperty.ExcludeFromExports,
                                            QgsProperty.fromExpression(f"NOT ({draft_expression()})"))
    lab.refreshDataDefinedProperty(QgsLayoutObject.DataDefinedProperty.ExcludeFromExports)
    return lab


# --------------------------------------------------------------------------- the manual's barangay map (Ch. 7)

def _one_barangay(s):
    """Atlas filter for the barangays to print. Settings (each key a PSGC code, else the name, as BRGY_KEY gives it):
    only_brgy, one key ('Only the barangay chosen in 2 Draw'); only_brgys, a list (the barangay atlas; an empty list
    prints nothing); exclude_brgys, a list to leave out. All that are given apply."""
    from qgis.core import QgsExpression

    def among(keys):
        return f"{BRGY_KEY} IN ({', '.join(QgsExpression.quotedValue(str(k)) for k in keys)})"
    parts = []
    if s.get("only_brgy"):
        parts.append(f"{BRGY_KEY} = {QgsExpression.quotedValue(s['only_brgy'])}")
    only = s.get("only_brgys")
    if only is not None:
        parts.append(among(only) if only else "FALSE")
    if s.get("exclude_brgys"):
        parts.append(f"NOT ({among(s['exclude_brgys'])})")
    return parts[0] if len(parts) == 1 else " AND ".join(f"({p})" for p in parts)


def _atlas_filter(atlas, *parts):
    parts = [p for p in parts if p]
    atlas.setFilterFeatures(bool(parts))
    atlas.setFilterExpression(" AND ".join(f"({p})" for p in parts))


def _style_xml(layer, apply):
    """Style XML for one layout map only: `apply` styles a copy of the layer and the copy's XML is read, so the map
    canvas and the other layouts never change. A copy, never the layer itself: QGIS 4.4.0 corrupts memory when a
    layer's saved style is written back after its renderer was replaced, and "Make maps" crashed QGIS (5 Dec 2026)."""
    copy = layer.clone()
    apply(copy)
    style = QgsMapLayerStyle()
    style.readFromLayer(copy)
    return style.xmlData()


def _ch7_text(size, color, family, bold=True, buffer_mm=0.0, buffer_opacity=1.0, shadow=False):
    fmt = text_format(size, bold=bold, color=color, family=family,
                      buffer_color="#ffffff" if buffer_mm else None, buffer_size=buffer_mm)
    if buffer_mm:
        buf = fmt.buffer()
        buf.setOpacity(buffer_opacity)
        fmt.setBuffer(buf)
    if shadow:  # Module I 2.10: drop shadow under the lowest label component, 135°, blur 1.5 mm, 70 %
        from qgis.core import QgsTextShadowSettings
        sh = fmt.shadow()
        sh.setEnabled(True)
        sh.setShadowPlacement(QgsTextShadowSettings.ShadowPlacement.ShadowLowest)
        sh.setOffsetAngle(135)
        sh.setBlurRadius(1.5)
        sh.setOpacity(0.7)
        fmt.setShadow(sh)
    return fmt


def _ch7_barangays(k):
    """Module I 1-2: the atlas barangay outlined in orange (#ff7f00, 2 mm) and named in red Arial Bold 25 with a
    buffer and a shadow; the adjoining barangays light grey (#dadad8) at 70 %."""
    from qgis.core import QgsPalLayerSettings, QgsRuleBasedLabeling, QgsSimpleLineSymbolLayer
    selected = "@atlas_featureid IS NOT NULL AND $id = @atlas_featureid"

    def apply(layer):
        sel = QgsFillSymbol()
        sel.deleteSymbolLayer(0)
        line = QgsSimpleLineSymbolLayer(QColor("#ff7f00"), max(0.8, 2.0 * k))   # 2 mm on A2, as in the manual
        line.setPenJoinStyle(Qt.PenJoinStyle.BevelJoin)
        line.setRenderingPass(1)                 # over the neighbours' grey, which would hide half the line
        sel.appendSymbolLayer(line)
        dim = QgsFillSymbol.createSimple({"color": "#dadad8", "outline_color": "#8c8c8c", "outline_width": "0.3"})
        dim.setOpacity(0.7)
        root = QgsRuleBasedRenderer.Rule(None)
        root.appendChild(QgsRuleBasedRenderer.Rule(sel, 0, 0, selected, "Selected barangay"))
        root.appendChild(QgsRuleBasedRenderer.Rule(dim, 0, 0, "ELSE", "Adjoining barangays"))
        renderer = QgsRuleBasedRenderer(root)
        renderer.setUsingSymbolLevels(True)
        layer.setRenderer(renderer)
        pal = QgsPalLayerSettings()
        pal.isExpression = True
        pal.fieldName = 'upper("BRGY")'
        pal.setFormat(_ch7_text(25 * k, "#fe0303", "Arial", buffer_mm=1.5, buffer_opacity=0.7, shadow=True))
        pal.placement = Qgis.LabelPlacement.OverPoint
        pal.centroidInside = True
        pal.autoWrapLength = 18
        pal.priority = 10
        rule = QgsRuleBasedLabeling.Rule(pal)
        rule.setFilterExpression(selected)
        rule.setDescription("Selected barangay")
        lab_root = QgsRuleBasedLabeling.Rule(None)
        lab_root.appendChild(rule)
        layer.setLabeling(QgsRuleBasedLabeling(lab_root))
        layer.setLabelsEnabled(True)
    return apply


def _ch7_roads(k):
    """Module I 3-4: roads apple green (#92cf0e), named in Arial Bold 10 (#0ecfcf)."""
    from qgis.core import QgsLineSymbol, QgsSingleSymbolRenderer
    from .styles import _label as layer_label

    def apply(layer):
        layer.setRenderer(QgsSingleSymbolRenderer(QgsLineSymbol.createSimple(
            {"line_color": "#92cf0e", "line_width": "0.6"})))
        layer_label(layer, '"NAME"', _ch7_text(10 * k, "#0ecfcf", "Arial"), placement=Qgis.LabelPlacement.Curved,
                    priority=2)
    return apply


def _ch7_voting_centers(k):
    """Module I 5-6: the voting centers keep their school symbols; named in Calibri Bold 15 (#0b1ef5), buffer 1 mm."""
    from .styles import _label as layer_label

    def apply(layer):
        layer_label(layer, '"VC_NAME"', _ch7_text(15 * k, "#0b1ef5", "Calibri", buffer_mm=1.0),
                    placement=Qgis.LabelPlacement.AroundPoint, priority=9, wrap=24)
    return apply


def _ch7_grid(m, k):
    """Module III 1: a Cross grid in EPSG:4326, line colour #7c6d6d, Zebra frame 2 mm (margin 0, line 0.3 mm, white
    and black), coordinates in degrees and minutes with suffix, vertical on the left and right. The manual's interval
    (0.008°) is "adjusted to the map size": here a round number of minutes, about 4-8 lines across each page."""
    from qgis.core import QgsCoordinateReferenceSystem, QgsLayoutItemMapGrid as G, QgsLayoutObject, QgsProperty
    g = G("Grid 1", m)
    m.grids().addGrid(g)
    g.setStyle(G.GridStyle.Cross)
    g.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
    g.setIntervalX(0.008)
    g.setIntervalY(0.008)
    steps = ", ".join(f"{v:g}" for v in GRID_STEPS_MIN)
    interval = (f"coalesce(array_first(array_filter(array({steps}), @element / 60 >= "
                f"max(@map_extent_width, @map_extent_height) / 8)), 60) / 60")
    props = g.dataDefinedProperties()
    for prop in (QgsLayoutObject.DataDefinedProperty.MapGridIntervalX,
                 QgsLayoutObject.DataDefinedProperty.MapGridIntervalY):
        props.setProperty(prop, QgsProperty.fromExpression(interval))
    g.setDataDefinedProperties(props)
    g.setCrossLength(3 * k)
    g.setGridLineColor(QColor("#7c6d6d"))
    g.setGridLineWidth(0.3)
    g.setFrameStyle(G.FrameStyle.Zebra)
    g.setFrameWidth(2.0)
    g.setFrameMargin(0.0)
    g.setFramePenSize(0.3)
    g.setFrameFillColor1(QColor("#ffffff"))
    g.setFrameFillColor2(QColor("#000000"))
    g.setAnnotationEnabled(True)
    g.setAnnotationFormat(G.AnnotationFormat.DegreeMinute)
    g.setAnnotationPrecision(1)
    g.setAnnotationFrameDistance(1.0)
    g.setAnnotationTextFormat(text_format(8 * k))
    for side in (G.BorderSide.Left, G.BorderSide.Right, G.BorderSide.Top, G.BorderSide.Bottom):
        g.setAnnotationPosition(G.AnnotationPosition.OutsideMapFrame, side)
        g.setAnnotationDisplay(G.DisplayMode.ShowAll, side)
        vertical = side in (G.BorderSide.Left, G.BorderSide.Right)   # manual: Vertical Ascending, left and right
        g.setAnnotationDirection(G.AnnotationDirection.Vertical if vertical else G.AnnotationDirection.Horizontal,
                                 side)
    m.updateBoundingRect()
    return g


def _manual_north_arrow():
    """NorthArrow_02.svg from QGIS's own SVG folder, as the manual chooses (Module IV 2.4)."""
    for folder in QgsApplication.svgPaths():
        path = os.path.join(folder, "arrows", "NorthArrow_02.svg")
        if os.path.exists(path):
            return path
    return None


def brgymap_layout(ws, s, project=None):
    """The manual's Chapter 7 atlas, one page per barangay of the area (the barangays need no precincts). transient
    (the barangay atlas's Chapter 7 choice): never added to the project's layout list, as barangay_layout."""
    import re
    project = project or QgsProject.instance()
    paper = s.get("brgymap_paper", "A2")
    W, H = PAPERS[paper]
    k = W / 594.0  # the manual's A2 landscape; scaled to other papers
    lay = _new_layout(project, NAMES["brgymap"], paper, transient=bool(s.get("transient")))
    mgn = 10 * k
    right_w = 135 * k
    rx = W - mgn - right_w
    lw = rx - mgn - 6 * k
    gap = 8 * k  # room for the grid's zebra frame and coordinates outside the map frame
    m = ws.meta
    town = _esc(m.get("CITY_MUN", "")).upper()
    # Calibri Bold 30 (Module IV 1.7), smaller only when the longest barangay name would not fit on one line
    longest = max((len(str(f["BRGY"] or "")) for f in ws.barangays.getFeatures()), default=10)
    size = min(30 * k, lw / (0.6 * 0.3528 * (len(f"BARANGAY MAP OF  ({town})") + longest)))

    _box(lay, mgn / 2, mgn / 2, W - mgn, H - mgn, fill="255,255,255,0", width=0.6)
    _label(lay, f"BARANGAY MAP OF [% upper(\"BRGY\") %] ({town})", mgn, mgn, lw, 15 * k, size, bold=True,
           align="center", valign="middle", item_id="title")
    where = f"{_esc(m.get('CITY_MUN', ''))}, {_esc(m.get('PROV', ''))}"
    if m.get("DIST"):
        where += f"   ·   {_esc(m.get('DIST'))}"
    _label(lay, f"{where}   ·   PSGC [% coalesce(\"BRGY_CODE\", '-') %]", mgn, mgn + 15 * k, lw, 7 * k, 12 * k,
           align="center", valign="middle")

    layers = [ws.voting_centers, ws.roads, ws.barangays]
    base = _basemap(project) if s.get("basemap", True) else None
    top = mgn + 22 * k + gap
    main = _map(lay, mgn + gap, top, lw - 2 * gap, H - mgn - gap - top, layers + ([base] if base else []),
                ws.crs, "main_map", ws.aor.extent())
    main.setKeepLayerStyles(True)  # Module III / IV 7: lock layers and their styles
    main.setLayerStyleOverrides({ws.barangays.id(): _style_xml(ws.barangays, _ch7_barangays(k)),
                                 ws.roads.id(): _style_xml(ws.roads, _ch7_roads(k)),
                                 ws.voting_centers.id(): _style_xml(ws.voting_centers, _ch7_voting_centers(k))})
    main.setBackgroundEnabled(True)
    main.setBackgroundColor(QColor("#f0f6f6"))  # Module III 1.10
    main.setAtlasDriven(True)
    main.setAtlasScalingMode(QgsLayoutItemMap.AtlasScalingMode.Auto)
    main.setAtlasMargin(0.10)
    _ch7_grid(main, k)

    y = mgn
    _label(lay, "Republic of the Philippines", rx, y, right_w, 5 * k, 10 * k, align="center")
    _label(lay, "COMMISSION ON ELECTIONS", rx, y + 4.5 * k, right_w, 8 * k, 16 * k, bold=True, align="center")
    office = s.get("office_address") or f"Office of the Election Officer, {_esc(m.get('CITY_MUN', ''))}"
    _label(lay, _esc(office), rx, y + 12.5 * k, right_w, 10 * k, 10 * k, align="center")
    y += 25 * k

    _north_arrow(lay, main, rx, y, 20 * k, svg=_manual_north_arrow())
    sb = _scalebar(lay, main, rx + 24 * k, y + 2 * k, right_w - 24 * k, 10 * k, font=9 * k)
    sy = _under(sb)
    _label(lay, "SCALE 1:[% format_number(item_variables('main_map')['map_scale'], 0) %]",
           rx + 24 * k, sy, right_w - 24 * k, 5.5 * k, 10 * k, bold=True)
    _label(lay, "CRS IDENTIFIER: [% item_variables('main_map')['map_crs'] %]",
           rx + 24 * k, sy + 5.5 * k, right_w - 24 * k, 5 * k, 9 * k)
    y = max(y + 23 * k, sy + 12 * k)

    leg_h = 58 * k
    _legend(lay, main, [ws.barangays, ws.roads, ws.voting_centers], rx, y, right_w, leg_h, font=11 * k, columns=1,
            title_font=20 * k)
    y += leg_h + 3 * k

    info_h = 78 * k
    loc_h = H - mgn - info_h - 4 * k - y
    locator = _map(lay, rx, y, right_w, loc_h, [ws.barangays, ws.aor], ws.crs, "location_map")
    locator.setKeepLayerStyles(True)
    locator.setLayerStyleOverrides({ws.barangays.id(): _locator_style(ws.barangays)})
    ext = QgsRectangle(ws.aor.extent())
    ext.scale(1.08)
    locator.zoomToExtent(ext)
    _label(lay, "Location MAP", rx + 1.5 * k, y + 1 * k, 60 * k, 7 * k, 15 * k, bold=True)
    y += loc_h + 4 * k

    logo = s.get("logo_path") or ""
    tx = rx
    if logo and os.path.exists(logo):
        pic = QgsLayoutItemPicture(lay)
        pic.setPicturePath(logo)
        lay.addLayoutItem(pic)
        _move(pic, rx, y, 26 * k, 26 * k)
        tx = rx + 29 * k
    prep = (f"Prepared by:\n{SIGN_LINE}\n"   # the title only, as _signatures
            f"{_esc(s.get('eo_title') or 'Election Officer')}\n{_esc(office)}")
    _label(lay, prep, tx, y, rx + right_w - tx, 27 * k, 10 * k)
    src = s.get("data_sources") or ("Barangay boundaries: PSA/NAMRIA (COD-AB); roads: OpenStreetMap contributors; "
                                    "voting centers: COMELEC" + ("; imagery: Google" if base else ""))
    pop = _pop_text(ws, per_page=True)     # 1.4.0: the voting centers' POP and its date (each page's own)
    _label(lay, f"Data sources: {_esc(src)}{'; ' + pop if pop else ''}\n\n"
                "Disclaimer: this map shows the barangays, roads and voting centers "
                "for election purposes only. Its boundaries do not settle political or administrative boundaries.\n"
                "Generated [%format_date(now(), 'MMMM d, yyyy')%] with COMELEC Cagayan QGIS.",
           rx, y + 29 * k, right_w, info_h - 29 * k, 8 * k, color="#333333")

    atlas = lay.atlas()
    atlas.setCoverageLayer(ws.barangays)
    atlas.setEnabled(True)
    atlas.setPageNameExpression('"BRGY"')
    atlas.setSortFeatures(True)
    atlas.setSortExpression("lpad(to_string(coalesce(\"POP_ORDER\", 999999)), 7, '0') || upper(\"BRGY\")")
    _atlas_filter(atlas, _one_barangay(s))
    stem = re.sub(r"[^A-Za-z0-9]+", "_", m.get("CITY_MUN", "") or "Town").strip("_")
    atlas.setFilenameExpression(f"'{stem}_BrgyMAP_' || regexp_replace(\"BRGY\", '[^A-Za-z0-9]+', '_')")
    return lay

def precinct_layout(ws, s, project=None):
    project = project or QgsProject.instance()
    paper = s.get("precinct_paper", "A4")
    W, H = PAPERS[paper][1], PAPERS[paper][0]  # portrait
    k = W / 210.0
    lay = _new_layout(project, NAMES["precinct"], paper, landscape=False)
    mgn = 8 * k
    inner = W - 2 * mgn
    _box(lay, mgn / 2, mgn / 2, W - mgn, H - mgn, fill="255,255,255,0", width=0.6)
    _header(lay, ws, s, mgn, mgn, inner, k * 0.8)
    _label(lay, "PRECINCT MAP", mgn, mgn + 15 * k, inner, 10 * k, 20 * k, bold=True, align="center")
    _label(lay, "Precinct No. [% \"PRC_NO\" %]", mgn, mgn + 24 * k, inner, 10 * k, 18 * k, bold=True,
           align="center", color="#7a0000")
    _label(lay, f"Barangay [% \"BRGY\" %], {_esc(ws.meta.get('CITY_MUN', ''))}, {_esc(ws.meta.get('PROV', ''))}",
           mgn, mgn + 33 * k, inner, 7 * k, 11 * k, align="center")

    layers = [ws.voting_centers, ws.places, ws.roads, ws.precincts, ws.barangays]
    base = _basemap(project) if s.get("basemap", True) else None
    # Bottom-up budget so the blocks never overlap: footnote, signatures, info box, scale/legend row, map.
    foot_y = H - mgn - 14 * k
    sig_y = foot_y - 23 * k
    info_y = sig_y - 47 * k
    leg_y = info_y - 27 * k
    map_top = mgn + 41 * k
    main = _map(lay, mgn, map_top, inner, leg_y - 2 * k - map_top, layers + ([base] if base else []), ws.crs,
                "main_map", ws.aor.extent())
    main.setAtlasDriven(True)
    main.setAtlasScalingMode(QgsLayoutItemMap.AtlasScalingMode.Auto)
    main.setAtlasMargin(0.25)

    _north_arrow(lay, main, mgn, leg_y, 13 * k)
    sb = _scalebar(lay, main, mgn + 16 * k, leg_y + 1 * k, 70 * k, 8 * k, font=7 * k)
    _label(lay, "SCALE 1:[% format_number(item_variables('main_map')['map_scale'], 0) %]",
           mgn + 16 * k, min(_under(sb), info_y - 7 * k), 70 * k, 5 * k, 7.5 * k)
    _legend(lay, main, [ws.precincts, ws.voting_centers, ws.barangays], mgn + 92 * k, leg_y, inner - 92 * k,
            25 * k, font=7 * k)

    info = ("Spin-off precincts: [% coalesce(\"SPIN_OFFS\", 'none') %]\n"
            "Clustered precinct: [% coalesce(\"CP_NO\", '-') %]\n"
            "Voting center: [% coalesce(\"VC_NAME\", '-') %]\n"
            # a spin-off that votes at another school (the POP): voting_centers.SPINS_VAR, one line each
            "[% coalesce(map_get(json_to_map(coalesce(@pm_vc_spins, '{}')), \"PRC_NO\") || '\\n', '') %]"
            "Registered voters: [% format_number(coalesce(\"TOT_RV\", 0), 0) %]\n\n"
            "TERRITORY (streets, street blocks, sitios, puroks):\n[% coalesce(\"COVERAGE\", '(not yet described)') %]")
    _box(lay, mgn, info_y, inner, 45 * k, fill="250,250,250,255", width=0.3)
    _label(lay, info, mgn + 2 * k, info_y + 1.5 * k, inner - 4 * k, 42 * k, 9.5 * k)
    _signatures(lay, s, mgn, sig_y, inner, k * 0.9)
    _label(lay, _footnote(s, "Individual precinct map posted at the door of the polling place pursuant to "
                             "Sec. 4, R.A. No. 8189.", ws, per_page=True), mgn, foot_y, inner, 13 * k, 5.5 * k,
           color="#333333")

    atlas = lay.atlas()
    atlas.setCoverageLayer(ws.precincts)
    atlas.setEnabled(True)
    atlas.setPageNameExpression('"PRC_NO"')
    atlas.setSortFeatures(True)
    atlas.setSortExpression('"PRC_NO"')
    _atlas_filter(atlas, "\"PRC_NO\" IS NOT NULL", _one_barangay(s))
    atlas.setFilenameExpression("'Precinct_' || \"PRC_NO\" || '_' || regexp_replace(\"BRGY\", '[^A-Za-z0-9]+', '_')")
    return lay


def overview_layout(ws, s, project=None):
    project = project or QgsProject.instance()
    paper = s.get("overview_paper", "A2")
    W, H = PAPERS[paper]
    k = W / 594.0
    lay = _new_layout(project, NAMES["overview"], paper)
    mgn = 10 * k
    right_w = 150 * k
    map_w = W - 3 * mgn - right_w
    rx = 2 * mgn + map_w
    _box(lay, mgn / 2, mgn / 2, W - mgn, H - mgn, fill="255,255,255,0", width=0.7)
    _header(lay, ws, s, mgn, mgn, map_w, k * 1.2)
    title = f"PRECINCT MAP OF {_esc(ws.meta.get('CITY_MUN', '')).upper()}, {_esc(ws.meta.get('PROV', '')).upper()}"
    _label(lay, title, mgn, mgn + 22 * k, map_w, 14 * k, 26 * k, bold=True, align="center", valign="middle")

    layers = [ws.voting_centers, ws.roads, ws.precincts, ws.barangays, ws.aor]
    base = _basemap(project) if s.get("basemap", True) else None
    main = _map(lay, mgn, mgn + 40 * k, map_w, H - 2 * mgn - 40 * k, layers + ([base] if base else []),
                ws.crs, "main_map")
    ext = QgsRectangle(ws.aor.extent())
    ext.scale(1.04)
    main.zoomToExtent(ext)

    y = mgn
    _north_arrow(lay, main, rx, y, 22 * k)
    sb = _scalebar(lay, main, rx + 26 * k, y + 2 * k, right_w - 26 * k, 12 * k, font=9 * k)
    sy = _under(sb)
    _label(lay, "SCALE 1:[% format_number(item_variables('main_map')['map_scale'], 0) %]",
           rx + 26 * k, sy, right_w - 26 * k, 6 * k, 10 * k)
    _label(lay, "Coordinate Reference System: [% item_variables('main_map')['map_crs'] %] - "
                "[% item_variables('main_map')['map_crs_description'] %]",
           rx + 26 * k, sy + 6 * k, right_w - 26 * k, 6 * k, 8 * k)
    y = max(y + 28 * k, sy + 13 * k)
    _legend(lay, main, [ws.precincts, ws.voting_centers, ws.barangays, ws.aor, ws.roads], rx, y, right_w, 55 * k,
            font=9 * k)
    y += 57 * k
    foot_h = 62 * k
    _label(lay, "BARANGAYS, PRECINCTS AND VOTERS", rx, y, right_w, 6 * k, 11 * k, bold=True)
    nums = ["coalesce(\"TOT_M_PRC\", 0)", "coalesce(\"TOT_D_PRC\", 0)", "coalesce(\"TOT_CPS\", 0)",
            "coalesce(\"TOT_VC\", 0)", "coalesce(\"TOT_RV\", 0)"]
    _table(lay, ws.barangays,
           list(zip(["Barangay", "Mother", "Spin-off", "Clustered", "Voting centers", "Voters"],
                    ['"BRGY"'] + nums, _fit([50, 16, 16, 18, 20, 20], right_w))),
           rx, y + 7 * k, right_w, H - mgn - foot_h - y - 9 * k,
           sort_expr="coalesce(\"POP_ORDER\", 999999)", font=8 * k)
    fy = H - mgn - foot_h
    _signatures(lay, s, rx, fy, right_w, k * 1.2)
    _label(lay, _footnote(s, "Map of the city/municipality showing its division into precincts, streets and "
                             "polling places (Sec. 151, B.P. Blg. 881).", ws), rx, fy + 32 * k, right_w,
           foot_h - 32 * k, 7.5 * k, color="#333333")
    return lay


def build_all(ws, settings, which=("barangay", "precinct", "overview"), project=None):
    from .precincts import recompute_totals
    recompute_totals(ws)
    out = {}
    if "barangay" in which:
        out["barangay"] = barangay_layout(ws, settings, project)
    if "brgymap" in which:
        out["brgymap"] = brgymap_layout(ws, settings, project)
    if "precinct" in which:
        out["precinct"] = precinct_layout(ws, settings, project)
    if "overview" in which:
        out["overview"] = overview_layout(ws, settings, project)
    return out


# --------------------------------------------------------------------------- export

def pdf_settings(dpi=200):
    st = QgsLayoutExporter.PdfExportSettings()
    st.dpi = dpi
    st.rasterizeWholeImage = False
    st.forceVectorOutput = False
    st.appendGeoreference = True
    st.exportMetadata = True
    fmt = getattr(getattr(Qgis, "TextRenderFormat", None), "AlwaysText", None)   # text stays text (QGIS 3.34: older enum)
    if fmt is None:
        fmt = getattr(getattr(QgsRenderContext, "TextRenderFormat", None), "TextFormatAlwaysText", None)
    if fmt is not None:
        st.textRenderFormat = fmt
    return st


def export_atlas_pdf(layout, path, dpi=150, feedback=None):
    """One PDF at `path`: every page of an atlas layout (QgsLayoutExporter.exportToPdf of the atlas), else every page
    of a multi-page layout. No document metadata, so no Author is written (the PES's rule on names; the project's
    author is the computer's user). Returns (ExportResult, error text). The barangay atlas and the province maps."""
    st = pdf_settings(dpi)
    st.exportMetadata = False
    if layout.atlas().enabled():
        res = QgsLayoutExporter.exportToPdf(layout.atlas(), path, st, feedback)
        return (res[0], res[1] or "") if isinstance(res, tuple) else (res, "")
    return QgsLayoutExporter(layout).exportToPdf(path, st), ""


def export_layout(layout, folder, dpi=200, feedback=None):
    """Atlas layouts -> one PDF per page; plain layouts -> one PDF. Returns list of files."""
    import time
    os.makedirs(folder, exist_ok=True)
    started = time.time() - 1
    if layout.atlas().enabled():
        result, err = QgsLayoutExporter.exportToPdfs(layout.atlas(), os.path.join(folder, "map.pdf"),
                                                     pdf_settings(dpi), feedback)
    else:
        path = os.path.join(folder, layout.name().replace("COMELEC Cagayan QGIS - ", "").replace("Precinct Maker - ", "").replace(" ", "_").replace("/", "-")
                            + ".pdf")
        result = QgsLayoutExporter(layout).exportToPdf(path, pdf_settings(dpi))
        err = ""
    if result != QgsLayoutExporter.ExportResult.Success:
        raise RuntimeError(f"Export failed ({result}): {err}")
    return sorted(f for f in os.listdir(folder)
                  if f.lower().endswith(".pdf") and os.path.getmtime(os.path.join(folder, f)) >= started)
