"""The simulator reproduces quirks observed on real hardware."""

import time

from pymxr.sim import SimConfig, SimSerial, SimulatedMicrobox

from .conftest import TODAY, days, fast_config


def talk(ser: SimSerial, data: bytes, wait: float = 0.0) -> str:
    ser.write(data)
    time.sleep(wait)
    out = b""
    while ser.in_waiting:
        out += ser.read(ser.in_waiting)
    return out.decode()


def h(dev: SimulatedMicrobox, frame: str) -> str:
    reply = dev.handle(frame)
    assert reply is not None
    return reply


def test_framing() -> None:
    ser = SimSerial(fast_config())
    assert talk(ser, b"<GPN><GFV>") == "<FV:7.6.1[ERR:31]>\r\n"  # only the last is answered
    assert talk(ser, b"<GST") == ""
    assert talk(ser, b"AT>").startswith("<STATUS:")
    assert talk(ser, b"<GSTAT") == ""
    assert talk(ser, b"<GPN>") == "<PN:593[ERR:31]>\r\n"  # second '<' restarts the frame
    assert talk(ser, b"xyz<GPN>\r\n") == "<PN:593[ERR:31]>\r\n"
    assert talk(ser, b"<gstat>") == "<[ERR:1,31]>\r\n"
    assert talk(ser, b"<EH:2>") == ""  # no reply at all


def test_setter_quirks() -> None:
    dev = SimulatedMicrobox(fast_config())
    assert h(dev, "SAV:110000") == "<[ERR:3,31]>"
    assert h(dev, "SAV:30000.5") == "<[ERR:31]>"
    assert h(dev, "SPWR:151") == "<[ERR:5,31]>"
    assert h(dev, "SPWR:abc") == "<[ERR:31]>"
    assert h(dev, "STCP:4") == "<[ERR:2,31]>"
    h(dev, "SWD:600")
    assert h(dev, "SWD:abc") == "<[ERR:31]>"
    assert h(dev, "GWD") == "<WDT:0[ERR:31]>"  # garbage disabled the watchdog
    assert h(dev, "GTMP:3") == "<TMP[ERR:31]>"
    assert h(dev, "UPDT") == "<[ERR:1,31]>"


def test_earlier_date_starts_conditioning_and_eh0_aborts_it() -> None:
    dev = SimulatedMicrobox(fast_config(stored_date=TODAY))
    earlier = TODAY - days(1)
    assert h(dev, f"SDATE:{earlier.day},{earlier.month},{earlier.year}") == "<[ERR:11,29]>"
    assert h(dev, "GSTAT").startswith("<STATUS:0,0,1,1,1,3,20000,50,")
    assert h(dev, "GDATE") == f"<TC Date:{TODAY.day}:{TODAY.month}:{TODAY.year}[ERR:11,29]>"
    h(dev, "EH:0")
    assert "31" in h(dev, "GSTAT")  # date must be loaded again


def test_long_idle_starts_matching_profile() -> None:
    dev = SimulatedMicrobox(fast_config(stored_date=TODAY - days(45)))
    h(dev, f"SDATE:{TODAY.day},{TODAY.month},{TODAY.year}")
    assert ",1,2,20000," in h(dev, "GSTAT")


def test_current_limit_checked_per_setter() -> None:
    dev = SimulatedMicrobox(fast_config())
    h(dev, "SAV:100000")
    assert h(dev, "SPWR:150") == "<[ERR:31]>"
    assert h(dev, "SAV:20000") == "<[ERR:4,31]>"  # 15 W at 20 kV = 750 µA
    assert h(dev, "SPWR:100") == "<[ERR:31]>"  # checked against the stored 100 kV


def test_error11_latches_until_stabilised() -> None:
    clock = [0.0]
    dev = SimulatedMicrobox(fast_config(heater_stabilize_s=15, clock=lambda: clock[0]))
    h(dev, "SDATE:3,12,2026")
    h(dev, "EH:1")
    assert h(dev, "EP:1") == "<[ERR:11]>"
    clock[0] = 5
    h(dev, "EH:0")
    clock[0] = 100
    assert h(dev, "GPN") == "<PN:593[ERR:11]>"  # lingers with the heater off
    h(dev, "EH:1")
    clock[0] = 116
    assert h(dev, "EP:1") == "<[ERR:0]>"
    assert h(dev, "ETC:1") == "<[ERR:1]>"  # not while HV is on


def test_watchdog_trip_and_ep_recovery() -> None:
    clock = [0.0]
    dev = SimulatedMicrobox(fast_config(clock=lambda: clock[0]))
    h(dev, "SDATE:3,12,2026")
    h(dev, "SWD:10")
    h(dev, "SAV:30000")
    h(dev, "SPWR:30")
    h(dev, "EH:1")
    clock[0] = 0.5
    h(dev, "EP:1")
    clock[0] = 2.0
    assert h(dev, "GSTAT").startswith("<STATUS:0,0,1,0,0,")  # heater stays on
    assert h(dev, "EP:1") == "<[ERR:33]>"  # reply still shows 33 ...
    assert h(dev, "GSTAT").startswith("<STATUS:0,0,1,1,0,")  # ... but HV is back


def test_ramp_and_discharge_timing() -> None:
    clock = [0.0]
    dev = SimulatedMicrobox(SimConfig(stored_date=TODAY, clock=lambda: clock[0]))
    for f in ("SDATE:3,12,2026", "SAV:100000", "SPWR:150", "EH:1"):
        h(dev, f)
    clock[0] = 15
    h(dev, "EP:1")
    clock[0] = 15 + 3.2  # 80 kV at 25 kV/s
    assert 79_000 < dev.anode_v() <= 80_100
    clock[0] = 15 + 3.2 + 8  # then 2.5 kV/s
    assert dev.anode_v() == 100_000
    h(dev, "EP:0")
    clock[0] += 0.94  # measured: 98.6 -> 58.9 kV in 0.94 s
    assert 55_000 < dev.anode_v() < 62_000


def test_conditioning_elapsed_restarts_per_step() -> None:
    clock = [0.0]
    dev = SimulatedMicrobox(SimConfig(stored_date=TODAY, clock=lambda: clock[0]))
    h(dev, "SDATE:3,12,2026")
    h(dev, "STCP:1")
    h(dev, "ETC:1")
    clock[0] = 2 * 60 + 13  # step 1 is 2 min
    assert h(dev, "GSTAT").startswith("<STATUS:0,0,1,1,1,1,40000,75,0:13,")
    clock[0] = 16 * 60 + 1
    assert h(dev, "GSTAT").startswith("<STATUS:0,0,0,0,0,")  # heater off at the end


def test_ramp_down_is_slow_above_80kv() -> None:
    # real unit: 100 -> 60 kV took ~7.7 s down to 80 kV, then < 0.7 s to 60 kV
    clock = [0.0]
    dev = SimulatedMicrobox(SimConfig(stored_date=TODAY, clock=lambda: clock[0]))
    for f in ("SDATE:3,12,2026", "SAV:100000", "SPWR:150", "EH:1"):
        h(dev, f)
    clock[0] = 15
    h(dev, "EP:1")
    clock[0] = 40
    assert dev.anode_v() == 100_000
    h(dev, "SPWR:90")
    h(dev, "SAV:60000")
    h(dev, "UPDT")
    clock[0] = 44  # 4 s at 2.5 kV/s
    assert 89_000 < dev.anode_v() < 91_000
    clock[0] = 48 + 0.9  # 80 kV after 8 s, then 20 kV at 25 kV/s
    assert dev.anode_v() == 60_000
