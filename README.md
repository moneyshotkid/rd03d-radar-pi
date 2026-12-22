# RD-03D Radar Web Interface for Raspberry Pi

A live, top-down web view of an **Ai-Thinker RD-03D 24 GHz mmWave radar** on a **Raspberry Pi**, with target tracking, detection zones, a 24-hour movement playback timeline, and an optional RTSP camera view. It is a small Python server (standard library plus `pyserial`) that serves one page on port 8080 to any browser on your LAN.

![Live dashboard](docs/screenshots/02-dashboard-full-page.png)

> The screenshots in this README were captured from **this repository's code** running on a development machine, fed by a small script that generates synthetic RD-03D serial frames. They contain no footage or data from a real installation.

## Features

All of these come from the code in this repo:

- **Live top-down radar view** of up to **3 targets** at once, with distance rings, per-target trails, and a targets table (distance, angle, speed, state).
- **Live clock and link status**: frames per second, frame and noise-byte counters, last frame age, server uptime, Pi under-voltage warnings, and a warning if another program has the serial port open.
- **Sensor mode**: switch the RD-03D between multi-target and single-target mode (the only setting that is actually sent to the sensor).
- **Detection zone**: off, rectangle (left / right / forward distances) or sector (distance and half angle). Targets outside the zone are drawn hollow and not counted.
- **Orientation**: mirror left/right and rotate the view by -180° to 180°.
- **Display options**: range shown, trail length, and hold time for lost targets.
- **Playback**: a timeline of movement recorded over the last 24 hours (SQLite), with play, speed (1x to 8x) and a list of movement events. Only frames with movement are recorded; quiet time is skipped.
- **Demo mode** ("Activate Targets"): shows simulated moving targets so you can try the display and settings without a sensor.
- **Pause** the live view.
- **Optional camera card**: proxies an RTSP camera to MJPEG with `ffmpeg`, so the camera password never reaches the browser. An optional "Turn camera on" button sends a plain GET to a URL you configure.
- **Expand** the radar view to full width. The page works on phones too.
- Runs as a **systemd service** and starts on boot.

| Playback | Detection zone (sector) | Mobile |
|---|---|---|
| ![Playback](docs/screenshots/03-playback-timeline.png) | ![Sector zone](docs/screenshots/04-detection-zone.png) | ![Mobile](docs/screenshots/05-mobile-414.png) |

## Repository layout

| Path | What it is |
|---|---|
| `pi/radar_server.py` | Web server, serial reader, settings, HTTP API and server-sent events |
| `pi/index.html` | The single-page web UI |
| `pi/rd03d.py` | RD-03D serial driver (frame parsing, single/multi-target commands, UART auto-detect) |
| `pi/rd03d_demo_usage.py` | Minimal example that prints targets from `rd03d.py` |
| `pi/recorder.py` | Records movement frames to SQLite for 24 h playback |
| `pi/camera.py` | Optional RTSP to MJPEG camera proxy (needs `ffmpeg`) |
| `pi/camera.env.example` | Template for the private `camera.env` config file |
| `pi/settings.example.json` | Example saved settings (the server creates `settings.json` on first change) |
| `pi/radar-web.service` | systemd unit template |
| `install.sh` | Installer for a fresh Raspberry Pi OS |
| `tests/test_recorder.py` | Unit tests for the recorder |

## Hardware

- Raspberry Pi (developed on a Raspberry Pi 3 Model B+) running Raspberry Pi OS
- Ai-Thinker RD-03D mmWave radar
- Optional: an RTSP IP camera

