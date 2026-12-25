# Three-radar radar page (staging copy)

NOT the live service. The live service is `/home/nick/radar_web` (`radar-web.service`, port 8080) and is untouched.

| | |
|---|---|
| Start the test instance (port 8081) | `./run_test.sh` |
| Stop it | `./stop_test.sh`  (or `kill $(cat test.pid)`) |
| Log | `test.log` |
| Simulated radars 2 and 3 | `python3 tools/sim_radars.py --host 127.0.0.1 --port 9750 --seconds 20` |
| Unit tests | `python3 -m unittest discover -s tests` |

Test mode: radar 1 = read-only relay of the live :8080 page (the serial port is never opened here), radars 2-3 = UDP 9750,
no camera, no presence, own `recordings-test.db` (a copy of the backup, migrated on first start) and own `settings.json`.

Files: `radar_server.py` (server), `recorder.py` (SQLite, rows keyed by (t, radar)), `udp_feed.py` (UDP intake), `index.html`
(page), `radars.json` (sources; r1 = `uart` for the real thing), `tools/sim_radars.py`, `tests/`.

Go-live (needs Nick and `sudo`): see PLAN.md section 6C in `/workspace/rd03d-three-radar/PLAN.md` on the box, and ROLLBACK.md next to this file.
