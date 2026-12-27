#!/usr/bin/env python3
"""Make the map of the Furths: the 3,000 ft summits of England, Wales and Ireland.

Usage:
    python3 scripts/make_furths.py [--out data/furths/furths.html]

One overview of the islands, with an inset for each cluster of summits, in the colours of the
topology tiles (the hypsometric tints of styling/merged-dem.qml) and the Imhof-style shading of
styling/Imhof Shading.qml. The summits come from sources/dobih.csv (the `F` list).

The result is one self-contained HTML file: the relief is embedded as JPEG images and the
markers, names and frames are drawn over it in SVG with D3 (furths/template.html).

The Scottish build's data sources do not reach beyond Scotland, so this one downloads its own,
into data/furths/cache:

  * elevation: the Copernicus GLO-30 DEM (30 m),
  * water and woodland: ESA WorldCover 2021 (classes 80 and 10).

The names of lakes, valleys and so on are in furths/names.json (see scripts/furths_names.py),
and the page takes its colours and type from the Kentigern design system.

Needs numpy, Pillow and the GDAL Python bindings.
"""
import argparse
import base64
import csv
import io
import json
import math
import os
import re
import shutil
import sys
import tarfile
import urllib.error
import urllib.request

import numpy as np
from osgeo import gdal
from PIL import Image, ImageFilter

gdal.UseExceptions()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "data", "furths", "cache")

COPERNICUS = ("https://copernicus-dem-30m.s3.amazonaws.com/Copernicus_DSM_COG_10_{ns}_00_{ew}_00_DEM/"
              "Copernicus_DSM_COG_10_{ns}_00_{ew}_00_DEM.tif")
WORLDCOVER = ("https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/"
              "ESA_WorldCover_10m_2021_v200_{ns}{ew}_Map.tif")
D3 = "https://registry.npmjs.org/d3/-/d3-7.9.0.tgz"
# The Kentigern type families: (family, weight, style, file in github.com/google/fonts/ofl)
FONTS = [
    ("Lato", "300", "normal", "lato/Lato-Light.ttf"),
    ("Lato", "400", "normal", "lato/Lato-Regular.ttf"),
    ("Lato", "700", "normal", "lato/Lato-Bold.ttf"),
    ("EB Garamond", "400 800", "normal", "ebgaramond/EBGaramond%5Bwght%5D.ttf"),
    ("EB Garamond", "400 800", "italic", "ebgaramond/EBGaramond-Italic%5Bwght%5D.ttf"),
    ("Source Code Pro", "200 900", "normal", "sourcecodepro/SourceCodePro%5Bwght%5D.ttf"),
]
R = 6378137.0  # Web Mercator radius, m
SIZE = (2000, 1320)  # the sheet, CSS pixels; rasters are drawn at twice this
WATER = (170, 211, 223)  # #aad3df, the base map's water
FOREST = np.array((112, 148, 100), np.float32)

# Where each frame sits on the sheet (x, y, width, height), and the summits it holds
INSETS = [
    {"id": "brandon", "title": "Brandon", "areas": ["Brandon Group"], "rect": (24, 128, 500, 320), "min_km": 9},
    {"id": "reeks", "title": "MacGillycuddy’s Reeks", "areas": ["MacGillycuddy's Reeks"], "rect": (24, 464, 500, 500), "min_km": 6.4},
    {"id": "galtee", "title": "Galtymore", "areas": ["Galty Mountains"], "rect": (540, 932, 432, 364), "min_km": 11},
    {"id": "wicklow", "title": "Lugnaquilla", "areas": ["Dublin/Wicklow"], "rect": (988, 932, 432, 364), "min_km": 11},
    {"id": "lakes", "title": "Lake District", "areas": ["Lake District - "], "rect": (1436, 128, 540, 564), "min_km": 10},
    {"id": "snowdonia", "title": "Snowdonia", "areas": ["Snowdon", "The Carneddau", "The Glyders"], "rect": (1436, 708, 540, 588), "min_km": 10},
]
OVERVIEW = {"rect": (540, 128, 880, 788), "lon": (-10.9, -1.9), "lat_mid": 53.25}


def fetch(url, path):
    """Download url to path once. Returns None where the server has no such file (open sea)."""
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        print(f"  fetching {url}", file=sys.stderr)
        try:
            with urllib.request.urlopen(url, timeout=120) as r, open(path + ".part", "wb") as f:
                shutil.copyfileobj(r, f)
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return None
            raise
        os.replace(path + ".part", path)
    return path


def merc(lon, lat):
    return R * math.radians(lon), R * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def unmerc(x, y):
    return math.degrees(x / R), math.degrees(2 * math.atan(math.exp(y / R)) - math.pi / 2)


def frame(rect, centre, width_m):
    """A frame on the sheet showing `width_m` Mercator metres around `centre`."""
    x, y, w, h = rect
    cx, cy = centre
    height_m = width_m * h / w
    return {
        "rect": rect,
        "extent": (cx - width_m / 2, cy - height_m / 2, cx + width_m / 2, cy + height_m / 2),
    }


