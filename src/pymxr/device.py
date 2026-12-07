"""The :class:`Microbox` driver."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
import weakref
from collections.abc import Callable
from datetime import date, datetime, timedelta
from types import TracebackType
from typing import Self

from . import protocol as p
from .errors import (
    CurrentLimitError,
    DateError,
    HardwareFaultError,
    InterlockOpenError,
    InvalidCommandError,
    MicroboxError,
    SetpointError,
    XrayTimeoutError,
    rejection_for,
)
from .models import ErrorReport, Snapshot, Stability, Status
from .monitor import KeepAlive
from .transport import SerialLike, Transport, open_serial

log = logging.getLogger("pymxr")

#: Loading a date more than this many days after the stored one starts a
#: conditioning run (manual section 4.5.3).
CONDITIONING_IDLE_DAYS = 7

#: ``progress(phase, status)`` callback for the blocking helpers. Phases:
#: ``"heater"``, ``"date"``, ``"conditioning"``, ``"preheat"``, ``"ramping"``,
#: ``"settling"`` (at the setpoint, waiting for it to be stable), ``"ready"``.
ProgressCallback = Callable[[str, Status], None]


def _safe_shutdown(transport: Transport, stop: threading.Event) -> None:
    """X-rays off and port closed; used by close() and the GC finalizer."""
    stop.set()
    if transport.closed:
        return
    for cmd in ("EP", "EH"):
        try:
            transport.query(cmd, 0)
        except Exception as e:  # keep going: the next command may still work
            log.error("failed to send %s:0 while closing: %s", cmd, e)
    transport.close()


class Microbox:
    """Driver for an MXR Microbox integrated X-ray source.

    Opening the device (the constructor) by default:

    1. reads the status,
    2. sets the communication watchdog to ``watchdog`` seconds if it differs
       (firmware >= 7.5.4; the value is stored in non-volatile memory),
    3. loads today's date if the unit asks for it (error 31) and doing so
       does not start a conditioning run: never a date earlier than the
       stored one, and not when the tube was idle for more than 7 days (that
       is left to :meth:`xray_on` / :meth:`run_conditioning`, which warm up
       the heater first),
    4. starts a keep-alive thread that reads every monitor each
       ``keepalive_interval`` seconds (see :attr:`last_snapshot`).

    Closing it - explicitly, via ``with``, or when it is garbage collected or
    the interpreter exits - sends ``EP:0`` and ``EH:0`` (X-rays and heater off).

    Note:
        The keep-alive thread also feeds the device watchdog. If your program
        hangs while the thread keeps running, the watchdog will *not* switch
        the X-rays off. Pass ``keepalive=False`` if you want the watchdog to
        guard your own control loop; you must then send a command at least
        every ``watchdog`` seconds.

    Args:
        port: Port name (``"COM3"``, ``"/dev/ttyUSB0"``), pyserial URL, an
            open serial-like object (e.g. :class:`pymxr.sim.SimSerial`) or a
            :class:`~pymxr.transport.Transport`.
        watchdog: Watchdog timeout in seconds to configure (0 disables it,
            None leaves it unchanged).
        load_date: Load today's date on connect if required.
        keepalive: Run the keep-alive/monitor thread.
        keepalive_interval: Seconds between two keep-alive readings. One
            reading takes ~3 s on real hardware (13 commands at ~240 ms).
        on_snapshot: Called from the keep-alive thread with every snapshot.
        min_kv: Lowest allowed anode voltage in kV (client-side limit).
        max_kv: Highest allowed anode voltage in kV (client-side limit).
        max_power_w: Highest allowed power in W (client-side limit).
        max_current_ua: Highest allowed tube current (W / kV) in µA.
        timeout: Reply timeout per command in seconds.
        stability: When the source counts as stable at its setpoint, used by
            :meth:`xray_on` and the setters. See :class:`~pymxr.Stability`.
        today: Function returning today's date (for tests).
    """

    def __init__(
        self,
        port: str | SerialLike | Transport,
        *,
        watchdog: float | None = 60.0,
        load_date: bool = True,
        keepalive: bool = True,
        keepalive_interval: float = 5.0,
        on_snapshot: Callable[[Snapshot], None] | None = None,
        min_kv: float = 20.0,
        max_kv: float = 100.0,
        max_power_w: float = 15.0,
        max_current_ua: float = 375.0,
        timeout: float = 1.0,
        stability: Stability | None = None,
        today: Callable[[], date] = date.today,
    ) -> None:
        if not 20.0 <= min_kv <= max_kv <= 100.0:
            raise ValueError("need 20 <= min_kv <= max_kv <= 100")
        if not 0 < max_power_w <= 15.0 or not 0 < max_current_ua <= 375.0:
            raise ValueError("power/current limits exceed the Microbox rating")
        self.min_kv = min_kv
        self.max_kv = max_kv
        self.max_power_w = max_power_w
        self.max_current_ua = max_current_ua
        self.stability = stability or Stability()
        self._today = today
        self._setpoint: tuple[float | None, float | None] = (None, None)
        self._snapshot: Snapshot | None = None
        self._snapshot_lock = threading.Lock()
        self._on_snapshot = on_snapshot
        self._stop = threading.Event()
        self._keepalive: KeepAlive | None = None

        if isinstance(port, Transport):
            self._transport = port
        elif isinstance(port, str):
            self._transport = Transport(open_serial(port), timeout=timeout)
        else:
            self._transport = Transport(port, timeout=timeout)
        self._finalizer = weakref.finalize(self, _safe_shutdown, self._transport, self._stop)

        try:
            self._connect(watchdog, load_date)
        except BaseException:
            self.close()
            raise
        if keepalive:
            self._keepalive = KeepAlive(self, keepalive_interval, self._stop)
            self._keepalive.start()

    def _connect(self, watchdog: float | None, load_date: bool) -> None:
        st = self.status()
        log.info("connected: firmware %s, status %s", self.firmware_version(), st)
        if watchdog is not None:
            try:
                current = self.watchdog()
            except InvalidCommandError:
                log.warning("firmware has no watchdog (needs >= 7.5.4); not configured")
            else:
                if abs(current - watchdog) > 0.05:
                    log.info("watchdog %.1f s -> %.1f s", current, watchdog)
                    self.set_watchdog(watchdog)
        if load_date and st.date_required:
            stored, today = self.conditioning_date(), self._today()
            if (today - stored).days > CONDITIONING_IDLE_DAYS:
                log.warning(
                    "date not loaded: the tube was idle since %s, so SDATE would start "
                    "conditioning; xray_on() or run_conditioning() will do it",
                    stored,
                )
            else:
                self.load_date(today)

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #

    def close(self) -> None:
        """Stop the keep-alive thread, switch X-rays and heater off, close the port."""
        self._stop.set()
        ka = self._keepalive
        if ka is not None and ka is not threading.current_thread():
            ka.join(timeout=10)
        self._finalizer()

    @property
    def closed(self) -> bool:
        return self._transport.closed

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # raw access
    # ------------------------------------------------------------------ #

    def query(self, command: str, arg: str | int | None = None) -> p.Reply:
        """Send any command (except EBLM) and return the parsed reply.

        Raises a :class:`~pymxr.errors.CommandRejected` subclass when the
        reply contains a rejection code (1-7, 30).
        """
        raw = self._transport.query(command, arg)
        reply = p.parse_reply(raw)
        shown = command if arg is None else f"{command}:{arg}"
        exc = rejection_for(shown, reply.codes, raw.strip())
        if exc is not None:
            raise exc
        return reply

    # ------------------------------------------------------------------ #
    # status and monitors
    # ------------------------------------------------------------------ #

    def status(self) -> Status:
        """Interlocks, enable states, anode voltage, tube current and codes."""
        return p.parse_status(self.query("GSTAT"))

    def anode_voltage(self) -> float:
        """Measured anode voltage in kV."""
        return p.parse_int(self.query("GAVM"), "AV") / 1000

    def tube_current(self) -> float:
        """Measured tube current in µA."""
        return p.parse_int(self.query("GTCM"), "TC") / 10

    def heater_voltage(self) -> float:
        """Heater voltage in V."""
        return p.parse_int(self.query("GHVM"), "HV") / 1000

    def heater_current(self) -> float:
        """Heater current in mA."""
        return float(p.parse_int(self.query("GHCM"), "HC"))

    def grid_voltage(self, grid: int) -> float:
        """Grid 1, 2 or 3 voltage in V."""
        if grid not in (1, 2, 3):
            raise ValueError("grid must be 1, 2 or 3")
        raw = p.parse_int(self.query(f"GG{grid}V"), f"G{grid}V")
        return raw / 100 if grid == 1 else float(raw)  # G1 is in 10 mV units

    def grid_current(self, grid: int) -> float:
        """Grid 1, 2 or 3 current in µA."""
        if grid not in (1, 2, 3):
            raise ValueError("grid must be 1, 2 or 3")
        return float(p.parse_int(self.query(f"GG{grid}C"), f"G{grid}C"))

    def temperature(self, sensor: int) -> float:
        """Temperature in °C of sensor 1 (power supply) or 2 (oil)."""
        if sensor not in (1, 2):
            raise ValueError("sensor must be 1 (power supply) or 2 (oil)")
        return float(p.parse_int(self.query("GTMP", sensor), f"TMP{sensor}"))

    def snapshot(self) -> Snapshot:
        """Read the status and every monitor (~3 s on real hardware)."""
        errors: list[str] = []

        def read[T](name: str, fn: Callable[[], T]) -> T | None:
            try:
                return fn()
            except MicroboxError as e:
                errors.append(f"{name}: {e}")
                return None

        return Snapshot(
            time=datetime.now().astimezone(),
            status=read("status", self.status),
            anode_voltage_kv=read("anode_voltage", self.anode_voltage),
            tube_current_ua=read("tube_current", self.tube_current),
            heater_voltage_v=read("heater_voltage", self.heater_voltage),
            heater_current_ma=read("heater_current", self.heater_current),
            grid1_voltage_v=read("grid1_voltage", lambda: self.grid_voltage(1)),
            grid1_current_ua=read("grid1_current", lambda: self.grid_current(1)),
            grid2_voltage_v=read("grid2_voltage", lambda: self.grid_voltage(2)),
            grid2_current_ua=read("grid2_current", lambda: self.grid_current(2)),
            grid3_voltage_v=read("grid3_voltage", lambda: self.grid_voltage(3)),
            grid3_current_ua=read("grid3_current", lambda: self.grid_current(3)),
            psu_temperature_c=read("psu_temperature", lambda: self.temperature(1)),
            oil_temperature_c=read("oil_temperature", lambda: self.temperature(2)),
            errors=tuple(errors),
        )

    @property
    def last_snapshot(self) -> Snapshot | None:
        """Most recent keep-alive reading (None before the first one)."""
        with self._snapshot_lock:
            return self._snapshot

    def _store_snapshot(self, snap: Snapshot) -> None:
        with self._snapshot_lock:
            self._snapshot = snap
        if self._on_snapshot is not None:
            self._on_snapshot(snap)

    # ------------------------------------------------------------------ #
    # identification
    # ------------------------------------------------------------------ #

    def firmware_version(self) -> str:
        return p.value_text(self.query("GFV"), "FV")

    def part_number(self) -> str:
        return p.value_text(self.query("GPN"), "PN")

    def serial_number(self) -> str:
        return p.value_text(self.query("GSN"), "SN")

    def tube_number(self) -> str:
        return p.value_text(self.query("GTN"), "TN")

    def date_code(self) -> str:
        """Manufacturing date code (``YYWW``)."""
        return p.value_text(self.query("GDC"), "DC")

    def operating_time(self) -> timedelta:
        """Cumulative operating time of the power supply."""
        return p.parse_hms(p.value_text(self.query("GOT"), "OT"))

    def idle_hours(self) -> int:
        """Hours powered on without generating HV (GXOC)."""
        return p.parse_int(self.query("GXOC"), "TC")

    def error_report(self) -> ErrorReport:
        """Read and parse the multi-line error report (GRPT, ~2 s)."""
        raw = self._transport.query("GRPT", timeout=30.0, end_marker="Err Rep Comp")
        return p.parse_error_report(raw)

    def clear_errors(self) -> None:
        """Clear latched faults and the watchdog flag (CLERR)."""
        self.query("CLERR")

    # ------------------------------------------------------------------ #
    # watchdog and date
    # ------------------------------------------------------------------ #

    def watchdog(self) -> float:
        """Configured watchdog timeout in seconds (0 = disabled)."""
        return p.parse_int(self.query("GWD"), "WDT", "WD") / 10

    def set_watchdog(self, seconds: float) -> None:
        """Set the watchdog: 0 (disabled) or 1-60 s in 0.1 s steps (non-volatile)."""
        tenths = round(seconds * 10)
        if not (tenths == 0 or 10 <= tenths <= 600):
            raise SetpointError("watchdog must be 0 or between 1 and 60 s")
        self.query("SWD", tenths)

    def conditioning_date(self) -> date:
        """Stored tube conditioning (last operation) date."""
        return p.parse_date(self.query("GDATE"))

    def load_date(self, day: date | None = None, *, allow_earlier: bool = False) -> None:
        """Send the current date (SDATE), which clears error 31.

        If the tube was idle long enough, this starts a conditioning run
        (see :meth:`wait_conditioning`).

        Raises:
            DateError: ``day`` is earlier than the stored date. On firmware
                7.6.1 an earlier date is not rejected but starts a profile-3
                (~75 min) conditioning run; pass ``allow_earlier=True`` if
                that is really what you want.
        """
        day = day or self._today()
        stored = self.conditioning_date()
        if day < stored and not allow_earlier:
            raise DateError(
                f"date {day} is earlier than the stored date {stored}; "
                "check the computer clock (sending it would start conditioning)"
            )
        self.query("SDATE", p.format_date(day))

    # ------------------------------------------------------------------ #
    # setpoints and enables
    # ------------------------------------------------------------------ #

    def _check(self, kv: float | None, watts: float | None) -> None:
        if kv is not None and not self.min_kv <= kv <= self.max_kv:
            raise SetpointError(f"{kv} kV outside {self.min_kv}-{self.max_kv} kV")
        if watts is not None and not 0 <= watts <= self.max_power_w:
            raise SetpointError(f"{watts} W outside 0-{self.max_power_w} W")
        if kv is not None and watts is not None and watts / kv * 1000 > self.max_current_ua + 1e-9:
            raise SetpointError(
                f"{watts} W at {kv} kV needs {watts / kv * 1000:.0f} µA "
                f"(limit {self.max_current_ua:.0f} µA)"
            )

    def _apply(
        self,
        kv: float,
        watts: float,
        wait: bool,
        timeout: float,
        poll: float,
        progress: ProgressCallback | None,
        stability: Stability | None,
    ) -> Status | None:
        """UPDT if HV is on, then optionally wait until stable at (kv, watts)."""
        if not self.status().output_enabled:
            return None
        self.query("UPDT")
        if not wait:
            return None
        deadline = time.monotonic() + timeout

        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise XrayTimeoutError(f"{kv} kV / {watts} W not stable within {timeout} s")
            return left

        return self._wait_stable(
            kv, watts, remaining, poll, self._teller("set", progress), stability
        )

    def set(
        self,
        kv: float,
        watts: float,
        *,
        wait: bool = True,
        timeout: float = 60.0,
        poll: float = 0.5,
        progress: ProgressCallback | None = None,
        stability: Stability | None = None,
    ) -> Status | None:
        """Set anode voltage (kV) and power (W).

        While HV is off, the values are only stored and used by the next
        :meth:`xray_on`; this returns None at once. While HV is on, they are
        applied (UPDT), and with ``wait`` (the default) this blocks until the
        source is stable at the new setpoint (see :class:`~pymxr.Stability`)
        and returns that status. With the default stability settings that
        takes about 7-10 s, and up to about 15 s above 80 kV.

        The firmware checks the current limit on every setter against the
        *other* stored setpoint (e.g. ``SAV:20000`` is rejected with error 4
        while 15 W is stored), so if SAV is rejected for that reason the
        power is sent first.

        Args:
            kv: Anode voltage in kV.
            watts: Tube power in W (0.1 W resolution).
            wait: Block until stable (only while HV is on).
            timeout: Seconds to wait for stability.
            poll: Seconds between two readings (one reading itself takes about 0.25 s).
            progress: Called with ``("ramping" | "settling" | "ready", status)``.
            stability: Override the device's :attr:`stability` for this call.

        Raises:
            SetpointError: Values outside the configured limits.
            XrayTimeoutError: Not stable within ``timeout``. HV stays on.
            HardwareFaultError: A fault occurred while waiting.
            MicroboxError: HV switched off while waiting.
        """
        self._check(kv, watts)
        try:
            self.query("SAV", round(kv * 1000))
        except CurrentLimitError:
            self.query("SPWR", round(watts * 10))
            self.query("SAV", round(kv * 1000))
        else:
            self.query("SPWR", round(watts * 10))
        self._setpoint = (kv, watts)
        return self._apply(kv, watts, wait, timeout, poll, progress, stability)

    def _known_setpoint(self) -> tuple[float, float]:
        kv, watts = self._setpoint
        if kv is None or watts is None:
            raise SetpointError("the other setpoint is unknown - use set(kv, watts) once first")
        return kv, watts

    def set_voltage(
        self,
        kv: float,
        *,
        wait: bool = True,
        timeout: float = 60.0,
        poll: float = 0.5,
        progress: ProgressCallback | None = None,
        stability: Stability | None = None,
    ) -> Status | None:
        """Set the anode voltage in kV, keeping the power. Same behaviour as :meth:`set`."""
        _, watts = self._known_setpoint()
        self._check(kv, watts)
        self.query("SAV", round(kv * 1000))
        self._setpoint = (kv, watts)
        return self._apply(kv, watts, wait, timeout, poll, progress, stability)

    def set_power(
        self,
        watts: float,
        *,
        wait: bool = True,
        timeout: float = 60.0,
        poll: float = 0.5,
        progress: ProgressCallback | None = None,
        stability: Stability | None = None,
    ) -> Status | None:
        """Set the tube power in W, keeping the voltage. Same behaviour as :meth:`set`."""
        kv, _ = self._known_setpoint()
        self._check(kv, watts)
        self.query("SPWR", round(watts * 10))
        self._setpoint = (kv, watts)
        return self._apply(kv, watts, wait, timeout, poll, progress, stability)

    def wait_stable(
        self,
        *,
        timeout: float = 60.0,
        poll: float = 0.5,
        progress: ProgressCallback | None = None,
        stability: Stability | None = None,
    ) -> Status:
        """Block until the source is stable at the current setpoint (HV must be on)."""
        kv, watts = self._known_setpoint()
        deadline = time.monotonic() + timeout

        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise XrayTimeoutError(f"{kv} kV / {watts} W not stable within {timeout} s")
            return left

        return self._wait_stable(
            kv, watts, remaining, poll, self._teller("wait_stable", progress), stability
        )

    def update(self) -> None:
        """Apply new setpoints while HV is on (UPDT). Rejected while HV is off."""
        self.query("UPDT")

    def enable_heater(self, on: bool = True) -> None:
        """EH. Switching the heater off also switches HV off and aborts conditioning."""
        self.query("EH", int(on))

    def enable_output(self, on: bool = True) -> None:
        """EP. Check :meth:`status` - the device may stay off (heater stabilising, no date)."""
        self.query("EP", int(on))

    def select_conditioning_profile(self, profile: int) -> None:
        """STCP: profile 1 (7-30 days idle), 2 (30-90 days) or 3 (> 90 days)."""
        if profile not in (1, 2, 3):
            raise SetpointError("profile must be 1, 2 or 3")
        self.query("STCP", profile)

    def enable_conditioning(self, on: bool = True) -> None:
        """ETC: start/stop a conditioning run (HV must be off to start)."""
        self.query("ETC", int(on))

    # ------------------------------------------------------------------ #
    # high level
    # ------------------------------------------------------------------ #

    def xray_off(self) -> None:
        """EP:0 then EH:0; both are attempted even if one fails."""
        first: BaseException | None = None
        for cmd in ("EP", "EH"):
            try:
                self.query(cmd, 0)
            except MicroboxError as e:
                log.error("%s:0 failed: %s", cmd, e)
                first = first or e
        if first is not None:
            raise first

    def _ensure_safe(self, st: Status) -> None:
        if st.faults:
            raise HardwareFaultError(st.faults)
        if not st.interlocks_closed:
            raise InterlockOpenError(f"interlock open (codes {sorted(st.codes)})")

    def xray_on(
        self,
        kv: float,
        watts: float,
        *,
        timeout: float = 900.0,
        poll: float = 0.5,
        progress: ProgressCallback | None = None,
        auto_condition: bool = True,
        stability: Stability | None = None,
    ) -> Status:
        """Switch X-rays on and block until the setpoint is reached.

        Steps:

        1. clear a watchdog flag (error 33),
        2. switch the heater on and wait until it has stabilised (error 11
           gone, ~15 s) - before anything can start a conditioning run,
        3. load the date if needed; after a long idle period this starts a
           conditioning run,
        4. if the unit requires conditioning (error 32) and
           ``auto_condition`` is set, start it; wait for a running one,
        5. set kV/W, send EP:1 (retried while the heater stabilises),
        6. wait through preheat and ramp-up until the source is stable at
           the setpoint (see :class:`~pymxr.Stability`; by default 3 matching
           readings, then 3 s more: about 8 s after EP:1, up to about 15 s
           above 80 kV).

        On any error or timeout, X-rays and heater are switched off before
        the exception propagates.

        Raises:
            SetpointError: kV/W outside the configured limits.
            HardwareFaultError: A latched fault is (or becomes) active.
            InterlockOpenError: An interlock is open.
            DateError: The date could not be loaded safely.
            XrayTimeoutError: The setpoint was not reached within ``timeout``.
            CommunicationError: The device did not answer properly.
        """
        self._check(kv, watts)
        deadline = time.monotonic() + timeout

        tell = self._teller("xray_on", progress)

        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise XrayTimeoutError(f"{kv} kV / {watts} W not reached within {timeout} s")
            return left

        try:
            st = self.status()
            self._ensure_safe(st)
            if st.watchdog_tripped:
                self.clear_errors()
            if not st.conditioning_running:
                st = self._warm_up(remaining, poll, tell)
            if st.date_required:
                tell("date", st)
                self.load_date()
                st = self.status()
            if st.conditioning_required and not st.conditioning_running and auto_condition:
                self.enable_conditioning(True)
                st = self.status()
            if st.conditioning_running:
                self.wait_conditioning(timeout=remaining(), poll=poll, progress=progress)
                self.enable_heater(True)

            self.set(kv, watts, wait=False)
            while True:
                st = self.status()
                self._ensure_safe(st)
                if st.output_enabled:
                    break
                self.enable_output(True)
                st = self.status()
                if st.output_enabled:
                    break
                tell("heater", st)
                time.sleep(min(poll, remaining()))

            return self._wait_stable(kv, watts, remaining, poll, tell, stability)
        except BaseException:
            with contextlib.suppress(MicroboxError):
                self.xray_off()
            raise

    def _warm_up(
        self,
        remaining: Callable[[], float],
        poll: float,
        tell: Callable[[str, Status], None],
    ) -> Status:
        """EH:1 and wait until the heater has stabilised (no error 11).

        Starting conditioning with a cold cathode was seen to end in a G3
        fault (27) after a few seconds: the tube cannot deliver the current.
        """
        self.enable_heater(True)
        while True:
            st = self.status()
            self._ensure_safe(st)
            if st.heater_enabled and not st.heater_stabilizing:
                return st
            if not st.heater_enabled:
                self.enable_heater(True)
            tell("heater", st)
            time.sleep(min(poll, remaining()))

    def warm_up(self, *, timeout: float = 120.0, poll: float = 1.0) -> Status:
        """Switch the heater on (HV stays off) and wait until it has stabilised."""
        deadline = time.monotonic() + timeout

        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise XrayTimeoutError(f"heater not stabilised within {timeout} s")
            return left

        return self._warm_up(remaining, poll, lambda _ph, _st: None)

    @staticmethod
    def _teller(name: str, progress: ProgressCallback | None) -> Callable[[str, Status], None]:
        def tell(phase: str, st: Status) -> None:
            log.info(
                "%s: %s (%.3f kV, %.1f µA)", name, phase, st.anode_voltage_kv, st.tube_current_ua
            )
            if progress is not None:
                progress(phase, st)

        return tell

    @staticmethod
    def _near_setpoint(st: Status, kv: float, watts: float, stab: Stability) -> bool:
        if st.preheating or st.conditioning_running:
            return False
        if abs(st.anode_voltage_kv - kv) > stab.voltage_tolerance * kv:
            return False
        measured = st.anode_voltage_kv * st.tube_current_ua / 1000
        return abs(measured - watts) <= max(stab.power_tolerance * watts, 0.02)

    @staticmethod
    def _consistent(window: list[Status], stab: Stability) -> bool:
        av = [s.anode_voltage_kv * 1000 for s in window]
        tc = [s.tube_current_ua for s in window]
        return (
            max(av) - min(av) <= stab.max_voltage_spread_v + 1e-6
            and max(tc) - min(tc) <= stab.max_current_spread_ua + 1e-6
        )

    def _wait_stable(
        self,
        kv: float,
        watts: float,
        remaining: Callable[[], float],
        poll: float,
        tell: Callable[[str, Status], None],
        stability: Stability | None,
    ) -> Status:
        """Poll GSTAT until the source is stable at (kv, watts); see :class:`Stability`."""
        stab = stability or self.stability
        window: list[Status] = []  # consecutive good readings
        counted_at: float | None = None  # when the `readings`-th one arrived
        while True:
            st = self.status()
            self._ensure_safe(st)
            if not st.output_enabled:
                raise MicroboxError(f"HV switched off unexpectedly (codes {sorted(st.codes)})")
            now = time.monotonic()
            if self._near_setpoint(st, kv, watts, stab):
                window.append(st)
                if not self._consistent(window, stab):
                    window, counted_at = [st], None  # start counting again
            else:
                window, counted_at = [], None
            if len(window) >= stab.readings:
                if counted_at is None:
                    counted_at = now
                if now - counted_at >= stab.settle_s:
                    tell("ready", st)
                    return st
            if window:
                tell("settling", st)
            else:
                tell("preheat" if st.preheating else "ramping", st)
            time.sleep(min(poll, remaining()))

    def wait_conditioning(
        self,
        *,
        timeout: float = 100 * 60,
        poll: float = 2.0,
        progress: ProgressCallback | None = None,
    ) -> Status:
        """Block until a running tube conditioning cycle has finished.

        Never aborts the run. Raises XrayTimeoutError on timeout and
        HardwareFaultError / InterlockOpenError if one occurs.
        """
        deadline = time.monotonic() + timeout
        idle = 0
        while True:
            st = self.status()
            self._ensure_safe(st)
            if st.conditioning_running:
                idle = 0
                if progress is not None:
                    progress("conditioning", st)
                log.info("conditioning: %s", st.conditioning)
            else:
                idle += 1
                if idle >= 2:
                    return st
            if time.monotonic() > deadline:
                raise XrayTimeoutError(f"conditioning not finished within {timeout} s")
            time.sleep(poll)

    def run_conditioning(
        self,
        profile: int = 1,
        *,
        timeout: float = 100 * 60,
        poll: float = 2.0,
        progress: ProgressCallback | None = None,
    ) -> Status:
        """Run a full conditioning cycle of ``profile`` and wait for it.

        HV is switched off first (ETC is rejected while HV is on) and the
        heater is warmed up before the run starts. The heater must stay on
        during the run - ``EH:0`` aborts it. If loading the date starts a
        run by itself (tube idle > 7 days), that run is waited for instead.
        When the run completes, the unit switches HV *and* the heater off.

        Raises:
            HardwareFaultError: A fault occurred, e.g. G3 (27) if the tube
                could not deliver the current.
            MicroboxError: The run did not start.
            XrayTimeoutError: The run did not finish within ``timeout``.
        """
        deadline = time.monotonic() + timeout

        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise XrayTimeoutError(f"conditioning not finished within {timeout} s")
            return left

        def tell(phase: str, st: Status) -> None:
            if progress is not None:
                progress(phase, st)

        st = self.status()
        self._ensure_safe(st)
        if st.output_enabled:
            self.enable_output(False)
        if not st.conditioning_running:
            st = self._warm_up(remaining, poll, tell)
            if st.date_required:
                self.load_date()
                st = self.status()
        if not st.conditioning_running:
            self.select_conditioning_profile(profile)
            self.enable_conditioning(True)
            st = self.status()
            self._ensure_safe(st)
            if not st.conditioning_running:
                raise MicroboxError(f"conditioning did not start (codes {sorted(st.codes)})")
        return self.wait_conditioning(timeout=remaining(), poll=poll, progress=progress)
