# -*- coding: utf-8 -*-
"""
Download-Skript für LoD2-/CityGML-Gebäudedaten der deutschen Bundesländer.

Das Skript lädt verfügbare LoD2-Rohdaten aus verschiedenen Open-Data-Quellen
der Bundesländer herunter und speichert sie in einer einheitlichen
Ordnerstruktur.

Eingaben:
    - Teilweise lokale Linklisten im Ordner requirements/listen
    - Internetzugang
    - Optional: aria2c für große Metalink-Downloads, z. B. Bayern

Ausgaben:
    - Rohdaten im Ordner Downloads_Bundeslaender/Roh
    - Logdateien für einzelne Downloadprozesse

Hinweis:
    Große Rohdaten sollten nicht in ein GitHub-Repository aufgenommen werden.
"""

import json
import os
import re
import subprocess
import time
import traceback
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin
import requests
import urllib3
from bs4 import BeautifulSoup
from tqdm import tqdm
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


# --------------------------------------------------------------------
# Basisordner (server-tauglich, OS-unabhängig)
# --------------------------------------------------------------------

# Ordner, in dem dieses Skript liegt
ROOT_DIR = Path(__file__).resolve().parent

# Haupt-Download-Ordner (kann per BASE_DOWNLOAD_DIR überschrieben werden)
DOWNLOAD_ROOT = Path(
    os.getenv("BASE_DOWNLOAD_DIR", ROOT_DIR / "Downloads_Bundeslaender")
)

# Alle Rohdaten landen im Unterordner "Roh"
BASE_DOWNLOAD_DIR = DOWNLOAD_ROOT / "Roh"
BASE_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Basisordner für Hilfsdateien
LISTEN_BASE_DIR = Path(
    os.getenv("LISTEN_BASE_DIR", ROOT_DIR / "requirements" / "listen")
)


def ensure_folder(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path




# --------------------------------------------------------------------
# Ausführungs- und Fehlerbehandlungsfunktionen
# --------------------------------------------------------------------

def run_safe(name: str, fn):
    print(f"\n--- Starte: {name} ---")
    try:
        fn()
        print(f"--- Fertig: {name} ---")
    except Exception as e:
        print(f"Fehler in {name}: {e}")
        print("Traceback:")
        traceback.print_exc()
        print(f"--- Überspringe {name}, mache weiter ---")


def find_working_hessen_date(example_url, days_forward=100, days_back=100, timeout=20):
    """
    Findet ein funktionierendes Hessen-Downloadcenter-Datum (YYYYMMDD),
    indem echte ZIP-Dateien getestet werden (HEAD + GET Range).
    """

    m = re.search(r"/downloadcenter/(\d{8})/", example_url)
    if not m:
        raise ValueError("Kein Datumsblock im Hessen-Link gefunden")

    base_date_str = m.group(1)
    base_date = datetime.strptime(base_date_str, "%Y%m%d")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
        "Connection": "keep-alive",
    }

    def url_exists(url: str) -> bool:
        # 1) HEAD versuchen
        try:
            r = requests.head(
                url,
                headers=headers,
                allow_redirects=True,
                timeout=timeout,
            )
            if r.status_code in (200, 206):
                return True
        except Exception:
            pass

        # 2) Fallback: GET mit Range (1 Byte)
        try:
            h = dict(headers)
            h["Range"] = "bytes=0-0"
            r = requests.get(
                url,
                headers=h,
                stream=True,
                allow_redirects=True,
                timeout=timeout,
            )
            return r.status_code in (200, 206)
        except Exception:
            return False

    print("Suche gültigen Hessen-Downloadcenter-Zeitstempel …")

    # zuerst vorwärts (realistisch bei Hessen!)
    for delta in range(0, days_forward + 1):
        test_date = base_date + timedelta(days=delta)
        date_str = test_date.strftime("%Y%m%d")
        test_url = example_url.replace(base_date_str, date_str)

        if url_exists(test_url):
            print(f"Gültiges Hessen-Datum gefunden: {date_str}")
            return date_str

    # dann rückwärts als Fallback
    for delta in range(1, days_back + 1):
        test_date = base_date - timedelta(days=delta)
        date_str = test_date.strftime("%Y%m%d")
        test_url = example_url.replace(base_date_str, date_str)

        if url_exists(test_url):
            print(f"Gültiges Hessen-Datum gefunden: {date_str}")
            return date_str

    return None





