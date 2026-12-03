"""Parser tests, using replies captured from a real unit (firmware 7.6.1)."""

from datetime import date, timedelta

import pytest

from pymxr import protocol as p
from pymxr.errors import (
    CurrentLimitError,
    InvalidCommandError,
    PowerLimitError,
    ProtocolError,
    VoltageLimitError,
    rejection_for,
)


def r(raw: str) -> p.Reply:
    return p.parse_reply(raw)


def test_encode() -> None:
    assert p.encode("GSTAT") == b"<GSTAT>"
    assert p.encode("SDATE", "3,12,2026") == b"<SDATE:3,12,2026>"
    assert p.encode("SAV", 30000) == b"<SAV:30000>"


@pytest.mark.parametrize("cmd", ["EBLM", "XEBLM", "EBLMX"])
def test_encode_refuses_bootloader(cmd: str) -> None:
    with pytest.raises(ValueError, match="bootloader"):
        p.encode(cmd)


@pytest.mark.parametrize(
    ("cmd", "arg"), [("gstat", None), ("G S", None), ("SAV", "1>"), ("SAV", "<")]
)
def test_encode_rejects_malformed(cmd: str, arg: str | None) -> None:
    with pytest.raises(ValueError):
        p.encode(cmd, arg)


def test_codes() -> None:
    assert r("<[ERR:0]>\r\n").codes == frozenset()
    assert r("<[ERR:11,31,33]>\r\n").codes == {11, 31, 33}
    assert r("<STATUS:0,0,0,0,0,0,0[Err:8,9]>").codes == {8, 9}  # manual spelling
    with pytest.raises(ProtocolError):
        p.parse_reply("<STATUS:0,0,0>\r\n")


def test_status_idle_real() -> None:
    st = p.parse_status(r("<STATUS:0,0,0,0,0,37,34[ERR:31]>\r\n"))
    assert not st.output_enabled and not st.heater_enabled
    assert st.interlocks_closed
    assert st.anode_voltage_kv == pytest.approx(0.037)
    assert st.tube_current_ua == pytest.approx(3.4)
    assert st.date_required
    assert st.conditioning is None


def test_status_conditioning_real() -> None:
    st = p.parse_status(r("<STATUS:0,0,1,1,1,3,20000,50,0:2,19931,33[ERR:11,29]>\r\n"))
    assert st.conditioning_active and st.conditioning_running
    assert st.heater_stabilizing
    assert st.conditioning is not None
    assert st.conditioning.profile == 3
    assert st.conditioning.voltage_kv == 20.0
    assert st.conditioning.power_w == 5.0
    assert st.conditioning.elapsed == timedelta(seconds=2)
    assert st.anode_voltage_kv == pytest.approx(19.931)


@pytest.mark.parametrize(
    ("raw", "step", "kv", "watts"),
    [
        ("<STATUS:0,0,1,1,1,1,20000,50,1:51,19943,2504[ERR:29]>\r\n", 1, 20, 5.0),
        ("<STATUS:0,0,1,1,1,1,40000,75,0:13,39942,1876[ERR:29]>\r\n", 2, 40, 7.5),
        ("<STATUS:0,0,1,1,1,1,60000,90,2:45,59945,1499[ERR:29]>\r\n", 3, 60, 9.0),
        ("<STATUS:0,0,1,1,1,1,80000,120,3:49,79953,1499[ERR:29]>\r\n", 4, 80, 12.0),
        ("<STATUS:0,0,1,1,1,1,100000,150,3:52,99967,1499[ERR:29]>\r\n", 5, 100, 15.0),
    ],
)
def test_status_conditioning_steps_real(raw: str, step: int, kv: float, watts: float) -> None:
    st = p.parse_status(r(raw))
    assert st.conditioning is not None
    assert st.conditioning.profile == 1
    assert st.conditioning.step == step
    assert st.conditioning.voltage_kv == kv
    assert st.conditioning.power_w == watts


