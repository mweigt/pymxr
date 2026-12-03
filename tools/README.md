# tools

## `mxr_probe.py` – hardware probe

A standalone script (Python ≥ 3.10, needs only `pyserial`) that tests the documented
command set of an MXR Microbox and logs every byte. Its results are used to make
`pymxr` match the real firmware behaviour, not just the manual (QMSM-1001 Rev L).

> **Warning:** this script enables high voltage (up to 100 kV / 15 W) and runs a full
> tube-conditioning cycle. Only run it with shielding and interlocks in place.

```bash
python -m pip install pyserial
```

```bash
python mxr_probe.py --list-ports
```

```bash
python mxr_probe.py COM3
```

Before you start:

- Power-cycle the Microbox so the probe sees the power-on state (error 31).
- Check that the PC's date is correct. The probe writes it to the unit as the
  conditioning date.
- Expect roughly 45–90 min. The script runs unattended after one `YES` prompt.
  Ctrl-C stops it and switches X-rays off.

It writes `mxr_probe_<timestamp>.jsonl` (please upload this file) and a readable
`.log` file with the same content.

| Section        | What it does                                                                  |
|----------------|-------------------------------------------------------------------------------|
| `identify`     | FW/PN/SN/TN/DC/OT/GXOC/GWD/GDATE, all monitors, latency; sets `SWD:600`       |
| `quirks`       | GDATE variants, upper/lower case, CR/LF, split frames, two commands per write |
| `errors`       | unknown commands, SAV/SPWR/SWD/STCP/GTMP edges (HV off), EP without heater, EP before SDATE |
| `limits`       | exact current limit of SAV/SPWR around 375 µA (HV off, setters only)          |
| `sdate`        | SDATE with and without leading zeros, same date again (never an earlier date); waits for auto-conditioning |
| `watchdog`     | SWD/GWD read and write; trips error 33 with HV off and with HV on; CLERR vs EP:1 recovery |
| `xray`         | 30 kV/3 W cold start, whether UPDT is needed, 20/50/80/100 kV steps, EP off/on, EH:0 while on |
| `conditioning` | heater warm-up, then STCP:1 + ETC:1, run to completion (~16 min) while sampling the extended GSTAT |
| `report`       | CLERR + GRPT (multi-line)                                                     |

Options:

- `--sections a,b` runs only some sections.
- `--no-xray` skips every step that deliberately enables HV.
- `--yes` skips the prompt.
- `-q` reduces console output.

The probe never sends `EBLM` (one-way bootloader). Setpoints above the tube rating
(110 kV, 15.1 W) are written only while HV is off, and are never applied.
