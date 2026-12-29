#!/usr/bin/env python3
"""
Re-apply the PlutoSDR and map changes to an installed SDRMe_SDR (Windows) after a reinstall.

Run it after every install or update of SDRMe_SDR until the changes are part of the app source:

    python apply_pluto_app_patches.py "F:\\sdrme\\SDRME_SDR"           # apply
    python apply_pluto_app_patches.py "F:\\sdrme\\SDRME_SDR" --dry-run # check only

What it does, for an install folder that contains resources\\app.asar (or resources\\app):
  1. Unpacks app.asar to resources\\app (the original archive is kept as app.asar.bak-<date>).
  2. Server: allows the "pluto" driver in the bridge driver list.
  3. Renderer: keeps hw_family "pluto" (previously mapped to the fallback family).
  4. Maps: ADS-B radar uses LINZ Basemaps aerial imagery (no key); HFDL Global Map uses NASA GIBS
     VIIRS night lights (no key); the credits and help text name those sources.
  5. Copies the PlutoSDR bridge files (rsp1a_ws_bridge.py, pluto_driver.py, pluto\\win64 DLLs)
     into resources\\bridge\\app.

Every edited file is backed up once as <name>.before-pluto-patch. Each edit must match exactly
once, or the script stops without writing that file. Re-running is safe: finished edits are skipped.
The patches target app version 0.2.108-alpha. For other versions the script stops and reports the
pattern it could not find.
"""
import argparse
import datetime
import glob
import json
import os
import shutil
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
BT = "\\`"  # the bundle writes a template-literal backtick inside a string as \`

