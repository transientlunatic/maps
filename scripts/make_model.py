#!/usr/bin/env python3
"""Make 3D-printable models (binary STL, in millimetres) of the ground around one or more hills.

Usage:
    python3 scripts/make_model.py HILL [HILL ...] [--scale 20000] [--margin-km 1]
        [--exaggeration 1] [--base-mm 4] [--cell-mm 0.4] [--dem auto|copernicus] [--out-dir DIR]

Hills are looked up by name in sources/dobih.csv; where several names match, the highest is
taken. The model is a rectangle of the British National Grid around their summits, with north
towards +y.

One hill makes one solid. Several make a jigsaw, one piece for each hill: the neighbouring
pieces are cut apart through the col between their summits and held by a knob and socket.
Every piece has the same scale and datum, so they stand level with each other.

Elevation is the bare-earth LiDAR of the Scottish Remote Sensing Portal (0.5 or 1 m) where it
has been flown. Gaps are filled from the Copernicus GLO-30 elevation (30 m, a surface model, so
it includes trees), blended in over 150 m; --dem copernicus uses it for everything, for an even
texture where the LiDAR covers only part of a model.

Needs numpy and the GDAL Python bindings.
"""
import argparse
import csv
import math
import os
import re
import sys
import urllib.error
import urllib.request

import numpy as np
from osgeo import gdal, osr

gdal.UseExceptions()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIDAR = "https://srsp-open-data.s3.eu-west-2.amazonaws.com/lidar"
COPERNICUS = ("https://copernicus-dem-30m.s3.amazonaws.com/Copernicus_DSM_COG_10_{ns}_00_{ew}_00_DEM/"
              "Copernicus_DSM_COG_10_{ns}_00_{ew}_00_DEM.tif")
NODATA = -9999.0


def find_hill(name):
    with open(os.path.join(ROOT, "sources", "dobih.csv"), encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.DictReader(f) if not r["Country"].startswith("I")]
    wanted = name.casefold()
    matches = [r for r in rows if r["Name"].casefold() == wanted]
    matches = matches or [r for r in rows if wanted in r["Name"].casefold()]
    if not matches:
        sys.exit(f"No hill in Great Britain matches {name!r} (spellings are those of sources/dobih.csv)")
    matches.sort(key=lambda r: -float(r["Metres"]))
    if len(matches) > 1:
        print("Also matches: " + ", ".join(r["Name"] for r in matches[1:6]), file=sys.stderr)
    return matches[0]


def exists(url):
    try:
        urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=60)
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return False
        raise
    return True