# ---------------------------------------------------------
#  Baden-Württemberg
# ---------------------------------------------------------
def download_bw():
    print("\n=== Baden-Württemberg ===")

    output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "Baden-Wuerttemberg")
    x_range = list(range(387, 610, 2))
    y_range = list(range(5264, 5515, 2))
    base_url = "https://opengeodata.lgl-bw.de/data/lod2/LoD2_32_{x}_{y}_2_bw.zip"

    total = len(x_range) * len(y_range)

    with tqdm(total=total, desc="BW Kacheln", unit="Kachel") as bar:
        for y in y_range:
            for x in x_range:
                url = base_url.format(x=x, y=y)
                filename = output_dir / f"LoD2_32_{x}_{y}_2_bw.zip"

                if filename.exists():
                    bar.update(1)
                    continue

                try:
                    r = requests.get(url, timeout=10)
                    if r.status_code == 200:
                        with filename.open("wb") as f:
                            f.write(r.content)
                except Exception:
                    pass

                bar.update(1)


# ---------------------------------------------------------
#  Bayern
# ---------------------------------------------------------
def download_bayern():
    print("\n=== Bayern ===")

    meta_url = "https://geodaten.bayern.de/odd/a/lod2/citygml/meta/metalink/09.meta4"
    bayern_list_dir = ensure_folder(LISTEN_BASE_DIR / "Bayern")
    metalink_file = bayern_list_dir / "Bayern_Downloads.meta4"
    output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "Bayern")

    # -------------------------------------------------
    # 1) Aktuelle Meta4-Datei herunterladen
    # -------------------------------------------------
    print("Lade aktuelle Bayern-Metalink-Datei …")
    try:
        r = requests.get(meta_url, timeout=30)
        r.raise_for_status()
        metalink_file.write_bytes(r.content)
        print(f"Meta4 aktualisiert: {metalink_file}")
    except Exception as e:
        print(f"Konnte Meta4 nicht laden: {e}")
        print("Abbruch Bayern-Download")
        return

    # -------------------------------------------------
    # 2) Gesamtanzahl Items aus Meta4 ermitteln
    # -------------------------------------------------
    total_items = None
    try:
        tree = ET.parse(str(metalink_file))
        root = tree.getroot()
        ns = {"ml": "urn:ietf:params:xml:ns:metalink"}
        total_items = len(root.findall("ml:file", ns))
        print(f"Meta4 enthält {total_items} Dateien.")
    except Exception as e:
        print(f"Konnte Gesamtanzahl aus Meta4 nicht lesen: {e}")
        print("   tqdm zeigt dann nur „fertige Dateien“, ohne Gesamtwert.")

    # -------------------------------------------------
    # 3) aria2 starten (stabil, aber komplett ohne Konsolen-Output)
    #    -> verhindert tqdm-Flackern
    # -------------------------------------------------
    aria2c_cmd = [
        "aria2c",
        "--continue=true",
        "--check-integrity=true",

        # Stabilität > Speed
        "--split=1",
        "--max-connection-per-server=1",
        "--max-concurrent-downloads=4",

        "--file-allocation=none",

        # Netzwerk/Retry
        "--timeout=60",
        "--connect-timeout=30",
        "--retry-wait=10",
        "--max-tries=0",

        # aria2 interne Ausgabe reduzieren (zusätzlich zur Umleitung)
        "--summary-interval=0",
        "--console-log-level=warn",
        "--show-console-readout=false",

        f"--dir={output_dir}",
        str(metalink_file),
    ]

    print("Starte Bayern-Download (tqdm Gesamtfortschritt) …")

    # aria2-Log in Datei schreiben (statt Konsole)
    aria2_log = output_dir / "aria2_bayern.log"
    log_fh = open(aria2_log, "ab")  # append, binary

    proc = subprocess.Popen(
        aria2c_cmd,
        stdout=log_fh,
        stderr=log_fh,
    )

    # -------------------------------------------------
    # 4) tqdm Gesamtfortschritt: fertige Dateien zählen
    # -------------------------------------------------

    def count_done_files() -> int:
        # „fertig“ = Datei ohne .aria2 Marker
        done = 0
        for p in output_dir.iterdir():
            if p.is_file() and not p.name.endswith(".aria2"):
                done += 1
        return done

    done0 = count_done_files()
    if total_items is None:
        bar = tqdm(desc="Bayern gesamt", unit="Datei", dynamic_ncols=True, mininterval=0.5)
    else:
        bar = tqdm(total=total_items, desc="Bayern gesamt", unit="Datei", dynamic_ncols=True, mininterval=0.5)
        bar.update(min(done0, total_items))

    last_done = done0

    try:
        while True:
            if proc.poll() is not None:
                break

            done = count_done_files()
            if done > last_done:
                bar.update(done - last_done)
                last_done = done

            time.sleep(1)

        # Finales Update nach Prozessende
        done = count_done_files()
        if done > last_done:
            bar.update(done - last_done)
            last_done = done

    finally:
        bar.close()
        log_fh.close()

    # -------------------------------------------------
    # 5) Nachkontrolle / Ergebnis
    # -------------------------------------------------
    rc = proc.returncode
    if rc == 0:
        print("aria2 beendet (Exit-Code 0).")
    else:
        print(f"aria2 beendet mit Exit-Code {rc} (evtl. blieben Dateien offen).")

    leftovers = list(output_dir.glob("*.aria2"))
    if leftovers:
        print(f"{len(leftovers)} Dateien sind noch unvollständig (.aria2 vorhanden).")
        print("   Tipp: Script einfach erneut starten – aria2 setzt fort.")
    else:
        print("Bayern vollständig heruntergeladen.")

    print(f"aria2 Logdatei: {aria2_log}")



