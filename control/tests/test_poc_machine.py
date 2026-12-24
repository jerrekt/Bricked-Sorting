"""Run: python3 -m pytest control/tests   (needs opencv + numpy + requests, like the loop itself; no Pi needed).
Drives the real run() loop with a fake camera, fake /identify and no motors."""
import csv
import os
import sys

import pytest

pytest.importorskip("cv2")
np = pytest.importorskip("numpy")
pytest.importorskip("requests")

os.environ.setdefault("IDENTIFY_URL", "http://unused.invalid")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import poc_machine as pm  # noqa: E402

FRAME = np.zeros((48, 64, 3), np.uint8)
ANSWERS = [  # what /identify says for 5 pieces in a row
    {"name": "Brick 2 x 4", "confidence": 91.0, "color": "Red", "color_confidence": 88.0, "bin": "BRICK_RED", "image_filename": "a.jpg"},
    {"name": "Brick 2 x 4", "confidence": 45.0, "color": "Red", "color_confidence": 88.0, "bin": "OTHER_RED"},
    {"name": "Tile 1 x 2", "confidence": 80.0, "color": "Bright Pink", "color_confidence": 5.0, "bin": "OTHER_SPECIAL"},
    {"name": "Unknown LEGO", "confidence": 0, "color": "Unknown", "color_confidence": 0, "bin": "NO_LEGO"},
    {"name": "Slope 45 2 x 2", "confidence": 77.0, "color": "Tan", "color_confidence": 70.0, "bin": "OTHER_BROWN"},
]


class FakeChute:
    wired = False

    def __init__(self, ok=True):
        self.codes = []
        self.ok = ok

    def cmd(self, code, ctl=None):
        self.codes.append(code)
        return self.ok


def test_loop_routes_rejects_and_logs_one_row_per_piece(tmp_path, monkeypatch):
    answers = iter(ANSWERS)

    def identify(photo, t0):
        try:
            return dict(next(answers))
        except StopIteration:
            raise KeyboardInterrupt  # no more test pieces: stop the loop like Ctrl+C

    monkeypatch.setattr(pm.cam, "identify", identify)
    monkeypatch.setattr(pm.cam, "crop_tray", lambda frame: frame)
    monkeypatch.setattr(pm.Doors, "occupied", lambda self: True)
    monkeypatch.setattr(pm.Doors, "settle", lambda self: FRAME)
    monkeypatch.setattr(pm.Doors, "empty", lambda self, tries=4: True)
    monkeypatch.setattr(pm, "bin_lifted", lambda code: False)
    monkeypatch.setattr(pm, "DEBUG_DIR", str(tmp_path / "debug"))
    for name in ("TRAY_ON", "TRAY_OFF", "DOOR_HOLD", "TRAY_KICK"):
        monkeypatch.setattr(pm, name, 0)
    monkeypatch.setattr(pm.time, "sleep", lambda s: None)

    chute, runlog = FakeChute(), pm.RunLog(pass_no=2, folder=str(tmp_path))
    with pytest.raises(KeyboardInterrupt):
        pm.run(pm.Hardware(dry_run=True), chute, runlog)

    # the chute only ever gets floor-slot codes, never BRICK_RED-style names
    assert chute.codes == ["1-1", pm.REJECT_BIN, pm.REJECT_BIN, pm.REJECT_BIN, "2-8"]
    rows = list(csv.DictReader(open(runlog.path)))
    assert [r["bin"] for r in rows] == chute.codes
    assert [r["reject_reason"] for r in rows] == ["", "low_part_score", "low_color_score", "no_match", ""]
    assert [r["reject"] for r in rows] == ["0", "1", "1", "1", "0"]
    assert {r["run_id"] for r in rows} == {runlog.run_id} and {r["pass"] for r in rows} == {"2"}
    assert all(r["chute_ok"] == "1" and r["doors_clear"] == "1" for r in rows)
    assert rows[0]["server_photo"] == "a.jpg" and rows[0]["part_score"] == "91.0"
    photos = sorted(f for f in os.listdir(tmp_path) if f.endswith(".jpg"))
    assert len(photos) == 3 and photos[0].endswith("_0002_low_part_score.jpg")   # every reject keeps its photo
    assert "5 pieces, 3 to the reject bin (60 %" in runlog.summary()


# ---------- one-press sort (run until done) ----------

GOOD = {"name": "Brick 2 x 4", "confidence": 91.0, "color": "Red", "color_confidence": 88.0, "bin": "BRICK_RED"}


class Clock:
    """Fake time: sleep() moves monotonic() forward, so 12 s timeouts pass at once."""
    def __init__(self):
        self.t = 1000.0

    def sleep(self, s):
        self.t += max(s, 0.01)

    def monotonic(self):
        return self.t


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    """A machine with no motors, a fake clock and a queue of pieces. rig.pieces = /identify answers
    still to arrive on the doors (an Exception instance = /identify fails for that try)."""
    class Rig:
        pieces = []
        on_doors = False
        stuck = False       # True: the piece never leaves the doors
        states = []
    r = Rig()
    r.pieces, r.states = [], []
    clock = Clock()
    monkeypatch.setattr(pm.time, "sleep", clock.sleep)
    monkeypatch.setattr(pm.time, "monotonic", clock.monotonic)

    def occupied(self):
        if not r.on_doors and r.pieces:
            r.on_doors = True
        return r.on_doors

    def empty(self, tries=4):
        if not r.stuck:
            r.on_doors = False
        return not r.on_doors

    def identify(photo, t0):
        answer = r.pieces.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    monkeypatch.setattr(pm.Doors, "occupied", occupied)
    monkeypatch.setattr(pm.Doors, "settle", lambda self: FRAME)
    monkeypatch.setattr(pm.Doors, "empty", empty)
    monkeypatch.setattr(pm.cam, "identify", identify)
    monkeypatch.setattr(pm.cam, "crop_tray", lambda frame: frame)
    monkeypatch.setattr(pm, "bin_lifted", lambda code: False)
    monkeypatch.setattr(pm, "preflight", lambda: None)
    monkeypatch.setattr(pm, "DEBUG_DIR", str(tmp_path / "debug"))
    r.hw = pm.Hardware(dry_run=True, drum=True)
    r.feeds = []
    monkeypatch.setattr(r.hw, "feed", lambda ctl=None: r.feeds.append(1))
    r.log = pm.RunLog(folder=str(tmp_path))
    r.ctl = pm.Ctl(on_status=lambda st: r.states.append(st["state"]))
    r.go = lambda chute=None: pm.sort_until_done(r.hw, chute or FakeChute(), r.log, r.ctl)
    return r


