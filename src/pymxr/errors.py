"""Error codes reported by the Microbox and the exceptions raised by pymxr."""

from __future__ import annotations

from enum import IntEnum


class ErrorCode(IntEnum):
    """Codes from the ``[ERR:...]`` block of every reply (manual table 6)."""

    NONE = 0
    INVALID_COMMAND = 1
    EXCEED_MAX_VALUE = 2
    EXCEED_VOLTAGE = 3
    EXCEED_CURRENT = 4
    EXCEED_POWER = 5
    HEATER_DISABLED = 6
    SUPPLY_DISABLED = 7
    HV_INTERLOCK_OPEN = 8
    HEATER_INTERLOCK_OPEN = 9
    HEATER_STABILIZING = 11
    OVER_VOLTAGE = 12
    UNDER_VOLTAGE = 13
    OVER_CURRENT = 14
    UNDER_CURRENT = 15
    TEMPERATURE = 16
    ARC = 17
    HEATER_FAULT = 18
    I2C = 21
    INPUT_VOLTAGE = 23
    INPUT_CURRENT = 24
    G1 = 25
    G3 = 27
    PREHEAT = 28
    CONDITIONING = 29
    CONDITIONING_PROFILE = 30
    LOAD_DATE = 31
    CONDITIONING_REQUIRED = 32
    WATCHDOG_TIMEOUT = 33


#: Codes meaning "this command was not executed". Everything else in a reply
#: is device state (status codes are appended to every reply).
REJECTION_CODES: frozenset[int] = frozenset({1, 2, 3, 4, 5, 6, 7, 30})

#: Latched hardware faults; they disable HV and heater and need ``CLERR``.
FAULT_CODES: frozenset[int] = frozenset({12, 13, 14, 15, 16, 17, 18, 21, 23, 24, 25, 27})


def describe(code: int) -> str:
    """Human readable name of an error code (unknown codes are kept)."""
    try:
        return ErrorCode(code).name
    except ValueError:
        return f"UNKNOWN_{code}"


class MicroboxError(Exception):
    """Base class of all pymxr errors."""


class CommunicationError(MicroboxError):
    """The serial link misbehaved."""


class NoReplyError(CommunicationError):
    """The device did not answer at all."""


class ProtocolError(CommunicationError):
    """A reply could not be parsed."""


class SetpointError(MicroboxError, ValueError):
    """A value was refused by pymxr before it was sent to the device."""


class DateError(MicroboxError):
    """Loading the conditioning date is unsafe or failed."""


class CommandRejected(MicroboxError):
    """The device answered with a rejection code (1-7 or 30)."""

    code: int = -1

    def __init__(self, command: str, codes: frozenset[int], reply: str) -> None:
        self.command = command
        self.codes = codes
        self.reply = reply
        names = ", ".join(f"{c} {describe(c)}" for c in sorted(codes))
        super().__init__(f"{command} rejected: {names} (reply {reply!r})")


class InvalidCommandError(CommandRejected):
    code = 1


class InvalidValueError(CommandRejected):
    code = 2


class VoltageLimitError(CommandRejected):
    code = 3


class CurrentLimitError(CommandRejected):
    code = 4


class PowerLimitError(CommandRejected):
    code = 5


class HeaterDisabledError(CommandRejected):
    code = 6


class SupplyDisabledError(CommandRejected):
    code = 7


class ConditioningProfileError(CommandRejected):
    code = 30


_REJECTION_CLASSES: dict[int, type[CommandRejected]] = {
    cls.code: cls
    for cls in (
        InvalidCommandError,
        InvalidValueError,
        VoltageLimitError,
        CurrentLimitError,
        PowerLimitError,
        HeaterDisabledError,
        SupplyDisabledError,
        ConditioningProfileError,
    )
}


def rejection_for(command: str, codes: frozenset[int], reply: str) -> CommandRejected | None:
    """Return the exception for a rejected command, or None if it was accepted."""
    rejected = codes & REJECTION_CODES
    if not rejected:
        return None
    cls = _REJECTION_CLASSES.get(min(rejected), CommandRejected)
    return cls(command, codes, reply)


class HardwareFaultError(MicroboxError):
    """A latched hardware fault (codes 12-27) is active."""

    def __init__(self, codes: frozenset[int]) -> None:
        self.codes = codes
        names = ", ".join(f"{c} {describe(c)}" for c in sorted(codes))
        super().__init__(f"hardware fault: {names}")


class InterlockOpenError(MicroboxError):
    """An interlock is open, so HV cannot be enabled."""


class XrayTimeoutError(MicroboxError, TimeoutError):
    """The source did not reach the requested state in time."""
