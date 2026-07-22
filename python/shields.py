"""Tiny highway-shield sprites, drawn pixel by pixel like it's 1998.

Five kinds, keyed off the OSM ``ref`` tag:
  - interstate  ("I 90")  : blue body, red cap, white number
  - us-route    ("US 6")  : white shield, black outline, black number
  - swiss       ("A1")    : red plate, white rim, white number (Autobahn)
  - euro        ("E 25")  : green plate, white rim, white number (E-route)
  - generic     (anything): white box, black outline, black number

Numbers use a hand-drawn 3x5 pixel digit font so they stay legible at 17 px
and never get antialiased.
"""

from PIL import Image, ImageDraw

# 3x5 bitmap digits, 1 = lit pixel.
_DIGITS = {
    "0": ("111", "101", "101", "101", "111"),
    "1": ("010", "110", "010", "010", "111"),
    "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"),
    "4": ("101", "101", "111", "001", "001"),
    "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"),
    "7": ("111", "001", "010", "010", "010"),
    "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"),
    "A": ("010", "101", "111", "101", "101"),
    "E": ("111", "100", "111", "100", "111"),
}


def _draw_num(draw, x, y, text, color):
    for ch in text:
        glyph = _DIGITS.get(ch)
        if glyph is None:
            continue
        for row, bits in enumerate(glyph):
            for col, bit in enumerate(bits):
                if bit == "1":
                    draw.point((x + col, y + row), fill=color)
        x += 4


def _num_width(text):
    return len(text) * 4 - 1


def classify_ref(ref):
    """Return (kind, number) for an OSM ref value, or None if unusable."""
    ref = ref.strip().upper().replace("-", " ")
    if not ref:
        return None
    num = "".join(c for c in ref if c.isdigit())
    if not num or len(num) > 3:
        return None
    if ref.startswith("I"):
        return ("interstate", num)
    if ref.startswith("US"):
        return ("us", num)
    if ref.startswith("E"):  # European route: green plate
        return ("euro", "E" + num)
    if ref.startswith("A"):  # Swiss/European Autobahn: red plate
        return ("swiss", "A" + num)
    return ("generic", num)


def make_shield(ref):
    """Render ``ref`` as a small RGBA sprite (~17x17), or None."""
    kind_num = classify_ref(ref)
    if kind_num is None:
        return None
    kind, num = kind_num
    w = max(17, _num_width(num) + 10)
    h = 17
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    nx = (w - _num_width(num)) // 2

    if kind == "interstate":
        # Pentagon shield: white rim, red cap, blue body, white number.
        shape = [(1, 2), (w - 2, 2), (w - 2, 9), (w // 2, h - 2), (1, 9)]
        inner = [(2, 3), (w - 3, 3), (w - 3, 8), (w // 2, h - 3), (2, 8)]
        d.polygon(shape, fill="#FFFFFF")
        d.polygon(inner, fill="#0033CC")
        d.rectangle((2, 3, w - 3, 5), fill="#CC0000")
        _draw_num(d, nx, 7, num, "#FFFFFF")
    elif kind == "us":
        d.rectangle((1, 2, w - 2, h - 3), fill="#FFFFFF", outline="#000000")
        # Clip the top corners for a hint of the US shield silhouette.
        d.point((1, 2), fill=(0, 0, 0, 0))
        d.point((w - 2, 2), fill=(0, 0, 0, 0))
        _draw_num(d, nx, 6, num, "#000000")
    elif kind in ("swiss", "euro"):
        # Signage plate: white rim, colored body, white number — red for
        # Swiss Autobahnen, green for European routes.
        body = "#CC0000" if kind == "swiss" else "#009933"
        d.rectangle((1, 3, w - 2, h - 4), fill="#FFFFFF")
        d.rectangle((2, 4, w - 3, h - 5), fill=body)
        _draw_num(d, nx, 6, num, "#FFFFFF")
    else:
        d.rectangle((1, 3, w - 2, h - 4), fill="#FFFFFF", outline="#000000")
        _draw_num(d, nx, 6, num, "#000000")
    return img