def lidar_urls(bounds):
    """The LiDAR DTM files over a National Grid rectangle, oldest first so that newer ones win."""
    x0, y0, x1, y1 = map(float, bounds)
    letters = "ABCDEFGHJKLMNOPQRSTUVWXYZ"  # the grid's letters, without I

    def square(x, y):
        """The 100 km square's letters and the 10 km digits, e.g. NN25."""
        e, n = int(x // 100000), int(y // 100000)
        first = (19 - n) - (19 - n) % 5 + (e + 10) // 5
        second = (19 - n) * 5 % 25 + e % 5
        return letters[first] + letters[second], int(x % 100000 // 10000), int(y % 100000 // 10000)

    tens, fives = set(), set()
    for x in [*range(int(x0), int(x1), 5000), x1 - 1]:
        for y in [*range(int(y0), int(y1), 5000), y1 - 1]:
            sq, e, n = square(x, y)
            tens.add(f"{sq}{e}{n}")
            fives.add(f"{sq}{e}{n}{'NS'[y % 10000 < 5000]}{'EW'[x % 10000 < 5000]}")
    candidates = [f"{LIDAR}/phase-{p}/dtm/27700/gridded/{t}_1M_DTM_PHASE{p}.tif"
                  for p in (1, 2) for t in sorted(tens)]
    candidates += [f"{LIDAR}/phase-{p}/dtm/27700/gridded/{t}_50CM_DTM_PHASE{p}.tif"
                   for p in (3, 4, 5, 6) for t in sorted(fives)]
    return [url for url in candidates if exists(url)]


def warp(sources, bounds, shape, resample):
    ds = gdal.Warp("", ["/vsicurl/" + u for u in sources], format="MEM", dstSRS="EPSG:27700",
                   outputBounds=bounds, width=shape[1], height=shape[0], resampleAlg=resample,
                   outputType=gdal.GDT_Float32, dstNodata=NODATA, multithread=True)
    return ds.ReadAsArray()


def distance_to(mask):
    """Each pixel's distance, in pixels, to the nearest pixel of the mask."""
    driver = gdal.GetDriverByName("MEM")
    src = driver.Create("", mask.shape[1], mask.shape[0], 1, gdal.GDT_Byte)
    src.GetRasterBand(1).WriteArray(mask.astype(np.uint8))
    out = driver.Create("", mask.shape[1], mask.shape[0], 1, gdal.GDT_Float32)
    gdal.ComputeProximity(src.GetRasterBand(1), out.GetRasterBand(1), ["VALUES=1", "DISTUNITS=PIXEL"])
    return out.ReadAsArray()


def copernicus_urls(bounds):
    osgb, wgs = osr.SpatialReference(), osr.SpatialReference()
    osgb.ImportFromEPSG(27700)
    wgs.ImportFromEPSG(4326)
    for s in (osgb, wgs):
        s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    lon0, lat0, lon1, lat1 = osr.CoordinateTransformation(osgb, wgs).TransformBounds(*bounds, 21)
    urls = []
    for lat in range(math.floor(lat0), math.floor(lat1) + 1):
        for lon in range(math.floor(lon0), math.floor(lon1) + 1):
            url = COPERNICUS.format(ns=f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}",
                                    ew=f"{'E' if lon >= 0 else 'W'}{abs(lon):03d}")
            if exists(url):  # open sea has no file
                urls.append(url)
    return urls


def elevation(bounds, shape, source):
    """Heights (m), north row first, and the fraction of the ground that has LiDAR."""
    urls = lidar_urls(bounds) if source == "auto" else []
    z = warp(urls, bounds, shape, "average") if urls else np.full(shape, NODATA, np.float32)
    gaps = z == NODATA
    if urls:
        print("LiDAR: " + ", ".join(u.rsplit("/", 1)[1] for u in urls), file=sys.stderr)
    if gaps.any():
        cop = copernicus_urls(bounds)
        fill = warp(cop, bounds, shape, "cubic") if cop else np.zeros(shape, np.float32)
        fill[fill == NODATA] = 0
        if gaps.all():
            return fill, 0.0
        ground_cell = (bounds[2] - bounds[0]) / shape[1]
        weight = np.clip(distance_to(gaps) * ground_cell / 150, 0, 1)
        z = np.where(gaps, fill, weight * z + (1 - weight) * fill)
    return z, 1 - gaps.mean()


def cols(z, summits):
    """The cols that join the summits (given as grid indices), as (i, j, (row, column)).

    Cells are flooded from the highest down; where the water-filled regions of two summits
    first meet is the col between them.
    """
    ny, nx = z.shape
    parent = np.full(z.size, -1, np.int64)
    owner = {}

    def root(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    peak = [r * nx + c for r, c in summits]
    groups = {p: {i} for i, p in enumerate(peak)}
    found = []
    for a in np.argsort(-z, axis=None, kind="stable").tolist():
        parent[a] = a
        r, c = divmod(a, nx)
        for rr, cc in ((r - 1, c), (r + 1, c), (r, c - 1), (r, c + 1)):
            if not (0 <= rr < ny and 0 <= cc < nx) or parent[rr * nx + cc] < 0:
                continue
            u, v = root(a), root(rr * nx + cc)
            if u == v:
                continue
            mine, theirs = groups.pop(u, set()), groups.pop(v, set())
            if mine and theirs:
                found.append((min(mine), min(theirs), (r, c)))
            parent[u] = v
            if mine or theirs:
                groups[v] = mine | theirs
        if len(found) == len(summits) - 1:
            break
    return found


def pieces(points, joins, x, y, gap, knob):
    """For each summit, a field over the model (mm) that is positive inside its piece.

    The boundaries are those of a power diagram of the summits, weighted so that the boundary
    between joined summits passes through their col. Its value is the distance to the boundary.
    """
    weight = {0: 0.0}
    seams = []
    pending = list(joins)
    while pending:
        i, j, col = next(e for e in pending if e[0] in weight or e[1] in weight)
        pending.remove((i, j, col))
        d = points[j] - points[i]
        t = float(np.clip((col - points[i]) @ d / (d @ d), 0.2, 0.8))
        step = (1 - 2 * t) * (d @ d)
        if i in weight:
            weight[j] = weight[i] + step
        else:
            weight[i] = weight[j] - step
        n = d / np.linalg.norm(d)
        # the col, moved along the summits' line onto the boundary
        seams.append((i, j, col + (points[i] + t * d - col) @ n * n, n))

    fields = []
    for i, p in enumerate(points):
        f = np.full(x.shape, np.inf)
        for j, q in enumerate(points):
            if i != j:
                d = q - p
                edge = (q @ q - weight[j] - p @ p + weight[i]) / 2
                f = np.minimum(f, (edge - (x * d[0] + y * d[1])) / np.linalg.norm(d))
        fields.append(f)

    for i, j, at, n in seams:  # a knob on piece i, and its socket in piece j
        u = (x - at[0]) * n[0] + (y - at[1]) * n[1]  # across the seam, towards j
        v = (y - at[1]) * n[0] - (x - at[0]) * n[1]  # along it
        head = knob - np.hypot(u - 1.1 * knob, v)
        neck = np.minimum.reduce([0.55 * knob - np.abs(v), 1.1 * knob - u, u + knob])
        shape = np.maximum(head, neck)
        fields[i] = np.maximum(fields[i], shape)
        fields[j] = np.minimum(fields[j], -shape)
    return [f - gap / 2 for f in fields]


def solid(x, y, top, field):
    """Triangles (m, 3, 3) of the closed solid under the heights `top` where `field` is positive.

    Each grid triangle is clipped to the field, the base mirrors the top, and walls join them
    along the cut, so the mesh is closed whatever the outline.
    """
    field = np.where(np.abs(field) < 1e-4, 1e-4, field)
    v = np.stack([x, y, top, field], axis=-1)
    a, b, c, d = v[:-1, :-1], v[:-1, 1:], v[1:, 1:], v[1:, :-1]  # anticlockwise from above
    tris = np.concatenate([np.stack([a, b, c], -2), np.stack([a, c, d], -2)]).reshape(-1, 3, 4)
    inside = tris[..., 3] > 0
    count = inside.sum(1)

    def turn(sel, first):
        """The selected triangles, rotated so that the vertex picked by `first` leads."""
        k = first[sel].argmax(1)[:, None]
        return np.take_along_axis(tris[sel], ((k + np.arange(3)) % 3)[..., None], 1)

    def cross(p, q):
        """Where the field is zero between p (inside) and q (outside)."""
        t = p[:, 3] / (p[:, 3] - q[:, 3])
        return (p + t[:, None] * (q - p))[:, :3]

    one = turn(count == 1, inside)  # p inside
    p, q, r = one[:, 0], one[:, 1], one[:, 2]
    pq, pr = cross(p, q), cross(p, r)
    two = turn(count == 2, ~inside)  # s outside
    s, t, u = two[:, 0], two[:, 1], two[:, 2]
    ts, us = cross(t, s), cross(u, s)

    surface = np.concatenate([
        tris[count == 3][..., :3],
        np.stack([p[:, :3], pq, pr], 1),
        np.stack([t[:, :3], u[:, :3], us], 1),
        np.stack([t[:, :3], us, ts], 1),
    ])
    base = surface[:, ::-1] * (1, 1, 0)

    # Walls stand on the edges of the surface that only one triangle has
    _, ids = np.unique(surface.reshape(-1, 3), axis=0, return_inverse=True)
    ids = ids.reshape(-1, 3)
    ends = np.stack([ids, np.roll(ids, -1, 1)], -1).reshape(-1, 2)
    _, where, uses = np.unique(np.sort(ends, 1), axis=0, return_inverse=True, return_counts=True)
    rim = np.flatnonzero(uses[where.ravel()] == 1)
    start = surface.reshape(-1, 3)[rim]
    end = np.roll(surface, -1, 1).reshape(-1, 3)[rim]
    start0, end0 = start * (1, 1, 0), end * (1, 1, 0)
    walls = np.concatenate([np.stack([start0, end0, end], 1), np.stack([start0, end, start], 1)])
    return np.concatenate([surface, base, walls]).astype(np.float32)


def write_stl(path, tris):
    normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)
    records = np.zeros(len(tris), dtype=[("n", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")])
    records["n"], records["v"] = normals, tris
    with open(path, "wb") as f:
        f.write(b"Terrain model".ljust(80, b" "))
        f.write(np.uint32(len(tris)).tobytes())
        records.tofile(f)


def slugify(name):
    return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("hills", nargs="+", help="names as in sources/dobih.csv, or parts of them")
    ap.add_argument("--scale", type=float, default=20000, help="1 to this (default 20000: 5 cm a km)")
    ap.add_argument("--margin-km", type=float, default=1, help="ground beyond the summits (default 1)")
    ap.add_argument("--exaggeration", type=float, default=1, help="vertical exaggeration (default 1, true shape)")
    ap.add_argument("--base-mm", type=float, default=4, help="thickness under the lowest ground (default 4)")
    ap.add_argument("--cell-mm", type=float, default=0.4,
                    help="spacing of the mesh (default 0.4, a printer nozzle; 0.25 suits resin)")
    ap.add_argument("--gap-mm", type=float, default=0.3, help="clearance between pieces (default 0.3)")
    ap.add_argument("--knob-mm", type=float, default=6, help="radius of the jigsaw knobs (default 6)")
    ap.add_argument("--dem", choices=("auto", "copernicus"), default="auto")
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "data", "models"))
    args = ap.parse_args()
    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")

    hills = [find_hill(h) for h in args.hills]
    names = [re.sub(r"\s*\[.*\]\s*$", "", h["Name"].strip()) for h in hills]
    summits = np.array([(float(h["Xcoord"]), float(h["Ycoord"])) for h in hills])
    ground_cell = args.cell_mm * args.scale / 1000  # m
    margin = args.margin_km * 1000
    origin = summits.min(0) - margin
    nx, ny = (np.ceil((np.ptp(summits, axis=0) + 2 * margin) / ground_cell).astype(int) + 1).tolist()
    if nx * ny > 4e6:
        sys.exit(f"That is a mesh of {nx} by {ny}: are these hills neighbours? (or use a larger --cell-mm)")

    # One sample per mesh vertex, so each is at the centre of a pixel
    x0, y0 = origin - ground_cell / 2
    bounds = (x0, y0, x0 + nx * ground_cell, y0 + ny * ground_cell)
    z, lidar = elevation(bounds, (ny, nx), args.dem)
    z = z[::-1].astype(np.float64)  # south row first
    top = args.base_mm + (z - z.min()) * 1000 / args.scale * args.exaggeration
    x, y = np.meshgrid(np.arange(nx) * args.cell_mm, np.arange(ny) * args.cell_mm)

    if len(hills) == 1:
        fields = [np.ones_like(top)]
    else:
        at = [tuple(((s - origin) / ground_cell).round().astype(int)[::-1]) for s in summits]
        joins = []
        for i, j, (r, c) in cols(z, at):
            print(f"Col between {names[i]} and {names[j]}: {z[r, c]:.0f} m", file=sys.stderr)
            joins.append((i, j, np.array((c, r)) * args.cell_mm))
        fields = pieces((summits - origin) * 1000 / args.scale, joins, x, y, args.gap_mm, args.knob_mm)

    print(f"1:{args.scale:,.0f}, ground {z.min():.0f} to {z.max():.0f} m, {lidar:.0%} from LiDAR "
          f"({ground_cell:.1f} m mesh), whole model {(nx - 1) * args.cell_mm:.0f} x "
          f"{(ny - 1) * args.cell_mm:.0f} x {top.max():.1f} mm", file=sys.stderr)
    os.makedirs(args.out_dir, exist_ok=True)
    for name, field in zip(names, fields):
        tris = solid(x, y, top, field)
        out = os.path.join(args.out_dir, slugify(name) + ".stl")
        write_stl(out, tris)
        size = np.ptp(tris.reshape(-1, 3), axis=0)
        print(f"Wrote {out}: {size[0]:.0f} x {size[1]:.0f} x {size[2]:.1f} mm, "
              f"{len(tris):,} triangles, {os.path.getsize(out) / 1e6:.0f} MB", file=sys.stderr)


if __name__ == "__main__":
    main()
