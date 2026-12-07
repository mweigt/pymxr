"""Value objects returned by the driver (all in human units)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .errors import FAULT_CODES, ErrorCode


@dataclass(frozen=True, slots=True)
class ConditioningProgress:
    """Extra GSTAT fields while a tube conditioning run is active.

    On firmware 7.6.1 (confirmed with a full profile-1 run):

    - ``profile``: the manual calls this field "TS Step", but it holds the
      profile number and stays constant during the run.
    - ``voltage_kv`` / ``power_w``: setpoints of the *current* step
      (20/40/60/80/100 kV at 5/7.5/9/12/15 W).
    - ``elapsed``: time within the current step; it restarts at every step.
    """

    profile: int
    voltage_kv: float
    power_w: float
    elapsed: timedelta

    @property
    def step(self) -> int:
        """Current step, 1-5, derived from the step voltage (20 kV per step)."""
        return min(5, max(1, round(self.voltage_kv / 20)))


@dataclass(frozen=True, slots=True)
class Status:
    """Parsed ``<GSTAT>`` reply."""

    heater_interlock_open: bool
    hv_interlock_open: bool
    heater_enabled: bool
    output_enabled: bool
    conditioning_active: bool
    anode_voltage_kv: float
    tube_current_ua: float
    codes: frozenset[int]
    conditioning: ConditioningProgress | None = None

    @property
    def interlocks_closed(self) -> bool:
        return not (
            self.heater_interlock_open
            or self.hv_interlock_open
            or self.codes & {ErrorCode.HV_INTERLOCK_OPEN, ErrorCode.HEATER_INTERLOCK_OPEN}
        )

    @property
    def faults(self) -> frozenset[int]:
        """Latched hardware fault codes (empty if none)."""
        return self.codes & FAULT_CODES

    @property
    def date_required(self) -> bool:
        """Error 31: the date must be loaded (SDATE) before HV can be enabled."""
        return ErrorCode.LOAD_DATE in self.codes

    @property
    def heater_stabilizing(self) -> bool:
        """Heater on and error 11 active.

        Error 11 stays latched until a stabilisation completes, even with the
        heater off (seen for > 14 min after an aborted conditioning run), so
        it is only meaningful while the heater is enabled.
        """
        return self.heater_enabled and ErrorCode.HEATER_STABILIZING in self.codes

    @property
    def preheating(self) -> bool:
        return ErrorCode.PREHEAT in self.codes

    @property
    def conditioning_running(self) -> bool:
        return self.conditioning_active or ErrorCode.CONDITIONING in self.codes

    @property
    def conditioning_required(self) -> bool:
        return ErrorCode.CONDITIONING_REQUIRED in self.codes

    @property
    def watchdog_tripped(self) -> bool:
        return ErrorCode.WATCHDOG_TIMEOUT in self.codes


@dataclass(frozen=True, slots=True)
class Snapshot:
    """One reading of every monitor, taken by :meth:`Microbox.snapshot`.

    A field is ``None`` if reading it failed.
    """

    time: datetime
    status: Status | None
    anode_voltage_kv: float | None = None
    tube_current_ua: float | None = None
    heater_voltage_v: float | None = None
    heater_current_ma: float | None = None
    grid1_voltage_v: float | None = None
    grid1_current_ua: float | None = None
    grid2_voltage_v: float | None = None
    grid2_current_ua: float | None = None
    grid3_voltage_v: float | None = None
    grid3_current_ua: float | None = None
    psu_temperature_c: float | None = None
    oil_temperature_c: float | None = None
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ErrorReport:
    """Parsed ``<GRPT>`` output.

    ``header`` holds the identification/calibration section, ``errors`` maps
    each error name (``"OV"``, ``"UC"``, ...) to its data, or ``None`` when the
    device has no data for it.
    """

    lines: tuple[str, ...]
    header: dict[str, str] = field(default_factory=dict)
    errors: dict[str, dict[str, str] | None] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Stability:
    """When the source counts as *stable at its setpoint*.

    Used by :meth:`Microbox.xray_on` and the setters (``wait=True``). A reading
    is one GSTAT (anode voltage and tube current). The source is stable once

    1. ``readings`` consecutive readings are all near the setpoint
       (``voltage_tolerance``, ``power_tolerance``) and agree with each other
       (``max_voltage_spread_v``, ``max_current_spread_ua``), and
    2. every reading during the following ``settle_s`` seconds still meets
       the same conditions. Any reading that does not starts the count again.

    The defaults come from a real unit (firmware 7.6.1, ``tools/hw_check.py``).
    At a steady setpoint the voltage readback moves over up to 4 adjacent ADC
    values (one step is about 3.7 V, so the spread is up to 12 V, e.g. 99 963
    to 99 975 V at 100 kV). The current moves over at most 3 counts (0.2 µA).
    Neither was ever exceeded during 30 s holds at 30-100 kV. The voltage
    reads 0.03-0.3 % below the setpoint, and the power 0.02-0.35 % below.

    Setting both spreads to 0 requires identical readings. Three identical
    readings in a row occurred in 6-27 % of windows, but staying identical
    through ``settle_s`` is unlikely, so combine a spread of 0 with
    ``settle_s=0``.
    """

    readings: int = 3
    settle_s: float = 3.0
    voltage_tolerance: float = 0.005
    power_tolerance: float = 0.01
    max_voltage_spread_v: float = 12.0
    max_current_spread_ua: float = 0.2

    def __post_init__(self) -> None:
        if self.readings < 1 or self.settle_s < 0:
            raise ValueError("readings must be >= 1 and settle_s >= 0")
        if min(self.voltage_tolerance, self.power_tolerance) <= 0:
            raise ValueError("tolerances must be > 0")
        if min(self.max_voltage_spread_v, self.max_current_spread_ua) < 0:
            raise ValueError("spreads must be >= 0")
