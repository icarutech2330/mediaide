#!/usr/bin/env python3
"""
Raspberry Pi sensor reader for:
- MAX30102 (heart rate / SpO2) over I2C  (address 0x57)
- DS18B20 temperature sensor over 1-Wire

Wiring:
  MAX30102  VIN        -> 3.3V        (Pin 1)
  MAX30102  SDA        -> GPIO2 / SDA (Pin 3)
  MAX30102  SCL        -> GPIO3 / SCL (Pin 5)
  MAX30102  GND        -> GND         (Pin 6)
  MAX30102  INT        -> not connected

  DS18B20   VCC (Red)    -> 3.3V      (Pin 17)
  DS18B20   DATA (Yellow)-> GPIO4     (Pin 7)
  DS18B20   GND (Black)  -> GND       (Pin 9/14/20/25/30/34/39)

IMPORTANT: DS18B20 needs a 4.7k ohm pull-up resistor between DATA (GPIO4) and 3.3V.

Raspberry Pi setup:
  1. Enable interfaces:
       sudo raspi-config
         -> Interface Options -> I2C    -> Enable
         -> Interface Options -> 1-Wire -> Enable
     Reboot after enabling.

  2. Install packages (use a venv on Raspberry Pi OS Bookworm+):
       cd ~/Desktop/mediaide
       python3 -m venv venv
       source venv/bin/activate
       pip install --upgrade pip
       pip install smbus2

  3. Verify wiring/devices:
       i2cdetect -y 1             # MAX30102 should show at address 57
       ls /sys/bus/w1/devices/    # DS18B20 should appear as 28-xxxxxxxxxxxx

Run:
  cd ~/Desktop/mediaide
  source venv/bin/activate
  python rpi_health_sensors.py

Notes:
- HR/SpO2 values are basic estimates from raw MAX30102 signals (not medical-grade).
- For stable HR/SpO2, keep your finger still on the sensor for 10-15 seconds.
"""

from __future__ import annotations

import glob
import sys
import time
import threading
from statistics import median
from collections import deque
from typing import Optional

# -----------------------------
# DS18B20 (1-Wire temperature)
# -----------------------------
W1_BASE_DIR = "/sys/bus/w1/devices/"
W1_DEVICE_PATTERN = "28-*"


def find_ds18b20_device_file() -> Optional[str]:
    """Return the w1_slave path for the first DS18B20 found, or None."""
    matches = glob.glob(W1_BASE_DIR + W1_DEVICE_PATTERN)
    if not matches:
        return None
    # If multiple sensors are connected, this picks the first one.
    return matches[0] + "/w1_slave"


