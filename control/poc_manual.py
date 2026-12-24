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
  x           stop: trays off, doors shut, drum released
  h           this help             q   quit

Run on the Pi (same settings file as the machine loop):
  set -a; . ~/.bricked_camera.env; set +a
  python3 control/poc_manual.py            # keyboard; add --drum to allow f
  python3 control/poc_manual.py --web      # Live page buttons (needs BRICKED_MACHINE_TOKEN)
Uses the same pins, angles and detector as control/poc_machine.py.
"""
import argparse
import logging
import os
import sys
import time

os.environ.setdefault("IDENTIFY_URL", "")  # only needed for i / a
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import poc_machine as pm  # noqa: E402
cam = pm.cam

log = logging.getLogger("manual")
LIVE_API = os.environ.get("LIVE_API", "https://bricked-api.adsuaracloud.com").rstrip("/")
WEB_NAMES = {"shake": "s", "open": "o", "close": "c", "drop": "d", "look": "l",
             "identify": "i", "auto": "a", "feed": "f", "stop": "x"}


class Machine:
    def __init__(self, drum):
        self.drum = drum
        self.hw = pm.Hardware(False, drum)
        self.doors = pm.Doors()
        self.hw.doors(False)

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
    s = requests.Session()
    s.headers.update({"Authorization": "Bearer " + token, "User-Agent": "bricked-machine"})
    log.info("waiting for Live page buttons from %s (Ctrl+C to stop)", LIVE_API)
    while True:
        try:
            r = s.get(LIVE_API + "/live/machine/next", params={"wait": 20}, timeout=30)
            r.raise_for_status()
            job = r.json()
        except Exception as error:
            log.warning("server not reachable (%s); retrying in 3 s", error)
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
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    m = Machine(a.drum)
    try:
        web(m) if a.web else keyboard(m)
    except KeyboardInterrupt:
        pass
    finally:
        m.hw.safe()
        print("stopped: trays off, doors shut")


if __name__ == "__main__":
    main()
