#!/usr/bin/env python3
"""Place the natural feature names of the Furths map, and write furths/names.json.

The names to show are chosen below. Lakes, rivers, valleys, ridges and the like are looked up in
Overture Maps' `base` theme (OpenStreetMap data), and each is placed on the part of it that lies
inside its frame, at an angle if it is long and thin. A few names that have no usable geometry
there are placed by hand. The result is committed, so this only needs running again after a change
to the choice of names or to the frames:

    make furths                        # writes data/furths/frames.json
    python3 scripts/furths_names.py    # writes furths/names.json
    make furths

Needs numpy, pyarrow and shapely.
"""
import json
import math
import os

import numpy as np
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.fs as fs
import shapely

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RELEASE = "2026-12-16.0"

# Per frame, most important first: (name in OpenStreetMap, kind[, name to show])
FOUND = {
    "brandon": [("Brandon Bay", "water"), ("Lough Avoonane", "water"), ("Loch Croite", "water"),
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
    "snowdonia": [("Llyn Ogwen", "water"), ("Llyn Cwellyn", "water"),
                  ("Llyn Padarn", "water"), ("Llyn Peris", "water"), ("Llyn Idwal", "water"),
                  ("Glaslyn", "water"), ("Llyn Cowlyd", "water"), ("Llyn Eigiau", "water"),
                  ("Llynau Mymbyr", "water"), ("Llyn Dulyn", "water"), ("Marchlyn Mawr", "water"),
                  ("Cwm Eigiau", "land"), ("Afon Llugwy", "river")],
}

# Placed by hand: (name, kind, lon, lat, angle in degrees clockwise)
BY_HAND = {
    "brandon": [("Atlantic Ocean", "water", -10.300, 52.252, 0)],
    "reeks": [("Hag’s Glen", "land", -9.719, 52.014, -65), ("Black Valley", "land", -9.722, 51.975, 0)],
    "galtee": [("Glen of Aherlow", "land", -8.185, 52.398, 0)],
    "wicklow": [("Glen of Imaal", "land", -6.524, 52.972, 0), ("Glenmalure", "land", -6.413, 52.961, 40)],
    "snowdonia": [("Nant Ffrancon", "land", -4.038, 53.139, 58), ("Llanberis Pass", "land", -4.047, 53.088, 33),
                  ("Glyderau", "range", -4.062, 53.098, 0), ("Nantgwynant", "land", -4.008, 53.062, 50),
                  ("Carneddau", "range", -4.022, 53.178, 0),
                  ("Llyn Llydaw", "water", -4.022, 53.0715, 0)],
    "overview": [
        ("Atlantic Ocean", "sea", -10.0, 54.75, 0), ("Irish Sea", "sea", -5.0, 53.75, 0),
        ("Cardigan Bay", "water", -4.55, 52.45, 0), ("Bristol Channel", "water", -4.35, 51.35, 0),
        ("Galway Bay", "water", -9.45, 53.17, 0), ("Lough Neagh", "water", -6.42, 54.62, 0),
        ("Lough Corrib", "water", -9.30, 53.45, -40), ("River Shannon", "river", -8.05, 53.2, -60),
        ("Mourne Mountains", "range", -6.0, 54.08, 0), ("Wicklow Mountains", "range", -6.15, 52.85, -60),
        ("Connemara", "range", -9.75, 53.53, 0), ("Pennines", "range", -2.3, 54.35, 65),
        ("Cambrian Mountains", "range", -3.75, 52.45, -70), ("Snowdonia", "range", -3.75, 52.95, 0),
        ("Lake District", "range", -3.2, 54.72, 0), ("Southern Uplands", "range", -3.6, 55.35, 0),
        ("Isle of Man", "land", -4.55, 54.35, 0), ("Anglesey", "land", -4.4, 53.28, 0),
    ],
}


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
    """Named land and water features of Overture in the box, by name."""
    s3 = fs.S3FileSystem(anonymous=True, region="us-west-2")
    w, s, e, n = bounds
    names = sorted({row[0] for rows in FOUND.values() for row in rows})
    out = {}
    for theme in ("land", "water"):
        data = ds.dataset(f"overturemaps-us-west-2/release/{RELEASE}/theme=base/type={theme}/", filesystem=s3)
        table = data.to_table(columns=["names", "geometry"], filter=(
            (pc.field("bbox", "xmax") >= w) & (pc.field("bbox", "xmin") <= e) &
            (pc.field("bbox", "ymax") >= s) & (pc.field("bbox", "ymin") <= n) &
            pc.field("names", "primary").isin(names)))
        for row in table.to_pylist():
            out.setdefault(row["names"]["primary"], []).append(shapely.from_wkb(row["geometry"]))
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
        pad_x, pad_y = 0.06 * (e - w), 0.05 * (n - s)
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
            if geom.geom_type == "LineString":
                point, angle = geom.interpolate(0.5, normalized=True), angle_of(geom)
            else:
                point, angle = geom.representative_point() if geom.area else geom.centroid, angle_of(geom)
            out.append({"panel": panel, "name": show[0] if show else osm, "kind": kind,
                        "lon": round(point.x, 5), "lat": round(point.y, 5), "angle": angle})
    for panel, rows in BY_HAND.items():
        out += [{"panel": panel, "name": name, "kind": kind, "lon": lon, "lat": lat, "angle": angle}
                for name, kind, lon, lat, angle in rows]
    with open(os.path.join(ROOT, "furths", "names.json"), "w", encoding="utf-8") as f:
        f.write("[\n" + ",\n".join(json.dumps(o, ensure_ascii=False) for o in out) + "\n]\n")
    print(f"Wrote {len(out)} names to furths/names.json")


if __name__ == "__main__":
    main()
