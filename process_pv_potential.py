# -*- coding: utf-8 -*-
"""
PV-Potenzialanalyse auf Basis von LoD2-/CityGML-Gebäudedaten.

Ausführung:
    Siehe README.md für Installationshinweise, Ordnerstruktur und Beispielaufrufe.
    
Dieses Skript liest LoD2-Gebäudedateien ein, extrahiert Dachflächen,
berechnet Dachneigung, Ausrichtung, nutzbare PV-Flächen, installierbare
Leistung sowie erwartete Jahreserträge. Zusätzlich werden Gebäude über
VG250-Daten räumlich Gemeinden und Landkreisen zugeordnet.

Eingaben:
    - LoD2-Dateien im Format .gml, .xml, .gml.gz oder .xml.gz
    - VG250 GeoPackage
    - BuildingFunctionType XML-Datei
    - Optional: DWD-Globalstrahlungsraster

Ausgaben:
    - CSV-/Parquet-Dateien mit Gebäude-, Gemeinde-, Landkreis- und
      Bundesland-Aggregationen
"""

from pathlib import Path
import gzip
import math
import numpy as np
import pandas as pd
from lxml import etree
import geopandas as gpd
import fiona
from shapely.geometry import Point
from pyproj import CRS, Transformer
import argparse
import re
import rasterio
from rasterio.transform import rowcol

# =========================================================
# PFADE UND GRUNDEINSTELLUNGEN
# =========================================================
ROOT_DIR = Path(__file__).resolve().parent

USE_NEAREST_FALLBACK = True

# DWD-Globalstrahlungsraster wird optional über --dwd-raster übergeben.
DWD_REFERENCE_KWH_M2 = 1085.7
DWD_RASTER = None
DWD_DATA = None
_transformer_to_gk3 = Transformer.from_crs("EPSG:25832", "EPSG:31467", always_xy=True)

# =========================================================
# KOMMANDOZEILENARGUMENTE
# =========================================================

def parse_args():
    parser = argparse.ArgumentParser(description="PV-Potenzialanalyse für LoD2-Gebäudedaten")

    parser.add_argument(
        "--dwd-raster",
        type=Path,
        default=None,
        help="Pfad zur DWD-Globalstrahlungs-Rasterdatei (optional)"
    )

    parser.add_argument(
        "--input-root",
        type=Path,
        required=True,
        help="Basisordner mit den Bundesland-Unterordnern"
    )

    parser.add_argument(
        "--states",
        nargs="+",
        required=True,
        help="Liste der Bundesländer-Ordner, die verarbeitet werden sollen"
    )

    parser.add_argument(
        "--vg250",
        type=Path,
        required=True,
        help="Pfad zur DE_VG250.gpkg-Datei oder zu einem Ordner, der sie enthält"
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Ausgabeordner für CSV/Parquet-Dateien"
    )

    parser.add_argument(
        "--target-crs",
        default="EPSG:25832",
        help="Ziel-CRS für die Verarbeitung"
    )

    parser.add_argument(
        "--max-nearest-distance",
        type=float,
        default=100.0,
        help="Maximale Distanz für Nearest-Fallback beim Spatial Join"
    )

    parser.add_argument(
        "--test-limit-files-per-state",
        type=int,
        default=None,
        help="Optionales Limit pro Bundesland"
    )

    parser.add_argument(
        "--function-map",
        type=Path,
        required=True,
        help="Pfad zur BuildingFunctionType XML-Datei"
    )

    return parser.parse_args()



# =========================================================
# PV-Berechnungsparameter
# =========================================================
# Zentrale Annahmen für die PV-Potenzialberechnung.
# Die Faktoren beschreiben u. a. nutzbare Dachflächenanteile,
# Modulflächenanteile, spezifische Leistung und Mindestgrößen.

PV_PARAMS = {
    "roof_area_to_usable_area_flat": 0.75,
    "roof_area_to_usable_area_pitched": 0.60,
    "usable_area_to_module_area_flat": 0.35,
    "usable_area_to_module_area_pitched": 0.65,
    "installable_power_per_module_area_kwp_per_m2": 0.205,
    "theoretical_to_real_reduction_factor": 0.95,
    "flat_roof_slope_deg": 5.0,
    "pitched_roof_slope_default_deg": 35.0,
    "eastwest_share_flat": 0.38,
    "flat_roof_max_slope_deg": 10.0,
    "min_module_area_m2": 2.0,
    "min_economic_power_kwp": 0,
}

EXCLUDE_FUNKTIONEN = {
    # Brücken & Verkehrsbauwerke
    "Brücke", "Drehbrücke", "Hebebrücke", "Zugbrücke",
    "Hochbahn, Hochstraße",
    # Mauern & historische Bauwerke
    "Mauer", "Historische Mauer", "Stadtmauer", "Sonstige historische Mauer",
    "Befestigung (Burgruine)", "Burg, Festung", "Schloss-, Burgturm",
    "Stadt-,Torturm", "Wachturm", "Feuerwachturm",
    # Türme & Masten
    "Freileitungsmast", "Mast", "Funkmast", "Sende-,Funkturm",
    "Kirchturm", "Aussichtsturm", "Leuchtturm", "Schornstein",
    "Wasserturm", "Kühlturm", "Förderturm", "Kontrollturm",
    "Bohrturm", "Windmühle", "Wassermühle",
    # Wasserbauwerke
    "Staumauer", "Wehr", "Sicherheitstor", "Siel", "Sperrwerk",
    "Kammerschleuse", "Schleusenkammer", "Schiffshebewerk", "Schöpfwerk",
    # Kräne & Anlagen ohne Dach
    "Kran", "Laufkran", "Drehkran", "Portalkran",
    "Sprungschanze (Anlauf)",
    # Sonstige ohne PV-Potenzial
    "Zuschauertribüne, nicht überdacht",
    "Stadion, nicht überdacht",
    "Windrad",
    "Denkmal",
    "Aquädukt",

    "Solarzellen",                  # bereits PV installiert
    "Radioteleskop",                # Parabolantenne, keine Dachfläche
    "Hochofen",                     # Industrieanlage ohne Dach
    "Gasometer",                    # zylindrischer Behälter
    "Gradierwerk",                  # offene Salzgewinnungsanlage
    "Spannwerk zur Drahtseilbahn",  # kein Gebäude
    "Wasserbehälter",               # kein nutzbares Dach
    "Silo",                         # zylindrisch, kein nutzbares Dach
    "Tank",                         # zylindrisch, kein nutzbares Dach
}


def get_oberklasse(funktionscode: str) -> str:
    if funktionscode is None:
        return "Nicht klassifiziert"
    parts = str(funktionscode).split("_")
    if len(parts) != 2:
        return "Nicht klassifiziert"
    prefix, suffix_str = parts
    try:
        suffix = int(suffix_str)
    except ValueError:
        return "Nicht klassifiziert"

    if prefix == "31001":
        if 1000 <= suffix <= 1099:
            return "Wohngebäude"
        elif 1100 <= suffix <= 1399:
            return "Gemischt genutzte Gebäude"
        elif 2000 <= suffix <= 2099:
            return "Handel & Dienstleistungen"
        elif 2100 <= suffix <= 2399:
            return "Gewerbe & Industrie"
        elif 2400 <= suffix <= 2459:
            return "Verkehr & Logistik"
        elif 2460 <= suffix <= 2499:
            return "Nebengebäude & Parken"
        elif 2500 <= suffix <= 2699:
            return "Versorgung & Entsorgung"
        elif 2700 <= suffix <= 2999:
            return "Land- & Forstwirtschaft"
        elif 3000 <= suffix <= 3099:
            return "Öffentliche Gebäude"
        elif 3100 <= suffix <= 3299:
            return "Freizeit, Sport & Erholung"
        elif suffix == 9998:
            return "Nicht klassifiziert"
        else:
            return "Sonstige"
    elif prefix == "51009":
        return "Nebengebäude & Überdachungen"
    elif prefix.startswith("51") or prefix.startswith("52") or prefix.startswith("53"):
        return "Technische Bauwerke"
    return "Nicht klassifiziert"

# =========================================================
# KONSTANTEN UND MAPPINGS
# =========================================================

YIELD_CATEGORY_KWH_PER_KWP = {
    "S": 1096,
    "SW": 1030,
    "SE": 1030,
    "E": 900,
    "W": 900,
    "FLAT_EW": 950,
    "N": 556,
}

