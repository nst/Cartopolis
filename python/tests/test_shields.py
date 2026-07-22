"""Shield ref classification and sprite rendering."""

from shields import classify_ref, make_shield


def test_shield_refs():
    assert classify_ref("I 90") == ("interstate", "90")
    assert classify_ref("US 6") == ("us", "6")
    assert classify_ref("A13") == ("swiss", "A13")
    assert classify_ref("E 25") == ("euro", "E25")
    assert classify_ref("16") == ("generic", "16")
    assert classify_ref("E") is None            # no number
    assert classify_ref("B1234") is None        # too long to draw


def test_shield_sprites_render():
    for ref in ("I 90", "US 6", "A13", "E 25", "28"):
        spr = make_shield(ref)
        assert spr is not None
        assert spr.height == 17
        assert spr.width >= 17