# (label, relative file pattern, old text, new text)
# File patterns are relative to the unpacked app folder; "{bundle}" is the renderer bundle.
EDITS = [
    ("server: allow pluto driver", "server.mjs",
     'new Set(["auto", "sdrplay", "rtlsdr", "airspyhf", "airspy"])',
     'new Set(["auto", "sdrplay", "rtlsdr", "airspyhf", "airspy", "pluto"])'),
    ("renderer: hw_family pluto (live update)", "{bundle}",
     "hwFamily:t.hw_family===`rtlsdr`||t.hw_family===`sdrplay`||t.hw_family===`airspy`||t.hw_family===`kiwi`?t.hw_family",
     "hwFamily:t.hw_family===`rtlsdr`||t.hw_family===`sdrplay`||t.hw_family===`airspy`||t.hw_family===`kiwi`||t.hw_family===`pluto`?t.hw_family"),
    ("renderer: hw_family pluto (status)", "{bundle}",
     "hwFamily:t.hw_family===`rtlsdr`||t.hw_family===`sdrplay`||t.hw_family===`airspy`?t.hw_family:e.hwFamily",
     "hwFamily:t.hw_family===`rtlsdr`||t.hw_family===`sdrplay`||t.hw_family===`airspy`||t.hw_family===`pluto`?t.hw_family:e.hwFamily"),
    ("ADS-B radar tiles: LINZ aerial", "{bundle}",
     "c.src=`https://${PL[a+n&3]}.basemaps.cartocdn.com/dark_all/${e}/${a}/${n}.png`,null}var LL=",
     "c.src=`https://basemaps.linz.govt.nz/v1/tiles/aerial/EPSG:3857/${e}/${a}/${n}.webp`,null}var LL="),
    ("ADS-B radar attribution", "{bundle}",
     "text-[8px] text-slate-400`,children:`© OpenStreetMap contributors © CARTO`})]}),Z.jsxs(`div`,{cla",
     "text-[8px] text-slate-400`,children:`© LINZ Basemaps (CC BY 4.0)`})]}),Z.jsxs(`div`,{cla"),
    ("HFDL global map tiles: NASA GIBS night lights", "{bundle}",
     "c.src=`https://${cR[a+n&3]}.basemaps.cartocdn.com/dark_all/${e}/${a}/${n}.png`,null}",
     "c.src=`https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/VIIRS_CityLights_2012/default/GoogleMapsCompatible_Level8/${e}/${n}/${a}.jpg`,null}"),
    ("HFDL global map attribution", "{bundle}",
     "bg-black/60 px-1.5 py-0.5 font-mono text-[8px] text-slate-300`,children:`© OpenStreetMap contributors © CARTO`",
     "bg-black/60 px-1.5 py-0.5 font-mono text-[8px] text-slate-300`,children:`NASA GIBS · VIIRS night lights`"),
    ("credits entry", "{bundle}",
     "{name:`CARTO Dark Matter & OpenStreetMap basemap tiles`,use:`Background map tiles in the ADS-B 1090 MHz Radar and HFDL Global Map panels`,licence:`CARTO Basemap Terms (non-commercial) & OpenStreetMap ODbL`,delivery:`user`,url:`https://carto.com/legal/`,note:`Loaded live when online (not shipped). Attribution: © OpenStreetMap contributors © CARTO. Free for non-commercial use; commercial or high-volume use may require a CARTO licence.`}",
     "{name:`LINZ Basemaps aerial imagery`,use:`Background map tiles in the ADS-B 1090 MHz Radar panel (New Zealand)`,licence:`LINZ Basemaps terms (attribution required; check the LINZ licence page)`,delivery:`user`,url:`https://basemaps.linz.govt.nz/`,note:`Loaded live when online (not shipped). Attribution: © LINZ Basemaps.`},{name:`NASA GIBS VIIRS night lights`,use:`Background map tiles in the HFDL Global Map panel`,licence:`NASA Earth observation data (public domain; NASA data policy)`,delivery:`user`,url:`https://www.earthdata.nasa.gov/engage/open-data-services-software-policies/data-use-guidance`,note:`Loaded live when online (not shipped). Attribution: NASA GIBS / VIIRS Black Marble night lights.`}"),
    ("feature summary", "{bundle}",
     "CARTO Dark Matter map, custom retention",
     "LINZ aerial map, custom retention"),
    ("help text", "{bundle}",
     "Map backgrounds on the ADS-B Radar and HFDL Global Map use **CARTO Dark Matter** tiles (" + BT + "© OpenStreetMap contributors © CARTO" + BT + ", non-commercial terms).",
     "Map backgrounds use **LINZ Basemaps** aerial imagery on the ADS-B Radar (© LINZ Basemaps) and **NASA GIBS** VIIRS night lights on the HFDL Global Map (NASA public-domain data)."),
    ("notice line", "{bundle}",
     "CARTO Dark Matter / OpenStreetMap map tiles",
     "LINZ Basemaps and NASA GIBS map tiles"),
]

# Files copied from the repo into resources\bridge\app
BRIDGE_FILES = [
    (os.path.join(REPO, "bridge", "rsp1a_ws_bridge.py"), "rsp1a_ws_bridge.py"),
    (os.path.join(REPO, "bridge", "pluto_driver.py"), "pluto_driver.py"),
]
PLUTO_DLL_DIR = os.path.join(REPO, "bridge", "pluto", "win64")
PLUTO_DOCS = [(os.path.join(REPO, "bridge", "pluto", "README.md"), "pluto/README.md")]


def read_asar(path):
    """Return (header, data_offset) of an Electron asar archive."""
    with open(path, "rb") as f:
        head = f.read(16)
        _, header_payload, _, json_len = struct.unpack("<IIII", head)
        f.seek(16)
        header = json.loads(f.read(json_len).decode("utf-8"))
    return header, 8 + header_payload


def extract_asar(src, dest, log):
    header, data_off = read_asar(src)
    count = 0

    def walk(node, prefix):
        for name, child in node.get("files", {}).items():
            rel = prefix + "/" + name if prefix else name
            if "files" in child:
                yield from walk(child, rel)
            else:
                yield rel, child

    with open(src, "rb") as f:
        for rel, entry in walk(header, ""):
            if entry.get("unpacked"):
                raise SystemExit("unpacked asar entries are not supported: " + rel)
            out = os.path.join(dest, *rel.split("/"))
            os.makedirs(os.path.dirname(out), exist_ok=True)
            f.seek(data_off + int(entry["offset"]))
            with open(out, "wb") as o:
                o.write(f.read(entry["size"]))
            count += 1
    log(f"unpacked {count} files from app.asar")


