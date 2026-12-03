# POC machine loop (`poc_machine.py`)

Runs the whole POC sort: drum -> trays -> doors camera -> `/identify` -> chute -> drop. Agreed with BJ 2026-12-02.

## The loop
1. **FEED:** the drum turns a small step (`DRUM_STEPS`, default 400 = 1/4 motor turn).
2. **SHAKE:** trays V1 + V2 (one shared D4184) pulse 0.4 s on / 0.3 s off. In each off gap the camera checks the doors.
3. **SETTLE:** piece seen -> trays off -> 2 still frames.
4. **IDENTIFY:** one photo -> `/identify` -> bin code (`NO_LEGO` with something on the doors -> `2-8`).
5. **ROUTE:** waits if that bin's switch says it is lifted out; then chute to the bin (Arduino `OK 1-3`, or a fixed wait when the laptop bridge drives it).
6. **DROP:** doors open, check empty (one retry), doors close -> back to SHAKE.
7. **Trays empty:** `EMPTY_TIMEOUT` (12 s) of shaking with no piece -> FEED again. 3 feeds in a row with nothing -> PAUSE.

**PAUSE** stops the trays, shuts the doors, releases the drum, logs the reason and tries again after 60 s. Ctrl+C stops for good. (The Live page has no status endpoint yet, so the reason shows in this log only.)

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
export TRAY_DUTY=0.15 DOOR_CLOSED=110 DOOR_OPEN=0 DRUM_RPM=15 DRUM_STEPS=400

# 4. Dry run: no motors, put a piece on the doors by hand, check the log shows the bin
python3 control/poc_machine.py --dry-run

# 5. Real run (chute moved by the laptop bridge), or add --chute /dev/ttyACM0 if the Arduino is on the Pi
python3 control/poc_machine.py

# 6. When done: Ctrl+C, then give the camera loop back
sudo systemctl start bricked-camera
```
Empty doors when you start: the first photo is the "empty" reference.

## Settings (environment variables)
| Name | Default | What |
|---|---|---|
| DRUM_STEPS | 400 | drum move per feed (1600 = one motor turn). More pieces per feed = bigger |
| DRUM_RPM / DRUM_REVERSE | 15 / 0 | from the motor test |
| TRAY_DUTY | 0.15 | BJ test: 0.05/0.10 did nothing, 0.15/0.20 move; capped at TRAY_MAX |
| TRAY_KICK | 0.15 s | each pulse starts at TRAY_MAX for this long so the motors spin up; 0 = off |
| TRAY_MAX | 0.20 | hard cap: 0.5 shook far too hard (BJ 2026-12-03) |
| TRAY_ON / TRAY_OFF | 0.4 / 0.3 s | shake pulse; shorter ON = fewer double pieces |
| EMPTY_TIMEOUT | 12 s | shaking with no piece = trays empty |
| MAX_EMPTY_FEEDS | 3 | empty feeds in a row before PAUSE |
| DOOR_CLOSED / DOOR_OPEN / DOOR_HOLD | 110 / 0 / 0.8 s | as built: 110 shut, 0 open (servo detaches after each move) |
| SERVO_MAX | 115 | closed + 5; the loop refuses door angles above this (higher drives the doors past shut) |
| CHUTE_WAIT | 4 s | wait for the laptop-driven chute |
| UNKNOWN_BIN | 2-8 | where non-LEGO / unknown goes |

## Later
- Second MOSFET for V1 (pin 37 / GPIO26): V1 tops V2 up in short bursts and stops when a piece hits the doors.
- Live page status for PAUSE (needs a server endpoint).
- Kratos start/stop commands if wanted.
