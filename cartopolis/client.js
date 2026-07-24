// Shared PoC 2 client logic: which chunks a pane needs, assembling loaded
// chunk rows, rendering a pane, and producing the indexed buffer for the
// GIF encoder. Works in node (loader = fs read) and the browser (fetch).
"use strict";

/* global Raster, hexInk, toPixels, toWorldPixels, dashRuns, rint,
   websafeIndex, viewOrigin, encodeGIF */
const deps = typeof module !== "undefined"
  ? { ...require("./raster.js"), ...require("./gifenc.js") }
  : { Raster, hexInk, toPixels, toWorldPixels, dashRuns, rint, websafeIndex,
      viewOrigin, encodeGIF };

const MARGIN_PX = 8;   // matches View.onscreen_mask's cull margin

function boostFor(mpp) {   // street-level width boost, like render()
  return mpp <= 3 ? 2 : (mpp <= 6 ? 1 : 0);
}

// pane views snap to the world pixel grid (x0/y1 are integer multiples of
// mpp), the precondition of toPixels' translation invariance
function paneView(cfg, i, j, mpp) {
  const step = cfg.w * 0.6 * mpp;
  const cx = cfg.cx + i * step, cy = cfg.cy + j * step;
  const ox = Math.round(cx / mpp) - (cfg.w >> 1);
  const oy = Math.round(cy / mpp) + (cfg.h >> 1);
  return { x0: ox * mpp, y1: oy * mpp, mpp, w: cfg.w, h: cfg.h };
}

function cellsFor(view, cell) {     // cell ids covering the pane + margin
  const m = MARGIN_PX * view.mpp;
  const x0 = view.x0 - m, x1 = view.x0 + view.w * view.mpp + m;
  const y0 = view.y1 - view.h * view.mpp - m, y1 = view.y1 + m;
  const ids = [];
  for (let gx = Math.floor(x0 / cell); gx <= Math.floor(x1 / cell); gx++) {
    for (let gy = Math.floor(y0 / cell); gy <= Math.floor(y1 / cell); gy++) {
      ids.push([gx, gy]);
    }
  }
  return ids;
}

// which binary files a pane needs: major roads always, minor roads at
// street zooms, plus the current zoom's tier cells
function filesFor(cfg, view, zoom) {
  const files = [];
  for (const [gx, gy] of cellsFor(view, cfg.cellMajor)) {
    files.push({name: `major_${gx}_${gy}.bin`, kind: "road", pre: "major",
                gx, gy, cell: cfg.cellMajor});
  }
  if (view.mpp <= cfg.minorMaxMpp) {
    for (const [gx, gy] of cellsFor(view, cfg.cellMinor)) {
      files.push({name: `minor_${gx}_${gy}.bin`, kind: "road", pre: "minor",
                  gx, gy, cell: cfg.cellMinor});
    }
  }
  const tc = cfg.cellTier[zoom];
  for (const [gx, gy] of cellsFor(view, tc)) {
    files.push({name: `${cfg.tierFile[zoom]}_${gx}_${gy}.bin`, kind: "tier",
                pre: cfg.tierFile[zoom], gx, gy, cell: tc});
  }
  return files;
}

// --- pack files: 16x16 supercells of chunks (big features: 1024 ids) with
// a fixed-size TOC, addressable via one HTTP Range request per chunk ------

const PACK_S = 16, PACK_BIG = 1024, PACK_HDR = 8;

function packOf(f) {                    // grid chunk -> pack address
  const slot = (((f.gy % PACK_S) + PACK_S) % PACK_S) * PACK_S +
               (((f.gx % PACK_S) + PACK_S) % PACK_S);
  return {name: `${f.pre}_${Math.floor(f.gx / PACK_S)}` +
                `_${Math.floor(f.gy / PACK_S)}.pack`,
          slot, nslots: PACK_S * PACK_S};
}

function bigPackOf(prefix, n) {         // big feature id -> pack address
  return {name: `big_${prefix}_${Math.floor(n / PACK_BIG)}.pack`,
          slot: n % PACK_BIG, nslots: PACK_BIG};
}

function packEntry(tocU8, slot) {       // TOC bytes -> [offset, length]
  if (tocU8[0] !== 0x43 || tocU8[1] !== 0x54 ||   // "CTPK"
      tocU8[2] !== 0x50 || tocU8[3] !== 0x4B) {
    return [0, 0];
  }
  const dv = new DataView(tocU8.buffer, tocU8.byteOffset + PACK_HDR + slot * 8, 8);
  return [dv.getUint32(0, true), dv.getUint32(4, true)];
}

