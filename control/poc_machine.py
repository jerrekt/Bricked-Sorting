#!/usr/bin/env python3
"""Bricked Sorting POC machine loop: drum -> trays -> doors camera -> /identify -> chute -> drop.

Agreed with BJ 2026-12-02. Trays V1 + V2 share one D4184, so they always run together:
  FEED   drum turns a SMALL step (DRUM_STEPS) to drop a few pieces onto V1.
  SHAKE  trays pulse (TRAY_ON s on, TRAY_OFF s off). In each off gap the camera checks the doors.
  SETTLE piece seen -> trays off -> wait for STABLE_FRAMES still frames.
  IDENTIFY one photo of the doors -> /identify -> bin code like "1-3".
  ROUTE  chute to that bin (Arduino on USB answers "OK 1-3"), or a fixed wait if the laptop bridge drives it.
  DROP   doors open, check they look empty, doors close -> back to SHAKE.
  Trays count as EMPTY when SHAKE runs EMPTY_TIMEOUT s with no piece -> FEED again.
  MAX_EMPTY_FEEDS feeds in a row with no piece -> hopper empty -> PAUSE.

Built in stages (BJ 2026-12-03): trays + doors first, drum later.
  Stage 1 (now):  python3 control/poc_machine.py --doors-only
     shake 1 s at 20 % -> stop -> scan the doors -> nothing? shake again -> piece? settle -> open, check, shut.
     No drum, no /identify, no chute. Put bricks on V1 by hand.
  Stage 2: drop --doors-only to add /identify + chute.   Stage 3: add --drum.

It reuses the camera checks and the /identify call from identify/camera_service.py, so the
camera loop service must NOT run at the same time (or every piece is sent twice):
  sudo systemctl stop bricked-camera      # before
  sudo systemctl start bricked-camera     # after
The camera stream service (bricked-camera-stream) keeps running; this only reads /snapshot.

Run (same env file as the camera loop, for IDENTIFY_URL and TRAY_CROP):
  set -a; . ~/.bricked_camera.env; set +a
  python3 control/poc_machine.py                       # laptop bridge moves the chute
  python3 control/poc_machine.py --chute /dev/ttyACM0  # chute Arduino on the Pi's USB
  python3 control/poc_machine.py --dry-run             # camera + /identify only, no motors move
Ctrl+C stops everything (trays off, doors shut, drum released).

Pins: TMC2209 EN 22 / STEP 17 / DIR 27, servo 18, trays D4184 13 (see docs/electrical/poc_motor_test.py).
Settings below can be overridden with environment variables of the same name.
"""
import argparse
import logging
import os
import sys
import time
import json
import urllib.request

DOORS_ONLY = "--doors-only" in sys.argv
if DOORS_ONLY:
    os.environ.setdefault("IDENTIFY_URL", "http://unused.invalid")  # stage 1 never calls /identify

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("CAMERA_SERVICE_DIR", os.path.join(HERE, "..", "identify")))
import camera_service as cam  # noqa: E402  (needs IDENTIFY_URL set)


def env(name, default, cast=float):
    return cast(os.environ.get(name, default))


# Tune these from Ethan's motor test numbers.
DRUM_STEPS = env("DRUM_STEPS", 400, int)        # small drum move per FEED (1600 = one motor turn)
DRUM_RPM = env("DRUM_RPM", 15)
DRUM_REVERSE = env("DRUM_REVERSE", 0, int) == 1
TRAY_MAX = env("TRAY_MAX", 0.20)                 # BJ 2026-12-03: 50 % is far too strong, stay within 0-20 %
TRAY_DUTY = min(env("TRAY_DUTY", 0.20), TRAY_MAX) # BJ 2026-12-03: 5/10 % nothing, 15/20 % move; he picked 20 % for 1 s
TRAY_KICK = env("TRAY_KICK", 0)                 # s at TRAY_MAX at the start of each pulse (only useful if TRAY_DUTY < TRAY_MAX)
TRAY_ON = env("TRAY_ON", 1.0)                   # shake this long, then stop and scan
TRAY_OFF = env("TRAY_OFF", 0.3)                 # wait for the trays to go still before the scan photo
EMPTY_TIMEOUT = env("EMPTY_TIMEOUT", 12)         # s of shaking with no piece = trays empty
MAX_EMPTY_FEEDS = env("MAX_EMPTY_FEEDS", 3, int)
SETTLE_TIMEOUT = env("SETTLE_TIMEOUT", 5)
DOOR_CLOSED = env("DOOR_CLOSED", 110)           # as built (BJ 2026-12-03, horn re-seated): 110 = shut
DOOR_OPEN = env("DOOR_OPEN", 0)                 # 0 = open
SERVO_MAX = env("SERVO_MAX", 115)               # closed + 5; above this the linkage drives the doors past shut (an earlier horn position broke a part)
DOOR_HOLD = env("DOOR_HOLD", 0.8)
CHUTE_WAIT = env("CHUTE_WAIT", 4)                # s to wait when the laptop bridge drives the chute
CHUTE_TIMEOUT = env("CHUTE_TIMEOUT", 10)
UNKNOWN_BIN = os.environ.get("UNKNOWN_BIN", "2-8")
LIVE_STATE = os.environ.get("LIVE_STATE_URL", "https://bricked-api.adsuaracloud.com/live/state")
PAUSE_RETRY = env("PAUSE_RETRY", 60)

