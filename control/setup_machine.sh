#!/usr/bin/env bash
# Bricked Sorting: make the Live page Sort button work after every boot of the Pi.
# Installs the bricked-machine service = control/poc_manual.py --web --drum
# (waits for buttons from the Live page; Sort runs until the hopper is empty).
#
# Run on the Pi, from the repo folder, once:
#   bash control/setup_machine.sh
# Safe to run again (after a git pull it just restarts the service).
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
U="$(id -un)"
ENVF="$HOME/.bricked_camera.env"

echo "== 1/4 Settings file $ENVF"
[ -f "$ENVF" ] || { echo "Missing $ENVF. Run identify/setup_camera.sh first (it writes IDENTIFY_URL and TRAY_CROP)."; exit 1; }
grep -q '^IDENTIFY_URL=..' "$ENVF" || { echo "IDENTIFY_URL is not set in $ENVF."; exit 1; }
if ! grep -q '^BRICKED_MACHINE_TOKEN=.\{24,\}' "$ENVF"; then
  echo "The Pi needs the machine key (BRICKED_MACHINE_TOKEN, the same value as in the server's bot.env)."
  read -r -p "Paste it here and press Enter: " TOKEN
  [ "${#TOKEN}" -ge 24 ] || { echo "That is shorter than 24 characters. Nothing changed."; exit 1; }
  sed -i '/^BRICKED_MACHINE_TOKEN=/d' "$ENVF"
  echo "BRICKED_MACHINE_TOKEN=$TOKEN" >> "$ENVF"
  echo "Saved."
fi

echo "== 2/4 Python parts"
python3 -c "import cv2, numpy, requests, gpiozero" || { echo "Missing a Python package (see the line above). Install: sudo apt install -y python3-opencv python3-numpy python3-requests python3-gpiozero"; exit 1; }

echo "== 3/4 Installing the bricked-machine service"
# KillSignal=SIGINT: a stop or restart ends like Ctrl+C, so the trays go off and the doors shut.
sudo tee /etc/systemd/system/bricked-machine.service >/dev/null <<UNIT
[Unit]
Description=Bricked Sorting machine (Live page buttons + one-press Sort)
After=network-online.target bricked-camera-stream.service
Wants=network-online.target

[Service]
User=$U
SupplementaryGroups=gpio dialout
EnvironmentFile=$ENVF
ExecStart=/usr/bin/python3 -u $DIR/control/poc_manual.py --web --drum
KillSignal=SIGINT
TimeoutStopSec=60
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable bricked-machine >/dev/null
sudo systemctl restart bricked-machine

echo "== 4/4 Checking"
sleep 4
if systemctl is-active --quiet bricked-machine; then
  echo "OK: bricked-machine is running. Open the Live page: the Machine card should say 'Pi: connected'."
else
  echo "bricked-machine did not stay up. Last log lines:"; journalctl -u bricked-machine -n 20 --no-pager; exit 1
fi
sudo -n true 2>/dev/null || echo "Note: this user needs a password for sudo, so a Sort cannot stop the old bricked-camera loop by itself. Keep it off: sudo systemctl disable --now bricked-camera"
echo "Log:  journalctl -u bricked-machine -f"
echo "Stop the service (to run control/poc_machine.py by hand, which needs the same pins):  sudo systemctl stop bricked-machine"