ROOF_TYPE_MAPPING = {
    "1000": "Flachdach",
    "2000": "Satteldach",
    "2100": "Doppelpultdach",
    "2200": "Sheddach",
    "3000": "Walmdach",
    "3100": "Krüppelwalmdach",
    "4000": "Mansarddach",
    "5000": "Tonnendach",
    "6000": "Pyramidendach",
    "7000": "Kegeldach",
    "8000": "Kuppeldach",
    "9000": "Sonderform",
    "9999": "Unbekannt",
}

STATE_CODE_MAPPING = {
    "01": "Schleswig-Holstein",
    "02": "Hamburg",
    "03": "Niedersachsen",
    "04": "Bremen",
    "05": "Nordrhein-Westfalen",
    "06": "Hessen",
    "07": "Rheinland-Pfalz",
    "08": "Baden-Württemberg",
    "09": "Bayern",
    "10": "Saarland",
    "11": "Berlin",
    "12": "Brandenburg",
    "13": "Mecklenburg-Vorpommern",
    "14": "Sachsen",
    "15": "Sachsen-Anhalt",
    "16": "Thüringen",
}

STATE_NAME_TO_CODE = {
    "Schleswig-Holstein": "01",
    "Hamburg": "02",
    "Niedersachsen": "03",
    "Bremen": "04",
    "Nordrhein-Westfalen": "05",
    "Hessen": "06",
    "Rheinland-Pfalz": "07",
    "Baden-Württemberg": "08",
    "Bayern": "09",
    "Saarland": "10",
    "Berlin": "11",
    "Brandenburg": "12",
    "Mecklenburg-Vorpommern": "13",
    "Sachsen": "14",
    "Sachsen-Anhalt": "15",
    "Thüringen": "16",
}

LKZ_MAP = {
    "SH": "Schleswig-Holstein",
    "HH": "Hamburg",
    "NI": "Niedersachsen",
    "HB": "Bremen",
    "NW": "Nordrhein-Westfalen",
    "HE": "Hessen",
    "RP": "Rheinland-Pfalz",
    "BW": "Baden-Württemberg",
    "BY": "Bayern",
    "SL": "Saarland",
    "BE": "Berlin",
    "BB": "Brandenburg",
    "MV": "Mecklenburg-Vorpommern",
    "SN": "Sachsen",
    "ST": "Sachsen-Anhalt",
    "TH": "Thüringen",
}

NS = {
    "gml": "http://www.opengis.net/gml",
    "bldg": "http://www.opengis.net/citygml/building/1.0",
    "core": "http://www.opengis.net/citygml/1.0",
    "gen": "http://www.opengis.net/citygml/generics/1.0",
    "xal": "urn:oasis:names:tc:ciq:xsdschema:xAL:2.0",
    "xlink": "http://www.w3.org/1999/xlink",
}


def load_function_mapping_from_xml(xml_path):
    tree = etree.parse(str(xml_path))
    root = tree.getroot()

    ns = {"gml": "http://www.opengis.net/gml"}
    mapping = {}

    for entry in root.findall(".//gml:dictionaryEntry", namespaces=ns):
        code_el = entry.find(".//gml:name[@codeSpace]", namespaces=ns)
        name_els = entry.findall(".//gml:name", namespaces=ns)

        if code_el is None or len(name_els) < 2:
            continue

        code = (code_el.text or "").strip()
        label = (name_els[-1].text or "").strip()

        if code and label:
            mapping[code] = label

    print(f"Funktions-Mapping geladen: {len(mapping)} Einträge")
    return mapping

def load_dwd_raster(path: Path):
    try:
        raster = rasterio.open(str(path))
        data = raster.read(1).astype(float)
        nodata = raster.nodata
        if nodata is not None:
            data[data == nodata] = np.nan
        print(f"DWD-Strahlungsraster geladen: {path.name}, Shape: {data.shape}")
        return raster, data
    except Exception as e:
        print(f"WARNUNG: DWD-Raster konnte nicht geladen werden: {e}")
        return None, None

def get_irradiance_factor(x_utm32: float, y_utm32: float, raster, data) -> float:
    """Gibt den lokalen Strahlungsfaktor relativ zum Deutschlandmittel zurück."""
    if raster is None or x_utm32 is None or y_utm32 is None:
        return 1.0
    try:
        x_gk3, y_gk3 = _transformer_to_gk3.transform(x_utm32, y_utm32)
        row, col = rowcol(raster.transform, x_gk3, y_gk3)
        value = data[row, col]
        if np.isnan(value) or value <= 0:
            return 1.0
        return float(value) / DWD_REFERENCE_KWH_M2
    except Exception:
        return 1.0

def detect_bundesland_from_path(file_path: Path):
    path_str = str(file_path).lower()

    mapping = {
        "baden-württemberg": "Baden-Württemberg",
        "baden-wuerttemberg": "Baden-Württemberg",
        "bayern": "Bayern",
        "berlin": "Berlin",
        "brandenburg": "Brandenburg",
        "bremen": "Bremen",
        "hamburg_raw": "Hamburg",
        "hamburg": "Hamburg",
        "hessen": "Hessen",
        "mecklenburg-vorpommern": "Mecklenburg-Vorpommern",
        "mecklenburg": "Mecklenburg-Vorpommern",
        "niedersachsen": "Niedersachsen",
        "nrw": "Nordrhein-Westfalen",
        "nordrhein-westfalen": "Nordrhein-Westfalen",
        "nordrhein": "Nordrhein-Westfalen",
        "rheinland-pfalz": "Rheinland-Pfalz",
        "saarland": "Saarland",
        "sachsen-anhalt": "Sachsen-Anhalt",
        "sachsen": "Sachsen",
        "schleswig-holstein": "Schleswig-Holstein",
        "thüringen": "Thüringen",
        "thueringen": "Thüringen",
    }

    for key, value in mapping.items():
        if key in path_str:
            return value
    return "Unbekannt"


def normalize_srs_name(srs_name: str):
    if not srs_name:
        return None

    s = str(srs_name).strip()
    if not s:
        return None

    s_upper = s.upper()

    # Häufige AdV-/CityGML-Fälle direkt abfangen
    adv_mappings = {
        "URN:ADV:CRS:ETRS89_UTM32*DE_DHHN2016_NH": "EPSG:25832",
        "URN:ADV:CRS:ETRS89_UTM33*DE_DHHN2016_NH": "EPSG:25833",
        "URN:ADV:CRS:ETRS89_UTM32*DE_DHHN92_NH": "EPSG:25832",
        "URN:ADV:CRS:ETRS89_UTM33*DE_DHHN92_NH": "EPSG:25833",
        "URN:ADV:CRS:ETRS89_UTM32": "EPSG:25832",
        "URN:ADV:CRS:ETRS89_UTM33": "EPSG:25833",
    }
    if s_upper in adv_mappings:
        return adv_mappings[s_upper]

    # Sachsen-Fall: zusammengesetzte CRS-Definition mit Horizontal + Vertikalbezug
    # Beispiel:
    # urn:ogc:def:crs,crs:EPSG:6.12:25833,crs:EPSG:6.12:7837
    if "CRS:EPSG:6.12:25833" in s_upper:
        return "EPSG:25833"
    if "CRS:EPSG:6.12:25832" in s_upper:
        return "EPSG:25832"

    # Allgemeine Heuristik für ETRS89 UTM
    if "ETRS89_UTM32" in s_upper:
        return "EPSG:25832"
    if "ETRS89_UTM33" in s_upper:
        return "EPSG:25833"

    # Falls der String mehrere EPSG-Codes enthält:
    # Nimm gezielt den horizontalen Projektionscode, nicht den Höhenbezug
    if "25833" in s_upper:
        return "EPSG:25833"
    if "25832" in s_upper:
        return "EPSG:25832"

    # Nur explizit bekannte Codes akzeptieren
    valid_codes = {"25832", "25833", "31467", "31468", "4326"}

    if "URN:OGC:DEF:CRS:EPSG::" in s_upper:
        tail = s_upper.split("URN:OGC:DEF:CRS:EPSG::")[-1]
        digits = "".join(ch for ch in tail if ch.isdigit())
        if digits in valid_codes:
            return f"EPSG:{digits}"

    if s_upper.startswith("EPSG:"):
        code = s_upper.replace("EPSG:", "").strip()
        if code in valid_codes:
            return f"EPSG:{code}"

    # Letzter Fallback: nichts Verwertbares erkannt
    return None


def detect_source_crs(root):
    candidates = []

    if root is not None:
        for el in root.iter():
            srs_name = el.attrib.get("srsName")
            if srs_name:
                candidates.append(srs_name)
                if len(candidates) >= 10:
                    break

    for cand in candidates:
        normalized = normalize_srs_name(cand)
        if normalized:
            return normalized

    if candidates:
        print("WARNUNG: Kein CRS sauber erkannt. Erste Kandidaten:")
        for c in candidates[:5]:
            print("  ", c)

    return None


