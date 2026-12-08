#!/usr/bin/env python3
"""
Raspberry Pi Rover + Health Dashboard

Features:
- Web rover controller (L298N)
- USB webcam live stream
- DS18B20 temperature reading
- MAX30102 heart rate / SpO2 reading (basic estimator)
- Sends messages/readings to MediAide/face.py via MediAide/face_state.json

Motor wiring (L298N):
  IN1 -> GPIO 23 (Pin 16)
  IN2 -> GPIO 24 (Pin 18)
  IN3 -> GPIO 25 (Pin 22)
  IN4 -> GPIO 27 (Pin 13)
  GND -> GND     (Pin 20)

Run:
  cd ~/Desktop/mediaide
  source venv/bin/activate
  python robot_dashboard.py

Open: http://<raspberry-pi-ip>:5000
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Optional

from flask import Flask, Response, jsonify, render_template_string, request

# Reuse the proven sensor code (same as rpi_health_sensors.py)
from rpi_health_sensors import (
    HeartRateSpO2Estimator,
    MAX30102,
    find_ds18b20_device_file,
    read_ds18b20_c,
)

# -----------------------------
# Configuration
# -----------------------------
IN1 = 23
IN2 = 24
IN3 = 25
IN4 = 27
MOTOR_PINS = [IN1, IN2, IN3, IN4]

STATE_FILE = os.path.join(os.path.dirname(__file__), "MediAide", "face_state.json")
CAMERA_INDEX = 0
CAMERA_WIDTH = 640
CAMERA_HEIGHT = 480

# -----------------------------
# Shared state
# -----------------------------
state_lock = threading.Lock()
robot_state = {
    "message": "Welcome! Ready for checkup.",
    "mood": "happy",
    "temp_c": None,
    "bpm": None,
    "spo2": None,
    "finger_detected": False,
    "last_temp_time": None,
    "last_sensor_time": None,
    "motor": "stop",
    "max30102_available": False,
    "camera_status": "not initialized",
    "gpio_available": False,
}
face_state = {
    "message": "Welcome! Ready for checkup.",
    "mood": "happy",
    "temp_c": None,
    "bpm": None,
    "spo2": None,
    "show_sensors": True,
}


def _write_face_state_snapshot(snapshot: dict) -> None:
    """Write a snapshot dict to STATE_FILE atomically. No lock required."""
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snapshot, f)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print(f"[FACE STATE] Write error: {e}")


def write_face_state() -> None:
    """Synchronous write (used only at startup). Holds the lock briefly."""
    with state_lock:
        snapshot = dict(face_state)
    _write_face_state_snapshot(snapshot)


def set_face_message(message: str, mood: str = "") -> None:
    """User-triggered update. The writer thread will flush it within ~1 s."""
    with state_lock:
        face_state["message"] = message
        if mood:
            face_state["mood"] = mood
        robot_state["message"] = message
        if mood:
            robot_state["mood"] = mood


# Dedicated writer thread: flush face_state at most once per second,
# never blocking the sensor loop on SD-card I/O.
def face_state_writer() -> None:
    # Small delay so the initial synchronous write in __main__ can land first.
    time.sleep(0.5)
    while True:
        with state_lock:
            snapshot = dict(face_state)
        _write_face_state_snapshot(snapshot)
        time.sleep(1.0)


# -----------------------------
# GPIO Motor control
# -----------------------------
GPIO = None
GPIO_AVAILABLE = False

try:
    import RPi.GPIO as GPIO  # type: ignore

    GPIO.setmode(GPIO.BCM)
    GPIO.setwarnings(False)
    for pin in MOTOR_PINS:
        GPIO.setup(pin, GPIO.OUT)
        GPIO.output(pin, GPIO.LOW)
    GPIO_AVAILABLE = True
    robot_state["gpio_available"] = True
    print("[MOTOR] GPIO initialized.")
except Exception as e:
    print(f"[MOTOR] GPIO not available: {e}")


def _set_motor(a, b, c, d, name: str) -> None:
    with state_lock:
        robot_state["motor"] = name
    if not GPIO_AVAILABLE:
        print(f"[MOTOR] (simulated) {name}")
        return
    GPIO.output(IN1, a)
    GPIO.output(IN2, b)
    GPIO.output(IN3, c)
    GPIO.output(IN4, d)


def move_forward():
    _set_motor(GPIO.HIGH, GPIO.LOW, GPIO.LOW, GPIO.HIGH, "forward") if GPIO_AVAILABLE else _set_motor(1, 0, 0, 1, "forward")


def move_backward():
    _set_motor(GPIO.LOW, GPIO.HIGH, GPIO.HIGH, GPIO.LOW, "backward") if GPIO_AVAILABLE else _set_motor(0, 1, 1, 0, "backward")


def turn_left():
    _set_motor(GPIO.HIGH, GPIO.LOW, GPIO.HIGH, GPIO.LOW, "left") if GPIO_AVAILABLE else _set_motor(1, 0, 1, 0, "left")


def turn_right():
    _set_motor(GPIO.LOW, GPIO.HIGH, GPIO.LOW, GPIO.HIGH, "right") if GPIO_AVAILABLE else _set_motor(0, 1, 0, 1, "right")


def stop_motors():
    if GPIO_AVAILABLE:
        for pin in MOTOR_PINS:
            GPIO.output(pin, GPIO.LOW)
    with state_lock:
        robot_state["motor"] = "stop"
    print("[MOTOR] stop")


# -----------------------------
# Sensors (using rpi_health_sensors.py)
# -----------------------------
ds18b20_file = find_ds18b20_device_file()
if ds18b20_file:
    print(f"[DS18B20] Found: {ds18b20_file}")
else:
    print("[DS18B20] No device found (will keep trying).")

max_sensor = None
estimator = None


def init_sensor():
    global max_sensor, estimator
    try:
        sensor = MAX30102(bus_num=1, address=0x57)
        part_id = sensor.get_part_id()
        print(f"[MAX30102] PART_ID: 0x{part_id:02X}")
        max_sensor = sensor
        estimator = HeartRateSpO2Estimator(sample_rate=100.0)
        with state_lock:
            robot_state["max30102_available"] = True
        print("[MAX30102] Initialized.")
        return True
    except Exception as e:
        max_sensor = None
        estimator = None
        with state_lock:
            robot_state["max30102_available"] = False
        print(f"[MAX30102] Not available: {e}")
        return False


init_sensor()


def temp_loop():
    """DS18B20 reads run in their own thread so they never stall the MAX30102."""
    global ds18b20_file
    while True:
        try:
            if ds18b20_file is None:
                ds18b20_file = find_ds18b20_device_file()

            t = read_ds18b20_c(ds18b20_file)
            if t is not None:
                with state_lock:
                    robot_state["temp_c"] = round(float(t), 2)
                    face_state["temp_c"] = round(float(t), 2)
            with state_lock:
                robot_state["last_temp_time"] = time.strftime("%H:%M:%S")
        except Exception as e:
            print(f"[DS18B20] Loop error: {e}")
        time.sleep(2.0)


def sensor_loop():
    """Only drives the MAX30102 FIFO + estimator. Must stay fast (~50 ms)."""
    global max_sensor, estimator
    last_max_retry = 0.0
    last_debug = 0.0
    consecutive_errors = 0

    while True:
        try:
            now = time.monotonic()

            # Retry MAX30102 init if not available
            if max_sensor is None and (now - last_max_retry > 5):
                last_max_retry = now
                init_sensor()

            if max_sensor and estimator:
                try:
                    reds, irs = max_sensor.read_fifo()
                    if reds and irs:
                        estimator.add_samples(reds, irs)

                    finger = estimator.finger_detected()
                    hr = estimator.get_hr()
                    spo2 = estimator.get_spo2()

                    with state_lock:
                        robot_state["finger_detected"] = bool(finger)
                        robot_state["last_sensor_time"] = time.strftime("%H:%M:%S")
                        if hr is not None:
                            robot_state["bpm"] = round(float(hr), 1)
                            face_state["bpm"] = round(float(hr), 1)
                        if spo2 is not None:
                            robot_state["spo2"] = round(float(spo2), 1)
                            face_state["spo2"] = round(float(spo2), 1)

                    consecutive_errors = 0

                    if now - last_debug >= 1.0:
                        ir_avg = int(sum(irs) / len(irs)) if irs else None
                        red_avg = int(sum(reds) / len(reds)) if reds else None
                        print(
                            f"[MAX30102] finger={finger} ir={ir_avg} red={red_avg} "
                            f"bpm={robot_state.get('bpm')} spo2={robot_state.get('spo2')} "
                            f"ir_buf={len(estimator.ir_buffer)} red_buf={len(estimator.red_buffer)}"
                        )
                        last_debug = now

                except OSError as e:
                    consecutive_errors += 1
                    print(f"[MAX30102] I2C read error ({consecutive_errors}): {e}")
                    if consecutive_errors >= 5:
                        # Only now do we give up on the sensor — and reset the buffer.
                        try:
                            max_sensor.shutdown()
                        except Exception:
                            pass
                        max_sensor = None
                        estimator = None
                        consecutive_errors = 0
                        with state_lock:
                            robot_state["max30102_available"] = False
                        time.sleep(0.5)
                    else:
                        time.sleep(0.1)

            # NOTE: face_state is written by face_state_writer(), not here.
            time.sleep(0.05)

        except Exception as e:
            print(f"[SENSOR LOOP] Error: {e}")
            time.sleep(0.5)


threading.Thread(target=sensor_loop, daemon=True).start()
threading.Thread(target=temp_loop, daemon=True).start()
threading.Thread(target=face_state_writer, daemon=True).start()


# -----------------------------
# Camera
# -----------------------------
cv2 = None
camera = None
camera_status = "not initialized"


def open_camera():
    global cv2, camera, camera_status
    try:
        import cv2 as _cv2  # type: ignore

        cv2 = _cv2
    except Exception as e:
        camera_status = f"OpenCV not available: {e}"
        with state_lock:
            robot_state["camera_status"] = camera_status
        print(f"[CAMERA] {camera_status}")
        return

    candidates = []
    for idx in [CAMERA_INDEX, 0, 1, 2, 10, 12]:
        if idx not in candidates:
            candidates.append(idx)

    backends = []
    if hasattr(cv2, "CAP_V4L2"):
        backends.append(("V4L2", cv2.CAP_V4L2))
    backends.append(("default", None))

    for idx in candidates:
        for backend_name, backend in backends:
            try:
                cam = cv2.VideoCapture(idx, backend) if backend is not None else cv2.VideoCapture(idx)
                cam.set(cv2.CAP_PROP_FRAME_WIDTH, CAMERA_WIDTH)
                cam.set(cv2.CAP_PROP_FRAME_HEIGHT, CAMERA_HEIGHT)
                time.sleep(0.2)
                if cam.isOpened():
                    ok, _frame = cam.read()
                    if ok and _frame is not None:
                        camera = cam
                        camera_status = f"opened (index {idx}, {backend_name})"
                        with state_lock:
                            robot_state["camera_status"] = camera_status
                        print(f"[CAMERA] USB camera opened at index {idx} using {backend_name}.")
                        return
                cam.release()
            except Exception:
                pass

    camera = None
    camera_status = "no usable camera found"
    with state_lock:
        robot_state["camera_status"] = camera_status
    print(f"[CAMERA] {camera_status}")


open_camera()


def generate_frames():
    global camera, camera_status
    last_retry = 0.0
    while True:
        if camera is None or cv2 is None:
            now = time.time()
            if now - last_retry > 3:
                last_retry = now
                open_camera()
            if cv2 is not None:
                try:
                    import numpy as np  # type: ignore

                    frame = np.zeros((480, 640, 3), dtype=np.uint8)
                    cv2.putText(frame, "No camera feed", (40, 220), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (255, 255, 255), 2)
                    cv2.putText(frame, str(camera_status)[:70], (40, 270), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (180, 180, 180), 2)
                    ok, buffer = cv2.imencode(".jpg", frame)
                    if ok:
                        yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + buffer.tobytes() + b"\r\n")
                except Exception:
                    pass
            time.sleep(1)
            continue

        success, frame = camera.read()
        if not success:
            time.sleep(0.1)
            try:
                camera.release()
            except Exception:
                pass
            camera = None
            camera_status = "camera read failed; retrying..."
            with state_lock:
                robot_state["camera_status"] = camera_status
            continue
        frame = cv2.flip(frame, 1)
        ok, buffer = cv2.imencode(".jpg", frame)
        if not ok:
            continue
        yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + buffer.tobytes() + b"\r\n")


# -----------------------------
# Web app
# -----------------------------
app = Flask(__name__)

HTML_PAGE = r"""
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Rover Health Dashboard</title>
  <style>
    :root { --bg:#0f172a; --card:#111827; --muted:#94a3b8; --text:#e5e7eb; --accent:#3b82f6; --ok:#22c55e; --warn:#f59e0b; }
    * { box-sizing: border-box; }
    body { margin:0; font-family: Arial, sans-serif; background:var(--bg); color:var(--text); }
    header { padding:16px 20px; background:#020617; border-bottom:1px solid #1f2937; }
    header h1 { margin:0; font-size:24px; }
    header p { margin:6px 0 0; color:var(--muted); }
    .wrap { padding:16px; max-width:1400px; margin:0 auto; }
    .grid { display:grid; grid-template-columns: 1.2fr 1fr; gap:16px; }
    .card { background:var(--card); border:1px solid #1f2937; border-radius:14px; padding:16px; }
    .card h2 { margin:0 0 12px; font-size:18px; }
    .video { width:100%; border-radius:12px; background:#000; min-height:320px; object-fit:cover; }
    .controls { display:grid; grid-template-columns: repeat(3, 120px); gap:10px; justify-content:center; margin-top:10px; }
    button { background:var(--accent); color:white; border:none; padding:12px 14px; border-radius:10px; font-size:15px; cursor:pointer; }
    button:hover { filter:brightness(1.1); }
    button.secondary { background:#334155; }
    button.warn { background:#b45309; }
    button.good { background:#15803d; }
    .spacer { visibility:hidden; }
    .stats { display:grid; grid-template-columns: repeat(3, 1fr); gap:12px; }
    .stat { background:#0b1220; border-radius:12px; padding:14px; border:1px solid #1f2937; }
    .stat .label { color:var(--muted); font-size:13px; }
    .stat .value { font-size:28px; margin-top:6px; font-weight:bold; }
    .row { display:flex; gap:10px; flex-wrap:wrap; margin-top:10px; }
    input[type=text] { flex:1; min-width:220px; padding:12px; border-radius:10px; border:1px solid #334155; background:#0b1220; color:white; }
    .status { margin-top:10px; color:var(--muted); font-size:14px; }
    .pill { display:inline-block; padding:4px 10px; border-radius:999px; background:#1f2937; margin-left:8px; font-size:13px; }
    @media (max-width: 980px) { .grid { grid-template-columns: 1fr; } .stats { grid-template-columns: 1fr; } .controls { grid-template-columns: repeat(3, 1fr); } }
  </style>
</head>
<body>
  <header>
    <h1>Rover Health Dashboard</h1>
    <p>Control the rover, view the camera, monitor sensors, and send instructions to the face display.</p>
  </header>

  <div class="wrap">
    <div class="grid">
      <div class="card">
        <h2>Live Camera</h2>
        <img class="video" src="{{ url_for('video_feed') }}" alt="Camera feed" />
        <div class="status">Camera: <span id="cameraStatus" class="pill">--</span></div>
      </div>

      <div class="card">
        <h2>Rover Controller (L298N)</h2>
        <div class="controls">
          <div class="spacer">.</div>
          <button onmousedown="move('forward')" onmouseup="move('stop')" ontouchstart="move('forward')" ontouchend="move('stop')" onclick="move('forward')">Forward</button>
          <div class="spacer">.</div>

          <button onmousedown="move('left')" onmouseup="move('stop')" ontouchstart="move('left')" ontouchend="move('stop')" onclick="move('left')">Left</button>
          <button class="warn" onclick="move('stop')">Stop</button>
          <button onmousedown="move('right')" onmouseup="move('stop')" ontouchstart="move('right')" ontouchend="move('stop')" onclick="move('right')">Right</button>

          <div class="spacer">.</div>
          <button onmousedown="move('backward')" onmouseup="move('stop')" ontouchstart="move('backward')" ontouchend="move('stop')" onclick="move('backward')">Backward</button>
          <div class="spacer">.</div>
        </div>
        <div class="status">Motor state: <span id="motorState" class="pill">stop</span> <span style="margin-left:10px;">GPIO: <span id="gpioStatus" class="pill">--</span></span></div>
      </div>
    </div>

    <div class="grid" style="margin-top:16px;">
      <div class="card">
        <h2>Health Sensors</h2>
        <div class="stats">
          <div class="stat">
            <div class="label">Temperature (DS18B20)</div>
            <div class="value" id="tempValue">--</div>
          </div>
          <div class="stat">
            <div class="label">Heart Rate (MAX30102)</div>
            <div class="value" id="bpmValue">--</div>
          </div>
          <div class="stat">
            <div class="label">SpO2 (MAX30102)</div>
            <div class="value" id="spo2Value">--</div>
          </div>
        </div>
        <div class="status">Finger detected: <span id="fingerState" class="pill">no</span> <span style="margin-left:10px;">Last update: <span id="lastUpdate">--</span></span></div>
        <div class="status">MAX30102: <span id="maxStatus" class="pill">--</span></div>
      </div>

      <div class="card">
        <h2>Face Display Controller</h2>
        <p class="status" style="margin-top:0;">Send instructions to <code>MediAide/face.py</code> (shown on the Pi screen).</p>
        <div class="row">
          <button class="good" onclick="sendPrompt('Please put your finger on the oximeter.', 'happy')">Ask: Put finger on oximeter</button>
          <button class="good" onclick="sendPrompt('Please place the temperature sensor under your arm.', 'happy')">Ask: Place temp sensor underarm</button>
        </div>
        <div class="row">
          <button class="secondary" onclick="sendPrompt('Reading your heart rate and SpO2. Please hold still.', 'normal')">Reading vitals</button>
          <button class="secondary" onclick="sendPrompt('Reading your temperature. Please hold still.', 'normal')">Reading temperature</button>
          <button class="secondary" onclick="sendPrompt('Thank you! Checkup complete.', 'laugh')">Checkup complete</button>
          <button class="secondary" onclick="sendPrompt('', 'normal')">Clear message</button>
        </div>
        <div class="row">
          <input id="customMessage" type="text" placeholder="Type a custom message to show on the face..." />
          <button onclick="sendCustom()">Send message</button>
        </div>
        <div class="status">Current face message: <span id="faceMessage" class="pill">--</span></div>
      </div>
    </div>
  </div>

  <script>
    async function move(direction) {
      try { await fetch('/move/' + direction, { method: 'POST' }); } catch (e) { console.error(e); }
    }

    async function sendPrompt(message, mood='') {
      try {
        await fetch('/face_message', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ message, mood })
        });
        document.getElementById('faceMessage').textContent = message || '(cleared)';
      } catch (e) { console.error(e); }
    }

    async function sendCustom() {
      const msg = document.getElementById('customMessage').value.trim();
      await sendPrompt(msg, 'happy');
    }

    function fmtNum(v, digits) {
      if (v === null || v === undefined || v === '' || Number.isNaN(Number(v))) return null;
      return Number(v).toFixed(digits);
    }

    async function refreshStatus() {
      try {
        const res = await fetch('/api/status');
        const d = await res.json();

        const temp = fmtNum(d.temp_c, 2);
        const bpm = fmtNum(d.bpm, 0);
        const spo2 = fmtNum(d.spo2, 1);

        document.getElementById('tempValue').textContent = temp !== null ? (temp + ' °C') : '--';
        document.getElementById('bpmValue').textContent = bpm !== null ? (bpm + ' bpm') : (d.finger_detected ? 'Calculating...' : '--');
        document.getElementById('spo2Value').textContent = spo2 !== null ? (spo2 + ' %') : (d.finger_detected ? 'Calculating...' : '--');

        document.getElementById('fingerState').textContent = d.finger_detected ? 'yes' : 'no';
        document.getElementById('motorState').textContent = d.motor || 'stop';
        document.getElementById('lastUpdate').textContent = d.last_sensor_time || '--';
        document.getElementById('faceMessage').textContent = d.message || '(none)';
        document.getElementById('cameraStatus').textContent = d.camera_status || '--';
        document.getElementById('gpioStatus').textContent = d.gpio_available ? 'available' : 'NOT available (check RPi.GPIO / run on Pi)';
        document.getElementById('maxStatus').textContent = d.max30102_available ? 'sensor initialized' : 'NOT detected (check I2C/wiring/address 0x57)';
      } catch (e) {
        // ignore transient errors
      }
    }

    setInterval(refreshStatus, 1000);
    refreshStatus();
  </script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(HTML_PAGE)


@app.route("/video_feed")
def video_feed():
    return Response(generate_frames(), mimetype="multipart/x-mixed-replace; boundary=frame")


@app.route("/api/status")
def api_status():
    with state_lock:
        return jsonify({
            "temp_c": robot_state.get("temp_c"),
            "bpm": robot_state.get("bpm"),
            "spo2": robot_state.get("spo2"),
            "finger_detected": bool(robot_state.get("finger_detected", False)),
            "motor": robot_state.get("motor", "stop"),
            "message": robot_state.get("message", ""),
            "last_sensor_time": robot_state.get("last_sensor_time"),
            "camera_status": robot_state.get("camera_status", camera_status),
            "gpio_available": bool(GPIO_AVAILABLE),
            "max30102_available": bool(max_sensor is not None),
        })


@app.route("/move/<direction>", methods=["GET", "POST"])
def move(direction):
    direction = direction.lower()
    if direction == "forward":
        move_forward()
    elif direction == "backward":
        move_backward()
    elif direction == "left":
        turn_left()
    elif direction == "right":
        turn_right()
    elif direction == "stop":
        stop_motors()
    else:
        return jsonify({"error": "unknown direction"}), 400
    return jsonify({"status": "ok", "direction": direction})


@app.route("/face_message", methods=["POST"])
def face_message():
    data = request.get_json(silent=True) or {}
    message = str(data.get("message", ""))
    mood = str(data.get("mood", "")).strip().lower()
    set_face_message(message, mood=mood)
    return jsonify({"status": "ok"})


@app.route("/get_temp")
def get_temp():
    with state_lock:
        return jsonify({"temperature": robot_state.get("temp_c")})


@app.route("/get_hr")
def get_hr():
    with state_lock:
        return jsonify({"bpm": robot_state.get("bpm"), "spo2": robot_state.get("spo2")})


if __name__ == "__main__":
    try:
        # One synchronous write so face.py sees fresh state before Flask starts.
        with state_lock:
            robot_state["camera_status"] = camera_status
        write_face_state()

        print("[INFO] Starting dashboard on http://0.0.0.0:5000")
        app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
    except KeyboardInterrupt:
        print("\n[INFO] Shutting down...")
    finally:
        stop_motors()
        try:
            if max_sensor:
                max_sensor.shutdown()
        except Exception:
            pass
        try:
            if camera:
                camera.release()
        except Exception:
            pass
        try:
            if GPIO_AVAILABLE:
                GPIO.cleanup()
        except Exception:
            pass
        # Final face_state flush (best-effort).
        try:
            write_face_state()
        except Exception:
            pass
        print("[INFO] Clean exit.")
