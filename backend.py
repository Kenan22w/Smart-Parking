#!/usr/bin/env python3
"""
================================================================
SPAS Backend Server — Smart Parking Assistant System
Baku, Azerbaijan · Nizami Street Pilot
================================================================

QUICK START
-----------
1. Install dependencies:
       pip install -r requirements.txt
   Or using the local virtualenv:
       venv/bin/pip install -r requirements.txt

2. Connect your Arduino via USB.
   The server auto-detects the port (COM3, /dev/ttyACM0, etc.)
   No manual port configuration needed.

3. Run the server:
       python backend.py
   Or using the virtualenv:
       venv/bin/python backend.py

4. Open in browser:
       Dashboard  →  http://localhost:5000/spas
       Sensor API →  http://localhost:5000/api/sensor
       History    →  http://localhost:5000/api/history
       Stats      →  http://localhost:5000/api/stats

ARDUINO SERIAL FORMAT
---------------------
The server expects one line per second from the Arduino:

   "DISTANCE:48,LED:OFF"   (spot is free)
   "DISTANCE:12,LED:ON"    (spot is occupied)

Both UPPERCASE and lowercase are accepted.
Plain float lines ("48.0") are also accepted as fallback.

FALLBACK / DEMO MODE
--------------------
If no Arduino is detected (or connection is lost), the server
automatically switches to simulation mode. The API returns
realistic synthetic data so the SPAS dashboard keeps working
for demo purposes. Mode is indicated in every response via
the "status" field: "active" (real) or "simulated".

OCCUPIED LOGIC
--------------
distance < 40 cm  →  occupied = true  (red card on dashboard)
distance ≥ 40 cm  →  occupied = false (green card)

ENDPOINTS
---------
GET /api/sensor   — latest reading
GET /api/history  — last 20 readings as array
GET /api/stats    — occupancy counts, CO₂, uptime
GET /spas         — serve spas.html dashboard (if present)
================================================================
"""

from flask import Flask, jsonify, send_from_directory
from flask_cors import CORS

import serial
import serial.tools.list_ports
import threading
import time
import re
import math
import random
from collections import deque
from datetime import datetime, date
import os

# ── APP SETUP ──────────────────────────────────────────────────────
app = Flask(__name__)
CORS(app)   # allow all origins so any HTML file can fetch from here

# ── CONFIGURATION ──────────────────────────────────────────────────
BAUD_RATE     = 9600
THRESHOLD_CM  = 40      # below this distance (cm) → spot is occupied
HISTORY_SIZE  = 20      # readings kept in memory
SERIAL_TIMEOUT = 2      # seconds per readline attempt
OFFLINE_AFTER  = 6      # seconds without real data → switch to simulation
CO2_PER_MIN    = 0.023  # kg CO₂ saved per minute the spot is occupied

# ── SHARED STATE ───────────────────────────────────────────────────
# Protected by _lock; read/written from serial thread + API threads.
_lock = threading.Lock()

_state: dict = {
    "distance":  None,
    "led":       "off",
    "occupied":  False,
    "timestamp": None,
    "status":    "connecting",   # "active" | "simulated" | "connecting" | "error"
    "mode":      "connecting",
}

_history: deque = deque(maxlen=HISTORY_SIZE)

# ── STATISTICS ─────────────────────────────────────────────────────
_start_time             = time.time()
_last_real_data_time    = 0.0     # epoch of last real serial reading
_today_date             = date.today()
_total_occupancies_today = 0
_co2_saved_kg           = 0.0
_last_occ_start         = None    # epoch when current occupancy began
_prev_occupied          = False

# ── SERIAL AUTO-DETECT ─────────────────────────────────────────────
def find_arduino_port() -> str | None:
    """
    Scan all serial ports and return the first that looks like an Arduino.
    Priority: Arduino VID (2341) → CH340 (1A86) → FTDI (0403) →
              ttyACM* / ttyUSB* → first available port.
    """
    ports = serial.tools.list_ports.comports()
    for p in ports:
        hwid = (p.hwid or "").upper()
        desc = (p.description or "").upper()
        dev  = p.device or ""
        if any(v in hwid for v in ["VID:PID=2341", "VID:PID=1A86", "VID:PID=0403"]):
            return dev
        if any(k in desc for k in ["ARDUINO", "CH340", "FTDI", "USB SERIAL", "USB-SERIAL"]):
            return dev
        if "TTYACM" in dev.upper() or "TTYUSB" in dev.upper():
            return dev
    return None


