"""Live page tests: token-gated ingest, image re-encoding, readers, simulator. No network."""
import base64
import hashlib
import io
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as appmod  # noqa: E402
import live  # noqa: E402

TOKEN = "t" * 32
BINS_TOKEN = "b" * 32
M_TOKEN = "m" * 32
PW = "test-only-pass"
ROOT = Path(__file__).resolve().parents[3]  # repo root (web/data has the real bins and piece list)


def jpeg(w=640, h=480, exif=True) -> bytes:
    im = Image.new("RGB", (w, h), (200, 30, 30))
    out = io.BytesIO()
    kw = {"exif": b"Exif\x00\x00" + b"\x00" * 20} if exif else {}
    im.save(out, "JPEG", **kw)
    return out.getvalue()


@pytest.fixture()
def c(tmp_path, monkeypatch):
    monkeypatch.setenv("BRICKED_LIVE_ENABLED", "1")
    monkeypatch.setenv("BRICKED_LIVE_TOKEN", TOKEN)
    monkeypatch.setenv("BRICKED_BINS_TOKEN", BINS_TOKEN)
    monkeypatch.setenv("BRICKED_SIM_CONTROL", "1")
    monkeypatch.setenv("BRICKED_MACHINE_TOKEN", M_TOKEN)
    monkeypatch.setenv("BRICKED_TEAM_PASSWORD_SHA256", hashlib.sha256(PW.encode()).hexdigest())
    monkeypatch.setenv("BRICKED_SITE_NAMES", "Branden,Ethan,Marshall,Vivek")
    monkeypatch.setenv("BRICKED_DATA_DIR", str(ROOT / "web" / "data"))
    monkeypatch.setenv("BRICKED_DB", str(tmp_path / "c.db"))
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/0/test")
    live.HUB.reset_all()
    live._ref.update(data=None, at=0)
    appmod.LIMITS.reset()
    posts = []
    monkeypatch.setattr(appmod.httpx, "post", lambda url, json=None, timeout=None: posts.append(json))
    client = TestClient(appmod.app)
    client.posts = posts
    yield client
    with live.HUB.lock:
        live.HUB.sim.update(running=False)


def send(c, body, token=TOKEN):
    return c.post("/live/event", content=json.dumps(body),
                  headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})


RESULT = {"name": "Brick 2 x 4", "part_id": "3001", "color": "Blue", "confidence": 87.5,
          "bin": "BRICK_BLUE", "bin_number": 4, "floor": 1, "slot": 4}


def test_off_unless_enabled(c, monkeypatch):
    monkeypatch.setenv("BRICKED_LIVE_ENABLED", "0")
    assert c.get("/live/state").status_code == 404
    assert send(c, RESULT).status_code == 404


def test_ingest_needs_token(c):
    assert send(c, RESULT, token="wrong" * 8).status_code == 401
    assert c.post("/live/event", json=RESULT).status_code == 401


def test_short_server_token_disables_ingest(c, monkeypatch):
    monkeypatch.setenv("BRICKED_LIVE_TOKEN", "short")
    assert send(c, RESULT, token="short").status_code == 401


def test_ingest_result_shows_in_state(c):
    r = send(c, RESULT)
    assert r.status_code == 200 and r.json()["code"] == "1-4"
    s = c.get("/live/state").json()
    e = s["events"][-1]
    assert e["source"] == "live" and e["confidence"] == 0.875 and e["name"] == "Brick 2 x 4"
    assert s["counts"]["live"] == {"1-4": 1} and s["mode"] == "live"


def test_identify_details_and_swatch_kept(c):
    send(c, dict(RESULT, category="Brick", shape="2x4", color_confidence=91, rgb=[200, 30, 30]))
    e = c.get("/live/state").json()["events"][-1]
    assert e["category"] == "Brick" and e["shape"] == "2x4"
    assert e["color_confidence"] == 0.91 and e["hex"] == "#c81e1e"
    assert live.to_hex("#AABBCC") == "#aabbcc" and live.to_hex("10, 20, 30") == "#0a141e"
    assert live.to_hex([300, 0, 0]) is None and live.to_hex("red") is None


def test_no_lego_ignored(c):
    r = send(c, {"bin": "NO_LEGO", "bin_number": 0, "lego_detected": False})
    assert r.json()["ignored"] and c.get("/live/state").json()["events"] == []


def test_bad_floor_slot_rejected(c):
    assert send(c, dict(RESULT, floor=3)).status_code == 400
    assert send(c, dict(RESULT, slot=9)).status_code == 400
    assert send(c, dict(RESULT, slot="x")).status_code == 400


