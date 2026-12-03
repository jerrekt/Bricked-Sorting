#!/usr/bin/env python3
"""POC motor test for the Bricked Sorting demo: drum stepper, scanner door servo, tray motors.

Run on the Pi with everything wired as in BJ's Pi wiring pictures (pi-step1..4, pi-wiring-all).
Separate from the camera services: it opens no camera and starts no service.

Pins (BCM numbers, header pin in brackets):
  TMC2209 drum driver   EN GPIO22 (15)  STEP GPIO17 (11)  DIR GPIO27 (13)  VDD 3.3 V (1)  GND (9)
  Door servo signal     GPIO18 (12)     servo power is the DROK 5 V buck, NOT the Pi
  D4184 tray MOSFET     PWM GPIO13 (33) GND (34)   trays V1 + V2 share this one channel for now
Bin switches (pi_bin_switches.py) use GPIO 16, 20, 23, 24, 25, so nothing clashes.

Usage (one test at a time; Ctrl+C stops everything safely):
  python3 poc_motor_test.py drum   [--revs 1] [--rpm 15] [--reverse]
  python3 poc_motor_test.py servo  [--closed 110] [--open 0] [--cycles 3]
  python3 poc_motor_test.py trays  [--duty 0.15] [--secs 5]   (capped at 0.20)
  python3 poc_motor_test.py sweep  [--start 0.05] [--stop 0.20] [--step 0.05] [--secs 3]
  python3 poc_motor_test.py all

Needs only gpiozero (already on Raspberry Pi OS).
"""
import argparse
import sys
import time

from gpiozero import AngularServo, DigitalOutputDevice, PWMOutputDevice

EN, STEP, DIR = 22, 17, 27
SERVO = 18
TRAYS = 13
STEPS_PER_REV = 1600  # 200-step motor x 1/8 microstep (MS1/MS2 open on the BTT V1.3)


def drum(revs=1.0, rpm=15.0, reverse=False):
    # EN is active LOW on the TMC2209: low = coils on, high = off (free to turn).
    en = DigitalOutputDevice(EN, active_high=False, initial_value=False)
    step = DigitalOutputDevice(STEP, initial_value=False)
    # As built (BJ 2026-12-03): DIR HIGH turns the drum counter-clockwise seen from the hopper, the right way.
    # --reverse turns it the other way (only for un-jamming).
    d = DigitalOutputDevice(DIR, initial_value=not reverse)
    n = int(abs(revs) * STEPS_PER_REV)
    half = 60.0 / (rpm * STEPS_PER_REV) / 2
    print(f"drum: {revs} rev at {rpm} rpm, {'reverse' if reverse else 'forward'} ({n} steps)")
    try:
        en.on()
        time.sleep(0.05)
        t0 = time.time()
        for _ in range(n):
            step.on(); time.sleep(half)
            step.off(); time.sleep(half)
        print(f"drum: done in {time.time() - t0:.1f} s (Python timing; a bit slower than asked is normal)")
    finally:
        en.off(); step.close(); d.close(); en.close()


SERVO_MAX = 115  # closed + 5: above this the linkage drives the doors past shut


def servo(closed=110, open_=0, cycles=3):
    if max(closed, open_) > SERVO_MAX:
        raise SystemExit(f"servo angle above {SERVO_MAX}: that drives the doors past shut")
    # MG996R: about 0.5 to 2.5 ms for 0 to 180 degrees.
    # As built (BJ 2026-12-03, horn re-seated): 110 = doors shut, 0 = open. Higher angles drive the doors PAST shut
    # (an earlier horn position broke a part), so never go above SERVO_MAX 115.
    s = AngularServo(SERVO, min_angle=0, max_angle=180, min_pulse_width=0.0005, max_pulse_width=0.0025)
    try:
        print(f"servo: closed {closed} deg, open {open_} deg, {cycles} cycles")
        def move(a):  # move, then stop pulses: holding PWM made the servo jitter (BJ 2026-12-03)
            s.angle = a; time.sleep(0.8); s.detach()
        move(closed)
        for i in range(cycles):
            print(f"  cycle {i + 1}: open"); move(open_); time.sleep(0.5)
            print(f"  cycle {i + 1}: close"); move(closed); time.sleep(0.5)
    finally:
        s.detach(); s.close()  # stop pulses so the servo does not buzz


TRAY_MAX = 0.20  # BJ 2026-12-03: 50 % shook far too hard, stay within 0-20 %


def trays(duty=0.15, secs=5.0):
    duty = min(duty, TRAY_MAX)
    p = PWMOutputDevice(TRAYS, frequency=200, initial_value=0)
    try:
        print(f"trays V1+V2: {duty * 100:.0f} % for {secs} s")
        p.value = duty; time.sleep(secs)
    finally:
        p.value = 0; p.close()


def sweep(start=0.05, stop=0.20, step=0.05, secs=3.0):
    stop = min(stop, TRAY_MAX)
    p = PWMOutputDevice(TRAYS, frequency=200, initial_value=0)
    try:
        v = start
        while v <= stop + 1e-9:
            print(f"trays V1+V2: {v * 100:.0f} %  (watch which setting moves bricks on BOTH trays)")
            p.value = v; time.sleep(secs)
            v = round(v + step, 3)
    finally:
        p.value = 0; p.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="test", required=True)
    a = sub.add_parser("drum"); a.add_argument("--revs", type=float, default=1); a.add_argument("--rpm", type=float, default=15); a.add_argument("--reverse", action="store_true")
    a = sub.add_parser("servo"); a.add_argument("--closed", type=float, default=110); a.add_argument("--open", type=float, default=0); a.add_argument("--cycles", type=int, default=3)
    a = sub.add_parser("trays"); a.add_argument("--duty", type=float, default=0.15); a.add_argument("--secs", type=float, default=5)
    a = sub.add_parser("sweep"); a.add_argument("--start", type=float, default=0.05); a.add_argument("--stop", type=float, default=0.20); a.add_argument("--step", type=float, default=0.05); a.add_argument("--secs", type=float, default=3)
    sub.add_parser("all")
    x = ap.parse_args()
    try:
        if x.test == "drum": drum(x.revs, x.rpm, x.reverse)
        elif x.test == "servo": servo(x.closed, x.open, x.cycles)
        elif x.test == "trays": trays(x.duty, x.secs)
        elif x.test == "sweep": sweep(x.start, x.stop, x.step, x.secs)
        else:
            servo(cycles=1); drum(revs=1); trays(duty=0.15, secs=3)
    except KeyboardInterrupt:
        print("\nstopped")
        sys.exit(1)


if __name__ == "__main__":
    main()
