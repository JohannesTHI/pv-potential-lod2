# PV-Potenzialanalyse mit LoD2-Daten

Dieses Repository enthält Python-Skripte zum Download und zur Verarbeitung von LoD2-/CityGML-Gebäudedaten der deutschen Bundesländer. Ziel ist die Berechnung von Photovoltaik-Potenzialen auf Gebäudedächern auf Basis von Dachflächengeometrien, Dachneigung, Ausrichtung, Gebäudefunktion, Verwaltungsgrenzen und optionalen Globalstrahlungsdaten.

## Projektstruktur

```text
pv-potential-lod2/
├── config/
│   └── BuildingFunctionTypeAdV.xml
├── grenzen/
│   └── DE_VG250.gpkg       # DE_VG250.gpkg muss hier lokal abgelegt werden
├── requirements/
│   └── listen/
├── download_lod2_data.py
├── process_pv_potential.py
├── requirements.txt
├── .gitignore
└── README.md
```

## Skripte

### `download_lod2_data.py`

Dieses Skript lädt LoD2-/CityGML-Rohdaten aus verschiedenen Open-Data-Quellen der Bundesländer herunter und speichert sie in einer einheitlichen Ordnerstruktur.

Für einige Bundesländer werden vorbereitete Linklisten im Ordner `requirements/listen/` benötigt.

Beispiele:

```text
requirements/listen/Berlin/LoD2_Kachellink.csv
requirements/listen/Brandenburg/Download.htm
requirements/listen/Hessen/HessenDaten.txt
requirements/listen/Niedersachsen/Niedersachsen_Downloads.geojson
requirements/listen/RLP/geb3dlo_gml_07 (2).meta4
requirements/listen/Sachsen/Links Sachsen.txt
requirements/listen/Sachsen-Anhalt/Sachsen-Anhalt.txt
requirements/listen/SH/LOD2_SH_Massendownload.geojson
```

Einige Bundesländer wurden nicht vollständig über das Skript automatisiert, da der Download direkt über die jeweiligen Open-Data-Portale durchgeführt werden konnte. Diese Daten müssen anschließend manuell in die gleiche Ordnerstruktur einsortiert werden.

### `process_pv_potential.py`

Dieses Skript verarbeitet LoD2-/CityGML-Gebäudedaten und berechnet gebäudebezogene PV-Potenziale. Dabei werden unter anderem Dachflächen, Dachneigung, Dachausrichtung, nutzbare Modulfläche, installierbare Leistung und erwartete Jahreserträge berechnet. Zusätzlich werden Gebäude über VG250-Daten räumlich Gemeinden und Landkreisen zugeordnet.

## Installation

Die benötigten Python-Pakete können über `requirements.txt` installiert werden:

```bash
pip install -r requirements.txt
```

## Download der LoD2-Daten

Das Download-Skript kann direkt gestartet werden:

```bash
python download_lod2_data.py
```

Standardmäßig werden die Daten im Ordner `Downloads_Bundeslaender/Roh` gespeichert.

Optional kann der Zielordner über die Umgebungsvariable `BASE_DOWNLOAD_DIR` gesetzt werden.

Beispiel für PowerShell:

```powershell
$env:BASE_DOWNLOAD_DIR="D:\LoD2_Daten"
python download_lod2_data.py
```

Beispiel für Windows CMD:

```cmd
set BASE_DOWNLOAD_DIR=D:\LoD2_Daten
python download_lod2_data.py
```

## Verarbeitung der LoD2-Daten

Beispielaufruf für Windows CMD:

```cmd
python process_pv_potential.py ^
  --input-root "input/Clean" ^
  --states Bayern ^
  --vg250 "grenzen/DE_VG250.gpkg" ^
  --function-map "config/BuildingFunctionTypeAdV.xml" ^
  --dwd-raster "config/globalstrahlung_clean.asc" ^
  --output-dir "output"
```

Beispielaufruf für PowerShell:

```powershell
python process_pv_potential.py `
  --input-root "input/Clean" `
  --states Bayern `
  --vg250 "grenzen/DE_VG250.gpkg" `
  --function-map "config/BuildingFunctionTypeAdV.xml" `
  --dwd-raster "config/globalstrahlung_clean.asc" `
  --output-dir "output"
```

Das Argument `--dwd-raster` ist optional. Wird kein DWD-Globalstrahlungsraster übergeben, rechnet das Skript mit einem Strahlungsfaktor von `1.0`.

Mehrere Bundesländer können über `--states` übergeben werden:

```cmd
python process_pv_potential.py ^
  --input-root "input/Clean" ^
  --states Bayern Hessen Sachsen ^
  --vg250 "grenzen/DE_VG250.gpkg" ^
  --function-map "config/BuildingFunctionTypeAdV.xml" ^
  --output-dir "output"
```

## Benötigte Eingangsdaten

Für die vollständige Verarbeitung werden folgende Daten benötigt:

* LoD2-/CityGML-Gebäudedaten der Bundesländer
* VG250-Verwaltungsgrenzen als GeoPackage, z. B. `DE_VG250.gpkg`
* BuildingFunctionType-AdV-Datei, z. B. `BuildingFunctionTypeAdV.xml`
* Optional: DWD-Globalstrahlungsraster, z. B. `globalstrahlung_clean.asc`

## Nicht im Repository enthaltene Daten

Große Rohdaten, Geodaten und Ergebnisdateien werden nicht im Repository gespeichert. Dazu gehören insbesondere:

```text
Downloads_Bundeslaender/
input/
output/
results/
*.zip
*.gml
*.gml.gz
*.xml.gz
*.gpkg
*.parquet
*.xlsx
*.asc
```

Diese Dateien müssen lokal bereitgestellt werden.

## Ausgaben

Das Verarbeitungsskript erzeugt unter anderem gebäudebezogene und aggregierte Ergebnisdateien, zum Beispiel:

```text
gebaeude_pv_potenzial.parquet
pv_potenzial_bundeslaender.csv
pv_potenzial_landkreise.csv
pv_potenzial_gemeinden.csv
```

Die Ausgaben werden im über `--output-dir` angegebenen Ordner gespeichert.

## Hinweis

Dieses Repository ist im Rahmen einer Bachelorarbeit zur Berechnung von Aufdach-PV-Potenzialen auf Basis von LoD2-/CityGML-Gebäudedaten entstanden.