# ---------------------------------------------------------
#  Berlin
# ---------------------------------------------------------
def download_berlin():
    print("\n=== Berlin ===")

    csv_file = LISTEN_BASE_DIR / "Berlin" / "LoD2_Kachellink.csv"
    output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "Berlin")

    if not csv_file.exists():
        print("Berlin: CSV-Datei fehlt!", csv_file)
        return

    with csv_file.open("r", encoding="utf-8") as f:
        links = [line.strip() for line in f if line.strip()]

    for url in tqdm(links, desc="Berlin Dateien", unit="Datei"):
        filename = output_dir / url.split("/")[-1]
        with requests.get(url, stream=True) as r:
            if r.status_code != 200:
                continue
            with filename.open("wb") as f:
                for chunk in r.iter_content(8192):
                    f.write(chunk)


# ---------------------------------------------------------
#  Brandenburg
# ---------------------------------------------------------
def download_brandenburg():
    print("\n=== Brandenburg ===")

    html_file = LISTEN_BASE_DIR / "Brandenburg" / "Download.htm"
    base_url = "https://data.geobasis-bb.de/geobasis/daten/3d_gebaeude/lod2_gml/"
    output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "Brandenburg")

    if not html_file.exists():
        print("Brandenburg: HTML-Datei fehlt!", html_file)
        return

    with html_file.open("r", encoding="utf-8") as f:
        soup = BeautifulSoup(f, "html.parser")

    links = [
        urljoin(base_url, a["href"])
        for a in soup.find_all("a", href=True)
        if a["href"].endswith(".zip")
    ]

    for url in tqdm(links, desc="Brandenburg Dateien", unit="Datei"):
        filename = output_dir / url.split("/")[-1]
        with requests.get(url, stream=True) as r:
            if r.status_code != 200:
                continue
            with filename.open("wb") as f:
                for chunk in r.iter_content(8192):
                    f.write(chunk)


