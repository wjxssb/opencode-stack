#!/bin/bash
# Qwen4 (Strata) watchdog (copied from qwen-flash-watchdog.sh, 2026-12-03): the Strata server stays up when its engine dies (a crash, or the engine's own hang
# watchdog), keeps answering /health, but lists no model on /v1/models - so the gateway refuses it and nothing restarts
# the engine.  Restart the whole unit when (a) the server is healthy but has listed no model for 60 s, or (b) the server
# has not answered /health for 180 s after a 300 s startup grace.  systemd covers the server process exiting.
UNIT=qwen4-strata.service; URL=http://127.0.0.1:8000
EMPTY_LIMIT=60; HEALTH_LIMIT=180; GRACE=300; STEP=15
empty=0; dead=0
log() { echo "{\"event\":\"$1\",\"detail\":\"$2\",\"at\":\"$(date -u +%FT%TZ)\"}"; }
log STARTED "unit=$UNIT"
while true; do
  sleep $STEP
  [ "$(systemctl --user is-active $UNIT)" = active ] || { empty=0; dead=0; continue; }
  since=$(systemctl --user show $UNIT -p ActiveEnterTimestampMonotonic --value)
  up=$(( $(awk '{print int($1)}' /proc/uptime) - since / 1000000 ))
  if curl -sf -m 10 $URL/health >/dev/null; then
    dead=0
    n=$(curl -s -m 10 $URL/v1/models | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("data",[])))' 2>/dev/null || echo err)
    if [ "$n" = 0 ]; then empty=$((empty + STEP)); else empty=0; fi
    if [ $empty -ge $EMPTY_LIMIT ]; then
      log RESTART "engine down: no model listed for ${empty}s"; systemctl --user restart $UNIT; empty=0
    fi
  else
    empty=0
    [ $up -lt $GRACE ] && continue
    dead=$((dead + STEP))
    if [ $dead -ge $HEALTH_LIMIT ]; then
      log RESTART "server unresponsive for ${dead}s"; systemctl --user restart $UNIT; dead=0
    fi
  fi
done
