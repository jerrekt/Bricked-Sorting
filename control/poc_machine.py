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

One-press sort (--sort, or the Sort button on the Live page through poc_manual.py --web):
  the same loop, but it ENDS. DONE_EMPTY_FEEDS feeds in a row that bring no piece = hopper, drum and
  trays are empty -> everything off, doors shut, summary. A fault it cannot fix alone (piece stuck on
  the doors, camera gone, chute silent, bin lifted out too long) stops the run with the reason instead
  of retrying forever. /identify down: 2 more tries, then the piece goes to the reject bin.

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
import math
import os
import signal
import sys
import threading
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
# One-press sort (run until done). Drum transit is about 40 s per piece, so 3 empty feeds (about 40 s)
# can trip before the first piece arrives: 8 feeds = 2 motor turns and about 105 s of shaking.
DONE_EMPTY_FEEDS = env("DONE_EMPTY_FEEDS", 8, int)
CAMERA_TRIES = env("CAMERA_TRIES", 5, int)         # photo fails this often in a row -> stop the run
IDENTIFY_TRIES = env("IDENTIFY_TRIES", 3, int)     # /identify tries per piece, then the piece is a reject
IDENTIFY_FAILS_MAX = env("IDENTIFY_FAILS_MAX", 3, int)  # pieces in a row lost to /identify errors -> stop
SETTLE_FAILS_MAX = env("SETTLE_FAILS_MAX", 5, int)  # something on the doors never goes still -> stop
DROP_TRIES = env("DROP_TRIES", 3, int)             # open/shut cycles per piece
BIN_WAIT_MAX = env("BIN_WAIT_MAX", 120)            # s to wait for a lifted bin before stopping

log = logging.getLogger("machine")


class Stop(Exception):
    """Someone pressed Stop (or the service is shutting down)."""


class NeedsUser(Exception):
    """The run cannot go on by itself; the text says what to fix."""


class Ctl:
    """Stop flag + status for one run. report() is called at every state change; a listener
    (poc_manual.py --web) sends it to the Live page. Plain runs only log."""

    def __init__(self, unattended=False, on_status=None):
        self.stop = threading.Event()
        self.unattended = unattended   # True: end when empty, stop on faults instead of retrying forever
        self.on_status = on_status
        self.status = {"state": "idle", "text": ""}

    def check(self):
        if self.stop.is_set():
            raise Stop()

    def nap(self, secs):
        """sleep that Stop can interrupt (at most 0.1 s late)."""
        for _ in range(int(math.ceil(max(0.0, secs) / 0.1))):
            self.check()
            time.sleep(min(0.1, secs))
        self.check()

    def report(self, state=None, text=None, **more):
        if state is not None:
            self.status["state"] = state
        if text is not None:
            self.status["text"] = text
        self.status.update(more)
        if self.on_status:
            try:
                self.on_status(dict(self.status))
            except Exception as error:  # status is nice to have; it must never stop the machine
                log.debug("status not sent (%s)", error)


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
        # initial_angle=None: no pulse until doors() is called. The default (0) is OPEN as built,
        # which dropped whatever lay on the doors at every start.
        self.servo = AngularServo(18, min_angle=0, max_angle=180, initial_angle=None,
                                  min_pulse_width=0.0005, max_pulse_width=0.0025)

    def feed(self, ctl=None):
        if not self.drum:
            return
        log.info("FEED: drum %d steps", DRUM_STEPS)
        if self.dry:
            return
        half = 60.0 / (DRUM_RPM * 1600) / 2
        self.en.on(); time.sleep(0.05)
        try:
            for i in range(DRUM_STEPS):
                if ctl and i % 50 == 0:
                    ctl.check()
                self.step.on(); time.sleep(half)
                self.step.off(); time.sleep(half)
        finally:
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
        """Trays off first, drum released, doors shut. One part failing must not skip the others."""
        if self.dry:
            return
        for step in (lambda: setattr(self.trays, "value", 0),
                     lambda: self.en.off() if self.drum else None,
                     self._shut):
            try:
                step()
            except Exception as error:
                log.error("safe(): %s", error)

    def _shut(self):
        self.servo.angle = safe_angle(DOOR_CLOSED); time.sleep(0.6); self.servo.detach()


