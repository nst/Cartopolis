#!/bin/sh
set -e

PBF=/data/extract.pbf
OUTDIR=/app/output
CACHE=/data/cache
mkdir -p "$OUTDIR" "$CACHE"

# BBOX/CENTER unset -> use the whole extract (its own header bbox)
if [ -z "$BBOX" ] || [ -z "$CENTER" ]; then
    BOX=$(osmium fileinfo -e -g header.boxes "$PBF" | tr -d '()')
    MINLON=$(echo "$BOX" | cut -d, -f1)
    MINLAT=$(echo "$BOX" | cut -d, -f2)
    MAXLON=$(echo "$BOX" | cut -d, -f3)
    MAXLAT=$(echo "$BOX" | cut -d, -f4)
    : "${BBOX:=$MINLON,$MINLAT,$MAXLON,$MAXLAT}"
    : "${CENTER:=$(python3 -c "print(f'{($MINLAT+$MAXLAT)/2},{($MINLON+$MAXLON)/2}')")}"
    echo "BBOX/CENTER not set, using extract's own extent: $BBOX / $CENTER"
fi

if [ "$FORCE_REBAKE" = "1" ] || [ ! -f "$OUTDIR/config.js" ]; then
    # Prepare the extract for a memory-capped container. osmium's `smart`
    # strategy sizes its node-id sets by the planet's id range rather than by
    # the file, so each cell crop bake.py runs costs ~4 GB and a stock 8 GB
    # Docker VM gets its osmium SIGKILLed. Two cached one-time passes fix it:
    #   1. crop to --bbox, snapped out to bake.py's 0.25 deg cell grid (README:
    #      "for a custom area you can pre-crop with osmium extract"); snapping
    #      outward keeps the features whose cells overhang --bbox
    #   2. renumber, collapsing ids to a dense range -- bake.py's own per-cell
    #      crops then cost near-nothing instead of ~4 GB each
    PREPPED="$CACHE/prepped-$(echo "$BBOX" | tr ',' '_').osm.pbf"
    if [ ! -f "$PREPPED" ]; then
        GRID=$(python3 -c "
import math
g = 0.25
b = [float(v) for v in '$BBOX'.split(',')]
print('%.4f,%.4f,%.4f,%.4f' % (math.floor(b[0] / g) * g, math.floor(b[1] / g) * g,
                               math.ceil(b[2] / g) * g, math.ceil(b[3] / g) * g))")
        echo "preparing extract for $GRID (one-time, cached)..."
        osmium extract --overwrite --strategy smart -b "$GRID" \
            -o "$CACHE/area.tmp.osm.pbf" "$PBF"
        osmium renumber --overwrite -o "$CACHE/rn.tmp.osm.pbf" \
            "$CACHE/area.tmp.osm.pbf"
        rm -f "$CACHE/area.tmp.osm.pbf"
        mv "$CACHE/rn.tmp.osm.pbf" "$PREPPED"   # atomic: no half file looks done
    fi
    python3 python/bake.py --pbf "$PREPPED" --bbox "$BBOX" --center "$CENTER" \
        --name "${NAME:-}" --outdir "$OUTDIR"
else
    echo "found existing bake in $OUTDIR, skipping (set FORCE_REBAKE=1 to redo)"
fi

exec python3 -m http.server 8098 --directory "$OUTDIR"
