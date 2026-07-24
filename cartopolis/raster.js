// The aliased rasterization primitives — faithful ports of Pillow 12.1's
// (libImaging/Draw.c: line32, ImagingDrawWideLine, polygon_generic) plus
// the ImageDraw.line polyline/joint semantics. Born as a pixel-exact
// replica of the since-deleted Python reference renderer; today this
// file's behavior is definitional, locked by the committed goldens.
"use strict";

const fr = Math.fround;

function ROUND_UP(f) {
  return f >= 0 ? Math.floor(f + 0.5) : -Math.floor(Math.abs(f) + 0.5);
}
function ROUND_DOWN(f) {
  return f >= 0 ? Math.ceil(f - 0.5) : -Math.ceil(Math.abs(f) - 0.5);
}
function roundHalfAway(f) {          // C roundf
  return f >= 0 ? Math.floor(f + 0.5) : -Math.floor(-f + 0.5);
}
// The C macros on a float argument do the +/-0.5 in float32 (f + 0.5F);
// polygon_generic's xx[] values are floats, so span rounding must match.
function RU32(f) {
  return f >= 0 ? Math.floor(fr(f + 0.5)) : -Math.floor(fr(-f + 0.5));
}
function RD32(f) {
  return f >= 0 ? Math.ceil(fr(f - 0.5)) : -Math.ceil(fr(-f - 0.5));
}
function rint(v) {                   // numpy round-half-even (view transform)
  const f = Math.floor(v), d = v - f;
  if (d < 0.5) return f;
  if (d > 0.5) return f + 1;
  return f % 2 === 0 ? f : f + 1;
}

function Raster(w, h) {
  this.w = w;
  this.h = h;
  this.sx = 0;    // integer blit shift: drawn pixels land at (x+sx, y+sy).
  this.sy = 0;    // Lets callers rasterize a feature in its own anchored
                  // frame (identical float math in every view) and place
                  // the result on the pane — see renderGeometry.
  this.px = new Int32Array(w * h);
}

Raster.prototype.fill = function (ink) { this.px.fill(ink); };

Raster.prototype.point = function (x, y, ink) {
  x += this.sx;
  y += this.sy;
  if (x >= 0 && x < this.w && y >= 0 && y < this.h) {
    this.px[y * this.w + x] = ink;
  }
};

Raster.prototype.hline = function (x0, y, x1, ink) {   // hline32: no swap
  x0 += this.sx;
  x1 += this.sx;
  y += this.sy;
  if (y < 0 || y >= this.h) return;
  if (x0 < 0) x0 = 0; else if (x0 >= this.w) return;
  if (x1 < 0) return; else if (x1 >= this.w) x1 = this.w - 1;
  const row = y * this.w;
  for (let x = x0; x <= x1; x++) this.px[row + x] = ink;
};

Raster.prototype.line = function (x0, y0, x1, y1, ink) {   // line32 (no endpoint)
  let dx = x1 - x0, xs = 1;
  if (dx < 0) { dx = -dx; xs = -1; }
  let dy = y1 - y0, ys = 1;
  if (dy < 0) { dy = -dy; ys = -1; }
  if (dx === 0) {
    for (let i = 0; i < dy; i++) { this.point(x0, y0, ink); y0 += ys; }
  } else if (dy === 0) {
    for (let i = 0; i < dx; i++) { this.point(x0, y0, ink); x0 += xs; }
  } else if (dx > dy) {
    const n = dx;
    dy += dy;
    let e = dy - dx;
    dx += dx;
    for (let i = 0; i < n; i++) {
      this.point(x0, y0, ink);
      if (e >= 0) { y0 += ys; e -= dx; }
      e += dy;
      x0 += xs;
    }
  } else {
    const n = dy;
    dx += dx;
    let e = dx - dy;
    dy += dy;
    for (let i = 0; i < n; i++) {
      this.point(x0, y0, ink);
      if (e >= 0) { x0 += xs; e -= dy; }
      e += dx;
      y0 += ys;
    }
  }
};

function addEdge(x0, y0, x1, y1) {
  const e = { x0, y0 };
  if (x0 <= x1) { e.xmin = x0; e.xmax = x1; } else { e.xmin = x1; e.xmax = x0; }
  if (y0 <= y1) { e.ymin = y0; e.ymax = y1; } else { e.ymin = y1; e.ymax = y0; }
  e.dx = y0 === y1 ? 0 : fr((x1 - x0) / (y1 - y0));   // float32, like the C Edge
  return e;
}