def test_status_manual_example() -> None:
    st = p.parse_status(r("<STATUS:0,0,1,1,1,2,60000,90,1:45,60000, 150[ERR:29]>"))
    assert st.conditioning is not None
    assert st.conditioning.elapsed == timedelta(minutes=1, seconds=45)
    assert st.tube_current_ua == 15.0
    st = p.parse_status(r("<STATUS:1,1,0,0,0,0,0[ERR:8,9]>"))
    assert not st.interlocks_closed


def test_values_real() -> None:
    assert p.parse_int(r("<WDT:600[ERR:11,31]>\r\n"), "WDT", "WD") == 600
    assert p.parse_int(r("<WD:15[ERR:0]>"), "WDT", "WD") == 15
    assert p.parse_int(r("<TC:38[ERR:31]>\r\n"), "TC") == 38
    assert p.parse_int(r("<TC:4 [ERR:0]>"), "TC") == 4  # manual spacing
    assert p.parse_int(r("<HC:290,[ERR:0]>"), "HC") == 290  # manual stray comma
    assert p.parse_int(r("<TMP2:-3[ERR:0]>"), "TMP2") == -3
    assert p.value_text(r("<FV:7.6.1[ERR:31]>\r\n"), "FV") == "7.6.1"
    assert p.value_text(r("<PN:593[ERR:31]>\r\n"), "PN") == "593"


def test_value_errors() -> None:
    with pytest.raises(ProtocolError):
        p.parse_int(r("<TMP[ERR:31]>\r\n"), "TMP1")  # GTMP:3 on real hardware
    with pytest.raises(ProtocolError):
        p.parse_int(r("<AV:12[ERR:0]>"), "TC")


def test_date_and_time() -> None:
    assert p.parse_date(r("<TC Date:3:12:2026[ERR:31]>\r\n")) == date(2026, 12, 3)
    assert p.parse_date(r("<TC Date:11,4,2022[ERR:0]>")) == date(2022, 4, 11)
    assert p.format_date(date(2026, 3, 7)) == "7,3,2026"
    assert p.parse_hms("24045:58:24") == timedelta(hours=24045, minutes=58, seconds=24)


def test_rejections() -> None:
    assert rejection_for("X", frozenset({11, 31}), "") is None
    assert isinstance(rejection_for("SAV", frozenset({3, 31}), ""), VoltageLimitError)
    assert isinstance(rejection_for("SPWR", frozenset({5}), ""), PowerLimitError)
    assert isinstance(rejection_for("X", frozenset({4}), ""), CurrentLimitError)
    assert isinstance(rejection_for("FOO", frozenset({1, 31}), ""), InvalidCommandError)


GRPT = (
    "<PS593 Error Data Report>\r\n<SN:338>\r\n<FV:7.6.1>\r\n<TC Date:3:12:2026>\r\n"
    "<Cal Crv Data>\r\n<C1: 75,6.957,4.884>\r\n<Pwr Lim:150>\r\n<Error Data Listing>\r\n"
    "<OV:>\r\n<\tNo Data for this Error.>\r\n<UV:>\r\n<\tError Count:3>\r\n"
    "<\tTime of Error:23875:42:12>\r\n<\tSetpoint AV:40000>\r\n<In V:>\r\n"
    "<\tError Count:4>\r\n<Err Rep Comp>\r\n"
)


def test_error_report_real() -> None:
    rep = p.parse_error_report(GRPT)
    assert rep.header["FV"] == "7.6.1"
    assert rep.header["Pwr Lim"] == "150"
    assert rep.errors["OV"] is None
    assert rep.errors["UV"] == {
        "Error Count": "3",
        "Time of Error": "23875:42:12",
        "Setpoint AV": "40000",
    }
    assert rep.errors["In V"] == {"Error Count": "4"}
    assert rep.lines[-1] == "Err Rep Comp"
