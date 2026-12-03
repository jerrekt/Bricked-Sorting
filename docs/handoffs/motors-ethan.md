# Motor test on the Pi for Ethan (POC demo)

Paste this whole file into your AI chat if you need help. Written 2026-12-02 for BJ's build.

This is only a test script. It opens no camera and installs no service, so the camera services stay exactly as they are.

## What is wired (BJ is finishing this)
| Part | Pi header pin | GPIO |
|---|---|---|
| Common GND to the 12 V side (WAGO bus) | 6 | GND |
| TMC2209 drum driver EN / STEP / DIR | 15 / 11 / 13 | 22 / 17 / 27 |
| TMC2209 VDD (logic) and GND | 1 (3.3 V) / 9 | |
| Door servo signal (servo power is the DROK 5 V buck) | 12 | 18 |
| D4184 tray MOSFET TRIG/PWM and GND (trays V1 + V2 together) | 33 / 34 | 13 |

No clash with the bin switches (GPIO 16, 20, 23, 24, 25).

## Before you run anything
- Ask BJ to confirm the wiring is done and that **nothing is on header pins 2 or 4 (5 V)**.
- 12 V PSU on, then the Pi on PoE.
- For the first servo run, ask BJ to unpin the servo link from the horn so a wrong angle cannot bend the doors.
- Keep a hand near the 12 V switch. Ctrl+C stops the script and turns everything off.

## Get the script (copy-paste on the Pi)
```bash
mkdir -p ~/bricked-poc && cd ~/bricked-poc
curl -fsSLO https://raw.githubusercontent.com/jerrekt/bricked-sorting/poc-motor-test/docs/electrical/poc_motor_test.py
python3 -c "import gpiozero; print('gpiozero', gpiozero.__version__)"
```
If gpiozero is missing: `sudo apt-get install -y python3-gpiozero python3-lgpio`.

## Run the tests, in this order
```bash
cd ~/bricked-poc
python3 poc_motor_test.py drum --revs 0.25        # quarter turn, slow
python3 poc_motor_test.py drum --revs 1           # one full drum turn
python3 poc_motor_test.py servo --cycles 1        # 110 deg closed -> 0 deg open -> closed (as built)
python3 poc_motor_test.py trays --duty 0.15 --secs 3
python3 poc_motor_test.py sweep                   # 5 % to 20 % in 5 % steps, 3 s each (never above 20 %)
```

## What to look for and what to change
- **Drum buzzes but does not turn:** coil pairs are mixed. BJ swaps A1 and B1 (ohm test: about 1 to 2 ohms across a real pair).
- **Drum turns the wrong way:** add `--reverse`. No rewiring.
- **Drum stalls or skips:** lower `--rpm` (try 8). Python timing is rough; fine for the demo.
- **Servo angles (as built, 2026-12-03):** 110 = shut, 0 = open. The script refuses anything above 115 (higher pushes the doors past shut). It stops the pulses after every move, which cures the hold jitter.
- **Servo jitters while holding:** normal with software PWM; the script stops the pulses at the end.
- **Trays:** V1 and V2 share one MOSFET, so they always get the same power. In `sweep`, note the lowest % where bricks move on **both** trays, and any % where a tray rattles hard (resonance). Send BJ that number.
- **Pi reboots or the camera drops when the servo moves:** the servo is pulling from the wrong supply. Stop and tell BJ.

## Send back to BJ
1. Drum: direction OK? rpm that turns smoothly.
2. Servo: closed angle and open angle.
3. Trays: the % that moves bricks on both trays.

## Rules
- No pushing to `main`; changes go through a pull request.
- Don't touch `identify/` camera services, `web/`, `kratos/`, `deploy/`.