def summits():
    with open(os.path.join(ROOT, "sources", "dobih.csv"), encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.DictReader(f) if (r.get("F") or "0").strip() not in ("", "0")]
    hills = []
    for r in sorted(rows, key=lambda r: -float(r["Metres"])):
        name = r["Name"].strip()
        other = re.search(r"\[(.*)\]", name)
        short = re.sub(r"\s*\[.*\]\s*$", "", name).replace("Snowdon - Yr Wyddfa", "Yr Wyddfa (Snowdon)")
        inset = next(i["id"] for i in INSETS if any(r["Area"].startswith(a) for a in i["areas"]))
        hills.append({
            "name": short, "alt": other.group(1) if other else None, "m": float(r["Metres"]),
            "drop": float(r["Drop"] or 0), "lon": float(r["Longitude"]), "lat": float(r["Latitude"]),
            "country": {"E": "England", "W": "Wales", "I": "Ireland"}[r["Country"].strip()[:1]],
            "inset": inset, "rank": len(hills) + 1,
        })
    return hills


def degree_bounds(extent):
    x0, y0, x1, y1 = extent
    (w, s), (e, n) = unmerc(x0, y0), unmerc(x1, y1)
    return w, s, e, n


def warp(sources, extent, width, height, resample, dtype):
    return gdal.Warp("", sources, format="MEM", dstSRS="EPSG:3857", outputBounds=extent,
                     width=width, height=height, resampleAlg=resample, outputType=dtype, multithread=True)


def block_urls(extent, step, template):
    """The files of a `step` degree grid that cover the extent and exist (open sea has none)."""
    w, s, e, n = degree_bounds(extent)
    urls = []
    for lat in range(step * math.floor(s / step), math.floor(n) + 1, step):
        for lon in range(step * math.floor(w / step), math.floor(e) + 1, step):
            ns = f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}"
            ew = f"{'E' if lon >= 0 else 'W'}{abs(lon):03d}"
            url = template.format(ns=ns, ew=ew)
            try:
                urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=60)
            except urllib.error.HTTPError as err:
                if err.code in (403, 404):
                    continue
                raise
            urls.append("/vsicurl/" + url)
    return urls


def dem(extent, width, height):
    """Elevation on the frame's grid, read over HTTP (using overviews where zoomed out)."""
    # The files are joined first, so that resampling runs across their edges without a seam
    mosaic = gdal.BuildVRT("", block_urls(extent, 1, COPERNICUS))
    return warp(mosaic, extent, width, height, "cubic", gdal.GDT_Float32)


def landcover(extent, width, height):
    """WorldCover classes on the frame's grid."""
    return warp(block_urls(extent, 3, WORLDCOVER), extent, width, height, "mode", gdal.GDT_Byte).ReadAsArray()


def hypsometry():
    """The bands of the topology's colour ramp: upper limits (m) and colours."""
    with open(os.path.join(ROOT, "styling", "merged-dem.qml"), encoding="utf-8") as f:
        items = re.findall(r'<item color="#(\w{6})"[^>]*? value="([^"]+)"', f.read())
    limits = np.array([float(v) for _, v in items])
    colours = np.array([[int(c[i:i + 2], 16) for i in (0, 2, 4)] for c, _ in items], np.float32)
    return limits, colours


def imhof_ramp():
    with open(os.path.join(ROOT, "styling", "Imhof Shading.qml"), encoding="utf-8") as f:
        items = re.findall(r'<item [^>]*?color="#(\w{6})" value="([^"]+)"', f.read())
    values = [float(v) for _, v in items]
    colours = [[int(c[i:i + 2], 16) for c, _ in items] for i in (0, 2, 4)]
    return lambda shade: np.stack([np.interp(shade, values, c) for c in colours], axis=-1).astype(np.float32)


