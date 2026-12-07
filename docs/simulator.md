# Simulator

`pymxr.sim.SimSerial` can be used anywhere a serial port is expected:

```python
from pymxr import Microbox
from pymxr.sim import SimConfig, SimSerial

cfg = SimConfig(heater_stabilize_s=1.0, preheat_s=2.0, conditioning_time_scale=0.01)
with Microbox(SimSerial(cfg)) as mb:
    mb.xray_on(40, 5, poll=0.1)
```

The model copies what a real unit (firmware 7.6.1) did when probed:

- Reply formats, and how status codes are added to every reply.
- Range checks: SAV returns error 3, SPWR error 5, SWD and STCP error 2.
- Garbage arguments that are silently accepted.
- Framing: only the last of several back-to-back commands is answered. `EH:2` and `EP:2`
  get no reply.
- Error 31 after power-on. An earlier `SDATE` starts profile 3 conditioning, and `EH:0`
  aborts conditioning and brings error 31 back.
- The watchdog trips and latches error 33. HV goes off, the heater stays on, and `EP:1`
  recovers (its reply still shows 33).
- The current limit is checked per setter against the other stored value (error 4).
  `ETC:1` while HV is on returns error 1.
- Error 11 stays latched until a heater stabilisation completes, even with the heater off.

The default timings are the ones measured on that unit:

- heater stabilisation: 15 s,
- ramp: 25 kV/s up to 80 kV, then 2.5 kV/s,
- discharge after `EP:0`: time constant about 1.8 s.

Conditioning runs at its real duration unless `conditioning_time_scale` is set. Use
`SimulatedMicrobox.inject_fault(code)` to test how your code handles faults.
`SimConfig(cold_conditioning_fault=True)` reproduces the G3 fault seen when conditioning
starts with a cold heater. `SimConfig(readback_jitter=True)` adds the readback jitter of the real
unit: ±1 ADC step (4 V) on the voltage and ±1 count (0.1 µA) on the current.

::: pymxr.sim
