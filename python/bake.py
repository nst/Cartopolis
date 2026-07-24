#!/usr/bin/env python3
"""Bake a client-side Cartopolis site: streaming, region-scale.

Walks the 0.25-degree crop-cell grid over ``--bbox``, loading one cell at a
time (bounded RAM, works up to whole-country extracts), and emits the
binary vector pyramid the JS renderer consumes:

- every coordinate quantized to Q=0.25 m; the quantized data is canonical
  (k*0.25 is exact float64 in both Python and JS)
- roads chain-merged, split into major (M/P/S, 16384 m cells, always
  fetched) and minor (local/service, 4096 m cells, street zooms)
- per-zoom tiers (polygons, lines, label rows) in cells of 512*mpp meters
- labels_common.json: FreeType-rendered glyph atlases, shields, probed
  marker stamps
- the js/ page + config.js, ready for any static host

    python3 python/bake.py --pbf switzerland-latest.osm.pbf \\
        --bbox 6.0,46.15,7.0,46.85 --center 46.520,6.632 --outdir cartopolis
"""
import argparse
import base64
import gzip
import hashlib
from concurrent.futures import ProcessPoolExecutor
import json
import math
import os
import shutil
import struct
import sys

import numpy as np
import shapely
from PIL import Image, ImageDraw

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cartopolis
import packs

S = cartopolis.STYLE
Q = 0.25
CELL_MAJOR, CELL_MINOR = 16384, 4096
CLS = ["service", "local", "secondary", "primary", "motorway"]
MAJOR = {"secondary", "primary", "motorway"}
POI_KINDS = ["place_of_worship", "school", "hospital", "townhall", "museum"]
ZOOMS = [2, 3, 4, 5, 6, 7, 8, 9, 10, 11]
SEC = {"urban": 0, "green": 1, "airports": 2, "water": 3, "buildings": 4,
       "rivers": 5, "ferries": 6, "borders": 7, "paths": 8, "rail": 9,
       "tunnels": 10, "places": 11, "wnames": 12, "gnames": 13,
       "stations": 14, "peaks": 15, "pois": 16, "refs": 17}
LABEL_KEYS = {"places", "wnames", "gnames", "stations", "peaks", "pois"}
BIG_SPAN = 4        # features spanning more cells go to the feature store


def enc_row(sec, row, ox, oy):
    tag = row[0]
    if tag == "poly":
        _, i, k10, rings = row
        sec.vu(i); sec.u8(k10); sec.vu(len(rings))
        for ring in rings:
            sec.pts(ring, ox, oy)
    elif tag == "river":
        _, i, big, nsid, c, ob = row
        sec.vu(i); sec.u8(big); sec.vu(nsid + 1)
        sec.pts(c, ox, oy)
        for v in ob:
            sec.vz(round(v / Q))
    elif tag == "line":
        _, i, k10, c = row
        sec.vu(i); sec.u8(k10); sec.pts(c, ox, oy)
    elif tag == "border":
        _, i, lvl, c = row
        sec.vu(i); sec.u8(min(lvl, 255)); sec.pts(c, ox, oy)
    elif tag == "tunnel":
        _, i, tcls, c = row
        sec.vu(i); sec.u8(CLS.index(tcls)); sec.pts(c, ox, oy)
    elif tag == "place":
        _, i, rank, x, y, nsid = row
        sec.vu(i); sec.u8(rank)
        sec.vz(round(x / Q) - ox); sec.vz(round(y / Q) - oy)
        sec.vu(nsid)
    elif tag == "aname":
        _, i, nsid, area, pts = row
        sec.vu(i); sec.vu(nsid); sec.f64(area)
        sec.pts(pts, ox, oy)
    elif tag == "pt":
        _, i, nsid, x, y = row
        sec.vu(i); sec.vu(nsid)
        sec.vz(round(x / Q) - ox); sec.vz(round(y / Q) - oy)
    elif tag == "poi":
        _, i, kind, nsid, x, y = row
        sec.vu(i); sec.u8(POI_KINDS.index(kind)); sec.vu(nsid)
        sec.vz(round(x / Q) - ox); sec.vz(round(y / Q) - oy)
    elif tag == "ref":
        sec.vu(row[1])


class W:
    def __init__(self):
        self.b = bytearray()

    def u8(self, n):
        self.b.append(n & 255)

    def vu(self, n):
        assert n >= 0
        while True:
            if n < 0x80:
                self.b.append(n)
                return
            self.b.append((n & 0x7F) | 0x80)
            n >>= 7

    def vz(self, n):
        self.vu((n << 1) if n >= 0 else ((-n) << 1) - 1)

    def f64(self, v):
        self.b += struct.pack("<d", v)

    def pts(self, coords, ox, oy):
        px, py = ox, oy
        self.vu(len(coords))
        for x, y in coords:
            kx, ky = round(x / Q), round(y / Q)
            self.vz(kx - px)
            self.vz(ky - py)
            px, py = kx, ky


