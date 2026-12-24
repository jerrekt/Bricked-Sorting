"""Run: python3 -m pytest identify/tests   (standard library + pytest only)."""
import csv
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, os.path.join(ROOT, "identify"))
import sort_rules as sr  # noqa: E402

BINS = json.load(open(os.path.join(ROOT, "web", "data", "bins.json")))


def piece(name="Brick 2 x 4", conf=90, color="Red", cconf=90, **more):
    return dict({"name": name, "confidence": conf, "color": color, "color_confidence": cconf}, **more)


def test_every_colour_in_the_website_table_lands_in_its_slot():
    slot_of = {s["key"]: s["slot"] for s in BINS["slots"]}
    for color, group in BINS["colorMap"].items():
        d = sr.decide(piece(color=color))
        assert (d["code"], d["reject"]) == ("1-%d" % slot_of[group], False), color


def test_every_piece_of_set_10696_gets_a_valid_bin():
    data = json.load(open(os.path.join(ROOT, "web", "data", "set-10696.json")))
    rows = data["parts"]
    assert rows
    for p in rows:
        d = sr.decide(piece(name=p.get("part", ""), color=p["color"]))
        assert not d["reject"] and d["code"] == "%d-%d" % (d["floor"], d["slot"])
        assert d["group"] == BINS["colorMap"][p["color"]], p["color"]
        assert d["floor"] == (1 if p["brick"] else 2), p["part"]


def test_codes_are_the_ones_the_chute_knows():
    known = {r["code"] for r in csv.DictReader(open(os.path.join(ROOT, "indicate", "bin-lookup.csv")))}
    for name in ("Brick 2 x 4", "Slope 45 2 x 2"):
        for color in list(BINS["colorMap"]) + ["Medium Nougat", "Sand Green", "Glow In Dark Opaque"]:
            assert sr.decide(piece(name=name, color=color))["code"] in known
    assert sr.REJECT_BIN in known


def test_shape_floor():
    assert sr.decide(piece("Brick 1 x 2 x 5"))["floor"] == 1
    assert sr.decide(piece("Plate 2 x 4"))["floor"] == 1          # plain plates count as bricks
    for name in ("Plate, Round 2 x 2", "Brick 2 x 4 with Pattern", "Tile 1 x 2", "Technic Brick 1 x 2 with Holes"):
        assert sr.decide(piece(name))["floor"] == 2, name


def test_colours_not_in_the_table_use_the_fallback():
    want = {"Medium Stone Gray": "white", "Dark Stone Grey": "black", "Bright Light Blue": "blue",
            "Medium Nougat": "unknown", "Sand Green": "unknown", "Trans-Light Blue": "unknown",
            "Pearl Dark Gray": "unknown", "Coral": "pink-purple", "Neon Yellow": "yellow", "Weird New Name": "unknown"}
    for color, group in want.items():
        assert sr.color_group(color) == group, color


def test_unsure_pieces_go_to_the_reject_bin_with_a_reason():
    cases = [
        (piece(conf=45), "low_part_score"),            # was: sent to "other shapes"
        (piece(cconf=5), "low_color_score"),           # was: accepted
        (piece(color="Unknown", cconf=0), "no_color"),
        (piece(color=None), "no_color"),
        (piece(name="Unknown LEGO", conf=0, bin="NO_LEGO"), "no_match"),
        (piece(conf=None), "low_part_score"),
        ({}, "no_match"),
    ]
    for result, reason in cases:
        d = sr.decide(result)
        assert (d["code"], d["reject"], d["reject_reason"]) == (sr.REJECT_BIN, True, reason), result
        assert reason in sr.REASONS


def test_known_colours_without_a_bin_are_not_rejects():
    for color in ("Tan", "Reddish Brown", "Trans-Clear"):
        d = sr.decide(piece(color=color))
        assert (d["code"], d["reject"]) == ("1-8", False)


def test_cutoffs_and_reject_bin_can_be_overridden():
    assert sr.decide(piece(conf=45), min_conf=40)["reject"] is False
    assert sr.decide(piece(conf=45), reject_bin="1-8")["code"] == "1-8"
    assert sr.decide(piece(conf=50))["reject"] is False and sr.decide(piece(conf=49.9))["reject"] is True


def test_server_apply_points_every_field_at_the_same_bin():
    old = piece("Brick 2 x 2", color="Bright Pink", bin="BRICK_SPECIAL", floor=0, slot=7, bin_number=8,
                color_bucket="SPECIAL", shape="BRICK", rgb=[145, 0, 220])
    r = sr.apply(dict(old))
    assert (r["bin"], r["code"], r["legacy_bin"]) == ("1-5", "1-5", "BRICK_SPECIAL")
    assert (r["floor"], r["slot"], r["bin_number"]) == (0, 4, 5)          # still from 0; the Live hook adds 1
    assert (r["color_bucket"], r["reject"], r["rgb"]) == ("pink-purple", False, [182, 95, 168])
    r = sr.apply(dict(old, confidence=30))
    assert (r["bin"], r["reject"], r["reject_reason"]) == (sr.REJECT_BIN, True, "low_part_score")
    no_lego = {"bin": "NO_LEGO", "floor": None, "slot": None}
    assert sr.apply(dict(no_lego)) == no_lego
    assert sr.apply("not a dict") == "not a dict"
