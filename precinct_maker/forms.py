"""Attribute forms: dropdowns, auto-filled fields and soft rule checks while typing.

Auto-fill uses QGIS default-value expressions, so it keeps working for anyone
who opens the GeoPackage, even without this plugin installed.
"""
from qgis.core import (QgsDefaultValue, QgsEditorWidgetSetup, QgsFieldConstraints)

from . import schema
from .compat import set_split_policy

BRGY_LAYER = schema.LAYERS["barangays"]["title"]
VC_LAYER = schema.LAYERS["voting_centers"]["title"]
VC_LIST = "Voting center list (COMELEC Cagayan QGIS)"   # = voting_centers.LIST_NAME (kept here: no QGIS import cycle)
_POP_VC = "map_get(json_to_map(coalesce(@pm_pop_vc, '{}')), upper(trim(coalesce(\"PRC_NO\", ''))))"
_NORM = "upper(trim(regexp_replace(coalesce({}, ''), '\\\\s+', ' ')))"
# true while the precinct's voting center is the POP's (or the POP gives it none): voting_centers.POP_VAR
POP_VC_CHECK = f"{_POP_VC} IS NULL OR {_NORM.format(_POP_VC)} = {_NORM.format(chr(34) + 'VC_NAME' + chr(34))}"


def _brgy_lookup(field):
    # Barangay that contains the feature (point on surface, so a precinct that slightly
    # overshoots its barangay still gets the right name).
    return (f"aggregate(layer:='{BRGY_LAYER}', aggregate:='max', expression:=\"{field}\", "
            f"filter:=intersects($geometry, point_on_surface(geometry(@parent))))")


NEXT_PRECINCT = ("lpad(to_string(coalesce(maximum(if(regexp_match(\"PRC_NO\", '^[0-9]{4}'), "
                 "to_int(left(\"PRC_NO\", 4)), 0)), 0) + 1), 4, '0') || 'A'")


def _default(layer, field, expr, on_update=False):
    idx = layer.fields().indexOf(field)
    if idx >= 0:
        layer.setDefaultValueDefinition(idx, QgsDefaultValue(expr, on_update))


def _widget(layer, field, kind, config):
    idx = layer.fields().indexOf(field)
    if idx >= 0:
        layer.setEditorWidgetSetup(idx, QgsEditorWidgetSetup(kind, config))


def _value_map(layer, field, values):
    _widget(layer, field, "ValueMap", {"map": [{v: v} for v in values]})


def _readonly(layer, fields):
    cfg = layer.editFormConfig()
    for f in fields:
        idx = layer.fields().indexOf(f)
        if idx >= 0:
            cfg.setReadOnly(idx, True)
    layer.setEditFormConfig(cfg)


def _soft_check(layer, field, expr, description):
    idx = layer.fields().indexOf(field)
    if idx >= 0:
        layer.setConstraintExpression(idx, expr, description)
        layer.setFieldConstraint(idx, QgsFieldConstraints.Constraint.ConstraintExpression,
                                 QgsFieldConstraints.ConstraintStrength.ConstraintStrengthSoft)


def _admin_constants(layer, meta):
    for f in ("REG", "REG_CODE", "PROV", "PROV_CODE", "CITY_MUN", "CM_CODE", "DIST", "DIST_CODE"):
        val = meta.get(f)
        if val:
            _default(layer, f, "'" + val.replace("'", "''") + "'")