// --- binary chunk reader (format v1: varint/zigzag deltas, Q units) --------

function BReader(buf) {
  this.a = new Uint8Array(buf);
  this.p = 0;
}
BReader.prototype.u8 = function () { return this.a[this.p++]; };
BReader.prototype.vu = function () {
  let s = 0, v = 0;
  for (;;) {
    const b = this.a[this.p++];
    v += (b & 0x7F) * 2 ** s;
    if (b < 0x80) return v;
    s += 7;
  }
};
BReader.prototype.vz = function () {
  const v = this.vu();
  return (v >>> 1) ^ -(v & 1);
};
BReader.prototype.f64 = function () {
  const v = new DataView(this.a.buffer, this.a.byteOffset + this.p, 8)
      .getFloat64(0, true);
  this.p += 8;
  return v;
};
BReader.prototype.pts = function (ox, oy, q) {
  const n = this.vu();
  const flat = new Array(n * 2);
  let kx = ox, ky = oy;
  for (let i = 0; i < n; i++) {
    kx += this.vz();
    ky += this.vz();
    flat[2 * i] = kx * q;
    flat[2 * i + 1] = ky * q;
  }
  return flat;
};

function parseRoadChunk(cfg, buf, gx, gy, cell) {
  const r = new BReader(buf);
  r.u8(); r.u8();
  const cellQ = cell / cfg.q;
  const ox = gx * cellQ, oy = gy * cellQ;
  const out = {};
  const n = r.vu();
  for (let c = 0; c < n; c++) {
    const cls = cfg.cls[r.u8()];
    const rid0 = r.vu(), count = r.vu();
    const nsid = r.vu() - 1, rsid = r.vu() - 1;
    const flat = r.pts(ox, oy, cfg.q);
    const rows = out[cls] || (out[cls] = []);
    for (let k = 0; k < count; k++) {
      rows.push([rid0 + k, nsid, rsid,
                 [flat[2 * k], flat[2 * k + 1],
                  flat[2 * k + 2], flat[2 * k + 3]]]);
    }
  }
  return out;
}

const SEC_NAMES = ["urban", "green", "airports", "water", "buildings",
                   "rivers", "ferries", "borders", "paths", "rail",
                   "tunnels", "places", "wnames", "gnames", "stations",
                   "peaks", "pois", "refs"];

function parseTierRow(cfg, r, key, ox, oy) {
  const q = cfg.q;
  if (key === "urban" || key === "green" || key === "airports" ||
      key === "water" || key === "buildings") {
    const id = r.vu(), k10 = r.u8(), nr = r.vu();
    const row = [id];
    for (let k = 0; k < nr; k++) row.push(r.pts(ox, oy, q));
    row.k10 = k10;   // visible at the coarser zoom of a shared tier?
    return row;
  }
  if (key === "rivers") {
    const id = r.vu(), big = r.u8(), sid = r.vu() - 1;
    const flat = r.pts(ox, oy, q);
    const ob = [r.vz() * q, r.vz() * q, r.vz() * q, r.vz() * q];
    return [id, big, sid, flat, ob];
  }
  if (key === "ferries" || key === "paths" || key === "rail") {
    const id = r.vu(), k10 = r.u8();
    const row = [id, r.pts(ox, oy, q)];
    row.k10 = k10;
    return row;
  }
  if (key === "borders") return [r.vu(), r.u8(), r.pts(ox, oy, q)];
  if (key === "tunnels") {
    const id = r.vu(), cls = cfg.cls[r.u8()];
    return [id, cls, r.pts(ox, oy, q)];
  }
  if (key === "places") {
    const id = r.vu(), rank = r.u8();
    const x = (ox + r.vz()) * q, y = (oy + r.vz()) * q;
    return [id, rank, x, y, r.vu()];
  }
  if (key === "wnames" || key === "gnames") {
    const id = r.vu(), sid = r.vu(), area = r.f64();
    return [id, sid, area, r.pts(ox, oy, q)];
  }
  if (key === "stations" || key === "peaks") {
    const id = r.vu(), sid = r.vu();
    return [id, sid, (ox + r.vz()) * q, (oy + r.vz()) * q];
  }
  if (key === "pois") {
    const id = r.vu(), kind = cfg.poiKinds[r.u8()], sid = r.vu();
    return [id, kind, sid, (ox + r.vz()) * q, (oy + r.vz()) * q];
  }
  return null;
}

