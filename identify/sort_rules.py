#!/usr/bin/env python3
"""Bricked Sorting: ONE set of sorting rules for the Pi loop and the CT 150 server.

Turns what /identify knows about a piece (part name, part score, colour name, colour score)
into the bin the chute understands, like "1-3" (floor-slot), or into the reject bin.

Everything comes from web/data/bins.json, so the website, the server and the machine agree:
  slots + colorMap           which colour goes to which slot (slot 8 = a known colour with no bin of its own)
  rules.rejectBin            where unsure pieces go, to be fed through again (default "2-8")
  rules.minPartConfidence    part score (percent) below this -> reject
  rules.minColorConfidence   colour score (percent) below this -> reject

A piece is REJECTED (reason in brackets) when:
  nothing was matched [no_match], the part score is low [low_part_score],
  there is no colour [no_color], or the colour score is low [low_color_score].
Tan, brown and clear are KNOWN colours: they go to slot 8 of their floor and are not rejects.

No extra packages (standard library only). Self-test: python3 identify/sort_rules.py
bins.json is looked for in $BINS_JSON, next to this file, then ../web/data/bins.json.
"""
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
REASONS = ("no_match", "low_part_score", "no_color", "low_color_score",
           "identify_error")  # identify_error: set by the Pi loop when /identify did not answer


def _find_bins():
    for path in (os.environ.get("BINS_JSON"), os.path.join(HERE, "bins.json"),
                 os.path.join(HERE, "..", "web", "data", "bins.json")):
        if path and os.path.isfile(path):
            return path
    raise FileNotFoundError("bins.json not found: set BINS_JSON or copy web/data/bins.json next to sort_rules.py")


with open(_find_bins(), encoding="utf-8") as _f:
    BINS = json.load(_f)

SLOT_OF = {s["key"]: s["slot"] for s in BINS["slots"]}
LABEL_OF = {s["slot"]: s["label"] for s in BINS["slots"]}
SWATCH_OF = {s["slot"]: s.get("swatch") for s in BINS["slots"]}
COLOR_MAP = {name.lower(): group for name, group in BINS["colorMap"].items()}
UNKNOWN_SLOT = int(BINS["rules"].get("unknownSlot", 8))
PLATES_ARE_BRICKS = bool(BINS["rules"].get("platesAreBricks", True))
REJECT_BIN = os.environ.get("REJECT_BIN") or BINS["rules"].get("rejectBin", "2-8")
MIN_CONF = float(os.environ.get("MIN_CONF") or BINS["rules"].get("minPartConfidence", 50))
MIN_COLOR_CONF = float(os.environ.get("MIN_COLOR_CONF") or BINS["rules"].get("minColorConfidence", 40))

_CODE = re.compile(r"^[12]-[1-8]$")
if not _CODE.match(REJECT_BIN):
    raise ValueError("rejectBin / REJECT_BIN must look like 2-8, got %r" % REJECT_BIN)

# "without Bottom Tube" is still a plain brick from the outside (web/data/set-10696.json counts it as one).
_PLAIN = re.compile(r"^(%s) \d+ x \d+( x \d+)?( without bottom tube)?$" % ("brick|plate" if PLATES_ARE_BRICKS else "brick"))

# Only for colour names that are NOT listed in bins.json colorMap (the list wins). First match wins.
_FALLBACK = (
    (r"\b(trans\w*|clear|glitter|glow|chrome|pearl|metallic|opal|speckle|milky|satin|gold|copper|bronze|silver)\b", "unknown"),
    (r"\b(gr[ae]y|stone)\b", None),                                  # dark -> black, light -> white (below)
    (r"\bblack\b", "black"),
    (r"\bwhite\b", "white"),
    (r"\b(brown|tan|nougat|flesh|olive|sand)\b", "unknown"),         # before red: "Reddish Brown"
    (r"\b(pink|magenta|purple|lavender|violet|lilac|coral|salmon)\b", "pink-purple"),
    (r"\b(red|orange)\b", "red-orange"),
    (r"\b(green|lime)\b", "green"),                                  # before yellow: "Yellowish Green"
    (r"\b(blue|azure|aqua|turquoise)\b", "blue"),
    (r"\byellow\b", "yellow"),
)


def color_group(color_name):
    """Slot key ("red-orange", ... "unknown") for a colour name, or None when there is no colour."""
    name = re.sub(r"\s+", " ", str(color_name or "")).strip().lower()
    if not name or name == "unknown":
        return None
    if name in COLOR_MAP:
        return COLOR_MAP[name]
    for pattern, group in _FALLBACK:
        if re.search(pattern, name):
            if group is None:
                return "black" if ("dark" in name or "black" in name) else "white"
            return group
    return "unknown"


def is_brick(part_name):
    """True for a plain rectangular brick (or plate): floor 1. Everything else is floor 2."""
    name = re.sub(r"\s+", " ", str(part_name or "").lower().replace(",", " ")).strip()
    return bool(_PLAIN.match(name))


