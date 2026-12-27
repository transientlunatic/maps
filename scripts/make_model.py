#!/usr/bin/env python3
"""Make 3D-printable models (binary STL, in millimetres) of the ground around one or more hills.

Usage:
    python3 scripts/make_model.py HILL [HILL ...] [--scale 40000] [--margin-km 1]
        [--exaggeration 1] [--base-mm 4] [--cell-mm 0.4] [--dem auto|copernicus] [--out-dir DIR]

Hills are looked up by name in sources/dobih.csv; where several names match, the highest is
taken. The model is a rectangle of the British National Grid around their summits, with north
towards +y.

One hill makes one solid. Several make a jigsaw, one piece for each hill: the neighbouring
pieces are cut apart along the valleys and through the col between their summits, with a knob
and socket at the col. Every piece has the same scale and datum, so they stand level with each other.

Elevation is the bare-earth LiDAR of the Scottish Remote Sensing Portal (0.5 or 1 m) where it
has been flown. Gaps are filled from the Copernicus GLO-30 elevation (30 m, a surface model, so
it includes trees), blended in over 150 m; --dem copernicus uses it for everything, for an even
texture where the LiDAR covers only part of a model.

With --set, the hills of one of the SETS below (or those named) are made to the collectors'
standard: one jigsaw piece each, together making a rectangle, all at the same scale with
heights from sea level, and each with its name cut into its underside.

Needs numpy and the GDAL Python bindings (and Pillow for --set).
"""
import argparse
import csv
import heapq
import math
import os
import re
import sys
import textwrap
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
# The collectors' standard, so that the pieces of every set look alike and stand together
STANDARD = {
    "scale": 50000,         # 2 cm to a kilometre
    "exaggeration": 1.5,
    "base_mm": 2,           # under sea level, which every set is measured from
    "margin_km": 1,         # ground around the outermost summits
    "cell_mm": 0.3,
    "gap_mm": 0.3,
    "knob_mm": 3,
    "dem": "copernicus",    # even texture everywhere; the LiDAR is patchy
    "engrave_mm": 0.6,      # depth of the name under each piece
}
NEVIS = ["Ben Nevis", "Carn Mor Dearg", "Aonach Mor", "Aonach Beag"]
SETS = {
    # The Black Cuillin, in order along the ridge from the south. By DoBIH number, as is Bla Bheinn
    "cuillin": ["#1258", "#1250", "#1239", "#1248", "#1240", "#1245", "#1243", "#1259", "#1247", "#1254", "#1246"],
    "bla-bheinn": ["#1255"],  # off the ridge, so a block of its own
    "an-teallach": ["An Teallach - Bidein a' Ghlas Thuill", "An Teallach - Sgurr Fiona"],
    "ben-lomond": ["Ben Lomond"],  # on its own, so a single block
    "ben-nevis": NEVIS,
    # with the Grey Corries to the east; their Stob Ban shares its name with one in the Mamores
    "nevis-range": [*NEVIS, "Sgurr Choinnich Mor", "Stob Coire an Laoigh", "Stob Choire Claurigh", "#314"],
    "mamores": ["Mullach nan Coirean", "Stob Ban", "Sgurr a' Mhaim", "Am Bodach", "Stob Coire a' Chairn",
                "An Gearanach", "Na Gruagaichean", "Binnein Mor", "Binnein Beag", "Sgurr Eilde Mor"],
    "buachaille-etive-mor": ["Buachaille Etive Mor - Stob Dearg", "Buachaille Etive Mor - Stob na Broige"],
}
# Sets framed wider than the standard: km beyond the outermost summits to the west, south, east
# and north, where a hill would otherwise be cut off before it reaches its glen or loch.
FRAMES = {
    "cuillin": (2.5, 2, 2, 1.5),  # out to the floors of the corries
    "bla-bheinn": (2, 2, 2, 2),
    "an-teallach": (2.5, 2.2, 2.2, 2.2),  # the whole massif: its two Munros are under 1 km apart
    "ben-lomond": (3.5, 4.5, 3.5, 1.5),  # down to Loch Lomond, and out past the eastern corries
    "ben-nevis": (4, 2.5, 1, 1),
    "nevis-range": (4, 2.5, 1, 1),
}
# Sets cut as slices of a single crest, the hills being listed in order along it. Their summits are
# too close, and too slight on a 30 m elevation model, to each gather their own slopes.
RIDGES = {"cuillin"}
KNOB_HEIGHT = 2.5  # mm, of the jigsaw knobs hidden in the base
# A cell's neighbours: row and column steps, and how far away they are
AROUND = [(r, c, math.hypot(r, c)) for r in (-1, 0, 1) for c in (-1, 0, 1) if r or c]