// a big-feature file: one wide-span geometry stored once for the tier
function parseBigFeature(cfg, buf) {
  const r = new BReader(buf);
  r.u8(); r.u8();
  const key = SEC_NAMES[r.u8()];
  return {key, row: parseTierRow(cfg, r, key, 0, 0)};
}

function parseTierChunk(cfg, buf, gx, gy, cell) {
  const r = new BReader(buf);
  r.u8(); r.u8();
  const cellQ = cell / cfg.q;
  const ox = gx * cellQ, oy = gy * cellQ;
  const out = {};
  const nsec = r.u8();
  for (let s = 0; s < nsec; s++) {
    const key = SEC_NAMES[r.u8()];
    r.vu();                       // section byte length (skippable)
    const n = r.vu();
    if (key === "refs") {         // ids of shared big features
      const refs = out.refs = [];
      for (let i = 0; i < n; i++) refs.push(r.vu());
      continue;
    }
    const rows = out[key] = [];
    for (let i = 0; i < n; i++) {
      rows.push(parseTierRow(cfg, r, key, ox, oy));
    }
  }
  return out;
}

// gather one layer from all loaded tier chunks: dedupe by id (features are
// stored in every chunk they touch), keep original draw order
function collect(tierDatas, key) {
  const seen = new Map();
  for (const data of tierDatas) {
    for (const row of data[key] || []) {
      if (!seen.has(row[0])) seen.set(row[0], row);
    }
  }
  return [...seen.keys()].sort((a, b) => a - b).map(id => seen.get(id));
}

// the geometry half of the painter's order — everything below the labels.
// Because the view transform rounds in world-pixel space, this render is
// translation-invariant and its output cacheable per world-aligned tile.
// Road chunks are zoom-invariant; tierDatas hold the current zoom's
// pre-simplified polygon/line layers (only the ones drawn at that zoom).
function renderGeometry(cfg, view, roadDatas, tierDatas) {
  const r = new deps.Raster(view.w, view.h);
  const C = name => deps.hexInk(cfg.colors[name]);
  const landInk = C("land");
  r.fill(landInk);
  // Features rasterize in world pixels relative to their own first vertex
  // and land on the pane through the raster's integer shift. Anchoring the
  // float32 span arithmetic to the feature (not the view) makes wide lines
  // and polygon fills bit-identical in every view or tile that draws them
  // — the invariance the tile cache (and tile_check.js) relies on.
  const [vox, voy] = deps.viewOrigin(view);
  const wpx = flat => deps.toWorldPixels(flat, view.mpp);
  const anchored = (ax, ay, fn) => {
    r.sx = ax - vox;
    r.sy = ay + voy;
    fn();
    r.sx = r.sy = 0;
  };
  const rel = (pts, ax, ay) => pts.map(([x, y]) => [x - ax, y - ay]);
  const fillPoly = (pts, ink) => {
    const [ax, ay] = pts[0];
    anchored(ax, ay, () => r.fillPolygon(rel(pts, ax, ay), ink));
  };
  const poly = (pts, ink, wd, joint) => {
    const [ax, ay] = pts[0];
    anchored(ax, ay, () => r.polyline(rel(pts, ax, ay), ink, wd, joint));
  };
  // dash cuts are computed and truncated in world-pixel space, each piece
  // anchored at its own start — Math.trunc is not shift-invariant around
  // zero, so cutting view-local floats would misplace edge dashes
  const dashes = (pts, ink, on, off, wd) => {
    for (const [a, b] of deps.dashRuns(pts, on, off)) {
      const ax = Math.trunc(a[0]), ay = Math.trunc(a[1]);
      anchored(ax, ay, () => r.dashSegment([0, 0],
          [Math.trunc(b[0]) - ax, Math.trunc(b[1]) - ay], ink, wd));
    }
  };

  // rows flagged 0 fail the speck cull of their shared tier's COARSER
  // zoom; hide them only when rendering that zoom
  const coarseHidden = row => row.k10 === 0 &&
      (cfg.coarseMpps || []).includes(view.mpp);
  const drawPolys = (key, ink) => {
    for (const row of collect(tierDatas, key)) {
      if (coarseHidden(row)) continue;
      const ext = wpx(row[1]);
      if (ext.length >= 3) {
        fillPoly(ext, ink);
        for (let k = 2; k < row.length; k++) {
          const hole = wpx(row[k]);
          if (hole.length >= 3) fillPoly(hole, landInk);
        }
      }
    }
  };

  drawPolys("urban", C("urban"));
  drawPolys("green", C("park"));
  drawPolys("airports", C("airport"));
  drawPolys("water", C("water"));
  for (const [, big, , flat] of collect(tierDatas, "rivers")) {
    if (!big && view.mpp > cfg.streamMpp) continue;   // streams: z9+ only
    const pts = wpx(flat);
    if (pts.length >= 2) poly(pts, C("river"), big ? 2 : 1, "curve");
  }
  for (const row of collect(tierDatas, "ferries")) {
    if (coarseHidden(row)) continue;
    const pts = wpx(row[1]);
    if (pts.length >= 2) dashes(pts, C("ferry"), 5, 5, 1);
  }
  drawPolys("buildings", C("building"));
  for (const [, lvl, flat] of collect(tierDatas, "borders")) {
    const pts = wpx(flat);
    if (pts.length >= 2) dashes(pts, C("boundary"), 6, 4, lvl <= 2 ? 2 : 1);
  }
  for (const row of collect(tierDatas, "paths")) {
    if (coarseHidden(row)) continue;
    const pts = wpx(row[1]);
    if (pts.length >= 2) dashes(pts, C("path"), 3, 3, 1);
  }
  const railPts = collect(tierDatas, "rail")
      .filter(row => !coarseHidden(row))
      .map(row => wpx(row[1])).filter(p => p.length >= 2);
  for (const pts of railPts) poly(pts, C("rail"), 3, "curve");
  for (const pts of railPts) dashes(pts, C("halo"), 4, 4, 1);

  const boost = boostFor(view.mpp);
  for (const cls of ["service", "local", "secondary", "primary", "motorway"]) {
    const [cCol, cW, fCol, fW, maxMpp] = cfg.style[cls];
    if (view.mpp > maxMpp) continue;
    const rows = [];
    for (const data of roadDatas) {
      for (const row of data[cls] || []) {
        const pts = wpx(row[3]);
        if (pts.length >= 2) rows.push(pts);
      }
    }
    for (const [col, wd] of [[cCol, cW + boost], [fCol, fW + boost]]) {
      const ink = deps.hexInk(col);
      for (const pts of rows) poly(pts, ink, wd, "curve");
    }
  }
  for (const [, cls, flat] of collect(tierDatas, "tunnels")) {
    if (view.mpp > cfg.style[cls][4]) continue;
    const pts = wpx(flat);
    if (pts.length >= 2) {
      dashes(pts, deps.hexInk(cfg.style[cls][2]), 8, 5,
             cfg.style[cls][3] + boost);
    }
  }
  return r;
}

