"""A simulated Microbox, for tests and for developing without hardware.

``SimSerial`` is a drop-in for a serial port; pass it to
:class:`pymxr.Microbox` instead of a port name::

    from pymxr import Microbox
    from pymxr.sim import SimSerial, SimConfig

    with Microbox(SimSerial(SimConfig(heater_stabilize_s=0.5))) as mb:
        mb.xray_on(kv=40, watts=5)

The model reproduces the behaviour observed on a real unit (firmware 7.6.1,
see ``docs/probe-findings.md``), including its quirks: replies to garbage
arguments, an earlier SDATE date starting a conditioning run, EH:0 aborting
conditioning, only the last of several back-to-back commands being answered,
EH:2 / EP:2 getting no reply, the current limit being checked per setter, and
error 11 staying latched until a heater stabilisation completes. The default
timings are the ones measured on that unit (heater ~15 s, ramp ~25 kV/s below
80 kV and ~2.5 kV/s above, in both directions, discharge time constant ~1.8 s
after EP:0).
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from .errors import FAULT_CODES

#: (voltage % of max, power % of max, minutes) per step, manual section 4.5.3.
PROFILES: dict[int, tuple[tuple[int, int, int], ...]] = {
    1: ((20, 33, 2), (40, 50, 3), (60, 60, 3), (80, 80, 4), (100, 100, 4)),
    2: ((20, 33, 7), (40, 50, 8), (60, 60, 10), (80, 80, 10), (100, 100, 12)),
    3: ((20, 33, 7), (40, 50, 8), (60, 60, 10), (80, 80, 25), (100, 100, 25)),
}

_GRPT = """<PS593 Error Data Report>
<SN:{serial}>
<DC:{date_code}>
<TN:{tube}>
<FV:{firmware}>
<TOT:24045:59:26>
<THT:15240:1:19>
<TAVT:1240:28:24>
<TC Date:{d.day}:{d.month}:{d.year}>
<Cal Crv Data>
<C1: 75,6.957,4.884>
<C2:150,5.545,49.640>
<Pwr Lim:150>
<V Ramp Rate1:4>
<V Ramp Rate2:40>
<V Ramp V Sw Val:80000>
<Temp Hys High Val:55>
<Temp Hys Low Val:50>
<Temp PH High Val:12>
<Temp PH Low Val:10>
<Temp PH Pwr Val:75>
<Temp PH V Val:20000>
<Error Data Listing>
<OV:>
<\tNo Data for this Error.>
<UV:>
<\tError Count:3>
<\tTime of Error:23875:42:12>
<\tSetpoint AV:40000>
<\tMonitor AV:33051>
<OC:>
<\tNo Data for this Error.>
<Err Rep Comp>
"""


def _atoi(text: str | None) -> int | None:
    """C ``atoi``-like: leading whitespace, optional sign, leading digits."""
    if text is None:
        return None
    s = text.lstrip()
    sign = 1
    if s[:1] in "+-" and s[:1]:
        sign = -1 if s[0] == "-" else 1
        s = s[1:]
    digits = ""
    for ch in s:
        if not ch.isdigit():
            break
        digits += ch
    return sign * int(digits) if digits else None


@dataclass
class SimConfig:
    """Behaviour and timing of the simulated unit."""

    firmware: str = "7.6.1"
    part_number: str = "593"
    serial_number: str = "338"
    tube_number: str = "14332"
    date_code: str = "2339"
    stored_date: date = field(default_factory=date.today)
    watchdog_tenths: int = 0
    interlocks_closed: bool = True
    heater_stabilize_s: float = 15.0
    preheat_s: float = 0.0
    ramp_kv_per_s: float = 25.0
    ramp_slow_kv_per_s: float = 2.5
    ramp_switch_kv: float = 80.0
    discharge_tau_s: float = 1.8
    #: Add the readback jitter seen on real hardware (±1 ADC step of about
    #: 4 V on the anode voltage, ±1 count of 0.1 µA on the tube current).
    readback_jitter: bool = False
    #: Latch a G3 fault (27) when conditioning starts with a cold heater
    #: (seen once on real hardware; off by default).
    cold_conditioning_fault: bool = False
    conditioning_time_scale: float = 1.0
    max_kv: float = 100.0
    max_power_w: float = 15.0
    max_current_ua: float = 375.0
    psu_temperature_c: int = 29
    oil_temperature_c: int = 28
    latency_s: float = 0.0
    clock: Callable[[], float] = time.monotonic


class SimulatedMicrobox:
    """State machine answering single commands (without framing)."""

    def __init__(self, config: SimConfig | None = None) -> None:
        self.cfg = config or SimConfig()
        c = self.cfg
        self.stored_date = c.stored_date
        self.date_loaded = False
        self.watchdog = c.watchdog_tenths
        self.sav = 0
        self.spwr = 0
        self.applied_kv = 0.0
        self.applied_w = 0.0
        self.heater = False
        self.output = False
        self.t_heater = 0.0
        self.t_output = 0.0
        self.stab_pending = False  # error 11 latch
        self.av_kv = 0.035  # simulated anode voltage
        self.t_av = c.clock()
        self.cold_conditioning = False
        self._jitter_i = 0
        self.profile = 1
        self.cond_profile: int | None = None
        self.cond_start = 0.0
        self.cond_store_date: date | None = None
        self.latched: set[int] = set()
        self.last_command = c.clock()
        self.log: list[str] = []

    # --- helpers -------------------------------------------------------- #

    def _now(self) -> float:
        return self.cfg.clock()

    def _tick(self) -> None:
        now = self._now()
        tripped = self.watchdog and now - self.last_command > self.watchdog / 10
        if tripped and 33 not in self.latched:
            self.latched.add(33)
            self.output = False
        if self.stab_pending and self.heater and not self._stabilizing():
            self.stab_pending = False
        if (
            self.cold_conditioning
            and self.cond_profile is not None
            and now - self.cond_start > self.cfg.heater_stabilize_s / 2
        ):
            self.inject_fault(27)
        if self.cond_profile is not None and self._cond_step() is None:
            self._finish_conditioning()
        self._advance_av()

    def _advance_av(self) -> None:
        """Move the anode voltage towards its target (ramp up, discharge down)."""
        now = self._now()
        dt, self.t_av = now - self.t_av, now
        c = self.cfg
        step = self._cond_step()
        if step is not None:
            self.av_kv = step[1]
            return
        target = self.applied_kv if self.output else 0.035
        if self.av_kv < target:
            while dt > 0 and self.av_kv < target:
                fast = self.av_kv < c.ramp_switch_kv
                rate = c.ramp_kv_per_s if fast else c.ramp_slow_kv_per_s
                stop = min(target, c.ramp_switch_kv) if fast else target
                need = (stop - self.av_kv) / rate
                used = min(dt, need)
                self.av_kv = stop if used == need else self.av_kv + rate * used
                dt -= used
        elif self.output:  # loaded: ramps down at the same two rates
            while dt > 0 and self.av_kv > target:
                slow = self.av_kv > c.ramp_switch_kv
                rate = c.ramp_slow_kv_per_s if slow else c.ramp_kv_per_s
                stop = max(target, c.ramp_switch_kv) if slow else target
                need = (self.av_kv - stop) / rate
                used = min(dt, need)
                self.av_kv = stop if used == need else self.av_kv - rate * used
                dt -= used
        else:  # unloaded: bleeds down
            self.av_kv = target + (self.av_kv - target) * math.exp(-dt / c.discharge_tau_s)

    def _stabilizing(self) -> bool:
        return self.heater and self._now() - self.t_heater < self.cfg.heater_stabilize_s

    def _preheating(self) -> bool:
        return self.output and self._now() - self.t_output < self.cfg.preheat_s

    def _cond_step(self) -> tuple[int, float, float, float] | None:
        """(step, kV, W, elapsed s within the step) of the running conditioning.

        None if no run is active or it is done.
        """
        if self.cond_profile is None:
            return None
        elapsed = self._now() - self.cond_start
        t = 0.0
        for i, (v_pct, p_pct, minutes) in enumerate(PROFILES[self.cond_profile]):
            start = t
            t += minutes * 60 * self.cfg.conditioning_time_scale
            if elapsed < t:
                kv = max(20.0, self.cfg.max_kv * v_pct / 100)
                # observed: the GSTAT elapsed field restarts at every step
                return i, kv, self.cfg.max_power_w * p_pct / 100, elapsed - start
        return None

    def _start_conditioning(self, profile: int, store: date | None) -> None:
        cold = not self.heater or self._stabilizing()
        self.cold_conditioning = cold and self.cfg.cold_conditioning_fault
        self.cond_profile = profile
        self.cond_start = self._now()
        self.cond_store_date = store
        if not self.heater:
            self.heater = True
            self.t_heater = self._now()
            self.stab_pending = True
        self.date_loaded = True

    def _finish_conditioning(self) -> None:
        if self.cond_store_date is not None:
            self.stored_date = self.cond_store_date
        self.cond_profile = None
        self.cond_store_date = None
        self.output = False
        self.heater = False  # observed: HV and heater are both off at the end

    def _faults(self) -> set[int]:
        return self.latched & FAULT_CODES

    def codes(self, extra: tuple[int, ...] = ()) -> str:
        c = set(extra) | self.latched
        if not self.cfg.interlocks_closed:
            c |= {8, 9}
        if not self.date_loaded:
            c.add(31)
        if self.stab_pending:
            c.add(11)
        if self._preheating():
            c.add(28)
        if self.cond_profile is not None:
            c.add(29)
        return ",".join(str(x) for x in sorted(c)) or "0"

    _JITTER = (0, 1, 0, -1, 1, 0, -1, 0)

    def _jitter(self) -> int:
        if not self.cfg.readback_jitter:
            return 0
        self._jitter_i += 1
        return self._JITTER[self._jitter_i % len(self._JITTER)]

    def anode_v(self) -> int:
        self._advance_av()
        return int(self.av_kv * 1000) + 4 * self._jitter()

    def tube_current_tenth_ua(self) -> int:
        step = self._cond_step()
        if step is not None:
            return int(step[2] / step[1] * 1000 * 10)
        self._advance_av()
        av = self.av_kv  # true voltage: the readback jitter is independent
        if self.output and 15 <= av < 0.98 * self.applied_kv:  # ramping: current follows
            ua = self.applied_w / self.applied_kv * 1000 * av / self.applied_kv
            return int(min(ua, self.cfg.max_current_ua) * 10)
        if not self.output or av < 15 or self._preheating():
            return 34
        # power-regulated at the setpoint: I = P / V(set)
        ua = min(self.applied_w / self.applied_kv * 1000, self.cfg.max_current_ua)
        return round(ua * 10) + self._jitter()

    # --- external controls (for tests) ---------------------------------- #

    def inject_fault(self, code: int) -> None:
        """Latch a hardware fault: switches HV and heater off.

        A running conditioning is stopped; the date stays loaded (observed
        with a G3 fault on firmware 7.6.1).
        """
        self.latched.add(code)
        self.output = False
        self.heater = False
        self.cond_profile = None
        self.cond_store_date = None
        self.cold_conditioning = False

    # --- command handling ------------------------------------------------ #

    def handle(self, frame: str) -> str | None:
        """Answer one frame (text between ``<`` and ``>``); None = no reply."""
        self._tick()
        self.last_command = self._now()
        self.log.append(frame)
        name, sep, arg_text = frame.partition(":")
        arg = arg_text if sep else None
        ok = f"<[ERR:{self.codes()}]>"

        def err(*codes: int) -> str:
            return f"<[ERR:{self.codes(codes)}]>"

        def val(body: str) -> str:
            return f"<{body}[ERR:{self.codes()}]>"

        getters: dict[str, Callable[[], str]] = {
            "GFV": lambda: f"FV:{self.cfg.firmware}",
            "GPN": lambda: f"PN:{self.cfg.part_number}",
            "GSN": lambda: f"SN:{self.cfg.serial_number}",
            "GTN": lambda: f"TN:{self.cfg.tube_number}",
            "GDC": lambda: f"DC:{self.cfg.date_code}",
            "GOT": lambda: "OT:24045:58:24",
            "GXOC": lambda: "TC:38",
            "GWD": lambda: f"WDT:{self.watchdog}",
            "GDATE": lambda: (
                f"TC Date:{self.stored_date.day}:{self.stored_date.month}:{self.stored_date.year}"
            ),
            "GAVM": lambda: f"AV:{self.anode_v()}",
            "GTCM": lambda: f"TC:{self.tube_current_tenth_ua()}",
            "GHVM": lambda: f"HV:{5442 if self.heater else 0}",
            "GHCM": lambda: f"HC:{282 if self.heater else 0}",
            "GG1V": lambda: f"G1V:{990 if self.heater else 0}",
            "GG1C": lambda: f"G1C:{4 if self.heater else 0}",
            "GG2V": lambda: f"G2V:{297 if self.output else 1}",
            "GG2C": lambda: f"G2C:{32 if self.output else 1}",
            "GG3V": lambda: f"G3V:{283 if self.output else 1}",
            "GG3C": lambda: f"G3C:{34 if self.output else 5}",
            "GSTAT": self._status_body,
        }
        if name in getters:  # getters ignore arguments (GSTAT:1 works)
            return val(getters[name]())
        if name == "GTMP":
            if arg is None:
                return err(1)
            n = _atoi(arg)
            if n == 1:
                return val(f"TMP1:{self.cfg.psu_temperature_c}")
            if n == 2:
                return val(f"TMP2:{self.cfg.oil_temperature_c}")
            return val("TMP")
        if name.startswith("CLERR"):  # firmware matches loosely: CLERRX works
            self.latched.clear()
            return ok
        if name == "GRPT":
            return _GRPT.format(
                serial=self.cfg.serial_number,
                date_code=self.cfg.date_code,
                tube=self.cfg.tube_number,
                firmware=self.cfg.firmware,
                d=self.stored_date,
            ).replace("\n", "\r\n")
        if name == "EBLM":
            raise RuntimeError("EBLM reached the simulator - this would brick a real unit")
        if name == "UPDT":
            if not self.output:
                return err(1)
            self._advance_av()
            self.applied_kv, self.applied_w = self.sav / 1000, self.spwr / 10
            return ok
        if arg is None:
            return err(1)
        n = _atoi(arg)
        if name == "SAV":
            if n is None or not 20000 <= n <= int(self.cfg.max_kv * 1000):
                return err(3)
            if self._over_current(n, self.spwr):  # checked against the stored power
                return err(4)
            self.sav = n
            return ok
        if name == "SPWR":
            n = 0 if n is None else n  # garbage is silently accepted as 0
            if not 0 <= n <= int(self.cfg.max_power_w * 10):
                return err(5)
            if self._over_current(self.sav, n):
                return err(4)
            self.spwr = n
            return ok
        if name == "SWD":
            n = 0 if n is None else n  # SWD:abc disables the watchdog
            if not (n == 0 or 10 <= n <= 600):
                return err(2)
            self.watchdog = n
            return ok
        if name == "STCP":
            if n is None or not 1 <= n <= 3:
                return err(2)
            self.profile = n
            return ok
        if name == "SDATE":
            return self._sdate(arg)
        if name in ("EH", "EP", "ETC"):
            if n is None:
                n = 0
            if n not in (0, 1):
                return None if name in ("EH", "EP") else ok  # EH:2 -> no reply
            handler = {"EH": self._eh, "EP": self._ep, "ETC": self._etc}[name]
            return handler(bool(n))
        return err(1)

    def _over_current(self, sav: int, spwr: int) -> bool:
        return sav > 0 and spwr * 100 / sav * 1000 > self.cfg.max_current_ua * 1.0001

    def _status_body(self) -> str:
        ht_i = av_i = int(not self.cfg.interlocks_closed)
        step = self._cond_step()
        av, tc = self.anode_v(), self.tube_current_tenth_ua()
        if step is not None and self.cond_profile is not None:
            _, kv, w, el = step
            m, s = divmod(int(el), 60)
            return (
                f"STATUS:{ht_i},{av_i},1,1,1,{self.cond_profile},{round(kv * 1000)},"
                f"{round(w * 10)},{m}:{s},{av},{tc}"
            )
        return f"STATUS:{ht_i},{av_i},{int(self.heater)},{int(self.output)},0,{av},{tc}"

    def _sdate(self, arg: str) -> str:
        parts = [_atoi(p) or 0 for p in arg.split(",")]
        try:
            d = date(parts[2], parts[1], parts[0])
        except (ValueError, IndexError):
            d = date.min
        ok = None
        if d < self.stored_date:
            # observed on 7.6.1: accepted, date unchanged, profile 3 starts
            self._start_conditioning(3, None)
        else:
            days = (d - self.stored_date).days
            if days > 7:
                profile = 1 if days <= 30 else 2 if days <= 90 else 3
                self._start_conditioning(profile, d)
            else:
                self.stored_date = d
                self.date_loaded = True
        ok = f"<[ERR:{self.codes()}]>"
        return ok

    def _eh(self, on: bool) -> str:
        if on and not self.heater:
            self.heater = True
            self.t_heater = self._now()
            self.stab_pending = True
        if not on:
            self.heater = False
            self.output = False
            if self.cond_profile is not None:  # observed: aborts, 31 returns
                self.cond_profile = None
                self.date_loaded = False
        return f"<[ERR:{self.codes()}]>"

    def _ep(self, on: bool) -> str:
        if not on:
            self.output = False
            return f"<[ERR:{self.codes()}]>"
        if not self.heater:
            return f"<[ERR:{self.codes((6,))}]>"
        reply = f"<[ERR:{self.codes()}]>"  # observed: still shows 33 it is clearing
        if (
            self.date_loaded
            and not self.stab_pending
            and self.cfg.interlocks_closed
            and not self._faults()
            and self.cond_profile is None
        ):
            if not self.output:
                self.t_output = self._now()
                self._advance_av()
            self.output = True
            self.latched.discard(33)
            self.applied_kv, self.applied_w = self.sav / 1000, self.spwr / 10
        return reply

    def _etc(self, on: bool) -> str:
        if on:
            if self.output:  # observed: error 1 (manual: 2)
                return f"<[ERR:{self.codes((1,))}]>"
            self._start_conditioning(self.profile, None)
        elif self.cond_profile is not None:
            self.cond_profile = None
            self.output = False
        return f"<[ERR:{self.codes()}]>"


class SimSerial:
    """Serial-port stand-in wrapping a :class:`SimulatedMicrobox`.

    Framing follows the real unit: ``<`` (re)starts a frame, ``>`` ends it,
    bytes outside frames are ignored, and when several frames complete in
    one write only the last one is answered.
    """

    def __init__(self, config: SimConfig | SimulatedMicrobox | None = None) -> None:
        if isinstance(config, SimulatedMicrobox):
            self.device = config
        else:
            self.device = SimulatedMicrobox(config)
        self._frame: str | None = None
        self._out = bytearray()
        self._ready_at = 0.0
        self._lock = threading.Lock()
        self.is_open = True
        self.timeout = 0.02

    @property
    def in_waiting(self) -> int:
        with self._lock:
            return len(self._out) if time.monotonic() >= self._ready_at else 0

    def write(self, data: bytes, /) -> int:
        done: list[str] = []
        for ch in data.decode("latin-1"):
            if ch == "<":
                self._frame = ""
            elif ch == ">":
                if self._frame is not None:
                    done.append(self._frame)
                self._frame = None
            elif self._frame is not None:
                self._frame += ch
        if done:
            reply = self.device.handle(done[-1])
            if reply is not None:
                with self._lock:
                    self._out += (reply + "\r\n").encode("latin-1")
                    self._ready_at = time.monotonic() + self.device.cfg.latency_s
        return len(data)

    def read(self, size: int = 1) -> bytes:
        if not self.in_waiting:
            time.sleep(self.timeout)
            if not self.in_waiting:
                return b""
        with self._lock:
            out = bytes(self._out[:size])
            del self._out[:size]
            return out

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False
