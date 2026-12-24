# POC machine loop (`poc_machine.py`)

Runs the whole POC sort: drum -> trays -> doors camera -> `/identify` -> chute -> drop. Agreed with BJ 2026-12-02.

## One-press sort (the Sort button on the Live page)
Fill the hopper, open the Live page, press **Sort** in the Machine card. The Pi then runs the whole loop by itself
(drum feed, tray shake, doors camera, `/identify`, bin decision, chute, drop, run log) and **stops by itself** when
`DONE_EMPTY_FEEDS` (8) drum feeds in a row bring no piece. **Stop** ends it early: trays off, doors shut.

One-time setup on the Pi (after that it starts at every boot):
```bash
git -C ~/bricked-machine pull
bash ~/bricked-machine/control/setup_machine.sh
```
It installs the `bricked-machine` service (`poc_manual.py --web --drum`) and asks once for `BRICKED_MACHINE_TOKEN`.

What it does without anyone watching:
| Situation | What happens |
|---|---|
| Before any motor moves | checks: camera gives a fresh picture, identify server answers. A failed check shows on the page and nothing moves |
| `/identify` fails | 2 more tries on the same photo, then the piece goes to the reject bin (`identify_error`). 3 pieces in a row: stops |
| Camera gives no picture | 5 tries, 1 s apart, then stops |
| Piece still on the doors after 3 drops | stops, doors shut (it is not identified again and again) |
| Something on the doors never goes still (5 times) | stops |
| Bin lifted out | waits, page says which bin; after 120 s stops |
| Chute Arduino silent or `ERR` | one retry, then stops |
| No server for 120 s | stops (the Stop button could not reach the Pi) |
| Sort pressed twice, or a press the Pi only sees 30 s later | refused / dropped, never run late |
| Service stopped or Pi shut down | trays off, doors shut (SIGTERM is handled like Ctrl+C) |

"Stops" = trays off, drum released, doors shut, reason on the Live page. Fix it and press Sort again.
The page shows state, pieces, rejects, pieces per minute, the last piece and the count per bin, live.
The camera cannot tell an empty hopper from a jammed drum: "Finished" with bricks still in the hopper means a jam.
The old camera loop (`bricked-camera`) is stopped for the sort and started again after, if it was running.
Chute: set `CHUTE_PORT=/dev/ttyACM0` in `~/.bricked_camera.env` when the chute Arduino is on the Pi's USB. Without it
nothing moves the chute, so pieces are identified, counted per bin and logged, but all drop in the same place
(the page says so). Same thing from a terminal, without the page: `python3 control/poc_machine.py --sort`
(stop the service first, it holds the same pins: `sudo systemctl stop bricked-machine`).

## Manual control (`poc_manual.py`)
For the POC video: run each step by hand, from the keyboard or from the **Machine** panel on the Live page.
```bash
set -a; . ~/.bricked_camera.env; set +a
python3 control/poc_manual.py            # keyboard: s, o, c, d, l, i, a, f, x, q (h for help)
python3 control/poc_manual.py --web      # Live page buttons; needs BRICKED_MACHINE_TOKEN (same value as the server)
```
The Pi only connects out: it long-polls `GET /live/machine/next` and posts each outcome to `/live/machine/result`.
Page buttons use the team password, need `BRICKED_SIM_CONTROL=1` and `BRICKED_MACHINE_TOKEN` on the server, and queue at most 5 commands (Stop clears the queue). Add `--drum` to allow Drum feed.

## Stages (BJ 2026-12-03)
1. **Trays + doors (now):** `--doors-only`. Shake 1 s at 20 %, stop, wait 0.3 s, scan the doors. Nothing there means shake again. A piece there means wait until it is still, then open, check empty, and shut. No drum, no `/identify`, no chute: put bricks on V1 by hand.
2. **Add identify + chute:** run without `--doors-only`.
3. **Add the drum:** add `--drum` (or `DRUM=1`). Without it the stepper pins are never touched.

