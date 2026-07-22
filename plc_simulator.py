"""
plc_simulator.py

Simulates the water treatment plant's PLC over Modbus TCP. Enforces the
interlocks described in control_narrative.docx directly in the process model
(the same way a real PLC would) — the HMI/bridge layer can request pump
starts, but the simulator itself decides whether that's actually allowed.

Modbus map
----------
Holding registers (analog values, read-only from the HMI's perspective):
  0: FIT-101 raw water flow      (m3/h  x10)
  1: LIT-201 clearwell level     (%     x10)
  2: AIT-301 turbidity           (NTU   x100)
  3: AIT-302 chlorine residual   (mg/L  x100)
  4: AIT-303 pH                  (pH    x100)
  5: PIT-401 filter dP           (kPa   x10)

Discrete inputs (status bits, read-only from the HMI's perspective):
  0: P-101 running   1: P-101 fault
  2: P-102 running   3: P-102 fault
  4: P-103 running   5: P-104 running
  6: V-201 open      7: V-202 open

Coils (command bits, written by the HMI/bridge, read by this simulator):
  0: P-101 start command   1: P-102 start command
  2: P-103 start command   3: P-104 start command
  4: V-201 open command    5: V-202 open command

Run this first, then run bridge_server.py.
"""

import asyncio
import logging
import random

from pymodbus.datastore import (
    ModbusSequentialDataBlock,
    ModbusSlaveContext,
    ModbusServerContext,
)
from pymodbus.server import StartAsyncTcpServer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("plc_simulator")

HOST = "127.0.0.1"
PORT = 5030
UPDATE_INTERVAL_SEC = 2.0

# --- Interlock setpoints (must match control_narrative.docx) ----------------
CLEARWELL_LOW = 20.0       # INT-01: P-102 start permissive
CLEARWELL_LOWLOW = 15.0    # INT-02: P-102 trip
CLEARWELL_HIGHHIGH = 95.0  # INT-03: P-101 trip
CLEARWELL_RESTART_HIGH = 90.0  # INT-03: P-101 restart permitted below this
FAULT_CHANCE_PER_TICK = 0.01
FAULT_DURATION_TICKS = 8
BACKWASH_DP_RESET_TICKS = 6


