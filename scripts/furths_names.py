#!/usr/bin/env python3
"""Place the natural feature names of the Furths map, and write furths/names.json.

The names to show are chosen below, but every name and position comes from a source: Overture
Maps' `base` and `divisions` themes (OpenStreetMap data), and Natural Earth for the ocean. None
is placed by hand. A lake, river or other shape is placed on the part of it inside its frame, at
an angle if it is long and thin; the page then shifts a name a little where it would cover another.
The result is committed, so this only needs running again after a change to the choice of names or
to the frames:

    make furths                        # writes data/furths/frames.json
    python3 scripts/furths_names.py    # writes furths/names.json
    make furths

Needs numpy, pyarrow and shapely.
"""
import json
import math
import os
import urllib.request

import numpy as np
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.fs as fs
import shapely
import shapely.geometry

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RELEASE = "2026-12-16.0"

# Per frame, most important first: (name in OpenStreetMap, kind[, name to show])
FOUND = {
    "brandon": [("Atlantic Ocean", "sea"), ("Lough Avoonane", "water"), ("Loch Croite", "water"),
                ("Abha na Feothanaí", "river")],
    "reeks": [("Lough Callee", "water"), ("Coomlougha Lough", "water"),
              ("Lough Curraghmore", "water"),
              ("Cummeenduff Lough", "water"), ("Devil's Ladder", "land", "Devil’s Ladder"),
              ("Gearhameen River", "river")],
    "galtee": [("Lough Muskry", "water"), ("Lough Curra", "water"), ("Lough Diheen", "water"),
               ("Borheen Lough", "water"), ("Aherlow", "river", "River Aherlow")],
    "wicklow": [("Kelly's Lough", "water", "Kelly’s Lough"), ("Art's Lough", "water", "Art’s Lough"),
                ("Avonbeg", "river", "Avonbeg"), ("Glenealo River", "river", "Glenealo"),
                ("Slaney", "river", "River Slaney")],
    "lakes": [("Derwent Water", "water"), ("Bassenthwaite Lake", "water"), ("Ullswater", "water"),
              ("Thirlmere", "water"), ("Wast Water", "water"), ("Buttermere", "water"),
              ("Crummock Water", "water"), ("Grasmere", "water"), ("Borrowdale", "land"),
              ("Great Langdale", "land"), ("Ennerdale", "land"), ("Langstrath", "land"), ("Striding Edge", "land"), ("Langdale Pikes", "land"),
              ("Crinkle Crags", "land"), ("Honister Pass", "land"), ("Kirkstone Pass", "land")],
    "snowdonia": [("Llyn Llydaw", "water"), ("Carneddau", "range"), ("Llyn Ogwen", "water"), ("Llyn Cwellyn", "water"),
                  ("Llyn Padarn", "water"), ("Llyn Peris", "water"), ("Llyn Idwal", "water"),
                  ("Glaslyn", "water"), ("Llyn Cowlyd", "water"), ("Llyn Eigiau", "water"),
                  ("Llynau Mymbyr", "water"), ("Llyn Dulyn", "water"), ("Marchlyn Mawr", "water"),
                  ("Cwm Eigiau", "land"), ("Afon Llugwy", "river")],
}

# The overview, most important first
FOUND["overview"] = [
    ("Atlantic Ocean", "sea"), ("Irish Sea", "sea"),
    ("Snowdonia", "range", "Eryri (Snowdonia)"), ("Lake District National Park", "range", "Lake District"),
    ("Pennines", "range"), ("Cambrian Mountains", "range"), ("Southern Uplands", "range"),
    ("Isle of Man", "land"), ("Ynys Môn", "land", "Anglesey"),
    ("Bae Ceredigion", "water", "Cardigan Bay"), ("Bristol Channel", "water"), ("Galway Bay", "water"),
    ("Lough Neagh", "water"), ("Lough Corrib - Loch Coirib", "water", "Lough Corrib"),
    ("Shannon", "river", "River Shannon"),
    ("Dublin", "city"), ("Belfast", "city"), ("Cork", "city"), ("Cardiff", "city"), ("Liverpool", "city"),
]
# Which Overture data each name is in, where it is not simply a `land` or `water` feature. The class
# (or, for places, the subtype) picks the right one of several things with the same name.
WHERE = {
    "Snowdonia": ("base/type=land", "mountain_range", "Eryri"),
    "Carneddau": ("base/type=land", "mountain_range"),
    "Pennines": ("base/type=land", "mountain_range"),
    "Cambrian Mountains": ("base/type=land", "mountain_range"),
    "Southern Uplands": ("base/type=land", "mountain_range"),
    "Isle of Man": ("base/type=land", "island"),
    "Ynys Môn": ("base/type=land", "island"),
    "Lake District National Park": ("base/type=land_use", "national_park"),
    "Shannon": ("base/type=water", "river"),
    "Dublin": ("divisions/type=division", "city"),
    "Belfast": ("divisions/type=division", "county"),
    "Cork": ("divisions/type=division", "city"),
    "Cardiff": ("divisions/type=division", "city"),
    "Liverpool": ("divisions/type=division", "city"),
}
NATURAL_EARTH = ("https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/"
                 "ne_10m_geography_marine_polys.geojson")
FROM_NATURAL_EARTH = {"Atlantic Ocean": "North Atlantic Ocean"}