log = logging.getLogger("machine")


def safe_angle(a):
    return max(0.0, min(SERVO_MAX, a))


class Hardware:
    def __init__(self, dry_run, drum=False):
        self.dry = dry_run
        self.drum = drum
        if max(DOOR_CLOSED, DOOR_OPEN) > SERVO_MAX:
            raise SystemExit(f"DOOR_CLOSED/DOOR_OPEN above SERVO_MAX ({SERVO_MAX}): that drives the doors past shut")
        if dry_run:
            return
        from gpiozero import AngularServo, DigitalOutputDevice, PWMOutputDevice
        if drum:  # without --drum the stepper pins are left alone
            self.en = DigitalOutputDevice(22, active_high=False, initial_value=False)
            self.step = DigitalOutputDevice(17, initial_value=False)
            self.dir = DigitalOutputDevice(27, initial_value=DRUM_REVERSE)
        self.trays = PWMOutputDevice(13, frequency=200, initial_value=0)
        self.servo = AngularServo(18, min_angle=0, max_angle=180,
                                  min_pulse_width=0.0005, max_pulse_width=0.0025)

    def feed(self):
        if not self.drum:
            return
        log.info("FEED: drum %d steps", DRUM_STEPS)
        if self.dry:
            return
        half = 60.0 / (DRUM_RPM * 1600) / 2
        self.en.on(); time.sleep(0.05)
        for _ in range(DRUM_STEPS):
            self.step.on(); time.sleep(half)
            self.step.off(); time.sleep(half)
        self.en.off()  # release so the drum is not held hot between feeds

    def trays_on(self, on):
        if self.dry:
            return
        if on and TRAY_KICK > 0:
            self.trays.value = TRAY_MAX; time.sleep(TRAY_KICK)  # kick so 15 % starts reliably
        self.trays.value = TRAY_DUTY if on else 0

    def doors(self, open_):
        log.info("DOORS %s", "OPEN" if open_ else "CLOSE")
        if self.dry:
            return
        self.servo.angle = safe_angle(DOOR_OPEN if open_ else DOOR_CLOSED)
        time.sleep(0.6)
        self.servo.detach()  # stop pulses: no buzz; the linkage holds the doors

    def safe(self):
        if self.dry:
            return
        self.trays.value = 0
        self.servo.angle = safe_angle(DOOR_CLOSED); time.sleep(0.6); self.servo.detach()
        if self.drum:
            self.en.off()


class Chute:
    def __init__(self, port):
        self.s = None
        if port:
            import serial  # pyserial
            self.s = serial.Serial(port, 115200, timeout=0.2)
            time.sleep(2)  # Arduino resets when the port opens
            self.cmd("HOME")

    def cmd(self, code):
        if not self.s:
            log.info("ROUTE: %s (laptop bridge moves the chute), waiting %.0f s", code, CHUTE_WAIT)
            time.sleep(CHUTE_WAIT)
            return True
        self.s.reset_input_buffer()
        self.s.write((code + "\n").encode())
        end = time.monotonic() + CHUTE_TIMEOUT
        while time.monotonic() < end:
            line = self.s.readline().decode(errors="ignore").strip()
            if line.startswith("OK"):
                log.info("ROUTE: chute says %s", line)
                return True
            if line.startswith("ERR"):
                log.warning("ROUTE: chute says %s", line)
                return False
        log.warning("ROUTE: no answer from the chute in %.0f s", CHUTE_TIMEOUT)
        return False


def bin_lifted(code):
    """True if the bin switch says this bin is out. Any error -> assume it is fine."""
    try:
        req = urllib.request.Request(LIVE_STATE, headers={"User-Agent": "bricked-machine"})
        with urllib.request.urlopen(req, timeout=3) as r:
            state = json.load(r)
        return code in (state.get("bins", {}).get("open") or {})
    except Exception:
        return False