# ── LINE PARSER ────────────────────────────────────────────────────
_RE_DIST = re.compile(r'DISTANCE\s*:\s*(\d+(?:\.\d+)?)', re.IGNORECASE)
_RE_LED  = re.compile(r'LED\s*:\s*(ON|OFF)',             re.IGNORECASE)
_RE_MESAFE = re.compile(r'MESAFE\s*:\s*(\d+(?:\.\d+)?)\s*SM', re.IGNORECASE)

def parse_arduino_line(raw: str) -> tuple[float | None, str | None]:
    """
    Parse one serial line.

    Supported formats:
      "MESAFE: 25 sm"       — new Turkish format from Arduino
      "DISTANCE:48,LED:OFF"  — primary format
      "DISTANCE:12,LED:ON"
      "48.0"                 — plain float fallback
      "Echo cevabi: Mesafe=160cm" — legacy format from old sketch

    Returns (distance_cm, led_str) or (None, None) if unparseable.
    """
    # New Turkish format: "MESAFE: 25 sm"
    m_mesafe = _RE_MESAFE.search(raw)
    if m_mesafe:
        dist = float(m_mesafe.group(1))
        # LED state based on distance threshold (30cm from Arduino)
        led = "on" if dist <= 30 else "off"
        return dist, led

    # Primary: DISTANCE:XX,LED:XX
    m_dist = _RE_DIST.search(raw)
    if m_dist:
        dist = float(m_dist.group(1))
        m_led = _RE_LED.search(raw)
        led   = m_led.group(1).lower() if m_led else ("on" if dist < THRESHOLD_CM else "off")
        return dist, led

    # Legacy format: "Mesafe=160cm"
    m_leg = re.search(r'Mesafe\s*=\s*(\d+(?:\.\d+)?)\s*cm', raw, re.IGNORECASE)
    if m_leg:
        dist = float(m_leg.group(1))
        return dist, ("on" if dist < THRESHOLD_CM else "off")

    # Plain float fallback: "48.0"
    try:
        return float(raw.strip()), None
    except ValueError:
        return None, None


# ── RECORD A READING ───────────────────────────────────────────────
def _record(dist: float, led: str | None, mode: str) -> None:
    """Thread-safe: update shared state, append to history, update stats."""
    global _today_date, _total_occupancies_today, _co2_saved_kg
    global _last_occ_start, _prev_occupied, _last_real_data_time

    now = datetime.now()
    ts  = now.strftime("%H:%M:%S")
    occ = dist < THRESHOLD_CM
    led = led or ("on" if occ else "off")

    with _lock:
        # reset daily stats at midnight
        today = date.today()
        if today != _today_date:
            _today_date = today
            _total_occupancies_today = 0
            _co2_saved_kg = 0.0
            _last_occ_start = None

        # count new occupancy events (rising edge)
        if occ and not _prev_occupied:
            _total_occupancies_today += 1
            _last_occ_start = time.time()

        # accumulate CO₂ for completed occupancy intervals
        if not occ and _prev_occupied and _last_occ_start is not None:
            elapsed_min = (time.time() - _last_occ_start) / 60.0
            _co2_saved_kg += elapsed_min * CO2_PER_MIN
            _last_occ_start = None

        _prev_occupied = occ

        reading = {
            "distance":  round(dist, 1),
            "led":       led,
            "occupied":  occ,
            "timestamp": ts,
            "status":    "active" if mode == "real" else "simulated",
        }

        _state.update(reading)
        _state["mode"] = mode
        _history.appendleft(reading)

        if mode == "real":
            _last_real_data_time = time.time()


# ── SERIAL READER THREAD ───────────────────────────────────────────
def serial_reader():
    """
    Continuously tries to find and read from the Arduino.
    On disconnect, waits 3 s and retries.
    """
    while True:
        port = find_arduino_port()
        if not port:
            with _lock:
                _state["status"] = "no_device"
                _state["mode"]   = "no_device"
            print("[SPAS] No Arduino found — retrying in 4 s …")
            time.sleep(4)
            continue

        try:
            ser = serial.Serial(port, BAUD_RATE, timeout=SERIAL_TIMEOUT)
            print(f"[SPAS] Arduino connected on {port}")
            with _lock:
                _state["status"] = "active"

            while True:
                raw = ser.readline().decode("utf-8", errors="ignore").strip()
                if not raw:
                    continue
                dist, led = parse_arduino_line(raw)
                if dist is not None:
                    _record(dist, led, mode="real")

        except serial.SerialException as exc:
            print(f"[SPAS] Serial error: {exc}")
            with _lock:
                _state["status"] = "error"
            time.sleep(3)

        except Exception as exc:
            print(f"[SPAS] Unexpected serial error: {exc}")
            time.sleep(3)


