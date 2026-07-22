"""OSM extraction invariants on the committed Bern fixture."""

import os

import cartopolis

FIXTURE = os.path.join(os.path.dirname(__file__), "data", "bern.osm.pbf")
BBOX = (7.40, 46.92, 7.49, 46.97)


def test_layers_have_content():
    layers = cartopolis.load_pyrosm(FIXTURE, BBOX)
    assert len(layers["roads"]) > 100      # central Bern
    assert len(layers["water"]) > 0        # the Aare
    assert len(layers["rail"]) > 0         # main station throat
    assert layers["buildings"] == []       # not wanted unless asked for


def test_buildings_only_when_asked():
    bldgs = cartopolis.load_pyrosm_buildings(FIXTURE, BBOX)
    assert len(bldgs) > 100
