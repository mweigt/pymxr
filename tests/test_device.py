import gc
import threading
import time
from dataclasses import replace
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
    Stability,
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
    assert box.set(30, 3) is None  # HV off: stored only, nothing to wait for
    assert sent(sim)[-3:-1] == ["SAV:30000", "SPWR:30"]
    assert "UPDT" not in sent(sim)
    box.xray_on(30, 3, poll=0.02)
    assert box.set(40, 5, wait=False) is None
    assert sent(sim)[-1] == "UPDT"
    assert sim.applied_kv == 40


def test_set_orders_setters_for_current_limit(box: Microbox, sim: SimulatedMicrobox) -> None:
    box.xray_on(100, 15, poll=0.02)
    box.set(30, 3, poll=0.02)  # SAV:30000 first would be 500 µA with 15 W stored -> error 4
    cmds = [c for c in sent(sim) if c != "GSTAT"]
    assert cmds[-4:] == ["SAV:30000", "SPWR:30", "SAV:30000", "UPDT"]
    assert sim.applied_kv == 30 and sim.applied_w == 3
    box.set(100, 15, wait=False)  # going up: SAV first works
    cmds = [c for c in sent(sim) if c != "GSTAT"]
    assert cmds[-3:] == ["SAV:100000", "SPWR:150", "UPDT"]


def test_set_waits_until_stable_by_default() -> None:
    sim = SimulatedMicrobox(fast_config(ramp_kv_per_s=40.0, readback_jitter=True))
    stab = Stability(readings=3, settle_s=0.3)
    with open_box(sim, stability=stab) as mb:
        mb.xray_on(30, 3, poll=0.02)
        phases: list[str] = []
        t = time.monotonic()
        st = mb.set(60, 9, poll=0.02, progress=lambda ph, _s: phases.append(ph))
        assert time.monotonic() - t >= 0.3 + 0.75  # ramp 30 -> 60 kV at 40 kV/s + settle
        assert st is not None and st.anode_voltage_kv == pytest.approx(60, abs=0.01)
        assert phases[0] == "ramping" and phases[-1] == "ready"
        assert phases.count("settling") >= 3
        # a power-only change waits too
        st = mb.set_power(5, poll=0.02)
        assert st is not None and st.tube_current_ua == pytest.approx(83.3, abs=0.2)
        st = mb.set_voltage(40, poll=0.02)
        assert st is not None and st.anode_voltage_kv == pytest.approx(40, abs=0.01)


def test_exact_readings_with_jitter_times_out_but_stays_on() -> None:
    sim = SimulatedMicrobox(fast_config(readback_jitter=True))
    with open_box(sim) as mb:
        mb.xray_on(30, 3, poll=0.02)
        exact = Stability(max_voltage_spread_v=0, max_current_spread_ua=0, readings=5)
        with pytest.raises(XrayTimeoutError):
            mb.set(40, 5, poll=0.01, timeout=0.5, stability=exact)
        assert mb.status().output_enabled  # a slow settle does not switch HV off


def test_glitch_restarts_stability_count(box: Microbox, monkeypatch: pytest.MonkeyPatch) -> None:
    box.xray_on(30, 3, poll=0.02)
    good = box.status()
    glitch = replace(good, anode_voltage_kv=good.anode_voltage_kv + 0.02)  # 20 V jump
    seq = [good, good, glitch, good, good, good, good]
    calls = iter(seq)
    monkeypatch.setattr(box, "status", lambda: next(calls))
    phases: list[str] = []
    stab = Stability(readings=3, settle_s=0)
    box.wait_stable(poll=0, stability=stab, progress=lambda ph, _s: phases.append(ph))
    # good, good, glitch (restart: window=[glitch]), good -> spread 20 V again
    # (restart: [good]), good, good -> ready on the 6th reading
    assert phases == ["settling"] * 5 + ["ready"]


