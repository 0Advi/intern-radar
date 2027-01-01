#!/bin/zsh
# One sweep: read the job sources, fill in posting text, rebuild the dashboard.
# Called by the widget and by Claude runs. Only one copy runs at a time; exits 75 if another holds the lock.
#
# Python: $RADAR_PYTHON if set (the widget passes it), else the first full install found (Anaconda,
# Homebrew, python.org), else python3 on PATH. launchd's PATH is only /usr/bin, whose python3 is a stub
# when the Xcode command-line tools are missing.
# Lock: macOS/BSD lockf, or util-linux flock on Linux; a mkdir lock where neither exists.
cd "$(dirname "$0")/.." || exit 1
if [ -z "$RADAR_PYTHON" ]; then
  for p in /opt/anaconda3/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    [ -x "$p" ] && { RADAR_PYTHON=$p; break; }
  done
fi
PY=$(command -v "${RADAR_PYTHON:-python3}" 2>/dev/null || echo /usr/bin/python3)   # a bare name is looked up on PATH
if [ ! -x "$PY" ]; then
  echo "run_sweep: no Python found (set RADAR_PYTHON)" >&2
  exit 1
fi
mkdir -p data
if [ -z "$RADAR_LOCKED" ]; then
  export RADAR_LOCKED=1
  if [ -x /usr/bin/lockf ]; then
    exec /usr/bin/lockf -s -t 0 data/.sweep.lock /bin/zsh "$0" "$@"
  elif command -v flock >/dev/null 2>&1; then
    exec flock -n -E 75 data/.sweep.lock /bin/zsh "$0" "$@"
  else
    mkdir data/.sweep.lockdir 2>/dev/null || exit 75
    trap 'rmdir data/.sweep.lockdir' EXIT
  fi
fi
rc=0
{
  echo "== $(date '+%Y-%m-%d %H:%M') sweep"
  "$PY" tools/sweep_boards.py || rc=$?
  "$PY" tools/fetch_details.py || rc=$?
  "$PY" tools/search.py || true          # Tavily, at most once per 20 h; skipped without a key
  "$PY" tools/triage.py --new || true    # Tier-1 cards; skipped without model keys
  "$PY" tools/build_dashboard.py || rc=$?
  echo "== exit $rc"
} >> data/sweep.out 2>&1
tail -n 400 data/sweep.out > data/sweep.out.tmp && mv data/sweep.out.tmp data/sweep.out
exit $rc
