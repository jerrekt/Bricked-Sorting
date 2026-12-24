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
    def __init__(self):
        self.codes = []

    def cmd(self, code):
        self.codes.append(code)
        return True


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
