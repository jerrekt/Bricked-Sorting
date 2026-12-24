#!/usr/bin/env python3
"""Bricked Sorting POC: manual machine control, from the keyboard or from the Live page buttons.

Commands (type one and press Enter, or press the button on the Live page):
  s [secs]    shake trays V1 + V2 (default 1 s at TRAY_DUTY, never above TRAY_MAX)
  o           open the doors            c   close the doors
  d           drop: open, wait, close, then check the doors are clear
  l           look: photo of the doors -> blob %, colour, saved picture
  i           identify: photo of the doors -> /identify -> piece name + bin
  a           auto one piece: shake in 1 s steps until a piece is seen (max 20 s), wait till still,
              then identify (doors stay shut; drop it with d)
  f [steps]   drum feed (only with --drum; default DRUM_STEPS)
  x           stop: trays off, doors shut, drum released (also ends a running sort)
  sort [pass] ONE-PRESS SORT: drum feeds, trays shake, every piece is identified and dropped, until
              nothing more comes out of the hopper. Then everything stops by itself. x stops it early.
              While it runs, only x is accepted. "sort 2" marks the run as a reject-bin re-feed.
  h           this help             q   quit

Run on the Pi (same settings file as the machine loop):
  set -a; . ~/.bricked_camera.env; set +a
  python3 control/poc_manual.py            # keyboard; add --drum to allow f
  python3 control/poc_manual.py --web      # Live page buttons (needs BRICKED_MACHINE_TOKEN)
  bash control/setup_machine.sh            # once: runs "--web --drum" at every boot (bricked-machine service)
Uses the same pins, angles and detector as control/poc_machine.py.
"""
import argparse
import logging
import os
import subprocess
import sys
import threading
import time

os.environ.setdefault("IDENTIFY_URL", "")  # only needed for i / a
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import poc_machine as pm  # noqa: E402
cam = pm.cam

log = logging.getLogger("manual")
LIVE_API = os.environ.get("LIVE_API", "https://bricked-api.adsuaracloud.com").rstrip("/")
WEB_NAMES = {"shake": "s", "open": "o", "close": "c", "drop": "d", "look": "l",
             "identify": "i", "auto": "a", "feed": "f", "stop": "x", "sort": "sort"}
LOST_SERVER_STOP = float(os.environ.get("LOST_SERVER_STOP", 120))  # s without the server during a sort -> stop (the Stop button could not reach us)
CAMERA_LOOP_UNIT = os.environ.get("CAMERA_LOOP_UNIT", "bricked-camera")  # must not run during a sort (every piece would be sent twice)


