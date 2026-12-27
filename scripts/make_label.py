#!/usr/bin/env python3
"""Make box labels for a set of printed hill models: a square contour map for each piece.

Usage:
    python3 scripts/make_label.py [SET] [--size 90] [--scale 75000] [--out data/labels/SET/labels.html]

Each label is the base map around one hill (the colours and shading of the topology tiles, 50 m
contours), with the outline of that hill's jigsaw piece, its name, height and number in the set,
and a key showing where the piece goes. The pieces are worked out as scripts/make_model.py makes
them. The page (labels/template.html) lays the labels out on A4 for printing, followed by cards
with the full data credits; scripts/label_pdf.js prints it to PDF.

Natural features come from labels/SET.json (scripts/label_names.py).

Needs numpy, Pillow and the GDAL Python bindings.
"""
import argparse
import json
import math
import os
import sys

import numpy as np
from osgeo import gdal, ogr, osr

import make_model
from make_furths import assets, data_url, degree_bounds, dem, merc, relief, unmerc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TITLES = {"mamores": "The Mamores", "ben-nevis": "Ben Nevis", "nevis-range": "The Nevis Range",
          "ben-lomond": "Ben Lomond", "buachaille-etive-mor": "Buachaille Etive Mòr",
          "an-teallach": "An Teallach", "cuillin": "The Cuillin"}
SCALES = (75000, 80000, 90000, 100000)  # for the labels' maps, largest first
PANEL = 22  # mm: the strip of text under the map
PX_PER_MM = 16  # of the relief, about 400 dpi
CONTOUR, INDEX = 50, 250  # m


def lonlat():
    """A transform from the National Grid to longitude and latitude."""
    osgb, wgs = osr.SpatialReference(), osr.SpatialReference()
    osgb.ImportFromEPSG(27700)
    wgs.ImportFromEPSG(4326)
    for s in (osgb, wgs):
        s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return osr.CoordinateTransformation(osgb, wgs)


def contour_lines(ds, **options):
    """Contours of a raster as (level, [(column, row), ...]) in pixel units."""
    plain = gdal.GetDriverByName("MEM").Create("", ds.RasterXSize, ds.RasterYSize, 1, gdal.GDT_Float32)
    plain.SetGeoTransform((0, 1, 0, 0, 0, 1))  # so that lines come out as (column, row)
    plain.GetRasterBand(1).WriteArray(ds.ReadAsArray())
    mem = ogr.GetDriverByName("Memory").CreateDataSource("")
    layer = mem.CreateLayer("lines")
    layer.CreateField(ogr.FieldDefn("level", ogr.OFTReal))
    gdal.ContourGenerateEx(plain.GetRasterBand(1), layer,
                           options=["ELEV_FIELD=0"] + [f"{k}={v}" for k, v in options.items()])
    return [(f.GetField("level"), f.geometry().GetPoints()) for f in layer]


def outlines(grid):
    """Each piece's outline, as rings in mm on the model (x east, y north)."""
    cell = grid["x"][0, 1] - grid["x"][0, 0]
    rings = []
    for field in grid["fields"]:
        # A border outside the piece closes outlines that run along the edge of the frame
        padded = np.pad(field, 1, constant_values=-1.0)
        src = gdal.GetDriverByName("MEM").Create("", padded.shape[1], padded.shape[0], 1, gdal.GDT_Float32)
        src.GetRasterBand(1).WriteArray(padded)
        # GDAL puts a pixel's centre at half a pixel, and the padding adds one more
        rings.append([[((c - 1.5) * cell, (r - 1.5) * cell) for c, r in pts]
                      for _, pts in contour_lines(src, FIXED_LEVELS=0)])
    return rings


