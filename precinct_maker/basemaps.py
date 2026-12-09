"""Streamed basemaps (XYZ tiles). No extra plugin needed."""
from urllib.parse import quote

from qgis.core import QgsProject, QgsRasterLayer

BASEMAPS = {
    "google_satellite": ("Google Satellite", "https://mt1.google.com/vt/lyrs=s&x={x}&y={y}&z={z}", 20),
    "google_hybrid": ("Google Hybrid (satellite + labels)", "https://mt1.google.com/vt/lyrs=y&x={x}&y={y}&z={z}", 20),
    "esri_imagery": ("Esri World Imagery",
                     "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", 19),
    "namria": ("NAMRIA Geoportal Basemap", "https://basemapserver.geoportal.gov.ph/tiles/v2/PGP/{z}/{x}/{y}.png", 19),
    "osm": ("OpenStreetMap", "https://tile.openstreetmap.org/{z}/{x}/{y}.png", 19),
}
ROLE = "precinct_maker/basemap"


def xyz_uri(url, zmax):
    # The url must be percent-encoded, or its own & and = split the data-source URI.
    return f"type=xyz&url={quote(url, safe=':/{}')}&zmax={zmax}&zmin=0"


def add_basemap(key, project=None):
    project = project or QgsProject.instance()
    for lyr in project.mapLayers().values():
        if lyr.customProperty(ROLE) == key:
            return lyr
    title, url, zmax = BASEMAPS[key]
    lyr = QgsRasterLayer(xyz_uri(url, zmax), title, "wms")
    if not lyr.isValid():
        return None
    lyr.setCustomProperty(ROLE, key)
    project.addMapLayer(lyr, False)
    root = project.layerTreeRoot()
    group = root.findGroup("Basemaps") or root.addGroup("Basemaps")
    group.addLayer(lyr)
    return lyr


def add_local_imagery(path, project=None):
    """A GeoTIFF / MBTiles / ECW the office already has (offline use)."""
    import os
    project = project or QgsProject.instance()
    lyr = QgsRasterLayer(path, os.path.basename(path))
    if not lyr.isValid():
        return None
    lyr.setCustomProperty(ROLE, "local")
    project.addMapLayer(lyr, False)
    root = project.layerTreeRoot()
    group = root.findGroup("Basemaps") or root.addGroup("Basemaps")
    group.addLayer(lyr)
    return lyr
