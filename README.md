# pymxr

Python driver for the **MXR Microbox** integrated X-ray source (PS593), controlled over RS-232.

> [!WARNING]
> This software switches on a source of ionising radiation. It does **not** replace
> shielding, interlocks, dosimetry or the radiation-protection rules that apply to your
> installation. Read [Safety](#safety) before using it.

## Features

- One method per protocol command, using human units: kV, W, µA, mA, V, °C, s.
- Parsers built from the replies of a real unit (firmware 7.6.1), not only from the
  manual. See [`docs/probe-findings.md`](docs/probe-findings.md).
- A blocking `xray_on(kv, watts)` that waits through each stage before returning:
  1. heater warm-up (about 15 s),
  2. loading the date,
  3. tube conditioning, if needed,
  4. preheat,
  5. ramp-up to the setpoint (about 3 s, up to about 11 s above 80 kV),
  6. a stability check: 3 consistent readings at the setpoint, then 3 s more
     (configurable with `Stability`).
- Setpoint changes (`set`, `set_voltage`, `set_power`) also block until the source is
  stable again, by default.
- A keep-alive thread that reads every monitor periodically. It also keeps the device's
  communication watchdog fed.
- X-rays are switched off on close, at the end of a `with` block, on exceptions, on
  garbage collection and at interpreter exit.
- A simulator (`pymxr.sim`) that reproduces the firmware's quirks, so you can develop and
  test without hardware.
- Typed (`py.typed`). The only dependency is `pyserial`.

## Installation

```bash
pip install pymxr
```

Not on PyPI yet. Until then, install from GitHub:

```bash
pip install git+https://github.com/mweigt/pymxr
```

Requires Python ≥ 3.12.

## Usage

```python
import logging
from pymxr import Microbox

logging.basicConfig(level=logging.INFO)

with Microbox("COM3") as mb:  # sets watchdog to 60 s, loads the date if safe
    print(mb.firmware_version(), mb.status())
    mb.xray_on(kv=40, watts=5)  # blocks until 40 kV / 5 W are reached
    mb.set(60, 10)  # applied (UPDT is sent for you); blocks until stable
    print(mb.last_snapshot)  # latest keep-alive reading of all monitors
# leaving the block sends EP:0 and EH:0
```

Progress reporting and timeouts:

```python
def progress(phase, status):
    print(phase, status.anode_voltage_kv, "kV", status.tube_current_ua, "µA")


mb.xray_on(80, 12, timeout=900, progress=progress)
mb.run_conditioning(profile=1, progress=progress)  # ~16 min
```

Without hardware:

```python
from pymxr import Microbox
from pymxr.sim import SimConfig, SimSerial

with Microbox(SimSerial(SimConfig(heater_stabilize_s=1))) as mb:
    mb.xray_on(30, 3, poll=0.1)
```

## Errors

- **Commands the device rejects** (codes 1–7 and 30) raise a `CommandRejected` subclass,
  for example `VoltageLimitError` or `InvalidCommandError`.
- **Status codes** do not raise. These are codes 8, 9, 11, 28, 29, 31, 32 and 33, and the
  firmware adds them to every reply. Read them from `Status` instead, e.g.
  `status.date_required`, `status.heater_stabilizing` or `status.watchdog_tripped`.
- **Hardware faults** (codes 12–27) raise `HardwareFaultError` from `xray_on` and the
  wait helpers.
- **Values outside the limits** raise `SetpointError` before anything is sent. The limits
  are 20–100 kV (configurable with `min_kv`/`max_kv`), 0–15 W, and at most 375 µA (W/kV).
  This check matters because the firmware silently accepts some garbage values.

## Safety

- **Shut-off behaviour**
  - X-rays and the heater are switched off (`EP:0`, `EH:0`) on `close()`, at the end of a
    `with` block, when an exception leaves the block, on garbage collection and at
    interpreter exit.
  - They are *not* switched off if the process is killed hard or the computer loses
    power. For those cases, rely on the device watchdog and your interlocks.
- **Keep-alive and watchdog trade-off.** The keep-alive thread is on by default and talks
  to the device every 5 s. As a result, a hung main program does **not** trip the
  watchdog. If you want the watchdog to guard your own control loop, use
  `Microbox(port, keepalive=False)` and send a command (e.g. `status()`) at least once per
  watchdog period (60 s by default).
- **Never send an earlier date.**
  - On firmware 7.6.1, an earlier date is not rejected. It immediately starts a
    high-voltage tube conditioning run (profile 3, about 75 min).
  - `load_date()` therefore refuses dates earlier than the stored one. Keep the computer
    clock correct.
  - Switching the heater off (`EH:0`) during conditioning aborts the run.
- **Conditioning starts only with a warm heater.** On the tested unit, a run started with
  a cold heater ended in a G3 fault (27); after warm-up, the same run completed. pymxr warms up the heater before anything can
  start a run, and the constructor never loads a date that would start one.
- **HV decays over a few seconds.** After `EP:0` or `EH:0`, the anode voltage takes about
  6 s to fall below 10 kV.
- **No bootloader command.** `EBLM` (one-way bootloader mode) cannot be sent, not even
  through `query()`.
- **One command at a time.** The device processes only one command at a time, and each
  reply takes about 240 ms. pymxr serialises all access, including from the keep-alive
  thread, behind a lock.

## Development

```bash
uv sync
```

```bash
uv run pytest
```

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

`tools/mxr_probe.py` is a standalone script (Python ≥ 3.10, needs only pyserial) that
records how a real unit behaves. See [`tools/README.md`](tools/README.md).

Documentation is built with mkdocs:

```bash
uv run --group docs mkdocs serve
```

## License

MIT