def test_text_cleaned(c):
    send(c, dict(RESULT, name="A\nB" + "x" * 300))
    e = c.get("/live/state").json()["events"][-1]
    assert "\n" not in e["name"] and len(e["name"]) <= 80


def test_image_reencoded_small_and_clean(c):
    r = send(c, dict(RESULT, image_b64=base64.b64encode(jpeg()).decode()))
    eid = r.json()["id"]
    img = c.get(f"/live/img/{eid}.jpg")
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    assert img.headers["x-content-type-options"] == "nosniff"
    im = Image.open(io.BytesIO(img.content))
    assert max(im.size) <= 320 and "exif" not in im.info


def test_non_jpeg_and_garbage_rejected(c):
    png = io.BytesIO()
    Image.new("RGB", (10, 10)).save(png, "PNG")
    assert send(c, dict(RESULT, image_b64=base64.b64encode(png.getvalue()).decode())).status_code == 400
    assert send(c, dict(RESULT, image_b64=base64.b64encode(b"<script>").decode())).status_code == 400
    assert send(c, dict(RESULT, image_b64="not base64!!")).status_code == 400


def test_too_big_rejected(c):
    big = base64.b64encode(b"\xff" * 400_000).decode()
    assert send(c, dict(RESULT, image_b64=big)).status_code == 413


def test_only_last_images_kept(c):
    b64 = base64.b64encode(jpeg(80, 60)).decode()
    ids = [send(c, dict(RESULT, image_b64=b64)).json()["id"] for _ in range(live.KEEP_IMAGES + 3)]
    assert c.get(f"/live/img/{ids[0]}.jpg").status_code == 404
    assert c.get(f"/live/img/{ids[-1]}.jpg").status_code == 200


def test_events_after_and_long_poll(c):
    first = send(c, RESULT).json()["id"]
    send(c, dict(RESULT, floor=2, slot=8))
    r = c.get(f"/live/events?after={first}").json()
    assert [e["code"] for e in r["events"]] == ["2-8"]
    t = time.time()
    r = c.get(f"/live/events?after={r['last_id']}&wait=1").json()
    assert r["events"] == [] and 0.9 < time.time() - t < 3


def control(c, action, pw=PW, **kw):
    return c.post("/live/control", json={"name": "Marshall", "password": pw, "action": action, **kw},
                  headers={"cf-connecting-ip": "9.9.9.9"})


def test_sim_needs_password_and_flag(c, monkeypatch):
    assert control(c, "start", pw="nope").status_code == 401
    monkeypatch.setenv("BRICKED_SIM_CONTROL", "0")
    assert control(c, "start").status_code == 503


def test_sim_runs_labels_and_stops(c):
    r = control(c, "start", rate=2, minutes=1)
    assert r.status_code == 200 and r.json()["running"]
    time.sleep(1.3)
    evs = c.get("/live/state").json()["events"]
    assert evs and all(e["source"] == "sim" for e in evs)
    for e in evs:
        f, s = map(int, e["code"].split("-"))
        assert f in (1, 2) and 1 <= s <= 8 and (f, s) == (e["floor"], e["slot"])
    assert control(c, "stop").json()["running"] is False
    n = len(c.get("/live/state").json()["events"])
    time.sleep(0.8)
    assert len(c.get("/live/state").json()["events"]) == n
    assert any("started the simulator" in p["content"] for p in c.posts)


def test_sim_rate_and_time_capped(c):
    r = control(c, "start", rate=50, minutes=999).json()
    assert r["rate"] == live.SIM_MAX_RATE and r["until"] - time.time() <= live.SIM_MAX_SECONDS + 1


def test_sim_maps_bricks_to_floor_1(c):
    data = live.ref()
    floor_of = {}
    for p in data["pool"]:
        floor_of.setdefault(appmod.clean(p["part"], 80), set()).add(1 if p.get("brick") else 2)
    for _ in range(300):
        e = live.sim_piece()
        assert e["floor"] in floor_of[e["name"]]


def test_reset_counts(c):
    send(c, RESULT)
    control(c, "reset")
    assert c.get("/live/state").json()["counts"] == {"live": {}, "sim": {}}


def test_wrong_passwords_share_lockout_with_task_buttons(c):
    for _ in range(appmod.FAIL_LIMIT):
        control(c, "start", pw="nope")
    assert control(c, "start").status_code == 429


# ---------- bin switches ----------

def bins(c, open_=(), drawers=(), token=BINS_TOKEN):
    return c.post("/live/bins", json={"open": list(open_), "drawers_open": list(drawers)},
                  headers={"Authorization": f"Bearer {token}"})