# ---------------------------------------------------------
#  Hessen
# ---------------------------------------------------------
def download_hessen():
    print("\n=== Hessen ===")

    link_datei = LISTEN_BASE_DIR / "Hessen" / "HessenDaten.txt"
    download_ordner = ensure_folder(BASE_DOWNLOAD_DIR / "Hessen")

    if not link_datei.exists():
        print("Hessen: Link-Datei fehlt!", link_datei)
        return

    with link_datei.open("r", encoding="utf-8") as f:
        links = [line.strip() for line in f if line.strip()]

    if not links:
        print("Hessen: Keine Links gefunden.")
        return

    # Ein Beispiel-Link reicht aus, um den gültigen Downloadcenter-Zeitstempel zu bestimmen.
    new_date = find_working_hessen_date(links[0])
    if not new_date:
        print("Konnte kein gültiges Hessen-Datum finden.")
        return

    updated_links = [
        re.sub(r"/downloadcenter/\d{8}/", f"/downloadcenter/{new_date}/", url)
        for url in links
    ]

    print(f"Starte Download von {len(updated_links)} Hessen-Dateien …")

    for url in tqdm(updated_links, desc="Hessen Dateien", unit="Datei"):
        filename = download_ordner / os.path.basename(url)
        if filename.exists():
            continue

        try:
            with requests.get(url, stream=True, timeout=60) as r:
                r.raise_for_status()
                with filename.open("wb") as f:
                    for chunk in r.iter_content(8192):
                        if chunk:
                            f.write(chunk)
        except Exception as e:
            print(f"Hessen Fehler: {e}")




# ---------------------------------------------------------
#  Mecklenburg-Vorpommern
# ---------------------------------------------------------

def download_mvp(output_dir: Path | None = None):
    print("\n=== Mecklenburg-Vorpommern ===")

    def fetch_feed(url):
        resp = requests.get(url, verify=False)
        resp.raise_for_status()
        return ET.fromstring(resp.content)

    def extract_zip_links_from_feed(root):
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        return [
            link.attrib["href"]
            for link in root.findall(".//atom:link", ns)
            if link.attrib.get("href", "").lower().endswith(".zip")
        ]

    def download_file(url, target_path: Path):
        with requests.get(url, stream=True, timeout=120, verify=False) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length", 0))
            with target_path.open("wb") as f, tqdm(
                total=total,
                unit="B",
                unit_scale=True,
                desc=target_path.name,
                leave=False,
            ) as bar:
                for chunk in r.iter_content(8192):
                    if chunk:
                        f.write(chunk)
                        bar.update(len(chunk))

    if output_dir is None:
        output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "Mecklenburg-Vorpommern")
    else:
        output_dir = ensure_folder(Path(output_dir))

    base_feed_url = (
        "https://www.geodaten-mv.de/dienste/gebaeude_atom"
        "?type=dataset&id=8397b554-5cb9-4274-8be8-c20490d9a6e8"
    )

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    root = fetch_feed(base_feed_url)
    zip_links = extract_zip_links_from_feed(root)

    for url in tqdm(zip_links, desc="MVP Dateien", unit="Datei"):
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        fname = params.get("file", [os.path.basename(parsed.path)])[0]
        fname = "".join(c for c in fname if c not in r'\/:*?"<>|')
        target = output_dir / fname

        if target.exists():
            continue

        try:
            download_file(url, target)
            time.sleep(1)
        except Exception as e:
            print(f"MVP Fehler bei {fname}: {e}")


