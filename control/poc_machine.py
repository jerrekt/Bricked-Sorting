#!/usr/bin/env python3
"""Bricked Sorting POC machine loop: drum -> trays -> doors camera -> /identify -> chute -> drop.

Agreed with BJ 2026-12-02. Trays V1 + V2 share one D4184, so they always run together:
  FEED   drum turns a SMALL step (DRUM_STEPS) to drop a few pieces onto V1.
  SHAKE  trays pulse (TRAY_ON s on, TRAY_OFF s off). In each off gap the camera checks the doors.
  SETTLE piece seen -> trays off -> wait for STABLE_FRAMES still frames.
  IDENTIFY one photo of the doors -> /identify -> part + colour, each with a score.
  DECIDE identify/sort_rules.py turns that into a bin code like "1-3" (same table as the website,
         web/data/bins.json). Unsure piece (low part score, low colour score, no match) -> REJECT bin,
         so it can be fed through again instead of landing in a wrong bin.
  ROUTE  chute to that bin (Arduino on USB answers "OK 1-3"), or a fixed wait if the laptop bridge drives it.
  DROP   doors open, check they look empty, doors close -> back to SHAKE.
  LOG    one row per piece AFTER the drop in ~/poc_runs/run-<run id>.csv (run id = start time),
         with the scores, the bin, the reject reason and whether the drop worked.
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
  python3 control/poc_machine.py --pass 2              # feeding the reject bin through again (marked in the log)
Ctrl+C stops everything (trays off, doors shut, drum released).

Pins: TMC2209 EN 22 / STEP 17 / DIR 27, servo 18, trays D4184 13 (see docs/electrical/poc_motor_test.py).
Settings below can be overridden with environment variables of the same name.
"""
import argparse
import csv
import logging
import os
import sys
import time
import json
import urllib.request

import cv2
import numpy as np

DOORS_ONLY = "--doors-only" in sys.argv
if DOORS_ONLY:
    os.environ.setdefault("IDENTIFY_URL", "http://unused.invalid")  # stage 1 never calls /identify

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("CAMERA_SERVICE_DIR", os.path.join(HERE, "..", "identify")))
import camera_service as cam  # noqa: E402  (needs IDENTIFY_URL set)
import sort_rules  # noqa: E402  (shared bin table + reject rules, reads web/data/bins.json)


def env(name, default, cast=float):
    return cast(os.environ.get(name, default))


