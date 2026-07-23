# SCADA/HMI Mimic Panel — Water Treatment Plant

A web-based HMI mimic panel for a conventional surface water treatment
process: simulated PLC over Modbus TCP, real-time alarm evaluation, operator
controls, and trending — plus the two engineering documents (control
narrative and alarm rationalization) that would precede this in a real
automation project.

## Demo

![Substation HMI screenshot](Screenshots/hmi_screenshot.png)

## Documents (write these before the code, like a real project)

- **`control_narrative.docx`** — process description, normal operating
  sequence, interlocks (INT-01 to INT-06), and control loops (LIC-201,
  AIC-302).
- **`alarm_rationalization.xlsx`** — ISA-18.2-style table of every alarm:
  setpoint, priority, probable cause, and required operator action.

## Architecture

```
plc_simulator.py  --(Modbus TCP, port 5030)-->  bridge_server.py  --(WebSocket)-->  browser (index.html)
     |                                                  |
  process physics +                              alarm evaluation +
  interlock enforcement                          command relay back to PLC
```

- **`plc_simulator.py`** — Simulates the water treatment process (raw water
  intake -> coagulation/flocculation -> sedimentation -> filtration ->
  chlorination -> clearwell -> high-service pump), enforcing the interlocks
  from the control narrative *inside the process model itself* — exactly
  like a real PLC would. Exposes analog values, status bits, and command
  bits over Modbus TCP.
- **`bridge_server.py`** — A Flask + WebSocket server that polls the
  simulated PLC, evaluates every alarm from the rationalization table in
  real time, and streams tag values + alarm state to the browser. Relays
  operator commands (start/stop pump, open/close valve, acknowledge alarm)
  back down to the simulator over Modbus.
- **`index.html`** — The HMI mimic panel itself: an SVG process
  diagram with live-colored equipment (green = running, gray = off/stopped,
  red = fault), an alarm banner with acknowledge buttons, operator start/stop
  controls, and a live trend chart.

## Running it

```bash
pip install -r requirements.txt

# Terminal 1 — simulated PLC
python plc_simulator.py

# Terminal 2 — bridge server + HMI
python bridge_server.py
```

Then open **http://localhost:5050** in your browser.

## Try this to see the interlocks work

1. Start **P-101** (raw water pump) — flow should rise, and water starts
   moving through the process.
2. Start **P-102** (high-service pump) *without* touching the clearwell
   level — it should start fine, since the level starts at ~55% (above the
   20% permissive in INT-01).
3. **Don't** start P-103/P-104 (the dosing pumps) — within a minute you
   should see the Turbidity and Chlorine Residual alarms fire, since water
   is flowing through the process without treatment chemicals. This isn't a
   bug — it's the alarm system correctly catching a real operational
   mistake.
4. Start P-103 and P-104 — the alarms should clear once residual and
   turbidity recover.
5. Try opening **V-202** (backwash valve) while the filter differential
   pressure is elevated — after a short delay, dP resets to baseline (the
   simulated backwash cycle).

## What I'd do differently at production scale

- Replace the custom Modbus simulator with OpenPLC running real ladder logic
- Replace the Flask/SocketIO bridge with a proper OPC-UA server
- Use Ignition, FactoryTalk View, or WinCC for the actual HMI layer instead
  of a custom web page
- Add historian-backed long-term trending (the current trend chart is
  in-memory, browser-session only)
- Add alarm shelving/suppression logic and an alarm summary/history view

## Tech stack

Python · pymodbus (Modbus TCP) · Flask · Flask-SocketIO · vanilla JS · Chart.js · SVG