def mercator(coords):
    lon, lat = np.radians(coords[:, 0]), np.radians(coords[:, 1])
    return np.column_stack([lon, np.log(np.tan(np.pi / 4 + lat / 2))])


def angle_of(geom):
    """Degrees clockwise from level along which to write a name on a long thin feature, else 0."""
    pts = mercator(shapely.get_coordinates(shapely.segmentize(geom, 0.001)))
    if len(np.unique(pts, axis=0)) < 3:  # a point, such as a pass
        return 0
    vals, vecs = np.linalg.eigh(np.cov((pts - pts.mean(0)).T))
    if vals[1] < 4 * max(vals[0], 1e-18):  # less than twice as long as wide
        return 0
    dx, dy = vecs[:, 1]
    deg = -math.degrees(math.atan(dy / dx)) if dx else 90
    return 0 if abs(deg) > 75 else round(deg)


def features(bounds):
    """The chosen names' geometries in the box, from Overture and Natural Earth, by name."""
    s3 = fs.S3FileSystem(anonymous=True, region="us-west-2")
    w, s, e, n = bounds
    wanted = {}  # Overture path -> {(name to search for, class or None): our key}
    for name in sorted({row[0] for rows in FOUND.values() for row in rows} - set(FROM_NATURAL_EARTH)):
        if name in WHERE:
            path, cls, *alias = WHERE[name]
            wanted.setdefault(path, {})[(alias[0] if alias else name, cls)] = name
        else:
            for path in ("base/type=land", "base/type=water"):
                wanted.setdefault(path, {})[(name, None)] = name
    out = {}
    for path, keys in wanted.items():
        theme, kind = path.split("/")
        data = ds.dataset(f"overturemaps-us-west-2/release/{RELEASE}/theme={theme}/{kind}/", filesystem=s3)
        labels = ["class", "subtype"] if theme == "divisions" else ["class"]
        table = data.to_table(columns=["names", "geometry", *labels], filter=(
            (pc.field("bbox", "xmax") >= w) & (pc.field("bbox", "xmin") <= e) &
            (pc.field("bbox", "ymax") >= s) & (pc.field("bbox", "ymin") <= n) &
            pc.field("names", "primary").isin(sorted({name for name, _ in keys}))))
        for row in table.to_pylist():
            for (name, cls), key in keys.items():
                if row["names"]["primary"] == name and cls in (None, row["class"] or row.get("subtype")):
                    out.setdefault(key, []).append(shapely.from_wkb(row["geometry"]))
    with urllib.request.urlopen(NATURAL_EARTH, timeout=120) as r:
        marine = json.load(r)["features"]
    for key, name in FROM_NATURAL_EARTH.items():
        out[key] = [shapely.geometry.shape(f["geometry"]) for f in marine if f["properties"].get("name") == name]
    return out


def main():
    with open(os.path.join(ROOT, "data", "furths", "frames.json"), encoding="utf-8") as f:
        frames = json.load(f)  # {id: [west, south, east, north]}
    boxes = [frames[i] for i in FOUND]
    geoms = features((min(b[0] for b in boxes), min(b[1] for b in boxes),
                      max(b[2] for b in boxes), max(b[3] for b in boxes)))
    out = []
    for panel, rows in FOUND.items():
        w, s, e, n = frames[panel]
        # Keep off the edges of an inset; the overview's labels are small enough not to need it
        pad_x, pad_y = (0, 0) if panel == "overview" else (0.06 * (e - w), 0.05 * (n - s))
        inner = shapely.box(w + pad_x, s + pad_y, e - pad_x, n - pad_y)
        for osm, kind, *show in rows:
            parts = [g.intersection(inner) for g in geoms.get(osm, [])]
            parts = [p for p in parts if not p.is_empty]
            if not parts:
                print(f"  not in the {panel} frame: {osm}")
                continue
            # A lake is its biggest polygon (its bays and islands share the name); a river, all its pieces
            areas = [p for p in parts if p.area > 0]
            lines = [p for p in parts if p.length > 0]
            if areas:
                geom = max(areas, key=lambda p: p.area)
            elif lines:
                geom = shapely.line_merge(shapely.union_all(lines))
            else:
                geom = parts[0]  # a point
            if geom.geom_type == "MultiLineString":
                geom = max(geom.geoms, key=lambda g: g.length)
            if kind == "sea":  # the middle of the widest stretch of open water in the frame
                point, angle = shapely.get_point(shapely.maximum_inscribed_circle(geom), 0), 0
            elif geom.geom_type == "LineString":
                point, angle = geom.interpolate(0.5, normalized=True), angle_of(geom)
            else:
                point, angle = geom.representative_point() if geom.area else geom.centroid, angle_of(geom)
            if panel == "overview" and kind != "river":
                angle = 0
            out.append({"panel": panel, "name": show[0] if show else osm, "kind": kind,
                        "lon": round(point.x, 5), "lat": round(point.y, 5), "angle": angle})
    with open(os.path.join(ROOT, "furths", "names.json"), "w", encoding="utf-8") as f:
        f.write("[\n" + ",\n".join(json.dumps(o, ensure_ascii=False) for o in out) + "\n]\n")
    print(f"Wrote {len(out)} names to furths/names.json")


if __name__ == "__main__":
    main()