def test_wait_stable_needs_known_setpoint(box: Microbox) -> None:
    with pytest.raises(SetpointError):
        box.wait_stable()
    with pytest.raises(SetpointError):
        box.set_voltage(40)


def test_stability_validation() -> None:
    with pytest.raises(ValueError):
        Stability(readings=0)
    with pytest.raises(ValueError):
        Stability(voltage_tolerance=0)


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


def test_connect_does_not_start_conditioning() -> None:
    sim = SimulatedMicrobox(fast_config(stored_date=TODAY - days(10)))
    with open_box(sim) as mb:
        st = mb.status()
        assert st.date_required and not st.conditioning_running and not st.heater_enabled
        assert not any(c.startswith("SDATE") for c in sent(sim))


def test_xray_on_warms_up_before_conditioning() -> None:
    # real unit: conditioning started with a cold heater ended in a G3 fault
    sim = SimulatedMicrobox(fast_config(stored_date=TODAY - days(10), cold_conditioning_fault=True))
    with open_box(sim) as mb:
        phases: list[str] = []
        mb.xray_on(30, 3, poll=0.05, progress=lambda ph, _st: phases.append(ph))
        assert phases.index("heater") < phases.index("date") < phases.index("conditioning")
        assert mb.conditioning_date() == TODAY
        assert sent(sim).index("EH:1") < next(
            i for i, c in enumerate(sent(sim)) if c.startswith("SDATE")
        )


def test_cold_conditioning_faults_in_sim() -> None:
    sim = SimulatedMicrobox(fast_config(cold_conditioning_fault=True))
    with open_box(sim) as mb:
        mb.select_conditioning_profile(1)
        mb.enable_conditioning(True)
        with pytest.raises(HardwareFaultError) as e:
            mb.wait_conditioning(poll=0.05)
        assert e.value.codes == {27}
        mb.clear_errors()
        assert not mb.status().date_required  # date survives the fault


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
    steps = {s.conditioning.step for s in seen if s.conditioning}
    assert steps == {1, 2, 3, 4, 5}
    assert not st.heater_enabled and not st.output_enabled  # unit switches both off


def test_run_conditioning_warms_up_first() -> None:
    sim = SimulatedMicrobox(fast_config(cold_conditioning_fault=True))
    with open_box(sim) as mb:
        phases: list[str] = []
        st = mb.run_conditioning(1, poll=0.05, progress=lambda ph, _s: phases.append(ph))
        assert not st.faults
        assert phases[0] == "heater" and "conditioning" in phases
        assert sent(sim).index("EH:1") < sent(sim).index("ETC:1")


def test_run_conditioning_with_hv_on(box: Microbox, sim: SimulatedMicrobox) -> None:
    box.xray_on(30, 3, poll=0.02)
    box.run_conditioning(1, poll=0.05)
    assert "EP:0" in sent(sim)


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
        # real unit: HV off, heater stays on
        assert st.watchdog_tripped and not st.output_enabled and st.heater_enabled
        mb.xray_on(30, 3, poll=0.02)  # EP:1 alone recovers
        assert mb.status().output_enabled


def test_open_with_sim_serial_directly() -> None:
    with Microbox(SimSerial(fast_config()), keepalive=False, today=lambda: TODAY) as mb:
        assert isinstance(mb.conditioning_date(), date)


def test_jittery_readback_becomes_stable_at_every_setpoint() -> None:
    # regression: the simulated current used the jittered voltage (3-count spread)
    sim = SimulatedMicrobox(fast_config(readback_jitter=True))
    with open_box(sim, stability=Stability(settle_s=0.1)) as mb:
        mb.xray_on(30, 3, poll=0.01)
        for kv, w in ((40, 5), (20, 5), (50, 10), (80, 12), (100, 15), (60, 9), (30, 3)):
            st = mb.set(kv, w, poll=0.01, timeout=5)
            assert st is not None and st.anode_voltage_kv == pytest.approx(kv, abs=0.01)
