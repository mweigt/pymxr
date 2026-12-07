# Usage

## Connecting

```python
from pymxr import Microbox

mb = Microbox("COM3")  # or "/dev/ttyUSB0", or a pyserial URL
...
mb.close()  # or use `with Microbox(...) as mb:`
```

The constructor:

1. Reads the status.
2. Sets the communication watchdog to `watchdog` seconds (default 60) if the current value
   differs. The value is stored in non-volatile memory, so it is only written when needed.
3. If the unit reports error 31 after power-on, loads today's date, but only if that does
   not start a conditioning run. If the stored date is more than 7 days old, the date is
   left for `xray_on()` or `run_conditioning()`, which warm up the heater first. Opening
   the device never switches HV on.
4. Starts the keep-alive thread.

Each step can be configured. See [`Microbox`](api.md#pymxr.Microbox).

## Switching X-rays on

```python
status = mb.xray_on(kv=50, watts=10, timeout=900, progress=print)
```

`xray_on` blocks until the source is **stable at the setpoint** (see
[Stability](#stability) below). The `progress` callback receives a phase and a `Status`.
The phases are `heater`, `date`, `conditioning`, `preheat`, `ramping`, `settling` and
`ready`.

Typical timings on a real unit (firmware 7.6.1), from a cold heater:

| Stage | Time |
|---|---|
| Heater stabilisation (error 11; `EP:1` is ignored meanwhile) | 13–18 s |
| Ramp to the setpoint, up to 80 kV (~25 kV/s) | 2–3 s |
| Ramp above 80 kV (~2.5 kV/s) | up to 8 s more |
| Stability check (default: 3 readings, then 3 s) | about 5 s |
| Discharge after `EP:0` / `EH:0` | about 6 s to fall below 10 kV |

If anything goes wrong, `xray_on` switches X-rays and the heater off and then raises. This
covers a fault, an open interlock, a timeout and Ctrl-C.

## Changing the setpoint

```python
status = mb.set(80, 12)  # blocks until stable at 80 kV / 12 W, returns that Status
mb.set_voltage(60)  # keeps 12 W
mb.set_power(9)  # keeps 60 kV
mb.set(40, 5, wait=False)  # applies and returns at once
```

- **While HV is on:** the setters send `UPDT`, which applies the new values; without it
  the unit keeps the old ones. By default they then **block until the source is stable**
  at the new setpoint and return that `Status`. With the default stability settings that
  takes about 7–10 s, or up to about 15 s above 80 kV (measured in the simulator with
  the real unit's timings).
- **While HV is off:** they only store the values for the next `xray_on` and return
  `None`.
- **`set_voltage` / `set_power`** need the other value to be known. Call `set(kv, watts)`
  or `xray_on` once first; the unit cannot report its stored setpoints.
- **`mb.wait_stable()`** waits for the current setpoint without changing it.
- **Timeouts and failures:**
  - On a timeout (default 60 s), the setters raise `XrayTimeoutError` and **leave HV
    on**.
  - A fault or HV switching off raises as in `xray_on`.

The firmware checks the 375 µA current limit on *each* setter against the other stored
value, so going from 100 kV / 15 W to 30 kV / 3 W must send the power first. `set()`
handles that ordering for you.

## Stability

`xray_on`, the setters and `wait_stable` consider the source stable once:

1. `readings` consecutive status readings (default **3**) are all near the setpoint:
   - voltage within `voltage_tolerance` (default **0.5 %**),
   - power within `power_tolerance` (default **1 %**, at least 0.02 W),
2. those readings agree with each other:
   - voltage spread within `max_voltage_spread_v` (default **10 V**),
   - current spread within `max_current_spread_ua` (default **0.2 µA**),
3. and every reading during the following `settle_s` seconds (default **3 s**) still
   passes 1 and 2.

Any reading that fails starts the count again. Readings are taken every `poll` seconds
(default 0.5 s; one reading itself takes about 0.25 s).

```python
from pymxr import Microbox, Stability

strict = Stability(readings=5, settle_s=10, max_voltage_spread_v=4)
mb = Microbox("COM3", stability=strict)  # default for every call
mb.set(80, 12, stability=Stability(settle_s=30))  # or per call
```

### Why the defaults

The defaults come from the tested unit (firmware 7.6.1).

- **Readback jitter:** at a steady setpoint the voltage moves by about **±1 ADC step**
  (about 4 V: e.g. 99 963 / 99 967 / 99 971 V) and the current by **±1 count**
  (0.1 µA). A 10 V / 0.2 µA band allows exactly that jitter and nothing more.
- **Readback offset:** the voltage reads 0.05–0.3 % low (19.94 kV at 20 kV), hence the
  0.5 % tolerance. Power is within 0.5 %.
- **Exact equality:** `max_voltage_spread_v=0, max_current_spread_ua=0` requires
  identical readings. That works, but only about 1 in 10 windows of three readings were
  identical on the tested unit, so it mostly waits for the noise to line up.

`mb.xray_off()` sends `EP:0` and then `EH:0`.

## Monitoring

| Method | Unit |
|---|---|
| `status()` | `Status` (interlocks, enable bits, kV, µA, codes) |
| `anode_voltage()` | kV |
| `tube_current()` | µA |
| `heater_voltage()` / `heater_current()` | V / mA |
| `grid_voltage(n)` / `grid_current(n)` | V / µA |
| `temperature(1)` (supply), `temperature(2)` (oil) | °C |
| `snapshot()` | all of the above (takes about 3 s) |

With the keep-alive thread running, `mb.last_snapshot` always holds a recent `Snapshot`.
To be notified of each new one, pass `on_snapshot=callback`.

## Tube conditioning

- **Automatic start:** if the tube has been idle for more than 7 days, loading the date
  starts a conditioning run on its own. `xray_on` warms up the heater, then loads the date
  and waits for the run to finish.
- **Running one yourself:** `mb.run_conditioning(profile)` runs the profile and blocks
  until it is done. Profile 1 takes about 16 min, profile 2 about 47 min, and profile 3
  about 75 min.
- **Waiting for a run in progress:** `mb.wait_conditioning()` blocks until it finishes.

While a run is active, `status().conditioning` holds:

- the profile,
- the current step's setpoints (`voltage_kv`, `power_w`, and `step` 1–5),
- the time elapsed **within the step**.

When the run completes, the unit switches HV **and** the heater off. A following
`xray_on` warms the heater up again (about 15 s).

The heater must stay on during conditioning, because `EH:0` aborts the run.

pymxr switches the heater on and waits for it to stabilise *before* anything starts a
run. On the tested unit, a run started with a cold heater (`ETC:1` with the heater off)
ended after 7 s in a G3 fault (27). The tube delivered 88 µA of the 250 µA that step 1
asks for. The same run started after warm-up completed without a fault.
`clear_errors()` clears the fault, and the date stays loaded. `mb.warm_up()` does the
warm-up on its own.

## Errors

| Situation | Behaviour |
|---|---|
| Device rejects a command (1–7, 30) | raises a `CommandRejected` subclass |
| Status codes (8, 9, 11, 28, 29, 31–33) | no exception; see `Status` properties |
| Hardware fault (12–27) | `HardwareFaultError` from `xray_on` / waits; clear with `clear_errors()` |
| Value outside the client limits | `SetpointError`, nothing is sent |
| No or garbled reply | `NoReplyError` / `ProtocolError` |

## Logging

pymxr logs to the `pymxr` logger:

- `DEBUG` shows every TX and RX.
- `INFO` shows progress.

```python
import logging

logging.basicConfig(level=logging.INFO)
```
