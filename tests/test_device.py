import gc
import threading
import time
from datetime import date

import pytest

from pymxr import (
    DateError,
    HardwareFaultError,
    InterlockOpenError,
    InvalidCommandError,
    Microbox,
    SetpointError,
    Snapshot,
    Status,
    XrayTimeoutError,
)
from pymxr.sim import SimSerial, SimulatedMicrobox

from .conftest import TODAY, days, fast_config, open_box


def sent(sim: SimulatedMicrobox) -> list[str]:
    return sim.log


# --- connect ---------------------------------------------------------------- #


def test_connect_configures_watchdog_and_date(sim: SimulatedMicrobox) -> None:
    with open_box(sim) as mb:
        assert "SWD:600" in sent(sim)
        assert "SDATE:3,12,2026" in sent(sim)
        st = mb.status()
        assert not st.date_required
        assert mb.watchdog() == 60.0


def test_connect_skips_watchdog_write_when_equal() -> None:
    sim = SimulatedMicrobox(fast_config(watchdog_tenths=600))
    open_box(sim).close()
    assert not any(c.startswith("SWD") for c in sent(sim))


def test_connect_refuses_earlier_date() -> None:
    sim = SimulatedMicrobox(fast_config(stored_date=TODAY))
    with pytest.raises(DateError):
        open_box(sim, today=lambda: TODAY - days(1))
    assert not any(c.startswith("SDATE") for c in sent(sim))
    assert sent(sim)[-2:] == ["EP:0", "EH:0"]


def test_load_date_allow_earlier(box: Microbox, sim: SimulatedMicrobox) -> None:
    box.load_date(TODAY - days(1), allow_earlier=True)
    assert box.status().conditioning_running


# --- info and monitors --------------------------------------------------------- #


def test_identification(box: Microbox) -> None:
    assert box.firmware_version() == "7.6.1"
    assert box.part_number() == "593"
    assert box.serial_number() == "338"
    assert box.tube_number() == "14332"
    assert box.date_code() == "2339"
    assert box.operating_time().total_seconds() > 3600
    assert box.idle_hours() == 38
    assert box.conditioning_date() == TODAY


def test_monitors_units(box: Microbox) -> None:
    box.enable_heater(True)
    assert box.heater_voltage() == pytest.approx(5.442)
    assert box.heater_current() == 282
    assert box.grid_voltage(1) == pytest.approx(9.9)
    assert box.temperature(1) == 29
    assert box.temperature(2) == 28
    with pytest.raises(ValueError):
        box.temperature(3)
    snap = box.snapshot()
    assert snap.errors == ()
    assert snap.heater_current_ma == 282


def test_error_report(box: Microbox) -> None:
    rep = box.error_report()
    assert rep.errors["OV"] is None
    assert rep.errors["UV"] is not None


def test_raw_query(box: Microbox) -> None:
    assert box.query("GPN").body == "PN:593"
    with pytest.raises(InvalidCommandError):
        box.query("FOO")
    with pytest.raises(ValueError):
        box.query("EBLM")


# --- setpoints ------------------------------------------------------------------ #


@pytest.mark.parametrize(("kv", "watts"), [(19.9, 1), (100.1, 1), (50, 15.1), (50, -1), (20, 10)])
def test_setpoint_limits(box: Microbox, sim: SimulatedMicrobox, kv: float, watts: float) -> None:
    n = len(sent(sim))
    with pytest.raises(SetpointError):
        box.set(kv, watts)
    assert len(sent(sim)) == n  # nothing was sent


def test_custom_kv_limit(sim: SimulatedMicrobox) -> None:
    with open_box(sim, max_kv=60) as mb, pytest.raises(SetpointError):
        mb.set(70, 5)


def test_set_sends_updt_only_when_on(box: Microbox, sim: SimulatedMicrobox) -> None:
    box.set(30, 3)
    assert sent(sim)[-3:-1] == ["SAV:30000", "SPWR:30"]
    assert "UPDT" not in sent(sim)
    box.xray_on(30, 3, poll=0.02)
    box.set(40, 5)
    assert sent(sim)[-1] == "UPDT"
    assert sim.applied_kv == 40


def test_watchdog_range(box: Microbox) -> None:
    for bad in (0.5, 60.1, -1):
        with pytest.raises(SetpointError):
            box.set_watchdog(bad)
    box.set_watchdog(0)
    assert box.watchdog() == 0


# --- xray_on / off -------------------------------------------------------------- #


def test_xray_on_reaches_setpoint(box: Microbox) -> None:
    phases: list[str] = []
    st = box.xray_on(50, 10, poll=0.02, progress=lambda ph, _st: phases.append(ph))
    assert st.output_enabled
    assert st.anode_voltage_kv == pytest.approx(50)
    assert st.tube_current_ua == pytest.approx(200, rel=0.01)
    assert "heater" in phases
    assert phases[-1] == "ready"


