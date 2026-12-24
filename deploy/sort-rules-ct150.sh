#!/bin/sh
# On CT 150 as root, from a clone of this repo:   sh deploy/sort-rules-ct150.sh
# Makes the camera server use the SAME sorting rules as the Pi loop and the website
# (identify/sort_rules.py + web/data/bins.json): one colour table, a chute code like "1-3" in every
# /identify answer, and unsure pieces marked as rejects. Safe to run again after bins.json changes.
#
# What it does: copies sort_rules.py and bins.json next to the server, runs the self-test, then adds
# two lines to /opt/bricked-sorting/brick_server.py (backup made first). If the server file does not
# look as expected, or does not compile afterwards, it is put back and nothing is restarted.
# Undo: cp the newest brick_server.py.bak-* back over brick_server.py, systemctl restart bricked-server.
set -eu
D=${BRICKED_SERVER_DIR:-/opt/bricked-sorting}
F=$D/brick_server.py
REPO=$(cd "$(dirname "$0")/.." && pwd)
[ -f "$F" ] || { echo "no $F here: run this on CT 150"; exit 1; }
cp "$REPO/identify/sort_rules.py" "$D/sort_rules.py"
cp "$REPO/web/data/bins.json" "$D/bins.json"
python3 "$D/sort_rules.py" | tail -2
BAK="$F.bak-$(date +%Y%m%d%H%M%S)"
cp "$F" "$BAK"
python3 - "$F" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read()
if "sort_rules.apply(" in s:
    print("brick_server.py already uses sort_rules"); sys.exit(0)
imports = re.findall(r"^from classify import", s, re.M)
spots = re.findall(r"^([ \t]+)if preview:[ \t]*$", s, re.M)
if len(imports) != 1 or len(spots) != 1:
    sys.exit("brick_server.py does not look as expected (classify import x%d, 'if preview:' x%d); nothing changed"
             % (len(imports), len(spots)))
s = re.sub(r"^from classify import", "import sort_rules\nfrom classify import", s, count=1, flags=re.M)
s = re.sub(r"^([ \t]+)if preview:[ \t]*$",
           lambda m: m.group(1) + "result = sort_rules.apply(result)  # shared bin table + reject rule\n" + m.group(0),
           s, count=1, flags=re.M)
open(p, "w").write(s); print("brick_server.py updated")
PY
if ! python3 -m py_compile "$F"; then
    cp "$BAK" "$F"; echo "the edited server did not compile: put back, nothing restarted"; exit 1
fi
if [ "${NO_RESTART:-0}" = 1 ]; then echo "NO_RESTART=1: not restarting"; exit 0; fi
systemctl restart bricked-server && echo "bricked-server restarted"