def build_transformer(source_crs: str, target_crs: str):
    if not source_crs or not target_crs or str(source_crs) == str(target_crs):
        return None
    try:
        return Transformer.from_crs(CRS.from_user_input(source_crs), CRS.from_user_input(target_crs), always_xy=True)
    except Exception as e:
        print(f"WARNUNG: Transformer konnte nicht erstellt werden ({source_crs} -> {target_crs}): {e}")
        return None


def transform_xy(x, y, transformer):
    if transformer is None or x is None or y is None:
        return x, y
    try:
        tx, ty = transformer.transform(x, y)
        return float(tx), float(ty)
    except Exception:
        return x, y



# =========================================================
# XML- UND GEOMETRIE-HILFSFUNKTIONEN
# =========================================================

def text_or_none(element):
    if element is not None and element.text:
        return element.text.strip()
    return None


def parse_poslist(poslist_text: str):
    coords = list(map(float, poslist_text.strip().split()))
    if len(coords) % 3 != 0:
        return []
    return [(coords[i], coords[i + 1], coords[i + 2]) for i in range(0, len(coords), 3)]


def parse_pos_elements(polygon_element):
    coords = []
    for pos in polygon_element.findall(".//gml:pos", namespaces=NS):
        if pos.text:
            vals = list(map(float, pos.text.strip().split()))
            if len(vals) >= 3:
                coords.append((vals[0], vals[1], vals[2]))
    return coords


def extract_coords_from_polygon(polygon_element):
    poslist = polygon_element.find(".//gml:posList", namespaces=NS)
    if poslist is not None and poslist.text:
        coords = parse_poslist(poslist.text)
        if coords:
            return coords
    return parse_pos_elements(polygon_element)


def berechne_normalvektor(p1, p2, p3):
    u = np.array([p2[i] - p1[i] for i in range(3)], dtype=float)
    v = np.array([p3[i] - p1[i] for i in range(3)], dtype=float)
    normal = np.cross(u, v)
    norm = np.linalg.norm(normal)
    if norm == 0:
        return None
    return normal / norm


def berechne_azimut(normal):
    x, y = normal[0], normal[1]
    azimut_rad = math.atan2(x, y)
    return (math.degrees(azimut_rad) + 360) % 360


def berechne_neigung(normal):
    z = normal[2]
    return math.degrees(math.acos(abs(z) / np.linalg.norm(normal)))


def polygon_area_3d(coords):
    if len(coords) < 3:
        return 0.0

    pts = np.array(coords, dtype=float)
    if np.allclose(pts[0], pts[-1]):
        pts = pts[:-1]
    if len(pts) < 3:
        return 0.0

    area = 0.0
    p0 = pts[0]
    for i in range(1, len(pts) - 1):
        v1 = pts[i] - p0
        v2 = pts[i + 1] - p0
        area += np.linalg.norm(np.cross(v1, v2)) / 2.0
    return float(area)


def polygon_centroid_xy(coords):
    pts = np.array(coords, dtype=float)
    if len(pts) == 0:
        return None, None
    if np.allclose(pts[0], pts[-1]):
        pts = pts[:-1]
    if len(pts) == 0:
        return None, None
    return float(np.mean(pts[:, 0])), float(np.mean(pts[:, 1]))


def get_string_attribute(building, attr_name):
    path = f'.//gen:stringAttribute[@name="{attr_name}"]/gen:value'
    el = building.find(path, namespaces=NS)
    return text_or_none(el)


def get_address_parts(building):
    ort = text_or_none(building.find(".//xal:LocalityName", namespaces=NS))
    strasse = text_or_none(building.find(".//xal:ThoroughfareName", namespaces=NS))
    hausnr = text_or_none(building.find(".//xal:ThoroughfareNumber", namespaces=NS))

    adresse = None
    if strasse and hausnr:
        adresse = f"{strasse} {hausnr}"
    elif strasse:
        adresse = strasse

    return ort, adresse




def get_bundesland_from_ags(ags: str):
    if not ags or pd.isna(ags):
        return None
    code = str(ags).strip()[:2]
    return STATE_CODE_MAPPING.get(code)


def classify_orientation(azimut):
    if azimut is None or pd.isna(azimut):
        return "UNBEKANNT"
    az = azimut % 360
    if 135 <= az < 225:
        return "S"
    if 112.5 <= az < 135:
        return "SE"
    if 225 <= az < 247.5:
        return "SW"
    if 67.5 <= az < 112.5:
        return "E"
    if 247.5 <= az < 292.5:
        return "W"
    return "N"


def estimate_specific_yield_kwh_per_kwp(roof_type, azimut, irradiance_factor=1.0):
    if roof_type == "Flachdach":
        base = YIELD_CATEGORY_KWH_PER_KWP["FLAT_EW"]
    else:
        category = classify_orientation(azimut)
        base = YIELD_CATEGORY_KWH_PER_KWP.get(category, YIELD_CATEGORY_KWH_PER_KWP["N"])
    return base * PV_PARAMS["theoretical_to_real_reduction_factor"] * irradiance_factor


def find_input_files(clean_root: Path):
    files = []
    files.extend(clean_root.rglob("*.gml"))
    files.extend(clean_root.rglob("*.xml"))
    files.extend(clean_root.rglob("*.gml.gz"))
    files.extend(clean_root.rglob("*.xml.gz"))
    return sorted(set(files))


def parse_xml_tree(file_path: Path):
    suffixes = "".join(file_path.suffixes).lower()
    try:
        if suffixes.endswith(".gz"):
            with gzip.open(file_path, "rb") as f:
                return etree.parse(f)
        return etree.parse(str(file_path))
    except Exception as e:
        print(f"Fehler beim Parsen {file_path}: {e}")
        return None


def safe_float(value):
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "."))
    except Exception:
        return None


def extract_function_code(building):
    function_element = building.find(".//bldg:function", namespaces=NS)
    if function_element is None:
        return None

    if function_element.text and function_element.text.strip():
        return function_element.text.strip().split("#")[-1]

    href = function_element.attrib.get("{http://www.w3.org/1999/xlink}href")
    if href:
        return href.split("#")[-1]

    return None


def empty_potential_result():
    return {
        "Relevante_Dachflaeche_m2": 0.0,
        "Nutzbare_Dachflaeche_m2": 0.0,
        "Modulflaeche_m2": 0.0,
        "Installierbare_Leistung_kWp": 0.0,
        "Spezifischer_Ertrag_kWh_kWp": 0.0,
        "Jahresertrag_kWh": 0.0,
        "Azimut_Grad": None,
        "Neigung_Grad": None,
        "Irradiance_Faktor": None,  
    }


def classify_roof_by_geometry(teilflaechen):
    if not teilflaechen:
        return None, None

    gesamtflaeche = float(sum(f["area"] for f in teilflaechen))
    if gesamtflaeche <= 0:
        return None, None

    gewichtete_neigung = sum(f["neigung"] * f["area"] for f in teilflaechen) / gesamtflaeche
    dachklasse = "Flachdach" if gewichtete_neigung < PV_PARAMS["flat_roof_max_slope_deg"] else "GeneigtesDach"
    return dachklasse, round(float(gewichtete_neigung), 2)


def weighted_mean(values, weights):
    values = np.array(values, dtype=float)
    weights = np.array(weights, dtype=float)
    if len(values) == 0 or np.sum(weights) == 0:
        return None
    return float(np.average(values, weights=weights))


def calculate_reference_point(teilflaechen):
    gueltige = [f for f in teilflaechen if f.get("centroid_x") is not None and f.get("centroid_y") is not None and f["area"] > 0]
    if not gueltige:
        return None, None

    xs = [f["centroid_x"] for f in gueltige]
    ys = [f["centroid_y"] for f in gueltige]
    ws = [f["area"] for f in gueltige]

    return round(weighted_mean(xs, ws), 3), round(weighted_mean(ys, ws), 3)

# =========================================================
# PV-POTENZIALBERECHNUNG
# =========================================================

