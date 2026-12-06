#!/bin/sh
# Run bake-off jobs one after another, one model process at a time, on a
# passively cooled card.
#   queue.sh ROOT JOBFILE
# JOBFILE: one job per line: MODEL DTYPE [run_eval options…]
# Before every job: wait until the card is back at 75 C (COOL_C).
# Exit codes of a job:
#   75  the GPU is needed by someone else: wait five minutes, try again (24 times)
#   76  temperature limit reached (86 C core / 84 C memory): cool down to 75 C, then resume the same job (it
#       continues after its last utterance); at most 12 resumptions per job
#   77  the card does not answer: write a record and END THE QUEUE at once
#   other failures are logged and the queue moves on (no retry loop).
ROOT=$1
JOBS=$2
COOL_C=${COOL_C:-75}
COOL_WAIT_S=${COOL_WAIT_S:-2400}
PY="$ROOT/venv/bin/python"
cd "$ROOT/src/asr-node" || exit 1
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 PYTHONUNBUFFERED=1 TOKENIZERS_PARALLELISM=false
mkdir -p "$ROOT/logs/thermal"
QLOG="$ROOT/logs/queue.log"
lost() {
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) CARD_LOST during: $1" | tee -a "$QLOG" > "$ROOT/logs/CARD_LOST-$(date -u +%Y%m%dT%H%M%SZ).txt"
  echo "$(date -u +%H:%M:%S) QUEUE_STOPPED card lost; nothing further was started" >> "$QLOG"
  exit 77
}
cool() {
  "$PY" -m eval.gpu cool "$COOL_C" "$COOL_WAIT_S" "$ROOT/logs/thermal/cooldown.csv" >> "$QLOG" 2>&1
  RC=$?
  [ "$RC" -eq 77 ] && lost "cool-down before $1"
  if [ "$RC" -ne 0 ]; then
    echo "$(date -u +%H:%M:%S) QUEUE_STOPPED the card did not cool to $COOL_C C within $COOL_WAIT_S s (before $1)" >> "$QLOG"
    exit 76
  fi
}
while read -r MODEL DTYPE REST; do
  [ -z "$MODEL" ] && continue
  case "$MODEL" in \#*) continue ;; esac
  LOG="$ROOT/logs/eval-$MODEL-$DTYPE.log"
  BUSY=0
  HOT=0
  while :; do
    cool "$MODEL $DTYPE"
    echo "== $(date -u +%H:%M:%S) $MODEL $DTYPE $REST (busy $BUSY, hot $HOT)" >> "$LOG"
    # shellcheck disable=SC2086
    "$PY" -m eval.run_eval --root "$ROOT" --model "$MODEL" --dtype "$DTYPE" $REST >> "$LOG" 2>&1
    RC=$?
    echo "== $(date -u +%H:%M:%S) rc=$RC" >> "$LOG"
    case "$RC" in
      77) lost "$MODEL $DTYPE $REST" ;;
      76) HOT=$((HOT + 1)); echo "$(date -u +%H:%M:%S) $MODEL $DTYPE hot stop $HOT" >> "$QLOG"
          [ "$HOT" -ge 12 ] && { echo "$(date -u +%H:%M:%S) $MODEL $DTYPE gave up after 12 hot stops" >> "$QLOG"; break; } ;;
      75) BUSY=$((BUSY + 1)); [ "$BUSY" -ge 24 ] && { echo "== gave up waiting for the GPU" >> "$LOG"; break; }; sleep 300 ;;
      *) break ;;
    esac
  done
  echo "$(date -u +%H:%M:%S) $MODEL $DTYPE rc=$RC" >> "$QLOG"
done < "$JOBS"
echo "$(date -u +%H:%M:%S) QUEUE_DONE $JOBS" >> "$QLOG"
