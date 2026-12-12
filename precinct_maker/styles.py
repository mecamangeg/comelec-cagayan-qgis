"""Symbology and labels for the workspace layers.

The same style works in three places:
* the map canvas while editing (no atlas: everything is shown normally);
* a barangay atlas page (current barangay highlighted, neighbours dimmed);
* a precinct atlas page (current precinct highlighted, others dimmed).
That is done with @atlas_* variables, so no layer duplication is needed.
"""
import base64
import os

from qgis.core import (Qgis, QgsCategorizedSymbolRenderer, QgsFillSymbol, QgsLineSymbol,
                       QgsMarkerSymbol, QgsPalLayerSettings, QgsProperty, QgsPropertyCollection,
                       QgsRendererCategory, QgsRuleBasedRenderer, QgsSimpleFillSymbolLayer,
                       QgsSimpleLineSymbolLayer, QgsSingleSymbolRenderer, QgsSvgMarkerSymbolLayer,
                       QgsSymbolLayer, QgsVectorLayerSimpleLabeling)
from qgis.PyQt.QtGui import QColor

from . import schema
from .compat import label_property, text_format

ICON_DIR = os.path.join(os.path.dirname(__file__), "icons", "vc")

# precincts.brgy_key as an expression: the PSGC code, else the name; a code left empty counts as none
BRGY_KEY = """coalesce(nullif(to_string("BRGY_CODE"), ''), "BRGY")"""
ATLAS_BRGY_KEY = ("coalesce(nullif(to_string(attribute(@atlas_feature, 'BRGY_CODE')), ''), "
                  "attribute(@atlas_feature, 'BRGY'))")
# True on the canvas, for the atlas feature itself, and for features of the atlas barangay.
# Test @atlas_featureid, not @atlas_feature: the map canvas carries an empty atlas scope whose
# @atlas_feature is an empty feature object (not NULL), while @atlas_featureid is NULL there.
HIGHLIGHT = (f"@atlas_featureid IS NULL OR (@atlas_layerid = @layer_id AND $id = @atlas_featureid) "
             f"OR (coalesce(@atlas_layerid, '') <> @layer_id AND {BRGY_KEY} = {ATLAS_BRGY_KEY})")
# Stable colour per precinct number, so neighbouring precincts differ without a category list.
PRECINCT_COLOR = ("color_hsva((to_int(coalesce(nullif(regexp_substr(\"PRC_NO\", '([0-9]+)'), ''), '0')) * 47) % 360,"
                  " 60, 95, 95)")
# A precinct locked as final (locks.py, plan #2): the style cannot join the locks table, so locks.sync() keeps the
# final numbers in a project variable. On the map only: a print layout (@layout_name set) shows the number alone.
IS_FINAL = ("(@layout_name IS NULL AND array_contains(string_to_array(coalesce(@precinct_maker_final, ''), ','), "
            "upper(trim(coalesce(\"PRC_NO\", '')))))")
FINAL = f"if({IS_FINAL}, ' (final)', '')"
LABEL_START = "coalesce(\"PRC_NO\", '(no number)')"
FINAL_WIDTH = f"if({IS_FINAL}, 1.4, 0.6)"   # a thicker outline too: the word is never the only signal (U8)


def _prop(name):
    """Symbol-layer property key: Property.FillColor (3.36+/4.x) or PropertyFillColor (3.34)."""
    holder = getattr(QgsSymbolLayer, "Property", None)
    value = getattr(holder, name, None) if holder is not None else None
    return value if value is not None else getattr(QgsSymbolLayer, "Property" + name)


def _label(layer, expression, fmt, placement=None, show_expr=None, wrap=0, priority=5):
    pal = QgsPalLayerSettings()
    pal.isExpression = True
    pal.fieldName = expression
    pal.setFormat(fmt)
    if placement is not None:
        pal.placement = placement
    pal.centroidInside = True
    pal.priority = priority
    if wrap:
        pal.autoWrapLength = wrap
    if show_expr:
        props = QgsPropertyCollection()
        props.setProperty(label_property("Show"), QgsProperty.fromExpression(show_expr))
        pal.setDataDefinedProperties(props)
    layer.setLabeling(QgsVectorLayerSimpleLabeling(pal))
    layer.setLabelsEnabled(True)