def _percent(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _answer(code, shape, group, reason):
    floor, slot = int(code[0]), int(code[2])
    return {"code": code, "floor": floor, "slot": slot, "shape": shape, "group": group,
            "label": LABEL_OF.get(slot, ""), "reject": reason is not None, "reject_reason": reason or ""}


def decide(result, min_conf=None, min_color_conf=None, reject_bin=None):
    """result = the /identify answer (name, confidence, color, color_confidence, bin; scores in PERCENT).
    Returns {code, floor, slot, shape, group, label, reject, reject_reason}; floor and slot count from 1."""
    min_conf = MIN_CONF if min_conf is None else min_conf
    min_color_conf = MIN_COLOR_CONF if min_color_conf is None else min_color_conf
    reject_bin = reject_bin or REJECT_BIN
    result = result if isinstance(result, dict) else {}
    name = str(result.get("name") or "").strip()
    shape = "brick" if is_brick(name) else "other"
    group = color_group(result.get("color"))

    reason = None
    if (str(result.get("bin", "")).upper() == "NO_LEGO" or result.get("lego_detected") is False
            or not name or name.lower() == "unknown lego"):
        reason = "no_match"
    elif _percent(result.get("confidence")) < min_conf:
        reason = "low_part_score"
    elif group is None:
        reason = "no_color"
    elif _percent(result.get("color_confidence")) < min_color_conf:
        reason = "low_color_score"
    if reason:
        return _answer(reject_bin, shape, group or "", reason)
    return _answer("%d-%d" % (1 if shape == "brick" else 2, SLOT_OF.get(group, UNKNOWN_SLOT)), shape, group, None)


# ---------- CT 150 server ----------
def _rgb(slot):
    swatch = SWATCH_OF.get(slot)
    if not swatch:
        return [145, 0, 220]
    return [int(swatch[i:i + 2], 16) for i in (1, 3, 5)]


def apply(result):
    """For brick_server.py /identify: call on the result dict right before it is saved and returned.
    bin becomes the chute code ("1-3") instead of a name like BRICK_RED (the old name is kept in legacy_bin).
    floor, slot, bin_number, shape, color_bucket and rgb are rewritten to point at that same bin
    (floor and slot still count from 0 here, as before; the Live hook adds 1).
    Adds code (same as bin), reject and reject_reason.
    Never raises: on any problem the result is left as it was."""
    try:
        if not isinstance(result, dict) or str(result.get("bin", "")).upper() == "NO_LEGO":
            return result
        d = decide(result)
        floor0, slot0 = d["floor"] - 1, d["slot"] - 1
        result.update({
            "legacy_bin": result.get("bin"), "bin": d["code"], "code": d["code"],
            "reject": d["reject"], "reject_reason": d["reject_reason"],
            "floor": floor0, "slot": slot0, "bin_number": floor0 * 8 + slot0 + 1,
            "shape": d["shape"].upper(), "color_bucket": d["group"] or "unknown", "rgb": _rgb(d["slot"]),
        })
    except Exception as error:  # the camera loop must never stop because of this
        print("sort_rules.apply failed:", error, flush=True)
    return result


if __name__ == "__main__":
    tests = [  # name, part %, colour, colour % -> code, reason
        ("Brick 2 x 4", 85, "Red", 90, "1-1", ""), ("Plate 2 x 4", 90, "Orange", 80, "1-1", ""),
        ("Brick 1 x 2 x 5", 80, "Bright Light Yellow", 70, "1-2", ""), ("Brick 1 x 6", 90, "Lime", 60, "1-3", ""),
        ("Brick 1 x 1", 90, "Dark Blue", 90, "1-4", ""), ("Brick 2 x 2", 90, "Bright Pink", 90, "1-5", ""),
        ("Brick 2 x 4", 90, "Dark Bluish Gray", 90, "1-6", ""), ("Brick 1 x 2", 90, "Medium Stone Gray", 90, "1-7", ""),
        ("Brick 1 x 2", 90, "Tan", 90, "1-8", ""), ("Brick 2 x 2", 90, "Trans-Red", 90, "1-8", ""),
        ("Slope 45 2 x 2", 90, "Dark Purple", 90, "2-4", ""), ("Tile 1 x 2", 90, "Magenta", 90, "2-5", ""),
        ("Brick Round 2 x 2", 90, "Reddish Brown", 90, "2-8", ""), ("Plate, Round 2 x 2", 90, "Red", 90, "2-1", ""),
        ("Brick 2 x 4", 45, "Red", 90, REJECT_BIN, "low_part_score"), ("Brick 2 x 4", 90, "Red", 5, REJECT_BIN, "low_color_score"),
        ("Brick 2 x 4", 90, "Unknown", 0, REJECT_BIN, "no_color"), ("Unknown LEGO", 0, "Red", 90, REJECT_BIN, "no_match"),
    ]
    bad = 0
    for name, conf, color, cconf, want, why in tests:
        d = decide({"name": name, "confidence": conf, "color": color, "color_confidence": cconf})
        ok = (d["code"], d["reject_reason"]) == (want, why)
        bad += not ok
        print("ok  " if ok else "FAIL", "%-22s %3d%%  %-20s %3d%% -> %s %s" % (name, conf, color, cconf, d["code"], d["reject_reason"]))
    print("reject bin %s, part score under %.0f%% or colour score under %.0f%% -> reject" % (REJECT_BIN, MIN_CONF, MIN_COLOR_CONF))
    print("ALL PASS" if not bad else "%d FAILED" % bad)
    raise SystemExit(1 if bad else 0)