# Tune these from Ethan's motor test numbers.
DRUM_STEPS = env("DRUM_STEPS", 400, int)        # small drum move per FEED (1600 = one motor turn)
DRUM_RPM = env("DRUM_RPM", 15)
DRUM_REVERSE = env("DRUM_REVERSE", 1, int) == 1  # BJ 2026-12-03: DIR high = counter-clockwise from the hopper (correct)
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
COLOR_DELTA = env("COLOR_DELTA", 30)            # colour step (0-255, any channel) between door and brick
MIN_BLOB_PCT = env("MIN_BLOB_PCT", 0.5)         # blob this big (% of the door crop) = a piece
CROP_MARGIN = env("CROP_MARGIN", 0.06)          # trim this share off each crop edge (camera shift)
SETTLE_PX = env("SETTLE_PX", 4)                 # blob centre moves less than this between photos = still
SAVE_DEBUG = env("SAVE_DEBUG", 1, int) == 1
DEBUG_DIR = os.path.expanduser(os.environ.get("DEBUG_DIR", "~/poc_debug"))
CHUTE_WAIT = env("CHUTE_WAIT", 4)                # s to wait when the laptop bridge drives the chute
CHUTE_TIMEOUT = env("CHUTE_TIMEOUT", 10)
REJECT_BIN = os.environ.get("REJECT_BIN") or os.environ.get("UNKNOWN_BIN") or sort_rules.REJECT_BIN  # unsure pieces go here
MIN_CONF = env("MIN_CONF", sort_rules.MIN_CONF)                    # part score (percent) below this -> reject
MIN_COLOR_CONF = env("MIN_COLOR_CONF", sort_rules.MIN_COLOR_CONF)  # colour score (percent) below this -> reject
RUN_LOG_DIR = os.path.expanduser(os.environ.get("RUN_LOG_DIR", "~/poc_runs"))
LIVE_STATE = os.environ.get("LIVE_STATE_URL", "https://bricked-api.adsuaracloud.com/live/state")
PAUSE_RETRY = env("PAUSE_RETRY", 5)                # s before trying again after a PAUSE (BJ: 60 s too long)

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
    """Finds a brick on the shut doors WITHOUT a remembered empty picture (BJ 2026-12-03: the camera
    shifts when the trays vibrate, so a fixed reference drifts and gives false pieces).

    Each photo on its own: crop the door area (minus a margin, so a shifted edge stays out), take the
    door colour as the median of the crop (the doors fill most of it), mark pixels whose colour differs
    from it by more than COLOR_DELTA on any channel (dark grey doors vs every LEGO colour, analysis
    2026-11-28), erase thin lines (door seam, edges) and keep the biggest blob. A blob bigger than
    MIN_BLOB_PCT of the crop is a piece. Only ever judged with the doors SHUT.
    """

    def __init__(self):
        os.makedirs(DEBUG_DIR, exist_ok=True)

    def measure(self, frame):
        c = cam.crop_tray(frame)
        h, w = c.shape[:2]
        m = int(min(h, w) * CROP_MARGIN)
        c = cv2.GaussianBlur(cv2.resize(c[m:h - m, m:w - m], (320, 240)), (5, 5), 0)
        door = np.median(c.reshape(-1, 3), axis=0)
        mask = (np.abs(c.astype(np.int16) - door).max(axis=2) > COLOR_DELTA).astype(np.uint8) * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
        n, lbl, stats, cents = cv2.connectedComponentsWithStats(mask)
        # a band across most of the crop is the edge of the window after a camera shift, not a brick
        keep = [i for i in range(1, n) if stats[i, cv2.CC_STAT_WIDTH] < 0.8 * 320 and stats[i, cv2.CC_STAT_HEIGHT] < 0.8 * 240]
        for i in range(1, n):
            if i not in keep:
                mask[lbl == i] = 0
        if not keep:
            return 0.0, None, c, mask
        i = max(keep, key=lambda j: stats[j, cv2.CC_STAT_AREA])
        return float(stats[i, cv2.CC_STAT_AREA]) / mask.size * 100.0, tuple(cents[i]), c, mask

    def colour(self, frame):
        """Rough colour name of the biggest blob (stage 1 has no /identify). The doors are
        neutral grey, so their colour is used to correct the camera's colour cast first."""
        pct, _, c, mask = self.measure(frame)
        if pct <= 0:
            return "no"
        inner = cv2.erode(mask, np.ones((5, 5), np.uint8))
        px = c[(inner if inner.any() else mask) > 0].astype(np.float32)
        door = np.median(c.reshape(-1, 3), axis=0).astype(np.float32) + 1
        bgr = np.clip(np.median(px, axis=0) * (door.mean() / door), 0, 255).astype(np.uint8)
        h, s_, v = cv2.cvtColor(bgr.reshape(1, 1, 3), cv2.COLOR_BGR2HSV)[0, 0]
        h = int(h) * 2  # OpenCV hue is 0-179
        if s_ < 60:
            return "white" if v > 170 else "light grey" if v > 110 else "dark grey" if v > 60 else "black"
        if v < 70:
            return "dark " + ("red" if h < 20 or h >= 330 else "blue" if 190 <= h < 260 else "green" if 80 <= h < 190 else "brown")
        for top, name in ((15, "red"), (40, "orange"), (70, "yellow"), (90, "lime"), (165, "green"),
                          (200, "teal"), (255, "blue"), (290, "purple"), (335, "pink"), (360, "red")):
            if h < top:
                return name
        return "red"

    def look(self):
        frame = cam.get_frame()
        return (frame,) + self.measure(frame)

    def save(self, tag, crop, mask, pct):
        if not SAVE_DEBUG:
            return
        side = np.hstack([crop, cv2.cvtColor(mask, cv2.COLOR_GRAY2BGR)])
        path = os.path.join(DEBUG_DIR, f"{time.strftime('%H%M%S')}_{tag}_{pct:.2f}.jpg")
        cv2.imwrite(path, side)
        log.info("  saved %s (left: what the camera sees, right: what counts as a piece)", path)

    def occupied(self):
        _, pct, _, crop, mask = self.look()
        if pct > MIN_BLOB_PCT:
            log.info("SEEN: blob %.2f %% of the doors (piece above %.2f %%)", pct, MIN_BLOB_PCT)
            self.save("seen", crop, mask, pct)
            return True
        return False

    def settle(self):
        stable, prev, end = 0, None, time.monotonic() + SETTLE_TIMEOUT
        log.info("SETTLE: waiting for the piece to stop (up to %.0f s)", SETTLE_TIMEOUT)
        while time.monotonic() < end:
            t = time.monotonic()
            frame, pct, cen, crop, mask = self.look()
            moved = np.hypot(cen[0] - prev[0], cen[1] - prev[1]) if (pct > MIN_BLOB_PCT and prev is not None) else None
            log.info("  settle photo: blob %.2f %%, moved %s px, took %.2f s", pct,
                     "-" if moved is None else f"{moved:.1f}", time.monotonic() - t)
            if moved is not None and moved < SETTLE_PX:
                stable += 1
                if stable >= cam.STABLE_FRAMES:
                    return frame
            else:
                stable = 0
            prev = cen if pct > MIN_BLOB_PCT else None
            time.sleep(0.25)
        return None

    def empty(self, tries=4):
        for _ in range(tries):
            _, pct, _, crop, mask = self.look()
            if pct < MIN_BLOB_PCT:
                return True
            time.sleep(0.25)
        log.warning("STILL THERE: blob %.2f %% after the drop", pct)
        self.save("still", crop, mask, pct)
        return False

    def check(self, n=10):
        """--check-camera: doors shut, prints what the detector sees and saves pictures."""
        for k in range(n):
            _, pct, cen, crop, mask = self.look()
            log.info("check %d: biggest blob %.2f %% (piece above %.2f %%)", k + 1, pct, MIN_BLOB_PCT)
            if k in (0, n - 1):
                self.save(f"check{k + 1}", crop, mask, pct)
            time.sleep(0.5)


