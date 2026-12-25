#!/bin/sh
# Start the TEST instance of the three-radar page on port 8081 (as the logged-in user, no sudo).
#  - radar 1 is a READ-ONLY mirror of the live page on :8080 (it only reads :8080/events); the serial port is NOT opened
#  - radars 2 and 3 listen on UDP 9750 (ESP8266 nodes or tools/sim_radars.py)
#  - no camera, no presence board (so nothing competes with the live service for them)
#  - own database (recordings-test.db) and own settings.json; the live service's files are never touched
cd "$(dirname "$0")" || exit 1
HERE=$(pwd)
if [ -f test.pid ] && kill -0 "$(cat test.pid)" 2>/dev/null; then echo "already running, pid $(cat test.pid)"; exit 0; fi
RADAR1_SOURCE=mirror MIRROR_URL=http://127.0.0.1:8080 RADAR_WEB_PORT=8081 UDP_PORT=9750 \
RADAR_DB="$HERE/recordings-test.db" RADAR_SETTINGS="$HERE/settings.json" RADAR_NO_CAMERA=1 RADAR_NO_PRESENCE=1 \
nohup python3 "$HERE/radar_server.py" > "$HERE/test.log" 2>&1 &
echo $! > test.pid
sleep 1
echo "started pid $(cat test.pid): http://$(hostname -I | awk '{print $1}'):8081   (log: $HERE/test.log)"