**Wiring (RD-03D to the Pi's UART):**

| RD-03D | Raspberry Pi |
|---|---|
| VCC (5V) | 5 V (use a solid 5 V supply; under-voltage shows up as a warning on the page) |
| GND | GND |
| TX | GPIO15 / RXD (pin 10) |
| RX | GPIO14 / TXD (pin 8) |

The installer turns off Bluetooth and the serial login console so the sensor gets the full UART (`/dev/ttyAMA0`, 256000 baud). Without that, the driver falls back to the mini-UART (`/dev/ttyS0`).

## Installation

### Quick install (Raspberry Pi OS)

```bash
git clone https://github.com/moneyshotkid/rd03d-radar-pi.git rd03d-radar-pi
cd rd03d-radar-pi
./install.sh      # installs python3-serial and ffmpeg, copies pi/ to ~/radar_web,
                  # writes the systemd service, frees the UART
sudo reboot
```

Then open `http://<pi-address>:8080`.

### Manual install

```bash
sudo apt-get install -y python3 python3-serial ffmpeg
mkdir -p ~/radar_web
cp pi/* ~/radar_web/
cp ~/radar_web/camera.env.example ~/radar_web/camera.env && chmod 600 ~/radar_web/camera.env
sudo usermod -aG dialout,video "$USER"
```

Run it by hand:

```bash
cd ~/radar_web
python3 radar_server.py
```

### systemd service

`pi/radar-web.service` is a template. `install.sh` fills in the `@USER@`, `@GROUP@` and `@DEST@` placeholders. For a manual install, replace them yourself:

```ini
[Unit]
Description=RD-03D radar web interface (live view + settings)
After=network.target

[Service]
Type=simple
User=pi
Group=pi
SupplementaryGroups=dialout video
WorkingDirectory=/home/pi/radar_web
ExecStart=/usr/bin/python3 /home/pi/radar_web/radar_server.py
Restart=on-failure
RestartSec=3
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

```bash
sudo cp ~/radar_web/radar-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now radar-web
systemctl status radar-web
journalctl -u radar-web -f
```

The service owns the serial port. Stop it before you run your own scripts, such as `rd03d_demo_usage.py`.

## Configuration

Settings come from environment variables, or from `camera.env` next to `radar_server.py` (`KEY=VALUE` lines). A real environment variable overrides the same key in `camera.env`. All settings are optional.

| Variable | Default | Description |
|---|---|---|
| `RADAR_WEB_HOST` | `0.0.0.0` | Address the web server binds to. Use `127.0.0.1` for local-only access. |
| `RADAR_WEB_PORT` | `8080` | Web server port |
| `RADAR_PORT` | auto | Serial device for the RD-03D. Auto-detect picks `/dev/ttyAMA0`, or `/dev/ttyS0` if that is missing. |
| `RADAR_BAUD` | auto | Serial baud rate. Auto-detect uses 256000 on `ttyAMA0` and 409600 on `ttyS0`. |
| `RADAR_DB` | `<pi dir>/recordings.db` | SQLite file for the 24 h movement recording |
| `RADAR_SETTINGS` | `<pi dir>/settings.json` | File where page settings are saved |
| `RADAR_ENV_FILE` | `<pi dir>/camera.env` | Path of the config file to load |
| `CAMERA_RTSP_URL` | empty | RTSP URL of the camera, e.g. `rtsp://user:password@camera-ip:554/stream1`. Empty hides the camera card. |
| `CAMERA_WIDTH` | `640` | Width of the camera stream in pixels (smaller saves CPU on a Pi 3) |
| `CAMERA_FPS` | `5` | Camera stream frame rate |
| `CAMERA_POWER_URL` | empty | URL opened with a plain GET by the "Turn camera on" button. Empty hides the button. |

Page settings (mode, zone, orientation, trails, hold, range shown) are changed in the browser and saved to `settings.json`.

## HTTP API

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | The web page |
| GET | `/events` | Server-sent events: `frame`, `status`, `settings` |
| GET | `/api/status` | Link health, frame rate, serial port, who else has the port open |
| GET / POST | `/api/settings` | Read settings, or change them with JSON. `{"reset": true}` restores defaults. |
| POST | `/api/demo` | `{"on": true}` or `{"on": false}` turns demo mode on or off |
| GET | `/api/recording/events` | Stretches of movement recorded in the last 24 h |
| GET | `/api/recording/frames` | Recorded frames for `?from=&to=` (unix seconds, max 5 min) |
| GET | `/camera.mjpg` | MJPEG camera stream (if configured) |
| POST | `/api/camera/power` | Sends the configured `CAMERA_POWER_URL` request |

## Security

There is **no login**. Keep it on your LAN or a VPN and do not port-forward it. `camera.env` can contain camera credentials, so keep it at mode 600 and never commit it.

## Tests

```bash
python3 -m pytest tests
```

## License

[MIT](LICENSE)
