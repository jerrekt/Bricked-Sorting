# Bin system and data contract

Shared by the website, Kratos (classification) and the Indicate controller. The table lives in
`web/data/bins.json`; change it there and every part reads the same thing.

## Bin codes
`floor-slot`, for example `1-3`.
- Floor 1 = bottom row = regular rectangular bricks and plates (Brick N x M, Plate N x M).
- Floor 2 = top row = everything else (tiles, slopes, round and modified pieces, wheels...). Plain plates (Plate N x M) count as bricks and go to floor 1 (BJ 2026-11-18).
- Slots 1-7 = color groups, left to right. Slot 8 = unknown color for that floor.

| Slot | Group | Merged shades (10696) |
|---|---|---|
| 1 | Red / Orange | Red, Dark Red, Orange, Dark Orange |
| 2 | Yellow | Yellow, Bright Light Yellow, Bright Light Orange |
| 3 | Green / Lime | Green, Bright Green, Dark Green, Lime, Yellowish Green |
| 4 | Blue / Azure | Blue, Dark Blue, Dark Azure, Medium Azure, Dark Purple |
| 5 | Pink / Purple | Bright Pink, Dark Pink, Magenta, Medium Lavender |
| 6 | Black / Dark Gray | Black, Dark Bluish Gray, Dark Brown |
| 7 | White / Light Gray | White, Light Bluish Gray, Light Aqua, Lavender |
| 8 | Unknown | Tan, Reddish Brown, all transparent colors, anything the camera can't place |

Sensor check (2026-11-03): Light Aqua and Lavender moved to White, Bright Light Orange to Yellow, Dark Purple to Blue and Dark Brown to Black, because a normal RGB color sensor reads them as those groups (desk estimate from BrickLink colors, not a sensor test). Dark vs light gray, dark orange vs reddish brown, and black vs very dark colors are told apart only by brightness, so the scanner needs fixed lighting and a calibrated threshold.

Why these groups: they are the biggest color groups in one 10696 box (BrickLink inventory, 484 pieces).
Per box: floor 2 gets 335 pieces, floor 1 gets 149.

## One rule set (2026-12-24)
`identify/sort_rules.py` reads `bins.json` and is the only place that turns a part name + colour name into a bin code. The Pi loop (`control/poc_machine.py`) and the CT 150 server (after `deploy/sort-rules-ct150.sh`) both use it, so the old server table (brown bin in slot 5, pink and purple in slot 8) is gone: slot 5 is Pink / Purple and tan, brown and clear go to slot 8, as in the table above. Colour names not listed in `colorMap` fall back to keywords in `sort_rules.py`.

## Rejects (2026-12-24)
A piece the camera is unsure about goes to the reject bin (`rules.rejectBin`, `2-8`) and is fed through again, because a piece in a wrong bin can't be found later:
| Reason | When |
|---|---|
| `low_part_score` | part score under `rules.minPartConfidence` (50 %) |
| `low_color_score` | colour score under `rules.minColorConfidence` (40 %) |
| `no_color` | no colour came back |
| `no_match` | something is on the doors but no part was matched |

Tan, brown and clear are known colours, not rejects: slot 8 of their floor. The cutoffs are starting values until a labelled test run.

## Messages (planned, not built)
Identify -> Indicate, one per piece:
```json
{"code": "1-3", "floor": 1, "slot": 3, "category": "brick", "group": "green", "confidence": 0.82, "ts": "2026-10-24T18:00:00Z"}
```
Indicate -> Kratos, bin limit switch:
```json
{"code": "1-3", "event": "opened", "ts": "2026-10-24T18:05:00Z"}
```
Indicate maps `floor` to Z height and `slot` to yaw angle using `physical` in bins.json (filled in once the hardware is measured).

## Inventory rules
- Count Everything sets the collection total. Add New LEGO adds a box to it. Normal sorting never changes it.
- Find What's Missing re-sorts only bins flagged as opened, plus pieces found, then compares every bin to the total.
- A shortfall in a color bin next to a surplus in that floor's unknown bin is shown as a likely misread, not a loss.