class RunLog:
    """One CSV row per piece, written AFTER the drop, so a row means the piece really left the doors
    (or says that it did not). One file per start: the run id is the start time. Rejected pieces
    also get their photo saved next to the file, to see later why the camera was unsure."""

    FIELDS = ["run_id", "pass", "piece", "time", "name", "part_id", "part_score", "color", "color_score",
              "bin", "reject", "reject_reason", "chute_ok", "doors_clear", "seconds", "server_photo"]

    def __init__(self, pass_no=1, folder=None):
        self.run_id = time.strftime("%Y%m%d-%H%M%S")
        self.pass_no = pass_no
        self.folder = folder or RUN_LOG_DIR
        os.makedirs(self.folder, exist_ok=True)
        self.path = os.path.join(self.folder, f"run-{self.run_id}.csv")
        self.pieces = 0
        self.reasons = {}
        with open(self.path, "w", newline="") as f:
            csv.writer(f).writerow(self.FIELDS)
        log.info("RUN %s (pass %d): one row per piece in %s", self.run_id, pass_no, self.path)

    def add(self, result, decision, chute_ok, doors_clear, seconds, photo=None):
        self.pieces += 1
        reason = decision["reject_reason"]
        if decision["reject"]:
            self.reasons[reason] = self.reasons.get(reason, 0) + 1
            if photo is not None:
                cv2.imwrite(os.path.join(self.folder, f"run-{self.run_id}_{self.pieces:04d}_{reason}.jpg"), photo)
        row = [self.run_id, self.pass_no, self.pieces, time.strftime("%Y-%m-%d %H:%M:%S"),
               result.get("name", ""), result.get("part_id", ""), result.get("confidence", ""),
               result.get("color", ""), result.get("color_confidence", ""), decision["code"],
               int(decision["reject"]), reason, int(bool(chute_ok)), int(bool(doors_clear)),
               f"{seconds:.1f}", result.get("image_filename") or ""]
        with open(self.path, "a", newline="") as f:
            csv.writer(f).writerow(row)

    def summary(self):
        rejects = sum(self.reasons.values())
        if not self.pieces:
            return f"RUN {self.run_id}: no pieces"
        why = ", ".join(f"{n} {r}" for r, n in sorted(self.reasons.items())) or "none"
        return (f"RUN {self.run_id}: {self.pieces} pieces, {rejects} to the reject bin "
                f"({100.0 * rejects / self.pieces:.0f} %: {why}). Log: {self.path}")


