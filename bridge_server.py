"""
bridge_server.py

Bridges the simulated PLC (plc_simulator.py, Modbus TCP) to a web browser:
  - Polls all tags every POLL_INTERVAL_SEC and pushes them to connected
    clients over WebSocket (Flask-SocketIO).
  - Evaluates alarm conditions against the setpoints in
    alarm_rationalization.xlsx and maintains active/acknowledged state.
  - Relays operator commands (start/stop pump, open/close valve, acknowledge
    alarm) from the browser back down to the simulator over Modbus.

Run plc_simulator.py first, then this. Open http://localhost:5050 in a browser.
"""

import os
import time
import logging
import threading
from datetime import datetime, timezone

from flask import Flask, send_from_directory
from flask_socketio import SocketIO
from pymodbus.client import ModbusTcpClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("bridge_server")

PLC_HOST = "127.0.0.1"
PLC_PORT = 5030
POLL_INTERVAL_SEC = 1.5
WEB_PORT = 5050

# index.html lives in this same folder — no "static/" subfolder needed
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

TAG_NAMES = ["flow", "level", "turbidity", "chlorine", "ph", "dp"]
TAG_SCALES = {"flow": 10, "level": 10, "turbidity": 100, "chlorine": 100, "ph": 100, "dp": 10}
STATUS_NAMES = [
    "p101_running", "p101_fault", "p102_running", "p102_fault",
    "p103_running", "p104_running", "v201_open", "v202_open",
]

# Alarm definitions: (id, description, priority, tag, condition_fn)
# condition_fn receives the current tags dict and returns True if the alarm should be active.
ALARM_DEFS = [
    ("FIT101_LO", "Raw water flow low", "Medium",
     lambda t: t["p101_running"] and t["flow"] < 50),
    ("LIT201_LO", "Clearwell level low", "High",
     lambda t: t["level"] < 20),
    ("LIT201_LOLO", "Clearwell level low-low", "High",
     lambda t: t["level"] < 15),
    ("LIT201_HI", "Clearwell level high", "Medium",
     lambda t: t["level"] > 90),
    ("LIT201_HIHI", "Clearwell level high-high", "High",
     lambda t: t["level"] > 95),
    ("AIT301_HI", "Turbidity high", "High",
     lambda t: t["p101_running"] and t["turbidity"] > 1.0),
    ("AIT302_LO", "Chlorine residual low", "High",
     lambda t: t["p101_running"] and t["chlorine"] < 0.5),
    ("AIT302_HI", "Chlorine residual high", "Medium",
     lambda t: t["chlorine"] > 2.0),
    ("AIT303_LO", "pH low", "Medium",
     lambda t: t["p101_running"] and t["ph"] < 6.5),
    ("AIT303_HI", "pH high", "Medium",
     lambda t: t["p101_running"] and t["ph"] > 8.5),
    ("PIT401_HI", "Filter differential pressure high", "Medium",
     lambda t: t["dp"] > 70),
    ("PIT401_HIHI", "Filter differential pressure high-high", "High",
     lambda t: t["dp"] > 90),
    ("P101_FAULT", "Raw water pump fault", "High",
     lambda t: t["p101_fault"]),
    ("P102_FAULT", "High-service pump fault", "High",
     lambda t: t["p102_fault"]),
    ("P102_BLOCKED", "High-service pump blocked start", "Low",
     lambda t: t["p102_cmd"] and not t["p102_running"] and not t["p102_fault"] and t["level"] < 20),
]

alarm_state = {}  # id -> {description, priority, active, acknowledged, since}
alarm_lock = threading.Lock()
latest_tags = {}
tags_lock = threading.Lock()

modbus_client = ModbusTcpClient(PLC_HOST, port=PLC_PORT)


def connect_plc():
    log.info(f"Connecting to simulated PLC at {PLC_HOST}:{PLC_PORT} ...")
    for attempt in range(10):
        if modbus_client.connect():
            log.info("Connected to PLC.")
            return True
        log.warning(f"PLC not reachable yet, retrying... ({attempt + 1}/10)")
        time.sleep(2)
    return False


