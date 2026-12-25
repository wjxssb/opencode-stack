#!/bin/bash
# End to end on throwaway X screens (never the user's :1 or the real :418), with a real Chromium as the agent browser.
# Usage: test_agent_screen.sh <dir with agent_screens.py and opencode-agent-view>
set -u
SRC=$(cd "${1:-.}" && pwd)
CHROME=${CHROME:-$HOME/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome}
export XDG_RUNTIME_DIR=$(mktemp -d); chmod 700 "$XDG_RUNTIME_DIR"
export OPENCODE_SCREEN_JOURNAL=$(mktemp -d)     # the recorder never writes into the real screen journal
export OPENCODE_AGENT_SCREEN_SETTINGS=$XDG_RUNTIME_DIR/screen.json   # nor the tiler into the user's screen settings
start_x() { exec 3< <(Xvfb -displayfd 1 -screen 0 "$1" -nolisten tcp 2>/dev/null & wait); read -r n <&3; exec 3<&-; echo ":$n"; }
P=$(start_x 3840x2160x24); Dk=$(start_x 2560x1440x24)
DISPLAY=$P openbox >/dev/null 2>&1 & DISPLAY=$Dk openbox >/dev/null 2>&1 &
sleep 1
fail=0; ok() { echo "PASS $*"; }; bad() { echo "FAIL $*"; fail=1; }
views() { DISPLAY=$Dk wmctrl -l | grep -c "TigerVNC"; }
export OPENCODE_AGENT_DISPLAY=$P OPENCODE_AGENT_XAUTHORITY=""
# The user is typing in a window of their own.
DISPLAY=$Dk xev -name user-editor -geometry 600x400 >/dev/null 2>&1 & sleep 0.8
ed=$(DISPLAY=$Dk xdotool search --name user-editor | head -1); DISPLAY=$Dk xdotool windowactivate --sync "$ed"
PROFILE=$(mktemp -d); LOG=$XDG_RUNTIME_DIR/events.jsonl
DISPLAY=$Dk python3 -I -B "$SRC/agent_screens.py" --private "$P" --private-auth "" --desktop "$Dk" \
  --run-dir "$XDG_RUNTIME_DIR/screens" --log "$LOG" --view "$SRC/opencode-agent-view" --no-recorder >/dev/null 2>&1 & DM=$!
sleep 2
[ "$(views)" = 0 ] && ok "no view before the agent shows anything" || bad "views before any agent window: $(views)"
# A page that puts each key typed into its title, so input through the view can be read back on the agent screen.
PAGE='data:text/html,<title>first page</title><body style="margin:0;height:100vh" onkeydown="document.title=%27typed %27%2Bevent.key">first'
DISPLAY=$P "$CHROME" --no-sandbox --user-data-dir="$PROFILE" --no-first-run --no-default-browser-check --disable-gpu \
  --window-size=1280,800 "$PAGE" >/dev/null 2>&1 &
for _ in $(seq 60); do [ "$(views)" -ge 1 ] && break; sleep 0.5; done
[ "$(views)" = 1 ] && ok "an agent window opens the one view" || bad "views after first agent window: $(views)"
sleep 1
[ "$(DISPLAY=$Dk xdotool getactivewindow)" = "$ed" ] && ok "the user's keyboard focus stayed in their own window" \
  || bad "focus moved to $(DISPLAY=$Dk xdotool getactivewindow getwindowname 2>/dev/null)"
DISPLAY=$P "$CHROME" --no-sandbox --user-data-dir="$PROFILE" --new-window --window-size=1100,700 \
  "data:text/html,<title>second page</title>second" >/dev/null 2>&1