class Chute:
    def __init__(self, port):
        self.s = None
        if port:
            import serial  # pyserial
            self.s = serial.Serial(port, 115200, timeout=0.2)
            time.sleep(2)  # Arduino resets when the port opens
            self.cmd("HOME")

    @property
    def wired(self):
        return self.s is not None

    def cmd(self, code, ctl=None):
        if not self.s:
            log.info("ROUTE: %s (laptop bridge moves the chute), waiting %.0f s", code, CHUTE_WAIT)
            ctl.nap(CHUTE_WAIT) if ctl else time.sleep(CHUTE_WAIT)
            return True
        try:
            return self._ask(code, ctl)
        except Stop:
            raise
        except Exception as error:  # USB unplugged and the like: a failed move, not a crash
            log.warning("ROUTE: chute serial error (%s)", error)
            return False

    def _ask(self, code, ctl):
        self.s.reset_input_buffer()
        self.s.write((code + "\n").encode())
        end = time.monotonic() + CHUTE_TIMEOUT
        while time.monotonic() < end:
            if ctl:
                ctl.check()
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

    def __init__(self, ctl=None):
        self.ctl = ctl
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
        """One photo + what the detector sees. A camera hiccup is retried; CAMERA_TRIES failures in a
        row raise NeedsUser (before, one timeout killed the whole run)."""
        for attempt in range(1, CAMERA_TRIES + 1):
            try:
                frame = cam.get_frame()
                return (frame,) + self.measure(frame)
            except (Stop, KeyboardInterrupt):
                raise
            except Exception as error:
                log.warning("CAMERA: no picture (%s), try %d of %d", error, attempt, CAMERA_TRIES)
                last = error
                if self.ctl:
                    self.ctl.check()
                time.sleep(1.0 if attempt < CAMERA_TRIES else 0)
        raise NeedsUser(f"the camera gave no picture {CAMERA_TRIES} times in a row ({last}). "
                        "Is bricked-camera-stream running?")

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
        self.bins = {}
        self.started = time.time()
        self.last = ""
        with open(self.path, "w", newline="") as f:
            csv.writer(f).writerow(self.FIELDS)
        log.info("RUN %s (pass %d): one row per piece in %s", self.run_id, pass_no, self.path)

    def add(self, result, decision, chute_ok, doors_clear, seconds, photo=None):
        self.pieces += 1
        reason = decision["reject_reason"]
        self.bins[decision["code"]] = self.bins.get(decision["code"], 0) + 1
        self.last = (f"{result.get('name') or '?'}, {result.get('color') or '?'} -> "
                     + (f"reject bin {decision['code']} ({reason})" if decision["reject"] else f"bin {decision['code']}"))
        if decision["reject"]:
            self.reasons[reason] = self.reasons.get(reason, 0) + 1
            if photo is not None:
                try:
                    cv2.imwrite(os.path.join(self.folder, f"run-{self.run_id}_{self.pieces:04d}_{reason}.jpg"), photo)
                except Exception as error:
                    log.warning("RUN LOG: reject photo not saved (%s)", error)
        row = [self.run_id, self.pass_no, self.pieces, time.strftime("%Y-%m-%d %H:%M:%S"),
               result.get("name", ""), result.get("part_id", ""), result.get("confidence", ""),
               result.get("color", ""), result.get("color_confidence", ""), decision["code"],
               int(decision["reject"]), reason, int(bool(chute_ok)), int(bool(doors_clear)),
               f"{seconds:.1f}", result.get("image_filename") or ""]
        try:
            with open(self.path, "a", newline="") as f:
                csv.writer(f).writerow(row)
        except OSError as error:  # a full SD card must not stop the sorting
            log.error("RUN LOG: row not written (%s)", error)

    def stats(self):
        """Numbers for the Live page status line."""
        minutes = max(time.time() - self.started, 1.0) / 60.0
        return {"run_id": self.run_id, "pass_no": self.pass_no, "pieces": self.pieces,
                "rejects": sum(self.reasons.values()), "reasons": dict(self.reasons), "bins": dict(self.bins),
                "last": self.last, "started": round(self.started, 1),
                "per_min": round(self.pieces / minutes, 1) if self.pieces else 0.0}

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


