"""The load-bearing invariants of the JS renderer — the project's one and
only renderer.

test_renderer_matches_goldens renders the committed baked Bern fixture
(data/bern_site) with the committed cartopolis/ sources under node and asserts
byte-identical GIFs against the committed goldens — hermetic, because the
glyph atlases ship inside the fixture. test_bake_and_render pushes the
fixture through the real bake pipeline on THIS machine (whose fonts may
differ from the goldens') and checks the visual charter on the result.

Regenerate goldens with make_goldens.py after an intentional change, and
eyeball the diffs before committing.
"""

import os
import shutil
import subprocess
import sys

import pytest
from PIL import Image

HERE = os.path.dirname(__file__)
ROOT = os.path.dirname(os.path.dirname(HERE))
SITE = os.path.join(HERE, "data", "bern_site")
GOLD = os.path.join(HERE, "goldens")
NODE = shutil.which("node")

NAMES = [f"z{z}_{i}_{j}" for z in range(2, 12)
         for i, j in ((0, 0), (1, 0), (0, 1))] + ["star"]


def assert_charter_gif(im, size=(700, 820)):
    """Web-safe P-mode GIF, flat fills (no dithering speckle)."""
    assert im.format == "GIF"
    assert im.mode == "P"
    assert im.size == size
    pal = im.getpalette()
    used = {idx for _, idx in im.getcolors(256)}
    assert len(used) <= 216
    assert all(v % 51 == 0 for i in used for v in pal[3 * i:3 * i + 3])
    assert len(used) < 40


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_renderer_matches_goldens(tmp_path):
    subprocess.run(
        [NODE, os.path.join(HERE, "golden_render.js"), SITE, str(tmp_path)],
        check=True, capture_output=True)
    for name in NAMES:
        got = (tmp_path / f"jsout_{name}.gif").read_bytes()
        with open(os.path.join(GOLD, f"golden_{name}.gif"), "rb") as f:
            want = f.read()
        assert got == want, f"pane {name} differs from its golden"


def test_goldens_obey_the_charter():
    for name in NAMES:
        assert_charter_gif(Image.open(
            os.path.join(GOLD, f"golden_{name}.gif")))


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_tiles_compose_to_pane():
    """World-aligned 256px tiles, rendered independently, must reproduce
    the directly rendered pane geometry byte for byte — the invariance the
    client's tile cache is built on."""
    r = subprocess.run(
        [NODE, os.path.join(HERE, "tile_check.js"), SITE],
        capture_output=True, text=True)
    assert r.returncode == 0, f"tile seams:\n{r.stdout}{r.stderr}"


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_bake_and_render(tmp_path):
    site = tmp_path / "site"
    out = tmp_path / "out"
    out.mkdir()
    subprocess.run(
        [sys.executable, os.path.join(ROOT, "python", "bake.py"),
         "--pbf", os.path.join(HERE, "data", "bern.osm.pbf"),
         "--bbox", "7.40,46.92,7.49,46.97", "--center", "46.948,7.447",
         "--outdir", str(site)],
        check=True, cwd=ROOT, capture_output=True)
    subprocess.run(
        [NODE, os.path.join(HERE, "golden_render.js"), str(site), str(out)],
        check=True, capture_output=True)
    assert_charter_gif(Image.open(out / "jsout_z8_0_0.gif"))
    assert_charter_gif(Image.open(out / "jsout_star.gif"))