# ---------------------------------------------------------
#  Niedersachsen
# ---------------------------------------------------------
def download_niedersachsen():
    print("\n=== Niedersachsen ===")

    geojson_file = LISTEN_BASE_DIR / "Niedersachsen" / "Niedersachsen_Downloads.geojson"
    output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "Niedersachsen")

    if not geojson_file.exists():
        print("GeoJSON fehlt!", geojson_file)
        return

    with geojson_file.open("r", encoding="utf-8") as f:
        data = json.load(f)

    links = [
        feature["properties"]["xml"]
        for feature in data["features"]
        if "xml" in feature["properties"]
    ]

    for url in tqdm(links, desc="Niedersachsen Dateien", unit="Datei"):
        filename = output_dir / url.split("/")[-1]
        with requests.get(url, stream=True) as r:
            with filename.open("wb") as f:
                for chunk in r.iter_content(8192):
                    f.write(chunk)


# ---------------------------------------------------------
#  NRW
# ---------------------------------------------------------
def download_nrw():
    print("\n=== NRW ===")

    output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "NRW")
    base_url = "https://www.opengeodata.nrw.de/produkte/geobasis/3dg/lod2_gml/lod2_gml"

    x_range = range(280, 533)
    y_range = range(5577, 5801)
    total = len(x_range) * len(y_range)

    with tqdm(total=total, desc="NRW Dateien", unit="Datei") as bar:
        for x in x_range:
            for y in y_range:
                filename = f"LoD2_32_{x}_{y}_1_NW.gml"
                url = f"{base_url}/{filename}"
                save_path = output_dir / filename

                r = requests.get(url, stream=True)
                if r.status_code == 200:
                    with save_path.open("wb") as f:
                        for chunk in r.iter_content(8192):
                            f.write(chunk)

                bar.update(1)


# ---------------------------------------------------------
#  Rheinland-Pfalz
# ---------------------------------------------------------
def download_rlp():
    print("\n=== Rheinland-Pfalz ===")

    output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "Rheinland-Pfalz")
    metalink = LISTEN_BASE_DIR / "RLP" / "geb3dlo_gml_07 (2).meta4"

    if not metalink.exists():
        print("Meta4-Datei fehlt!", metalink)
        return

    tree = ET.parse(str(metalink))
    root = tree.getroot()
    ns = {"ml": "urn:ietf:params:xml:ns:metalink"}

    files = [
        (f.attrib["name"], f.find("ml:url", ns).text)
        for f in root.findall("ml:file", ns)
        if f.attrib["name"].endswith(".gml")
    ]

    for name, url in tqdm(files, desc="RLP Dateien", unit="Datei"):
        filename = output_dir / os.path.basename(name)

        if filename.exists():
            continue

        try:
            with requests.get(url, stream=True, verify=False, timeout=60) as r: # Einige Landesportale liefern Zertifikatsketten, die auf dem Server nicht immer korrekt geprüft werden.
                r.raise_for_status()                                            # Daher wird die SSL-Prüfung hier für diese Quelle deaktiviert.
                with filename.open("wb") as f:
                    for chunk in r.iter_content(8192):
                        if chunk:
                            f.write(chunk)
        except Exception as e:
            print(f"RLP Fehler: {e}")


# ---------------------------------------------------------
#  Sachsen
# ---------------------------------------------------------
def download_sachsen():
    print("\n=== Sachsen ===")

    txt_file = LISTEN_BASE_DIR / "Sachsen" / "Links Sachsen.txt"
    output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "Sachsen")

    if not txt_file.exists():
        print("Textdatei fehlt!", txt_file)
        return

    with txt_file.open("r", encoding="utf-8") as f:
        links = [line.strip() for line in f if line.strip()]

    for url in tqdm(links, desc="Sachsen Dateien", unit="Datei"):
        filename = output_dir / url.split("/")[-1]
        r = requests.get(url, stream=True)
        with filename.open("wb") as f:
            for chunk in r.iter_content(8192):
                f.write(chunk)


