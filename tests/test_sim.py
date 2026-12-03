"""The simulator reproduces quirks observed on real hardware."""

import time

from pymxr.sim import SimSerial, SimulatedMicrobox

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
