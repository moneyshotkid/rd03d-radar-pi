#!/usr/bin/env bash
# Sets up the RD-03D radar web interface on a fresh Raspberry Pi (Raspberry Pi OS).
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
DEST="$HOME/radar_web"
sudo apt-get install -y python3 python3-serial
command -v ffmpeg >/dev/null || sudo apt-get install -y ffmpeg   # only used for the camera feed
mkdir -p "$DEST"
cp -r "$HERE/pi/." "$DEST/"
# rd03d.py stays in $DEST next to radar_server.py
if [ ! -f "$DEST/camera.env" ]; then
  cp "$DEST/camera.env.example" "$DEST/camera.env"; chmod 600 "$DEST/camera.env"
  echo "Edit $DEST/camera.env with your camera addresses."
fi
sed -e "s|@DEST@|$DEST|g" -e "s|@USER@|$USER|" -e "s|@GROUP@|$(id -gn)|" \
  "$DEST/radar-web.service" | sudo tee /etc/systemd/system/radar-web.service >/dev/null
# Free the full UART (/dev/ttyAMA0) for the sensor: Bluetooth off, no login console on serial.
CFG=/boot/firmware/config.txt
grep -q '^enable_uart=1' $CFG || echo 'enable_uart=1' | sudo tee -a $CFG >/dev/null
grep -q '^dtoverlay=disable-bt' $CFG || echo 'dtoverlay=disable-bt' | sudo tee -a $CFG >/dev/null
sudo raspi-config nonint do_serial_cons 1 || true
sudo raspi-config nonint do_serial_hw 0 || true
sudo usermod -aG dialout,video "$USER"
sudo systemctl daemon-reload
sudo systemctl enable radar-web
echo "Done. Reboot, then open http://<pi-address>:8080"