class Machine:
    def __init__(self, drum, chute_port=None, dry=False, on_status=None):
        self.drum = drum
        self.chute_port = chute_port
        self.on_status = on_status   # called with the status dict at every change during a sort
        self.hw = pm.Hardware(dry, drum)
        self.doors = pm.Doors()
        self.hw.doors(False)
        self.ctl = None              # the running sort's stop flag + status
        self.thread = None
        self.runlog = None
        self.loop_was_on = False

    # ----- one-press sort: runs in its own thread so Stop can still get through -----
    def sorting(self):
        return bool(self.thread and self.thread.is_alive())

    def start_sort(self, pass_no=1):
        if self.sorting():
            return False, "already sorting (press Stop first)"
        self.ctl = pm.Ctl(unattended=True, on_status=self.on_status)
        self.thread = threading.Thread(target=self._sort, args=(max(1, int(pass_no or 1)),), daemon=True)
        self.thread.start()
        return True, ("sorting started: runs until the hopper is empty" + ("" if self.drum else
                      " (drum is OFF: only what is on the trays gets sorted)"))

    def _sort(self, pass_no):
        ctl = self.ctl
        try:
            self._camera_loop(False)
            chute = pm.Chute(self.chute_port)
            self.runlog = pm.RunLog(pass_no)
            ctl.status["chute"] = "usb" if chute.wired else "none"
            pm.sort_until_done(self.hw, chute, self.runlog, ctl)
        except Exception as error:  # chute port missing, run log folder not writable
            log.exception("sort could not start")
            self.hw.safe()
            ctl.report("error", f"Sort could not start: {error}")
        finally:
            self._camera_loop(True)

    def stop_sort(self, wait=45):
        """Stop button: flag the loop, wait until it has made the machine safe."""
        if not self.sorting():
            return False
        self.ctl.stop.set()
        self.thread.join(wait)
        return True

    def _camera_loop(self, on):
        """The old camera loop (bricked-camera) and a sort must never run together. Stop it for the
        sort and start it again afterwards, only if it was running."""
        if self.hw.dry:
            return
        try:
            if not on:
                self.loop_was_on = subprocess.run(["systemctl", "is-active", "--quiet", CAMERA_LOOP_UNIT]).returncode == 0
                if self.loop_was_on:
                    subprocess.run(["sudo", "-n", "systemctl", "stop", CAMERA_LOOP_UNIT], check=True, timeout=20)
                    log.info("stopped %s for the sort", CAMERA_LOOP_UNIT)
            elif self.loop_was_on:
                subprocess.run(["sudo", "-n", "systemctl", "start", CAMERA_LOOP_UNIT], check=False, timeout=20)
                log.info("started %s again", CAMERA_LOOP_UNIT)
        except Exception as error:
            if not on:
                raise RuntimeError(f"could not stop the {CAMERA_LOOP_UNIT} service ({error}); "
                                   f"run: sudo systemctl stop {CAMERA_LOOP_UNIT}")
            log.warning("could not start %s again (%s)", CAMERA_LOOP_UNIT, error)

    def shake(self, secs):
        secs = max(0.1, min(secs, 30))
        self.hw.trays_on(True)
        try:
            time.sleep(secs)
        finally:
            self.hw.trays_on(False)
        return f"shook {secs:.1f} s at {pm.TRAY_DUTY * 100:.0f} %"

    def look(self, save=True):
        frame, pct, _, crop, mask = self.doors.look()
        piece = pct > pm.MIN_BLOB_PCT
        if save or piece:
            self.doors.save("look", crop, mask, pct)
        text = f"{self.doors.colour(frame)} piece on the doors ({pct:.1f} %)" if piece else f"doors empty ({pct:.2f} %)"
        return frame, piece, text

    def identify(self, frame):
        if not cam.IDENTIFY_URL:
            return False, "IDENTIFY_URL is not set (load ~/.bricked_camera.env first)"
        t0 = time.monotonic()
        try:
            r = cam.identify(cam.crop_tray(frame), t0)
        except Exception as error:
            return False, f"identify failed: {error}"
        if str(r.get("bin", "")).upper() == "NO_LEGO":
            return True, "identify: no LEGO seen"
        d = pm.decide(r)
        where = f"REJECT bin {d['code']} ({d['reject_reason']})" if d["reject"] else f"bin {d['code']}"
        return True, (f"{r.get('name', '?')} {r.get('confidence', '?')} %, {r.get('color', '?')} "
                      f"{r.get('color_confidence', '?')} % -> {where}, {time.monotonic() - t0:.1f} s")

    def drop(self):
        self.hw.doors(True); time.sleep(pm.DOOR_HOLD); self.hw.doors(False); time.sleep(0.3)
        return (True, "dropped, doors clear") if self.doors.empty() else (False, "piece STILL on the doors (drop again)")

    def auto(self):
        end = time.monotonic() + 20
        while time.monotonic() < end:
            self.shake(pm.TRAY_ON)
            time.sleep(pm.TRAY_OFF)
            frame, piece, _ = self.look(save=False)
            if piece:
                still = self.doors.settle()
                if still is None:
                    return False, "piece kept moving; try auto again"
                ok, text = self.identify(still)
                return ok, f"{self.doors.colour(still)} piece settled. {text}. Press Drop to drop it."
        return False, "no piece in 20 s: put bricks on V1"

    def run(self, cmd, arg=None):
        """One command -> (ok, text). Never raises for a bad command."""
        if cmd == "x" and self.stop_sort():
            done = not self.sorting()
            if not done:
                self.hw.safe()  # still inside a slow /identify call: make it safe from here
            return True, "sort stopped: trays off, doors shut" + ("" if done else " (the loop is finishing its last server call)")
        if cmd == "sort":
            return self.start_sort(arg or 1)
        if self.sorting():
            return False, "sorting: only Stop works until it finishes"
        if cmd == "s":
            return True, self.shake(arg or pm.TRAY_ON)
        if cmd == "o":
            self.hw.doors(True); return True, "doors open"
        if cmd == "c":
            self.hw.doors(False); return True, "doors shut"
        if cmd == "d":
            return self.drop()
        if cmd == "l":
            return True, self.look()[2]
        if cmd == "i":
            return self.identify(cam.get_frame())
        if cmd == "a":
            return self.auto()
        if cmd == "f":
            if not self.drum:
                return False, "drum is off: restart with --drum"
            steps = int(arg or pm.DRUM_STEPS)
            old, pm.DRUM_STEPS = pm.DRUM_STEPS, steps
            try:
                self.hw.feed()
            finally:
                pm.DRUM_STEPS = old
            return True, f"drum fed {steps} steps"
        if cmd == "x":
            self.hw.safe(); return True, "stopped: trays off, doors shut"
        return False, "unknown command (h for help)"


