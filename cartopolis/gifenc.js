// Minimal GIF89a encoder: one frame, 256-entry global color table (the
// web-safe 216 cube + black padding), no dithering, standard LZW.
"use strict";

// palette index for a web-safe color: r,g,b each in {0,51,..,255}
function websafeIndex(r, g, b) {
  return (r / 51) * 36 + (g / 51) * 6 + b / 51;
}

function websafePalette() {          // 256 * 3 bytes
  const p = new Uint8Array(768);
  let k = 0;
  for (let r = 0; r < 6; r++) {
    for (let g = 0; g < 6; g++) {
      for (let b = 0; b < 6; b++) {
        p[k++] = r * 51; p[k++] = g * 51; p[k++] = b * 51;
      }
    }
  }
  return p;                          // entries 216..255 stay black
}

function encodeGIF(w, h, indexed) {  // indexed: Uint8Array of palette indices
  // growable byte buffer: a plain array of numbers costs ~10x the memory,
  // which matters for poster-size (&w=/&h=) exports
  let out = new Uint8Array(1 << 16), len = 0;
  const push = b => {
    if (len === out.length) {
      const n = new Uint8Array(out.length * 2);
      n.set(out);
      out = n;
    }
    out[len++] = b & 255;
  };
  const push16 = v => { push(v); push(v >> 8); };

  for (const c of "GIF89a") push(c.charCodeAt(0));
  push16(w); push16(h);
  push(0xF7);                        // GCT present, 8-bit color, 256 entries
  push(0);                           // background color index
  push(0);                           // aspect ratio
  for (const b of websafePalette()) push(b);

  push(0x2C);                        // image descriptor
  push16(0); push16(0); push16(w); push16(h);
  push(0);                           // no local color table

  const minCode = 8;
  push(minCode);
  const CLEAR = 1 << minCode, EOI = CLEAR + 1;

  // LZW with sub-block emission (logic mirrors omggif's battle-tested writer)
  let cur = 0, curBits = 0;
  const blocks = [];
  let block = [];
  const emitByte = b => {
    block.push(b);
    if (block.length === 255) { blocks.push(block); block = []; }
  };
  let codeSize = minCode + 1;
  const emit = code => {
    cur |= code << curBits;
    curBits += codeSize;
    while (curBits >= 8) { emitByte(cur & 255); cur >>= 8; curBits -= 8; }
  };

  let table = new Map();
  let next = EOI + 1;
  emit(CLEAR);
  let prefix = indexed[0];
  for (let i = 1; i < indexed.length; i++) {
    const c = indexed[i];
    const key = (prefix << 8) | c;
    const hit = table.get(key);
    if (hit !== undefined) {
      prefix = hit;
    } else {
      emit(prefix);
      if (next >= 4096) {
        emit(CLEAR);
        table = new Map();
        next = EOI + 1;
        codeSize = minCode + 1;
      } else {
        if (next >= (1 << codeSize)) codeSize++;
        table.set(key, next++);
      }
      prefix = c;
    }
  }
  emit(prefix);
  emit(EOI);
  if (curBits > 0) emitByte(cur & 255);
  if (block.length) blocks.push(block);

  for (const bl of blocks) { push(bl.length); for (const b of bl) push(b); }
  push(0);                           // block terminator
  push(0x3B);                        // trailer
  return out.subarray(0, len);
}

if (typeof module !== "undefined") {
  module.exports = { encodeGIF, websafeIndex };
}
