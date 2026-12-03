# Usage

## Connecting

```python
from pymxr import Microbox

mb = Microbox("COM3")              # or "/dev/ttyUSB0", or a pyserial URL
...
mb.close()                         # or use `with Microbox(...) as mb:`
```

The constructor:

1. Reads the status.
2. Sets the communication watchdog to `watchdog` seconds (default 60) if the current value
   differs. The value is stored in non-volatile memory, so it is only written when needed.
3. If the unit reports error 31 after power-on, loads today's date.
4. Starts the keep-alive thread.

Each step can be configured. See [`Microbox`](api.md#pymxr.Microbox).

## Switching X-rays on

```python
status = mb.xray_on(kv=50, watts=10, timeout=900, progress=print)
```

`xray_on` blocks until the measured voltage is within 2 % of the setpoint and the power is
within 10 %. The `progress` callback receives a phase and a `Status`. The phases are
`date`, `conditioning`, `heater`, `preheat`, `ramping` and `ready`.

If anything goes wrong, `xray_on` switches X-rays and the heater off and then raises. This
covers a fault, an open interlock, a timeout and Ctrl-C.

`mb.set(kv, watts)`, `set_voltage()` and `set_power()` change the setpoints. While HV is
on, they also send `UPDT`, which applies the new values.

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
  starts a conditioning run on its own. `xray_on` waits for it to finish.
- **Running one yourself:** `mb.run_conditioning(profile)` runs the profile and blocks
  until it is done. Profile 1 takes about 16 min, profile 2 about 47 min, and profile 3
  about 75 min.
- **Waiting for a run in progress:** `mb.wait_conditioning()` blocks until it finishes.

The heater must stay on during conditioning, because `EH:0` aborts the run.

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