def read_tags():
    hr = modbus_client.read_holding_registers(address=0, count=6, slave=0)
    di = modbus_client.read_discrete_inputs(address=0, count=8, slave=0)
    co = modbus_client.read_coils(address=0, count=6, slave=0)
    if hr.isError() or di.isError() or co.isError():
        raise IOError("Modbus read error")

    tags = {}
    for name, raw in zip(TAG_NAMES, hr.registers):
        tags[name] = raw / TAG_SCALES[name]
    for name, bit in zip(STATUS_NAMES, di.bits[:8]):
        tags[name] = bool(bit)

    tags["p101_cmd"] = bool(co.bits[0])
    tags["p102_cmd"] = bool(co.bits[1])
    tags["p103_cmd"] = bool(co.bits[2])
    tags["p104_cmd"] = bool(co.bits[3])
    tags["v201_cmd"] = bool(co.bits[4])
    tags["v202_cmd"] = bool(co.bits[5])
    return tags


def evaluate_alarms(tags):
    now = datetime.now(timezone.utc).isoformat()
    with alarm_lock:
        for alarm_id, description, priority, condition in ALARM_DEFS:
            is_active = condition(tags)
            existing = alarm_state.get(alarm_id)
            if is_active:
                if existing is None or not existing["active"]:
                    alarm_state[alarm_id] = {
                        "id": alarm_id, "description": description, "priority": priority,
                        "active": True, "acknowledged": False, "since": now,
                    }
                    log.warning(f"ALARM ACTIVE: {alarm_id} - {description} ({priority})")
            else:
                if existing is not None and existing["active"]:
                    existing["active"] = False
                    log.info(f"Alarm cleared: {alarm_id}")
        return list(alarm_state.values())


def poll_loop():
    if not connect_plc():
        log.error("Could not connect to PLC after retries. Is plc_simulator.py running?")
        return

    while True:
        try:
            tags = read_tags()
            alarms = evaluate_alarms(tags)
            with tags_lock:
                latest_tags.clear()
                latest_tags.update(tags)
            socketio.emit("tag_update", {"tags": tags, "alarms": alarms})
        except Exception as e:
            log.error(f"Poll error: {e}")
        time.sleep(POLL_INTERVAL_SEC)


@app.route("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/vendor_js/<path:filename>")
def vendor_js(filename):
    return send_from_directory(os.path.join(BASE_DIR, "vendor_js"), filename)


@socketio.on("connect")
def on_connect():
    with tags_lock:
        tags_copy = dict(latest_tags)
    with alarm_lock:
        alarms_copy = list(alarm_state.values())
    socketio.emit("tag_update", {"tags": tags_copy, "alarms": alarms_copy})


@socketio.on("command")
def on_command(data):
    """data: {tag: 'P101'|'P102'|'P103'|'P104'|'V201'|'V202', state: bool}"""
    coil_map = {"P101": 0, "P102": 1, "P103": 2, "P104": 3, "V201": 4, "V202": 5}
    tag = data.get("tag")
    state = bool(data.get("state"))
    if tag not in coil_map:
        log.warning(f"Unknown command tag: {tag}")
        return
    try:
        modbus_client.write_coil(coil_map[tag], state, slave=0)
        log.info(f"Command sent: {tag} = {state}")
    except Exception as e:
        log.error(f"Failed to send command {tag}={state}: {e}")


@socketio.on("ack_alarm")
def on_ack_alarm(data):
    alarm_id = data.get("id")
    with alarm_lock:
        if alarm_id in alarm_state:
            alarm_state[alarm_id]["acknowledged"] = True
            log.info(f"Alarm acknowledged: {alarm_id}")


if __name__ == "__main__":
    poll_thread = threading.Thread(target=poll_loop, daemon=True)
    poll_thread.start()
    log.info(f"Starting web server on http://localhost:{WEB_PORT}")
    socketio.run(app, host="0.0.0.0", port=WEB_PORT, allow_unsafe_werkzeug=True)