class ProcessState:
    def __init__(self):
        self.t = 0
        self.flow = 0.0
        self.level = 55.0
        self.turbidity = 0.4
        self.chlorine = 1.0
        self.ph = 7.2
        self.dp = 20.0

        self.p101_running = False
        self.p101_fault = False
        self.p101_fault_ticks = 0
        self.p102_running = False
        self.p102_fault = False
        self.p102_fault_ticks = 0
        self.p103_running = False
        self.p104_running = False
        self.v201_open = True
        self.v202_open = False
        self.backwash_ticks_remaining = 0

    def step(self, cmd):
        self.t += 1
        p101_cmd, p102_cmd, p103_cmd, p104_cmd, v201_cmd, v202_cmd = cmd

        # --- Random fault injection (auto-clears after FAULT_DURATION_TICKS) ---
        if not self.p101_fault and self.p101_running and random.random() < FAULT_CHANCE_PER_TICK:
            self.p101_fault = True
            self.p101_fault_ticks = FAULT_DURATION_TICKS
            log.warning("P-101 FAULT injected")
        if self.p101_fault:
            self.p101_fault_ticks -= 1
            if self.p101_fault_ticks <= 0:
                self.p101_fault = False
                log.info("P-101 fault cleared")

        if not self.p102_fault and self.p102_running and random.random() < FAULT_CHANCE_PER_TICK:
            self.p102_fault = True
            self.p102_fault_ticks = FAULT_DURATION_TICKS
            log.warning("P-102 FAULT injected")
        if self.p102_fault:
            self.p102_fault_ticks -= 1
            if self.p102_fault_ticks <= 0:
                self.p102_fault = False
                log.info("P-102 fault cleared")

        # --- INT-03: P-101 high-high level trip (with restart hysteresis) ---
        if self.level >= CLEARWELL_HIGHHIGH:
            p101_allowed = False
        elif self.level < CLEARWELL_RESTART_HIGH:
            p101_allowed = True
        else:
            p101_allowed = self.p101_running  # hold current state inside the hysteresis band

        self.p101_running = bool(p101_cmd) and p101_allowed and not self.p101_fault

        # --- INT-01/INT-02: P-102 start permissive + low-level trip ---
        if self.level < CLEARWELL_LOWLOW:
            p102_allowed = False
        elif self.level >= CLEARWELL_LOW:
            p102_allowed = True
        else:
            p102_allowed = self.p102_running  # already running, in the trip hysteresis band

        self.p102_running = bool(p102_cmd) and p102_allowed and not self.p102_fault

        # --- INT-04/INT-05: chemical dosing permissive (requires P-101 running) ---
        self.p103_running = bool(p103_cmd) and self.p101_running
        self.p104_running = bool(p104_cmd) and self.p101_running

        self.v201_open = bool(v201_cmd)
        self.v202_open = bool(v202_cmd)

        # --- Process physics (simplified) ---
        self.flow = (200 + random.gauss(0, 5)) if self.p101_running else max(0.0, random.gauss(0, 1))

        inflow_rate = 2.2 if self.p101_running else 0.0
        outflow_rate = 1.7 if self.p102_running else 0.0
        self.level += inflow_rate - outflow_rate + random.gauss(0, 0.15)
        self.level = max(0.0, min(100.0, self.level))

        if self.p101_running and self.p103_running:
            target_turbidity = 0.4
        elif self.p101_running and not self.p103_running:
            target_turbidity = 2.5  # dosing failure while water is flowing
        else:
            target_turbidity = self.turbidity
        self.turbidity += (target_turbidity - self.turbidity) * 0.2 + random.gauss(0, 0.05)
        self.turbidity = max(0.0, self.turbidity)

        if self.p104_running:
            target_chlorine = 1.0
        else:
            target_chlorine = 0.0
        self.chlorine += (target_chlorine - self.chlorine) * 0.15 + random.gauss(0, 0.03)
        self.chlorine = max(0.0, self.chlorine)

        self.ph += (7.2 - self.ph) * 0.1 + random.gauss(0, 0.03)

        # Backwash: opening V-202 resets filter dP after a short delay, with a turbidity blip
        if self.v202_open and self.backwash_ticks_remaining == 0:
            self.backwash_ticks_remaining = BACKWASH_DP_RESET_TICKS
        if self.backwash_ticks_remaining > 0:
            self.backwash_ticks_remaining -= 1
            self.turbidity += 0.3  # backwash disturbance
            if self.backwash_ticks_remaining == 0:
                self.dp = 15.0
                log.info("Backwash complete — filter dP reset")
        elif self.p101_running:
            self.dp += 0.35 + random.gauss(0, 0.05)  # gradual fouling during normal run
        self.dp = max(0.0, self.dp)

        return self._snapshot()

    def _snapshot(self):
        analog = [
            int(round(self.flow * 10)),
            int(round(self.level * 10)),
            int(round(self.turbidity * 100)),
            int(round(self.chlorine * 100)),
            int(round(self.ph * 100)),
            int(round(self.dp * 10)),
        ]
        status = [
            self.p101_running, self.p101_fault,
            self.p102_running, self.p102_fault,
            self.p103_running, self.p104_running,
            self.v201_open, self.v202_open,
        ]
        return analog, status


async def run_server(context):
    HOST_ADDR = (HOST, PORT)
    log.info(f"Starting simulated water treatment PLC (Modbus TCP) on {HOST}:{PORT}")
    await StartAsyncTcpServer(context=context, address=HOST_ADDR)


async def update_loop(context):
    slave_id = 0x00
    state = ProcessState()
    while True:
        coil_values = context[slave_id].getValues(1, 0, count=6)  # function code 1 = coils
        analog, status = state.step(coil_values)

        context[slave_id].setValues(3, 0, analog)   # function code 3 = holding registers
        context[slave_id].setValues(2, 0, status)   # function code 2 = discrete inputs

        log.info(
            f"Flow={state.flow:6.1f}  Level={state.level:5.1f}%  Turb={state.turbidity:4.2f}  "
            f"Cl2={state.chlorine:4.2f}  pH={state.ph:4.2f}  dP={state.dp:5.1f}  "
            f"P101={'RUN' if state.p101_running else ('FLT' if state.p101_fault else 'off')}  "
            f"P102={'RUN' if state.p102_running else ('FLT' if state.p102_fault else 'off')}  "
            f"P103={'RUN' if state.p103_running else 'off'}  P104={'RUN' if state.p104_running else 'off'}"
        )
        await asyncio.sleep(UPDATE_INTERVAL_SEC)


async def main():
    store = ModbusSlaveContext(
        di=ModbusSequentialDataBlock(0, [0] * 10),   # discrete inputs (status)
        co=ModbusSequentialDataBlock(0, [0] * 10),   # coils (commands) — default all off
        hr=ModbusSequentialDataBlock(0, [0] * 10),   # holding registers (analog)
    )
    context = ModbusServerContext(slaves=store, single=True)

    # Sensible defaults: V-201 open (normal filtration line-up), everything else off/closed
    context[0x00].setValues(1, 4, [True])  # coil 4 = V-201 open command

    await asyncio.gather(run_server(context), update_loop(context))


if __name__ == "__main__":
    asyncio.run(main())
