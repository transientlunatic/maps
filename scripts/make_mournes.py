#!/usr/bin/env python3
"""Make the map of the Mourne Mountains and the summits on a chosen hill list.

Usage:
    python3 scripts/make_mournes.py [--list arderins-carns] [--out data/mournes/mournes.html]

The terrain, colours, fonts and data sources are those of the map of the Furths
(scripts/make_furths.py). The summits come from sources/dobih.csv; the natural features, the
Mourne Wall and the towns are in mournes/names.json (see scripts/mournes_names.py).

Needs numpy, Pillow and the GDAL Python bindings.
"""
import argparse
import csv
import json
import math
import os
import re
import sys

from make_furths import assets, data_url, degree_bounds, frame, merc, relief, unmerc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data", "mournes")

# --list: the DoBIH columns that make it up (the first is drawn with solid markers), and its description
LISTS = {
    "arderins-carns": (("A", "Ca"), "the Arderins (500 m, 30 m drop) and Carns (400 to 500 m, 30 m drop)"),
    "arderins": (("A",), "the Arderins: 500 m and over, with 30 m of drop"),
    "vandeleur-lynams": (("VL",), "the Vandeleur-Lynams: 600 m and over, with 15 m of drop"),
    "hewitts": (("Hew",), "the Hewitts: 2,000 ft and over, with 30 m of drop"),
}
TITLES = {"A": "Arderin", "Ca": "Carn", "VL": "Vandeleur-Lynam", "Hew": "Hewitt"}
# DoBIH's "Mourne Mountains" area also takes in the hills around Slieve Croob, north of this
NORTH_LIMIT = 54.25

SIZE = (2000, 1320)  # the sheet, CSS pixels
MAIN = (24, 128, 1440, 1168)
LOCATOR = {"rect": (1488, 128, 488, 560), "lon": (-10.9, -5.2), "lat_mid": 53.45}


def mourne_rows():
    with open(os.path.join(ROOT, "sources", "dobih.csv"), encoding="utf-8-sig", newline="") as f:
        return [r for r in csv.DictReader(f)
                if r["Area"] == "Mourne Mountains" and float(r["Latitude"]) < NORTH_LIMIT]


def on(row, column):
    return (row.get(column) or "0").strip() not in ("", "0")


def summits(rows, columns):
    hills = []
    for r in sorted(rows, key=lambda r: -float(r["Metres"])):
        column = next((c for c in columns if on(r, c)), None)
        if column is None:
            continue
        other = re.search(r"\[(.*)\]", r["Name"])
        hills.append({
            "name": re.sub(r"\s*\[.*\]\s*$", "", r["Name"].strip()), "alt": other.group(1) if other else None,
            "m": float(r["Metres"]), "drop": float(r["Drop"] or 0), "lon": float(r["Longitude"]),
            "lat": float(r["Latitude"]), "list": TITLES[column], "solid": column == columns[0],
            "rank": len(hills) + 1,
        })
    return hills


def main_frame(rows):
    """One frame for every list, so that changing the list does not move the map or its names."""
    pts = [merc(float(r["Longitude"]), float(r["Latitude"])) for r in rows
           if any(on(r, c) for columns, _ in LISTS.values() for c in columns)]
    xs, ys = zip(*pts)
    _, _, w, h = MAIN
    width_m = max((max(xs) - min(xs)) * 1.2, (max(ys) - min(ys)) * 1.12 * w / h)
    # A little east of centre, to take in Newcastle and the coast under Donard
    return frame(MAIN, ((min(xs) + max(xs)) / 2 + 0.02 * width_m, (min(ys) + max(ys)) / 2), width_m)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--list", choices=LISTS, default="arderins-carns")
    ap.add_argument("--out", default=os.path.join(DATA, "mournes.html"))
    args = ap.parse_args()
    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")

    rows = mourne_rows()
    columns, description = LISTS[args.list]
    hills = summits(rows, columns)

    print("main map", file=sys.stderr)
    fr = main_frame(rows)
    coslat = math.cos(math.radians(unmerc(0, (fr["extent"][1] + fr["extent"][3]) / 2)[1]))
    fr["metres_per_px"] = (fr["extent"][2] - fr["extent"][0]) * coslat / MAIN[2]
    fr["image"] = data_url(relief(fr, contours=(25, 100)))

    print("locator", file=sys.stderr)
    x0, x1 = (merc(lon, 0)[0] for lon in LOCATOR["lon"])
    loc = frame(LOCATOR["rect"], ((x0 + x1) / 2, merc(0, LOCATOR["lat_mid"])[1]), x1 - x0)
    loc["image"] = data_url(relief(loc, zfactor=4, strength=0.8))

    d3, css = assets()
    os.makedirs(DATA, exist_ok=True)
    # For scripts/mournes_names.py, which needs to know what each frame shows
    with open(os.path.join(DATA, "frames.json"), "w", encoding="utf-8") as f:
        json.dump({"main": degree_bounds(fr["extent"]), "locator": degree_bounds(loc["extent"])}, f)
    with open(os.path.join(ROOT, "mournes", "names.json"), encoding="utf-8") as f:
        features = json.load(f)
    data = {"size": SIZE, "main": fr, "locator": loc, "hills": hills, "description": description, **features}
    with open(os.path.join(ROOT, "mournes", "template.html"), encoding="utf-8") as f:
        page = f.read()
    page = (page.replace("/*FONTS*/", css).replace("/*D3*/", d3.replace("</script", "<\\/script"))
            .replace("/*DATA*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/")))
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"Wrote {args.out} ({os.path.getsize(args.out) / 1e6:.1f} MB, {len(hills)} summits)", file=sys.stderr)


if __name__ == "__main__":
    main()