def favicon_ico(out):
    """16x16 favicon — a tiny map: water, land, one red road. Period-correct:
    favicon.ico shipped with IE5 in March 1999."""
    img = Image.new("RGB", (16, 16), "#99CCFF")
    d = ImageDraw.Draw(img)
    d.polygon([(0, 15), (0, 7), (6, 4), (15, 9), (15, 15)], fill="#FFFFCC")
    d.line([(0, 13), (15, 8)], fill="#CC3333", width=2)
    d.line([(9, 15), (12, 4)], fill="#3366CC", width=1)
    d.rectangle([0, 0, 15, 15], outline="#000000")
    img.save(out, format="ICO", sizes=[(16, 16)])


def qgeom(g):
    return shapely.transform(g, lambda a: np.rint(a / Q) * Q)


def qpt(p):
    return shapely.Point(round(p.x / Q) * Q, round(p.y / Q) * Q)


def first_lonlat(geom):
    c = shapely.get_coordinates(geom)
    return cartopolis.unmerc(c[0][0], c[0][1])


# --- streaming accumulation --------------------------------------------------

ACC_KEYS = ("roads", "tunnels", "rivers", "borders", "water", "green",
            "urban", "airports", "buildings", "ferries", "rail", "paths",
            "places", "stations", "peaks", "pois", "water_names",
            "green_names")


def _load_cell(job):
    """Worker: parse one crop cell, keep only features it owns (first
    coordinate inside the cell), quantized. Runs in a process pool."""
    pbf, lo, la, g, bake_bbox = job
    lc = cartopolis.load_pyrosm(pbf, (lo, la, lo + g, la + g),
                                want_buildings=True, want_paths=True)

    def own(geom):
        flon, flat_ = first_lonlat(geom)
        return lo <= flon < lo + g and la <= flat_ < la + g

    # the classic footgun: a big lake owned by a cell outside the grid
    # (its outer ring starts there) silently vanishes — surface it
    lost = set()
    for gm in lc["water"]:
        if gm.area < 5e6:               # only lake-sized bodies matter
            continue
        flon, flat_ = first_lonlat(gm)
        if not (bake_bbox[0] <= flon < bake_bbox[2]
                and bake_bbox[1] <= flat_ < bake_bbox[3]):
            lost.add((round(flon, 3), round(flat_, 3)))

    frag = {k: [] for k in ACC_KEYS}
    frag["_lost_water"] = lost
    frag["roads"] = [(c, nm, r, qgeom(gm))
                     for c, nm, r, gm in lc["roads"] if own(gm)]
    frag["tunnels"] = [(c, qgeom(gm))
                       for c, gm in lc.get("tunnels", []) if own(gm)]
    frag["rivers"] = [(b, nm, qgeom(gm))
                      for b, nm, gm in lc.get("rivers", []) if own(gm)]
    frag["borders"] = [(l, qgeom(gm))
                       for l, gm in lc.get("borders", []) if own(gm)]
    for key in ("water", "green", "urban", "airports", "buildings",
                "ferries", "rail", "paths"):
        frag[key] = [qgeom(gm) for gm in lc.get(key, []) if own(gm)]
    frag["places"] = [(r, nm, qpt(p))
                      for r, nm, p in lc["places"] if own(p)]
    frag["stations"] = [(nm, qpt(p))
                        for nm, p in lc.get("stations", []) if own(p)]
    frag["peaks"] = [(nm, e, qpt(p))
                     for nm, e, p in lc.get("peaks", []) if own(p)]
    frag["pois"] = [(k, nm, qpt(p))
                    for k, nm, p in lc.get("pois", []) if own(p)]
    frag["water_names"] = [(nm, [qpt(p) for p in pts], a)
                           for nm, pts, a in lc.get("water_names", [])
                           if own(pts[0])]
    frag["green_names"] = [(nm, [qpt(p) for p in pts], a)
                           for nm, pts, a in lc.get("green_names", [])
                           if own(pts[0])]
    return frag


def precrop(pbf, cells, g):
    """Crop every missing cell in ONE osmium pass over the extract (the
    per-cell path would rescan the whole file once per cell)."""
    if os.path.getsize(pbf) < 50 * 2 ** 20 or shutil.which("osmium") is None:
        return
    import subprocess

    src = os.path.abspath(pbf)
    cachedir = os.path.join(os.path.dirname(src), "cache", "pbf")
    missing = []
    for la, lo in cells:
        b = (lo, la, lo + g, la + g)
        key = hashlib.md5(
            f"{src}:{os.path.getmtime(src)}:{b}:smart".encode()).hexdigest()[:16]
        if not os.path.exists(os.path.join(cachedir, key + ".osm.pbf")):
            missing.append({"output": key + ".osm.pbf", "bbox": list(b)})
    if len(missing) < 3:
        return
    os.makedirs(cachedir, exist_ok=True)
    cfgp = os.path.join(cachedir, "_extracts.json")
    with open(cfgp, "w") as f:
        json.dump({"directory": cachedir, "extracts": missing}, f)
    print(f"pre-cropping {len(missing)} cells in one osmium pass...",
          flush=True)
    subprocess.run(["osmium", "extract", "--overwrite", "--strategy",
                    "smart", "-c", cfgp, src],
                   check=True, capture_output=True)
    os.remove(cfgp)