def calculate_potential_metrics(teilflaechen, roof_category, mode, ref_x, ref_y):
    if not teilflaechen:
        return None

    if roof_category == "Flachdach":
        relevante_flaechen = teilflaechen
        mittlere_neigung = PV_PARAMS["flat_roof_slope_deg"]
        mittlerer_azimut = 180.0
        nutzfaktor = PV_PARAMS["roof_area_to_usable_area_flat"]
        modulfaktor = PV_PARAMS["usable_area_to_module_area_flat"]
    else:
        nutzfaktor = PV_PARAMS["roof_area_to_usable_area_pitched"]
        modulfaktor = PV_PARAMS["usable_area_to_module_area_pitched"]

        if mode == "technisch":
            relevante_flaechen = teilflaechen
        elif mode == "wirtschaftlich":
            relevante_flaechen = [
                f for f in teilflaechen
                if 90 <= f["azimut"] <= 270 and 10 <= f["neigung"] <= 60
            ]
        else:
            raise ValueError(f"Unbekannter mode: {mode}")

        if not relevante_flaechen:
            return None

        mittlere_neigung = round(
            weighted_mean(
                [f["neigung"] for f in relevante_flaechen],
                [f["area"] for f in relevante_flaechen]
            ),
            2
        )
        mittlerer_azimut = round(
            weighted_mean(
                [f["azimut"] for f in relevante_flaechen],
                [f["area"] for f in relevante_flaechen]
            ),
            2
        )

    relevante_flaeche = float(sum(f["area"] for f in relevante_flaechen))
    if relevante_flaeche <= 0:
        return None

    nutzbare_dachflaeche = relevante_flaeche * nutzfaktor
    modulflaeche = nutzbare_dachflaeche * modulfaktor
    installierbare_leistung_kwp = modulflaeche * PV_PARAMS["installable_power_per_module_area_kwp_per_m2"]
    irradiance_factor = get_irradiance_factor(ref_x, ref_y, DWD_RASTER, DWD_DATA)

    # Technisches Potenzial nur ausweisen, wenn die Mindest-Modulfläche erreicht wird.
    if mode == "technisch" and modulflaeche < PV_PARAMS["min_module_area_m2"]:
        return {
            "Relevante_Dachflaeche_m2": round(relevante_flaeche, 2),
            "Nutzbare_Dachflaeche_m2": round(nutzbare_dachflaeche, 2),
            "Modulflaeche_m2": round(modulflaeche, 2),
            "Installierbare_Leistung_kWp": 0.0,
            "Spezifischer_Ertrag_kWh_kWp": 0.0,
            "Jahresertrag_kWh": 0.0,
            "Azimut_Grad": round(mittlerer_azimut, 2) if mittlerer_azimut is not None else None,
            "Neigung_Grad": round(mittlere_neigung, 2) if mittlere_neigung is not None else None,
            "Irradiance_Faktor": round(irradiance_factor, 4),
        }

    # Wirtschaftliches Potenzial nur ausweisen, wenn die Mindestleistung erreicht wird.
    if mode == "wirtschaftlich" and installierbare_leistung_kwp < PV_PARAMS["min_economic_power_kwp"]:
        return None

    if roof_category == "Flachdach":
        spezifischer_ertrag = estimate_specific_yield_kwh_per_kwp("Flachdach", 180.0, irradiance_factor)
        jahresertrag_kwh = installierbare_leistung_kwp * spezifischer_ertrag
    else:
        jahresertrag_kwh = 0.0
        gesamt_modulflaeche = 0.0
        for f in relevante_flaechen:
            modulflaeche_f = f["area"] * nutzfaktor * modulfaktor
            leistung_f = modulflaeche_f * PV_PARAMS["installable_power_per_module_area_kwp_per_m2"]
            ertrag_f = leistung_f * estimate_specific_yield_kwh_per_kwp("GeneigtesDach", f["azimut"], irradiance_factor)
            jahresertrag_kwh += ertrag_f
            gesamt_modulflaeche += modulflaeche_f
        # Spezifischer Ertrag als Durchschnitt für die Ausgabe
        spezifischer_ertrag = round(jahresertrag_kwh / installierbare_leistung_kwp, 1) if installierbare_leistung_kwp > 0 else 0.0

    return {
        "Relevante_Dachflaeche_m2": round(relevante_flaeche, 2),
        "Nutzbare_Dachflaeche_m2": round(nutzbare_dachflaeche, 2),
        "Modulflaeche_m2": round(modulflaeche, 2),
        "Installierbare_Leistung_kWp": round(installierbare_leistung_kwp, 3),
        "Spezifischer_Ertrag_kWh_kWp": round(spezifischer_ertrag, 1),
        "Jahresertrag_kWh": round(jahresertrag_kwh, 1),
        "Azimut_Grad": round(mittlerer_azimut, 2) if mittlerer_azimut is not None else None,
        "Neigung_Grad": round(mittlere_neigung, 2) if mittlere_neigung is not None else None,
        "Irradiance_Faktor": round(irradiance_factor, 4), 
    }




def map_function_code(code):
    if code is None:
        return "Unbekannt"

    if code in FUNCTION_MAPPING:
        return FUNCTION_MAPPING[code]

    # Fallbacks für nicht in der XML enthaltene Codes
    if code.startswith("31001"):
        return "Sonstiges Gebäude"
    if code.startswith("51001"):
        return "Sonstiger Turm"
    if code.startswith("51002"):
        return "Sonstige bauliche Anlage für Industrie und Gewerbe"
    if code.startswith("51003"):
        return "Sonstiger Vorratsbehälter / Speicherbau"
    if code.startswith("51006"):
        return "Sonstiges Bauwerk für Sport, Freizeit und Erholung"
    if code.startswith("51007"):
        return "Sonstiges historisches Bauwerk"
    if code.startswith("51009"):
        return "Sonstiges Bauwerk"
    if code.startswith("52003"):
        return "Sonstige Schleuse"
    if code.startswith("53001"):
        return "Sonstiges Bauwerk im Verkehrsbereich"
    if code.startswith("53009"):
        return "Sonstiges Bauwerk im Gewässerbereich"

    return "Unbekannt"

