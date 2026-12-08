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

from flask import Flask, Response, jsonify, render_template, request

# Reuse the proven sensor code (same as rpi_health_sensors.py)
from rpi_health_sensors import (
    FIFO_SAMPLE_RATE,
    POLL_INTERVAL,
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
stop_event = threading.Event()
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
    stop_event.wait(0.5)
    while not stop_event.is_set():
        with state_lock:
            snapshot = dict(face_state)
        _write_face_state_snapshot(snapshot)
        stop_event.wait(1.0)


# -----------------------------
# GPIO Motor control
# -----------------------------
GPIO = None
GPIO_AVAILABLE = False
motor_lock = threading.RLock()
motor_deadline = 0.0
MOTOR_TIMEOUT = 0.8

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
    global motor_deadline
    with motor_lock:
        if not GPIO_AVAILABLE:
            return
        for pin, level in zip(MOTOR_PINS, (a, b, c, d)):
            GPIO.output(pin, level)
        motor_deadline = time.monotonic() + MOTOR_TIMEOUT
        with state_lock:
            robot_state["motor"] = name


def move_forward():
    _set_motor(GPIO.HIGH, GPIO.LOW, GPIO.LOW, GPIO.HIGH, "forward") if GPIO_AVAILABLE else _set_motor(1, 0, 0, 1, "forward")


def move_backward():
    _set_motor(GPIO.LOW, GPIO.HIGH, GPIO.HIGH, GPIO.LOW, "backward") if GPIO_AVAILABLE else _set_motor(0, 1, 1, 0, "backward")


def turn_left():
    _set_motor(GPIO.HIGH, GPIO.LOW, GPIO.HIGH, GPIO.LOW, "left") if GPIO_AVAILABLE else _set_motor(1, 0, 1, 0, "left")


def turn_right():
    _set_motor(GPIO.LOW, GPIO.HIGH, GPIO.LOW, GPIO.HIGH, "right") if GPIO_AVAILABLE else _set_motor(0, 1, 0, 1, "right")


def stop_motors():
    global motor_deadline
    with motor_lock:
        motor_deadline = 0.0
        if GPIO_AVAILABLE:
            for pin in MOTOR_PINS:
                GPIO.output(pin, GPIO.LOW)
        with state_lock:
            robot_state["motor"] = "stop"


def motor_watchdog():
    while not stop_event.wait(0.05):
        with motor_lock:
            if motor_deadline and time.monotonic() >= motor_deadline:
                stop_motors()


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


def publish_vitals(finger=False, hr=None, spo2=None, *, new_data=False, available=None):
    """Publish current estimates; never retain an old reading as a new one."""
    with state_lock:
        robot_state["finger_detected"] = bool(finger)
        for key, value in (("bpm", hr), ("spo2", spo2)):
            value = round(float(value), 1) if finger and value is not None else None
            robot_state[key] = value
            face_state[key] = value
        if new_data:
            robot_state["last_sensor_time"] = time.strftime("%H:%M:%S")
        if available is not None:
            robot_state["max30102_available"] = available


def init_sensor():
    global max_sensor, estimator
    sensor = None
    try:
        sensor = MAX30102(bus_num=1, address=0x57)
        print(f"[MAX30102] PART_ID: 0x{sensor.get_part_id():02X}", flush=True)
        estimator = HeartRateSpO2Estimator(sample_rate=FIFO_SAMPLE_RATE)
        max_sensor = sensor
        publish_vitals(available=True)
        print(f"[MAX30102] Initialized. FIFO rate: {FIFO_SAMPLE_RATE:g} Hz", flush=True)
        return True
    except Exception as e:
        if sensor is not None:
            sensor.shutdown()
        max_sensor = estimator = None
        publish_vitals(available=False)
        print(f"[MAX30102] Not available: {e}", flush=True)
        return False


def temp_loop():
    global ds18b20_file
    while not stop_event.is_set():
        try:
            ds18b20_file = find_ds18b20_device_file()
            t = read_ds18b20_c(ds18b20_file)
            with state_lock:
                value = round(float(t), 2) if t is not None else None
                robot_state["temp_c"] = value
                face_state["temp_c"] = value
                if value is not None:
                    robot_state["last_temp_time"] = time.strftime("%H:%M:%S")
        except Exception as e:
            print(f"[DS18B20] Loop error: {e}", flush=True)
        stop_event.wait(2.0)


def sensor_loop():
    """Single owner of the MAX30102; independent of Flask and temperature."""
    global max_sensor, estimator
    last_retry = float("-inf")
    last_debug = 0.0
    last_data = time.monotonic()
    last_ir = last_red = None
    errors = 0
    try:
        while not stop_event.is_set():
            now = time.monotonic()
            if max_sensor is None:
                if now - last_retry >= 5.0:
                    last_retry = now
                    if init_sensor():
                        last_data = time.monotonic()
                        errors = 0
                stop_event.wait(POLL_INTERVAL)
                continue
            try:
                reds, irs = max_sensor.read_fifo()
                if max_sensor.fifo_discontinuity:
                    estimator.reset()
                    last_ir = last_red = None
                    publish_vitals()
                if reds and irs:
                    if now - last_data >= 1.0:
                        estimator.reset()
                    last_data = now
                    estimator.add_samples(reds, irs)
                    last_ir = round(sum(irs) / len(irs))
                    last_red = round(sum(reds) / len(reds))
                elif now - last_data >= 1.0:
                    estimator.reset()
                    last_ir = last_red = None
                if now - last_data >= 2.0:
                    raise OSError("No FIFO samples for 2 seconds")
                finger = estimator.finger_detected()
                hr = estimator.get_hr()
                spo2 = estimator.get_spo2()
                publish_vitals(finger, hr, spo2, new_data=bool(irs))
                errors = 0
                if now - last_debug >= 1.0:
                    print(f"[MAX30102] finger={finger} ir={last_ir} red={last_red} "
                          f"bpm={hr} spo2={spo2} ir_buf={len(estimator.ir_buffer)} "
                          f"red_buf={len(estimator.red_buffer)}", flush=True)
                    last_debug = now
            except Exception as e:
                errors += 1
                estimator.reset()
                last_ir = last_red = None
                publish_vitals()
                print(f"[MAX30102] Read error ({errors}): {e}", flush=True)
                if errors >= 5:
                    max_sensor.shutdown()
                    max_sensor = estimator = None
                    publish_vitals(available=False)
                    last_retry = time.monotonic()
                stop_event.wait(0.1)
            stop_event.wait(POLL_INTERVAL)
    finally:
        if max_sensor is not None:
            max_sensor.shutdown()
        max_sensor = estimator = None
        publish_vitals(available=False)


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

@app.route("/")
def index():
    return render_template("dashboard.html")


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
            "max30102_available": robot_state["max30102_available"],
        })


