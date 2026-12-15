#!/usr/bin/env bash
# cron entry (no sudo needed):
#   */15 * * * * $HOME/meta-glasses-offload/deploy/run.sh
# Settings come from config.env next to this repo (copy config.example), or $MGO_CONFIG.
set -u
cd "$(dirname "$0")/.." || exit 1
CONFIG="${MGO_CONFIG:-$PWD/config.env}"
if [ ! -f "$CONFIG" ]; then
  echo "config not found: $CONFIG (copy config.example to config.env)" >&2
  exit 2
fi
set -a; . "$CONFIG"; set +a

STATE_DIR="${MGO_LOG_DIR:-$HOME/.local/share/meta-glasses-offload}"
LOG="$STATE_DIR/run.log"
mkdir -p "$STATE_DIR"
export MGO_STATE="${MGO_STATE:-$STATE_DIR/state.sqlite3}"
# Keep the log small.
if [ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -gt 1000000 ]; then
  tail -n 2000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi

CAPTION=""
if [ -n "${MGO_CAPTION:-}" ]; then
  CAPTION="--caption --caption-limit 20"
fi
# A oneshot unit is "activating" while it runs, so check more than "active".
if [ -n "${MGO_SKIP_CAPTIONS_WHILE_UNIT:-}" ]; then
  state="$(systemctl show -p ActiveState --value "$MGO_SKIP_CAPTIONS_WHILE_UNIT" 2>/dev/null)"
  case "$state" in
    active|activating|reloading|deactivating)
      echo "$(date -Is) captions skipped: $MGO_SKIP_CAPTIONS_WHILE_UNIT is $state" >> "$LOG"
      CAPTION="" ;;
  esac
fi

{
  echo "$(date -Is) start"
  # shellcheck disable=SC2086
  nice -n 10 ionice -c3 timeout 50m python3 -m metaoffload run $CAPTION --time-budget 1800
  rc=$?   # capture before $(date) below resets $?
  echo "$(date -Is) exit=$rc"
} >> "$LOG" 2>&1
