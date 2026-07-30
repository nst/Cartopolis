"""Cartopolis shared library — style, OSM extraction, fonts and sprites.

Everything python/bake.py (the compiler) needs to turn a .pbf extract
into the static site: the STYLE dict, Web Mercator projection, pyrosm
layer loading, the bitmap-looking fonts the glyph atlases are rasterized
from, and the star sprite. The renderer itself is cartopolis/ — the JS
composition of the baked data is the one and only reference; committed
golden GIFs (python/tests) lock its output.
"""

import hashlib
import json
import math
import os
import shutil
import subprocess

import numpy as np
import shapely
from PIL import Image, ImageDraw, ImageFont

from shields import make_shield

# ---------------------------------------------------------------------------
# Style — every magic color/width lives here, pre-snapped to the web-safe
# palette (all channels in {00,33,66,99,CC,FF}).
# ---------------------------------------------------------------------------
STYLE = {
    "land": "#FFFFCC",
    "water": "#99CCFF",
    "park": "#CCFFCC",
    "building": "#CCCC99",
    "building_mpp": 3,  # buildings only at street/building-level zooms
    "rail": "#666666",  # base line; white dashes on top give the classic look
    "rail_mpp": 100,
    "path": "#996633",  # hiking/foot paths: brown dashes at the deepest zooms
    "path_mpp": 3,
    "airport": "#CCCCCC",
    "airport_mpp": 200,
    "border": "#000000",
    "label": "#000000",
    "halo": "#FFFFFF",
    "marker": "#FF0000",
    "marker_outline": "#000000",
    "chrome": "#000000",
    # class: (casing color, casing width, fill color, fill width, max m/px shown)
    "roads": {
        "motorway": ("#000000", 5, "#3366CC", 3, 9e9),
        "primary": ("#000000", 5, "#CC3333", 3, 9e9),
        "secondary": ("#999999", 4, "#FFFF99", 2, 160),
        "local": ("#999999", 3, "#FFFFFF", 1, 60),
        "service": ("#999999", 3, "#FFFFFF", 1, 6),
    },
    # class: max m/px at which street labels of that class appear
    "label_mpp": {"motorway": 60, "primary": 60, "secondary": 55, "local": 10,
                  "service": 2},
    # place rank (city=0 .. hamlet=3): (font px, bold) — cities big and bold
    "place_fonts": {0: (13, True), 1: (12, True), 2: (11, False), 3: (11, False)},
    # place rank: max m/px at which the name appears (cities/towns: always)
    "place_mpp": {0: 9e9, 1: 9e9, 2: 100, 3: 30},
    # named-feature layers: italic serif area names, point landmarks
    "water_label": "#3366CC",
    "green_label": "#336633",
    "area_label_px2": 2500,  # min on-screen polygon area (px^2) for a name
    "station_mpp": 25,
    "peak_mpp": 100,
    "poi_mpp": 3,
    "urban": "#FFFF99",      # built-up area tint under everything
    "urban_mpp": 400,
    "river": "#3399CC",      # rivers/canals 2px, streams 1px
    "river_mpp": 200,
    "stream_mpp": 6,
    "river_label_mpp": 25,
    "boundary": "#999999",   # dashed admin borders; cantons only when closer
    "canton_mpp": 800,
    "ferry": "#336699",      # dashed ferry routes across the lakes
    "ferry_mpp": 200,
}

# Fixed discrete zoom scale table, index = --zoom, value = mercator meters/px.
SCALES = [3200, 1600, 800, 400, 200, 100, 50, 25, 12, 6, 3, 1.5]

# Big extracts are pre-cropped to windows snapped to this lon/lat grid, so
# nearby views share cached crop files.
CROP_GRID = 0.25

HIGHWAY_CLASS = {
    "motorway": "motorway", "motorway_link": "motorway",
    "trunk": "primary", "trunk_link": "primary",
    "primary": "primary", "primary_link": "primary",
    "secondary": "secondary", "secondary_link": "secondary",
    "tertiary": "secondary", "tertiary_link": "secondary",
    "residential": "local", "unclassified": "local", "living_street": "local",
    "service": "service",
}

# The pane copyright line(s), stacked bottom-right when more than one.
# OpenStreetMap attribution lives on the page footer, the print sheet
# and the blog — the owner keeps the pane chrome to the single credit.
NOTES = ("(C)2026 Cartopolis",)

