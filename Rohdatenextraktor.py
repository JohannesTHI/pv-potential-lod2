# -*- coding: utf-8 -*-
# rohdatenextraktor.py
import os, re, shutil, zipfile, gzip, subprocess
from pathlib import Path
from typing import Optional  # Python 3.9 kompatibel

SOURCE_BASE = os.environ.get(
    "RAW_SOURCE_DIR",
    r"Downloads_Bundeslaender\Roh"
)
TARGET_BASE = os.environ.get(
    "CLEAN_TARGET_DIR",
    r"Downloads_Bundeslaender\Clean"
)

# Rohdaten-Endungen (ohne .xml – die prüfen wir inhaltlich separat)
RAW_EXTS = {
    ".gml", ".gml.gz",
    ".slpk",
    ".gpkg",
    ".tif", ".tiff",
    ".las", ".laz",
}
ACCEPT_ZIP = True
DRY_RUN = False

WRAPPER_DIR_PATTERNS = [
    r"(?i)^daten$", r"(?i)^rohdaten$", r"(?i)^data$",
    r"(?i)^lod2.*$", r"(?i)^lod21.*$", r"(?i)^\d{4}.*$",
]
SKIP_NAME_PATTERNS = [
    r"(?i)^datenlizenz", r"(?i)\.meta4$", r"(?i)\.py$", r"(?i)\.md5$",
    r"(?i)^readme(\.txt)?$", r"(?i)^lizenz(\.txt)?$",
    # ggf. weitere Junk-Muster hier ergänzen
]

CITYGML_HINTS = [
    rb"<\s*CityModel", rb"citygml:", rb"\bgml:", rb"\bbldg:", rb"bldg:RoofSurface",
    rb"core:cityObjectMember", rb"tran:", rb"brid:", rb"veg:"
]

def ensure_dir(p: Path):
    if not p.exists() and not DRY_RUN:
        p.mkdir(parents=True, exist_ok=True)

def copy_file(src: Path, dst: Path):
    ensure_dir(dst.parent)
    if DRY_RUN:
        print(f"[DRY] COPY {src} -> {dst}")
    else:
        shutil.copy2(src, dst)

def should_skip_name(name: str) -> bool:
    return any(re.search(p, name) for p in SKIP_NAME_PATTERNS)

def is_wrapper_dir(name: str) -> bool:
    return any(re.match(p, name) for p in WRAPPER_DIR_PATTERNS)

def strip_wrapper_parts(parts):
    parts = list(parts)
    while parts and is_wrapper_dir(parts[0]):
        parts.pop(0)
    if len(parts) >= 2:
        a, b = parts[0], parts[1]
        an = re.sub(r"\.zip$", "", a, flags=re.IGNORECASE)
        if an.lower() == b.lower():
            parts = [an] + parts[2:]
    return parts

def is_citygml_xml(path: Path) -> bool:
    """Heuristik: erkenne CityGML in .xml oder .xml.gz über typische Tags."""
    try:
        if path.name.lower().endswith(".xml.gz"):
            with gzip.open(path, "rb") as f:
                head = f.read(65536)
        else:
            with open(path, "rb") as f:
                head = f.read(65536)
    except Exception:
        return False
    head = head.lower()
    return any(hint.lower() in head for hint in CITYGML_HINTS)