def configure_precincts(layer, meta):
    _admin_constants(layer, meta)
    _default(layer, "BRGY", _brgy_lookup("BRGY"), on_update=True)
    _default(layer, "BRGY_CODE", _brgy_lookup("BRGY_CODE"), on_update=True)
    _default(layer, "PRC_NO", NEXT_PRECINCT)
    _default(layer, "PRC_TYPE", "'Regular'")
    _value_map(layer, "PRC_TYPE", schema.PRECINCT_TYPES)
    # Every voting center of the EO's area, not only the barangay's own (a precinct may vote at a school in another
    # barangay; a big barangay has two or more): the list layer of voting_centers.py, 'NAME  (Linao Norte)'. Type to
    # search; the panel's Edit attributes matches any part of the name (dock._search_anywhere).
    _widget(layer, "VC_NAME", "ValueRelation", {
        "Layer": "", "LayerName": VC_LIST, "Key": "KEY", "Value": "LABEL",
        "AllowNull": True, "OrderByValue": True, "AllowMulti": False, "UseCompleter": True,
    })
    _soft_check(layer, "VC_NAME", POP_VC_CHECK,
                "THE MAP AND THE POP DISAGREE: the POP gives this precinct another voting center. If you keep this "
                "one, correct the POP and import it again (4 Check warns until they agree).")
    _widget(layer, "COVERAGE", "TextEdit", {"IsMultiline": True, "UseHtml": False})
    _widget(layer, "REMARKS", "TextEdit", {"IsMultiline": True, "UseHtml": False})
    _soft_check(layer, "PRC_NO", f"regexp_match(\"PRC_NO\", '{schema.MOTHER_RE}')",
                "Mother/original precinct number: 4 digits + A, e.g. 0001A (RA 8189 s.5). "
                "Spin-offs (0001B, 0001C ...) go in 'Spin-off precincts', not as separate polygons.")
    _soft_check(layer, "COVERAGE", "length(trim(coalesce(\"COVERAGE\", ''))) > 0",
                "Describe the territory in streets, street blocks or sitios (RA 8189 s.3, 'Precinct Maps').")
    _readonly(layer, ["REG", "REG_CODE", "PROV", "PROV_CODE", "CITY_MUN", "CM_CODE", "BRGY", "BRGY_CODE"])
    # Splitting a precinct: the number is copied (QGIS 4 would give the ORIGINAL part a default value too);
    # the number guard then gives the new part its own number. The new part's voter data starts empty.
    set_split_policy(layer, "PRC_NO", "Duplicate")
    for f in ("SPIN_OFFS", "CP_NO", "COVERAGE", "VC_NAME", "MALE_REG", "FEMALE_REG", "TOT_RV", "REMARKS"):
        set_split_policy(layer, f, "UnsetField")


def configure_voting_centers(layer, meta):
    _admin_constants(layer, meta)
    _default(layer, "BRGY", _brgy_lookup("BRGY"), on_update=True)
    _default(layer, "BRGY_CODE", _brgy_lookup("BRGY_CODE"), on_update=True)
    _value_map(layer, "VC_NATURE", list(schema.VC_NATURES))
    _soft_check(layer, "VC_NAME", "length(trim(coalesce(\"VC_NAME\", ''))) > 0", "Name of the voting center")
    _readonly(layer, ["REG", "REG_CODE", "PROV", "PROV_CODE", "CITY_MUN", "CM_CODE", "BRGY", "BRGY_CODE",
                      "TOT_PRC", "TOT_M_PRC", "TOT_D_PRC"])


def configure_places(layer, meta):
    _default(layer, "BRGY", _brgy_lookup("BRGY"), on_update=True)
    _default(layer, "BRGY_CODE", _brgy_lookup("BRGY_CODE"), on_update=True)
    _value_map(layer, "TYPE", schema.PLACE_TYPES)
    _readonly(layer, ["BRGY", "BRGY_CODE"])


def configure_roads(layer, meta):
    _value_map(layer, "TYPE", schema.ROAD_TYPES)


def configure_barangays(layer, meta):
    _readonly(layer, ["REG", "REG_CODE", "PROV", "PROV_CODE", "CITY_MUN", "CM_CODE",
                      "TOT_PRC", "TOT_M_PRC", "TOT_D_PRC", "TOT_CPS", "TOT_VC", "VC_1"])


def configure_all(ws):
    meta = ws.meta
    configure_precincts(ws.precincts, meta)
    configure_voting_centers(ws.voting_centers, meta)
    configure_places(ws.places, meta)
    configure_roads(ws.roads, meta)
    configure_barangays(ws.barangays, meta)
