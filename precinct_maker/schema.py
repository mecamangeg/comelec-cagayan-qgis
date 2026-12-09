"""Layer schemas of a COMELEC Cagayan QGIS workspace (one GeoPackage per city/municipality).

Barangay and voting-center fields follow the COMELEC QGIS Manual (Nov 2026),
Chapter 3 (barangay polygon) and Chapter 5 (voting center point), so files made
here open the same way as files made by hand from the manual. The precinct
layer is new: the manual has no precinct polygon schema.
"""

TEXT, INT = "text", "int"

ADMIN = [("REG", TEXT, 50), ("REG_CODE", TEXT, 20), ("PROV", TEXT, 50), ("PROV_CODE", TEXT, 20),
         ("CITY_MUN", TEXT, 50), ("CM_CODE", TEXT, 20), ("DIST", TEXT, 50), ("DIST_CODE", TEXT, 20)]
BRGY = [("BRGY", TEXT, 50), ("BRGY_CODE", TEXT, 20)]
VOTERS = [("MALE_REG", INT, 10), ("FEMALE_REG", INT, 10), ("TOT_RV", INT, 10)]
SECTOR = []
for _p in ("SC", "IP", "PWD", "PDL", "PI", "SIP"):
    SECTOR += [(f"{_p}_MALE", INT, 10), (f"{_p}_FEMALE", INT, 10), (f"TOT_{_p}", INT, 10)]
COUNTS = [("TOT_PRC", INT, 10), ("TOT_M_PRC", INT, 10), ("TOT_D_PRC", INT, 10)]

LAYERS = {
    "aor": {
        "table": "aor_boundary", "geom": "MultiPolygon", "title": "City/Municipality boundary",
        "fields": ADMIN,
    },
    "barangays": {
        "table": "barangays", "geom": "MultiPolygon", "title": "Barangays",
        "fields": ADMIN + BRGY + [("POP_ORDER", INT, 10)] + COUNTS
        + [("TOT_CPS", INT, 10), ("TOT_VC", INT, 10), ("VC_1", TEXT, 50)] + VOTERS + SECTOR,
    },
    "precincts": {
        "table": "precincts", "geom": "MultiPolygon", "title": "Precincts (mother/original territories)",
        "fields": ADMIN + BRGY + [
            ("PRC_NO", TEXT, 10), ("SPIN_OFFS", TEXT, 120), ("CP_NO", TEXT, 60), ("PRC_TYPE", TEXT, 20),
            ("COVERAGE", TEXT, 254), ("VC_NAME", TEXT, 100)] + VOTERS + [("REMARKS", TEXT, 254)],
    },
    "voting_centers": {
        "table": "voting_centers", "geom": "Point", "title": "Voting centers",
        "fields": ADMIN + BRGY + [
            ("VC_NAME", TEXT, 100), ("VC_CODE", TEXT, 10), ("VC_ADD", TEXT, 100), ("VC_NATURE", TEXT, 50),
            ("VC_STRUCT", TEXT, 50)] + COUNTS + VOTERS + SECTOR,
    },
    "places": {
        "table": "sitios_puroks", "geom": "Point", "title": "Sitios / puroks / landmarks",
        "fields": [("NAME", TEXT, 80), ("TYPE", TEXT, 30)] + BRGY,
    },
    "roads": {
        "table": "roads", "geom": "LineString", "title": "Roads and streets",
        "fields": [("NAME", TEXT, 80), ("TYPE", TEXT, 30)],
    },
}

# Order of layers in the Layers panel, top to bottom.
TREE_ORDER = ["voting_centers", "places", "roads", "precincts", "barangays", "aor"]

ALIASES = {
    "REG": "Region", "PROV": "Province", "CITY_MUN": "City/Municipality", "DIST": "District",
    "BRGY": "Barangay", "BRGY_CODE": "Barangay PSGC", "POP_ORDER": "Order in POP",
    "PRC_NO": "Precinct No.", "SPIN_OFFS": "Spin-off precincts", "CP_NO": "Clustered precinct",
    "PRC_TYPE": "Type", "COVERAGE": "Territory (streets / blocks / sitios / puroks)",
    "VC_NAME": "Voting center", "VC_ADD": "Address", "VC_NATURE": "Nature", "VC_STRUCT": "Structure",
    "VC_CODE": "VC code", "MALE_REG": "Male", "FEMALE_REG": "Female", "TOT_RV": "Registered voters",
    "TOT_PRC": "Established precincts", "TOT_M_PRC": "Mother precincts", "TOT_D_PRC": "Spin-off precincts",
    "TOT_CPS": "Clustered precincts", "TOT_VC": "Voting centers", "VC_1": "Main voting center",
    "REMARKS": "Remarks", "NAME": "Name", "TYPE": "Type",
}

PRECINCT_TYPES = ["Regular", "Island (RA 8189 s.6(a)(2))", "IP - Accessible Voting Center",
                  "IP - Separate Polling Place"]

# VC_NATURE values -> icon file in icons/vc (icon pack from the COMELEC GIS Manual).
VC_NATURES = {
    "PUBLIC SCHOOL": "ElementarySchool.svg",
    "PRIVATE SCHOOL": "private_school.svg",
    "BARANGAY HALL": "Barangay Hall.svg",
    "COVERED COURT / GYM": "Gym_or_Basketball.svg",
    "MULTI-PURPOSE HALL / CLUBHOUSE": "Multipurpose-or-Club.svg",
    "CHAPEL / CHURCH": "Chapel_or_Church.svg",
    "HEALTH CENTER / DAY CARE": "HealthCare_or_DayCare.svg",
    "MARKET": "Marketplace.svg",
    "MALL": "Mall.svg",
    "STAGE": "stage.svg",
    "MAKESHIFT": "Makeshifts.svg",
}

PLACE_TYPES = ["Sitio", "Purok", "Zone", "Subdivision / Village", "Landmark"]
ROAD_TYPES = ["National road", "Provincial road", "City/Municipal road", "Barangay road",
              "Street", "Alley / Path", "Bridge"]

# Precinct number of a mother/original territory: 4 digits + "A" (RA 8189 s.5), or an
# IP mother precinct for an Accessible Voting Center (IP1A, IP2A ...; Res. 11075 s.5(c)-(d)).
MOTHER_RE = r"^([0-9]{4}A|IP[0-9]+A)$"
# Any established precinct in a POP: 0001A, 0001B, APP 0005P1, IP SPP IP5D, IP AVC IP1B, SK IP SKI1A.
ANY_PRECINCT_RE = r"^([0-9]{4}[A-Z]|[0-9]{4}P[0-9]+|IP[0-9]+[A-Z]|SKI[0-9]+[A-Z])$"