R = 6378137.0  # Web Mercator sphere radius


def merc(lon, lat):
    return (R * math.radians(lon),
            R * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)))


def unmerc(x, y):
    return (math.degrees(x / R),
            math.degrees(2 * math.atan(math.exp(y / R)) - math.pi / 2))


def project(geom):
    """EPSG:4326 shapely geometry -> EPSG:3857."""
    def f(pts):
        x = R * np.radians(pts[:, 0])
        y = R * np.log(np.tan(np.pi / 4 + np.radians(pts[:, 1]) / 2))
        return np.column_stack((x, y))
    return shapely.transform(geom, f)


# ---------------------------------------------------------------------------
# Data loading. layers = {"water": [poly], "green": [poly], "buildings": [poly],
#   "airports": [poly], "rail": [line], "paths": [line],
#   "roads": [(class, name, ref, linestring)], "places": [(rank, name, point)]}
# All geometries are projected to mercator; buildings and paths only when
# requested (they are numerous and only drawn at the deepest zooms).
# ---------------------------------------------------------------------------

LAYER_KEYS = ("water", "green", "buildings", "airports", "rail", "paths",
              "roads", "places", "water_names", "green_names", "stations",
              "peaks", "pois", "urban", "rivers", "borders", "ferries",
              "tunnels")


def empty_layers():
    return {k: [] for k in LAYER_KEYS}

def _flatten(geom, kinds):
    """Explode multi-geometries and project the parts to mercator."""
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type in kinds:
        return [project(geom)]
    if geom.geom_type.startswith("Multi") or geom.geom_type == "GeometryCollection":
        out = []
        for g in geom.geoms:
            out.extend(_flatten(g, kinds))
        return out
    return []


def _clean(val):
    return val if isinstance(val, str) and val else None


PLACE_FILTER = {"place": ["city", "town", "village", "hamlet", "suburb"]}
PLACE_RANK = {"city": 0, "town": 1, "village": 2, "suburb": 3, "hamlet": 3}
POI_FILTER = {"amenity": ["place_of_worship", "school", "hospital",
                          "townhall", "museum"]}
URBAN_KINDS = {"residential", "commercial", "industrial", "retail"}

# Street-type abbreviations, applied to the label only — MapQuest fit more
# names on the pane the same way.
ABBREV = (("Avenue ", "Av. "), ("Boulevard ", "Bd "), ("Chemin ", "Ch. "),
          ("Impasse ", "Imp. "), ("Passage ", "Pass. "),
          ("Promenade ", "Prom. "), ("Route ", "Rte "), ("Ruelle ", "Rle "),
          ("Sentier ", "Sent. "))


def abbrev(name):
    for long, short in ABBREV:
        if name.startswith(long):
            return short + name[len(long):]
    return name


def _row_name(name, tags):
    """A row's name, from the 'name' column or the raw tags JSON blob."""
    if isinstance(name, str) and name:
        return _clean(name)
    if isinstance(tags, str):
        return _clean(json.loads(tags).get("name"))
    return None


def _cols(gdf, *names):
    """zip(geometry, *columns); columns the frame lacks come back as Nones."""
    return zip(gdf.geometry,
               *((gdf[n] if n in gdf else [None] * len(gdf)) for n in names))


def _area_name(name, tags, geom):
    """(name, [merc points], merc area) for a named polygon, else None.
    Very large polygons (big lakes) get up to 3 label points spread along
    them — period maps repeated 'San Francisco Bay' across the water."""
    name = _row_name(name, tags)
    if not name or geom is None or geom.is_empty \
            or "Polygon" not in geom.geom_type:
        return None
    m = project(geom)
    pts = []
    minx, miny, maxx, maxy = m.bounds
    if m.area > 5e6 and maxx > minx:
        for f0, f1 in ((0, 1 / 3), (1 / 3, 2 / 3), (2 / 3, 1)):
            part = shapely.clip_by_rect(m, minx + f0 * (maxx - minx), miny,
                                        minx + f1 * (maxx - minx), maxy)
            if not part.is_empty and part.area > m.area / 6:
                pts.append(part.representative_point())
    if not pts:
        pts = [m.representative_point()]
    return (name, pts, m.area)


def _point_of(geom):
    return geom if geom.geom_type == "Point" else geom.representative_point()


