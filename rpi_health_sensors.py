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
        self._reset()
        self._setup()

    def _write(self, reg: int, value: int) -> None:
        self.bus.write_byte_data(self.address, reg, value & 0xFF)

    def _read(self, reg: int) -> int:
        return self.bus.read_byte_data(self.address, reg)

    def _reset(self) -> None:
        self._write(REG_MODE_CONFIG, 0x40)  # Reset bit
        # Wait for reset to clear
        for _ in range(50):
            try:
                mode = self._read(REG_MODE_CONFIG)
            except Exception:
                mode = 0
            if (mode & 0x40) == 0:
                break
            time.sleep(0.01)

    def _setup(self) -> None:
        # Interrupts: new sample ready
        self._write(REG_INTR_ENABLE_1, 0xC0)
        self._write(REG_INTR_ENABLE_2, 0x00)

        # Clear pointers
        self._write(REG_FIFO_WR_PTR, 0x00)
        self._write(REG_OVF_COUNTER, 0x00)
        self._write(REG_FIFO_RD_PTR, 0x00)

        # FIFO config: sample avg = 4, FIFO rollover enabled, almost full = 15
        # 010 (avg4) | 1 (rollover) | 01111 (almost full) = 0x4F
        self._write(REG_FIFO_CONFIG, 0x4F)

        # Mode config: SpO2 mode (Red + IR)
        self._write(REG_MODE_CONFIG, 0x03)

        # SPO2 config: ADC range 4096nA (01), sample rate 100Hz (011), pulse width 411us (11)
        # 01 011 11 = 0x27
        self._write(REG_SPO2_CONFIG, 0x27)

        # LED pulse amplitudes (tune if signal is too weak/strong)
        self._write(REG_LED1_PA, 0x24)  # Red
        self._write(REG_LED2_PA, 0x24)  # IR
        self._write(REG_PILOT_PA, 0x7F)

    def get_part_id(self) -> int:
        return self._read(REG_PART_ID)

    def read_fifo(self) -> tuple[list[int], list[int]]:
        """Read available samples from FIFO. Returns (red_list, ir_list)."""
        # Clear interrupt status
        try:
            self._read(REG_INTR_STATUS_1)
            self._read(REG_INTR_STATUS_2)
        except Exception:
            pass

        wr_ptr = self._read(REG_FIFO_WR_PTR)
        rd_ptr = self._read(REG_FIFO_RD_PTR)
        num_samples = (wr_ptr - rd_ptr) & 0x1F
        if num_samples == 0:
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
    """
    Basic HR/SpO2 estimator from MAX30102 IR/Red samples.

    This is a simple educational estimator, not medical-grade.
    """

    def __init__(self, sample_rate: float = 100.0):
        self.sample_rate = sample_rate
        self.ir_buffer: deque[int] = deque(maxlen=400)   # ~4 seconds
        self.red_buffer: deque[int] = deque(maxlen=400)
        self.last_beat_time: Optional[float] = None
        self.beat_intervals: deque[float] = deque(maxlen=8)

    def add_samples(self, reds: list[int], irs: list[int]) -> None:
        now = time.monotonic()
        for red, ir in zip(reds, irs):
            self.red_buffer.append(red)
            self.ir_buffer.append(ir)

        # Simple beat detection on IR signal using local threshold crossing.
        if len(self.ir_buffer) < 50:
            return

        ir = list(self.ir_buffer)
        # Use a moving baseline (mean of recent window)
        window = ir[-50:]
        baseline = sum(window) / len(window)
        # Dynamic threshold: a fraction above baseline
        # Also require finger present (IR signal strong enough)
        if baseline < 5000:
            # Likely no finger on sensor
            return

        # Detect a rising crossing above threshold in the latest samples.
        # Threshold: baseline + small margin based on signal swing.
        span = max(window) - min(window)
        if span < 200:
            return
        threshold = baseline + span * 0.35

        # Check last 3 points for an upward crossing
        if len(ir) >= 3:
            a, b, c = ir[-3], ir[-2], ir[-1]
            crossed = a < threshold <= b and b >= c  # local peak-ish crossing
            if crossed:
                if self.last_beat_time is None or (now - self.last_beat_time) > 0.3:
                    if self.last_beat_time is not None:
                        interval = now - self.last_beat_time
                        if 0.3 <= interval <= 2.0:  # 30-200 bpm range
                            self.beat_intervals.append(interval)
                    self.last_beat_time = now

    def get_hr(self) -> Optional[float]:
        if len(self.beat_intervals) < 2:
            return None
        avg_interval = sum(self.beat_intervals) / len(self.beat_intervals)
        if avg_interval <= 0:
            return None
        bpm = 60.0 / avg_interval
        if 30 <= bpm <= 220:
            return bpm
        return None

    def get_spo2(self) -> Optional[float]:
        """
        Very rough SpO2 estimate from ratio of ratios (AC/DC of red and IR).
        This is approximate and should NOT be used for medical decisions.
        """
        if len(self.ir_buffer) < 100 or len(self.red_buffer) < 100:
            return None

        ir = list(self.ir_buffer)[-100:]
        red = list(self.red_buffer)[-100:]

        ir_dc = sum(ir) / len(ir)
        red_dc = sum(red) / len(red)
        if ir_dc <= 0 or red_dc <= 0:
            return None

        # No finger detected
        if ir_dc < 5000:
            return None

        ir_ac = max(ir) - min(ir)
        red_ac = max(red) - min(red)
        if ir_ac <= 0:
            return None

        # Ratio of ratios
        r = (red_ac / red_dc) / (ir_ac / ir_dc)
        # Common empirical approximation
        spo2 = 110.0 - 25.0 * r
        # Clamp to plausible range
        spo2 = max(70.0, min(100.0, spo2))
        return spo2

    def finger_detected(self) -> bool:
        if len(self.ir_buffer) < 10:
            return False
        ir_recent = list(self.ir_buffer)[-10:]
        return (sum(ir_recent) / len(ir_recent)) > 5000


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
    estimator = HeartRateSpO2Estimator(sample_rate=100.0) if max_sensor else None
    if max_sensor:
        print("[MAX30102] Initialized on I2C (address 0x57).")
        print("[MAX30102] Place your finger gently on the sensor for stable readings.")
    else:
        print("[MAX30102] Not available. Continuing with temperature readings only.")

    print()
    last_temp_read = 0.0
    temp_c: Optional[float] = None
    last_print = 0.0

    try:
        while True:
            now = time.monotonic()

            # DS18B20 conversion can be slow; read every 2 seconds.
            if now - last_temp_read >= 2.0:
                temp_c = read_ds18b20_c(ds18b20_file)
                last_temp_read = now

            hr = spo2 = None
            ir_val = red_val = None
            finger = False

            if max_sensor and estimator:
                try:
                    reds, irs = max_sensor.read_fifo()
                    if reds and irs:
                        estimator.add_samples(reds, irs)
                        ir_val = int(sum(irs) / len(irs))
                        red_val = int(sum(reds) / len(reds))
                    finger = estimator.finger_detected()
                    hr = estimator.get_hr()
                    spo2 = estimator.get_spo2()
                except OSError as exc:
                    print(f"[MAX30102] I2C read error: {exc}", file=sys.stderr)
                    time.sleep(0.2)

            # Print once per second
            if now - last_print >= 1.0:
                timestamp = time.strftime("%H:%M:%S")
                print(f"[{timestamp}] {format_reading(temp_c, hr, spo2, ir_val, red_val, finger)}")
                last_print = now

            time.sleep(0.05)

    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        if max_sensor:
            max_sensor.shutdown()
        print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
