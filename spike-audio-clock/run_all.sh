#!/usr/bin/env bash
# One real-limit run and N short-limit runs, sequentially so they don't share
# the CPU. Needs ADC for Google STT v2 and the scripts from make_script.py.
#
#   ./run_all.sh [short_runs]   (default 5, as in results/)
set -euo pipefail
cd "$(dirname "$0")"
source ../.venv/bin/activate
PORT=8765
SHORT_RUNS=${1:-5}

one() { # label limit script seconds
  python server.py --label "$1" --stream-limit "$2" --port $PORT --out out/runs \
    > "out/runs/$1.server.log" 2>&1 &
  local srv=$!
  sleep 4
  node drive.mjs "$3" "$4" $PORT > "out/runs/$1.page.log" 2>&1
  wait $srv
  echo "done $1"
}

mkdir -p out/runs
one real280 280 out/long/script.wav 780
for i in $(seq 1 "$SHORT_RUNS"); do
  one "short30-$i" 30 out/short/script.wav 240
done
python analyze.py out/long/script.json out/runs/run-real280.json
python analyze.py out/short/script.json out/runs/run-short30-*.json