// the full pane: geometry, then labels and chrome when the label data is in
function renderPane(cfg, view, roadDatas, tierDatas, common, star) {
  const r = renderGeometry(cfg, view, roadDatas, tierDatas);
  if (common) {
    labelPass(cfg, view, r, roadDatas, tierDatas, common, star);
    chromePass(cfg, view, r, common);
  }
  return r;
}

// world-aligned 256px tiles: tile (tx, ty) covers world pixels
// [tx*TILE, (tx+1)*TILE) x [ty*TILE, (ty+1)*TILE), y down
const TILE = 256;

function tileView(mpp, tx, ty) {
  return { x0: tx * TILE * mpp, y1: -ty * TILE * mpp, mpp, w: TILE, h: TILE };
}

// --- labels: glyph masks baked by FreeType at export, typeset here ----------

function maskPixels(m) {          // decode the bit-packed mask, cached
  if (!m._px) {
    const bin = atob(m.d);
    const px = [];
    for (let k = 0; k < m.w * m.h; k++) {
      if (bin.charCodeAt(k >> 3) & (1 << (k & 7))) {
        px.push([m.x + (k % m.w), m.y + Math.floor(k / m.w)]);
      }
    }
    m._px = px;
  }
  return m._px;
}

// typeset a string from the glyph atlas: a 26.6 pen of advances, PIXEL
// rounding per glyph, each glyph lifted by its dy bias so baselines stay
// straight. This composition IS the reference rendering of a label; the
// ink's bounding box doubles as the collision box.
const maskCache = new Map();