### What the loop needs from the camera
- `SNAPSHOT_URL`: a URL that returns **one JPEG of the doors** each time it is fetched (default `http://127.0.0.1:8001/snapshot`, from `bricked-camera-stream`).
- `TRAY_CROP`: the door area in that picture (x0,y0,x1,y1 as fractions), from `~/.bricked_camera.env`.
- `TRAY_CROP` should sit **inside** the dark grey doors. A brick is found in each photo by its colour against the doors, with no remembered empty picture, so the camera shaking a little does not matter (6 % of each edge is trimmed and bands across the crop are ignored).
- Check it with the doors shut: `python3 control/poc_machine.py --check-camera` prints the biggest blob (empty doors should read about 0, a brick above `MIN_BLOB_PCT`) and saves pictures to `~/poc_debug/` (left: camera, right: what counts as a piece).
- Nothing else may send pieces to `/identify` at the same time (stop the camera loop first).

## The loop
1. **FEED:** the drum turns a small step (`DRUM_STEPS`, default 400 = 1/4 motor turn).
2. **SHAKE:** trays V1 + V2 (one shared D4184) pulse 1 s on / 0.3 s off. In each off gap the camera checks the doors.
3. **SETTLE:** piece seen -> trays off -> 2 still frames.
4. **IDENTIFY + DECIDE:** one photo -> `/identify` -> part and colour, each with a score. `identify/sort_rules.py` turns that into a bin code like `1-3`, using the same table as the website (`web/data/bins.json`). The server's own `bin` name is not used, so an old server answer like `BRICK_RED` can no longer reach the chute.
   **Unsure pieces go to the reject bin** (`2-8`): part score under 50 %, colour score under 40 %, no colour, or no match. Pour the reject bin back in and run again with `--pass 2`. A wrong bin can't be fixed later, a reject can.
5. **ROUTE:** waits if that bin's switch says it is lifted out; then chute to the bin (Arduino `OK 1-3`, or a fixed wait when the laptop bridge drives it).
6. **DROP:** doors open, doors shut, then check the shut doors are clear (one more try, then PAUSE) -> back to SHAKE.
7. **Trays empty:** `EMPTY_TIMEOUT` (12 s) of shaking with no piece -> FEED again. 3 feeds in a row with nothing -> PAUSE.

**PAUSE** stops the trays, shuts the doors, releases the drum, logs the reason and tries again after `PAUSE_RETRY` (5 s). Ctrl+C stops for good. (The Live page has no status endpoint yet, so the reason shows in this log only.)

## Run log (for the accuracy test)
Every start makes one file, `~/poc_runs/run-<start time>.csv`, with **one row per piece, written after the drop**:
`run_id, pass, piece, time, name, part_id, part_score, color, color_score, bin, reject, reject_reason, chute_ok, doors_clear, seconds, server_photo`.
- `reject_reason`: `low_part_score`, `low_color_score`, `no_color` or `no_match`. Each reject's photo is saved next to the CSV.
- `chute_ok` / `doors_clear` = 0 means the piece did not really get sorted (chute error, or still on the doors).
- `--pass 2` marks a run that re-feeds the reject bin, so second tries are not counted as new pieces.
- When the loop stops it prints the totals: pieces, rejects and the reasons.
- The cutoffs (50 % / 40 %) are starting values. After a labelled run, raise them if wrong-bin pieces still show up, lower them if too many good pieces are rejected. Change them in `web/data/bins.json` (everyone) or with `MIN_CONF` / `MIN_COLOR_CONF` (one run).
- With the default bins, `2-8` is also where "other shape, colour without its own bin" (tan, brown, clear) goes, so those come back to `2-8` on a re-feed. They show `reject` = 0 in the log.

Tests (no Pi needed): `python3 -m pytest identify/tests control/tests`.