def pause(hw, why, ctl=None):
    """Make safe, then: a one-press run stops with the reason (NeedsUser); a hand-started run waits
    PAUSE_RETRY s and tries again, as before."""
    hw.safe()
    if ctl and ctl.unattended:
        raise NeedsUser(why)
    log.error("PAUSE: %s. Fix it; trying again in %.0f s (Ctrl+C to stop).", why, PAUSE_RETRY)
    if ctl:
        ctl.report("paused", why)
        ctl.nap(PAUSE_RETRY)
    else:
        time.sleep(PAUSE_RETRY)


def drop(hw, doors, ctl=None):
    """Open, shut, then check the SHUT doors are clear (open doors show the chute, not the doors).
    True = the piece left the doors. The last try holds the doors open twice as long."""
    ctl = ctl or Ctl()
    for attempt in range(1, DROP_TRIES + 1):
        hw.doors(True); ctl.nap(DOOR_HOLD * (2 if attempt == DROP_TRIES else 1))
        hw.doors(False); ctl.nap(0.3)
        if doors.empty():
            return True
        log.info("DROP: piece still on the doors, try %d of %d", attempt, DROP_TRIES)
    return False


def identify_piece(photo, t0, ctl):
    """/identify with retries on the SAME photo. None = the server did not answer."""
    for attempt in range(1, IDENTIFY_TRIES + 1):
        try:
            return cam.identify(photo, t0)
        except Stop:
            raise
        except Exception as error:
            log.warning("IDENTIFY: failed (%s), try %d of %d", error, attempt, IDENTIFY_TRIES)
            if attempt < IDENTIFY_TRIES:
                ctl.nap(2)
    return None


def preflight():
    """Checks before any motor moves (one-press sort). Returns what is wrong as text, or None."""
    url = getattr(cam, "IDENTIFY_URL", "")
    if not url or "unused.invalid" in url:
        return "IDENTIFY_URL is not set on the Pi (~/.bricked_camera.env)"
    try:
        first = cam.get_frame()
        frozen = True
        for _ in range(3):  # a live camera never gives the same picture twice (sensor noise)
            time.sleep(0.5)
            if not np.array_equal(first, cam.get_frame()):
                frozen = False
                break
    except Exception as error:
        return f"no picture from the camera ({error}). Is bricked-camera-stream running?"
    if frozen:
        return "the camera picture is frozen (same photo 4 times). Restart bricked-camera-stream."
    try:
        cam.requests.get(url, timeout=6)  # any HTTP answer will do (405 = it only takes POST)
    except Exception as error:
        return f"the identify server does not answer ({error})"
    return None


