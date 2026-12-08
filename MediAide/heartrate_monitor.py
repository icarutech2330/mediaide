import os
import glob
import time
import threading
import numpy as np
from max30102 import MAX30102
import hrcalc


# -------------------------------------------------------------
# HEART RATE + SpO₂ CLASS
# -------------------------------------------------------------
class HeartRateMonitor:
    LOOP_TIME = 0.05  # Sampling interval in seconds

    def __init__(self, print_raw=False, print_result=True):
        self.print_raw = print_raw
        self.print_result = print_result
        self.bpm = 0.0
        self.spo2 = 0.0
        self._stop_event = threading.Event()
        self._thread = None

    def _run_sensor(self):
        """Background thread for MAX30102 sensor"""
        try:
            sensor = MAX30102()
        except Exception as e:
            print(f"[ERROR] Failed to initialize MAX30102: {e}")
            return

        ir_data, red_data, bpm_buffer = [], [], []

        print("[INFO] Heart rate monitor started.")
        if self.print_raw:
            print("IR, Red")

        while not self._stop_event.is_set():
            num_bytes = sensor.get_data_present()
            if num_bytes > 0:
                for _ in range(num_bytes):
                    red, ir = sensor.read_fifo()
                    ir_data.append(ir)
                    red_data.append(red)
                    if self.print_raw:
                        print(f"{ir}, {red}")

                # Keep buffer length fixed
                ir_data = ir_data[-100:]
                red_data = red_data[-100:]

                if len(ir_data) == 100:
                    bpm, valid_bpm, spo2, valid_spo2 = hrcalc.calc_hr_and_spo2(ir_data, red_data)

                    # Finger detection
                    if np.mean(ir_data) < 50000 and np.mean(red_data) < 50000:
                        self.bpm = 0
                        self.spo2 = 0
                        if self.print_result:
                            print("Finger not detected")
                    else:
                        if valid_bpm:
                            bpm_buffer.append(bpm)
                            bpm_buffer = bpm_buffer[-4:]  # rolling average
                            self.bpm = round(np.mean(bpm_buffer), 1)
                        if valid_spo2:
                            self.spo2 = round(spo2, 1)

                        if self.print_result:
                            print(f"BPM: {self.bpm:.1f}, SpO₂: {self.spo2:.1f}%")

            time.sleep(self.LOOP_TIME)

        sensor.shutdown()
        print("[INFO] Heart rate monitor stopped.")

    def start(self):
        if self._thread and self._thread.is_alive():
            print("[WARN] Sensor thread already running.")
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_sensor, daemon=True)
        self._thread.start()

    def stop(self, timeout=2.0):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout)
        self.bpm = 0
        self.spo2 = 0


# -------------------------------------------------------------
# DS18B20 TEMPERATURE SENSOR
# -------------------------------------------------------------
def setup_ds18b20():
    """Locate DS18B20 device file."""
    os.system('modprobe w1-gpio')
    os.system('modprobe w1-therm')

    base_dir = '/sys/bus/w1/devices/'
    device_folders = glob.glob(base_dir + '28*')
    if not device_folders:
        raise RuntimeError("No DS18B20 sensor detected.")
    return device_folders[0] + '/w1_slave'


def read_ds18b20(device_file):
    """Read temperature from DS18B20 sensor."""
    with open(device_file, 'r') as f:
        lines = f.readlines()

    # Wait for valid data
    while lines[0].strip()[-3:] != 'YES':
        time.sleep(0.2)
        with open(device_file, 'r') as f:
            lines = f.readlines()

    equals_pos = lines[1].find('t=')
    if equals_pos != -1:
        temp_string = lines[1][equals_pos + 2:]
        temp_c = float(temp_string) / 1000.0
        return temp_c
    else:
        return None


# -------------------------------------------------------------
# MAIN PROGRAM
# -------------------------------------------------------------
if __name__ == "__main__":
    print("[INFO] Initializing sensors...")
    hrm = HeartRateMonitor(print_raw=False, print_result=True)
    hrm.start()

    try:
        ds18b20_file = setup_ds18b20()
    except Exception as e:
        print(f"[ERROR] {e}")
        ds18b20_file = None

    try:
        while True:
            print("\n--- Sensor Readings ---")

            # DS18B20 Temperature
            if ds18b20_file:
                temp_c = read_ds18b20(ds18b20_file)
                print(f"DS18B20 Temp: {temp_c:.2f}\u00B0C")
            else:
                print("DS18B20 not available")

            # Heart rate + SpO2 from MAX30102
            print(f"Heart Rate (BPM): {hrm.bpm:.1f}")
            print(f"SpO₂: {hrm.spo2:.1f}%")

            time.sleep(2)

    except KeyboardInterrupt:
        print("\n[INFO] Stopping sensors...")
        hrm.stop()
        print("[INFO] Program stopped.")