def accumulate(pbf, bbox):
    """Load cell by cell; each feature is owned by the cell holding its
    first coordinate, so nothing is emitted twice."""
    g = cartopolis.CROP_GRID
    lo0 = math.floor(bbox[0] / g) * g
    la0 = math.floor(bbox[1] / g) * g
    cells = []
    la = la0
    while la < bbox[3]:
        lo = lo0
        while lo < bbox[2]:
            cells.append((la, lo))
            lo += g
        la += g
    # the data region: everything the processed cells can own — chunk
    # membership must cover it, or panes overhanging the user bbox would
    # miss features the renderer still draws
    cells_bbox = (lo0, la0,
                  max(lo for _, lo in cells) + g,
                  max(la for la, _ in cells) + g)
    acc = {k: [] for k in ACC_KEYS}
    lost_water = set()
    precrop(pbf, cells, g)
    jobs = [(pbf, lo, la, g, cells_bbox) for la, lo in cells]
    workers = min(8, os.cpu_count() or 1)   # ~1.5 GB peak per worker
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for n, frag in enumerate(ex.map(_load_cell, jobs), 1):
            print(f"[{n}/{len(cells)}] cell done", flush=True)
            lost_water |= frag["_lost_water"]
            for k in ACC_KEYS:
                acc[k] += frag[k]
    for lon, lat in sorted(lost_water):
        print(f"WARNING: a large water body will NOT be baked — its "
              f"outline starts at ({lon}, {lat}), outside the cell grid. "
              "Widen --bbox to include that point.", flush=True)
    return acc, cells_bbox


