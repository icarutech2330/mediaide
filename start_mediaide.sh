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

# Website is opened from another device (not on this Pi).
# If you ever want to open it locally, uncomment one of the lines below:
# chromium-browser --password-store=basic --app=http://localhost:5000 >/dev/null 2>&1 &
# xdg-open http://localhost:5000 >/dev/null 2>&1 &

# Start face display (foreground)
export DISPLAY=${DISPLAY:-:0}
python MediAide/face.py

# When face closes, stop dashboard
kill "$DASH_PID" >/dev/null 2>&1 || true
pkill -f "robot_dashboard.py" >/dev/null 2>&1 || true