def run(hw, chute, runlog=None, ctl=None):
    """The loop. Hand-started: runs until Ctrl+C. One-press (ctl.unattended): returns "done" when
    DONE_EMPTY_FEEDS feeds in a row brought no piece, raises NeedsUser when it cannot go on alone,
    raises Stop when Stop was pressed. The caller makes the machine safe."""
    ctl = ctl or Ctl()
    doors = Doors(ctl)
    empty_feeds = settle_fails = identify_fails = 0
    limit = DONE_EMPTY_FEEDS if ctl.unattended else MAX_EMPTY_FEEDS

    def status(state, text=""):
        ctl.report(state, text, **(runlog.stats() if runlog else {}))

    hw.doors(False); ctl.nap(0.3)
    while True:
        status("sorting", "feeding from the drum" if hw.drum else "shaking the trays")
        hw.feed(ctl)
        dropped_any = False
        quiet_since = time.monotonic()
        while time.monotonic() - quiet_since < EMPTY_TIMEOUT:
            status("sorting", "shaking the trays, watching the doors" if not empty_feeds else
                   f"no piece for a while (empty feed {empty_feeds} of {limit})")
            hw.trays_on(True)
            try:
                ctl.nap(max(0.0, TRAY_ON - TRAY_KICK))
            finally:
                hw.trays_on(False)
            ctl.nap(TRAY_OFF)
            if not doors.occupied():
                continue
            frame = doors.settle()
            if frame is None:
                settle_fails += 1
                quiet_since = time.monotonic()  # something is on the doors: do not feed more on top of it
                log.info("SETTLE: piece kept moving (%d of %d); shaking on", settle_fails, SETTLE_FAILS_MAX)
                if settle_fails >= SETTLE_FAILS_MAX:
                    settle_fails = 0
                    pause(hw, "something on the doors never goes still (a wedged piece, dust, or the light changed). "
                              "Look at the newest 'seen' picture in ~/poc_debug", ctl)
                continue
            settle_fails = 0
            t0 = time.monotonic()
            if DOORS_ONLY:
                name = doors.colour(frame)
                log.info("PIECE: %s piece settled on the doors (stage 1: colour only, no /identify, no chute)", name)
                if drop(hw, doors, ctl):
                    dropped_any = True
                    log.info("DONE: %s piece dropped in %.1f s", name, time.monotonic() - t0)
                else:
                    pause(hw, f"piece still on the doors after {DROP_TRIES} drops (see the 'still' picture)", ctl)
                quiet_since = time.monotonic()
                continue
            photo = cam.crop_tray(frame)
            status("sorting", "piece on the doors: identifying")
            result = identify_piece(photo, t0, ctl)
            if result is None:
                identify_fails += 1
                if not ctl.unattended or identify_fails >= IDENTIFY_FAILS_MAX:
                    identify_fails = 0
                    quiet_since = time.monotonic()
                    pause(hw, "the identify server is not answering; the piece is still on the doors", ctl)
                    continue
                # one-press: keep going, this piece goes to the reject bin to be fed through again
                result = {"name": "", "color": "", "bin": ""}
                decision = dict(decide(result), code=REJECT_BIN, reject=True, reject_reason="identify_error")
            else:
                identify_fails = 0
                decision = decide(result)  # something is on the doors, so it always gets a bin
            code = decision["code"]
            if decision["reject"]:
                log.info("REJECT (%s): %s %s%%, colour %s %s%% -> reject bin %s, feed it through again",
                         decision["reject_reason"], result.get("name", "?"), result.get("confidence", "?"),
                         result.get("color", "?"), result.get("color_confidence", "?"), code)
            waited = 0.0
            while bin_lifted(code):
                log.info("ROUTE: bin %s is lifted out; waiting", code)
                status("waiting", f"bin {code} is lifted out: put it back")
                ctl.nap(3); waited += 3
                if waited >= BIN_WAIT_MAX:
                    waited = 0.0
                    pause(hw, f"bin {code} has been out for {BIN_WAIT_MAX:.0f} s (or its switch wire is off)", ctl)
            if not (chute.cmd(code, ctl) or chute.cmd(code, ctl)):  # one retry
                if runlog:
                    runlog.add(result, decision, False, False, time.monotonic() - t0, photo)
                quiet_since = time.monotonic()
                pause(hw, f"chute did not reach {code}; the piece is still on the doors", ctl)
                continue
            clear = drop(hw, doors, ctl)
            if runlog:
                runlog.add(result, decision, True, clear, time.monotonic() - t0, photo)
            quiet_since = time.monotonic()
            if not clear:
                pause(hw, f"piece still on the doors after {DROP_TRIES} drops (see the 'still' picture)", ctl)
                continue
            dropped_any = True
            log.info("DONE: %s -> %s in %.1f s", result.get("name", "?"), code, time.monotonic() - t0)
        log.info("TRAYS EMPTY: no piece for %.0f s", EMPTY_TIMEOUT)
        if not hw.drum and not ctl.unattended:
            log.info("no drum: put more bricks on V1; shaking on")
            continue
        empty_feeds = 0 if dropped_any else empty_feeds + 1
        if empty_feeds >= limit:
            if ctl.unattended:
                log.info("FINISHED: %d feeds in a row brought nothing (hopper empty, or the drum is jammed)", empty_feeds)
                return "done"
            pause(hw, f"{empty_feeds} feeds in a row brought nothing (hopper empty or drum jammed?)", ctl)
            empty_feeds = 0