def decide(result):
    """Bin for one /identify answer, with this run's cutoffs and reject bin."""
    return sort_rules.decide(result, MIN_CONF, MIN_COLOR_CONF, REJECT_BIN)


def pause(hw, why):
    hw.safe()
    log.error("PAUSE: %s. Fix it; trying again in %.0f s (Ctrl+C to stop).", why, PAUSE_RETRY)
    time.sleep(PAUSE_RETRY)


def drop(hw, doors):
    """Open, shut, then check the SHUT doors are clear (open doors show the chute, not the doors).
    True = the piece left the doors."""
    for attempt in (1, 2):
        hw.doors(True); time.sleep(DOOR_HOLD)
        hw.doors(False); time.sleep(0.3)
        if doors.empty():
            return True
        log.info("DROP: piece still on the doors, try %d", attempt)
    pause(hw, "piece still on the doors after 2 drops (see the 'still' picture)")
    return False


def run(hw, chute, runlog=None):
    doors = Doors()
    empty_feeds = 0
    hw.doors(False); time.sleep(0.3)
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
                name = doors.colour(frame)
                log.info("PIECE: %s piece settled on the doors (stage 1: colour only, no /identify, no chute)", name)
                drop(hw, doors)
                log.info("DONE: %s piece dropped in %.1f s", name, time.monotonic() - t0)
                quiet_since = time.monotonic()
                continue
            photo = cam.crop_tray(frame)
            try:
                result = cam.identify(photo, t0)
            except Exception as error:
                pause(hw, f"/identify failed ({error})")
                continue
            decision = decide(result)  # something is on the doors, so it always gets a bin
            code = decision["code"]
            if decision["reject"]:
                log.info("REJECT (%s): %s %s%%, colour %s %s%% -> reject bin %s, feed it through again",
                         decision["reject_reason"], result.get("name", "?"), result.get("confidence", "?"),
                         result.get("color", "?"), result.get("color_confidence", "?"), code)
            while bin_lifted(code):
                log.info("ROUTE: bin %s is lifted out; waiting", code); time.sleep(3)
            if not chute.cmd(code):
                if runlog:
                    runlog.add(result, decision, False, False, time.monotonic() - t0, photo)
                pause(hw, f"chute did not reach {code}")
                continue
            clear = drop(hw, doors)
            if runlog:
                runlog.add(result, decision, True, clear, time.monotonic() - t0, photo)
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
    ap.add_argument("--check-camera", action="store_true", help="no motors: print what the detector sees on the shut doors, save 2 pictures")
    ap.add_argument("--pass", dest="pass_no", type=int, default=1,
                    help="2 (or more) when the reject bin is being fed through again; written in the run log")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if a.check_camera:
        Doors().check()
        return
    hw = Hardware(a.dry_run, a.drum or os.environ.get("DRUM", "0") == "1")
    runlog = None if a.doors_only else RunLog(a.pass_no)
    if runlog:
        log.info("REJECT RULE: part score under %.0f %% or colour score under %.0f %% -> bin %s",
                 MIN_CONF, MIN_COLOR_CONF, REJECT_BIN)
    try:
        run(hw, Chute(a.chute), runlog)
    except KeyboardInterrupt:
        log.info("stopped")
    finally:
        hw.safe()
        if runlog:
            log.info(runlog.summary())


if __name__ == "__main__":
    main()