class Doors:
    """Camera checks on the door area, built on camera_service's crop and change measure."""

    def __init__(self):
        self.ref = cam.gray_tray(cam.get_frame())

    def look(self):
        frame = cam.get_frame()
        g = cam.gray_tray(frame)
        return frame, g, cam.changed_pct(g, self.ref)

    def occupied(self):
        _, g, d = self.look()
        if d < cam.EMPTY_PCT:  # follow slow lighting drift while empty
            self.ref = self.ref * 0.98 + g * 0.02
        return d > cam.OCCUPIED_PCT

    def settle(self):
        stable, prev, end = 0, None, time.monotonic() + SETTLE_TIMEOUT
        while time.monotonic() < end:
            frame, g, d = self.look()
            if prev is not None and cam.changed_pct(g, prev) < cam.MOVING_PCT and d > cam.OCCUPIED_PCT:
                stable += 1
                if stable >= cam.STABLE_FRAMES:
                    return frame
            else:
                stable = 0
            prev = g
            time.sleep(0.25)
        return None

    def empty(self, tries=6):
        for _ in range(tries):
            _, g, d = self.look()
            if d < cam.EMPTY_PCT:
                self.ref = g
                return True
            time.sleep(0.25)
        return False


def pause(hw, why):
    hw.safe()
    log.error("PAUSE: %s. Fix it; trying again in %.0f s (Ctrl+C to stop).", why, PAUSE_RETRY)
    time.sleep(PAUSE_RETRY)


def drop(hw, doors):
    hw.doors(True); time.sleep(DOOR_HOLD)
    if not doors.empty():
        hw.doors(False); hw.doors(True); time.sleep(DOOR_HOLD)
        if not doors.empty():
            pause(hw, "doors open but the piece is still there")
    hw.doors(False)


def run(hw, chute):
    doors = Doors()
    empty_feeds = 0
    hw.doors(False)
    while True:
        hw.feed()
        seen_any = False
        quiet_since = time.monotonic()
        while time.monotonic() - quiet_since < EMPTY_TIMEOUT:
            hw.trays_on(True); time.sleep(max(0.0, TRAY_ON - TRAY_KICK))
            hw.trays_on(False); time.sleep(TRAY_OFF)
            if not doors.occupied():
                continue
            seen_any = True
            frame = doors.settle()
            if frame is None:
                log.info("SETTLE: piece kept moving; shaking on")
                continue
            t0 = time.monotonic()
            if DOORS_ONLY:
                log.info("PIECE: settled on the doors (stage 1: no /identify, no chute)")
                drop(hw, doors)
                log.info("DONE in %.1f s", time.monotonic() - t0)
                quiet_since = time.monotonic()
                continue
            try:
                result = cam.identify(cam.crop_tray(frame), t0)
            except Exception as error:
                pause(hw, f"/identify failed ({error})")
                continue
            code = result.get("bin")
            if not code or code == "NO_LEGO":
                code = UNKNOWN_BIN  # something is on the doors but it is not a known piece
            while bin_lifted(code):
                log.info("ROUTE: bin %s is lifted out; waiting", code); time.sleep(3)
            if not chute.cmd(code):
                pause(hw, f"chute did not reach {code}")
                continue
            drop(hw, doors)
            log.info("DONE: %s -> %s in %.1f s", result.get("name", "?"), code, time.monotonic() - t0)
            quiet_since = time.monotonic()
        log.info("TRAYS EMPTY: no piece for %.0f s", EMPTY_TIMEOUT)
        if not hw.drum:
            log.info("no drum: put more bricks on V1; shaking on")
            continue
        empty_feeds = 0 if seen_any else empty_feeds + 1
        if empty_feeds >= MAX_EMPTY_FEEDS:
            pause(hw, f"{empty_feeds} feeds in a row brought nothing (hopper empty or drum jammed?)")
            empty_feeds = 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chute", help="chute Arduino serial port, like /dev/ttyACM0 (default: laptop bridge)")
    ap.add_argument("--dry-run", action="store_true", help="no motors; camera and /identify only")
    ap.add_argument("--doors-only", action="store_true", help="stage 1: trays + doors only, no /identify, no chute")
    ap.add_argument("--drum", action="store_true", help="also run the drum (off until stage 3)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    hw = Hardware(a.dry_run, a.drum or os.environ.get("DRUM", "0") == "1")
    try:
        run(hw, Chute(a.chute))
    except KeyboardInterrupt:
        log.info("stopped")
    finally:
        hw.safe()


if __name__ == "__main__":
    main()