sleep 3
[ "$(views)" = 1 ] && ok "a second agent window does not open a second view" || bad "views after second window: $(views)"
python3 - "$P" <<'PY'
import subprocess, sys, os
out = subprocess.run(["wmctrl","-lG"], env={**os.environ,"DISPLAY":sys.argv[1]}, capture_output=True, text=True).stdout.split("\n")
boxes = [tuple(map(int, l.split()[2:6])) for l in out if "page" in l]
over = any(a[0] < b[0]+b[2] and b[0] < a[0]+a[2] and a[1] < b[1]+b[3] and b[1] < a[1]+a[3] for i,a in enumerate(boxes) for b in boxes[i+1:])
print(("PASS" if len(boxes)==2 and not over else "FAIL"), "agent windows kept apart on the agent screen", boxes)
PY
# The view is scaled to fit the user's monitor (3840x2160 into 2560x1440 -> 1/2).
vw=$(DISPLAY=$Dk xdotool search --name TigerVNC | head -1)
geo=$(DISPLAY=$Dk xdotool getwindowgeometry "$vw" | awk '/Geometry/{print $2}')
[ "$(cat "$XDG_RUNTIME_DIR/opencode-agent-view${P//:/-}/scale")" = "1/2" ] && ok "view scaled to fit ($geo)" || bad "scale $(cat "$XDG_RUNTIME_DIR/opencode-agent-view${P//:/-}/scale" 2>/dev/null) geometry $geo"
# Helping: the user clicks into the view over the first page and types; the agent page receives it.
first=$(DISPLAY=$P xdotool search --name "first page" | head -1)
read -r fx fy <<<"$(DISPLAY=$P xdotool getwindowgeometry "$first" | awk -F'[ ,:]+' '/Position/{print $3, $4}')"
read -r vx vy <<<"$(DISPLAY=$Dk xdotool getwindowgeometry "$vw" | awk -F'[ ,:]+' '/Position/{print $3, $4}')"
DISPLAY=$Dk xdotool mousemove $((vx + (fx + 300) / 2)) $((vy + (fy + 300) / 2)) click 1; sleep 0.5
DISPLAY=$Dk xdotool type --delay 80 q; sleep 1.5
DISPLAY=$P wmctrl -l | grep -q "typed q" && ok "typing in the view reaches the agent page" || bad "agent titles: $(DISPLAY=$P wmctrl -l | cut -c30-)"
# The user closes the view: the agent windows stay, and a new agent window does not reopen it.
DISPLAY=$Dk wmctrl -ic "$vw"; sleep 2.5
[ "$(DISPLAY=$P wmctrl -l | grep -cE 'page|typed')" = 2 ] && ok "closing the view leaves every agent window open" || bad "agent windows after close: $(DISPLAY=$P wmctrl -l | cut -c30-)"
DISPLAY=$P "$CHROME" --no-sandbox --user-data-dir="$PROFILE" --new-window --window-size=900,600 \
  "data:text/html,<title>third page</title>third" >/dev/null 2>&1
sleep 3
[ "$(views)" = 0 ] && ok "a view the user closed stays closed" || bad "view reopened: $(views)"
# Asking for it (the icon, or an agent asking for help) brings it back in front.
DISPLAY=$Dk "$SRC/opencode-agent-view" >/dev/null 2>&1 &
for _ in $(seq 40); do [ "$(views)" = 1 ] && break; sleep 0.25; done
sleep 1; DISPLAY=$Dk "$SRC/opencode-agent-view" >/dev/null 2>&1; sleep 1
[ "$(views)" = 1 ] && ok "asking again raises the same view, never a second" || bad "views after asking twice: $(views)"
grep -q '"view_closed_by_user"' "$LOG" && ok "the close is recorded" || bad "no close event in $LOG"
kill $DM 2>/dev/null; pkill -f "user-data-dir=$PROFILE"; pkill -f "x11vnc -display $P"; pkill -f "vncviewer.*127.0.0.1"
DISPLAY=$P xdotool getactivewindow >/dev/null 2>&1; pkill -f "Xvfb $P" ; pkill -f "Xvfb $Dk"
exit $fail