def parse_buildings_from_file(file_path: Path):
    results = []
    tree = parse_xml_tree(file_path)
    if tree is None:
        return results

    root = tree.getroot()
    source_crs = detect_source_crs(root)
    transformer_to_target = build_transformer(source_crs, TARGET_CRS)
    print(f"Quelldatei-CRS: {source_crs or 'unbekannt'} -> Ziel-CRS: {TARGET_CRS}")
    bundesland_path = detect_bundesland_from_path(file_path)
    buildings = root.findall(".//bldg:Building", namespaces=NS)
    if not buildings:
        return results

    for building in buildings:
        gebaeude_id = building.attrib.get("{http://www.opengis.net/gml}id", "unbekannt")
        function_code = extract_function_code(building)
        roof_type_code = text_or_none(building.find(".//bldg:roofType", namespaces=NS))
        roof_type_code = roof_type_code.split("#")[-1] if roof_type_code else None
        roof_type = ROOF_TYPE_MAPPING.get(roof_type_code, "Unbekannt")
        measured_height = text_or_none(building.find(".//bldg:measuredHeight", namespaces=NS))

        gemeindeschluessel_attr = get_string_attribute(building, "Gemeindeschluessel")
        dachneigung_attr = safe_float(get_string_attribute(building, "Dachneigung"))
        dachorientierung_attr = safe_float(get_string_attribute(building, "Dachorientierung"))
        dachflaeche_attr = safe_float(get_string_attribute(building, "Dachflaeche"))
        ort_attr, adresse = get_address_parts(building)

        teilflaechen = []
        roof_surfaces = building.findall(".//bldg:RoofSurface", namespaces=NS)
        for roof in roof_surfaces:
            polygons = roof.findall(".//gml:Polygon", namespaces=NS)
            for polygon in polygons:
                try:
                    coords = extract_coords_from_polygon(polygon)
                    if len(coords) < 3:
                        continue

                    normal = berechne_normalvektor(coords[0], coords[1], coords[2])
                    if normal is None:
                        continue

                    area_3d = polygon_area_3d(coords)
                    if area_3d <= 0:
                        continue

                    centroid_x, centroid_y = polygon_centroid_xy(coords)

                    teilflaechen.append({
                        "area": area_3d,
                        "azimut": berechne_azimut(normal),
                        "neigung": berechne_neigung(normal),
                        "centroid_x": centroid_x,
                        "centroid_y": centroid_y,
                    })
                except Exception:
                    continue

        if not teilflaechen:
            continue

        gesamt_dachflaeche = float(sum(f["area"] for f in teilflaechen))
        roof_category, geom_weighted_slope_deg = classify_roof_by_geometry(teilflaechen)
        if roof_category is None:
            continue

        ref_x, ref_y = calculate_reference_point(teilflaechen)
        ref_x, ref_y = transform_xy(ref_x, ref_y, transformer_to_target)
        if ref_x is None or ref_y is None:
            continue

        technisch = calculate_potential_metrics(
            teilflaechen=teilflaechen,
            roof_category=roof_category,
            mode="technisch",
            ref_x=ref_x,      
            ref_y=ref_y,      
        )

        wirtschaftlich = calculate_potential_metrics(
            teilflaechen=teilflaechen,
            roof_category=roof_category,
            mode="wirtschaftlich",
            ref_x=ref_x,      
            ref_y=ref_y,      
        )

        if technisch is None and wirtschaftlich is None:
            continue

        technisch = technisch or empty_potential_result()
        wirtschaftlich = wirtschaftlich or empty_potential_result()

        bundesland_vorlaeufig = get_bundesland_from_ags(gemeindeschluessel_attr) or bundesland_path
        landkreis_code_vorlaeufig = str(gemeindeschluessel_attr)[:5] if gemeindeschluessel_attr else None


        funktion = map_function_code(function_code)
        if funktion in EXCLUDE_FUNKTIONEN:
            continue


        results.append({
            "Bundesland": bundesland_vorlaeufig,
            "Landkreis_Code": landkreis_code_vorlaeufig,
            "Gemeindeschluessel": gemeindeschluessel_attr,
            "Ort": ort_attr,
            "Adresse": adresse,
            "Gebaeude_ID": gebaeude_id,
            "Referenzpunkt_X": round(ref_x, 2) if ref_x else None,
            "Referenzpunkt_Y": round(ref_y, 2) if ref_y else None,
            "Funktionscode": function_code,
            "Funktion": funktion,
            "RoofType_Code": roof_type_code,
            "RoofType_Geometrisch": roof_category,
            "Quelldatei": Path(file_path).name,  # Speichert nur den Dateinamen, nicht den vollständigen Pfad
            "Dachflaeche_Gesamt_m2": round(gesamt_dachflaeche, 2),
            "Geometrisch_Gewichtete_Neigung_Grad": round(geom_weighted_slope_deg, 2) if geom_weighted_slope_deg else None,

            "Technisch_Relevante_Dachflaeche_m2": round(technisch["Relevante_Dachflaeche_m2"], 2),
            "Technisch_Nutzbare_Dachflaeche_m2": round(technisch["Nutzbare_Dachflaeche_m2"], 2),
            "Technisch_Modulflaeche_m2": round(technisch["Modulflaeche_m2"], 2),
            "Technisch_Installierbare_Leistung_kWp": round(technisch["Installierbare_Leistung_kWp"], 3),
            "Technisch_Spezifischer_Ertrag_kWh_kWp": round(technisch["Spezifischer_Ertrag_kWh_kWp"], 1),
            "Technisch_Jahresertrag_kWh": round(technisch["Jahresertrag_kWh"], 2),
            "Technisch_Azimut_Grad": round(technisch["Azimut_Grad"], 1) if technisch["Azimut_Grad"] else None,
            "Technisch_Neigung_Grad": round(technisch["Neigung_Grad"], 2) if technisch["Neigung_Grad"] else None,


            "Wirtschaftlich_Relevante_Dachflaeche_m2": round(wirtschaftlich["Relevante_Dachflaeche_m2"], 2),
            "Wirtschaftlich_Nutzbare_Dachflaeche_m2": round(wirtschaftlich["Nutzbare_Dachflaeche_m2"], 2),
            "Wirtschaftlich_Modulflaeche_m2": round(wirtschaftlich["Modulflaeche_m2"], 2),
            "Wirtschaftlich_Installierbare_Leistung_kWp": round(wirtschaftlich["Installierbare_Leistung_kWp"], 3),
            "Wirtschaftlich_Spezifischer_Ertrag_kWh_kWp": round(wirtschaftlich.get("Spezifischer_Ertrag_kWh_kWp", 0.0), 1),
            "Wirtschaftlich_Jahresertrag_kWh": round(wirtschaftlich["Jahresertrag_kWh"], 2),
            "Wirtschaftlich_Azimut_Grad": round(wirtschaftlich["Azimut_Grad"], 1) if wirtschaftlich["Azimut_Grad"] else None,
            "Wirtschaftlich_Neigung_Grad": round(wirtschaftlich["Neigung_Grad"], 2) if wirtschaftlich["Neigung_Grad"] else None,

            "Gemessene_Hoehe_m": round(safe_float(measured_height), 2) if safe_float(measured_height) else None,
            "DWD_Irradiance_Faktor": technisch.get("Irradiance_Faktor", None),
            "Anzahl_Dachflaechen": len(teilflaechen),

            # Alle nördlich orientierten Dachteilflächen, inklusive flacher Dachflächen
            "Anzahl_Dachflaechen_Nord": sum(
                1 for f in teilflaechen
                if classify_orientation(f.get("azimut")) == "N"
            ),

            # Anzahl der geneigten Dachteilflächen
            "Anzahl_Dachflaechen_Geneigt": sum(
                1 for f in teilflaechen
                if (f.get("neigung") or 0) >= PV_PARAMS["flat_roof_max_slope_deg"]
            ),

            # Anzahl der flachen Dachteilflächen
            "Anzahl_Dachflaechen_Flach": sum(
                1 for f in teilflaechen
                if (f.get("neigung") or 0) < PV_PARAMS["flat_roof_max_slope_deg"]
            ),

            # Nördlich orientierte Dachteilflächen nur unter geneigten Dachflächen
            "Anzahl_Dachflaechen_Nord_Geneigt": sum(
                1 for f in teilflaechen
                if (f.get("neigung") or 0) >= PV_PARAMS["flat_roof_max_slope_deg"]
                and classify_orientation(f.get("azimut")) == "N"
            ),

            "Anzahl_Dachflaechen_Wirtschaftlich_Ungeeignet": sum(
                1 for f in teilflaechen
                if not (
                    90 <= (f.get("azimut") or 0) <= 270
                    and 10 <= (f.get("neigung") or 0) <= 60
                )
            ),
        })

    return results

# =========================================================
# RÄUMLICHE GEMEINDEZUORDNUNG
# =========================================================

def resolve_vg250_gpkg(base_dir: Path):
    if base_dir.is_file() and base_dir.suffix.lower() == ".gpkg":
        return base_dir

    candidates = list(base_dir.rglob("DE_VG250.gpkg"))
    if candidates:
        return candidates[0]

    all_gpkg = list(base_dir.rglob("*.gpkg"))
    if len(all_gpkg) == 1:
        return all_gpkg[0]

    if len(all_gpkg) > 1:
        raise FileNotFoundError(
            f"Mehrere .gpkg-Dateien gefunden. Bitte Pfad präzisieren. Erste Kandidaten: {all_gpkg[:5]}"
        )

    raise FileNotFoundError(f"Keine .gpkg-Datei unter {base_dir} gefunden.")


def select_vg250_gemeinde_layer(gpkg_path: Path):
    layers = fiona.listlayers(str(gpkg_path))
    preferred = ["vg250_gem", "VG250_GEM", "gem", "GEM"]
    for p in preferred:
        if p in layers:
            return p, layers
    for layer in layers:
        if "gem" in layer.lower():
            return layer, layers
    raise ValueError(f"Kein Gemeinde-Layer im GeoPackage gefunden. Verfügbare Layer: {layers}")


def clean_ags(series):
    s = series.astype(str).str.strip()
    s = s.str.replace(".0", "", regex=False)
    s = s.str.replace(r"\s+", "", regex=True)
    s = s.str.extract(r"(\d+)", expand=False)
    s = s.fillna("").str.zfill(8)
    s = s.replace("00000000", pd.NA)
    return s

def is_valid_ags(value):
    if value is None or pd.isna(value):
        return False
    s = str(value).strip()
    return s.isdigit() and len(s) == 8 and s != "00000000"


def is_valid_landkreis_code(value):
    if value is None or pd.isna(value):
        return False
    s = str(value).strip()
    return s.isdigit() and len(s) == 5 and s != "00000"