function composeMask(common, fk, text) {
  const G = common.glyphs[fk];
  let ts = Infinity, tm = Infinity;
  for (let i = 0; i < text.length; i++) {
    const g = G[text[i]];
    if (!g) return null;
    if (g.w) {
      if (g.y < ts) ts = g.y;
      if (g.y - (g.dy || 0) < tm) tm = g.y - (g.dy || 0);
    }
  }
  const dys = ts === Infinity ? 0 : ts - tm;
  let pen = 0;
  const px = [];
  let minx = 1e9, miny = 1e9, maxx = -1e9, maxy = -1e9;
  for (let i = 0; i < text.length; i++) {
    const g = G[text[i]];
    const pos = (pen + 32) >> 6;
    const dy = dys - (g.dy || 0);
    for (const [x, y] of maskPixels(g)) {
      const X = x + pos, Y = y + dy;
      px.push([X, Y]);
      if (X < minx) minx = X;
      if (X > maxx) maxx = X;
      if (Y < miny) miny = Y;
      if (Y > maxy) maxy = Y;
    }
    pen += g.a;
  }
  if (!px.length) return {b: [0, 0, 0, 0], _px: px};
  return {b: [minx, miny, maxx + 1, maxy + 1], _px: px};
}

function getMask(common, fk, text) {
  const key = fk + "\0" + text;
  let m = maskCache.get(key);
  if (m === undefined) {
    m = composeMask(common, fk, text);
    maskCache.set(key, m);
  }
  return m;
}

function abbrev(cfg, name) {
  for (const [long, short] of cfg.abbrev) {
    if (name.startsWith(long)) return short + name.slice(long.length);
  }
  return name;
}

