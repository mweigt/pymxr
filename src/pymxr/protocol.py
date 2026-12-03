"""Encoding of commands and parsing of replies (no I/O).

The parsers follow what firmware 7.6.1 actually sends (see
``docs/probe-findings.md``) and stay lenient where the manual differs, e.g.
``[Err:`` vs ``[ERR:``, ``WD:`` vs ``WDT:``, ``PN:PS593`` vs ``PN:593``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from .errors import ProtocolError
from .models import ConditioningProgress, ErrorReport, Status

#: Never sent: puts the unit into a one-way bootloader mode.
FORBIDDEN_COMMANDS = frozenset({"EBLM"})

_ERR_RE = re.compile(r"\[\s*ERR\s*:\s*([^\]]*)\]", re.IGNORECASE)
_CMD_RE = re.compile(r"[A-Z][A-Z0-9]*")
_ARG_RE = re.compile(r"[0-9A-Za-z,.\-]*")


@dataclass(frozen=True, slots=True)
class Reply:
    """A raw reply split into body and error codes."""

    raw: str
    body: str
    codes: frozenset[int]


def encode(command: str, arg: str | int | None = None) -> bytes:
    """Build ``<CMD>`` / ``<CMD:arg>``.

    Raises ValueError for malformed or forbidden commands: the firmware matches
    command names loosely (``CLERRX`` runs ``CLERR``), so anything containing a
    forbidden name is refused, not just exact matches.
    """
    if not _CMD_RE.fullmatch(command):
        raise ValueError(f"invalid command name {command!r}")
    for bad in FORBIDDEN_COMMANDS:
        if bad in command:
            raise ValueError(f"refusing to send {bad}: it enters a one-way bootloader mode")
    if arg is None:
        return f"<{command}>".encode("ascii")
    text = str(arg)
    if not _ARG_RE.fullmatch(text):
        raise ValueError(f"invalid argument {text!r}")
    return f"<{command}:{text}>".encode("ascii")


def parse_codes(text: str) -> frozenset[int] | None:
    """Codes of the last ``[ERR:..]`` block, or None if there is none."""
    matches = list(_ERR_RE.finditer(text))
    if not matches:
        return None
    codes: set[int] = set()
    for part in matches[-1].group(1).split(","):
        part = part.strip()
        if part.isdigit():
            codes.add(int(part))
    codes.discard(0)
    return frozenset(codes)


def parse_reply(raw: str) -> Reply:
    """Split a single-line reply ``<BODY[ERR:a,b]>\\r\\n``."""
    codes = parse_codes(raw)
    if codes is None:
        raise ProtocolError(f"reply without error block: {raw!r}")
    line = raw.strip()
    if line.startswith("<"):
        line = line[1:]
    cut = line.find("[")
    body = line[:cut] if cut >= 0 else line
    return Reply(raw=raw, body=body.strip(), codes=codes)


def value_text(reply: Reply, *prefixes: str) -> str:
    """Text after ``PREFIX:``; accepts any of ``prefixes``."""
    head, sep, tail = reply.body.partition(":")
    if not sep or (prefixes and head.strip() not in prefixes):
        raise ProtocolError(f"expected {'/'.join(prefixes)}:..., got {reply.raw!r}")
    return tail.strip().rstrip(",").strip()


def parse_int(reply: Reply, *prefixes: str) -> int:
    text = value_text(reply, *prefixes)
    try:
        return int(text)
    except ValueError:
        raise ProtocolError(f"expected an integer in {reply.raw!r}") from None


def parse_hms(text: str) -> timedelta:
    """``H:M:S`` (hours may exceed 24) or ``M:S``."""
    parts = text.strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        raise ProtocolError(f"bad time {text!r}") from None
    if len(nums) == 3:
        return timedelta(hours=nums[0], minutes=nums[1], seconds=nums[2])
    if len(nums) == 2:
        return timedelta(minutes=nums[0], seconds=nums[1])
    raise ProtocolError(f"bad time {text!r}")


def parse_date(reply: Reply) -> date:
    """``TC Date:D:M:YYYY`` (separators ``:`` or ``,``)."""
    m = re.search(r"(\d{1,2})\s*[:,]\s*(\d{1,2})\s*[:,]\s*(\d{4})", reply.body)
    if not m:
        raise ProtocolError(f"bad date reply {reply.raw!r}")
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        raise ProtocolError(f"bad date reply {reply.raw!r}") from None


def format_date(d: date) -> str:
    """SDATE argument: ``D,M,YYYY`` (the manual's own form, no leading zeros)."""
    return f"{d.day},{d.month},{d.year}"


def parse_status(reply: Reply) -> Status:
    """Parse a GSTAT reply (7 fields, or 11 while conditioning)."""
    text = value_text(reply, "STATUS")
    fields = [f.strip() for f in text.split(",")]

    def num(i: int) -> int:
        try:
            return int(fields[i])
        except (ValueError, IndexError):
            raise ProtocolError(f"bad status field {i} in {reply.raw!r}") from None

    if len(fields) == 7:
        progress = None
    elif len(fields) == 11:
        progress = ConditioningProgress(
            profile=num(5),
            voltage_kv=num(6) / 1000,
            power_w=num(7) / 10,
            elapsed=parse_hms(fields[8]),
        )
    else:
        raise ProtocolError(f"unexpected number of status fields in {reply.raw!r}")
    return Status(
        heater_interlock_open=bool(num(0)),
        hv_interlock_open=bool(num(1)),
        heater_enabled=bool(num(2)),
        output_enabled=bool(num(3)),
        conditioning_active=bool(num(4)),
        anode_voltage_kv=num(-2 % len(fields)) / 1000,
        tube_current_ua=num(-1 % len(fields)) / 10,
        codes=reply.codes,
        conditioning=progress,
    )


def parse_error_report(raw: str) -> ErrorReport:
    """Parse the multi-line ``<GRPT>`` output."""
    lines = tuple(
        line.strip()[1:-1] if line.strip().startswith("<") else line.strip()
        for line in raw.splitlines()
        if line.strip()
    )
    header: dict[str, str] = {}
    errors: dict[str, dict[str, str] | None] = {}
    current: str | None = None
    in_listing = False
    for line in lines:
        if line == "Err Rep Comp":
            break
        if line == "Error Data Listing":
            in_listing = True
            continue
        indented = line[:1].isspace()
        key, sep, val = line.strip().partition(":")
        if not in_listing:
            if sep:
                header[key.strip()] = val.strip()
            continue
        if not indented and sep and not val.strip():
            current = key.strip()
            errors[current] = None
        elif current is not None and sep:
            data = errors[current] or {}
            data[key.strip()] = val.strip()
            errors[current] = data
    return ErrorReport(lines=lines, header=header, errors=errors)