def spatially_assign_municipalities(df: pd.DataFrame):
    if df.empty:
        return df, pd.DataFrame()

    gpkg_path = resolve_vg250_gpkg(VG250_BASE_DIR)
    layer_name, layers = select_vg250_gemeinde_layer(gpkg_path)

    print(f"VG250-Datei: {gpkg_path}")
    print(f"VG250-Layer: {layer_name}")
    print(f"Verfügbare Layer: {list(layers)}")

    gdf_gem_all = gpd.read_file(gpkg_path, layer=layer_name)
    print("VG250 Spalten:", gdf_gem_all.columns.tolist())

    ags_candidates = ["AGS", "AGS_0", "RS", "SCH", "SCHLUESSEL"]
    gen_candidates = ["GEN", "GEN_NAM", "NAME", "GEMEINDE"]
    lkz_candidates = ["LKZ", "SN_L", "LAND", "LAND_KENN", "BL"]

    ags_col = next((c for c in ags_candidates if c in gdf_gem_all.columns), None)
    gen_col = next((c for c in gen_candidates if c in gdf_gem_all.columns), None)
    lkz_col = next((c for c in lkz_candidates if c in gdf_gem_all.columns), None)

    if ags_col is None:
        raise ValueError(f"Kein AGS-Feld gefunden! Spalten: {gdf_gem_all.columns.tolist()}")
    if gen_col is None:
        raise ValueError(f"Kein GEN-Feld gefunden! Spalten: {gdf_gem_all.columns.tolist()}")
    if lkz_col is None:
        raise ValueError(f"Kein LKZ-Feld gefunden! Spalten: {gdf_gem_all.columns.tolist()}")

    print(f"Gefunden: AGS={ags_col}, GEN={gen_col}, LKZ={lkz_col}")

    keep_cols = [ags_col, gen_col, lkz_col, "geometry"]
    gdf_gem_all = gdf_gem_all[keep_cols].copy()
    gdf_gem_all = gdf_gem_all.rename(columns={
        ags_col: "AGS_JOIN",
        gen_col: "GEN_JOIN",
        lkz_col: "LKZ_JOIN",
    })

    gdf_gem_all["AGS_JOIN"] = clean_ags(gdf_gem_all["AGS_JOIN"])

    # Bundesland-Code direkt aus dem AGS ableiten
    gdf_gem_all["STATE_CODE"] = gdf_gem_all["AGS_JOIN"].str[:2]

    if gdf_gem_all.crs is None:
        print("WARNUNG: VG250 hat kein CRS. TARGET_CRS wird angenommen.")
        gdf_gem_all = gdf_gem_all.set_crs(TARGET_CRS)
    elif str(gdf_gem_all.crs) != TARGET_CRS:
        print(f"VG250 CRS vorher: {gdf_gem_all.crs}")
        gdf_gem_all = gdf_gem_all.to_crs(TARGET_CRS)
        print(f"VG250 CRS nach Reprojektion: {gdf_gem_all.crs}")

    results = []
    debug_missing_parts = []

    bundeslaender = sorted(df["Bundesland"].dropna().unique().tolist())
    print(f"Bundesländer im Lauf: {bundeslaender}")

    for bundesland in bundeslaender:
        state_df = df[df["Bundesland"] == bundesland].copy()
        if state_df.empty:
            continue

        state_code = STATE_NAME_TO_CODE.get(bundesland)
        if state_code is None:
            print(f"WARNUNG: Kein State-Code für Bundesland gefunden: {bundesland}")
            results.append(state_df)
            continue

        gdf_pts = gpd.GeoDataFrame(
            state_df,
            geometry=gpd.points_from_xy(state_df["Referenzpunkt_X"], state_df["Referenzpunkt_Y"]),
            crs=TARGET_CRS
        )

        gdf_gem = gdf_gem_all[gdf_gem_all["STATE_CODE"] == state_code].copy()

        print(f"\n--- Spatial Join für {bundesland} ({state_code}) ---")
        print(f"Punkte: {len(gdf_pts)} | Gemeinden: {len(gdf_gem)}")
        print(f"Punkte-Bounds: {tuple(round(v, 2) for v in gdf_pts.total_bounds)}")
        print(f"Gemeinden-Bounds: {tuple(round(v, 2) for v in gdf_gem.total_bounds)}")

        if gdf_gem.empty:
            print(f"WARNUNG: Keine Gemeinden für {bundesland} gefunden.")
            joined_df = pd.DataFrame(gdf_pts.drop(columns=["geometry"], errors="ignore"))
            results.append(joined_df)
            continue

        right_cols = ["AGS_JOIN", "GEN_JOIN", "LKZ_JOIN", "geometry"]

        joined = gpd.sjoin(
            gdf_pts,
            gdf_gem[right_cols],
            how="left",
            predicate="within"
        )

        def pick_join_col(frame, base_name):
            exact = [c for c in frame.columns if c == base_name]
            if exact:
                return exact[0]
            right = [c for c in frame.columns if c == f"{base_name}_right"]
            if right:
                return right[0]
            any_match = [c for c in frame.columns if base_name in c]
            if any_match:
                return any_match[0]
            return None

        ags_col_final = pick_join_col(joined, "AGS_JOIN")
        gen_col_final = pick_join_col(joined, "GEN_JOIN")
        lkz_col_final = pick_join_col(joined, "LKZ_JOIN")

        if ags_col_final is None:
            raise RuntimeError(f"Keine AGS_JOIN Spalte gefunden! Spalten: {joined.columns.tolist()}")

        if ags_col_final != "AGS_JOIN":
            joined["AGS_JOIN"] = joined[ags_col_final]
        if gen_col_final and gen_col_final != "GEN_JOIN":
            joined["GEN_JOIN"] = joined[gen_col_final]
        if lkz_col_final and lkz_col_final != "LKZ_JOIN":
            joined["LKZ_JOIN"] = joined[lkz_col_final]

        missing_mask = joined["AGS_JOIN"].isna()

        if USE_NEAREST_FALLBACK and missing_mask.any():
            pts_missing = joined.loc[missing_mask].copy()

            nearest = gpd.sjoin_nearest(
                pts_missing.drop(columns=["index_right"], errors="ignore"),
                gdf_gem[right_cols],
                how="left",
                distance_col="distance_to_gemeinde"
            )

            nearest_ags_col = pick_join_col(nearest, "AGS_JOIN")
            nearest_gen_col = pick_join_col(nearest, "GEN_JOIN")
            nearest_lkz_col = pick_join_col(nearest, "LKZ_JOIN")

            if nearest_ags_col is None:
                raise RuntimeError(
                    f"Keine AGS_JOIN-Spalte im Nearest-Join gefunden! Spalten: {nearest.columns.tolist()}"
                )

            valid_nearest = (
                nearest["distance_to_gemeinde"].notna()
                & (nearest["distance_to_gemeinde"] <= MAX_NEAREST_DISTANCE_METER)
            )

            if valid_nearest.any():
                idxs = nearest.loc[valid_nearest].index
                joined.loc[idxs, "AGS_JOIN"] = nearest.loc[valid_nearest, nearest_ags_col].values
                if nearest_gen_col is not None:
                    joined.loc[idxs, "GEN_JOIN"] = nearest.loc[valid_nearest, nearest_gen_col].values
                if nearest_lkz_col is not None:
                    joined.loc[idxs, "LKZ_JOIN"] = nearest.loc[valid_nearest, nearest_lkz_col].values

        # Originalwerte sichern
        joined["Gemeindeschluessel_Original"] = clean_ags(joined["Gemeindeschluessel"])
        joined["Landkreis_Code_Original"] = joined["Landkreis_Code"].astype(str).str.extract(r"(\d+)", expand=False)
        joined["Landkreis_Code_Original"] = joined["Landkreis_Code_Original"].fillna("").str.zfill(5)
        joined.loc[joined["Landkreis_Code_Original"] == "00000", "Landkreis_Code_Original"] = pd.NA

        # Join-Werte separat
        joined["Gemeindeschluessel_Join"] = clean_ags(joined["AGS_JOIN"])
        joined["Landkreis_Code_Join"] = joined["Gemeindeschluessel_Join"].str[:5]

        # Finalen Gemeindeschlüssel bestimmen:
        # gültiger Originalwert hat Vorrang, sonst Join
        joined["Gemeindeschluessel"] = joined["Gemeindeschluessel_Original"]

        mask_invalid_ags = (
            ~joined["Gemeindeschluessel_Original"].apply(is_valid_ags)
            | (joined["Gemeindeschluessel_Original"].str[:2] != state_code)
        )

        joined.loc[mask_invalid_ags, "Gemeindeschluessel"] = joined.loc[mask_invalid_ags, "Gemeindeschluessel_Join"]

        # Ort ergänzen, aber nur wenn leer
        if "GEN_JOIN" in joined.columns:
            joined["Ort"] = joined["Ort"].where(
                joined["Ort"].notna() & (joined["Ort"].astype(str).str.strip() != ""),
                joined["GEN_JOIN"]
            )

        # Bundesland auf Quell-Bundesland fixieren
        joined["Bundesland"] = bundesland

        # Landkreis:
        # gültigen Originalwert behalten, sonst aus finalem AGS ableiten
        joined["Landkreis_Code"] = joined["Landkreis_Code_Original"]

        mask_invalid_lk = (
         ~joined["Landkreis_Code_Original"].apply(is_valid_landkreis_code)
            | (joined["Landkreis_Code_Original"].str[:2] != state_code)
        )

        joined.loc[mask_invalid_lk, "Landkreis_Code"] = joined.loc[mask_invalid_lk, "Gemeindeschluessel"].str[:5]

        # optionales Debug-Flag
        joined["AGS_Abweichung_Original_vs_Join"] = (
            joined["Gemeindeschluessel_Original"].notna()
            & joined["Gemeindeschluessel_Join"].notna()
            & (joined["Gemeindeschluessel_Original"] != joined["Gemeindeschluessel_Join"])
        )

        joined_df = pd.DataFrame(joined.drop(columns=["geometry", "index_right"], errors="ignore"))
        debug_missing_state = joined_df[joined_df["Gemeindeschluessel"].isna()].copy()

        print(f"{bundesland}: ohne Gemeindezuordnung = {len(debug_missing_state)}")

        results.append(joined_df)
        debug_missing_parts.append(debug_missing_state)

    final_df = pd.concat(results, ignore_index=True) if results else pd.DataFrame()
    debug_missing = pd.concat(debug_missing_parts, ignore_index=True) if debug_missing_parts else pd.DataFrame()

    return final_df, debug_missing