def test_bins_need_their_own_token(c):
    assert bins(c, ["1-1"], token="x" * 32).status_code == 401
    assert bins(c, ["1-1"], token=TOKEN).status_code == 401   # the camera token can't set bins
    assert bins(c, ["1-1"]).status_code == 200


def test_bin_open_then_closed_needs_recount(c):
    assert c.get("/live/state").json()["bins"]["sensors"] is False
    bins(c, ["1-1", "2-8"])
    b = c.get("/live/state").json()["bins"]
    assert b["sensors"] and set(b["open"]) == {"1-1", "2-8"} and b["recount"] == []
    bins(c, ["2-8"])
    b = c.get("/live/state").json()["bins"]
    assert set(b["open"]) == {"2-8"} and b["recount"] == ["1-1"]


def test_reset_clears_recount(c):
    bins(c, ["1-3"]); bins(c, [])
    control(c, "reset")
    assert c.get("/live/state").json()["bins"]["recount"] == []


def test_recounted_clears_one_bin_only(c):
    bins(c, ["1-3", "1-4"]); bins(c, [])
    r = control(c, "recounted", code="1-3")
    assert r.status_code == 200
    assert c.get("/live/state").json()["bins"]["recount"] == ["1-4"]


def test_recounted_refuses_open_bins_only(c):
    bins(c, ["1-3"])
    assert control(c, "recounted", code="1-3").status_code == 409   # still lifted
    bins(c, [])
    assert control(c, "recounted", code="2-2").status_code == 200   # never flagged: still allowed (no switches in the POC)
    assert control(c, "recounted", code="9-9").status_code == 400
    assert control(c, "recounted", code="1-3", pw="nope").status_code == 401


def test_bad_bin_codes_and_drawers_rejected(c):
    assert bins(c, ["9-9"]).status_code == 400
    assert bins(c, ["<b>"]).status_code == 400
    assert bins(c, [], drawers=["side"]).status_code == 400
    assert bins(c, ["f3"], drawers=["Front"]).status_code == 200
    b = c.get("/live/state").json()["bins"]
    assert list(b["open"]) == ["F3"] and b["drawers_open"] == ["front"]


def test_stale_sensors_hide_open_bins(c, monkeypatch):
    bins(c, ["1-1"])
    monkeypatch.setattr(live, "SENSOR_STALE", 0)
    b = c.get("/live/state").json()["bins"]
    assert b["sensors"] is False and b["open"] == {}


def test_long_poll_wakes_on_bin_change(c):
    import threading
    last = c.get("/live/state").json()["last_id"]
    threading.Timer(0.5, lambda: live.HUB.set_bins(["1-2"], [])).start()
    t = time.time()
    r = c.get(f"/live/events?after={last}&wait=5").json()
    assert time.time() - t < 3 and "1-2" in r["bins"]["open"] and r["events"] == []


def test_recounted_zeroes_that_bin_without_switches(c):
    """No bin switches: clicking a bin still empties it (count to 0), other bins keep theirs."""
    with live.HUB.lock:
        live.HUB.counts["live"] = {"1-2": 7, "1-5": 3}
        live.HUB.counts["sim"] = {"1-2": 4}
    assert control(c, "recounted", code="1-2").status_code == 200
    s = c.get("/live/state").json()
    assert live.HUB.counts["live"] == {"1-5": 3} and live.HUB.counts["sim"] == {}
    assert s["bins"]["recount"] == []


# ---------- POC machine buttons ----------

def mctl(c, cmd, arg=0, pw=PW):
    return c.post("/live/control", json={"name": "Branden", "password": pw, "action": "machine", "cmd": cmd, "arg": arg})


def pi_next(c, token=M_TOKEN, wait=0):
    return c.get(f"/live/machine/next?wait={wait}", headers={"Authorization": f"Bearer {token}"})


def test_machine_needs_pi_connected(c):
    r = mctl(c, "open")
    assert r.status_code == 409


def test_machine_command_round_trip(c):
    assert pi_next(c).json() == {}                      # Pi checks in, nothing queued
    assert c.get("/live/machine").json()["online"]
    assert mctl(c, "shake", 99).status_code == 200      # capped at 10 s
    cmd = pi_next(c).json()
    assert cmd["cmd"] == "shake" and cmd["arg"] == 10 and cmd["by"] == "Branden"
    assert c.get("/live/machine").json()["busy"]["cmd"] == "shake"
    r = c.post("/live/machine/result", json={"id": cmd["id"], "ok": True, "text": "shook 10 s"},
               headers={"Authorization": f"Bearer {M_TOKEN}"})
    assert r.status_code == 200
    st = c.get("/live/machine").json()
    assert st["busy"] is None and st["log"][0]["text"] == "shook 10 s" and st["log"][0]["cmd"] == "shake"


