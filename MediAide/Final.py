import os
import glob
import time
import threading
import numpy as np
import cv2
import RPi.GPIO as GPIO
from flask import Flask, render_template_string, Response, jsonify, request

# -------------------------------------------------------------
# SETUP GPIO MOTOR PINS
# -------------------------------------------------------------
# Change these GPIO pins based on your motor driver setup
IN1, IN2, IN3, IN4 = 17, 18, 23, 22  # Example GPIO pins

GPIO.setmode(GPIO.BCM)
GPIO.setwarnings(False)
for pin in [IN1, IN2, IN3, IN4]:
    GPIO.setup(pin, GPIO.OUT)
    GPIO.output(pin, GPIO.LOW)


def move_forward():
    GPIO.output(IN1, GPIO.HIGH)
    GPIO.output(IN2, GPIO.LOW)
    GPIO.output(IN3, GPIO.HIGH)
    GPIO.output(IN4, GPIO.LOW)


def move_backward():
    GPIO.output(IN1, GPIO.LOW)
    GPIO.output(IN2, GPIO.HIGH)
    GPIO.output(IN3, GPIO.LOW)
    GPIO.output(IN4, GPIO.HIGH)


def turn_left():
    GPIO.output(IN1, GPIO.LOW)
    GPIO.output(IN2, GPIO.HIGH)
    GPIO.output(IN3, GPIO.HIGH)
    GPIO.output(IN4, GPIO.LOW)


def turn_right():
    GPIO.output(IN1, GPIO.HIGH)
    GPIO.output(IN2, GPIO.LOW)
    GPIO.output(IN3, GPIO.LOW)
    GPIO.output(IN4, GPIO.HIGH)


def stop_motors():
    for pin in [IN1, IN2, IN3, IN4]:
        GPIO.output(pin, GPIO.LOW)


# -------------------------------------------------------------
# MAX30102 HEART RATE SENSOR
# -------------------------------------------------------------
try:
    from max30102 import MAX30102
    import hrcalc
    MAX_AVAILABLE = True
except ImportError:
    print("[WARN] MAX30102 not found. Heart sensor disabled.")
    MAX_AVAILABLE = False


class HeartRateMonitor:
    LOOP_TIME = 0.05

    def __init__(self):
        self.bpm = 0.0
        self.spo2 = 0.0
        self._stop_event = threading.Event()
        self._thread = None

    def _run_sensor(self):
        try:
            sensor = MAX30102()
        except Exception as e:
            print(f"[ERROR] Cannot initialize MAX30102: {e}")
            return

        ir_data, red_data, bpm_buf = [], [], []

        print("[INFO] MAX30102 started.")
        while not self._stop_event.is_set():
            num_bytes = sensor.get_data_present()
            if num_bytes > 0:
                for _ in range(num_bytes):
                    red, ir = sensor.read_fifo()
                    ir_data.append(ir)
                    red_data.append(red)
                ir_data = ir_data[-100:]
                red_data = red_data[-100:]

                if len(ir_data) == 100:
                    bpm, valid_bpm, spo2, valid_spo2 = hrcalc.calc_hr_and_spo2(ir_data, red_data)
                    if np.mean(ir_data) < 50000 and np.mean(red_data) < 50000:
                        self.bpm, self.spo2 = 0, 0
                    else:
                        if valid_bpm:
                            bpm_buf.append(bpm)
                            bpm_buf = bpm_buf[-4:]
                            self.bpm = round(np.mean(bpm_buf), 1)
                        if valid_spo2:
                            self.spo2 = round(spo2, 1)
            time.sleep(self.LOOP_TIME)
        sensor.shutdown()
        print("[INFO] MAX30102 stopped.")

    def start(self):
        if not MAX_AVAILABLE:
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_sensor, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(2.0)
        self.bpm, self.spo2 = 0, 0


# -------------------------------------------------------------
# DS18B20 TEMPERATURE SENSOR
# -------------------------------------------------------------
def setup_ds18b20():
    os.system('modprobe w1-gpio')
    os.system('modprobe w1-therm')
    base_dir = '/sys/bus/w1/devices/'
    device_folders = glob.glob(base_dir + '28*')
    if not device_folders:
        print("[WARN] No DS18B20 found.")
        return None
    return device_folders[0] + '/w1_slave'


