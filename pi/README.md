# Radar web interface

`http://<pi>:8080` shows the RD-03D radar live (top-down view, targets, status) and its settings.

- Service: `sudo systemctl status radar-web` (stop/start it with `systemctl stop|start radar-web`;
  it owns the serial port, so stop it before running your own scripts such as rd03d_demo_usage.py).
- Disable at boot: `sudo systemctl disable --now radar-web`
- Only single/multi-target mode is a real sensor setting. Range (8 m, +-60 deg), 10 Hz report rate and the
  37 s hold time are in the sensor's firmware. Zone, hold, mirror and rotate are applied on the Pi.
- No login: keep it on your LAN, do not port-forward it.
- Files: radar_server.py (stdlib only apart from pyserial), rd03d.py, index.html, settings.json (created on first change).
- Configuration: see `camera.env.example` and the Configuration table in the top-level README.
