"""COMELEC Cagayan QGIS: precinct mapping assistant for COMELEC field offices (QGIS plugin)."""


def classFactory(iface):  # noqa: N802 - QGIS plugin entry point
    from .plugin import PrecinctMakerPlugin
    return PrecinctMakerPlugin(iface)