def _place_rows(places):
    """Place-node GeoDataFrame -> [(rank, name, lon/lat Point)]."""
    rows = []
    if places is None or len(places) == 0 or "place" not in places:
        return rows
    for geom, kind, name, tags in _cols(places, "place", "name", "tags"):
        name = _row_name(name, tags)
        if name and geom is not None and geom.geom_type == "Point":
            rows.append((PLACE_RANK.get(kind, 3), name, geom))
    return rows


def _road_rows(gdf):
    """-> (roads, tunnels). Tunnel segments leave the road list — they are
    drawn as dashes and never labeled."""
    roads, tunnels = [], []
    if gdf is None or len(gdf) == 0:
        return roads, tunnels
    for geom, hw, name, ref, tun in _cols(gdf, "highway", "name", "ref",
                                          "tunnel"):
        cls = HIGHWAY_CLASS.get(hw if isinstance(hw, str) else "")
        if cls is None:
            continue
        if isinstance(tun, str) and tun not in ("no", "building_passage"):
            for line in _flatten(geom, ("LineString",)):
                tunnels.append((cls, line))
            continue
        ref = _clean(ref)
        if ref:
            ref = ref.split(";")[0]
        for line in _flatten(geom, ("LineString",)):
            roads.append((cls, _clean(name), ref, line))
    return roads, tunnels


# Per-layer row processing, shared by the load_pyrosm_* entry points.

def _add_lines(layers, key, gdf):
    if gdf is not None:
        for geom in gdf.geometry:
            layers[key] += _flatten(geom, ("LineString",))


def _add_polys(layers, key, gdf):
    if gdf is not None:
        for geom in gdf.geometry:
            layers[key] += _flatten(geom, ("Polygon",))


def _add_area(layers, poly_key, name_key, geom, name, tags):
    """One named polygon -> flat fill + italic area name (lakes, forests)."""
    layers[poly_key] += _flatten(geom, ("Polygon",))
    an = _area_name(name, tags, geom)
    if an:
        layers[name_key].append(an)


def _add_rivers(layers, gdf):
    if gdf is None or "waterway" not in gdf:
        return
    for geom, kind, name, tags in _cols(gdf, "waterway", "name", "tags"):
        big = kind in ("river", "canal")
        name = _row_name(name, tags) if big else None
        for line in _flatten(geom, ("LineString",)):
            layers["rivers"].append((big, name, line))


def _add_borders(layers, gdf):
    if gdf is None:
        return
    for geom, lvl, tags in _cols(gdf, "admin_level", "tags"):
        try:
            if lvl is None and isinstance(tags, str):
                lvl = json.loads(tags).get("admin_level")
            lvl = int(float(lvl))
        except (TypeError, ValueError):
            continue
        if lvl <= 4:
            for line in _flatten(geom, ("LineString",)):
                layers["borders"].append((lvl, line))


def _add_stations(layers, gdf):
    if gdf is None or len(gdf) == 0:
        return
    if "station" in gdf:  # metro stops would swamp the towns they serve
        gdf = gdf[~gdf["station"].isin(("subway", "light_rail"))]
    for geom, name, tags in _cols(gdf, "name", "tags"):
        name = _row_name(name, tags)
        if name and geom is not None and not geom.is_empty:
            layers["stations"].append((name, project(_point_of(geom))))


def _add_pois(layers, gdf):
    if gdf is None or "amenity" not in gdf:
        return
    for geom, kind, name, tags in _cols(gdf, "amenity", "name", "tags"):
        name = _row_name(name, tags)
        if name and geom is not None and not geom.is_empty:
            layers["pois"].append((kind, name, project(_point_of(geom))))


def _add_places(layers, gdf):
    for rank, name, pt in _place_rows(gdf):
        layers["places"].append((rank, name, project(pt)))


