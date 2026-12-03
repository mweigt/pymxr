"""Value objects returned by the driver (all in human units)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .errors import FAULT_CODES, ErrorCode


@dataclass(frozen=True, slots=True)
class ConditioningProgress:
    """Extra GSTAT fields while a tube conditioning run is active.

    The manual calls the first field "TS Step", but on firmware 7.6.1 it holds
    the profile number (the voltage/power fields match step 0 of the profile).
    """

    profile: int
    voltage_kv: float
    power_w: float
    elapsed: timedelta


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
