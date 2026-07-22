// Render every golden pane of a baked site with the committed JS renderer
// — the reference renderer of the project.
//   node golden_render.js <sitedir> <outdir>
// Writes jsout_z{zoom}_{i}_{j}.gif for every golden position plus the
// star pane; test_golden.py diffs them against the committed goldens,
// and make_goldens.py uses it to mint those goldens.
const fs = require("fs");
const path = require("path");
const JS = path.join(__dirname, "..", "..", "cartopolis");
const { paneView, filesFor, parseRoadChunk, parseTierChunk,
        parseBigFeature, renderPane, toIndexed, scale2x,
        packOf, bigPackOf, packEntry } = require(path.join(JS, "client.js"));
const { encodeGIF } = require(path.join(JS, "gifenc.js"));

const DIR = process.argv[2], OUT = process.argv[3] || DIR;
const CFG = new Function(
  fs.readFileSync(path.join(DIR, "config.js"), "utf8") + "; return CFG;")();
const COMMON = {
  ...JSON.parse(fs.readFileSync(path.join(DIR, "labels_common.json"), "utf8")),
  ...JSON.parse(fs.readFileSync(path.join(DIR, "strings.json"), "utf8")),
};

const packCache = new Map();
function packBytes(p) {           // one chunk's raw bytes out of its pack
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

function pane(zoom, mpp, i, j, star, out) {
  const view = paneView(CFG, i, j, mpp);
  const files = filesFor(CFG, view, zoom);
  const roadDatas = [], tierDatas = [];
  for (const f of files) {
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
  const raster = renderPane(CFG, view, roadDatas, tierDatas, COMMON, star);
  const gif = encodeGIF(view.w * 2, view.h * 2,
                        scale2x(toIndexed(raster), view.w, view.h));
  fs.writeFileSync(path.join(OUT, out), Buffer.from(gif));
}

for (const [zoom, mpp] of CFG.zooms) {
  for (const [i, j] of [[0, 0], [1, 0], [0, 1]]) {
    pane(zoom, mpp, i, j, null, `jsout_z${zoom}_${i}_${j}.gif`);
  }
}
const [zoom, mpp] = CFG.zooms.find(z => z[0] === 8);
pane(zoom, mpp, 0, 0, [CFG.cx, CFG.cy], "jsout_star.gif");
console.log("rendered");