def _maybe_crop(pbf_path, bbox):
    """Pre-crop big extracts with osmium so pyrosm doesn't parse the country.

    The crop window is snapped outward to the CROP_GRID and cached next to
    the source extract, so nearby views reuse the same small file. Without
    osmium (or for small extracts) the original file is used directly.
    """
    if os.path.getsize(pbf_path) < 50 * 2 ** 20 or shutil.which("osmium") is None:
        return pbf_path
    grid = CROP_GRID
    b = (math.floor(bbox[0] / grid) * grid, math.floor(bbox[1] / grid) * grid,
         math.ceil(bbox[2] / grid) * grid, math.ceil(bbox[3] / grid) * grid)
    if (b[2] - b[0]) * (b[3] - b[1]) > 4.0:
        return pbf_path  # zoomed way out: the "crop" would be the whole file
    src = os.path.abspath(pbf_path)
    key = hashlib.md5(
        f"{src}:{os.path.getmtime(src)}:{b}:smart".encode()).hexdigest()[:16]
    out = os.path.join(os.path.dirname(src), "cache", "pbf", key + ".osm.pbf")
    if not os.path.exists(out):
        # Parallel bake workers may want the same cell: write via tmp +
        # atomic rename, so no reader ever sees a half-written extract.
        os.makedirs(os.path.dirname(out), exist_ok=True)
        print(f"cropping {os.path.basename(src)} to {b} "
              "(one-time, cached)...")
        # keep the .osm.pbf suffix: osmium sniffs the format from it
        tmp = out[:-len(".osm.pbf")] + f".tmp{os.getpid()}.osm.pbf"
        subprocess.run(
            ["osmium", "extract", "--overwrite", "--strategy",
             "smart", "-b", ",".join(f"{v:.4f}" for v in b),
             "-o", tmp, src],
            check=True, capture_output=True)
        os.replace(tmp, out)
    return out


def load_pyrosm_buildings(pbf_path, bbox):
    """Just the building footprints — separate because they are only wanted
    at the deepest zooms and are expensive to parse."""
    from pyrosm import OSM

    # complete_relations: a courtyard building crossing the view edge would
    # otherwise assemble from partial rings (the smart-strategy crop already
    # carries the out-of-box member ways).
    osm = OSM(_maybe_crop(pbf_path, bbox), bounding_box=list(bbox),
              complete_relations=True)
    bldgs = osm.get_buildings()
    out = []
    if bldgs is not None:
        for geom in bldgs.geometry:
            out += _flatten(geom, ("Polygon",))
    return out


def load_pyrosm_paths(pbf_path, bbox):
    """Hiking/foot paths — separate because they are numerous and only
    wanted at the deepest zooms."""
    from pyrosm import OSM

    osm = OSM(_maybe_crop(pbf_path, bbox), bounding_box=list(bbox))
    try:
        g = osm.get_data_by_custom_criteria(
            custom_filter={"highway": ["path", "footway", "steps", "track"]},
            keep_nodes=False, keep_ways=True, keep_relations=False)
    except Exception:
        return []
    out = []
    if g is not None:
        for geom in g.geometry:
            out += _flatten(geom, ("LineString",))
    return out


def load_pyrosm(pbf_path, bbox, want_buildings=False, want_paths=False):
    from pyrosm import OSM

    # complete_relations: big multipolygons (e.g. Lake Geneva) extend far
    # beyond the view bbox and would otherwise come back unassembled.
    osm = OSM(_maybe_crop(pbf_path, bbox), bounding_box=list(bbox),
              complete_relations=True)
    layers = empty_layers()

    layers["roads"], layers["tunnels"] = _road_rows(
        osm.get_network(network_type="driving"))

    if want_buildings:
        layers["buildings"] = load_pyrosm_buildings(pbf_path, bbox)
    if want_paths:
        layers["paths"] = load_pyrosm_paths(pbf_path, bbox)

    def custom(cfilter, **kw):
        try:
            return osm.get_data_by_custom_criteria(custom_filter=cfilter, **kw)
        except Exception:
            return None

    _add_lines(layers, "rail", custom({"railway": ["rail"]},
               keep_nodes=False, keep_ways=True, keep_relations=False))
    _add_polys(layers, "airports", custom({"aeroway": ["aerodrome"]},
               keep_nodes=False, keep_ways=True, keep_relations=True))

    natural = osm.get_natural()
    if natural is not None and len(natural):
        for geom, kind, name, tags in _cols(natural, "natural", "name", "tags"):
            if kind == "water":
                _add_area(layers, "water", "water_names", geom, name, tags)
            elif kind == "wood":
                _add_area(layers, "green", "green_names", geom, name, tags)
            elif kind == "peak" and geom.geom_type == "Point":
                n = _row_name(name, tags)
                if n:
                    t = json.loads(tags) if isinstance(tags, str) else {}
                    layers["peaks"].append((n, t.get("ele"), project(geom)))

    landuse = osm.get_landuse()
    if landuse is not None and len(landuse):
        green = {"forest", "grass", "meadow", "recreation_ground", "village_green"}
        for geom, kind, name, tags in _cols(landuse, "landuse", "name", "tags"):
            if kind in green:
                _add_area(layers, "green", "green_names", geom, name, tags)
            elif kind in ("reservoir", "basin"):
                _add_area(layers, "water", "water_names", geom, name, tags)
            elif kind in URBAN_KINDS:
                layers["urban"] += _flatten(geom, ("Polygon",))

    _add_rivers(layers, custom({"waterway": ["river", "canal", "stream"]},
                keep_nodes=False, keep_ways=True, keep_relations=False))
    _add_borders(layers, custom({"boundary": ["administrative"]},
                 keep_nodes=False, keep_ways=True, keep_relations=False))
    _add_lines(layers, "ferries", custom({"route": ["ferry"]},
               keep_nodes=False, keep_ways=True, keep_relations=False))
    _add_stations(layers, custom({"railway": ["station", "halt"]},
                  keep_nodes=True, keep_ways=True, keep_relations=False))
    _add_pois(layers, custom(POI_FILTER,
              keep_nodes=True, keep_ways=True, keep_relations=False))
    _add_places(layers, custom(PLACE_FILTER,
                keep_nodes=True, keep_ways=False, keep_relations=False))
    return layers


