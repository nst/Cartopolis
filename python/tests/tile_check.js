// The executable statement of the tile invariance rule: composing a pane
// from independently rendered world-aligned 256px tiles must reproduce the
// directly rendered pane geometry pixel for pixel.
//   node tile_check.js <sitedir>
// Prints one "name mismatches" line per golden pane position and exits
// nonzero if any pane differs; test_golden.py runs it on the Bern fixture.
const fs = require("fs");
const path = require("path");
const JS = path.join(__dirname, "..", "..", "cartopolis");
const { paneView, filesFor, parseRoadChunk, parseTierChunk, parseBigFeature,
        renderGeometry, tileView, TILE,
        packOf, bigPackOf, packEntry } = require(path.join(JS, "client.js"));
const { viewOrigin } = require(path.join(JS, "raster.js"));

const DIR = process.argv[2];
const CFG = new Function(
  fs.readFileSync(path.join(DIR, "config.js"), "utf8") + "; return CFG;")();

const packCache = new Map();
function packBytes(p) {
  if (!packCache.has(p.name)) {
    const fp = path.join(DIR, "packs", p.name);
    packCache.set(p.name,
                  fs.existsSync(fp) ? new Uint8Array(fs.readFileSync(fp))
                                    : null);
  }
  const u8 = packCache.get(p.name);
  if (!u8) return null;
  const [off, len] = packEntry(u8, p.slot);
  return len ? u8.subarray(off, off + len) : null;
}

const cache = new Map();
function load(f) {
  if (!cache.has(f.name)) {
    const buf = packBytes(packOf(f));
    cache.set(f.name, !buf ? {} :
      f.kind === "road"
        ? parseRoadChunk(CFG, buf, f.gx, f.gy, f.cell)
        : parseTierChunk(CFG, buf, f.gx, f.gy, f.cell));
  }
  return cache.get(f.name);
}

function geometry(view, zoom) {     // gather chunks + bigs, render geometry
  const roadDatas = [], tierDatas = [];
  for (const f of filesFor(CFG, view, zoom)) {
    (f.kind === "road" ? roadDatas : tierDatas).push(load(f));
  }
  const extra = {};
  const refIds = new Set();
  for (const d of tierDatas) for (const n of d.refs || []) refIds.add(n);
  for (const n of refIds) {
    const buf = packBytes(bigPackOf(CFG.tierFile[zoom], n));
    if (buf) {
      const bf = parseBigFeature(CFG, buf);
      (extra[bf.key] = extra[bf.key] || []).push(bf.row);
    }
  }
  tierDatas.push(extra);
  return renderGeometry(CFG, view, roadDatas, tierDatas);
}

let bad = 0;
for (const [zoom, mpp] of CFG.zooms) {
  for (const [i, j] of [[0, 0], [1, 0], [0, 1]]) {
    const view = paneView(CFG, i, j, mpp);
    const pane = geometry(view, zoom);
    const [ox, oyUp] = viewOrigin(view);
    const oyd = -oyUp;                    // top edge, world pixels y-down
    const composed = new Int32Array(view.w * view.h);
    const tx0 = Math.floor(ox / TILE), tx1 = Math.floor((ox + view.w - 1) / TILE);
    const ty0 = Math.floor(oyd / TILE), ty1 = Math.floor((oyd + view.h - 1) / TILE);
    for (let ty = ty0; ty <= ty1; ty++) {
      for (let tx = tx0; tx <= tx1; tx++) {
        const t = geometry(tileView(mpp, tx, ty), zoom);
        const x0 = Math.max(0, tx * TILE - ox), x1 = Math.min(view.w, (tx + 1) * TILE - ox);
        const y0 = Math.max(0, ty * TILE - oyd), y1 = Math.min(view.h, (ty + 1) * TILE - oyd);
        for (let y = y0; y < y1; y++) {
          for (let x = x0; x < x1; x++) {
            composed[y * view.w + x] =
                t.px[(y + oyd - ty * TILE) * TILE + (x + ox - tx * TILE)];
          }
        }
      }
    }
    let n = 0;
    for (let k = 0; k < composed.length; k++) {
      if (composed[k] !== pane.px[k]) n++;
    }
    console.log(`z${zoom}_${i}_${j} ${n}`);
    if (n) bad++;
  }
}
process.exit(bad ? 1 : 0);