def sort_until_done(hw, chute, runlog, ctl):
    """One whole one-press run: checks, loop, and ALWAYS trays off / doors shut at the end.
    Returns (state, text): done, stopped, paused (needs a person) or error."""
    ctl.unattended = True
    try:
        ctl.report("checking", "checking the camera and the identify server")
        problem = preflight()
        if problem:
            raise NeedsUser(problem)
        run(hw, chute, runlog, ctl)
        out = ("done", "Finished: nothing more is coming out of the hopper (if bricks are still in it, the drum is jammed).")
    except Stop:
        out = ("stopped", "Stopped by the Stop button.")
    except NeedsUser as need:
        out = ("paused", f"Stopped, needs you: {need}. Fix it, then press Sort again.")
    except Exception as error:  # a bug or a dead USB port: say so on the page instead of dying silently
        log.exception("sort crashed")
        out = ("error", f"Stopped on an error: {error}")
    finally:
        hw.safe()
    log.info("SORT %s: %s", out[0].upper(), out[1])
    if runlog:
        log.info(runlog.summary())
    ctl.report(out[0], out[1], **(runlog.stats() if runlog else {}))
    return out


def stop_on_signals():
    """systemctl stop and a dropped SSH session send SIGTERM / SIGHUP: treat them like Ctrl+C,
    so the finally blocks run (trays off, doors shut)."""
    def handler(signum, frame):
        raise KeyboardInterrupt
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chute", help="chute Arduino serial port, like /dev/ttyACM0 (default: laptop bridge)")
    ap.add_argument("--dry-run", action="store_true", help="no motors; camera and /identify only")
    ap.add_argument("--doors-only", action="store_true", help="stage 1: trays + doors only, no /identify, no chute")
    ap.add_argument("--drum", action="store_true", help="also run the drum (off until stage 3)")
    ap.add_argument("--sort", action="store_true",
                    help="one-press sort: drum on, run until the hopper is empty, then stop (same as the Live page Sort button)")
    ap.add_argument("--check-camera", action="store_true", help="no motors: print what the detector sees on the shut doors, save 2 pictures")
    ap.add_argument("--pass", dest="pass_no", type=int, default=1,
                    help="2 (or more) when the reject bin is being fed through again; written in the run log")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    stop_on_signals()
    if a.check_camera:
        Doors().check()
        return
    hw = Hardware(a.dry_run, a.drum or a.sort or os.environ.get("DRUM", "0") == "1")
    runlog = None if a.doors_only else RunLog(a.pass_no)
    if runlog:
        log.info("REJECT RULE: part score under %.0f %% or colour score under %.0f %% -> bin %s",
                 MIN_CONF, MIN_COLOR_CONF, REJECT_BIN)
    ctl = Ctl()
    try:
        if a.sort:
            sort_until_done(hw, Chute(a.chute), runlog, ctl)
            return
        run(hw, Chute(a.chute), runlog, ctl)
    except KeyboardInterrupt:
        log.info("stopped")
    except NeedsUser as need:
        log.error("STOPPED: %s", need)
    finally:
        hw.safe()
        if runlog and not a.sort:
            log.info(runlog.summary())


if __name__ == "__main__":
    main()