def keyboard(m):
    print(__doc__.split("Run on the Pi")[0])
    while True:
        try:
            parts = input("> ").strip().split()
        except EOFError:
            return
        if not parts:
            continue
        cmd = parts[0].lower()
        if cmd == "q":
            m.stop_sort()
            return
        if cmd == "h":
            print(__doc__.split("Run on the Pi")[0]); continue
        try:
            arg = float(parts[1]) if len(parts) > 1 else None
        except ValueError:
            print("the number after the letter is not a number"); continue
        ok, text = m.run(cmd, arg)
        print(("" if ok else "!! ") + text)


def web(m):
    import requests
    token = os.environ.get("BRICKED_MACHINE_TOKEN", "")
    if len(token) < 24:
        raise SystemExit("set BRICKED_MACHINE_TOKEN (the same value as on the server)")
    headers = {"Authorization": "Bearer " + token, "User-Agent": "bricked-machine"}
    s = requests.Session()
    s.headers.update(headers)
    sent = {"at": 0.0, "key": None}

    def post_status(st):
        """Sort thread -> server -> Live page. At once when the state or the piece count changes,
        else every 2 s (also the heartbeat that keeps the page showing "sorting")."""
        key = (st.get("state"), st.get("pieces"))
        now = time.monotonic()
        if key == sent["key"] and now - sent["at"] < 2:
            return
        sent.update(at=now, key=key)
        requests.post(LIVE_API + "/live/machine/status", json=st, headers=headers, timeout=5)

    m.on_status = post_status
    last_ok = time.monotonic()
    log.info("waiting for Live page buttons from %s (Ctrl+C to stop)", LIVE_API)
    while True:
        try:
            r = s.get(LIVE_API + "/live/machine/next", params={"wait": 20}, timeout=30)
            r.raise_for_status()
            job = r.json()
            last_ok = time.monotonic()
        except Exception as error:
            log.warning("server not reachable (%s); retrying in 3 s", error)
            if m.sorting() and time.monotonic() - last_ok > LOST_SERVER_STOP:
                log.error("no server for %.0f s: stopping the sort (the Stop button could not reach the Pi)", LOST_SERVER_STOP)
                m.stop_sort()
            time.sleep(3)
            continue
        if not job:
            continue
        cmd = WEB_NAMES.get(job.get("cmd"), "?")
        log.info("button: %s %s (by %s)", job.get("cmd"), job.get("arg") or "", job.get("by", "?"))
        try:
            ok, text = m.run(cmd, job.get("arg") or None)
        except Exception as error:  # a camera or motor error must not kill the listener
            ok, text = False, f"error: {error}"
        log.info("  -> %s", text)
        try:
            s.post(LIVE_API + "/live/machine/result", json={"id": job["id"], "ok": ok, "text": text}, timeout=10)
        except Exception as error:
            log.warning("could not send the result (%s)", error)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--drum", action="store_true", help="allow the drum feed command")
    ap.add_argument("--web", action="store_true", help="take commands from the Live page buttons")
    ap.add_argument("--chute", default=os.environ.get("CHUTE_PORT") or None,
                    help="chute Arduino serial port for sort, like /dev/ttyACM0 (default: CHUTE_PORT, else none)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    pm.stop_on_signals()  # systemctl stop -> same as Ctrl+C -> trays off, doors shut
    m = Machine(a.drum or os.environ.get("DRUM", "0") == "1", a.chute)
    try:
        web(m) if a.web else keyboard(m)
    except KeyboardInterrupt:
        pass
    finally:
        m.stop_sort(10)
        m.hw.safe()
        print("stopped: trays off, doors shut")


if __name__ == "__main__":
    main()