def read_ds18b20(device_file):
    if not device_file:
        return None
    with open(device_file, 'r') as f:
        lines = f.readlines()
    while lines[0].strip()[-3:] != 'YES':
        time.sleep(0.2)
        with open(device_file, 'r') as f:
            lines = f.readlines()
    equals_pos = lines[1].find('t=')
    if equals_pos != -1:
        temp_string = lines[1][equals_pos + 2:]
        temp_c = float(temp_string) / 1000.0
        return round(temp_c, 2)
    return None


# -------------------------------------------------------------
# USB CAMERA STREAM
# -------------------------------------------------------------
camera = cv2.VideoCapture(0)
camera.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)


def generate_frames():
    while True:
        success, frame = camera.read()
        if not success:
            break
        frame = cv2.flip(frame, 1)
        _, buffer = cv2.imencode('.jpg', frame)
        yield (b'--frame\r\n'
               b'Content-Type: image/jpeg\r\n\r\n' + buffer.tobytes() + b'\r\n')


# -------------------------------------------------------------
# FLASK APP
# -------------------------------------------------------------
app = Flask(__name__)
hrm = HeartRateMonitor()
hrm.start()
ds18b20_file = setup_ds18b20()

HTML_PAGE = """
<!DOCTYPE html>
<html>
<head>
  <title>Medical Robot Control</title>
  <style>
    body { text-align: center; background: #111; color: white; font-family: Arial; }
    img { border-radius: 12px; width: 90%; max-width: 600px; margin-top: 10px; }
    button {
      background: #007bff; color: white; border: none;
      padding: 12px 20px; margin: 8px; border-radius: 8px;
      font-size: 16px; cursor: pointer;
    }
    button:hover { background: #0056b3; }
    .controls { margin-top: 20px; }
    .sensor { margin-top: 20px; font-size: 18px; }
  </style>
</head>
<body>
  <h1>🤖 Medical Robot Dashboard</h1>
  <img src="{{ url_for('video_feed') }}">

  <div class="controls">
    <button onclick="move('forward')">⬆ Forward</button><br>
    <button onclick="move('left')">⬅ Left</button>
    <button onclick="move('stop')">⏹ Stop</button>
    <button onclick="move('right')">➡ Right</button><br>
    <button onclick="move('backward')">⬇ Backward</button>
  </div>

  <div class="sensor">
    <button onclick="getTemp()">🌡 DS18B20</button>
    <button onclick="getHeart()">❤️ MAX30102</button>
  </div>

  <div id="output"></div>

  <script>
    function move(direction) {
      fetch('/move/' + direction);
    }
    function getTemp() {
      fetch('/get_temp').then(r => r.json()).then(d => {
        document.getElementById('output').innerHTML =
          `<h3>Temperature: ${d.temperature}</h3>`;
      });
    }
    function getHeart() {
      fetch('/get_hr').then(r => r.json()).then(d => {
        document.getElementById('output').innerHTML =
          `<h3>Heart Rate: ${d.bpm} BPM<br>SpO₂: ${d.spo2}%</h3>`;
      });
    }
  </script>
</body>
</html>
"""


@app.route('/')
def index():
    return render_template_string(HTML_PAGE)


@app.route('/video_feed')
def video_feed():
    return Response(generate_frames(), mimetype='multipart/x-mixed-replace; boundary=frame')


@app.route('/get_temp')
def get_temp():
    temp_c = read_ds18b20(ds18b20_file)
    if temp_c is None:
        return jsonify({"temperature": "Error"})
    return jsonify({"temperature": f"{temp_c:.2f} C"})


@app.route('/get_hr')
def get_hr():
    if not MAX_AVAILABLE:
        return jsonify({"bpm": "N/A", "spo2": "N/A"})
    return jsonify({"bpm": hrm.bpm, "spo2": hrm.spo2})


@app.route('/move/<direction>')
def move(direction):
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
    print(f"[INFO] Movement: {direction}")
    return jsonify({"status": direction})


# -------------------------------------------------------------
# MAIN
# -------------------------------------------------------------
if __name__ == "__main__":
    try:
        print("[INFO] Starting Flask web server on port 5000...")
        app.run(host='0.0.0.0', port=5000, debug=False)
    except KeyboardInterrupt:
        print("\n[INFO] Shutting down...")
    finally:
        hrm.stop()
        stop_motors()
        camera.release()
        GPIO.cleanup()
        print("[INFO] Clean exit.")