def aggregate_output(df: pd.DataFrame, group_cols, output_path: Path):
    agg = (
        df.groupby(group_cols, dropna=False)
        .agg(
            Anzahl_Gebaeude=("Gebaeude_ID", "count"),
            Summe_Dachflaeche_Gesamt_m2=("Dachflaeche_Gesamt_m2", "sum"),

            Summe_Technisch_Relevante_Dachflaeche_m2=("Technisch_Relevante_Dachflaeche_m2", "sum"),
            Summe_Technisch_Nutzbare_Dachflaeche_m2=("Technisch_Nutzbare_Dachflaeche_m2", "sum"),
            Summe_Technisch_Modulflaeche_m2=("Technisch_Modulflaeche_m2", "sum"),

            Summe_Wirtschaftlich_Relevante_Dachflaeche_m2=("Wirtschaftlich_Relevante_Dachflaeche_m2", "sum"),
            Summe_Wirtschaftlich_Nutzbare_Dachflaeche_m2=("Wirtschaftlich_Nutzbare_Dachflaeche_m2", "sum"),
            Summe_Wirtschaftlich_Modulflaeche_m2=("Wirtschaftlich_Modulflaeche_m2", "sum"),

            Summe_Technisch_Installierbare_Leistung_kWp=("Technisch_Installierbare_Leistung_kWp", "sum"),
            Summe_Technisch_Jahresertrag_kWh=("Technisch_Jahresertrag_kWh", "sum"),
            Summe_Wirtschaftlich_Installierbare_Leistung_kWp=("Wirtschaftlich_Installierbare_Leistung_kWp", "sum"),
            Summe_Wirtschaftlich_Jahresertrag_kWh=("Wirtschaftlich_Jahresertrag_kWh", "sum"),
        )
        .reset_index()
    )

    agg["Summe_Technisch_Installierbare_Leistung_MWp"] = agg["Summe_Technisch_Installierbare_Leistung_kWp"] / 1000.0
    agg["Summe_Technisch_Jahresertrag_GWh"] = agg["Summe_Technisch_Jahresertrag_kWh"] / 1_000_000.0
    agg["Summe_Wirtschaftlich_Installierbare_Leistung_MWp"] = agg["Summe_Wirtschaftlich_Installierbare_Leistung_kWp"] / 1000.0
    agg["Summe_Wirtschaftlich_Jahresertrag_GWh"] = agg["Summe_Wirtschaftlich_Jahresertrag_kWh"] / 1_000_000.0

    agg["Anteil_Wirtschaftlich_an_Technisch_Leistung_Prozent"] = np.where(
        agg["Summe_Technisch_Installierbare_Leistung_kWp"] > 0,
        agg["Summe_Wirtschaftlich_Installierbare_Leistung_kWp"] / agg["Summe_Technisch_Installierbare_Leistung_kWp"] * 100.0,
        0.0,
    )

    agg = agg.drop(columns=[
        "Summe_Technisch_Installierbare_Leistung_kWp",
        "Summe_Technisch_Jahresertrag_kWh",
        "Summe_Wirtschaftlich_Installierbare_Leistung_kWp",
        "Summe_Wirtschaftlich_Jahresertrag_kWh",
    ])

    agg = agg.sort_values("Summe_Technisch_Installierbare_Leistung_MWp", ascending=False)
    agg.to_csv(output_path, index=False, sep=";", encoding="utf-8-sig", decimal=",")
    return agg


def save_master_outputs(df: pd.DataFrame):
    parquet_path = OUTPUT_DIR / "gebaeude_pv_potenzial.parquet"

    # 1. Ort bereinigen
    df["Ort"] = df.apply(
        lambda x: x["GEN_JOIN"] if pd.isna(x["Ort"]) or str(x["Ort"]).strip().isdigit()
        else x["Ort"], axis=1
    )

    # 2. Redundante Spalten entfernen
    drop_cols = [
        "LKZ_JOIN", "AGS_JOIN", "Landkreis_Code_Join",
        "Landkreis_Code_Original", "Gemeindeschluessel_Original",
    ]
    df = df.drop(columns=[c for c in drop_cols if c in df.columns])

    # 3. GEN_JOIN umbenennen
    df = df.rename(columns={"GEN_JOIN": "Gemeinde_VG250"})

    # 4. float32-Optimierung
    float_cols = [
        "Referenzpunkt_X", "Referenzpunkt_Y",
        "Dachflaeche_Gesamt_m2", "Geometrisch_Gewichtete_Neigung_Grad",
        "Technisch_Relevante_Dachflaeche_m2", "Technisch_Nutzbare_Dachflaeche_m2",
        "Technisch_Modulflaeche_m2", "Technisch_Installierbare_Leistung_kWp",
        "Technisch_Spezifischer_Ertrag_kWh_kWp", "Technisch_Jahresertrag_kWh",
        "Technisch_Azimut_Grad", "Technisch_Neigung_Grad",
        "Wirtschaftlich_Relevante_Dachflaeche_m2", "Wirtschaftlich_Nutzbare_Dachflaeche_m2",
        "Wirtschaftlich_Modulflaeche_m2", "Wirtschaftlich_Installierbare_Leistung_kWp",
        "Wirtschaftlich_Spezifischer_Ertrag_kWh_kWp", "Wirtschaftlich_Jahresertrag_kWh",
        "Wirtschaftlich_Azimut_Grad", "Wirtschaftlich_Neigung_Grad",
        "Gemessene_Hoehe_m",
        "DWD_Irradiance_Faktor",
    ]
    for col in float_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("float32")

    # 5. Korrektur: Wirtschaftlich=0 wenn Technisch=0
    mask = df["Technisch_Installierbare_Leistung_kWp"] == 0
    wirtschaftlich_cols = [
        "Wirtschaftlich_Relevante_Dachflaeche_m2",
        "Wirtschaftlich_Nutzbare_Dachflaeche_m2",
        "Wirtschaftlich_Modulflaeche_m2",
        "Wirtschaftlich_Installierbare_Leistung_kWp",
        "Wirtschaftlich_Spezifischer_Ertrag_kWh_kWp",
        "Wirtschaftlich_Jahresertrag_kWh",
        "Wirtschaftlich_Azimut_Grad",
        "Wirtschaftlich_Neigung_Grad",
    ]
    for col in wirtschaftlich_cols:
        if col in df.columns:
            df.loc[mask, col] = 0.0
    print(f"Korrigiert: {mask.sum():,} Gebäude mit Technisch=0 → Wirtschaftlich=0")

    # 6. Parquet speichern
    try:
        df.to_parquet(parquet_path, index=False)
        print(f"Parquet gespeichert: {parquet_path}")
    except Exception as e:
        print(f"Parquet konnte nicht geschrieben werden ({e})")

    return parquet_path



