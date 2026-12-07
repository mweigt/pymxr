# Firmware behaviour vs. manual (probe run 1)

Unit: PS593, firmware **7.6.1**, probe v1.0.0, 2026-12-03. The Microbox was power-cycled
right before the run. Where this file and manual QMSM-1001 Rev L disagree, this file is
correct.

## Transport

- Each reply takes about **230–250 ms**. Reading all 13 monitors therefore takes about 3.1 s.
- Every reply is a single `<...>\r\n` line. The only exception is GRPT, which sends about
  180 lines over about 2.2 s and ends with `<Err Rep Comp>\r\n`.
- The error tag is always uppercase `[ERR:...]`, GSTAT included. The manual's `[Err:` does
  not occur. Multiple codes are sorted and comma-separated, e.g. `[ERR:11,31,33]`.
- Active status codes are appended to **every** reply, for example 31, 11, 29 and 33 on
  `GPN`.
- Commands are **case sensitive**: `<gstat>` returns error 1.
- Framing:
  - These are all accepted: a trailing `\r`, `\n` or `\r\n`; a leading space; garbage
    before `<`; and `<<`.
  - `< GSTAT >` returns error 1.
  - `GSTAT` without brackets gets no reply.
  - A frame split across two writes works.
  - A second `<` restarts the frame.
- If two commands are sent in one write (`<GPN><GFV>`), **only the last one is answered**.
  At most one command may be in flight.
- Command matching is lax: `CLERRX` is accepted as CLERR, and `GSTAT:1` / `GPN:1` ignore
  the argument.

## Replies that differ from the manual

| Command | Manual | Actual |
|---|---|---|
| GPN | `PN:PS593` | `PN:593` |
| GWD | `WD:N` | `WDT:N` |
| GXOC | `TC:4 ` (with a space) | `TC:38` |
| GHCM | `HC:x,` (with a stray comma) | `HC:0` |
| GFV | `XX.XX.XX` | `7.6.1` |
| GDATE | `TC Date:DD:MM:YYYY` | `TC Date:3:12:2026` (no leading zeros) |
| GTMP:0 / GTMP:3 / GTMP: | error | `<TMP[ERR:..]>`: no value and no error code |

- GDATE ignores any argument: `<GDATE>`, `<GDATE:>` and `<GDATE:03,12,2026>` all work.
- The initial watchdog value was **0 (disabled)**, not the 5 s factory default.
- At idle, GAVM reads about 33–37 V and GTCM about 34 (3.4 µA). These are offsets.

## Setters

- SAV:
  - Valid range is 20000–100000. Out-of-range values return **error 3**, not 2.
  - 110000 is rejected, so the manual's 110000 limit is wrong.
  - `abc` and an empty argument return error 3.
  - `30000.5`, `030000` and ` 30000` are accepted.
- SPWR:
  - Valid range is 0–150. `151` and `-1` return **error 5**.
  - `7.5`, `abc` and an empty argument are **silently accepted**, so validate on the client.
- SWD:
  - `5`, `9`, `601` and `-1` return error 2.
  - **`SWD:abc` and `SWD:` are accepted and set the watchdog to 0 (disabled).**
- STCP: `0`, `4` and an empty argument return **error 2**, not 30.
- EH:2 and EP:2 get **no reply at all**. `EH:` and `EP:` are accepted, meaning unknown.
  ETC:2 is accepted.
- UPDT while the output is off returns error 1.
- EP:1 with the heater off returns error 6.
- CLERR clears 33. Error 11 lingers after EH:0, still present more than 15 s later.

## Date and conditioning

- Error 31 is active after power-on even if the stored date is already today.
- SDATE:
  - Today's date, with or without leading zeros (`3,12,2026` and `03,12,2026`), returns
    `[ERR:0]`. This clears 31, and no conditioning starts.
  - **An earlier date (`2,12,2026`) is NOT rejected with error 2.** It returns `[ERR:0]`,
    the stored date stays unchanged, and **a tube conditioning run starts immediately.**
    It appears to be profile 3, i.e. as if the tube had been idle for more than 90 days.
    GSTAT read `0,0,1,1,1,3,20000,50,0:0,...[ERR:11,29]`.
  - The library must never send a date earlier than the one GDATE reports.
- While conditioning is running:
  - HV ramps up even while 11 (heater stabilising) is still active.
  - The elapsed field is `M:S`.
  - EP:0 does not stop the run.
  - **EH:0 aborts it, and error 31 comes back**, so the date has to be sent again.
- The extended GSTAT has 11 fields, as documented. Whether field 6 holds the step or the
  profile number is still open.

## GRPT

- The report is the manual's format with **tab-indented** detail lines (`<\tError Count:3>`).
- It lists sections OV, UV, OC, UC, Temp, Arc, Heater, I2C, In V, In C, G1 and G3.
- Calibration line: `Pwr Lim:150`.
- Preheat thresholds: `Temp PH High Val:12`, `Temp PH Low Val:10`, `Temp PH Pwr Val:75`,
  `Temp PH V Val:20000`.