def test_machine_needs_password_token_and_known_cmd(c, monkeypatch):
    pi_next(c)
    assert mctl(c, "open", pw="wrong").status_code == 401
    assert mctl(c, "rm -rf").status_code == 400
    assert pi_next(c, token="x" * 32).status_code == 401
    assert c.post("/live/machine/result", json={"id": 1}, headers={"Authorization": "Bearer " + TOKEN}).status_code == 401
    monkeypatch.setenv("BRICKED_MACHINE_TOKEN", "")
    assert mctl(c, "open").status_code == 503


def test_machine_queue_limit_and_stop_jumps(c):
    pi_next(c)
    for _ in range(live.MACHINE_QUEUE):
        assert mctl(c, "look").status_code == 200
    assert mctl(c, "look").status_code == 429
    assert mctl(c, "stop").status_code == 200
    st = c.get("/live/machine").json()
    assert [q["cmd"] for q in st["queued"]] == ["stop"]
    assert pi_next(c).json()["cmd"] == "stop"


def test_machine_buttons_not_capped_by_control_limit(c):
    pi_next(c)
    for i in range(30):
        assert mctl(c, "look").status_code in (200, 429)
        pi_next(c)
    assert mctl(c, "look").status_code == 200


# ---------- one-press sort ----------

def pi_status(c, token=M_TOKEN, **st):
    return c.post("/live/machine/status", json=st, headers={"Authorization": f"Bearer {token}"})


def test_sort_button_reaches_the_pi_and_status_comes_back(c):
    pi_next(c)
    assert mctl(c, "sort").status_code == 200
    cmd = pi_next(c).json()
    assert cmd["cmd"] == "sort" and cmd["arg"] == 1
    assert pi_status(c, token="x" * 32, state="sorting").status_code == 401
    assert pi_status(c, state="sorting", text="shaking", run_id="20261224-101500", pieces=4, rejects=1,
                     last="Brick 2 x 4, Red -> bin 1-1", bins={"1-1": 3, "2-8": 1}, chute="none").status_code == 200
    sort = c.get("/live/machine").json()["sort"]
    assert sort["active"] and sort["pieces"] == 4 and sort["bins"] == {"1-1": 3, "2-8": 1} and sort["chute"] == "none"
    assert pi_status(c, state="done", text="Finished", pieces=9).status_code == 200
    sort = c.get("/live/machine").json()["sort"]
    assert sort["state"] == "done" and not sort["active"] and sort["pieces"] == 9


def test_sort_cannot_be_started_twice_and_blocks_manual_buttons(c):
    pi_next(c)
    assert mctl(c, "sort").status_code == 200
    assert mctl(c, "sort").status_code == 409            # one already waiting
    pi_next(c)
    assert mctl(c, "sort").status_code == 409            # the Pi is starting it
    c.post("/live/machine/result", json={"id": 1, "ok": True, "text": "sorting started"},
           headers={"Authorization": f"Bearer {M_TOKEN}"})
    pi_status(c, state="sorting")
    assert mctl(c, "sort").status_code == 409            # running
    assert mctl(c, "open").status_code == 409            # manual buttons are off during a sort
    assert mctl(c, "stop").status_code == 200            # Stop always gets through
    assert pi_next(c).json()["cmd"] == "stop"
    pi_status(c, state="stopped")
    assert mctl(c, "sort").status_code == 200


def test_old_sort_press_is_dropped_not_run_late(c):
    pi_next(c)
    assert mctl(c, "sort").status_code == 200
    with live.HUB.lock:
        live.HUB.mq[0]["at"] -= live.MACHINE_SORT_TTL + 1   # the Pi was busy or offline for a while
    assert pi_next(c).json() == {}
    st = c.get("/live/machine").json()
    assert st["log"][0]["cmd"] == "sort" and not st["log"][0]["ok"] and "Press Sort again" in st["log"][0]["text"]


def test_sort_status_goes_stale_when_the_pi_falls_silent(c):
    pi_next(c)
    pi_status(c, state="sorting")
    with live.HUB.lock:
        live.HUB.m_sort["at"] -= live.MACHINE_SORT_FRESH + 1
    sort = c.get("/live/machine").json()["sort"]
    assert sort["state"] == "lost" and not sort["active"]