def test_xray_on_waits_for_preheat() -> None:
    sim = SimulatedMicrobox(fast_config(preheat_s=0.2))
    with open_box(sim) as mb:
        phases: list[str] = []
        mb.xray_on(30, 3, poll=0.02, progress=lambda ph, _st: phases.append(ph))
        assert "preheat" in phases


def test_xray_on_waits_for_conditioning() -> None:
    sim = SimulatedMicrobox(fast_config(stored_date=TODAY - days(10)))
    with open_box(sim) as mb:  # loading the date starts profile 1
        assert mb.status().conditioning_running
        phases: list[str] = []
        mb.xray_on(30, 3, poll=0.05, progress=lambda ph, _st: phases.append(ph))
        assert "conditioning" in phases
        assert mb.conditioning_date() == TODAY


def test_xray_on_clears_watchdog_flag(box: Microbox, sim: SimulatedMicrobox) -> None:
    box.set_watchdog(1.0)
    time.sleep(1.1)
    assert box.status().watchdog_tripped
    box.xray_on(30, 3, poll=0.02)
    assert not box.status().watchdog_tripped


def test_xray_on_interlock_open(box: Microbox, sim: SimulatedMicrobox) -> None:
    sim.cfg.interlocks_closed = False
    with pytest.raises(InterlockOpenError):
        box.xray_on(30, 3)
    assert sent(sim)[-2:] == ["EP:0", "EH:0"]


def test_xray_on_fault(box: Microbox, sim: SimulatedMicrobox) -> None:
    sim.inject_fault(17)
    with pytest.raises(HardwareFaultError) as e:
        box.xray_on(30, 3)
    assert e.value.codes == {17}
    assert sent(sim)[-2:] == ["EP:0", "EH:0"]


def test_xray_on_timeout_switches_off() -> None:
    sim = SimulatedMicrobox(fast_config(heater_stabilize_s=60))
    with open_box(sim) as mb:
        with pytest.raises(XrayTimeoutError):
            mb.xray_on(30, 3, timeout=0.3, poll=0.05)
        assert sent(sim)[-2:] == ["EP:0", "EH:0"]
        assert not mb.status().heater_enabled


def test_run_conditioning(box: Microbox) -> None:
    seen: list[Status] = []
    st = box.run_conditioning(1, poll=0.05, progress=lambda _ph, s: seen.append(s))
    assert not st.conditioning_running
    assert any(s.conditioning and s.conditioning.profile == 1 for s in seen)


# --- shutdown --------------------------------------------------------------------- #


def test_close_switches_off(sim: SimulatedMicrobox) -> None:
    mb = open_box(sim)
    mb.xray_on(30, 3, poll=0.02)
    mb.close()
    assert sent(sim)[-2:] == ["EP:0", "EH:0"]
    assert not sim.output and not sim.heater
    mb.close()  # idempotent
    assert mb.closed


def test_context_manager_switches_off_on_exception(sim: SimulatedMicrobox) -> None:
    with pytest.raises(RuntimeError), open_box(sim) as mb:
        mb.xray_on(30, 3, poll=0.02)
        raise RuntimeError("user code failed")
    assert not sim.output and not sim.heater


def test_garbage_collection_switches_off(sim: SimulatedMicrobox) -> None:
    mb = open_box(sim, keepalive=True, keepalive_interval=0.05)
    mb.xray_on(30, 3, poll=0.02)
    del mb
    gc.collect()
    assert not sim.output and not sim.heater
    time.sleep(0.2)
    assert not any(t.name == "pymxr-keepalive" and t.is_alive() for t in threading.enumerate())


# --- keep-alive ---------------------------------------------------------------- #


def test_keepalive_snapshots_and_feeds_watchdog() -> None:
    sim = SimulatedMicrobox(fast_config())
    snaps: list[Snapshot] = []
    with open_box(
        sim, keepalive=True, keepalive_interval=0.1, watchdog=1.0, on_snapshot=snaps.append
    ) as mb:
        mb.xray_on(30, 3, poll=0.02)
        time.sleep(1.5)  # longer than the watchdog; only the keep-alive talks
        assert mb.status().output_enabled
        snap = mb.last_snapshot
        assert snap is not None and snap.status is not None
        assert snap.anode_voltage_kv == pytest.approx(30)
        assert len(snaps) >= 3
    assert not any(t.name == "pymxr-keepalive" and t.is_alive() for t in threading.enumerate())


def test_without_keepalive_watchdog_trips() -> None:
    sim = SimulatedMicrobox(fast_config())
    with open_box(sim, watchdog=1.0) as mb:
        mb.xray_on(30, 3, poll=0.02)
        time.sleep(1.2)
        st = mb.status()
        assert st.watchdog_tripped and not st.output_enabled


def test_open_with_sim_serial_directly() -> None:
    with Microbox(SimSerial(fast_config()), keepalive=False, today=lambda: TODAY) as mb:
        assert isinstance(mb.conditioning_date(), date)
