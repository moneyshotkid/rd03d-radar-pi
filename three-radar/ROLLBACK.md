# Rollback

## Stop the test instance (nothing else changes)
    /home/nick/radar_web_3radar/stop_test.sh
(or `kill $(cat /home/nick/radar_web_3radar/test.pid)`). The live service `radar-web.service` on :8080 was never stopped, edited or restarted.
To delete the staging copy completely: `rm -r /home/nick/radar_web_3radar` (only after stopping it). Nothing else depends on it.

## After a go-live (not done yet) - back to the old single-radar page
1. `sudo systemctl stop radar-web`
2. `cp -a /home/nick/backups/radar_web-pre-3radar-20261207-1824/radar_web/. /home/nick/radar_web/`   (includes the old recordings.db; the old server cannot read a migrated database)
   and, if the unit file was changed, `sudo cp /home/nick/backups/radar_web-pre-3radar-20261207-1824/radar-web.service /etc/systemd/system/ && sudo systemctl daemon-reload`
3. `sudo systemctl start radar-web` and open http://192.168.0.101:8080
Backup copy also on the Grok Bot box: /workspace/rd03d-three-radar/backups/ (without camera.env).
