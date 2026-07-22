# Cartopolis — a late-90s web map, compiled from OSM

## High-level goal

Render real OSM data as a **GIF map that reads as a period-correct late-1990s
web map, primarily inspired by MapQuest**: web-safe palette, no antialiasing,
jagged 1px roads with casings, bitmap-font labels with white halos, highway
shields, scale bar, copyright line, and a red star marker. This is a
reconstruction of the era's visible constraints, not an emulation of any
product's actual software — say so when documenting fidelity.

Authenticity comes from reproducing the primitive pipeline, not from styling
modern tiles. Prefer minimal code, verified visual output, no heavy
dependencies beyond Pillow + shapely + pyrosm.

**Identity: one product, one renderer.**
The product is the static client-side site in `cartopolis/`: `python/bake.py`
is the compiler (`.pbf` → packs + indexes + page),
`raster.js`/`client.js`/`gifenc.js` are the renderer — the project's
single reference implementation. `python/cartopolis.py` is the compiler's
shared library (extraction, style, fonts, sprites). The rendering
reference is the committed golden GIFs in `python/tests/goldens/`,
rendered by the JS itself from a committed baked fixture (regenerate
deliberately with `python/tests/make_goldens.py`, then eyeball the diffs).

## Constraints & non-goals

- Output: GIF, 216-color web-safe palette, **no dithering** (flat fills, banding is
  authentic; Floyd-Steinberg is not).
- **No antialiasing anywhere.** Use `PIL.ImageDraw` default (aliased) primitives.
  Round all coordinates to integer pixels before drawing so parallel streets snap to
  the same jagged grid.
- Canvas: default 350×410 px map pane (configurable), 1px solid border.
- Fixed discrete zoom levels (e.g. 10 scales), no smooth zoom.
- Non-goals: label collision perfection, routing.
- Client-side rendering from static files is the delivery mechanism. What
  matters is the period-correct visual result and the ability to save or
  export the map as a GIF (or PNG).

## Data

- Input: a Geofabrik `.pbf` extract path + bbox, via `pyrosm` (offline).
- Layers to extract: water polygons, parks/green polygons, roads with `highway=*`
  tags, place/road names, `ref` tags for shields.
- Project to Web Mercator (EPSG:3857). Simplify geometry aggressively:
  `shapely.simplify(tolerance ≈ 10–20 m)` scaled with zoom — curves should look like
  5-vertex polylines.

## Rendering pipeline (painter's order)

1. Background: pale cream land fill (`#FFFFCC`-family, snapped to web-safe).
2. Water polygons: flat pale blue. Parks: flat green.
3. Road casings then fills, by class:
   - motorway/interstate: blue or red fill, 3px, 1px black casing
   - trunk/primary: red or bold yellow fill w/ black casing
   - secondary/tertiary: light gray/yellow
   - residential/local: plain white or light gray 1px lines
4. Highway shields: pre-draw tiny sprites (≈17×17 px) — interstate (blue body, red
   cap, white number) and US-route (white shield, black number) — blit at polyline
   midpoints using the `ref` tag. Deduplicate so a road gets at most 1–2 shields.
5. Labels: bitmap-style font at 8–10px (a `.pil` bitmap font, or unhinted small
   TTF like Tahoma/Arial rendered without antialiasing — use
   `ImageDraw.text` with a bitmap font or `fontmode "1"`). Halo technique: draw the
   text in white at all 8 neighboring offsets (solid halo, no diagonal
   gaps), then once in black on top.
   Street labels placed along the longest straight-ish segment (horizontal text is
   fine and period-correct; angled text optional stretch goal).
6. Marker: red/white star at the query point.
7. Chrome: scale bar bottom-left (miles + km), "©2026 Cartopolis" bottom-right,
   1px border around the pane.
8. Quantize: `img.quantize(colors from web-safe 216 palette, dither=Image.Dither.NONE)`
   → save GIF.

## Deliverables

1. `python/bake.py` — the compiler:
   `python3 python/bake.py --pbf data.pbf --bbox … --center lat,lon --outdir cartopolis`
   (streaming per 0.25° cell; emits packs, label/gazetteer indexes, config).
2. `cartopolis/` — the product: committed page sources (`index.html`, `raster.js`,
   `client.js`, `gifenc.js`) next to gitignored baked data.
3. `python/cartopolis.py` + `python/shields.py` — shared library:
   extraction, style, fonts, sprites.
4. `python/tests/` — hermetic suite on committed fixtures; the
   load-bearing test byte-compares the JS renderer's output against the
   committed golden GIFs.
5. `README.md` — the single project document: pitch, screenshot,
   authenticity rules, architecture, development, deployment.

## Acceptance checks (verify, don't assume)

- Open the GIF and confirm: palette ≤ 216 colors, `P` mode, no dithering artifacts.
- Zoom into pixels: road edges are hard-aliased, labels have clean 1px white halos.
- Roads visibly simplified (no smooth curves).
- Shields render with legible numbers at 17px.
- `python3 -m pytest python/tests -q` passes — especially the golden test —
  after any change to the renderer, the pack format, or the label model.
  After an intentional visual change, regenerate the goldens with
  `python/tests/make_goldens.py` and eyeball them before committing.
- Keep total code small and readable; prefer deleting features over adding
  configuration.

## Style notes

- Python 3.11+, stdlib + Pillow + shapely + pyrosm only.
- No classes unless they pay for themselves; flat functions, explicit painter's-order
  main loop.
- Every magic color/width in one `STYLE` dict at the top, values pre-snapped to
  web-safe hex.