def read_ds18b20_c(device_file: Optional[str] = None) -> Optional[float]:
    """Read DS18B20 temperature in Celsius. Returns None when unavailable."""
    if device_file is None:
        device_file = find_ds18b20_device_file()
    if device_file is None:
        return None

    try:
        with open(device_file, "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f.read().strip().splitlines()]
        if len(lines) < 2 or not lines[0].endswith("YES"):
            return None  # CRC failed; try again next loop
        eq_pos = lines[1].find("t=")
        if eq_pos == -1:
            return None
        milli_c = int(lines[1][eq_pos + 2 :])
        return milli_c / 1000.0
    except (FileNotFoundError, OSError, ValueError) as exc:
        print(f"[DS18B20] Read error: {exc}", file=sys.stderr)
        return None


# -----------------------------
# MAX30102 (Heart rate / SpO2)
# -----------------------------
MAX30102_ADDR = 0x57
FIFO_SAMPLE_RATE = 25.0  # 100 Hz / 4-sample averaging
POLL_INTERVAL = 0.01
FINGER_THRESHOLD = 5000
MIN_IR_SPAN = 200
MIN_RED_SPAN = 30

# Registers
REG_INTR_STATUS_1 = 0x00
REG_INTR_STATUS_2 = 0x01
REG_INTR_ENABLE_1 = 0x02
REG_INTR_ENABLE_2 = 0x03
REG_FIFO_WR_PTR = 0x04
REG_OVF_COUNTER = 0x05
REG_FIFO_RD_PTR = 0x06
REG_FIFO_DATA = 0x07
REG_FIFO_CONFIG = 0x08
REG_MODE_CONFIG = 0x09
REG_SPO2_CONFIG = 0x0A
REG_LED1_PA = 0x0C  # Red LED
REG_LED2_PA = 0x0D  # IR LED
REG_PILOT_PA = 0x10
REG_PART_ID = 0xFF


class MAX30102:
    """Minimal MAX30102 driver using smbus2 (no external max30102 package needed)."""

    def __init__(self, bus_num: int = 1, address: int = MAX30102_ADDR):
        from smbus2 import SMBus  # type: ignore

        self.address = address
        self.bus = SMBus(bus_num)
        self.fifo_discontinuity = False
        try:
            self._reset()
            self._setup()
        except Exception:
            self.bus.close()
            raise

    def _write(self, reg: int, value: int) -> None:
        self.bus.write_byte_data(self.address, reg, value & 0xFF)

    def _read(self, reg: int) -> int:
        return self.bus.read_byte_data(self.address, reg)

    def _reset(self) -> None:
        self._write(REG_MODE_CONFIG, 0x40)  # Reset bit
        for _ in range(50):
            if not (self._read(REG_MODE_CONFIG) & 0x40):
                return
            time.sleep(0.01)
        raise OSError("MAX30102 reset timed out")

    def _clear_fifo(self) -> None:
        self._write(REG_FIFO_WR_PTR, 0)
        self._write(REG_OVF_COUNTER, 0)
        self._write(REG_FIFO_RD_PTR, 0)

    def _setup(self) -> None:
        self._write(REG_INTR_ENABLE_1, 0xC0)
        self._write(REG_INTR_ENABLE_2, 0x00)
        self._clear_fifo()
        # Average 4 samples; rollover enabled; almost-full threshold 15.
        self._write(REG_FIFO_CONFIG, 0x5F)
        # ADC range 4096 nA; 100 Hz; 411 us; 18-bit resolution.
        self._write(REG_SPO2_CONFIG, 0x27)
        # Keep the LED currents from the original working program.
        self._write(REG_LED1_PA, 0x24)
        self._write(REG_LED2_PA, 0x24)
        self._write(REG_MODE_CONFIG, 0x03)

    def get_part_id(self) -> int:
        return self._read(REG_PART_ID)

    def read_fifo(self) -> tuple[list[int], list[int]]:
        """Read available samples from FIFO. Returns (red_list, ir_list)."""
        self.fifo_discontinuity = False
        status = self._read(REG_INTR_STATUS_1)
        self._read(REG_INTR_STATUS_2)
        wr_ptr = self._read(REG_FIFO_WR_PTR) & 0x1F
        rd_ptr = self._read(REG_FIFO_RD_PTR) & 0x1F
        overflow = self._read(REG_OVF_COUNTER) & 0x1F
        # Do not estimate pulse intervals across a gap in the data.
        # A full FIFO can also have equal read/write pointers.
        if overflow or (wr_ptr == rd_ptr and status & 0x80):
            self._write(REG_MODE_CONFIG, 0x83)  # pause conversions
            self._clear_fifo()
            self._write(REG_MODE_CONFIG, 0x03)
            self.fifo_discontinuity = True
            print(f"[MAX30102] FIFO gap (overflow={overflow}); restarting buffer", flush=True)
            return [], []
        num_samples = (wr_ptr - rd_ptr) & 0x1F
        if not num_samples:
            return [], []

        red_samples: list[int] = []
        ir_samples: list[int] = []

        for _ in range(num_samples):
            # Read 6 bytes: red(3) + ir(3)
            data = self.bus.read_i2c_block_data(self.address, REG_FIFO_DATA, 6)
            red = ((data[0] << 16) | (data[1] << 8) | data[2]) & 0x3FFFF
            ir = ((data[3] << 16) | (data[4] << 8) | data[5]) & 0x3FFFF
            red_samples.append(red)
            ir_samples.append(ir)

        return red_samples, ir_samples

    def shutdown(self) -> None:
        try:
            # Set SHDN bit
            current = self._read(REG_MODE_CONFIG)
            self._write(REG_MODE_CONFIG, current | 0x80)
        except Exception:
            pass
        try:
            self.bus.close()
        except Exception:
            pass


class HeartRateSpO2Estimator:
    """Experimental estimates only; not calibrated for clinical use."""

    def __init__(self, sample_rate: float = FIFO_SAMPLE_RATE):
        self.sample_rate = float(sample_rate)
        self.reset()

    def reset(self) -> None:
        size = max(100, round(8 * self.sample_rate))
        self.ir_buffer: deque[int] = deque(maxlen=size)
        self.red_buffer: deque[int] = deque(maxlen=size)
        self.smooth: deque[float] = deque(maxlen=max(3, round(2 * self.sample_rate)))
        self.beat_intervals: deque[float] = deque(maxlen=5)
        self.hr_smooth: deque[float] = deque(maxlen=8)
        self.spo2_smooth: deque[float] = deque(maxlen=12)
        self.sample_index = 0
        self.last_peak_index: Optional[int] = None
        self.last_sample_at: Optional[float] = None
        self.bad_samples = 0
        self.last_good_hr: Optional[float] = None
        self.last_good_spo2: Optional[float] = None
        self.last_good_hr_at: Optional[float] = None
        self.last_good_spo2_at: Optional[float] = None

    def add_samples(self, reds: list[int], irs: list[int]) -> None:
        # Every FIFO sample is evaluated, independent of batch size.
        for red, ir in zip(reds, irs):
            if ir < FINGER_THRESHOLD:
                self.bad_samples += 1
                # Don't reset on a single bad sample; tolerate brief drops.
                if self.bad_samples >= 25:
                    self.reset()
                continue
            self.bad_samples = 0
            self.red_buffer.append(red)
            self.ir_buffer.append(ir)
            self.sample_index += 1
            self.last_sample_at = time.monotonic()
            recent = list(self.ir_buffer)[-3:]
            self.smooth.append(sum(recent) / len(recent))
            if len(self.smooth) < max(3, round(2 * self.sample_rate)):
                continue
            low, high = min(self.smooth), max(self.smooth)
            if high - low < MIN_IR_SPAN:
                continue
            a, b, c = list(self.smooth)[-3:]
            threshold = low + 0.60 * (high - low)
            # Local maximum, not a simultaneous threshold crossing and peak.
            if not (a < b and b >= c and b >= threshold):
                continue
            peak_index = self.sample_index - 1
            if self.last_peak_index is not None:
                interval = (peak_index - self.last_peak_index) / self.sample_rate
                if interval < 0.30:
                    continue  # ignore closely spaced noise peaks
                if interval <= 2.0:
                    self.beat_intervals.append(interval)
                else:
                    self.beat_intervals.clear()
            self.last_peak_index = peak_index

    def finger_detected(self) -> bool:
        return (len(self.ir_buffer) >= 10 and self.last_sample_at is not None
                and time.monotonic() - self.last_sample_at < 2.0)

    def get_hr(self) -> Optional[float]:
        now = time.monotonic()
        if not self.finger_detected() or self.last_peak_index is None:
            if self.last_good_hr is not None and self.last_good_hr_at and (now - self.last_good_hr_at) < 5:
                return self.last_good_hr
            return None
        if (self.sample_index - self.last_peak_index) / self.sample_rate > 2.5:
            self.beat_intervals.clear()
            self.hr_smooth.clear()
            if self.last_good_hr is not None and self.last_good_hr_at and (now - self.last_good_hr_at) < 5:
                return self.last_good_hr
            return None
        if len(self.beat_intervals) < 2:
            if self.last_good_hr is not None and self.last_good_hr_at and (now - self.last_good_hr_at) < 5:
                return self.last_good_hr
            return None
        bpm = 60.0 / median(self.beat_intervals)
        if 30 <= bpm <= 200:
            self.hr_smooth.append(bpm)
            hr = sum(self.hr_smooth) / len(self.hr_smooth)
            self.last_good_hr = hr
            self.last_good_hr_at = now
            return hr
        if self.last_good_hr is not None and self.last_good_hr_at and (now - self.last_good_hr_at) < 5:
            return self.last_good_hr
        return None

    def get_spo2(self) -> Optional[float]:
        # Preserve the original empirical ratio-of-ratios formula.
        # A minimum four-second window is required; reject weak or clipped signals.
        now = time.monotonic()
        n = round(4 * self.sample_rate)
        if not self.finger_detected() or len(self.ir_buffer) < n:
            if self.last_good_spo2 is not None and self.last_good_spo2_at and (now - self.last_good_spo2_at) < 5:
                return self.last_good_spo2
            return None
        ir = list(self.ir_buffer)[-n:]
        red = list(self.red_buffer)[-n:]
        ir_dc, red_dc = sum(ir) / n, sum(red) / n
        ir_ac, red_ac = max(ir) - min(ir), max(red) - min(red)
        if (ir_dc < FINGER_THRESHOLD or red_dc <= 0
                or ir_ac < MIN_IR_SPAN or red_ac < MIN_RED_SPAN
                or max(ir) >= 0x3FFFF or max(red) >= 0x3FFFF):
            if self.last_good_spo2 is not None and self.last_good_spo2_at and (now - self.last_good_spo2_at) < 5:
                return self.last_good_spo2
            return None
        ratio = (red_ac / red_dc) / (ir_ac / ir_dc)
        value = 110.0 - 25.0 * ratio
        if value < 0:
            if self.last_good_spo2 is not None and self.last_good_spo2_at and (now - self.last_good_spo2_at) < 5:
                return self.last_good_spo2
            return None
        value = min(100.0, value)
        # Smooth to reduce jitter; keep only realistic readings.
        if 85.0 <= value <= 100.0:
            self.spo2_smooth.append(value)
            spo2 = sum(self.spo2_smooth) / len(self.spo2_smooth)
            self.last_good_spo2 = spo2
            self.last_good_spo2_at = now
            return spo2
        if self.last_good_spo2 is not None and self.last_good_spo2_at and (now - self.last_good_spo2_at) < 5:
            return self.last_good_spo2
        return None


# -----------------------------
# App helpers
# -----------------------------
def init_max30102() -> Optional[MAX30102]:
    try:
        sensor = MAX30102(bus_num=1, address=MAX30102_ADDR)
        part_id = sensor.get_part_id()
        if part_id not in (0x15, 0x00):  # 0x15 expected; some clones vary
            print(f"[MAX30102] Unexpected PART_ID: 0x{part_id:02X} (expected 0x15). Continuing anyway.")
        else:
            print(f"[MAX30102] PART_ID: 0x{part_id:02X}")
        return sensor
    except ModuleNotFoundError as exc:
        print(f"[MAX30102] Missing dependency: {exc}. Install with: pip install smbus2", file=sys.stderr)
        return None
    except FileNotFoundError:
        print("[MAX30102] I2C bus not found. Enable I2C with raspi-config and reboot.", file=sys.stderr)
        return None
    except PermissionError:
        print("[MAX30102] Permission denied on I2C. Try running with sudo or add user to i2c group.", file=sys.stderr)
        return None
    except Exception as exc:
        print(f"[MAX30102] Init error: {exc}", file=sys.stderr)
        print("[MAX30102] Check wiring and run: i2cdetect -y 1 (expect 57)", file=sys.stderr)
        return None


def format_reading(temp_c: Optional[float], hr: Optional[float], spo2: Optional[float], ir: Optional[int], red: Optional[int], finger: bool) -> str:
    parts = []
    if temp_c is None:
        parts.append("Temp: N/A")
    else:
        temp_f = temp_c * 9.0 / 5.0 + 32.0
        parts.append(f"Temp: {temp_c:.2f} C ({temp_f:.2f} F)")

    if not finger:
        parts.append("HR: -- (place finger on sensor)")
        parts.append("SpO2: --")
    else:
        parts.append(f"HR: {hr:.0f} bpm" if isinstance(hr, (int, float)) else "HR: calculating...")
        parts.append(f"SpO2: {spo2:.1f} %" if isinstance(spo2, (int, float)) else "SpO2: calculating...")

    if ir is not None or red is not None:
        parts.append(f"IR: {ir if ir is not None else 'N/A'}")
        parts.append(f"RED: {red if red is not None else 'N/A'}")

    return " | ".join(parts)


def main() -> int:
    print("Raspberry Pi health sensor monitor")
    print("Press Ctrl+C to stop.\n")

    ds18b20_file = find_ds18b20_device_file()
    if ds18b20_file:
        print(f"[DS18B20] Found device: {ds18b20_file}")
    else:
        print(
            "[DS18B20] No device found under /sys/bus/w1/devices/28-*.\n"
            "           Check wiring, 4.7k pull-up resistor, and that 1-Wire is enabled."
        )

    max_sensor = init_max30102()
    estimator = HeartRateSpO2Estimator(sample_rate=FIFO_SAMPLE_RATE) if max_sensor else None
    if max_sensor:
        print("[MAX30102] Initialized on I2C (address 0x57).")
        print("[MAX30102] Place your finger gently on the sensor for stable readings.")
    else:
        print("[MAX30102] Not available. Continuing with temperature readings only.")

    print()
    temp_c: Optional[float] = None
    stop_event = threading.Event()

    def temperature_worker():
        nonlocal temp_c, ds18b20_file
        while not stop_event.is_set():
            ds18b20_file = find_ds18b20_device_file()
            temp_c = read_ds18b20_c(ds18b20_file)
            stop_event.wait(2.0)

    worker = threading.Thread(target=temperature_worker, daemon=True)
    worker.start()
    last_print = 0.0
    last_data = time.monotonic()
    ir_val = red_val = None
    try:
        while True:
            now = time.monotonic()
            hr = spo2 = None
            finger = False
            if max_sensor and estimator:
                try:
                    reds, irs = max_sensor.read_fifo()
                    if max_sensor.fifo_discontinuity:
                        estimator.reset()
                        ir_val = red_val = None
                    if reds and irs:
                        if now - last_data >= 1.0:
                            estimator.reset()
                        last_data = now
                        estimator.add_samples(reds, irs)
                        ir_val = round(sum(irs) / len(irs))
                        red_val = round(sum(reds) / len(reds))
                    elif now - last_data >= 1.0:
                        estimator.reset()
                        ir_val = red_val = None
                    finger = estimator.finger_detected()
                    hr = estimator.get_hr()
                    spo2 = estimator.get_spo2()
                except OSError as exc:
                    estimator.reset()
                    ir_val = red_val = None
                    print(f"[MAX30102] I2C read error: {exc}", file=sys.stderr)
                    time.sleep(0.1)
            if now - last_print >= 1.0:
                timestamp = time.strftime("%H:%M:%S")
                print(f"[{timestamp}] {format_reading(temp_c, hr, spo2, ir_val, red_val, finger)}", flush=True)
                last_print = now
            stop_event.wait(POLL_INTERVAL)

    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        stop_event.set()
        worker.join(timeout=2.0)
        if max_sensor:
            max_sensor.shutdown()
        print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