def style_precincts(layer):
    on = QgsFillSymbol()
    on.deleteSymbolLayer(0)
    fill = QgsSimpleFillSymbolLayer(QColor(255, 255, 255, 90))
    fill.setStrokeColor(QColor("#b30000"))
    fill.setStrokeWidth(0.6)
    fill.setDataDefinedProperty(_prop("FillColor"), QgsProperty.fromExpression(PRECINCT_COLOR))
    fill.setDataDefinedProperty(_prop("StrokeWidth"), QgsProperty.fromExpression(FINAL_WIDTH))
    on.appendSymbolLayer(fill)
    off = QgsFillSymbol.createSimple({"style": "no", "outline_color": "#9a9a9a", "outline_width": "0.3",
                                      "outline_style": "dash"})
    root = QgsRuleBasedRenderer.Rule(None)
    root.appendChild(QgsRuleBasedRenderer.Rule(on, 0, 0, HIGHLIGHT, "Precinct (mother/original) territory"))
    root.appendChild(QgsRuleBasedRenderer.Rule(off, 0, 0, "ELSE", "Precincts of other barangays"))
    layer.setRenderer(QgsRuleBasedRenderer(root))
    count = "array_length(string_to_array(regexp_replace(coalesce(\"SPIN_OFFS\", ''), '\\\\s', ''), ','))"
    text = (f"{LABEL_START} || {FINAL} || if(coalesce(\"SPIN_OFFS\", '') <> '', "
            f"'\\n+' || {count} || ' spin-off', '')")
    _label(layer, text, text_format(11, bold=True, color="#7a0000", buffer_color="#ffffff", buffer_size=1.0),
           placement=Qgis.LabelPlacement.OverPoint, show_expr=HIGHLIGHT, priority=8)


def show_final(layer):
    """A precincts layer styled before locks existed (a workspace or project of 1.2.0-beta or earlier): add " (final)"
    to its label and the thicker outline, in place. Only the add-on's own label and outline are changed; a label the
    EO set by hand is left alone. True when something was added."""
    added = False
    lab = layer.labeling()
    if isinstance(lab, QgsVectorLayerSimpleLabeling):
        pal = QgsPalLayerSettings(lab.settings())
        expr = pal.fieldName or ""
        if pal.isExpression and expr.startswith(LABEL_START) and "precinct_maker_final" not in expr:
            pal.fieldName = LABEL_START + " || " + FINAL + expr[len(LABEL_START):]
            layer.setLabeling(QgsVectorLayerSimpleLabeling(pal))
            added = True
    renderer = layer.renderer()
    rules = renderer.rootRule().children() if isinstance(renderer, QgsRuleBasedRenderer) else []
    sym = rules[0].symbol() if rules else None
    if sym is not None and sym.symbolLayerCount() and isinstance(sym.symbolLayer(0), QgsSimpleFillSymbolLayer):
        fill = sym.symbolLayer(0)
        prop = fill.dataDefinedProperties().property(_prop("StrokeWidth"))
        if prop.expressionString() != FINAL_WIDTH and "precinct_maker_final" not in prop.expressionString() \
                and fill.dataDefinedProperties().property(_prop("FillColor")).expressionString() == PRECINCT_COLOR:
            fill.setDataDefinedProperty(_prop("StrokeWidth"), QgsProperty.fromExpression(FINAL_WIDTH))
            added = True
    return added


def style_barangays(layer):
    cur = QgsFillSymbol()
    cur.deleteSymbolLayer(0)
    for color, width in (("#000000", 1.6), ("#ffd400", 0.8)):
        ln = QgsSimpleLineSymbolLayer(QColor(color), width)
        cur.appendSymbolLayer(ln)
    dim = QgsFillSymbol.createSimple({"color": "255,255,255,150", "outline_color": "#7f7f7f", "outline_width": "0.4"})
    root = QgsRuleBasedRenderer.Rule(None)
    root.appendChild(QgsRuleBasedRenderer.Rule(cur, 0, 0, HIGHLIGHT, "Barangay boundary"))
    root.appendChild(QgsRuleBasedRenderer.Rule(dim, 0, 0, "ELSE", "Adjoining barangays"))
    layer.setRenderer(QgsRuleBasedRenderer(root))
    _label(layer, 'upper("BRGY")', text_format(10, bold=True, color="#ffffff", buffer_color="#000000"),
           placement=Qgis.LabelPlacement.Horizontal, priority=3, wrap=16)


