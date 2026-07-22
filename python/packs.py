#!/usr/bin/env python3
"""Consolidate a baked chunks/ directory into a few hundred .pack files.

The loose-chunk layout puts ~130k small files on disk for a country-scale
bake, which makes uploads slow and wastes inodes.  A pack groups the
chunks of one tier prefix over a 16x16 supercell of its grid (big
features: 1024 ids) into a single file with a fixed-size table of
contents, so the client can fetch any chunk with one HTTP Range request:

    "CTPK"  u8 version=1  u8 pad  u16le nslots
    nslots * (u32le offset, u32le len)      # len 0 = empty slot
    blobs

Grid slot = (gy mod 16) * 16 + (gx mod 16); pack coords are the floor
divisions.  Big-feature slot = id mod 1024, pack id = id div 1024.

Standalone use (packs an existing loose-chunk bake in place):

    python3 python/packs.py cartopolis
"""
import argparse
import os
import shutil
import struct

MAGIC = b"CTPK"
S = 16          # grid cells per pack side
SBIG = 1024     # big-feature ids per pack


def _slot_of(name):
    """chunk filename -> (packname, slot, nslots)"""
    parts = name[:-4].split("_")
    if parts[0] == "big":
        n = int(parts[2])
        return f"big_{parts[1]}_{n // SBIG}.pack", n % SBIG, SBIG
    gx, gy = int(parts[1]), int(parts[2])
    return (f"{parts[0]}_{gx // S}_{gy // S}.pack",
            (gy % S) * S + (gx % S), S * S)


def pack_chunks(outdir, remove=True, suffix=""):
    """Pack outdir/chunks<suffix> into outdir/packs<suffix>; optionally
    drop the chunks directory."""
    chunkdir = os.path.join(outdir, "chunks" + suffix)
    packdir = os.path.join(outdir, "packs" + suffix)
    os.makedirs(packdir, exist_ok=True)
    for f in os.listdir(packdir):
        os.remove(os.path.join(packdir, f))
    print("packing chunks...", flush=True)
    packs = {}
    for name in os.listdir(chunkdir):
        if name.endswith(".bin"):
            pname, slot, nslots = _slot_of(name)
            packs.setdefault(pname, (nslots, {}))[1][slot] = name
    total = 0
    for pname, (nslots, slots) in sorted(packs.items()):
        toc = bytearray(nslots * 8)
        blob = bytearray()
        base = 8 + nslots * 8
        for slot in sorted(slots):
            with open(os.path.join(chunkdir, slots[slot]), "rb") as f:
                b = f.read()
            struct.pack_into("<II", toc, slot * 8, base + len(blob), len(b))
            blob += b
        with open(os.path.join(packdir, pname), "wb") as f:
            f.write(MAGIC + bytes([1, 0]) + struct.pack("<H", nslots)
                    + toc + blob)
        total += base + len(blob)
    if remove:
        shutil.rmtree(chunkdir)
    print(f"packs: {sum(len(s[1]) for s in packs.values())} chunks -> "
          f"{len(packs)} packs, {total // 2 ** 20} MB")
    return len(packs)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("outdir", help="baked site directory holding chunks/")
    ap.add_argument("--keep-chunks", action="store_true",
                    help="keep the loose chunks/ directory after packing")
    ap.add_argument("--suffix", default="",
                    help="variant suffix (chunks_mini -> packs_mini)")
    args = ap.parse_args()
    pack_chunks(args.outdir, remove=not args.keep_chunks, suffix=args.suffix)