def relief(fr, scale=2, zfactor=1.4, strength=0.65, contours=None):
    """The shaded, tinted terrain of a frame, as a PIL image."""
    x, y, w, h = fr["rect"]
    width, height = w * scale, h * scale
    extent = fr["extent"]
    ds = dem(extent, width, height)
    z = ds.ReadAsArray()
    z = np.where(z < -500, 0, z)
    ds.GetRasterBand(1).WriteArray(z)

    # Ground metres are Mercator metres times cos(latitude)
    coslat = math.cos(math.radians(unmerc(0, (extent[1] + extent[3]) / 2)[1]))
    opts = dict(format="MEM", computeEdges=True, zFactor=zfactor, scale=coslat)
    trad = gdal.DEMProcessing("", ds, "hillshade", azimuth=315, altitude=45, **opts).ReadAsArray()
    multi = gdal.DEMProcessing("", ds, "hillshade", multiDirectional=True, **opts).ReadAsArray()
    shade = 0.45 * trad + 0.55 * multi

    limits, colours = hypsometry()
    rgb = colours[np.clip(np.searchsorted(limits, z), 0, len(limits) - 1)]
    ramp = imhof_ramp()
    flat = ramp(np.array(180.0))  # what level ground gets: leave its tint alone
    rgb = rgb * (1 + strength * (np.clip(ramp(shade) / flat, 0, 1.12) - 1))

    cover = landcover(extent, width, height)
    wood = Image.fromarray(((cover == 10) * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.5 * scale))
    alpha = (np.asarray(wood, np.float32) / 255 * 0.55)[..., None]
    rgb = rgb * (1 - alpha + alpha * FOREST / 255)

    if contours:
        step, index = contours
        band = np.floor(z / step)
        edge = np.zeros(z.shape, bool)
        edge[:-1] |= band[:-1] != band[1:]
        edge[:, :-1] |= band[:, :-1] != band[:, 1:]
        major = np.zeros(z.shape, bool)
        coarse = np.floor(z / index)
        major[:-1] |= coarse[:-1] != coarse[1:]
        major[:, :-1] |= coarse[:, :-1] != coarse[:, 1:]
        ink = np.array((110, 80, 55), np.float32)
        a = np.where(major, 0.42, np.where(edge, 0.2, 0.0))[..., None]
        rgb = rgb * (1 - a) + ink * a

    water = (z <= 0.2) | (cover == 80)
    rgb[water] = WATER
    # A darker line along the coast and the lake shores
    shore = np.zeros(water.shape, bool)
    shore[:-1] |= water[:-1] != water[1:]
    shore[:, :-1] |= water[:, :-1] != water[:, 1:]
    rgb[shore] = (110, 160, 178)
    return Image.fromarray(np.clip(rgb, 0, 255).astype(np.uint8))


def data_url(img):
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=86)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def assets():
    """D3 and the fonts, to put inside the page."""
    tgz = fetch(D3, os.path.join(CACHE, "d3.tgz"))
    with tarfile.open(tgz) as t:
        d3 = t.extractfile("package/dist/d3.min.js").read().decode()
    css = ""
    for family, weight, style, file in FONTS:
        path = fetch("https://raw.githubusercontent.com/google/fonts/main/ofl/" + file,
                     os.path.join(CACHE, "fonts", file.split("/")[1]))
        with open(path, "rb") as f:
            font = base64.b64encode(f.read()).decode()
        css += (f"@font-face{{font-family:'{family}';font-weight:{weight};font-style:{style};"
                f"src:url(data:font/ttf;base64,{font}) format('truetype')}}\n")
    return d3, css


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "furths", "furths.html"))
    args = ap.parse_args()
    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")

    hills = summits()

    x0, x1 = (merc(lon, 0)[0] for lon in OVERVIEW["lon"])
    over = frame(OVERVIEW["rect"], ((x0 + x1) / 2, merc(0, OVERVIEW["lat_mid"])[1]), x1 - x0)
    print("overview", file=sys.stderr)
    over["image"] = data_url(relief(over, zfactor=4, strength=0.8))

    insets = []
    for spec in INSETS:
        print(spec["id"], file=sys.stderr)
        pts = [merc(h["lon"], h["lat"]) for h in hills if h["inset"] == spec["id"]]
        xs, ys = zip(*pts)
        cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        coslat = math.cos(math.radians(unmerc(cx, cy)[1]))
        w, h = spec["rect"][2:]
        # Wide enough for the summits with room for their names, and at least min_km across
        width_m = max(spec["min_km"] * 1000 / coslat, (max(xs) - min(xs)) * 1.55, (max(ys) - min(ys)) * 1.3 * w / h)
        fr = frame(spec["rect"], (cx, cy), width_m)
        fr.update(id=spec["id"], title=spec["title"], metres_per_px=width_m * coslat / w,
                  image=data_url(relief(fr, contours=(50, 250))))
        insets.append(fr)

    d3, css = assets()
    # For scripts/furths_names.py, which needs to know what each frame shows
    with open(os.path.join(ROOT, "data", "furths", "frames.json"), "w", encoding="utf-8") as f:
        json.dump({"overview": degree_bounds(over["extent"]), **{fr["id"]: degree_bounds(fr["extent"]) for fr in insets}}, f)
    with open(os.path.join(ROOT, "furths", "names.json"), encoding="utf-8") as f:
        names = json.load(f)
    data = {"size": SIZE, "overview": over, "insets": insets, "hills": hills, "names": names}
    with open(os.path.join(ROOT, "furths", "template.html"), encoding="utf-8") as f:
        page = f.read()
    page = (page.replace("/*FONTS*/", css).replace("/*D3*/", d3.replace("</script", "<\\/script"))
            .replace("/*DATA*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/")))
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"Wrote {args.out} ({os.path.getsize(args.out) / 1e6:.1f} MB, {len(hills)} summits)", file=sys.stderr)


if __name__ == "__main__":
    main()