def find_hill(name):
    with open(os.path.join(ROOT, "sources", "dobih.csv"), encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.DictReader(f) if not r["Country"].startswith("I")]
    wanted = name.casefold()
    matches = [r for r in rows if "#" + r["Number"] == name]  # by its number, where names are shared
    matches = matches or [r for r in rows if r["Name"].casefold() == wanted]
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
        # The tiles are joined first, so that resampling runs across their edges without a seam
        fill = np.zeros(shape, np.float32)
        if cop:
            mosaic = gdal.BuildVRT("", ["/vsicurl/" + u for u in cop])
            fill = gdal.Warp("", mosaic, format="MEM", dstSRS="EPSG:27700", outputBounds=bounds,
                             width=shape[1], height=shape[0], resampleAlg="cubic",
                             outputType=gdal.GDT_Float32, dstNodata=NODATA).ReadAsArray()
        fill[fill == NODATA] = 0
        if gaps.all():
            return fill, 0.0
        ground_cell = (bounds[2] - bounds[0]) / shape[1]
        weight = np.clip(distance_to(gaps) * ground_cell / 150, 0, 1)
        z = np.where(gaps, fill, weight * z + (1 - weight) * fill)
    return z, 1 - gaps.mean()


def crest(z, a, b):
    """The cells of the line from a to b (row, column) that stays highest."""
    pad = 60
    r0, c0 = max(min(a[0], b[0]) - pad, 0), max(min(a[1], b[1]) - pad, 0)
    part = z[r0:max(a[0], b[0]) + pad, c0:max(a[1], b[1]) + pad]
    ny, nx = part.shape
    # Each step costs more the further it is below the tops, so the cheapest way follows the ridge
    cost = np.exp((part.max() - part) / 40).ravel().tolist()
    start, end = (a[0] - r0) * nx + a[1] - c0, (b[0] - r0) * nx + b[1] - c0
    best, back, queue = {start: 0.0}, {}, [(0.0, start)]
    while queue:
        total, u = heapq.heappop(queue)
        if u == end:
            break
        if total > best[u]:
            continue
        r, c = divmod(u, nx)
        for dr, dc, run in AROUND:
            if 0 <= r + dr < ny and 0 <= c + dc < nx:
                v = (r + dr) * nx + c + dc
                t = total + run * cost[v]
                if t < best.get(v, math.inf):
                    best[v], back[v] = t, u
                    heapq.heappush(queue, (t, v))
    path = [end]
    while path[-1] != start:
        path.append(back[path[-1]])
    return [(u // nx + r0, u % nx + c0) for u in reversed(path)]


def slices(z, summits):
    """territories() for summits along one crest: each gets the ground nearest its length of it.

    The crest between two neighbours is divided at its lowest point, though no nearer to either
    than a third of the way, so that every summit keeps a length of ridge. Only neighbours are
    given a col, and so a knob.
    """
    crests = [np.zeros(z.shape, bool) for _ in summits]
    for i, at in enumerate(summits):
        crests[i][at] = True
    cols = {}
    for i, (a, b) in enumerate(zip(summits, summits[1:])):
        path = crest(z, a, b)
        third = len(path) // 3
        col = min(range(third, len(path) - third), key=lambda k: z[path[k]])
        for k, at in enumerate(path):
            crests[i if k < col else i + 1][at] = True
        cols[i, i + 1] = path[col]
    return np.argmin([distance_to(c) for c in crests], axis=0), cols


def territories(z, summits):
    """Share the grid between the summits (given as (row, column)) along the lie of the land.

    Cells are taken from the highest down and join the region of their higher neighbours, so
    each summit gathers its own slopes and minor tops. Regions of two summits never merge: they
    meet along the valleys and at the cols. Returns each cell's summit and, for every pair of
    neighbouring territories, the highest cell where they meet, which is the col between them.
    """
    ny, nx = z.shape
    parent = np.full(z.size, -1, np.int64)
    owner = [-1] * z.size  # the summit of each region, kept at its root

    def root(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for i, (r, c) in enumerate(summits):
        owner[r * nx + c] = i
    heights = z.ravel().tolist()
    cols = {}
    for a in np.argsort(-z, axis=None, kind="stable").tolist():
        parent[a] = a
        r, c = divmod(a, nx)
        # The neighbours already taken, steepest first, so that a cell goes with the one uphill of it
        higher = []
        for dr, dc, run in AROUND:
            rr, cc = r + dr, c + dc
            if 0 <= rr < ny and 0 <= cc < nx and parent[rr * nx + cc] >= 0:
                higher.append(((heights[rr * nx + cc] - heights[a]) / run, rr * nx + cc))
        for _, b in sorted(higher, reverse=True):
            u, v = root(a), root(b)
            if u == v:
                continue
            if owner[u] >= 0 and owner[v] >= 0 and owner[u] != owner[v]:
                cols.setdefault(tuple(sorted((owner[u], owner[v]))), (r, c))
                continue
            owner[v] = max(owner[u], owner[v])
            parent[u] = v

    # Tops on the edge of the grid that never met a summit's region go to the nearest one
    labels = np.array([owner[root(a)] for a in range(z.size)]).reshape(z.shape)
    if (labels < 0).any():
        away = np.stack([distance_to(labels == i) for i in range(len(summits))])
        labels = np.where(labels < 0, away.argmin(0), labels)
    return labels, cols


def smooth(f, radius=3):
    """Two passes of a box blur, to take the pixel steps out of an outline."""
    for axis in (0, 1, 0, 1):
        pad = [(radius + 1, radius) if a == axis else (0, 0) for a in (0, 1)]
        total = np.cumsum(np.pad(f, pad, mode="edge"), axis=axis)
        n = f.shape[axis]
        f = (np.take(total, range(2 * radius + 1, 2 * radius + 1 + n), axis)
             - np.take(total, range(n), axis)) / (2 * radius + 1)
    return f


def despeckle(field):
    """The field with any crumb that would print loose beside its piece cut away."""
    driver = gdal.GetDriverByName("MEM")
    src = driver.Create("", field.shape[1], field.shape[0], 1, gdal.GDT_Byte)
    src.GetRasterBand(1).WriteArray((field > 0).astype(np.uint8))
    out = driver.Create("", field.shape[1], field.shape[0], 1, gdal.GDT_Byte)
    gdal.SieveFilter(src.GetRasterBand(1), None, out.GetRasterBand(1), 50, 4)
    return np.where((field > 0) & (out.ReadAsArray() == 0), -field, field)


def pieces(labels, cols, names, x, y, cell, gap, knob, top):
    """For each summit: a field over the model (mm) positive inside its piece, a field for the
    knobs that stick out from under it (or None), and the depths of the pockets cut up into it.

    The field is the distance to the edge of the summit's territory. At each col a knob reaches
    from one piece into a pocket under the other, so only the territories show from above. A knob
    is a slab KNOB_HEIGHT thick, overlapping its own piece a little, and goes only where the ground `top` leaves a roof over its pocket.
    """
    fields = []
    for i in range(len(names)):
        inside = labels == i
        f = np.where(inside, distance_to(~inside) - 0.5, 0.5 - distance_to(inside)) * cell
        fields.append(smooth(f.astype(np.float64)))

    taken = np.zeros(labels.shape, bool)  # ground under other knobs and pockets
    low = top < KNOB_HEIGHT + 0.3 + 1  # no room for a pocket and a millimetre over it
    edge = 2 * gap + 1
    inner = (x >= edge) & (x <= x.max() - edge) & (y >= edge) & (y <= y.max() - edge)
    knobs = []
    for (i, j), (r, c) in sorted(cols.items()):
        # where the two territories meet, nearest the col first
        seam = (labels == i) & (np.abs(fields[i]) < cell) & (np.abs(fields[j]) < cell)
        rows, columns = np.nonzero(seam)
        order = np.argsort(np.hypot(x[rows, columns] - x[r, c], y[rows, columns] - y[r, c]))
        dy, dx = np.gradient(fields[i])
        for k in order[::4]:
            at = np.array((x[rows[k], columns[k]], y[rows[k], columns[k]]))
            near = np.hypot(x - at[0], y - at[1]) < knob
            n = -np.array((dx[near].mean(), dy[near].mean()))  # out of i, into j
            if np.linalg.norm(n) < 0.5 * cell:  # a kink in the seam
                continue
            n /= np.linalg.norm(n)
            u = (x - at[0]) * n[0] + (y - at[1]) * n[1]
            v = (y - at[1]) * n[0] - (x - at[0]) * n[1]
            head = knob - np.hypot(u - 1.1 * knob, v)
            neck = np.minimum.reduce([0.55 * knob - np.abs(v), 1.1 * knob - u, u + knob])
            shape = np.maximum(head, neck)
            room = shape > -1.5  # the knob and a little wall around its socket
            # It must lie on these two pieces only, under high enough ground and clear of the frame and
            # other knobs, with the head wholly in piece j and the root of the neck in piece i
            if (room & (~inner | taken | low | ((labels != i) & (labels != j)))).any():
                continue
            if (labels[(head > 0) & (u > 1.1 * knob)] != j).any() or (labels[(neck > 0) & (u < -0.5 * knob)] != i).any():
                continue
            taken |= room
            knobs.append((i, j, shape))
            break
        else:
            print(f"  no room for a knob between pieces {i + 1} and {j + 1}", file=sys.stderr)
    bodies = [f - gap / 2 for f in fields]
    tabs, pockets = [None] * len(names), [np.zeros_like(x) for _ in names]
    for i, j, shape in knobs:
        tab = np.minimum(shape - gap / 2, 0.6 - bodies[i])  # 0.6 mm into its piece, to fuse with it
        tabs[i] = tab if tabs[i] is None else np.maximum(tabs[i], tab)
        pockets[j] = np.where(shape > -0.1, KNOB_HEIGHT + 0.3, pockets[j])  # 0.3 mm over the knob
    return [despeckle(f) for f in bodies], tabs, pockets


def solid(x, y, top, field, bottom=None):
    """Triangles (m, 3, 3) of the closed solid under the heights `top` where `field` is positive.

    Each grid triangle is clipped to the field, the base mirrors the top, and walls join them
    along the cut, so the mesh is closed whatever the outline. The base is flat unless the
    heights `bottom` shape it.
    """
    field = np.where(np.abs(field) < 1e-4, 1e-4, field)
    v = np.stack([x, y, top, field, np.zeros_like(top) if bottom is None else bottom], axis=-1)
    a, b, c, d = v[:-1, :-1], v[:-1, 1:], v[1:, 1:], v[1:, :-1]  # anticlockwise from above
    tris = np.concatenate([np.stack([a, b, c], -2), np.stack([a, c, d], -2)]).reshape(-1, 3, 5)
    inside = tris[..., 3] > 0
    count = inside.sum(1)

    def turn(sel, first):
        """The selected triangles, rotated so that the vertex picked by `first` leads."""
        k = first[sel].argmax(1)[:, None]
        return np.take_along_axis(tris[sel], ((k + np.arange(3)) % 3)[..., None], 1)

    def cross(p, q):
        """Where the field is zero between p (inside) and q (outside)."""
        t = p[:, 3] / (p[:, 3] - q[:, 3])
        return p + t[:, None] * (q - p)

    one = turn(count == 1, inside)  # p inside
    p, q, r = one[:, 0], one[:, 1], one[:, 2]
    pq, pr = cross(p, q), cross(p, r)
    two = turn(count == 2, ~inside)  # s outside
    s, t, u = two[:, 0], two[:, 1], two[:, 2]
    ts, us = cross(t, s), cross(u, s)

    surface = np.concatenate([
        tris[count == 3],
        np.stack([p, pq, pr], 1),
        np.stack([t, u, us], 1),
        np.stack([t, us, ts], 1),
    ])
    under = surface[..., [0, 1, 4]]
    surface = surface[..., :3]
    base = under[:, ::-1]

    # Walls stand on the edges of the surface that only one triangle has
    _, ids = np.unique(surface.reshape(-1, 3), axis=0, return_inverse=True)
    ids = ids.reshape(-1, 3)
    ends = np.stack([ids, np.roll(ids, -1, 1)], -1).reshape(-1, 2)
    _, where, uses = np.unique(np.sort(ends, 1), axis=0, return_inverse=True, return_counts=True)
    rim = np.flatnonzero(uses[where.ravel()] == 1)
    start = surface.reshape(-1, 3)[rim]
    end = np.roll(surface, -1, 1).reshape(-1, 3)[rim]
    start0 = under.reshape(-1, 3)[rim]
    end0 = np.roll(under, -1, 1).reshape(-1, 3)[rim]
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


def engraving(lines, field, cell):
    """How deep (0 to 1) to cut under each vertex to write the lines in the middle of a piece.

    The text is mirrored, to be read from below with north at the top. A piece too narrow for that
    has it written wherever its whole length fits, at whatever slant that takes.
    """
    from PIL import Image, ImageFont

    fine = 4  # drawing pixels to a mesh cell
    # The point furthest from any edge, the frame's included
    ny, nx = field.shape
    frame = np.minimum.outer(np.minimum(np.arange(ny), np.arange(ny)[::-1]),
                             np.minimum(np.arange(nx), np.arange(nx)[::-1])) * cell
    field = np.minimum(field, frame)
    r, c = np.unravel_index(field.argmax(), field.shape)
    room = 1.7 * field[r, c] / cell * fine

    def font(size):
        try:
            return ImageFont.truetype("Lato-Bold.ttf", size)
        except OSError:
            return ImageFont.load_default(size)

    size = round(5 / cell * fine)  # 5 mm letters, or smaller to fit
    widest = max(font(size).getlength(t) for t in lines)
    size = int(size * min(1, room / widest))
    if size * cell / fine < 3.5:  # smaller is too fine for a 0.4 mm nozzle
        words = [*" ".join(lines[:-1]).split(), lines[-1]]  # a word to a line, the height still last
        flat = Image.fromarray(field.astype(np.float32))
        for turn in (0, 90, -15, 15, -30, 30, -45, 45, -60, 60, -75, 75):  # degrees
            turned = np.asarray(flat.rotate(turn, Image.Resampling.BILINEAR, expand=True, fillcolor=-1))
            for wrapped in (lines, words):
                depth = squeeze(wrapped, turned, cell, font, fine)
                if depth is None:
                    continue
                back = np.asarray(Image.fromarray(depth.astype(np.float32)).rotate(-turn, Image.Resampling.BILINEAR,
                                                                                   expand=True))
                i, j = (back.shape[0] - ny) // 2, (back.shape[1] - nx) // 2  # back to the frame
                return np.where(field > 0.5, back[i:i + ny, j:j + nx], 0)
        print(f"  no room to write {lines[0]} legibly", file=sys.stderr)
        return np.zeros(field.shape)
    return stamp(drawn(lines, font(size), field.shape, fine), field, (r, c), fine)


def drawn(lines, font, shape, fine):
    """The lines as an image cropped to the ink, mirrored for the underside."""
    from PIL import Image, ImageDraw

    img = Image.new("L", (shape[1] * fine, shape[0] * fine), 0)
    ImageDraw.Draw(img).multiline_text((img.width / 2, img.height / 2), "\n".join(lines), fill=255,
                                       font=font, anchor="mm", align="center")
    return img.crop(img.getbbox()).transpose(Image.Transpose.FLIP_LEFT_RIGHT)


def squeeze(lines, field, cell, font, fine):
    """engraving() for a narrow piece: the largest legible letters whose whole box lies on it."""
    free = np.pad((field > 0.8).cumsum(0).cumsum(1), ((1, 0), (1, 0)))  # of cells 0.8 mm inside
    for mm in (5, 4.5, 4, 3.5):
        text = drawn(lines, font(round(mm / cell * fine)), field.shape, fine)
        h, w = text.height // fine + 1, text.width // fine + 1
        if h >= field.shape[0] or w >= field.shape[1]:
            continue
        boxes = free[h:, w:] - free[:-h, w:] - free[h:, :-w] + free[:-h, :-w] == h * w
        if not boxes.any():
            continue
        rows, columns = np.nonzero(boxes)
        rows, columns = rows + h // 2, columns + w // 2
        best = field[rows, columns].argmax()
        return stamp(text, field, (rows[best], columns[best]), fine)


def stamp(text, field, centre, fine):
    """The depths for the drawn text centred on the cell `centre`."""
    from PIL import Image

    r, c = centre
    img = Image.new("L", (field.shape[1] * fine, field.shape[0] * fine), 0)  # south row first from here
    img.paste(text.transpose(Image.Transpose.FLIP_TOP_BOTTOM),
              (int(c * fine - text.width / 2), int(r * fine - text.height / 2)))
    small = img.resize((field.shape[1], field.shape[0]), Image.Resampling.BOX)
    return np.where(field > 1, np.asarray(small, np.float64) / 255, 0)


def model_grid(hills, args):
    """The ground of a model and each hill's piece of it.

    `args` carries the model's scale, mesh, margins and set, as main() gathers them. Returns the
    heights (south row first), the mesh in mm, the National Grid position of its south west
    corner, and for each hill the field that is positive inside its piece.
    """
    names = [re.sub(r"\s*\[.*\]\s*$", "", h["Name"].strip()) for h in hills]
    summits = np.array([(float(h["Xcoord"]), float(h["Ycoord"])) for h in hills])
    ground_cell = args.cell_mm * args.scale / 1000  # m
    frame = FRAMES.get(args.set, (args.margin_km,) * 4)
    west_south, east_north = np.array(frame[:2]) * 1000, np.array(frame[2:]) * 1000
    origin = summits.min(0) - west_south
    nx, ny = (np.ceil((summits.max(0) + east_north - origin) / ground_cell).astype(int) + 1).tolist()
    if nx * ny > 4e6:
        sys.exit(f"That is a mesh of {nx} by {ny}: are these hills neighbours? (or use a larger --cell-mm)")

    # One sample per mesh vertex, so each is at the centre of a pixel
    x0, y0 = origin - ground_cell / 2
    bounds = (x0, y0, x0 + nx * ground_cell, y0 + ny * ground_cell)
    z, lidar = elevation(bounds, (ny, nx), args.dem)
    z = z[::-1].astype(np.float64)  # south row first
    x, y = np.meshgrid(np.arange(nx) * args.cell_mm, np.arange(ny) * args.cell_mm)
    datum = 0 if args.set is not None else z.min()
    top = args.base_mm + np.maximum(z - datum, 0) * 1000 / args.scale * args.exaggeration

    if len(hills) == 1:
        fields = [np.minimum.reduce([x, y, x.max() - x, y.max() - y])]  # the whole frame
        tabs, pockets = [None], [np.zeros_like(top)]
    else:
        at = [tuple(((s - origin) / ground_cell).round().astype(int)[::-1]) for s in summits]
        labels, cols = (slices if args.set in RIDGES else territories)(z, at)
        for (i, j), (r, c) in sorted(cols.items()):
            print(f"Col between {names[i]} and {names[j]}: {z[r, c]:.0f} m", file=sys.stderr)
        fields, tabs, pockets = pieces(labels, cols, names, x, y, args.cell_mm, args.gap_mm, args.knob_mm, top)
    return {"names": names, "z": z, "x": x, "y": y, "top": top, "origin": origin, "ground_cell": ground_cell,
            "lidar": lidar, "fields": fields, "tabs": tabs, "pockets": pockets}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("hills", nargs="*", help="names as in sources/dobih.csv, or parts of them")
    ap.add_argument("--scale", type=float, help="1 to this (default 40000, or 50000 for a set)")
    ap.add_argument("--margin-km", type=float, default=1, help="ground beyond the summits (default 1)")
    ap.add_argument("--exaggeration", type=float, default=1, help="vertical exaggeration (default 1, true shape)")
    ap.add_argument("--base-mm", type=float, default=4, help="thickness under the lowest ground (default 4)")
    ap.add_argument("--cell-mm", type=float, default=0.4,
                    help="spacing of the mesh (default 0.4, a printer nozzle; 0.25 suits resin)")
    ap.add_argument("--gap-mm", type=float, default=0.3, help="clearance between pieces (default 0.3)")
    ap.add_argument("--knob-mm", type=float, default=4, help="radius of the jigsaw knobs (default 4)")
    ap.add_argument("--dem", choices=("auto", "copernicus"), default="auto")
    ap.add_argument("--set", nargs="?", const="", metavar="NAME", choices=["", *SETS],
                    help=f"make a set to the standard ({', '.join(SETS)}, or the hills named)")
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "data", "models"))
    args = ap.parse_args()
    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")

    scale = args.scale
    if args.set is not None:
        vars(args).update({k: v for k, v in STANDARD.items() if k != "engrave_mm"})
        args.hills = SETS.get(args.set, args.hills)
        if args.set:
            args.out_dir = os.path.join(args.out_dir, args.set)
    args.scale = scale or (STANDARD["scale"] if args.set is not None else 40000)  # one given wins
    if not args.hills:
        ap.error("name some hills, or a set")
    hills = [find_hill(h) for h in args.hills]
    grid = model_grid(hills, args)
    names, z, x, y, top = grid["names"], grid["z"], grid["x"], grid["y"], grid["top"]
    ground_cell, lidar, fields = grid["ground_cell"], grid["lidar"], grid["fields"]
    tabs, pockets = grid["tabs"], grid["pockets"]
    nx, ny = z.shape[::-1]

    print(f"1:{args.scale:,.0f}, ground {z.min():.0f} to {z.max():.0f} m, {lidar:.0%} from LiDAR "
          f"({ground_cell:.1f} m mesh), whole model {(nx - 1) * args.cell_mm:.0f} x "
          f"{(ny - 1) * args.cell_mm:.0f} x {top.max():.1f} mm", file=sys.stderr)
    os.makedirs(args.out_dir, exist_ok=True)
    for name, field, tab, pocket in zip(names, fields, tabs, pockets):
        base = pocket
        if args.set is not None:
            metres = next(float(h["Metres"]) for h, n in zip(hills, names) if n == name)
            short = name.split(" - ")[-1]
            lines = textwrap.wrap(short, max(12, (len(short) + 1) // 2 + 2), break_long_words=False)
            clear = np.where(pocket > 0, -1, field)  # keep the name off the pockets
            text = engraving([*lines, f"{metres:.0f} m"], clear, args.cell_mm)
            base = np.maximum(pocket, text * STANDARD["engrave_mm"])
        tris = solid(x, y, top, field, base)
        if tab is not None:  # a second closed shell, which the slicer merges with the first
            tris = np.concatenate([tris, solid(x, y, np.full_like(top, KNOB_HEIGHT), tab)])
        out = os.path.join(args.out_dir, slugify(name) + ".stl")
        write_stl(out, tris)
        size = np.ptp(tris.reshape(-1, 3), axis=0)
        print(f"Wrote {out}: {size[0]:.0f} x {size[1]:.0f} x {size[2]:.1f} mm, "
              f"{len(tris):,} triangles, {os.path.getsize(out) / 1e6:.0f} MB", file=sys.stderr)


if __name__ == "__main__":
    main()
