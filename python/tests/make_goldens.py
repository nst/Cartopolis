#!/usr/bin/env python3
"""Regenerate the committed golden fixtures.

Bakes the Bern extract into tests/data/bern_site (only what the renderer
consumes: config.js, labels_common.json, strings.json, packs/) and
renders every golden pane with the committed cartopolis/ sources under node
into tests/goldens/. The committed site makes the golden test hermetic:
it never depends on the fonts of the machine running the tests, only on
the machine that ran this script.

Run deliberately after an intentional change to the renderer, the pack
format, the label model, or the style — then eyeball a few panes before
committing the new goldens.
"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
FIXTURE = os.path.join(HERE, "data", "bern.osm.pbf")
SITE = os.path.join(HERE, "data", "bern_site")
GOLD = os.path.join(HERE, "goldens")
BBOX = "7.40,46.92,7.49,46.97"
CENTER = "46.948,7.447"


def main():
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [sys.executable, os.path.join(ROOT, "python", "bake.py"),
             "--pbf", FIXTURE, "--bbox", BBOX, "--center", CENTER,
             "--outdir", tmp],
            check=True, cwd=ROOT)
        shutil.rmtree(SITE, ignore_errors=True)
        os.makedirs(SITE)
        for name in ("config.js", "labels_common.json", "strings.json"):
            shutil.copy(os.path.join(tmp, name), SITE)
        shutil.copytree(os.path.join(tmp, "packs"),
                        os.path.join(SITE, "packs"))
    shutil.rmtree(GOLD, ignore_errors=True)
    os.makedirs(GOLD)
    subprocess.run(
        ["node", os.path.join(HERE, "golden_render.js"), SITE, GOLD],
        check=True)
    for f in os.listdir(GOLD):
        os.rename(os.path.join(GOLD, f),
                  os.path.join(GOLD, f.replace("jsout_", "golden_")))
    print(f"goldens regenerated in {GOLD} from {SITE}")


if __name__ == "__main__":
    main()