def backup_once(path, log):
    bak = path + ".before-pluto-patch"
    if not os.path.exists(bak):
        shutil.copy2(path, bak)
        log(f"  backup: {bak}")


def apply_edits(app_dir, dry_run, log):
    bundles = glob.glob(os.path.join(app_dir, "dist", "assets", "index-*.js"))
    if len(bundles) != 1:
        raise SystemExit(f"expected one renderer bundle, found {len(bundles)} in {app_dir}")
    bundle = bundles[0]
    texts = {}
    changed = set()
    for label, rel, old, new in EDITS:
        path = bundle if rel == "{bundle}" else os.path.join(app_dir, *rel.split("/"))
        if path not in texts:
            with open(path, encoding="utf-8", newline="") as f:
                texts[path] = f.read()
        text = texts[path]
        if new in text and text.count(old) == 0:
            log(f"[skip] {label}: already applied")
            continue
        n = text.count(old)
        if n != 1:
            raise SystemExit(f"[stop] {label}: expected 1 match, found {n} in {os.path.basename(path)}. "
                             "This app version differs from the one the patch was written for.")
        texts[path] = text.replace(old, new)
        changed.add(path)
        log(f"[edit] {label}")
    if dry_run:
        log("dry run: nothing written")
        return
    for path in changed:
        backup_once(path, log)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(texts[path])


def copy_bridge(res_dir, dry_run, log):
    dest_dir = os.path.join(res_dir, "bridge", "app")
    if not os.path.isdir(dest_dir):
        raise SystemExit(f"bridge folder not found: {dest_dir}")
    pairs = list(BRIDGE_FILES) + [(p, rel) for p, rel in PLUTO_DOCS]
    pairs += [(p, os.path.join("pluto", "win64", os.path.basename(p)))
              for p in sorted(glob.glob(os.path.join(PLUTO_DLL_DIR, "*.dll")))]
    for src, rel in pairs:
        if not os.path.exists(src):
            raise SystemExit(f"missing repo file: {src}")
        dst = os.path.join(dest_dir, rel)
        log(f"[copy] {rel}")
        if dry_run:
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.exists(dst):
            backup_once(dst, log)
        shutil.copy2(src, dst)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("install_dir", help="SDRME_SDR install folder (contains resources)")
    ap.add_argument("--dry-run", action="store_true", help="check the patches without writing anything")
    args = ap.parse_args()

    def log(msg):
        print(msg, flush=True)

    res = os.path.join(args.install_dir, "resources")
    if not os.path.isdir(res):
        raise SystemExit(f"no resources folder under {args.install_dir}")
    asar = os.path.join(res, "app.asar")
    app_dir = os.path.join(res, "app")

    if os.path.exists(asar):
        log(f"app.asar found: {asar}")
        if args.dry_run:
            log("dry run: the archive would be unpacked to resources\\app and renamed to a backup")
            extract_tmp = os.path.join(os.environ.get("TEMP", "."), "sdrme_asar_check")
            shutil.rmtree(extract_tmp, ignore_errors=True)
            extract_asar(asar, extract_tmp, log)
            apply_edits(extract_tmp, True, log)
            shutil.rmtree(extract_tmp, ignore_errors=True)
        else:
            if os.path.exists(app_dir):
                raise SystemExit(f"both app.asar and app folder exist; move one away first: {app_dir}")
            extract_asar(asar, app_dir, log)
            bak = os.path.join(res, f"app.asar.bak-{datetime.date.today():%Y-%m-%d}")
            os.replace(asar, bak)
            log(f"original archive kept as: {bak}")
            apply_edits(app_dir, False, log)
    elif os.path.isdir(app_dir):
        log(f"unpacked app folder found: {app_dir}")
        apply_edits(app_dir, args.dry_run, log)
    else:
        raise SystemExit("no app.asar or app folder under resources")

    copy_bridge(res, args.dry_run, log)
    log("done")


if __name__ == "__main__":
    sys.exit(main())