// polygon_generic, non-alpha path, float32 arithmetic emulated with fround
Raster.prototype.polygonGeneric = function (edges, ink) {
  const n = edges.length;
  if (n <= 0) return;
  let ymin = this.h - 1, ymax = 0;
  const table = [];
  for (const e of edges) {
    if (ymin > e.ymin) ymin = e.ymin;
    if (ymax < e.ymax) ymax = e.ymax;
    if (e.ymin === e.ymax) { this.hline(e.xmin, e.ymin, e.xmax, ink); continue; }
    table.push(e);
  }
  if (ymin < -this.sy) ymin = -this.sy;              // clip in drawing
  if (ymax > this.h - this.sy) ymax = this.h - this.sy;   // coordinates

  // C computes (y - y0) * dx + x0 as a fused multiply-add (clang contracts
  // it; Pillow's macOS wheels ship that way). int * float32 is exact in
  // float64, so f64 arithmetic + one final fround reproduces the fma.
  const xAt = (e, y) => fr((y - e.y0) * e.dx + e.x0);
  for (let y = ymin; y <= ymax; y++) {
    const xx = [];
    for (let i = 0; i < table.length; i++) {
      const cur = table[i];
      if (y < cur.ymin || y > cur.ymax) continue;
      xx.push(xAt(cur, y));
      if (y === cur.ymax && y < ymax) {
        xx.push(xx[xx.length - 1]);          // draw consistent polygons
      } else if ((y === cur.ymin || y === cur.ymax) && cur.dx !== 0) {
        for (let k = 0; k < i; k++) {        // connect discontiguous corners
          const oth = table[k];
          if ((y !== oth.ymin && y !== oth.ymax) || oth.dx === 0) continue;
          if (roundHalfAway(xx[xx.length - 1]) === roundHalfAway(xAt(oth, y))) {
            const off = y === cur.ymax ? -1 : 1;
            const adj = xAt(cur, y + off);
            if (y + off >= oth.ymin && y + off <= oth.ymax) {
              const adjOth = xAt(oth, y + off);
              const v = xx[xx.length - 1];
              if (v > adj + 1 && v > adjOth + 1) {
                xx[xx.length - 1] = roundHalfAway(Math.max(adj, adjOth)) + 1;
              } else if (v < adj - 1 && v < adjOth - 1) {
                xx[xx.length - 1] = roundHalfAway(Math.min(adj, adjOth)) - 1;
              }
              break;
            }
          }
        }
      }
    }
    xx.sort((a, b) => a - b);
    for (let i = 1; i < xx.length; i += 2) {
      this.hline(RU32(xx[i - 1]), y, RD32(xx[i]), ink);
    }
  }
};

Raster.prototype.wideLine = function (x0, y0, x1, y1, ink, width) {
  const dx = x1 - x0, dy = y1 - y0;
  if (dx === 0 && dy === 0) { this.point(x0, y0, ink); return; }
  const big = Math.hypot(dx, dy);
  const small = (width - 1) / 2.0;
  const rmax = ROUND_UP(small) / big;
  const rmin = ROUND_DOWN(small) / big;
  const dxmin = ROUND_DOWN(rmin * dy), dxmax = ROUND_DOWN(rmax * dy);
  const dymin = ROUND_DOWN(rmin * dx), dymax = ROUND_DOWN(rmax * dx);
  const v = [
    [x0 - dxmin, y0 + dymax],
    [x1 - dxmin, y1 + dymax],
    [x1 + dxmax, y1 - dymin],
    [x0 + dxmax, y0 - dymin],
  ];
  this.polygonGeneric([
    addEdge(v[0][0], v[0][1], v[1][0], v[1][1]),
    addEdge(v[1][0], v[1][1], v[2][0], v[2][1]),
    addEdge(v[2][0], v[2][1], v[3][0], v[3][1]),
    addEdge(v[3][0], v[3][1], v[0][0], v[0][1]),
  ], ink);
};

// Pillow paints joint="curve" corners (width > 4) as tiny pieslices; the
// full ellipse of that bbox is this fixed 12px disc (probed empirically),
// and its non-wedge part is always inside the segment quads — so stamping
// the whole disc is pixel-safe. Width 5 only (casings at boost 0).
const DISC5 = [[-2, -1], [-2, 0], [-1, -2], [-1, -1], [-1, 0], [-1, 1],
               [0, -2], [0, -1], [0, 0], [0, 1], [1, -1], [1, 0]];

// ImageDraw.line semantics for an integer polyline
Raster.prototype.polyline = function (pts, ink, width, joint) {
  if (pts.length < 2) return;
  if (width <= 1) {
    for (let i = 0; i < pts.length - 1; i++) {
      this.line(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], ink);
    }
    const last = pts[pts.length - 1];
    this.point(last[0], last[1], ink);
  } else {
    for (let i = 0; i < pts.length - 1; i++) {
      this.wideLine(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1],
                    ink, width);
    }
    if (joint === "curve" && width === 5) {
      for (let i = 1; i < pts.length - 1; i++) {
        for (const [ox, oy] of DISC5) {
          this.point(pts[i][0] + ox, pts[i][1] + oy, ink);
        }
      }
    }
  }
};