# -------- 7-Zip Fallback: EINBAU --------
def find_7zip() -> Optional[str]:
    """Suche 7-Zip (Standardpfade oder PATH)."""
    candidates = [
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    exe = shutil.which("7z")
    return exe

def extract_zip_to_temp(zip_path: Path, temp_base: Path) -> Path:
    """
    Versuche zuerst mit Python zipfile zu extrahieren.
    Falls die Kompression (z. B. Deflate64) nicht unterstützt wird,
    fallback auf 7-Zip.
    """
    out_dir = temp_base / zip_path.stem
    ensure_dir(out_dir)
    if DRY_RUN:
        print(f"[DRY] EXTRACT {zip_path} -> {out_dir}")
        return out_dir

    # 1) Schnellweg: Python zipfile
    try:
        with zipfile.ZipFile(zip_path, 'r') as z:
            z.extractall(out_dir)
        return out_dir
    except Exception as e_py:
        # 2) Fallback: 7-Zip
        seven_zip = find_7zip()
        if not seven_zip:
            raise RuntimeError(
                f"ZIP kann nicht mit Python entpackt werden ({e_py}). "
                "Bitte 7-Zip installieren (https://www.7-zip.org/) oder '7z' zum PATH hinzufügen."
            )
        cmd = [seven_zip, "x", str(zip_path), f"-o{str(out_dir)}", "-y"]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
            # optional: print(proc.stdout) bei Bedarf
            return out_dir
        except subprocess.CalledProcessError as e_7z:
            raise RuntimeError(
                f"7-Zip konnte {zip_path} nicht entpacken.\n"
                f"STDOUT:\n{e_7z.stdout}\nSTDERR:\n{e_7z.stderr}"
            )
# -------- Ende 7-Zip Fallback --------

def iter_raw_files_from_dir(root: Path, temp_base: Path, counters: dict):
    for r, _, files in os.walk(root):
        r_path = Path(r)
        for f in files:
            if should_skip_name(f):
                counters["skipped_by_name"] += 1
                continue

            full = r_path / f
            name_lower = f.lower()
            ext = Path(f).suffix.lower()

            # ZIP (rekursiv)
            if ext == ".zip":
                if not zipfile.is_zipfile(full):
                    counters["fake_zip"] += 1
                    continue
                counters["zip_found"] += 1
                try:
                    zdir = extract_zip_to_temp(full, temp_base)
                except Exception as e:
                    print(f"⚠️ ZIP-Problem: {full} -> {e}")
                    counters["zip_errors"] += 1
                    continue
                yield from iter_raw_files_from_dir(zdir, temp_base, counters)
                continue

            # CityGML als XML / XML.GZ
            if name_lower.endswith(".xml") or name_lower.endswith(".xml.gz"):
                if is_citygml_xml(full):
                    counters["accepted_xml_citygml"] += 1
                    rel = Path(os.path.relpath(full, root))
                    parts = strip_wrapper_parts(rel.parts)
                    yield (full, parts)
                else:
                    counters["skipped_xml_meta"] += 1
                continue

            # Klassische Rohdaten-Endungen
            if name_lower.endswith(".gml.gz"):
                counters["accepted_gml_gz"] += 1
                rel = Path(os.path.relpath(full, root))
                parts = strip_wrapper_parts(rel.parts)
                yield (full, parts)
                continue

            if ext in RAW_EXTS:
                rel = Path(os.path.relpath(full, root))
                parts = strip_wrapper_parts(rel.parts)
                yield (full, parts)
            else:
                counters["skipped_by_ext"] += 1

def find_state_roots(state_path: Path):
    candidates = []
    for p in state_path.rglob("*"):
        if p.is_dir() and p.name.lower() == "daten":
            candidates.append(p)
    if not candidates:
        for p in state_path.rglob("*"):
            if not p.is_dir():
                continue
            has_data = False
            for _, _, files in os.walk(p):
                for f in files:
                    nl = f.lower()
                    ext = Path(f).suffix.lower()
                    if (ext == ".zip" or ext in RAW_EXTS or
                        nl.endswith(".xml") or nl.endswith(".xml.gz")):
                        has_data = True; break
                if has_data: break
            if has_data:
                candidates.append(p)
    if not candidates:
        candidates = [state_path]
    candidates = sorted(set(candidates), key=lambda x: (len(str(x)), str(x)))
    filtered = []
    for c in candidates:
        if not any(str(c).startswith(str(parent) + os.sep) for parent in filtered):
            filtered.append(c)
    return filtered

def build_clean_state(state_path: Path, out_state: Path):
    print(f"\n🔹 Bundesland: {state_path.name}")
    ensure_dir(out_state)
    temp_base = out_state.parent / f"__tmp_extract_{state_path.name}"
    ensure_dir(temp_base)

    roots = find_state_roots(state_path)
    for i, root in enumerate(roots, 1):
        print(f"   ↳ Datenwurzel [{i}/{len(roots)}]: {root}")

    counters = {
        "copied": 0, "skipped_by_ext": 0, "skipped_by_name": 0,
        "zip_found": 0, "zip_errors": 0, "fake_zip": 0,
        "accepted_xml_citygml": 0, "skipped_xml_meta": 0,
        "accepted_gml_gz": 0,
    }

    for root in roots:
        for src_path, rel_parts in iter_raw_files_from_dir(root, temp_base, counters):
            rel_parts = [p for p in rel_parts if p and not is_wrapper_dir(p)]
            dst_path = (out_state / src_path.name) if not rel_parts else out_state.joinpath(*rel_parts)
            copy_file(src_path, dst_path)
            counters["copied"] += 1

    if temp_base.exists() and not DRY_RUN:
        shutil.rmtree(temp_base, ignore_errors=True)

    print(f"✅ {state_path.name}: {counters['copied']} kopiert | "
          f"{counters['zip_found']} ZIPs | {counters['fake_zip']} pseudo-ZIPs | "
          f"{counters['zip_errors']} ZIP-Fehler | skipped ext: {counters['skipped_by_ext']} | "
          f"XML CityGML ok: {counters['accepted_xml_citygml']} | XML meta skipped: {counters['skipped_xml_meta']}")

def main():
    src_base = Path(SOURCE_BASE); tgt_base = Path(TARGET_BASE)
    ensure_dir(tgt_base)
    states = [p for p in src_base.iterdir() if p.is_dir()]
    if not states:
        print("Keine Bundesland-Ordner gefunden."); return
    for state_dir in states:
        out_dir = tgt_base / f"{state_dir.name}_raw"
        build_clean_state(state_dir, out_dir)
    print("\n✨ Fertig. CityGML-XML wird jetzt übernommen, Meta-XML bleibt draußen (mit 7-Zip-Fallback für „harte“ ZIPs).")

if __name__ == "__main__":
    main()