def main():
    global VG250_BASE_DIR, OUTPUT_DIR, TARGET_CRS
    global MAX_NEAREST_DISTANCE_METER, TEST_LIMIT_FILES_PER_STATE
    global FUNCTION_MAPPING, DWD_RASTER, DWD_DATA

    args = parse_args()

    VG250_BASE_DIR = args.vg250
    OUTPUT_DIR = args.output_dir
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    if args.dwd_raster:
        DWD_RASTER, DWD_DATA = load_dwd_raster(args.dwd_raster)
    else:
        print("Kein DWD-Strahlungsraster übergeben. Es wird mit Faktor 1.0 gerechnet.")
        DWD_RASTER, DWD_DATA = None, None

    TARGET_CRS = args.target_crs
    MAX_NEAREST_DISTANCE_METER = args.max_nearest_distance
    TEST_LIMIT_FILES_PER_STATE = args.test_limit_files_per_state

    FUNCTION_MAPPING = load_function_mapping_from_xml(args.function_map)

    input_paths = [args.input_root / state for state in args.states]

    input_files = []

    for input_path in input_paths:
        if not input_path.exists():
            print(f"WARNUNG: Eingabeordner nicht gefunden: {input_path}")
            continue

        state_files = find_input_files(input_path)
        state_files = sorted(set(state_files))

        if TEST_LIMIT_FILES_PER_STATE is not None:
            state_files = state_files[:TEST_LIMIT_FILES_PER_STATE]

        print(f"{input_path.name}: {len(state_files)} Dateien ausgewählt")
        input_files.extend(state_files)

    input_files = sorted(set(input_files))

    print("Eingabeordner:")
    for p in input_paths:
        print(f"  - {p}")
    print(f"Ausgabeordner: {OUTPUT_DIR}")
    print(f"TARGET_CRS: {TARGET_CRS}")
    print(f"TEST_LIMIT_FILES_PER_STATE: {TEST_LIMIT_FILES_PER_STATE}")
    print(f"Gefundene Eingabedateien gesamt: {len(input_files)}")

    if not input_files:
        print("Keine GML/XML-Dateien in den Eingabeordnern gefunden.")
        return

    alle_ergebnisse = []
    for i, file_path in enumerate(input_files, start=1):
        print(f"[{i}/{len(input_files)}] Verarbeite: {file_path}")
        alle_ergebnisse.extend(parse_buildings_from_file(file_path))

    if not alle_ergebnisse:
        print("Keine verwertbaren Gebäude gefunden.")
        return

    df = pd.DataFrame(alle_ergebnisse)

    df = df.sort_values(
        ["Gebaeude_ID", "Technisch_Installierbare_Leistung_kWp", "Wirtschaftlich_Installierbare_Leistung_kWp"],
        ascending=[True, False, False],
    )
    df = df.drop_duplicates(subset=["Gebaeude_ID"], keep="first")

    print(f"Gebäude nach Deduplizierung: {len(df)}")

    try:
        df, debug_missing = spatially_assign_municipalities(df)
        print("Spatial Join abgeschlossen.")
        print(f"Gebäude ohne Gemeindezuordnung: {df['Gemeindeschluessel'].isna().sum()}")

    except Exception as e:
        print(f"FEHLER beim Spatial Join: {e}")
        print("ACHTUNG: Spatial Join fehlgeschlagen – Lauf wird abgebrochen, damit keine falschen Ergebnisse gespeichert werden.")
        return

    print("\nDebug-Checks:")
    print(f"- Fehlende Referenzpunkte X: {df['Referenzpunkt_X'].isna().sum()}")
    print(f"- Fehlende Referenzpunkte Y: {df['Referenzpunkt_Y'].isna().sum()}")
    print(f"- Fehlende Gemeindeschlüssel: {df['Gemeindeschluessel'].isna().sum()}")
    print(f"- Fehlende Orte: {df['Ort'].isna().sum()}")
    print(f"- Fehlende Adressen: {(df['Adresse'].isna() | (df['Adresse'].astype(str).str.strip() == '')).sum()}")

    save_master_outputs(df)

    df["Oberklasse"] = df["Funktionscode"].apply(get_oberklasse)

    aggregate_output(df, ["Bundesland"], OUTPUT_DIR / "pv_potenzial_bundeslaender.csv")
    aggregate_output(df, ["Bundesland", "Landkreis_Code"], OUTPUT_DIR / "pv_potenzial_landkreise.csv")

    agg_gemeinden = aggregate_output(df, ["Bundesland", "Gemeindeschluessel"], 
                                    OUTPUT_DIR / "pv_potenzial_gemeinden.csv")
    
    # Ortsnamen aus VG250 nachschlagen und ergänzen
    try:
        print("Lade VG250-Gemeindedaten...")
        vg250 = gpd.read_file(str(VG250_BASE_DIR), layer="vg250_gem")[["AGS", "GEN"]].drop_duplicates()
        print(f"VG250 geladen: {len(vg250):,} Gemeinden")
        
        vg250 = vg250.rename(columns={"AGS": "Gemeindeschluessel", "GEN": "Gemeindename_VG250"})
        
        agg_gemeinden["Gemeindeschluessel"] = agg_gemeinden["Gemeindeschluessel"].astype(str).str.zfill(8)
        vg250["Gemeindeschluessel"] = vg250["Gemeindeschluessel"].astype(str).str.zfill(8)
              
        agg_gemeinden = agg_gemeinden.merge(vg250, on="Gemeindeschluessel", how="left")
        fehlende_namen = agg_gemeinden["Gemeindename_VG250"].isna().sum()

        # Berliner Bezirke manuell ergänzen
        BERLIN_BEZIRK_MAPPING = {
            "11000001": "Berlin-Mitte",
            "11000002": "Berlin-Friedrichshain-Kreuzberg",
            "11000003": "Berlin-Pankow",
            "11000004": "Berlin-Charlottenburg-Wilmersdorf",
            "11000005": "Berlin-Spandau",
            "11000006": "Berlin-Steglitz-Zehlendorf",
            "11000007": "Berlin-Tempelhof-Schöneberg",
            "11000008": "Berlin-Neukölln",
            "11000009": "Berlin-Treptow-Köpenick",
            "11000010": "Berlin-Marzahn-Hellersdorf",
            "11000011": "Berlin-Lichtenberg",
            "11000012": "Berlin-Reinickendorf",
        }

        agg_gemeinden["Gemeindename_VG250"] = agg_gemeinden.apply(
            lambda x: BERLIN_BEZIRK_MAPPING.get(
                str(x["Gemeindeschluessel"]), x["Gemeindename_VG250"]
            ) if pd.isna(x["Gemeindename_VG250"]) else x["Gemeindename_VG250"],
            axis=1
        )
        fehlende_namen_nach_berlin = agg_gemeinden["Gemeindename_VG250"].isna().sum()
        print(f"Gemeinden ohne Namen nach Berlin-Mapping: {fehlende_namen_nach_berlin:,}")
        
        cols = list(agg_gemeinden.columns)
        cols.remove("Gemeindename_VG250")
        cols.insert(2, "Gemeindename_VG250")
        agg_gemeinden = agg_gemeinden[cols]
        
        agg_gemeinden.to_csv(OUTPUT_DIR / "pv_potenzial_gemeinden.csv", 
                              index=False, sep=";", encoding="utf-8-sig", decimal=",")
        print(f"Gemeinden gespeichert: {len(agg_gemeinden):,} Einträge")
        
    except Exception as e:
        print(f"WARNUNG: Gemeindename konnte nicht aus VG250 geladen werden: {e}")
        import traceback
        traceback.print_exc()

    aggregate_output(df, ["Bundesland", "Oberklasse"], OUTPUT_DIR / "pv_potenzial_oberklassen.csv")
    aggregate_output(df, ["Bundesland", "Oberklasse", "Funktion"], OUTPUT_DIR / "pv_potenzial_gebaeudefunktionen.csv")

    

    print("\nFertig.")
    print(f"Parquet: {OUTPUT_DIR / 'gebaeude_pv_potenzial.parquet'}")
    print(f"Bundesländer: {OUTPUT_DIR / 'pv_potenzial_bundeslaender.csv'}")
    print(f"Landkreise: {OUTPUT_DIR / 'pv_potenzial_landkreise.csv'}")
    print(f"Gemeinden: {OUTPUT_DIR / 'pv_potenzial_gemeinden.csv'}")
    print(f"Oberklassen: {OUTPUT_DIR / 'pv_potenzial_oberklassen.csv'}")
    print(f"Gebäudefunktionen: {OUTPUT_DIR / 'pv_potenzial_gebaeudefunktionen.csv'}")
    print(f"Anzahl Gebäude: {len(df)}")
    print(f"Technische Gesamtleistung [GWp]: {df['Technisch_Installierbare_Leistung_kWp'].sum() / 1_000_000:.3f}")
    print(f"Technischer Jahresertrag [TWh]: {df['Technisch_Jahresertrag_kWh'].sum() / 1_000_000_000:.3f}")
    print(f"Wirtschaftliche Gesamtleistung [GWp]: {df['Wirtschaftlich_Installierbare_Leistung_kWp'].sum() / 1_000_000:.3f}")
    print(f"Wirtschaftlicher Jahresertrag [TWh]: {df['Wirtschaftlich_Jahresertrag_kWh'].sum() / 1_000_000_000:.3f}")

if __name__ == "__main__":
    main()