// ImageDraw.polygon(fill=...) -> _draw_polygon: edge list with Pillow's
// merge of consecutive same-direction horizontal edges, implicit close.
Raster.prototype.fillPolygon = function (pts, ink) {
  const n = pts.length;
  if (n < 3) return;
  const edges = [];
  for (let i = 0; i < n - 1; i++) {
    const [x0, y0] = pts[i], [x1, y1] = pts[i + 1];
    if (y0 === y1 && i !== 0 && y0 === pts[i - 1][1] && edges.length) {
      const last = edges[edges.length - 1];
      if (x1 > x0 && x0 > pts[i - 1][0]) { last.xmax = x1; continue; }
      if (x1 < x0 && x0 < pts[i - 1][0]) { last.xmin = x1; continue; }
    }
    edges.push(addEdge(x0, y0, x1, y1));
  }
  if (pts[n - 1][0] !== pts[0][0] || pts[n - 1][1] !== pts[0][1]) {
    edges.push(addEdge(pts[n - 1][0], pts[n - 1][1], pts[0][0], pts[0][1]));
  }
  this.polygonGeneric(edges, ink);
};

// cartopolis.dash_runs: walk a polyline, yield the "on" pieces (float ends)
function dashRuns(pts, on, off) {
  const out = [];
  let pen = true, left = on;
  for (let k = 0; k < pts.length - 1; k++) {
    const a = pts[k], b = pts[k + 1];
    const ex = b[0] - a[0], ey = b[1] - a[1];
    const length = Math.hypot(ex, ey);
    if (length === 0) continue;
    let t = 0.0, start = a;
    while (length - t > left) {
      t += left;
      const cut = [a[0] + ex * t / length, a[1] + ey * t / length];
      if (pen) out.push([start, cut]);
      left = pen ? off : on;
      pen = !pen;
      start = cut;
    }
    left -= length - t;
    if (pen) out.push([start, b]);
  }
  return out;
}

// one dash piece: draw.line([a, b], width) — floats are (int)-truncated
Raster.prototype.dashSegment = function (a, b, ink, width) {
  const x0 = Math.trunc(a[0]), y0 = Math.trunc(a[1]);
  const x1 = Math.trunc(b[0]), y1 = Math.trunc(b[1]);
  if (width <= 1) {
    this.line(x0, y0, x1, y1, ink);
    this.point(x1, y1, ink);
  } else {
    this.wideLine(x0, y0, x1, y1, ink, width);
  }
};

// ImageDraw.rectangle(outline=...) width 1: full top/bottom rows, then
// vertical Bresenham runs that exclude their final pixel (C quirk)
Raster.prototype.rectOutline = function (x0, y0, x1, y1, ink) {
  this.hline(x0, y0, x1, ink);
  this.hline(x0, y1, x1, ink);
  this.line(x1, y0 + 1, x1, y1, ink);
  this.line(x0, y0 + 1, x0, y1, ink);
};

// --- the map-specific part: view transform + painter's order ---------------

function hexInk(hex) {
  return parseInt(hex.slice(1), 16);
}

// The view origin as integer world pixels (x0/y1 are snapped to multiples
// of mpp). Rounding happens in world-pixel space and the origin is
// subtracted afterwards, so rasterization is translation-invariant: the
// same feature lands on the same jagged pixels in every view (or cached
// tile) that contains it.
function viewOrigin(view) {
  return [Math.round(view.x0 / view.mpp), Math.round(view.y1 / view.mpp)];
}

function toPixels(flat, view) {   // mercator -> integer px, consecutive dedup
  const [ox, oy] = viewOrigin(view);
  const pts = [];
  let lx = null, ly = null;
  for (let k = 0; k < flat.length; k += 2) {
    const x = rint(flat[k] / view.mpp) - ox;
    const y = oy - rint(flat[k + 1] / view.mpp);
    if (x !== lx || y !== ly) { pts.push([x, y]); lx = x; ly = y; }
  }
  return pts;
}

// mercator -> integer world pixels (y down), consecutive dedup — the
// view-independent coordinates that anchored rasterization draws in
function toWorldPixels(flat, mpp) {
  const pts = [];
  let lx = null, ly = null;
  for (let k = 0; k < flat.length; k += 2) {
    const x = rint(flat[k] / mpp);
    const y = -rint(flat[k + 1] / mpp);
    if (x !== lx || y !== ly) { pts.push([x, y]); lx = x; ly = y; }
  }
  return pts;
}

if (typeof module !== "undefined") {
  module.exports = { Raster, toPixels, toWorldPixels, hexInk, rint, dashRuns,
                     viewOrigin };
}