# --- main bake ---------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pbf", required=True)
    ap.add_argument("--bbox", required=True,
                    help="minlon,minlat,maxlon,maxlat baked region")
    ap.add_argument("--center", required=True, help="lat,lon start view")
    ap.add_argument("--outdir", default="cartopolis")
    ap.add_argument("--name", default="",
                    help="human name of the baked region (e.g. Switzerland); "
                         "shown when a search misses so users learn the "
                         "coverage area")
    ap.add_argument("--suffix", default="",
                    help="variant suffix for every baked artifact (e.g. "
                         "_mini -> packs_mini/, config_mini.js, ...); "
                         "deploy a variant by renaming the suffix away "
                         "on the server")
    args = ap.parse_args()

    bbox = tuple(float(v) for v in args.bbox.split(","))
    lat, lon = (float(v) for v in args.center.split(","))
    cx, cy = cartopolis.merc(lon, lat)
    rminx, rminy = cartopolis.merc(bbox[0], bbox[1])
    rmaxx, rmaxy = cartopolis.merc(bbox[2], bbox[3])

    lq, cells_bbox = accumulate(args.pbf, bbox)
    dminx, dminy = cartopolis.merc(cells_bbox[0], cells_bbox[1])
    dmaxx, dmaxy = cartopolis.merc(cells_bbox[2], cells_bbox[3])
    region = (dminx, dminy, dmaxx, dmaxy)   # data region: chunk membership
    print(f"accumulated: {len(lq['roads'])} road rows, "
          f"{len(lq['buildings'])} buildings, {len(lq['water'])} water")

    # strings, glyph atlases, shields, markers
    fonts = {"f11": cartopolis.load_font(11),
             "f12b": cartopolis.load_font(12, bold=True),
             "f13b": cartopolis.load_font(13, bold=True),
             "i11": cartopolis.load_font(11, italic=True),
             "f9b": cartopolis.load_font(9, bold=True)}
    pfontkey = {0: "f13b", 1: "f12b", 2: "f11", 3: "f11"}
    strings = {}

    def sid_of(text):
        if text not in strings:
            strings[text] = len(strings)
        return strings[text]

    scratch = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    scratch.fontmode = "1"

    def ink_of(fontkey, text):
        font = fonts[fontkey]
        l, t, r, b = scratch.textbbox((0, 0), text, font=font)
        M = 24
        img = Image.new("L", (max(1, r - l) + 2 * M, max(1, b - t) + 2 * M), 0)
        d = ImageDraw.Draw(img)
        d.fontmode = "1"
        d.text((M, M), text, font=font, fill=255)
        px = img.load()
        pts = {(x - M, y - M) for y in range(img.height)
               for x in range(img.width) if px[x, y]}
        return pts, (l, t, r, b)

    def pack(pts):
        """A glyph's ink as a bit-packed base64 mask."""
        if not pts:
            return {"x": 0, "y": 0, "w": 0, "h": 0, "d": ""}
        x0 = min(p[0] for p in pts); y0 = min(p[1] for p in pts)
        x1 = max(p[0] for p in pts); y1 = max(p[1] for p in pts)
        w, h = x1 - x0 + 1, y1 - y0 + 1
        bits = bytearray((w * h + 7) // 8)
        for X, Y in pts:
            k = (Y - y0) * w + (X - x0)
            bits[k // 8] |= 1 << (k % 8)
        return {"x": x0, "y": y0, "w": w, "h": h,
                "d": base64.b64encode(bytes(bits)).decode()}

    # text registry: per font, sid -> text the client will typeset from
    # the glyph atlas (the JS composition is the reference rendering)
    reg = {k: {} for k in fonts}
    tbbox_cache = {}

    def register(fontkey, sid, text):
        reg[fontkey].setdefault(sid, text)

    def text_bbox(fontkey, text):
        if (fontkey, text) not in tbbox_cache:
            tbbox_cache[(fontkey, text)] = scratch.textbbox(
                (0, 0), text, font=fonts[fontkey])
        return tbbox_cache[(fontkey, text)]

    shields = {}
    for cls, name, ref, g in lq["roads"]:
        if isinstance(ref, str) and ref and cls in ("motorway", "primary"):
            rsid = sid_of(ref)
            if rsid not in shields:
                spr = cartopolis.make_shield(ref)
                shields[rsid] = None if spr is None else {
                    "w": spr.width, "h": spr.height,
                    "d": base64.b64encode(spr.tobytes()).decode()}
    shields = {k: v for k, v in shields.items() if v is not None}

    def probe(draw_fn, colors):
        img = Image.new("RGB", (32, 32), "#010203")
        d = ImageDraw.Draw(img)
        draw_fn(d, 16, 16)
        px = img.load()
        out = {name: [] for name in colors}
        inv = {tuple(int(c[i:i + 2], 16) for i in (1, 3, 5)): name
               for name, c in colors.items()}
        for y in range(32):
            for x in range(32):
                if px[x, y] != (1, 2, 3):
                    out[inv[px[x, y]]].append([x - 16, y - 16])
        return out

    markers = {
        "bullseye": probe(lambda d, x, y: (
            d.ellipse((x - 3, y - 3, x + 3, y + 3), fill=S["halo"],
                      outline=S["label"]),
            d.rectangle((x - 1, y - 1, x + 1, y + 1), fill=S["label"])),
            {"halo": S["halo"], "label": S["label"]}),
        "village": probe(lambda d, x, y:
            d.rectangle((x - 2, y - 2, x + 1, y + 1), fill=S["label"]),
            {"label": S["label"]}),
        "station": probe(lambda d, x, y:
            d.rectangle((x - 2, y - 2, x + 2, y + 2), fill=S["rail"],
                        outline=S["label"]),
            {"rail": S["rail"], "label": S["label"]}),
        "peak": probe(lambda d, x, y:
            d.polygon([(x, y - 3), (x - 3, y + 2), (x + 3, y + 2)],
                      fill=S["label"]),
            {"label": S["label"]}),
        "church": probe(lambda d, x, y: (
            d.rectangle((x - 4, y - 4, x + 4, y + 4), fill=S["halo"]),
            d.line((x, y - 4, x, y + 4), fill=S["label"]),
            d.line((x - 3, y - 1, x + 3, y - 1), fill=S["label"])),
            {"halo": S["halo"], "label": S["label"]}),
        "poibox": probe(lambda d, x, y:
            d.rectangle((x - 4, y - 4, x + 4, y + 4), fill=S["halo"],
                        outline=S["label"]),
            {"halo": S["halo"], "label": S["label"]}),
        "star": probe(lambda d, x, y: cartopolis.draw_star(d, x, y),
                      {"marker": S["marker"],
                       "marker_outline": S["marker_outline"]}),
    }
    for letter in list(cartopolis.POI_LETTER.values()) + ["-"]:
        register("f9b", sid_of(letter), letter)
    for v in (0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500):
        for unit in ("mi", "km"):
            register("f11", sid_of(f"{v:g} {unit}"), f"{v:g} {unit}")
    for note in cartopolis.NOTES:
        register("f11", sid_of(note), note)

    outdir = args.outdir
    chunkdir = os.path.join(outdir, "chunks" + args.suffix)
    os.makedirs(chunkdir, exist_ok=True)
    for f in os.listdir(chunkdir):
        os.remove(os.path.join(chunkdir, f))

    # road chains -> major/minor
    chains, cur = [], None
    for rid, (cls, name, ref, g) in enumerate(lq["roads"]):
        c = shapely.get_coordinates(g)
        if len(c) != 2:
            cur = None
            continue
        nsid = rsid = -1
        if isinstance(name, str) and name:
            nsid = sid_of(name)
            register("f11", nsid, cartopolis.abbrev(name))
        if isinstance(ref, str) and ref:
            rsid = sid_of(ref)
        p0, p1 = tuple(c[0]), tuple(c[1])
        if (cur and cur["cls"] == cls and cur["nsid"] == nsid and
                cur["rsid"] == rsid and cur["rid1"] == rid - 1 and
                cur["pts"][-1] == p0):
            cur["pts"].append(p1)
            cur["rid1"] = rid
        else:
            cur = {"cls": cls, "nsid": nsid, "rsid": rsid,
                   "rid0": rid, "rid1": rid, "pts": [p0, p1]}
            chains.append(cur)
    print(f"{len(lq['roads'])} segments -> {len(chains)} chains")

    buckets = {"major": {}, "minor": {}}
    for ch in chains:
        kind = "major" if ch["cls"] in MAJOR else "minor"
        cell = CELL_MAJOR if kind == "major" else CELL_MINOR
        xs = [p[0] for p in ch["pts"]]; ys = [p[1] for p in ch["pts"]]
        for gx in range(int(min(xs) // cell), int(max(xs) // cell) + 1):
            for gy in range(int(min(ys) // cell), int(max(ys) // cell) + 1):
                buckets[kind].setdefault((gx, gy), []).append(ch)
    for kind, cell in (("major", CELL_MAJOR), ("minor", CELL_MINOR)):
        tot = 0
        for (gx, gy), chs in buckets[kind].items():
            w = W()
            ox, oy = gx * cell * 4, gy * cell * 4
            w.u8(0xC9); w.u8(1)
            w.vu(len(chs))
            for ch in chs:
                w.u8(CLS.index(ch["cls"]))
                w.vu(ch["rid0"]); w.vu(ch["rid1"] - ch["rid0"] + 1)
                w.vu(ch["nsid"] + 1); w.vu(ch["rsid"] + 1)
                w.pts(ch["pts"], ox, oy)
            tot += len(w.b)
            with open(os.path.join(chunkdir, f"{kind}_{gx}_{gy}.bin"), "wb") as f:
                f.write(bytes(w.b))
        print(f"{kind}: {len(buckets[kind])} chunks, {tot // 1024} KB")

    # per-zoom tiers over the whole region; z10 and z11 share one "deep"
    # tier (same simplification tolerance since the renderer change) with
    # per-row visibility flags for the coarser zoom's speck cull
    tier_cells, tier_file = {}, {}
    GROUPS = [(2,), (3,), (4,), (5,), (6,), (7,), (8, 9), (10, 11)]
    for group in GROUPS:
        shared = len(group) > 1
        mpp = cartopolis.SCALES[group[-1]]      # finest: inclusion rules
        mppc = cartopolis.SCALES[group[0]]      # coarsest: reach + flags
        cell = 1024 if group[0] == 10 else int(512 * mpp)
        prefix = ("deep" if group[0] == 10 else "mid") if shared             else f"z{group[0]}"
        for z in group:
            tier_cells[z] = cell
            tier_file[z] = prefix
        print(f"tier {prefix}: simplifying and bucketing...", flush=True)
        tol = (2.0 if mpp <= 3 else
               7.2 if mpp <= 12 else max(2.0, mpp * 1.2))
        tol_d = max(tol, 4.0)   # paths, streams, forest edges
        tiers = {}

        nbig = [0, 0]     # count, bytes

        def put(key, row, bounds):
            minx, miny, maxx, maxy = bounds
            if (minx > region[2] or maxx < region[0] or
                    miny > region[3] or maxy < region[1]):
                return
            gx0 = int(max(minx, region[0]) // cell)
            gx1 = int(min(maxx, region[2]) // cell)
            gy0 = int(max(miny, region[1]) // cell)
            gy1 = int(min(maxy, region[3]) // cell)
            if ((gx1 - gx0 + 1) * (gy1 - gy0 + 1) > BIG_SPAN
                    and key not in LABEL_KEYS):
                # store the geometry once; cells carry only a reference
                bw = W()
                bw.u8(0xC9); bw.u8(1); bw.u8(SEC[key])
                enc_row(bw, row, 0, 0)
                bid = nbig[0]
                nbig[0] += 1
                nbig[1] += len(bw.b)
                with open(os.path.join(chunkdir,
                                       f"big_{prefix}_{bid}.bin"), "wb") as f:
                    f.write(bytes(bw.b))
                key, row = "refs", ("ref", bid)
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    tiers.setdefault((gx, gy), {}).setdefault(key, []).append(row)

        def lcoords(g):
            return [tuple(p) for p in shapely.get_coordinates(g)]

        def speck(g):
            b = g.bounds
            return b[2] - b[0] < 2 * mpp and b[3] - b[1] < 2 * mpp

        def flag_of(g):
            """1 if the coarsest zoom of the group draws it too."""
            b = g.bounds
            return 0 if (b[2] - b[0] < 2 * mppc and
                         b[3] - b[1] < 2 * mppc) else 1

        for key, maxm in (("urban", S["urban_mpp"]), ("green", 9e9),
                          ("airports", S["airport_mpp"]), ("water", 9e9),
                          ("buildings", S["building_mpp"])):
            if mpp > maxm:
                continue
            for i, g in enumerate(lq.get(key, [])):
                if speck(g):
                    continue
                s = g.simplify(tol_d if key == "green" else tol)
                if s.is_empty or s.geom_type != "Polygon":
                    continue
                ext = list(s.exterior.coords)
                if len(ext) < 3:
                    continue
                rings = [ext] + [list(h.coords) for h in s.interiors]
                put(key, ("poly", i, flag_of(g), rings), s.bounds)
        if mpp <= S["river_mpp"]:
            for i, (big, name, g) in enumerate(lq.get("rivers", [])):
                if not (big or mpp <= S["stream_mpp"]):
                    continue
                s = g.simplify(tol if big else tol_d)
                c = lcoords(s)
                if len(c) >= 2:
                    nsid = -1
                    if isinstance(name, str) and name:
                        nsid = sid_of(name)
                        register("i11", nsid, name)
                    put("rivers", ("river", i, 1 if big else 0, nsid, c,
                                   g.bounds), g.bounds)
        if mpp <= S["ferry_mpp"]:
            for i, g in enumerate(lq.get("ferries", [])):
                if speck(g):
                    continue
                s = g.simplify(tol)
                c = lcoords(s)
                if len(c) >= 2:
                    put("ferries", ("line", i, flag_of(g), c), s.bounds)
        for i, (lvl, g) in enumerate(lq.get("borders", [])):
            if lvl <= 2 or mpp <= S["canton_mpp"]:
                s = g.simplify(tol)
                c = lcoords(s)
                if len(c) >= 2:
                    put("borders", ("border", i, lvl, c), s.bounds)
        if mpp <= S["path_mpp"]:
            for i, g in enumerate(lq.get("paths", [])):
                if speck(g):
                    continue
                s = g.simplify(tol_d)
                c = lcoords(s)
                if len(c) >= 2:
                    put("paths", ("line", i, flag_of(g), c), s.bounds)
        if mpp <= S["rail_mpp"]:
            for i, g in enumerate(lq.get("rail", [])):
                if speck(g):
                    continue
                s = g.simplify(tol)
                c = lcoords(s)
                if len(c) >= 2:
                    put("rail", ("line", i, flag_of(g), c), s.bounds)
        for i, (tcls, g) in enumerate(lq.get("tunnels", [])):
            if mpp <= S["roads"][tcls][4]:
                s = g.simplify(tol)
                c = lcoords(s)
                if len(c) >= 2:
                    put("tunnels", ("tunnel", i, tcls, c), s.bounds)

        def reach_of(fontkey, nsid, rad):
            l, t, r, b = text_bbox(fontkey, reg[fontkey][nsid])
            return ((r - l) + rad + 16) * mpp, ((b - t) + rad + 8) * mpp

        prows = sorted(lq["places"], key=lambda p: p[0])
        for i, (rank, name, pt) in enumerate(prows):
            if mpp > S["place_mpp"][rank]:
                continue
            nsid = sid_of(name)
            register(pfontkey[rank], nsid, name)
            _sm, mpp = mpp, mppc          # reach: the coarser zoom reads wider
            rx, ry = reach_of(pfontkey[rank], nsid, 3)
            mpp = _sm
            put("places", ("place", i, rank, pt.x, pt.y, nsid),
                (pt.x - rx, pt.y - ry, pt.x + rx, pt.y + ry))
        for key, out in (("water_names", "wnames"), ("green_names", "gnames")):
            rows = sorted(lq.get(key, []), key=lambda r: -r[2])
            for i, (name, pts, area) in enumerate(rows):
                if area / (mpp ** 2) < S["area_label_px2"]:
                    break
                nsid = sid_of(name)
                register("i11", nsid, name)
                rx, ry = reach_of("i11", nsid, 12)
                xs = [p.x for p in pts]; ys = [p.y for p in pts]
                put(out, ("aname", i, nsid, area,
                           [(p.x, p.y) for p in pts]),
                    (min(xs) - rx, min(ys) - ry, max(xs) + rx, max(ys) + ry))
        if mpp <= S["station_mpp"]:
            for i, (name, pt) in enumerate(lq.get("stations", [])):
                nsid = sid_of(name)
                register("f11", nsid, name)
                rx, ry = reach_of("f11", nsid, 2)
                put("stations", ("pt", i, nsid, pt.x, pt.y),
                    (pt.x - rx, pt.y - ry, pt.x + rx, pt.y + ry))
        if mpp <= S["peak_mpp"]:
            for i, (name, ele, pt) in enumerate(lq.get("peaks", [])):
                try:
                    lbl = f"{name} {int(float(ele))}"
                except (TypeError, ValueError):
                    lbl = name
                nsid = sid_of(lbl)
                register("f11", nsid, lbl)
                rx, ry = reach_of("f11", nsid, 3)
                put("peaks", ("pt", i, nsid, pt.x, pt.y),
                    (pt.x - rx, pt.y - ry, pt.x + rx, pt.y + ry))
        if mpp <= S["poi_mpp"]:
            for i, (kind, name, pt) in enumerate(lq.get("pois", [])):
                nsid = sid_of(name)
                register("f11", nsid, name)
                rx, ry = reach_of("f11", nsid, 4)
                put("pois", ("poi", i, kind, nsid, pt.x, pt.y),
                    (pt.x - rx, pt.y - ry, pt.x + rx, pt.y + ry))

        zb = 0
        for (gx, gy), data in tiers.items():
            w = W()
            ox, oy = gx * cell * 4, gy * cell * 4
            w.u8(0xC9); w.u8(1)
            w.u8(len(data))
            for key, rows in data.items():
                sec = W()
                sec.vu(len(rows))
                for row in rows:
                    enc_row(sec, row, ox, oy)
                w.u8(SEC[key])
                w.vu(len(sec.b))
                w.b += sec.b
            zb += len(w.b)
            with open(os.path.join(chunkdir, f"{prefix}_{gx}_{gy}.bin"), "wb") as f:
                f.write(bytes(w.b))
        print(f"{prefix}: cell {cell} m, {len(tiers)} chunks, {zb // 1024} KB"
              f" + {nbig[0]} big features, {nbig[1] // 1024} KB")

    # glyph atlases: mono ink masks + 26.6 advances + a per-glyph
    # vertical bias. Pillow pastes the mono-hinted raster at the
    # default-metric bbox top, so a glyph's solo render can sit a row
    # below its true baseline-relative spot; an O-pinned pair (round
    # caps overshoot to the real top row) reveals each glyph's bias dy,
    # keeping composed baselines straight. The client's composition of
    # this atlas IS the reference rendering — no kerning, like the
    # bitmap UI fonts of the period.
    print("labels: building glyph atlases...", flush=True)
    glyphs_out = {}
    for fk in fonts:
        if not reg[fk]:
            continue
        charset = sorted({c for t in reg[fk].values() for c in t})
        fnt = fonts[fk]
        o_ink = ink_of(fk, "O")[0]
        out = glyphs_out[fk] = {}
        for c in charset:
            ink = ink_of(fk, c)[0]
            dy = 0
            if ink:
                rem = ink_of(fk, "O" + c)[0] - o_ink
                if rem:
                    dy = (min(y for _, y in ink)
                          - min(y for _, y in rem))
            out[c] = {**pack(ink),
                      "a": round(fnt.getlength(c, mode="1") * 64),
                      **({"dy": dy} if dy else {})}
    print(f"labels: {sum(len(v) for v in glyphs_out.values())} glyphs, "
          f"{sum(len(v) for v in reg.values())} strings")

    # the string pool ships separately (strings.json, written after the
    # gazetteer below): the font/sprite part is all a pane needs to start
    # rendering, so first paint doesn't wait for megabytes of names
    common = {"glyphs": glyphs_out,
              "shields": {str(k): v for k, v in shields.items()},
              "markers": markers}
    def write_json(name, blob):
        # plus a deterministic .gz sibling for nginx's gzip_static, so the
        # big indexes never get recompressed per request
        base, ext = name.split(".", 1)
        path = os.path.join(outdir, f"{base}{args.suffix}.{ext}")
        with open(path, "w") as f:
            f.write(blob)
        with open(path + ".gz", "wb") as f:
            f.write(gzip.compress(blob.encode(), 9, mtime=0))

    labels_blob = json.dumps(common, separators=(",", ":"))
    write_json("labels_common.json", labels_blob)
    cfg = {
        "cx": cx, "cy": cy, "w": 350, "h": 410, "q": Q,
        "region": [rminx, rminy, rmaxx, rmaxy],   # pan clamp: the user bbox
        "cellMajor": CELL_MAJOR, "cellMinor": CELL_MINOR,
        "cellTier": tier_cells, "tierFile": tier_file, "minorMaxMpp": 60,
        "streamMpp": S["stream_mpp"],
        "coarseMpps": [cartopolis.SCALES[8], cartopolis.SCALES[10]],
        "cls": CLS, "poiKinds": POI_KINDS,
        "poiLetters": cartopolis.POI_LETTER,
        "colors": {"land": S["land"], "urban": S["urban"], "park": S["park"],
                   "airport": S["airport"], "water": S["water"],
                   "river": S["river"], "ferry": S["ferry"],
                   "building": S["building"], "boundary": S["boundary"],
                   "path": S["path"], "rail": S["rail"], "halo": S["halo"],
                   "label": S["label"], "chrome": S["chrome"],
                   "border": S["border"], "water_label": S["water_label"],
                   "green_label": S["green_label"],
                   "marker": S["marker"],
                   "marker_outline": S["marker_outline"]},
        "style": {cls: list(S["roads"][cls]) for cls in CLS},
        "labelMpp": S["label_mpp"],
        "abbrev": [list(p) for p in cartopolis.ABBREV],
        "sbSteps": [0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500],
        "notes": list(cartopolis.NOTES),
        "zooms": [[z, cartopolis.SCALES[z]] for z in ZOOMS],
    }
    if args.name:
        cfg["regionName"] = args.name
    # gazetteer: places and streets for the client search box (no house
    # numbers) — sid -> kind (place rank 0-3, 4 = street) + a location.
    # Streets are indexed once per (name, nearest place), so "Rue de la
    # Gare" in different towns stays searchable, and the context place
    # sid rides along as a fifth element for display ("... (Nyon)")
    print("gazetteer: indexing places and streets...", flush=True)
    gaz = []
    for rank, name, pt in lq["places"]:
        gaz.append([sid_of(name), rank, round(pt.x / Q), round(pt.y / Q)])
    named = [ch for ch in chains if ch["nsid"] >= 0]
    ctx_sids = None
    if lq["places"] and named:
        tree = shapely.STRtree([pt for _, _, pt in lq["places"]])
        psids = [sid_of(name) for _, name, _ in lq["places"]]
        mids = shapely.points(
            np.array([ch["pts"][len(ch["pts"]) // 2] for ch in named]))
        ctx_sids = [psids[i] for i in tree.nearest(mids)]
    beststreet = {}
    for k, ch in enumerate(named):
        length = sum(math.hypot(b[0] - a[0], b[1] - a[1])
                     for a, b in zip(ch["pts"], ch["pts"][1:]))
        key = (ch["nsid"], ctx_sids[k] if ctx_sids else -1)
        cur = beststreet.get(key)
        if not cur or length > cur[0]:
            beststreet[key] = (length, ch["pts"][len(ch["pts"]) // 2])
    for (nsid, csid), (_, (mx, my)) in sorted(beststreet.items()):
        row = [nsid, 4, round(mx / Q), round(my / Q)]
        if csid >= 0:
            row.append(csid)
        gaz.append(row)
    # every place in the whole extract, so searching a real town beyond
    # the baked region answers "outside this map", not "not found"
    # (kind 5 rows carry the literal name instead of a sid)
    import subprocess

    src = args.pbf
    if shutil.which("osmium"):
        os.makedirs(os.path.join("cache", "pbf"), exist_ok=True)
        fp = os.path.join("cache", "pbf",
                          "places_" + os.path.basename(args.pbf))
        if not os.path.exists(fp):
            subprocess.run(
                ["osmium", "tags-filter", args.pbf,
                 "n/place=" + ",".join(cartopolis.PLACE_FILTER["place"]),
                 "-o", fp, "--overwrite"], check=True)
        src = fp
    import pyrosm
    gdf = pyrosm.OSM(src).get_data_by_custom_criteria(
        custom_filter=cartopolis.PLACE_FILTER,
        keep_nodes=True, keep_ways=False, keep_relations=False)
    n_out = 0
    for rank, name, pt in cartopolis._place_rows(gdf):
        if (cells_bbox[0] <= pt.x < cells_bbox[2] and
                cells_bbox[1] <= pt.y < cells_bbox[3]):
            continue
        mx, my = cartopolis.merc(pt.x, pt.y)
        gaz.append([name, 5, round(mx / Q), round(my / Q)])
        n_out += 1
    gaz_blob = json.dumps({"g": gaz}, separators=(",", ":"))
    write_json("gazetteer.json", gaz_blob)
    print(f"gazetteer: {len(gaz)} entries ({n_out} outside the region)")

    # the string pool, final only now (the gazetteer may mint sids)
    strings_blob = json.dumps(
        {"strings": {str(v): k for k, v in strings.items()}},
        separators=(",", ":"))
    write_json("strings.json", strings_blob)

    # consolidate the loose chunks into a few hundred .pack files (the
    # client reads them with HTTP Range requests)
    packs.pack_chunks(outdir, suffix=args.suffix)

    # bake fingerprint: appended as ?v= to every data fetch, so packs can
    # be served with far-future cache headers and re-bakes never mix with
    # a browser's stale copies
    packdir = os.path.join(outdir, "packs" + args.suffix)
    h = hashlib.sha1()
    h.update(labels_blob.encode())
    h.update(strings_blob.encode())
    h.update(gaz_blob.encode())
    for name in sorted(os.listdir(packdir)):
        h.update(name.encode())
        h.update(str(os.path.getsize(os.path.join(packdir, name))).encode())
    bake_id = h.hexdigest()[:12]
    cfg["bakeId"] = bake_id
    with open(os.path.join(outdir, f"config{args.suffix}.js"), "w") as f:
        f.write("var CFG = " + json.dumps(cfg) + ";\n")

    # page sources live in cartopolis/ itself (committed); copy them only when
    # baking into some other directory
    jsdir = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "cartopolis")
    if os.path.abspath(outdir) != jsdir:
        for name in ("raster.js", "gifenc.js", "client.js", "index.html",
                     "htaccess"):
            shutil.copy(os.path.join(jsdir, name), outdir)
    favicon_ico(os.path.join(outdir, "favicon.ico"))
    print(f"site assembled in {outdir}/")


if __name__ == "__main__":
    main()
