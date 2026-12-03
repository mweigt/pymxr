# Safety

!!! danger
    pymxr does not replace shielding, interlocks, dosimetry, or the radiation-protection
    rules for your installation.

## What pymxr does

- **X-rays off when the program stops.** It sends `EP:0` and `EH:0` when `close()` is
  called, when a `with` block ends (including through an exception), when the `Microbox`
  object is garbage collected, and at normal interpreter exit.
- **X-rays off when `xray_on` fails.** If `xray_on` fails or times out, it switches the
  X-rays and heater off before raising.
- **Never sends `EBLM`.** That command puts the unit into a one-way bootloader mode, and
  pymxr refuses to send it even through `query()`.
- **Checks setpoints before sending.** It refuses anything outside 20–100 kV, 0–15 W and
  375 µA. The firmware silently accepts some garbage values, for example `SPWR:abc` and
  `SWD:abc`; the latter disables the watchdog.
- **Never sends an earlier date.** It refuses to load a date earlier than the one stored
  in the unit. On firmware 7.6.1, an earlier date starts a high-voltage conditioning run.

## What it cannot do

- **Shut off after a hard crash.** If the process is killed (task manager, `kill -9`) or
  the computer loses power, nothing is sent. The device watchdog only helps if it is
  enabled.
- **Notice a hung program while the keep-alive thread runs.** The thread talks to the
  device every 5 s, which feeds the watchdog, so a hung main thread does not trip it.
  Use `keepalive=False` if your own control loop should feed the watchdog instead.

## Watchdog

The watchdog switches the X-rays off if no command arrives for the configured time.

- **Default:** pymxr sets it to 60 s. One unit we tested shipped with it **disabled**
  (value 0), not with the 5 s documented as the factory default.
- **After a timeout:** the unit reports error 33. `CLERR` clears it, and the next `EP:1`
  does too.