## Run it (Ethan, on the Pi)
Motor test first (`docs/electrical/poc_motor_test.py`) so the numbers below are real.
```bash
cd ~ && git clone https://github.com/jerrekt/bricked-sorting.git bricked-machine   # or: git -C ~/bricked-machine pull
cd ~/bricked-machine && git checkout poc-machine

# 1. Stop the camera LOOP while the machine runs (otherwise every piece is sent twice).
#    The camera STREAM keeps running. Nothing is disabled or changed.
sudo systemctl stop bricked-camera

# 2. Load the same settings the camera loop uses (IDENTIFY_URL, TRAY_CROP, ...)
set -a; . ~/.bricked_camera.env; set +a

# 3. Your numbers from the motor test
export TRAY_DUTY=0.20 DOOR_CLOSED=110 DOOR_OPEN=0 DRUM_RPM=15 DRUM_STEPS=400

# 4. Dry run: no motors, put a piece on the doors by hand, check the log shows the bin
python3 control/poc_machine.py --dry-run

# 5. Real run (chute moved by the laptop bridge), or add --chute /dev/ttyACM0 if the Arduino is on the Pi
python3 control/poc_machine.py

# 6. When done: Ctrl+C, then give the camera loop back
sudo systemctl start bricked-camera
```

## Settings (environment variables)
| Name | Default | What |
|---|---|---|
| DONE_EMPTY_FEEDS | 8 | one-press sort: this many feeds in a row with no piece = finished (about 105 s) |
| IDENTIFY_TRIES / IDENTIFY_FAILS_MAX | 3 / 3 | tries per piece, then reject bin; pieces in a row before the sort stops |
| DROP_TRIES / SETTLE_FAILS_MAX / CAMERA_TRIES | 3 / 5 / 5 | door cycles per piece; never-still sightings; photo retries, before the sort stops |
| BIN_WAIT_MAX / LOST_SERVER_STOP | 120 / 120 | s waiting for a lifted bin; s without the server, before the sort stops |
| DRUM_STEPS | 400 | drum move per feed (1600 = one motor turn). More pieces per feed = bigger |
| DRUM_RPM / DRUM_REVERSE | 15 / 1 | 1 = DIR high = counter-clockwise from the hopper, the right way (BJ test 2026-12-03) |
| TRAY_DUTY | 0.20 | BJ test: 0.05/0.10 did nothing, 0.15/0.20 move; BJ picked 0.20; capped at TRAY_MAX |
| TRAY_KICK | 0 s | each pulse starts at TRAY_MAX for this long (only useful if TRAY_DUTY is below TRAY_MAX) |
| TRAY_MAX | 0.20 | hard cap: 0.5 shook far too hard (BJ 2026-12-03) |
| TRAY_ON / TRAY_OFF | 1.0 / 0.3 s | shake, then stop and let the trays go still before the scan photo |
| EMPTY_TIMEOUT | 12 s | shaking with no piece = trays empty |
| MAX_EMPTY_FEEDS | 3 | empty feeds in a row before PAUSE |
| DOOR_CLOSED / DOOR_OPEN / DOOR_HOLD | 110 / 0 / 0.8 s | as built: 110 shut, 0 open (servo detaches after each move) |
| SERVO_MAX | 115 | closed + 5; the loop refuses door angles above this (higher drives the doors past shut) |
| COLOR_DELTA | 30 | colour step (any channel, 0-255) from the door colour that counts as brick |
| MIN_BLOB_PCT | 0.5 | biggest blob above this % of the door crop = a piece |
| CROP_MARGIN | 0.06 | share trimmed off each crop edge so a camera shift keeps the window edge out |
| SETTLE_PX | 4 | blob centre moves less than this between photos = piece is still |
| SAVE_DEBUG / DEBUG_DIR | 1 / ~/poc_debug | save a picture on every "seen" and "still there" |
| CHUTE_WAIT | 4 s | wait for the laptop-driven chute |
| REJECT_BIN | 2-8 (from bins.json `rules.rejectBin`) | where unsure pieces go, to be fed through again (old name `UNKNOWN_BIN` still works) |
| MIN_CONF | 50 (bins.json `rules.minPartConfidence`) | part score in % below this = reject |
| MIN_COLOR_CONF | 40 (bins.json `rules.minColorConfidence`) | colour score in % below this = reject |
| RUN_LOG_DIR | ~/poc_runs | run logs and reject photos |

## Later
- Second MOSFET for V1 (pin 37 / GPIO26): V1 tops V2 up in short bursts and stops when a piece hits the doors.
- Live page status for PAUSE (needs a server endpoint).
- Kratos start/stop commands if wanted.