# ---------------------------------------------------------------------------
# Fonts and the star sprite (rasterized into the baked data)
# ---------------------------------------------------------------------------

_FONT_CACHE = {}


def load_font(size=11, bold=False, italic=False):
    """A small bitmap-looking font. Tahoma / MS Sans Serif binarize cleanly
    at tiny sizes (uniform stems, straight baselines) where Arial goes lumpy
    — and MS Sans Serif is what MapQuest actually used. Italic serif is for
    water and park names, like the period maps."""
    if (size, bold, italic) not in _FONT_CACHE:
        _FONT_CACHE[(size, bold, italic)] = _load_font(size, bold, italic)
    return _FONT_CACHE[(size, bold, italic)]


def _load_font(size, bold, italic):
    if italic:
        paths = (
            "/System/Library/Fonts/Supplemental/Times New Roman Italic.ttf",
            "/System/Library/Fonts/Supplemental/Georgia Italic.ttf",
            "/usr/share/fonts/truetype/msttcorefonts/Times_New_Roman_Italic.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf",
            "C:/Windows/Fonts/timesi.ttf")
    else:
        paths = (
            ("/System/Library/Fonts/Supplemental/Tahoma Bold.ttf",
             "/System/Library/Fonts/Supplemental/Verdana Bold.ttf",
             "/usr/share/fonts/truetype/msttcorefonts/Verdana_Bold.ttf",
             "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
             "C:/Windows/Fonts/tahomabd.ttf",
             "C:/Windows/Fonts/arialbd.ttf") if bold else
            ("/System/Library/Fonts/Supplemental/Microsoft Sans Serif.ttf",
             "/System/Library/Fonts/Supplemental/Tahoma.ttf",
             "/usr/share/fonts/truetype/msttcorefonts/Verdana.ttf",
             "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
             "C:/Windows/Fonts/micross.ttf",
             "C:/Windows/Fonts/arial.ttf"))
    for path in paths:
        try:
            # BASIC layout, always: raqm shaping would make glyph rasters
            # depend on which Pillow build is installed, and the simple
            # advance model is what the client-side glyph atlas typesets.
            return ImageFont.truetype(path, size,
                                      layout_engine=ImageFont.Layout.BASIC)
        except OSError:
            continue
    return ImageFont.load_default()


POI_LETTER = {"hospital": "H", "school": "S", "museum": "M", "townhall": "T"}


def draw_star(draw, cx, cy, r_out=8, r_in=3):
    pts = []
    for i in range(10):
        r = r_out if i % 2 == 0 else r_in
        a = -math.pi / 2 + i * math.pi / 5
        pts.append((int(round(cx + r * math.cos(a))),
                    int(round(cy + r * math.sin(a)))))
    draw.polygon(pts, fill=STYLE["marker"], outline=STYLE["marker_outline"])