def contours(extent, width, height):
    """The frame's contours as [index?, [[x, y], ...]], in fractions of the frame."""
    w, h = width * 6, height * 6  # about 13 m a pixel, finer than the elevation data
    ds = dem(extent, w, h)
    z = ds.ReadAsArray()
    ds.GetRasterBand(1).WriteArray(np.where(z < -500, 0, z))
    return [[level % INDEX == 0, [[round(c / w, 5), round(r / h, 5)] for c, r in pts]]
            for level, pts in contour_lines(ds, LEVEL_INTERVAL=CONTOUR) if level > 0 and len(pts) > 3]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("set", nargs="?", default="mamores", choices=make_model.SETS)
    ap.add_argument("--size", type=float, default=90, help="side of the square label, mm (default 90)")
    ap.add_argument("--scale", type=float, help="of the label's map (default 75000, or the next that fits every piece)")
    ap.add_argument("--out", help="default data/labels/SET/labels.html")
    args = ap.parse_args()
    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
    folder = os.path.join(ROOT, "data", "labels", args.set)
    os.makedirs(folder, exist_ok=True)

    rows = [make_model.find_hill(h) for h in make_model.SETS[args.set]]
    standard = {k: v for k, v in make_model.STANDARD.items() if k != "engrave_mm"}
    grid = make_model.model_grid(rows, argparse.Namespace(set=args.set, **standard))
    ground = standard["scale"] / 1000  # metres of ground to a mm of model
    to_lonlat = lonlat()

    def geographic(x, y):
        lon, lat, _ = to_lonlat.TransformPoint(float(grid["origin"][0] + x * ground), float(grid["origin"][1] + y * ground))
        return [round(lon, 6), round(lat, 6)]

    mm_rings = outlines(grid)
    hills = []
    for i, (row, name) in enumerate(zip(rows, grid["names"])):
        hills.append({
            "name": name.split(" - ")[-1], "number": i + 1, "m": float(row["Metres"]), "ft": float(row["Feet"]),
            "gridref": row["Grid ref"], "lon": float(row["Longitude"]), "lat": float(row["Latitude"]),
            "outline": [[geographic(*p) for p in ring] for ring in mm_rings[i]],
            "key": [[[round(float(x), 1), round(float(y), 1)] for x, y in ring[::3] + ring[:1]] for ring in mm_rings[i]],
        })

    width, height = args.size, args.size - PANEL
    frames = []
    for hill in hills:
        ring = [merc(*p) for r in hill["outline"] for p in r]
        xs, ys = zip(*ring)
        cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        coslat = math.cos(math.radians(unmerc(cx, cy)[1]))
        # The piece's width and height on the ground, m
        frames.append((cx, cy, coslat, (max(xs) - min(xs)) * coslat, (max(ys) - min(ys)) * coslat))

    # One scale for the whole set, with a little room around the biggest piece
    def fits(scale):
        return all(w <= 0.95 * width * scale / 1000 and h <= 0.95 * height * scale / 1000 for *_, w, h in frames)

    scale = args.scale or next((s for s in SCALES if fits(s)), SCALES[-1])
    if not fits(scale):
        print("A piece does not fit: use a larger --scale or --size", file=sys.stderr)
    bounds = []
    for hill, (cx, cy, coslat, *_) in zip(hills, frames):
        print(hill["name"], file=sys.stderr)
        # Mercator metres are ground metres over cos(latitude), so this is the scale on paper
        half_w = width * scale / 2000 / coslat
        half_h = height * scale / 2000 / coslat
        extent = (cx - half_w, cy - half_h, cx + half_w, cy + half_h)
        pixels = (round(width * 4), round(height * 4))
        hill["extent"] = extent
        hill["image"] = data_url(relief({"rect": (0, 0, *pixels), "extent": extent},
                                        scale=PX_PER_MM // 4))
        hill["contours"] = contours(extent, *pixels)
        bounds.append(degree_bounds(extent))

    box = [min(b[0] for b in bounds), min(b[1] for b in bounds), max(b[2] for b in bounds), max(b[3] for b in bounds)]
    with open(os.path.join(folder, "bounds.json"), "w", encoding="utf-8") as f:
        json.dump(box, f)
    names = os.path.join(ROOT, "labels", f"{args.set}.json")
    features = []
    if os.path.exists(names):
        with open(names, encoding="utf-8") as f:
            features = json.load(f)
    else:
        print(f"No {names}: run scripts/label_names.py {args.set} for the names, then this again", file=sys.stderr)

    d3, css = assets()
    data = {"set": TITLES.get(args.set, args.set), "size": args.size, "panel": PANEL, "scale": scale,
            "frame": [round(float(grid["x"].max()), 1), round(float(grid["y"].max()), 1)],
            "hills": hills, "features": features}
    with open(os.path.join(ROOT, "labels", "template.html"), encoding="utf-8") as f:
        page = f.read()
    page = (page.replace("/*FONTS*/", css).replace("/*D3*/", d3.replace("</script", "<\\/script"))
            .replace("/*DATA*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/")))
    out = args.out or os.path.join(folder, "labels.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"Wrote {out} ({os.path.getsize(out) / 1e6:.1f} MB, {len(hills)} labels)", file=sys.stderr)


if __name__ == "__main__":
    main()