function longestSegment(pts) {
  let best = -1.0, mid = pts[0];
  for (let k = 0; k < pts.length - 1; k++) {
    const a = pts[k], b = pts[k + 1];
    const d = (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2;
    if (d > best) {
      best = d;
      mid = [Math.floor((a[0] + b[0]) / 2), Math.floor((a[1] + b[1]) / 2)];
    }
  }
  return [mid, best];
}

function labelPass(cfg, view, r, roadDatas, tierDatas, common, star) {
  const C = n => deps.hexInk(cfg.colors[n]);
  const label = C("label"), halo = C("halo");
  const px = flat => deps.toPixels(flat, view);
  const [vox, voy] = deps.viewOrigin(view);
  const pxPt = (mx, my) => [deps.rint(mx / view.mpp) - vox,
                            voy - deps.rint(my / view.mpp)];

  const taken = [];
  const fits = b => {
    if (b[0] < 1 || b[1] < 1 || b[2] > view.w - 2 || b[3] > view.h - 34) {
      return false;
    }
    return taken.every(t => b[2] < t[0] || b[0] > t[2] ||
                            b[3] < t[1] || b[1] > t[3]);
  };
  const reserve = b => taken.push(b);
  const drawMask = (x, y, m, ink) => {
    for (const [dx, dy] of maskPixels(m)) r.point(x + dx, y + dy, ink);
  };
  const haloMask = (x, y, m, ink) => {
    for (let dx = -1; dx <= 1; dx++) {
      for (let dy = -1; dy <= 1; dy++) {
        if (dx || dy) drawMask(x + dx, y + dy, m, halo);
      }
    }
    drawMask(x, y, m, ink);
  };
  const textAt = (cx2, cy2, fk, sid, ink, text) => {
    const m = getMask(common, fk,
                      text !== undefined ? text : common.strings[sid]);
    if (!m) return false;
    const [l, t, rr, b] = m.b;
    const tw = rr - l, th = b - t;
    const box = [cx2 - Math.floor(tw / 2) - 2, cy2 - Math.floor(th / 2) - 2,
                 cx2 + Math.floor(tw / 2) + 2, cy2 + Math.floor(th / 2) + 2];
    if (!fits(box)) return false;
    haloMask(cx2 - Math.floor(tw / 2), cy2 - Math.floor(th / 2) - t, m, ink);
    reserve(box);
    return true;
  };
  const pointLabel = (cx2, cy2, fk, sid, rad) => {
    const mbox = [cx2 - rad, cy2 - rad, cx2 + rad, cy2 + rad];
    if (!fits(mbox)) return false;
    reserve(mbox);
    const m = getMask(common, fk, common.strings[sid]);
    if (!m) return false;
    const [l, t, rr, b] = m.b;
    const dx = Math.floor((rr - l) / 2) + rad + 3;
    const dy = Math.floor((b - t) / 2) + rad + 3;
    return [[cx2 + dx, cy2], [cx2, cy2 - dy], [cx2, cy2 + dy], [cx2 - dx, cy2]]
        .some(([X, Y]) => textAt(X, Y, fk, sid, label));
  };
  const stamp = (x, y, marker) => {
    for (const [cname, pxs] of Object.entries(marker)) {
      const ink = C(cname);
      for (const [dx, dy] of pxs) r.point(x + dx, y + dy, ink);
    }
  };

  // the red star reserves its spot before any label lands (render() does
  // the same), and is stamped after the label passes
  let starPx = null;
  if (star) {
    starPx = pxPt(star[0], star[1]);
    reserve([starPx[0] - 9, starPx[1] - 9, starPx[0] + 9, starPx[1] + 9]);
  }

  // 4. place labels
  const PFK = {0: "f13b", 1: "f12b", 2: "f11", 3: "f11"};
  for (const [, rank, mx, my, sid] of collect(tierDatas, "places")) {
    const [x, y] = pxPt(mx, my);
    const d = rank <= 1 ? 3 : 2;
    const m = getMask(common, PFK[rank], common.strings[sid]);
    if (!m) continue;
    const [l, t, rr, b] = m.b;
    const tw = rr - l, th = b - t;
    const mbox = [x - d, y - d, x + d, y + d];
    const markerOk = fits(mbox);
    if (markerOk) reserve(mbox);
    const dx = Math.floor(tw / 2) + d + 3, dy = Math.floor(th / 2) + d + 3;
    const spots = [[x, y - dy], [x, y + dy], [x + dx, y], [x - dx, y],
                   [x + dx + 10, y], [x - dx - 10, y]];
    if (spots.some(([X, Y]) => textAt(X, Y, PFK[rank], sid, label))) {
      if (!markerOk) continue;
      stamp(x, y, rank <= 1 ? common.markers.bullseye : common.markers.village);
    }
  }

  // 4b. water and park names
  for (const [key, col] of [["wnames", C("water_label")],
                            ["gnames", C("green_label")]]) {
    for (const [, sid, area, flatPts] of collect(tierDatas, key)) {
      if (area / (view.mpp * view.mpp) < 2500) continue;
      for (let k = 0; k < flatPts.length; k += 2) {
        const [x, y] = pxPt(flatPts[k], flatPts[k + 1]);
        [0, -10, 10].some(dy => textAt(x, y + dy, "i11", sid, col));
      }
    }
  }

  // 4c/4d/4e. stations, peaks, POIs
  for (const [, sid, mx, my] of collect(tierDatas, "stations")) {
    const [x, y] = pxPt(mx, my);
    if (pointLabel(x, y, "f11", sid, 2)) stamp(x, y, common.markers.station);
  }
  for (const [, sid, mx, my] of collect(tierDatas, "peaks")) {
    const [x, y] = pxPt(mx, my);
    if (pointLabel(x, y, "f11", sid, 3)) stamp(x, y, common.markers.peak);
  }
  for (const [, kind, sid, mx, my] of collect(tierDatas, "pois")) {
    const [x, y] = pxPt(mx, my);
    if (pointLabel(x, y, "f11", sid, 4)) {
      if (kind === "place_of_worship") {
        stamp(x, y, common.markers.church);
      } else {
        stamp(x, y, common.markers.poibox);
        const letter = cfg.poiLetters[kind] || "-";
        const lm = getMask(common, "f9b", letter);
        const [l, t, rr, b] = lm.b;
        drawMask(x - Math.floor((rr - l) / 2) - l,
                 y - Math.floor((b - t) / 2) - t, lm, label);
      }
    }
  }

  // culled road rows in original order (the python `visible` list)
  const m8 = 8 * view.mpp;
  const vx0 = view.x0 - m8, vx1 = view.x0 + view.w * view.mpp + m8;
  const vy0 = view.y1 - view.h * view.mpp - m8, vy1 = view.y1 + m8;
  const seen = new Map();
  for (const cls of ["service", "local", "secondary", "primary", "motorway"]) {
    if (view.mpp > cfg.style[cls][4]) continue;
    for (const data of roadDatas) {
      for (const row of data[cls] || []) {
        if (seen.has(row[0])) continue;
        const flat = row[3];
        let minx = 1e30, miny = 1e30, maxx = -1e30, maxy = -1e30;
        for (let k = 0; k < flat.length; k += 2) {
          if (flat[k] < minx) minx = flat[k];
          if (flat[k] > maxx) maxx = flat[k];
          if (flat[k + 1] < miny) miny = flat[k + 1];
          if (flat[k + 1] > maxy) maxy = flat[k + 1];
        }
        if (minx <= vx1 && maxx >= vx0 && miny <= vy1 && maxy >= vy0) {
          seen.set(row[0], {cls, nsid: row[1], rsid: row[2], flat});
        }
      }
    }
  }
  const roadRows = [...seen.keys()].sort((a, b) => a - b)
      .map(id => seen.get(id));

  // 5. highway shields: one per ref, on its longest carrier
  const byRef = new Map();
  for (const row of roadRows) {
    if (row.rsid >= 0 && (row.cls === "motorway" || row.cls === "primary")) {
      let len = 0;
      for (let k = 0; k < row.flat.length - 2; k += 2) {
        const dx = row.flat[k + 2] - row.flat[k];
        const dy = row.flat[k + 3] - row.flat[k + 1];
        len += Math.sqrt(dx * dx + dy * dy);
      }
      const cur = byRef.get(row.rsid);
      if (!cur || len > cur.len) byRef.set(row.rsid, {len, flat: row.flat});
    }
  }
  const refs = [...byRef.keys()].sort((a, b) => {
    const sa = common.strings[a], sb = common.strings[b];
    return sa < sb ? -1 : sa > sb ? 1 : 0;
  });
  for (const rsid of refs) {
    const spr = common.shields[rsid];
    if (!spr) continue;
    if (!spr._rgba) spr._rgba = atob(spr.d);
    const pts = px(byRef.get(rsid).flat);
    if (pts.length < 2) continue;
    const [[mx, my]] = longestSegment(pts);
    for (const [dx, dy] of [[0, 0], [0, -12], [0, 12], [-14, 0], [14, 0]]) {
      const box = [mx + dx - Math.floor(spr.w / 2), my + dy - Math.floor(spr.h / 2),
                   mx + dx + Math.floor(spr.w / 2), my + dy + Math.floor(spr.h / 2)];
      if (fits(box)) {
        for (let sy = 0; sy < spr.h; sy++) {
          for (let sx = 0; sx < spr.w; sx++) {
            const o = (sy * spr.w + sx) * 4;
            if (spr._rgba.charCodeAt(o + 3) === 255) {
              r.point(box[0] + sx, box[1] + sy,
                      (spr._rgba.charCodeAt(o) << 16) |
                      (spr._rgba.charCodeAt(o + 1) << 8) |
                      spr._rgba.charCodeAt(o + 2));
            }
          }
        }
        reserve(box);
        break;
      }
    }
  }

  // street labels: repeated along runs, major classes first
  const ORDER = {motorway: 0, primary: 1, secondary: 2, local: 3, service: 4};
  const byName = new Map();
  for (const row of roadRows) {
    if (row.nsid >= 0 && view.mpp <= cfg.labelMpp[row.cls]) {
      let e = byName.get(row.nsid);
      if (!e) {
        e = [ORDER[row.cls], []];
        byName.set(row.nsid, e);
      }
      e[0] = Math.min(e[0], ORDER[row.cls]);
      e[1].push(row.flat);
    }
  }
  // curation, like the period cartographers: stubs too short to matter
  // are skipped, prominent streets go first (major class, then longest
  // on screen), and an area budget caps how many names the pane carries
  const REPEAT2 = 400 * 400;
  const cands = [];
  for (const [nsid, [order, flats]] of byName) {
    const text = abbrev(cfg, common.strings[nsid]);
    const mask = getMask(common, "f11", text);
    if (!mask) continue;
    const need = Math.min(mask.b[2] - mask.b[0] - 8, 30);
    const spots = [];
    let extent = 0;               // the name's total on-screen length,
    for (const flat of flats) {   // summed across way/cell fragments
      const pts = px(flat);
      if (pts.length < 2) continue;
      for (let k = 0; k < pts.length - 1; k++) {
        extent += Math.hypot(pts[k + 1][0] - pts[k][0],
                             pts[k + 1][1] - pts[k][1]);
      }
      const [[mx, my], len2] = longestSegment(pts);
      spots.push([len2, mx, my]);
    }
    if (!spots.length || extent < need) continue;
    spots.sort((a, b) => b[0] - a[0] || b[1] - a[1] || b[2] - a[2]);
    cands.push([order, extent, nsid, text, spots]);
  }
  cands.sort((a, b) => a[0] - b[0] || b[1] - a[1] || a[2] - b[2]);
  let budget = Math.round(view.w * view.h / 12000);
  for (const [, , nsid, text, spots] of cands) {
    if (budget <= 0) break;
    const placed = [];
    for (const [, mx, my] of spots.slice(0, 8)) {
      if (placed.length >= 3 || budget <= 0) break;
      if (placed.some(([qx, qy]) =>
          (mx - qx) ** 2 + (my - qy) ** 2 < REPEAT2)) {
        continue;
      }
      if ([0, -8, 8].some(dy => textAt(mx, my + dy, "f11", nsid, label,
                                       text))) {
        placed.push([mx, my]);
        budget--;
      }
    }
  }

  // 5c. river names
  if (view.mpp <= 25) {
    const best = new Map();
    for (const [, big, sid, flat, ob] of collect(tierDatas, "rivers")) {
      if (!(big && sid >= 0)) continue;
      if (!(ob[0] <= vx1 && ob[2] >= vx0 && ob[1] <= vy1 && ob[3] >= vy0)) {
        continue;
      }
      const pts = px(flat);
      if (pts.length < 2) continue;
      const [mid, len2] = longestSegment(pts);
      const cur = best.get(sid);
      if (!cur || len2 > cur[0]) best.set(sid, [len2, mid]);
    }
    for (const [sid, [, [mx, my]]] of best) {
      [-4, -14, 8].some(dy => textAt(mx, my + dy, "i11", sid,
                                     C("water_label")));
    }
  }

  // 6. the star marker itself
  if (starPx) stamp(starPx[0], starPx[1], common.markers.star);
}

function chromePass(cfg, view, r, common) {
  const C = n => deps.hexInk(cfg.colors[n]);
  const drawMask = (x, y, m, ink) => {
    for (const [dx, dy] of maskPixels(m)) r.point(x + dx, y + dy, ink);
  };
  const haloMask = (x, y, m, ink) => {
    const h = C("halo");
    for (let dx = -1; dx <= 1; dx++) {
      for (let dy = -1; dy <= 1; dy++) {
        if (dx || dy) drawMask(x + dx, y + dy, m, h);
      }
    }
    drawMask(x, y, m, ink);
  };
  // scale bar (lat of the pane's top-left corner, like render() with no star)
  const lat = (2 * Math.atan(Math.exp(view.y1 / 6378137)) - Math.PI / 2) *
      180 / Math.PI;
  const ground = view.mpp * Math.cos(lat * Math.PI / 180);
  const x = 8, y = view.h - 24;
  const chromeInk = C("chrome");
  const bar = (dy, lengthM, text) => {
    const bpx = deps.rint(lengthM / ground);
    r.line(x, y + dy, x + bpx, y + dy, chromeInk);
    r.point(x + bpx, y + dy, chromeInk);
    r.line(x, y + dy - 3, x, y + dy + 1, chromeInk);
    r.point(x, y + dy + 1, chromeInk);
    r.line(x + bpx, y + dy - 3, x + bpx, y + dy + 1, chromeInk);
    r.point(x + bpx, y + dy + 1, chromeInk);
    const m = getMask(common, "f11", text);
    if (m) haloMask(x + bpx + 4, y + dy - 6, m, C("label"));
  };
  const pick = unit =>
      cfg.sbSteps.find(v => v * unit / ground >= 40) ??
      cfg.sbSteps[cfg.sbSteps.length - 1];
  const mi = pick(1609.34);
  bar(0, mi * 1609.34, `${mi} mi`);
  const km = pick(1000);
  bar(12, km * 1000, `${km} km`);
  // copyright lines (stacked bottom-right) + border
  let ny = view.h - 4;
  for (const note of [...cfg.notes].reverse()) {
    const nm = getMask(common, "f11", note);
    if (!nm) continue;      // a glyph outside the baked charset
    const [l, t, rr, b] = nm.b;
    haloMask(view.w - (rr - l) - 6, ny - (b - t), nm, C("label"));
    ny -= (b - t) + 2;
  }
  r.rectOutline(0, 0, view.w - 1, view.h - 1, C("border"));
}

function toIndexed(raster) {        // 24-bit ink -> web-safe palette index
  const idx = new Uint8Array(raster.px.length);
  for (let i = 0; i < raster.px.length; i++) {
    const v = raster.px[i];
    idx[i] = deps.websafeIndex((v >> 16) & 255, (v >> 8) & 255, v & 255);
  }
  return idx;
}

function scale2x(idx, w, h) {       // integer 2x upscale, NEAREST
  const out = new Uint8Array(w * h * 4);
  for (let y = 0; y < h; y++) {
    const src = y * w, d0 = 2 * y * 2 * w, d1 = d0 + 2 * w;
    for (let x = 0; x < w; x++) {
      const v = idx[src + x];
      out[d0 + 2 * x] = v;
      out[d0 + 2 * x + 1] = v;
      out[d1 + 2 * x] = v;
      out[d1 + 2 * x + 1] = v;
    }
  }
  return out;
}

if (typeof module !== "undefined") {
  module.exports = { paneView, filesFor, parseRoadChunk,
                     parseTierChunk, parseBigFeature, renderPane,
                     renderGeometry, labelPass, chromePass, tileView, TILE,
                     toIndexed, scale2x,
                     packOf, bigPackOf, packEntry };
}
