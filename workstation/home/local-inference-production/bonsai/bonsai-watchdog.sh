#!/bin/bash
# Bonsai watchdog: systemd restarts the container when it exits; this restarts it when it is alive but no longer serving.
# Restart when (a) it answers /health but lists no model for 60 s, or (b) it has not answered /health for 90 s after a
# 180 s startup grace. An idle unit (freed for a game by gpu-mode) is left alone.
UNIT=bonsai.service; URL=http://127.0.0.1:18086
EMPTY_LIMIT=60; HEALTH_LIMIT=90; GRACE=180; STEP=15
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
    n=$(curl -s -m 10 $URL/v1/models | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("data",[])))' 2>/dev/null || echo 0)
    if [ "$n" = 0 ]; then empty=$((empty + STEP)); else empty=0; fi
    if [ $empty -ge $EMPTY_LIMIT ]; then
      log RESTART "no model listed for ${empty}s"; systemctl --user restart $UNIT; empty=0
    fi
  else
    empty=0
    [ $up -lt $GRACE ] && continue
    dead=$((dead + STEP))
    if [ $dead -ge $HEALTH_LIMIT ]; then
      log RESTART "unresponsive for ${dead}s"; systemctl --user restart $UNIT; dead=0
    fi
  fi
done
