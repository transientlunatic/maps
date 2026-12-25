#!/usr/bin/env python3
"""Gather the natural features, walls and towns of the Mournes map into mournes/names.json.

Nothing is picked or placed by hand: every named feature of the kinds below that falls in a frame
is taken from Overture Maps (OpenStreetMap data), in order of kind and then size, and the page
writes as many as there is room for. The result is committed, so this only needs running again
if the frames change or for newer data:

    make mournes                        # writes data/mournes/frames.json
    python3 scripts/mournes_names.py    # writes mournes/names.json
    make mournes

Needs numpy, pyarrow and shapely.
"""
import csv
import json
import os
import re

import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.fs as fs
import shapely

from furths_names import RELEASE, angle_of

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The main map, most important first: (Overture data, classes, kind on the map, most to take)
MAIN = [
    ("base/type=water", {"sea", "bay"}, "sea", 4),
    ("base/type=water", {"reservoir"}, "water", 8),
    ("base/type=land", {"saddle"}, "land", 8),
    ("base/type=water", {"river", "stream"}, "river", 14),
    ("base/type=land_use", {"park"}, "range", 3),
    ("base/type=land", {"forest"}, "land", 5),
    ("base/type=water", {"lake", "water", "pond"}, "water", 8),
    ("base/type=land", {"cliff", "bare_rock"}, "land", 14),
    ("divisions/type=division", {"town", "village"}, "city", 10),
]
# Parks that are forests (the rest are town parks and playing fields)
FOREST_PARK = re.compile(r"Forest")
# Climbing sectors mapped as cliffs are not landscape names
CLIMBING = re.compile(r"\b(Area|Bouldering)\b")
LOCATOR = [("Belfast", "city"), ("Dublin", "city"), ("Irish Sea", "sea")]
# Smaller bays than this (square degrees, about half a square kilometre) are coves and landing places
MIN_BAY = 7e-5
WALLS = {"Mourne Wall"}


def load(path, bounds):
    """The named features of one Overture data set in the box."""
    theme, kind = path.split("/")
    data = ds.dataset(f"overturemaps-us-west-2/release/{RELEASE}/theme={theme}/{kind}/",
                      filesystem=fs.S3FileSystem(anonymous=True, region="us-west-2"))
    w, s, e, n = bounds
    cols = [c for c in ("names", "geometry", "class", "subtype") if c in data.schema.names]
    table = data.to_table(columns=cols, filter=(
        (pc.field("bbox", "xmax") >= w) & (pc.field("bbox", "xmin") <= e) &
        (pc.field("bbox", "ymax") >= s) & (pc.field("bbox", "ymin") <= n)))
    return [{"name": r["names"]["primary"], "class": r.get("class") or r.get("subtype"),
             "geom": shapely.from_wkb(r["geometry"])}
            for r in table.to_pylist() if r["names"] and r["names"].get("primary")]


def size(geoms):
    return (sum(g.area for g in geoms), sum(g.length for g in geoms))


def place(geoms):
    """Where to write the name of a feature given by these pieces, and at what angle."""
    areas = [g for g in geoms if g.area > 0]
    lines = [g for g in geoms if g.length > 0]
    if areas:
        geom = max(areas, key=lambda g: g.area)
    elif lines:
        geom = shapely.line_merge(shapely.union_all(lines))
        if geom.geom_type == "MultiLineString":
            geom = max(geom.geoms, key=lambda g: g.length)
    else:
        geom = geoms[0]
    if geom.geom_type == "LineString":
        return geom.interpolate(0.5, normalized=True), angle_of(geom)
    point = geom.representative_point() if geom.area else geom.centroid
    return point, angle_of(geom) if geom.area else 0


def entry(panel, name, kind, geoms):
    point, angle = place(geoms)
    return {"panel": panel, "name": name, "kind": kind, "lon": round(point.x, 5), "lat": round(point.y, 5),
            "angle": angle if panel == "main" else 0}


def main():
    with open(os.path.join(ROOT, "data", "mournes", "frames.json"), encoding="utf-8") as f:
        frames = json.load(f)  # {id: [west, south, east, north]}
    w, s, e, n = frames["main"]
    inner = shapely.box(w + 0.02 * (e - w), s + 0.02 * (n - s), e - 0.02 * (e - w), n - 0.02 * (n - s))
    cache = {}
    with open(os.path.join(ROOT, "sources", "dobih.csv"), encoding="utf-8-sig", newline="") as f:
        summit_names = {re.sub(r"\s*\[.*\]\s*$", "", r["Name"].strip())
                        for r in csv.DictReader(f) if r["Area"] == "Mourne Mountains"}
    names, seen = [], set(summit_names)
    for path, classes, kind, most in MAIN:
        rows = cache.setdefault(path, load(path, frames["main"]))
        found = {}
        for r in rows:
            # A name that only shortens one already taken is the same place (Tollymore Forest, ... Park)
            if r["class"] not in classes or any(r["name"] in other for other in seen) or CLIMBING.search(r["name"]):
                continue
            if r["class"] == "bay" and r["geom"].area < MIN_BAY:
                continue
            if r["class"] == "park" and not FOREST_PARK.search(r["name"]):
                continue
            # The open sea is far bigger than the frame: take what of it shows
            # (towns may sit right at the edge: the page writes their names inwards)
            part = r["geom"].intersection(shapely.box(w, s, e, n) if kind == "city" else inner)
            if not part.is_empty:
                found.setdefault(r["name"], []).append(part)
        for name in sorted(found, key=lambda k: (size(found[k]), k), reverse=True)[:most]:
            if any(name in other for other in seen):
                continue
            names.append(entry("main", name, "forest" if kind == "range" else kind, found[name]))
            seen.add(name)

    # The locator: a few names to say where this is
    w, s, e, n = frames["locator"]
    box = shapely.box(w, s, e, n)
    water = load("base/type=water", frames["locator"])
    places = load("divisions/type=division", frames["locator"])
    for name, kind in LOCATOR:
        if kind == "sea":
            parts = [r["geom"].intersection(box) for r in water if r["name"] == name and r["class"] in ("sea", "ocean")]
        else:
            parts = [r["geom"] for r in places if r["name"] == name and r["class"] in ("city", "county")]
        parts = [p for p in parts if not p.is_empty]
        if parts:
            names.append(entry("locator", name, kind, parts))
        else:
            print(f"  not found for the locator: {name}")

    infra = load("base/type=infrastructure", frames["main"])
    walls = []
    for r in infra:
        if r["name"] in WALLS and r["geom"].length > 0:
            for line in getattr(r["geom"], "geoms", [r["geom"]]):
                line = getattr(line, "exterior", line).simplify(0.00005)
                walls.append([[round(x, 5), round(y, 5)] for x, y in line.coords])
    with open(os.path.join(ROOT, "mournes", "names.json"), "w", encoding="utf-8") as f:
        f.write('{"names": [\n' + ",\n".join(json.dumps(o, ensure_ascii=False) for o in names)
                + '\n],\n"walls": ' + json.dumps(walls, separators=(",", ":")) + "}\n")
    print(f"Wrote {len(names)} names and {len(walls)} wall sections to mournes/names.json")


if __name__ == "__main__":
    main()