## Run 2 (probe v1.0.0 again, about 14 min later, no power cycle)

- **Error 11 sticks around.** It was still reported on every reply about 14 minutes after
  the aborted conditioning of run 1, with the heater off the whole time. So error 11
  alone does not mean "heater stabilising now". pymxr uses the enable bits in GSTAT
  instead.
- **The watchdog trips while idle.** With SWD:600 set, error 33 was already present at
  the start, because more than 60 s had passed without a command. That happened with HV
  off. Error 33 is therefore normal after any quiet period; `xray_on` clears it.
- **Run 1's short HV burst reset the idle hours.** GXOC dropped from 38 to 1.
- Run 2 confirmed every finding from run 1, including the earlier-date conditioning start
  (same `3,20000,50` fields).

## Run 3 (probe v1.1.0, about 10 min after run 2)

### Error 11

- Error 11 is a **latch**. It is set by `EH:1` and cleared only when a heater
  stabilisation **completes**. Switching the heater off does not clear it.
  - That explains run 2: the conditioning run was aborted during stabilisation, so 11
    stayed.
  - In this run, the lingering 11 cleared about 20 s after the next `EH:1`, while
    error 31 was still set.
  - After a normal stabilisation it is gone, and `EH:0` does not bring it back.
- Heater stabilisation takes **13–18 s** from `EH:1`. Meanwhile `EP:1` replies
  `[ERR:11]` and does nothing. It has to be retried.

### HV on

- **Ramp-up after EP:1:**
  - 30 kV / 3 W: setpoint reached in about 2–3 s.
  - The ramp runs at about 25 kV/s up to 80 kV, then about 2.5 kV/s. This matches the
    GRPT values `V Ramp Rate2:40`, `V Ramp Rate1:4` and `V Ramp V Sw Val:80000`.
  - Going from 80 kV to 100 kV / 15 W took 10.7 s.
- **Accuracy:** the voltage reads 0.05–0.3 % low (e.g. 29.92 kV for 30 kV). Power is
  within 0.5 %.
- **UPDT is required.** Without it, `SAV`/`SPWR` change nothing for at least 8 s.
- **The current limit (error 4) is checked on each setter against the other stored
  setpoint.**
  - With 15 W stored, `SAV:20000` and `SAV:30000` are rejected with error 4.
  - `SPWR:100` is accepted at a stored 100 kV.
  - The probe's ramp-down sent `SAV:30000` (rejected) and then `SPWR:30` + `UPDT`. The
    tube sat at 100 kV / 3 W, so the "not reached" notes in this run's ramp-down and
    EP re-enable steps are a probe bug, not a unit problem.
  - pymxr's `set()` sends `SPWR` first in that case.
- **`ETC:1` while HV is on returns error 1** (the manual says 2).
- **`EP:0` with the heater on:** the tube current drops at once. The anode voltage
  decays 98.6 → 58.9 → 34.9 → 21.9 → 14.6 → 10.1 → 7.2 kV at 0.94 s intervals (time
  constant about 1.8 s). The heater stays on.
- **`EH:0` while HV is on:** the output and heater both go off immediately, with the same
  decay.
- **EP re-enable with the heater still on:** no wait for error 11. There is a current
  overshoot during the ramp (88 µA at 29 kV).

### Watchdog

- **Watchdog trip with HV on:**
  - The output turns off and the **heater stays on**. GSTAT reads
    `0,0,1,0,0,...[ERR:33]`.
  - **`EP:1` alone recovers.** Its reply is still `[ERR:33]`, but HV comes back
    immediately and 33 is cleared.
- **Watchdog trip while idle:** confirmed with a 1 s setting. 33 is set on the next reply,
  and CLERR clears it.
- The `SWD:600` written in run 1 persisted across power cycles.

### Conditioning

- **Explicit conditioning, `STCP:1` + `ETC:1`, heater off beforehand:**
  - GSTAT read `0,0,0,0,1,1,20000,50,0:0` at first, then `0,0,1,1,1,1,...`.
    **Field 6 is the profile** (1 here, 3 in runs 1–2).
  - After 7 s it ended in **G3 fault 27**, and everything switched off.
  - The GRPT entry shows setpoint TC 2500 (250 µA), measured TC 884, and G3 setpoint
    144 V. The cathode had only just been heated (11 was still active), so emission was
    too low.
  - The G3 fault count is now 13.
  - CLERR cleared 27, and **the date stayed loaded** (no 31).
  - Hypothesis: start conditioning only with a stabilised heater. Probe v1.2 tests this,
    and pymxr already does it.
- The setter-only overcurrent checks and identify/quirks/errors/sdate all matched runs
  1–2.

## Run 4 (probe v1.2.0, all sections)

