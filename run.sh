#!/usr/bin/env sh
# AI Roundtable launcher (macOS / Linux)
set -e
cd "$(dirname "$0")"

[ -f providers.json ] || { cp providers.example.json providers.json; echo "[setup] created providers.json - edit it and put your models in."; }
[ -f voices.json ] || cp voices.example.json voices.json

PORT="${1:-8788}"

if command -v python3 >/dev/null 2>&1; then
  PY=python3
else
  PY=python
fi

"$PY" server.py "$PORT" &
PID=$!
sleep 2
if command -v xdg-open >/dev/null 2>&1; then
  xdg-open "http://127.0.0.1:$PORT" >/dev/null 2>&1 || true
elif command -v open >/dev/null 2>&1; then
  open "http://127.0.0.1:$PORT" >/dev/null 2>&1 || true
fi
echo "[run] http://127.0.0.1:$PORT   (Ctrl+C to stop)"
wait $PID