def style_aor(layer):
    sym = QgsFillSymbol.createSimple({"style": "no", "outline_color": "#e600e6", "outline_width": "1.4"})
    layer.setRenderer(QgsSingleSymbolRenderer(sym))
    layer.setLabelsEnabled(False)


def _svg_symbol(filename, size=6.0):
    path = os.path.join(ICON_DIR, filename)
    with open(path, "rb") as fh:
        data = "base64:" + base64.b64encode(fh.read()).decode("ascii")  # embedded: portable
    sym = QgsMarkerSymbol()
    sym.deleteSymbolLayer(0)
    svg = QgsSvgMarkerSymbolLayer(data, size)
    sym.appendSymbolLayer(svg)
    return sym


def style_voting_centers(layer):
    cats = []
    for value, icon in schema.VC_NATURES.items():
        try:
            cats.append(QgsRendererCategory(value, _svg_symbol(icon), value.title()))
        except OSError:
            pass
    other = QgsMarkerSymbol.createSimple({"name": "star", "color": "#e00000", "outline_color": "#ffffff",
                                          "size": "5"})
    cats.append(QgsRendererCategory("", other, "Voting center (other)"))
    layer.setRenderer(QgsCategorizedSymbolRenderer("VC_NATURE", cats))
    _label(layer, '"VC_NAME"', text_format(8, bold=True, color="#000000", buffer_color="#ffffff"),
           placement=Qgis.LabelPlacement.AroundPoint, show_expr=HIGHLIGHT, priority=9, wrap=22)


def style_places(layer):
    sym = QgsMarkerSymbol.createSimple({"name": "circle", "color": "#ffffff", "outline_color": "#000000",
                                        "size": "1.8"})
    layer.setRenderer(QgsSingleSymbolRenderer(sym))
    _label(layer, '"NAME"', text_format(7.5, italic=True, color="#000000", buffer_color="#ffffff"),
           placement=Qgis.LabelPlacement.AroundPoint, priority=4)


def style_roads(layer):
    sym = QgsLineSymbol.createSimple({"line_color": "255,255,255,200", "line_width": "0.5"})
    layer.setRenderer(QgsSingleSymbolRenderer(sym))
    _label(layer, '"NAME"', text_format(7, color="#202020", buffer_color="#ffffff"),
           placement=Qgis.LabelPlacement.Curved, priority=2)


def see_through_selection(layer):
    """Show a selected precinct/barangay as a yellow outline with a light tint, not QGIS's solid yellow:
    the houses, streets and rivers under it stay visible while the precinct is split (QGIS 3.34+)."""
    mode = getattr(getattr(Qgis, "SelectionRenderingMode", None), "CustomSymbol", None)
    if mode is None or not hasattr(layer, "selectionProperties"):
        return False
    props = layer.selectionProperties()
    props.setSelectionRenderingMode(mode)
    props.setSelectionSymbol(QgsFillSymbol.createSimple(
        {"color": "255,230,0,45", "outline_color": "255,230,0,255", "outline_width": "0.9"}))
    return True


def apply_all(ws):
    style_aor(ws.aor)
    style_barangays(ws.barangays)
    style_precincts(ws.precincts)
    style_voting_centers(ws.voting_centers)
    style_places(ws.places)
    style_roads(ws.roads)
    see_through_selection(ws.precincts)
    see_through_selection(ws.barangays)
    for lyr in ws.layers.values():
        lyr.triggerRepaint()


def save_defaults(ws):
    """Store each layer's style (incl. forms) inside the GeoPackage, so the file is portable."""
    errors = []
    for lyr in ws.layers.values():
        try:
            if hasattr(lyr, "saveStyleToDatabaseV2"):  # QGIS 3.40+/4.x
                _res, err = lyr.saveStyleToDatabaseV2("COMELEC Cagayan QGIS", "COMELEC Cagayan QGIS default style", True, "")
            else:  # QGIS 3.34
                err = lyr.saveStyleToDatabase("COMELEC Cagayan QGIS", "COMELEC Cagayan QGIS default style", True, "")
            if err:
                errors.append(f"{lyr.name()}: {err}")
        except Exception as exc:  # noqa: BLE001 - provider-specific failures are not fatal
            errors.append(f"{lyr.name()}: {exc}")
    return errors