Runs 1–3 were confirmed: the watchdog trip and EP recovery, UPDT, ramp timings, `ETC:1`
error 1 while on, and EP re-enable without waiting for 11. The setter-order fix worked,
and the ramp-down and re-enable now reach their setpoints (3.8 s).

### Current limit

- The limit is **exactly 375 µA, inclusive**. W/kV × 1000 ≤ 375 is accepted, anything
  above returns error 4, in either setter order:

  | Stored | Sent | Result |
  |---|---|---|
  | SAV:20000 | SPWR:75 (375 µA) | ok |
  | SAV:20000 | SPWR:76 | error 4 |
  | SAV:40000 | SPWR:150 (375 µA) | ok |
  | SAV:39900 | SPWR:150 | error 4 |
  | SPWR:150 | SAV:39999 | ok, rounded |
  | SPWR:150 | SAV:39900 | error 4 |

### Conditioning with a warm heater

- **The run completed without a fault.** This supports the cold-cathode explanation of
  the G3 fault in run 3.
- **Warm-up:**
  - `EH:1` cleared error 11 after 15.5 s.
  - The probe then waited 13 s more and sent `STCP:1` + `ETC:1`.
  - No error 11 appeared during the run.
- **Steps:** each ran exactly as long as the manual says. GSTAT fields 7 and 8 hold the
  **current step's** setpoints, and the readback matches them:

  | Step | Fields 7, 8 | Duration | Readback |
  |---|---|---|---|
  | 1 | 20000, 50 | 2 min | 19.94 kV, 250 µA |
  | 2 | 40000, 75 | 3 min | 39.94 kV, 187.6 µA |
  | 3 | 60000, 90 | 3 min | 59.95 kV, 150 µA |
  | 4 | 80000, 120 | 4 min | 79.95 kV, 150 µA |
  | 5 | 100000, 150 | 4 min | 99.97 kV, 150 µA |

  - The total was 970 s, the manual's 16 min.
  - Field 6 stayed `1` throughout, so it is the profile.
  - **The elapsed field restarts at 0:0 on every step.**
  - At step changes, HV goes straight to the next voltage. One GSTAT caught 66 kV on the
    way to 80 kV.
- **At the end:**
  - GSTAT reads `0,0,0,0,0`: **HV and heater both off**, with `HV:0` and `HC:0`.
  - The codes clear to `[ERR:0]`.
  - GDATE is unchanged (already today) and GXOC is 0.
  - The anode voltage then discharges as after `EP:0`.

## Hardware check 1 (`tools/hw_check.py` v1.0.0, pymxr stability logic)

This was the default sequence, with a 30 s hold after each step. There were no faults
and no timeouts, and the stability check never restarted.

| Step | Wait | 30 s hold: AV range (V) | TC range (0.1 µA) |
|---|---|---|---|
| `xray_on(30, 3)`, cold | 22.6 s | 29924–29935 | 998–1000 |
| `set(40, 5)` | 7.5 s | 39938–39946 | 1249–1250 |
| `set(20, 5)` | 8.2 s | 19939–19946 | 2503–2505 |
| `set(50, 10)` | 8.2 s | 49949–49957 | 2001–2002 |
| `set(80, 12)` | 8.9 s | 79945–79953 | 1498–1499 |
| `set(100, 15)` | 16.6 s | 99963–99975 | 1498–1499 |
| `set(60, 9)` from 100 kV | 15.2 s | 59942–59953 | 1498–1500 |
| `set(30, 3)` | 8.2 s | 29931–29939 | 999–1000 |

- **Voltage readback:**
  - One ADC step is about 3.7 V.
  - Over 30 s the readback spans up to 4 adjacent values (12 V). In 6 s windows at
    100 kV, the spread exceeded 10 V in 24 of 51 windows. It never exceeded 12 V.
  - The default `max_voltage_spread_v` is therefore now **12 V** (was 10).
- **Current readback:** spans at most 3 counts (0.2 µA), so the default stays.
- **Offsets:** the voltage reads 0.03–0.28 % low and the power 0.02–0.33 % low. Both are
  within the default tolerances (0.5 % and 1 %).
- **Ramping down above 80 kV is slow too.**
  - From 100 kV the voltage fell at about 2.5 kV/s until 80 kV (7.7 s), then reached 60 kV
    within 0.7 s.
  - The ramp rates apply in both directions. The simulator assumed a fast ramp down; this
    is now fixed.
  - The tube current stays power-regulated during the ramp: 92–112 µA while falling.
- **Exact equality:** three identical readings in a row were reached after 1.6 s at
  30 kV. Over the holds, 4–17 of 62 three-reading windows were identical.

## Still open

- Preheat (error 28) was never seen. The temperatures were 28–36 °C, and the preheat
  threshold is 12 °C.
- Profiles 2 and 3 were never run to completion. They are assumed to match the manual.
- The automatic conditioning that starts when a date more than 7 days later is loaded is
  untested on hardware. Only the earlier-date variant was seen.