# ── SIMULATION THREAD ──────────────────────────────────────────────
def simulator():
    """
    Generates realistic fake sensor data ONLY when no real Arduino
    data has arrived in the last OFFLINE_AFTER seconds.

    Simulation pattern:
      - Base distance oscillates 50-140 cm (slow sine wave)
      - Periodic "car present" events: 8-14 s of distance < 40 cm
      - Gaussian noise ±4 cm on every reading
    """
    tick       = 0
    in_car     = False
    car_ticks  = 0
    car_target = 0

    while True:
        time.sleep(1)

        # only run when real data is absent
        if time.time() - _last_real_data_time < OFFLINE_AFTER:
            continue

        tick += 1

        if in_car:
            dist = random.gauss(22, 5)          # car ~22 cm, noisy
            dist = max(5.0, min(38.0, dist))
            car_ticks -= 1
            if car_ticks <= 0:
                in_car = False
        else:
            # slow sine: 50-140 cm
            base = 95 + 45 * math.sin(tick / 40.0)
            dist = base + random.gauss(0, 4)
            dist = max(45.0, min(180.0, dist))

            # ~every 50 ticks, a car arrives for 8-14 s
            if random.random() < 0.02:
                in_car     = True
                car_ticks  = random.randint(8, 14)

        _record(round(dist, 1), None, mode="simulated")


# ── API: /api/sensor ───────────────────────────────────────────────
@app.route("/api/sensor")
def api_sensor():
    """Latest reading from the HC-SR04 sensor (or simulation)."""
    with _lock:
        return jsonify({
            "distance":  _state.get("distance") or 0,
            "led":       _state.get("led", "off"),
            "occupied":  _state.get("occupied", False),
            "timestamp": _state.get("timestamp") or datetime.now().strftime("%H:%M:%S"),
            "status":    _state.get("status", "unknown"),
        })


# ── API: /api/history ──────────────────────────────────────────────
@app.route("/api/history")
def api_history():
    """Last 20 readings, newest first."""
    with _lock:
        return jsonify(list(_history))


# ── API: /api/stats ────────────────────────────────────────────────
@app.route("/api/stats")
def api_stats():
    """Aggregated statistics for the dashboard."""
    with _lock:
        uptime_min  = round((time.time() - _start_time) / 60, 1)
        dists       = [r["distance"] for r in _history if r["distance"] is not None]
        avg_dist    = round(sum(dists) / len(dists), 1) if dists else 0.0

        # add in-progress occupancy CO₂ if currently occupied
        running_co2 = _co2_saved_kg
        if _prev_occupied and _last_occ_start:
            running_co2 += ((time.time() - _last_occ_start) / 60.0) * CO2_PER_MIN

        return jsonify({
            "total_occupancies_today": _total_occupancies_today,
            "co2_saved_kg":            round(running_co2, 3),
            "avg_distance":            avg_dist,
            "uptime_minutes":          uptime_min,
            "mode":                    _state.get("mode", "simulated"),
            "sensor_status":           _state.get("status", "unknown"),
            "history_count":           len(_history),
        })


# ── SERVE SPAS DASHBOARD ───────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))

@app.route("/spas")
@app.route("/")
def serve_spas():
    spas_path = os.path.join(_HERE, "spas.html")
    if os.path.exists(spas_path):
        return send_from_directory(_HERE, "spas.html")
    return jsonify({
        "message": "SPAS backend is running. Place spas.html in the same folder to see the dashboard.",
        "endpoints": ["/api/sensor", "/api/history", "/api/stats"],
    })

@app.route("/mobile")
def serve_mobile():
    mobile_path = os.path.join(_HERE, "spas_mobile (1).html")
    if os.path.exists(mobile_path):
        return send_from_directory(_HERE, "spas_mobile (1).html")
    return jsonify({
        "message": "Mobile frontend not found. Make sure spas_mobile (1).html exists.",
        "endpoints": ["/api/sensor", "/api/history", "/api/stats"],
    })


# ── MAIN ───────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("=" * 60)
    print("  SPAS Backend — Smart Parking Assistant System")
    print("  Nizami Street Pilot · Baku, Azerbaijan")
    print("=" * 60)
    print(f"  Dashboard  →  http://localhost:5000/spas")
    print(f"  Mobile     →  http://localhost:5000/mobile")
    print(f"  Sensor     →  http://localhost:5000/api/sensor")
    print(f"  History    →  http://localhost:5000/api/history")
    print(f"  Stats      →  http://localhost:5000/api/stats")
    print("=" * 60)

    threading.Thread(target=serial_reader, daemon=True).start()
    threading.Thread(target=simulator,     daemon=True).start()

    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