# ---------------------------------------------------------
#  Sachsen-Anhalt
# ---------------------------------------------------------
def download_sachsen_anhalt():
    print("\n=== Sachsen-Anhalt ===")

    link_datei = LISTEN_BASE_DIR / "Sachsen-Anhalt" / "Sachsen-Anhalt.txt"
    output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "Sachsen-Anhalt")

    if not link_datei.exists():
        print("Sachsen-Anhalt: Link-Datei fehlt!", link_datei)
        return

    with link_datei.open("r", encoding="utf-8") as f:
        links = [line.strip() for line in f if line.strip()]

    for url in tqdm(links, desc="Sachsen-Anhalt Dateien", unit="Datei"):
        filename = output_dir / os.path.basename(url)
        try:
            urllib.request.urlretrieve(url, str(filename))
        except Exception as e:
            print(f"Sachsen-Anhalt Fehler: {e}")


# ---------------------------------------------------------
#  Schleswig-Holstein
# ---------------------------------------------------------
def download_sh():
    print("\n=== Schleswig-Holstein ===")

    geojson_file = LISTEN_BASE_DIR / "SH" / "LOD2_SH_Massendownload.geojson"
    output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "Schleswig-Holstein")

    if not geojson_file.exists():
        print("GeoJSON fehlt!", geojson_file)
        return

    with geojson_file.open("r", encoding="utf-8") as f:
        data = json.load(f)

    links = [f["properties"]["link_data"] for f in data["features"]]

    for url in tqdm(links, desc="Schleswig-Holstein Dateien", unit="Datei"):
        filename = output_dir / url.split("file=")[-1].split("&")[0]
        r = requests.get(url, stream=True)
        with filename.open("wb") as f:
            for chunk in r.iter_content(8192):
                f.write(chunk)


# ---------------------------------------------------------
#  Thüringen
# ---------------------------------------------------------
def download_thueringen():
    print("\n=== Thüringen ===")

    output_dir = ensure_folder(BASE_DOWNLOAD_DIR / "Thueringen")
    feed = (
        "http://geoportal.geoportal-th.de/dienste/atom_th_gebaeude"
        "?type=dataset&id=97d152b8-9e00-49f3-9ae4-8bbb30873562"
    )

    r = requests.get(feed)
    root = ET.fromstring(r.content)
    ns = {"atom": "http://www.w3.org/2005/Atom"}

    links = [
        link.attrib["href"]
        for link in root.findall(".//atom:link", ns)
        if link.attrib["href"].endswith(".zip") and "LoD2" in link.attrib["href"]
    ]

    for url in tqdm(links, desc="Thüringen Dateien", unit="Datei"):
        filename = output_dir / url.split("/")[-1]
        r = requests.get(url, stream=True)
        with filename.open("wb") as f:
            for chunk in r.iter_content(8192):
                f.write(chunk)


# --------------------------------------------------------------------
# Programmausführung
# --------------------------------------------------------------------

if __name__ == "__main__":
    # Automatisierte Downloads für Bundesländer, bei denen der Download
    # skriptbasiert oder über vorbereitete Linklisten umgesetzt wurde.
    # Nicht aufgeführte Bundesländer wurden manuell über die jeweiligen
    # Open-Data-Portale heruntergeladen.
    jobs = [
        ("Baden-Württemberg", download_bw),
        ("Bayern", download_bayern),
        ("Berlin", download_berlin),
        ("Brandenburg", download_brandenburg),
        ("Hessen", download_hessen),
        ("Mecklenburg-Vorpommern", download_mvp),
        ("Niedersachsen", download_niedersachsen),
        ("NRW", download_nrw),
        ("Rheinland-Pfalz", download_rlp),
        ("Sachsen", download_sachsen),
        ("Sachsen-Anhalt", download_sachsen_anhalt),
        ("Schleswig-Holstein", download_sh),
        ("Thüringen", download_thueringen),
    ]

    for name, fn in jobs:
        run_safe(name, fn)

    print("\nAlle Downloads abgeschlossen!")

