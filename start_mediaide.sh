#!/usr/bin/env bash
set -e

# Change this if your project is in a different folder
PROJECT_DIR="$HOME/Desktop/mediaide"

cd "$PROJECT_DIR"

# Activate virtual environment
if [ -f "venv/bin/activate" ]; then
  source venv/bin/activate
fi

# Stop old dashboard if already running
pkill -f "robot_dashboard.py" >/dev/null 2>&1 || true

# Start dashboard in background
python robot_dashboard.py > "$PROJECT_DIR/dashboard.log" 2>&1 &
DASH_PID=$!

# Give server time to start
sleep 2

# Open dashboard in browser (optional)
if command -v chromium-browser >/dev/null 2>&1; then
  chromium-browser --password-store=basic --app=http://localhost:5000 >/dev/null 2>&1 &
elif command -v chromium >/dev/null 2>&1; then
  chromium --password-store=basic --app=http://localhost:5000 >/dev/null 2>&1 &
elif command -v xdg-open >/dev/null 2>&1; then
  xdg-open http://localhost:5000 >/dev/null 2>&1 &
fi

# Start face display (foreground)
export DISPLAY=${DISPLAY:-:0}
python MediAide/face.py

# When face closes, stop dashboard
kill "$DASH_PID" >/dev/null 2>&1 || true
pkill -f "robot_dashboard.py" >/dev/null 2>&1 || true