@app.route("/move/<direction>", methods=["POST"])
def move(direction):
    direction = direction.lower()
    if direction != "stop" and not GPIO_AVAILABLE:
        return jsonify({"error": "GPIO unavailable"}), 503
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
    message = str(data.get("message", ""))[:300]
    mood = str(data.get("mood", "")).strip().lower()
    if mood not in ("", "happy", "normal", "laugh"):
        return jsonify({"error": "unsupported mood"}), 400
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
    workers = [
        threading.Thread(target=motor_watchdog, daemon=True, name="Motor watchdog"),
        threading.Thread(target=sensor_loop, daemon=True, name="MAX30102"),
        threading.Thread(target=temp_loop, daemon=True, name="DS18B20"),
        threading.Thread(target=face_state_writer, daemon=True, name="Face state"),
    ]
    try:
        write_face_state()
        for worker in workers:
            worker.start()
        open_camera()
        print("[INFO] Starting dashboard on http://0.0.0.0:5000", flush=True)
        app.run(host="0.0.0.0", port=5000, debug=False, threaded=True, use_reloader=False)
    except KeyboardInterrupt:
        print("\n[INFO] Shutting down...")
    finally:
        stop_event.set()
        stop_motors()
        for worker in workers:
            if worker.ident is not None:
                worker.join(timeout=3.0)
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
        write_face_state()
        print("[INFO] Clean exit.")
