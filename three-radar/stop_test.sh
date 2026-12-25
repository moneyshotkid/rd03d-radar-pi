#!/bin/sh
# Stop the TEST instance on :8081. The live service on :8080 (radar-web.service) is not touched.
cd "$(dirname "$0")" || exit 1
if [ -f test.pid ] && kill -0 "$(cat test.pid)" 2>/dev/null; then
  kill "$(cat test.pid)"; sleep 1
  kill -0 "$(cat test.pid)" 2>/dev/null && kill -9 "$(cat test.pid)"
  rm -f test.pid; echo "test instance stopped"
else
  echo "test instance was not running"; rm -f test.pid
fi
