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

## Still open (probe v1.1)

- Watchdog trip with HV on, and recovery with `EP:1` alone.
- X-ray start-up timing.
- Whether UPDT is required.
- Behaviour across the voltage sweep.
- EH:0 while HV is on.
- Explicit STCP:1 + ETC:1 run.
- How long 11 lingers.
