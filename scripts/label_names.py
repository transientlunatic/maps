#!/usr/bin/env python3
"""Gather the natural features around a set's hills into labels/<set>.json, for its box labels.

Every named loch, river, burn, waterfall and glen of Overture Maps (OpenStreetMap data) in the
ground that any of the set's labels shows is kept; scripts/make_label.py chooses and places them.
The result is committed, so this only needs running again for a new set or newer data:

    python3 scripts/label_names.py mamores

Needs pyarrow and shapely.
"""
import json
import os
import sys

import shapely

from mournes_names import load

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# (Overture data, classes, kind on the label)
WANTED = [
    ("base/type=water", {"bay", "lake", "reservoir", "water"}, "water"),
    ("base/type=water", {"river"}, "river"),
    ("base/type=water", {"stream"}, "stream"),
    ("base/type=water", {"waterfall"}, "fall"),
    ("base/type=land", {"valley"}, "glen"),
]


def gather(bounds):
    out = []
    cache = {}
    for path, classes, kind in WANTED:
        rows = cache.setdefault(path, load(path, bounds))
        found = {}
        for r in rows:
            if r["class"] in classes:
                found.setdefault(r["name"], []).append(r["geom"])
        for name, parts in sorted(found.items()):
            geom = shapely.union_all(parts)
            if geom.length and not geom.area:
                geom = shapely.line_merge(geom) if geom.geom_type == "MultiLineString" else geom
            geom = geom.intersection(shapely.box(*bounds)).simplify(0.0001)
            if not geom.is_empty:
                out.append({"name": name, "kind": kind, "geometry": json.loads(shapely.to_geojson(geom))})
    return out


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else "mamores"
    # make_label.py writes the box that the labels show
    with open(os.path.join(ROOT, "data", "labels", name, "bounds.json"), encoding="utf-8") as f:
        bounds = json.load(f)
    features = gather(bounds)
    with open(os.path.join(ROOT, "labels", f"{name}.json"), "w", encoding="utf-8") as f:
        f.write("[\n" + ",\n".join(json.dumps(o, ensure_ascii=False, separators=(",", ":")) for o in features) + "\n]\n")
    print(f"Wrote {len(features)} features to labels/{name}.json")


if __name__ == "__main__":
    main()
