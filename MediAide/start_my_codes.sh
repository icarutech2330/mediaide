#!/bin/bash

# ==========================================
# Configuration
# ==========================================
WIFI_NAME="CryptoCreep"
SCRIPT1="/home/pi/Desktop/MediAide/Final.py"
SCRIPT2="/home/pi/Desktop/MediAide/face.py"
PYTHON_BIN="/usr/bin/python3"
LOGFILE="/home/pi/Desktop/MediAide/startup_log.txt"

# ==========================================
# Logging
# ==========================================
echo "==========================================" >> "$LOGFILE"
echo "Startup script began at $(date)" >> "$LOGFILE"

# ==========================================
# Wait for Wi-Fi connection
# ==========================================
echo "Checking Wi-Fi connection..." >> "$LOGFILE"

for i in {1..30}; do
    CONNECTED_WIFI=$(iwgetid -r)

    if [ "$CONNECTED_WIFI" = "$WIFI_NAME" ]; then
        echo "Connected to Wi-Fi: $CONNECTED_WIFI" >> "$LOGFILE"
        break
    fi

    echo "Waiting for Wi-Fi... Attempt $i" >> "$LOGFILE"
    sleep 5
done

# Final check
CONNECTED_WIFI=$(iwgetid -r)
if [ "$CONNECTED_WIFI" != "$WIFI_NAME" ]; then
    echo "Failed to connect to target Wi-Fi: $WIFI_NAME" >> "$LOGFILE"
    exit 1
fi

# ==========================================
# Run Python scripts
# ==========================================
echo "Starting Python scripts..." >> "$LOGFILE"

$PYTHON_BIN "$SCRIPT1" >> "$LOGFILE" 2>&1 &
PID1=$!

$PYTHON_BIN "$SCRIPT2" >> "$LOGFILE" 2>&1 &
PID2=$!

echo "script1 PID: $PID1" >> "$LOGFILE"
echo "script2 PID: $PID2" >> "$LOGFILE"

wait