def test_sort_ends_by_itself_when_the_hopper_is_empty(rig):
    rig.pieces = [GOOD, GOOD, GOOD]
    state, text = rig.go()
    assert state == "done" and "Finished" in text
    assert rig.log.pieces == 3 and rig.log.bins == {"1-1": 3}
    # the 3 pieces came in the first feed; then DONE_EMPTY_FEEDS empty feeds before it calls it done
    assert len(rig.feeds) == 1 + pm.DONE_EMPTY_FEEDS
    assert rig.states[0] == "checking" and rig.states[-1] == "done"
    assert rig.ctl.status["pieces"] == 3 and rig.ctl.status["rejects"] == 0


def test_sort_stops_for_a_piece_stuck_on_the_doors_instead_of_looping(rig):
    rig.pieces = [GOOD, GOOD]
    rig.stuck = True
    state, text = rig.go()
    assert state == "paused" and "still on the doors" in text
    rows = list(csv.DictReader(open(rig.log.path)))
    assert len(rows) == 1 and rows[0]["doors_clear"] == "0"   # identified once, not over and over
    assert len(rig.pieces) == 1


def test_sort_sends_a_piece_to_the_reject_bin_when_identify_is_down(rig):
    down = RuntimeError("503")
    rig.pieces = [down] * pm.IDENTIFY_TRIES + [GOOD]
    state, _ = rig.go()
    assert state == "done"
    rows = list(csv.DictReader(open(rig.log.path)))
    assert [(r["bin"], r["reject_reason"]) for r in rows] == [(pm.REJECT_BIN, "identify_error"), ("1-1", "")]


def test_sort_stops_when_identify_stays_down(rig):
    rig.pieces = [RuntimeError("503")] * (pm.IDENTIFY_TRIES * pm.IDENTIFY_FAILS_MAX)
    state, text = rig.go()
    assert state == "paused" and "identify server" in text
    assert rig.log.pieces == pm.IDENTIFY_FAILS_MAX - 1


def test_sort_stops_when_the_chute_does_not_answer(rig):
    rig.pieces = [GOOD]
    chute = FakeChute(ok=False)
    state, text = rig.go(chute)
    assert state == "paused" and "chute did not reach 1-1" in text
    assert chute.codes == ["1-1", "1-1"]   # one retry


def test_stop_button_ends_the_sort_and_reports_stopped(rig):
    rig.pieces = [GOOD] * 50
    seen = []

    def on_status(st):
        seen.append(st["state"])
        if st.get("pieces", 0) >= 2:
            rig.ctl.stop.set()
    rig.ctl.on_status = on_status
    state, _ = rig.go()
    assert state == "stopped" and seen[-1] == "stopped"
    assert rig.log.pieces == 2


def test_preflight_failure_moves_nothing(rig, monkeypatch):
    monkeypatch.setattr(pm, "preflight", lambda: "no picture from the camera (timeout)")
    rig.pieces = [GOOD]
    state, text = rig.go()
    assert state == "paused" and "no picture from the camera" in text and rig.feeds == []


def test_camera_hiccup_is_retried_then_stops(monkeypatch):
    calls = []

    def get_frame():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("timeout")
        return FRAME
    monkeypatch.setattr(pm.cam, "get_frame", get_frame)
    monkeypatch.setattr(pm.cam, "crop_tray", lambda frame: frame)
    monkeypatch.setattr(pm.time, "sleep", lambda s: None)
    assert pm.Doors().look()[0] is FRAME and len(calls) == 3
    monkeypatch.setattr(pm.cam, "get_frame", lambda: (_ for _ in ()).throw(RuntimeError("timeout")))
    with pytest.raises(pm.NeedsUser):
        pm.Doors().look()


def test_manual_listener_runs_sort_in_the_background_and_stop_gets_through(rig, monkeypatch):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    import poc_manual
    monkeypatch.setattr(pm, "RUN_LOG_DIR", os.path.dirname(rig.log.path))
    m = poc_manual.Machine(drum=True, dry=True)
    m.hw = rig.hw
    hold = __import__("threading").Event()
    monkeypatch.setattr(pm.time, "sleep", lambda s: hold.wait(0.001))   # real (tiny) waits: the loop keeps running
    monkeypatch.setattr(pm.time, "monotonic", __import__("time").monotonic)
    rig.pieces = [GOOD] * 100000
    assert m.run("sort")[0] is True
    assert m.run("sort") == (False, "already sorting (press Stop first)")
    assert m.run("s")[0] is False and m.sorting()
    ok, text = m.run("x")
    assert ok and "sort stopped" in text and not m.sorting()
    assert m.ctl.status["state"] == "stopped"
