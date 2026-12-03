#!/usr/bin/env python3
"""MXR Microbox hardware probe.

Exercises the documented RS-232 command set of an MXR Microbox Integrated
X-ray Source (manual QMSM-1001 Rev L) and records every exchange byte-for-byte,
so a driver library can be written against what the firmware *actually* does
rather than what the manual says.

Usage (Windows example)::

    pip install pyserial
    python mxr_probe.py COM3

    python mxr_probe.py --list-ports
    python mxr_probe.py COM3 --no-xray            # skip everything that enables HV
    python mxr_probe.py COM3 --sections identify,quirks,errors

Output: two files in the current directory (or ``--out-dir``):

* ``mxr_probe_<timestamp>.jsonl``  - machine readable, one JSON record per line
* ``mxr_probe_<timestamp>.log``    - the same, human readable

Upload the ``.jsonl`` file (the ``.log`` is optional).

!!! THIS SCRIPT GENERATES X-RAYS (up to 100 kV / 15 W) AND RUNS A FULL TUBE
!!! CONDITIONING CYCLE. Only run it with the shielding and interlocks in place.

Safety behaviour:

* ``<EBLM>`` (one-way bootloader) can never be sent; the transmit function
  refuses it.
* On normal exit, on any exception and on Ctrl-C, ``<EP:0>`` and ``<EH:0>`` are
  sent and the watchdog is left at 60 s (``<SWD:600>``).
* Setpoints outside the tube rating (e.g. 110 kV) are only ever *written* while
  the output is disabled, to see whether the firmware rejects them; they are
  overwritten with safe values before the output is enabled again.
* Before any X-ray step the interlock state is checked; open interlocks skip
  the step.
* After a hardware fault (error codes 12-27) no further X-ray step is run.

Requires Python >= 3.10 and pyserial. Standalone on purpose: it does not use
the pymxr library.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import platform
import re
import sys
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

try:
    import serial  # type: ignore[import-untyped]
    from serial.tools import list_ports  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    print("pyserial is required:  python -m pip install pyserial")
    sys.exit(2)

PROBE_VERSION = "1.2.0"

BAUD = 19200
FORBIDDEN = ("EBLM",)

#: Codes the manual lists as latched hardware faults.
FAULT_CODES = frozenset({12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27})

IDENT_CMDS = ["GFV", "GPN", "GSN", "GTN", "GDC", "GOT", "GXOC", "GWD", "GDATE"]
MONITOR_CMDS = [
    "GSTAT",
    "GAVM",
    "GTCM",
    "GHVM",
    "GHCM",
    "GG1V",
    "GG1C",
    "GG2V",
    "GG2C",
    "GG3V",
    "GG3C",
    "GTMP:1",
    "GTMP:2",
]

ALL_SECTIONS = [
    "identify",
    "quirks",
    "errors",
    "limits",
    "sdate",
    "watchdog",
    "xray",
    "conditioning",
    "report",
]

ERR_RE = re.compile(r"\[\s*(ERR|Err|err)\s*:\s*([^\]]*)\]")
NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _last_err(rx: str) -> re.Match[str] | None:
    matches = list(ERR_RE.finditer(rx))
    return matches[-1] if matches else None


class SectionSkip(Exception):
    """Raised to end a section early without it being an error."""


class HardwareFault(Exception):
    """A latched hardware fault code (12-27) was reported."""


# --------------------------------------------------------------------------- #
# Reply handling
# --------------------------------------------------------------------------- #


@dataclass
class Reply:
    tx: str
    rx: str
    t_first: float | None  # seconds from end of write to first byte
    t_total: float  # seconds from end of write to end of read
    complete: bool

    @property
    def err_tag(self) -> str | None:
        m = _last_err(self.rx)
        return m.group(1) if m else None

    @property
    def codes(self) -> list[int] | None:
        """Error codes of the *last* ``[ERR:..]`` block, or None if absent."""
        m = _last_err(self.rx)
        if m is None:
            return None
        out: list[int] = []
        for part in m.group(2).split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                out.append(int(part))
        return out

    @property
    def codeset(self) -> set[int]:
        return set(self.codes or [])

    @property
    def body(self) -> str:
        """First line, without ``<``, ``[ERR..]>`` and the line ending."""
        line = self.rx.split("\n", 1)[0].strip()
        if line.startswith("<"):
            line = line[1:]
        i = line.find("[")
        if i >= 0:
            line = line[:i]
        return line.rstrip(">").strip()

    def value(self) -> float | None:
        """First number after the first ``:`` of the body (e.g. ``AV:39000``)."""
        b = self.body
        if ":" in b:
            b = b.split(":", 1)[1]
        m = NUM_RE.search(b)
        return float(m.group(0)) if m else None

    def status(self) -> dict[str, Any] | None:
        """Parse a GSTAT reply into a dict (lenient)."""
        b = self.body
        if not b.upper().startswith("STATUS:"):
            return None
        f = [x.strip() for x in b.split(":", 1)[1].split(",")]

        def i(x: str) -> int | None:
            try:
                return int(x)
            except ValueError:
                return None

        d: dict[str, Any] = {"n_fields": len(f), "raw_fields": f}
        if len(f) >= 7:
            d.update(ht_i=i(f[0]), av_i=i(f[1]), ht_e=i(f[2]), av_e=i(f[3]), tc_active=i(f[4]))
            d["av"] = i(f[-2])
            d["tc"] = i(f[-1])
        if len(f) >= 11:
            d.update(ts_step=i(f[5]), ts_volt=i(f[6]), ts_pwr=i(f[7]), ts_elapsed=f[8])
        return d


# --------------------------------------------------------------------------- #
# Probe
# --------------------------------------------------------------------------- #


@dataclass
class Probe:
    port: str
    out_base: str
    allow_xray: bool = True
    quiet: bool = False
    ser: Any = None
    t0: float = field(default_factory=time.monotonic)
    section: str = "-"
    step: str = "-"
    fault_seen: bool = False
    watchdog_supported: bool | None = None
    findings: dict[str, Any] = field(default_factory=dict)

    # ---- files ---------------------------------------------------------- #

    def __post_init__(self) -> None:
        self._jf = open(self.out_base + ".jsonl", "w", encoding="utf-8", newline="\n")
        self._lf = open(self.out_base + ".log", "w", encoding="utf-8", newline="\n")

    def _now(self) -> float:
        return time.monotonic() - self.t0

    def rec(self, kind: str, **kw: Any) -> None:
        r = {
            "kind": kind,
            "t": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"),
            "mono": round(self._now(), 3),
            "section": self.section,
            "step": self.step,
        }
        r.update(kw)
        self._jf.write(json.dumps(r, ensure_ascii=True) + "\n")
        self._jf.flush()

    def human(self, line: str, echo: bool = True) -> None:
        s = f"{self._now():9.2f} [{self.section}/{self.step}] {line}"
        self._lf.write(s + "\n")
        self._lf.flush()
        if echo and not self.quiet:
            print(s, flush=True)

    def note(self, msg: str, **data: Any) -> None:
        self.rec("note", msg=msg, **data)
        self.human("NOTE " + msg + (f"  {data}" if data else ""))

    def finding(self, key: str, value: Any) -> None:
        self.findings[key] = value
        self.rec("finding", key=key, value=value)
        self.human(f"FINDING {key} = {value!r}")

    def close_files(self) -> None:
        for f in (self._jf, self._lf):
            try:
                f.close()
            except Exception:
                pass

    # ---- serial --------------------------------------------------------- #

    def open(self) -> None:
        self.ser = serial.serial_for_url(
            self.port,
            baudrate=BAUD,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.02,
            write_timeout=2.0,
            xonxoff=False,
            rtscts=False,
            dsrdtr=False,
        )
        time.sleep(0.3)
        stale = self._drain()
        self.rec("open", port=self.port, stale=stale)
        self.human(f"opened {self.port} @ {BAUD} 8N1 (stale bytes: {stale!r})")

    def _drain(self) -> str:
        buf = b""
        try:
            while True:
                n = self.ser.in_waiting
                if not n:
                    break
                buf += self.ser.read(n)
        except Exception:
            pass
        return buf.decode("latin-1")

    def xfer(
        self,
        cmd: str,
        *,
        raw: bool = False,
        timeout: float = 2.0,
        multiline_end: str | None = None,
        idle_partial: float = 1.0,
        quiet: bool = False,
    ) -> Reply:
        """Send one command and read the reply.

        ``cmd`` is wrapped in ``<..>`` unless ``raw`` is set. The read ends
        when a line ending in ``\\r\\n`` containing an ``[ERR:..]`` block has
        been received (or ``multiline_end`` was seen), when the reply went
        idle for ``idle_partial`` s, or at ``timeout``.
        """
        payload = cmd if raw else f"<{cmd}>"
        upper = payload.upper()
        for bad in FORBIDDEN:
            if bad in upper:
                raise RuntimeError(f"refusing to send forbidden command {bad!r}")

        stale = self._drain()
        if stale:
            self.rec("unsolicited", rx=stale)
            self.human(f"UNSOLICITED {stale!r}")

        data = payload.encode("latin-1")
        self.ser.write(data)
        self.ser.flush()
        tw = time.monotonic()
        buf = b""
        t_first: float | None = None
        t_last = tw
        complete = False
        end_marker = multiline_end.encode("latin-1") if multiline_end else None
        while True:
            now = time.monotonic()
            if now - tw > timeout:
                break
            n = self.ser.in_waiting
            chunk = self.ser.read(n if n else 1)
            now = time.monotonic()
            if chunk:
                if t_first is None:
                    t_first = now - tw
                buf += chunk
                t_last = now
                if end_marker is not None:
                    if end_marker in buf and buf.endswith(b"\n"):
                        complete = True
                elif buf.endswith(b"\n") and ERR_RE.search(buf.decode("latin-1")):
                    complete = True
                if complete:
                    # grace period: catch anything that follows immediately
                    time.sleep(0.03)
                    if self.ser.in_waiting:
                        complete = False
                        continue
                    break
            elif buf and now - t_last > idle_partial:
                break
        t_total = time.monotonic() - tw
        r = Reply(payload, buf.decode("latin-1"), t_first, t_total, complete)
        self.rec(
            "xfer",
            tx=payload,
            rx=r.rx,
            complete=complete,
            t_first_ms=None if t_first is None else round(t_first * 1000, 1),
            t_total_ms=round(t_total * 1000, 1),
            err_tag=r.err_tag,
            codes=r.codes,
        )
        flag = "" if complete else "  (INCOMPLETE)"
        self.human(
            f"TX {payload!r:<22} RX {r.rx!r}  {t_total * 1000:.0f} ms{flag}",
            echo=not quiet,
        )
        return r

    def x(self, cmd: str, **kw: Any) -> Reply:
        """xfer + fault bookkeeping."""
        r = self.xfer(cmd, **kw)
        faults = r.codeset & FAULT_CODES
        if faults and not self.fault_seen:
            self.fault_seen = True
            self.note("HARDWARE FAULT reported - no further X-ray steps", codes=sorted(faults))
        return r

    def sample_all(self, quiet: bool = False) -> dict[str, Reply]:
        return {c: self.x(c, quiet=quiet) for c in MONITOR_CMDS}

    def gstat(self, quiet: bool = False) -> tuple[Reply, dict[str, Any] | None]:
        r = self.x("GSTAT", quiet=quiet)
        return r, r.status()

    def sleep_keepalive(self, seconds: float, every: float = 1.0) -> None:
        """Wait while keeping the watchdog fed with GSTAT."""
        end = time.monotonic() + seconds
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(every, left))
            if end - time.monotonic() > 0:
                self.x("GSTAT", quiet=True)

    def silent(self, seconds: float) -> None:
        self.note(f"staying silent for {seconds:.1f} s")
        time.sleep(seconds)

    # ---- safety ----------------------------------------------------------- #

    def xray_off(self) -> None:
        for c in ("EP:0", "EH:0"):
            try:
                self.xfer(c)
            except Exception as e:  # keep going, try the next one
                self.rec("error", where="xray_off", cmd=c, exc=repr(e))

    def interlocks_ok(self) -> bool:
        r, st = self.gstat()
        c = r.codeset
        ok = not ({8, 9} & c)
        if st and (st.get("ht_i") or st.get("av_i")):
            ok = False
        if not ok:
            self.note("interlock(s) open", codes=sorted(c), status=st)
        return ok

    def require_xray(self) -> None:
        if not self.allow_xray:
            raise SectionSkip("X-ray steps disabled (--no-xray)")
        if self.fault_seen:
            raise SectionSkip("hardware fault seen earlier")
        if not self.interlocks_ok():
            raise SectionSkip("interlocks open")
        self.ensure_date()

    def ensure_date(self) -> None:
        """Load today's date if error 31 is active (never an earlier date!)."""
        r, _ = self.gstat()
        if 31 not in r.codeset:
            return
        today = dt.date.today()
        stored = _parse_tc_date(self.x("GDATE").rx)
        if stored is not None and stored > today:
            raise SectionSkip("stored date is after the PC date - check the PC clock")
        self.x(f"SDATE:{today.day},{today.month},{today.year}")
        self.maybe_wait_conditioning()
        r, _ = self.gstat()
        if 31 in r.codeset:
            raise SectionSkip("error 31 still active after SDATE")

    def maybe_wait_conditioning(self) -> bool:
        """If a conditioning run is active, wait for it to finish (never abort it)."""
        r, st = self.gstat()
        if 29 in r.codeset or (st and st.get("tc_active") == 1):
            self.note("tube conditioning is running - waiting for it to finish")
            res = self.wait_conditioning(timeout=100 * 60)
            self.finding(f"conditioning_waited_{self.section}_{self.step}", res)
            return True
        return False

    def clear_latched(self) -> None:
        r, _ = self.gstat()
        if r.codeset & (FAULT_CODES | {33}):
            self.x("CLERR")
            r, _ = self.gstat()
            if r.codeset & FAULT_CODES:
                raise HardwareFault(sorted(r.codeset & FAULT_CODES))

    # ---- X-ray helpers ---------------------------------------------------- #

    def set_point(self, volts: int, power_dw: int, updt: bool) -> None:
        # the current limit is checked per setter against the other stored
        # value (v1.1: SAV:30000 rejected with error 4 while 15 W was stored)
        r = self.x(f"SAV:{volts}")
        if 4 in r.codeset:
            self.x(f"SPWR:{power_dw}")
            self.x(f"SAV:{volts}")
        else:
            self.x(f"SPWR:{power_dw}")
        if updt:
            self.x("UPDT")

    def xray_on(self, volts: int, power_dw: int, timeout: float = 900.0, poll: float = 0.5) -> dict[str, Any]:
        """EH:1 -> retry EP:1 while error 11 -> wait until at setpoint."""
        self.clear_latched()
        self.set_point(volts, power_dw, updt=False)
        t_start = time.monotonic()
        self.x("EH:1")
        t_eh = time.monotonic()
        n11 = 0
        while True:
            r = self.x("EP:1")
            c = r.codeset
            if 11 in c:
                n11 += 1
                # how persistent is 11? does it show on unrelated replies?
                self.x("GSTAT")
                self.x("GPN")
                if time.monotonic() - t_eh > 300:
                    raise TimeoutError("heater did not stabilise within 300 s")
                time.sleep(1.0)
                continue
            if c & (FAULT_CODES | {6, 7, 8, 9, 31, 33}):
                raise RuntimeError(f"EP:1 rejected with codes {sorted(c)}")
            break
        t_ep = time.monotonic()
        info: dict[str, Any] = {
            "volts": volts,
            "power_dw": power_dw,
            "heater_stabilise_s": round(t_ep - t_eh, 2),
            "ep_retries_err11": n11,
            "ep_reply_codes": r.codes,
        }
        info.update(self.wait_ready(volts, power_dw, timeout=timeout, poll=poll))
        info["total_s"] = round(time.monotonic() - t_start, 2)
        self.rec("xray_on", **info)
        self.human(f"X-RAY ON {info}")
        return info

    def wait_ready(
        self,
        volts: int,
        power_dw: int,
        timeout: float = 120.0,
        poll: float = 0.5,
        v_tol: float = 0.02,
        p_tol: float = 0.10,
    ) -> dict[str, Any]:
        """Poll until anode voltage and power are at setpoint (3x in a row)."""
        t0 = time.monotonic()
        last_full = 0.0
        good = 0
        seen_codes: set[int] = set()
        first_seen: dict[int, float] = {}
        last_seen: dict[int, float] = {}
        p_target = power_dw / 10.0
        while True:
            el = time.monotonic() - t0
            if el > timeout:
                raise TimeoutError(f"setpoint {volts} V / {p_target} W not reached in {timeout} s")
            if el - last_full >= 5.0:
                self.sample_all(quiet=True)
                last_full = el
            rs, st = self.gstat(quiet=True)
            ra = self.x("GAVM", quiet=True)
            rt = self.x("GTCM", quiet=True)
            codes = rs.codeset
            for c in codes:
                first_seen.setdefault(c, round(el, 2))
                last_seen[c] = round(el, 2)
            seen_codes |= codes
            if codes & FAULT_CODES:
                raise HardwareFault(sorted(codes & FAULT_CODES))
            if codes & {8, 9}:
                raise RuntimeError(f"interlock opened: {sorted(codes)}")
            av = ra.value()
            tc = rt.value()
            p = None if av is None or tc is None else av * tc * 1e-7  # V * 0.1uA -> W
            self.human(
                f"  wait_ready AV={av} TC={tc} P={p if p is None else round(p, 3)} "
                f"codes={sorted(codes)} st={st and st.get('raw_fields')}"
            )
            ok = (
                st is not None
                and st.get("av_e") == 1
                and not (codes & {11, 28, 29})
                and av is not None
                and abs(av - volts) <= v_tol * volts
                and p is not None
                and abs(p - p_target) <= max(p_tol * p_target, 0.05)
            )
            good = good + 1 if ok else 0
            if good >= 3:
                return {
                    "ready_s": round(el, 2),
                    "codes_seen": sorted(seen_codes),
                    "code_first_seen_s": first_seen,
                    "code_last_seen_s": last_seen,
                    "av": av,
                    "tc": tc,
                    "p_w": round(p, 3) if p is not None else None,
                }
            time.sleep(poll)

    def hold(self, seconds: float, poll: float = 1.0) -> None:
        """Hold the current state, sampling everything."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            rs = self.sample_all(quiet=True)
            self.human(f"  hold {rs['GSTAT'].rx.strip()!r} AV={rs['GAVM'].value()} TC={rs['GTCM'].value()}")
            if rs["GSTAT"].codeset & FAULT_CODES:
                raise HardwareFault(sorted(rs["GSTAT"].codeset & FAULT_CODES))
            time.sleep(poll)

    def wait_conditioning(
        self, timeout: float, poll: float = 2.0, full_every: float = 15.0
    ) -> dict[str, Any]:
        """Wait until tube conditioning (TCActive / error 29) is finished."""
        t0 = time.monotonic()
        last_full = -1e9
        last_progress = t0
        last_sig: Any = None
        idle_reads = 0
        ever_active = False
        max_step = None
        while True:
            el = time.monotonic() - t0
            if el > timeout:
                self.note("conditioning wait timed out", elapsed_s=round(el, 1))
                return {"finished": False, "elapsed_s": round(el, 1), "ever_active": ever_active}
            if el - last_full >= full_every:
                self.sample_all(quiet=True)
                last_full = el
            r, st = self.gstat(quiet=True)
            codes = r.codeset
            active = bool(st and st.get("tc_active") == 1) or 29 in codes
            sig = st and tuple(st.get("raw_fields", []))
            self.human(f"  conditioning {r.rx.strip()!r} el={el:.0f}s")
            if codes & FAULT_CODES:
                raise HardwareFault(sorted(codes & FAULT_CODES))
            if active:
                ever_active = True
                if st and st.get("ts_step") is not None:
                    max_step = max(max_step or 0, st["ts_step"])
                idle_reads = 0
                if sig != last_sig:
                    last_progress = time.monotonic()
                elif time.monotonic() - last_progress > 120:
                    self.note("conditioning shows no progress for 120 s", status=st)
                    last_progress = time.monotonic()
            else:
                idle_reads += 1
                if idle_reads >= 3:
                    res = {
                        "finished": True,
                        "elapsed_s": round(el, 1),
                        "ever_active": ever_active,
                        "max_step": max_step,
                        "final_codes": sorted(codes),
                    }
                    self.rec("conditioning_done", **res)
                    return res
            last_sig = sig
            time.sleep(poll)

    # ======================================================================= #
    # Sections
    # ======================================================================= #

    def s_identify(self) -> None:
        self.step = "first_contact"
        for _ in range(3):
            self.x("GSTAT")
        self.step = "ident"
        for c in IDENT_CMDS:
            r = self.x(c)
            if c == "GWD":
                self.watchdog_supported = 1 not in r.codeset
                self.finding("watchdog_supported", self.watchdog_supported)
                self.finding("initial_gwd", r.rx.strip())
            if c == "GFV":
                self.finding("firmware", r.rx.strip())
        self.step = "monitors"
        self.sample_all()
        self.step = "latency"
        for _ in range(10):
            self.x("GSTAT", quiet=True)
        # set a long watchdog so stalls of this script can't trip it by accident
        if self.watchdog_supported:
            self.step = "swd_600_initial"
            self.x("SWD:600")
            self.x("GWD")

    def s_quirks(self) -> None:
        today = dt.date.today()
        d, m, y = today.day, today.month, today.year
        self.step = "gdate_variants"
        for c in (
            "GDATE",
            "GDATE:",
            f"GDATE:{d},{m},{y}",
            f"GDATE:{d:02d},{m:02d},{y}",
            "GDATE:DD,MM,YYYY",
        ):
            self.x(c)
        self.step = "case"
        self.x("gstat")
        self.x("Gstat")
        self.x("gtmp:1")
        self.step = "framing"
        self.x("<GSTAT>\r\n", raw=True)
        self.x("<GSTAT>\r", raw=True)
        self.x("<GSTAT>\n", raw=True)
        self.x(" <GSTAT>", raw=True)
        self.x("GSTAT\r\n", raw=True, timeout=1.5)
        self.x("< GSTAT >", raw=True)
        self.x("<GTMP: 1>", raw=True)
        self.x("<GTMP:01>", raw=True)
        self.step = "two_in_one_write"
        self.x("<GPN><GFV>", raw=True, timeout=2.0)
        self.x("GSTAT")
        self.step = "split_frame"
        self.x("<GST", raw=True, timeout=1.0)
        time.sleep(0.5)
        self.x("AT>", raw=True)
        self.x("GSTAT")
        self.step = "missing_close"
        self.x("<GSTAT", raw=True, timeout=1.5)
        self.x(">", raw=True)
        self.x("GSTAT")
        self.x("<GSTAT", raw=True, timeout=1.5)
        self.x("<GSTAT>", raw=True)
        self.x("GSTAT")
        self.step = "garbage_then_cmd"
        self.x("xyz<GSTAT>", raw=True)
        self.x("<<GSTAT>", raw=True)
        self.x("GSTAT")
        self.step = "unit_formats"
        for c in ("GXOC", "GHCM", "GG1V", "GFV", "GOT", "GDC", "GSN", "GTN"):
            self.x(c)

    def s_errors(self) -> None:
        # make sure the output is off before writing invalid setpoints
        self.step = "ensure_off"
        self.xray_off()
        r, st = self.gstat()
        self.finding("codes_before_error_tests", r.codes)
        self.step = "unknown"
        for c in ("FOO", "XYZ:1", "", "G", "GSTAT:1", "GPN:1", "CLERRX"):
            self.x(c)
        self.step = "sav_range"
        for v in (
            "0",
            "19999",
            "20000",
            "100000",
            "100001",
            "110000",
            "110001",
            "-1",
            "abc",
            "30000.5",
            "030000",
            " 30000",
            "",
        ):
            self.x(f"SAV:{v}")
        self.x("SAV")
        self.step = "spwr_range"
        for v in ("0", "1", "150", "151", "-1", "7.5", "abc", "030", ""):
            self.x(f"SPWR:{v}")
        self.x("SPWR")
        self.step = "restore_safe_setpoint"
        self.set_point(30000, 30, updt=False)
        self.step = "enable_args"
        # v1.0 finding: EH:2 / EP:2 get no reply at all - not repeated
        for c in ("EH", "EP", "ETC:0"):
            self.x(c)
        self.step = "stcp"
        for c in ("STCP:0", "STCP:4", "STCP:", "STCP", "STCP:1"):
            self.x(c)
        self.step = "gtmp"
        for c in ("GTMP:0", "GTMP:3", "GTMP:", "GTMP"):
            self.x(c)
        self.step = "swd_range"
        if self.watchdog_supported:
            for c in ("SWD:5", "SWD:9", "SWD:601", "SWD:-1", "SWD:abc", "SWD:"):
                self.x(c)
            self.x("GWD")
            self.x("SWD:600")
            self.x("GWD")
        self.step = "clerr_args"
        self.x("CLERR:1")
        self.step = "updt_while_off"
        self.x("UPDT")
        self.step = "ep_without_heater"
        self.set_point(30000, 30, updt=False)
        r = self.x("EP:1")
        self.finding("ep1_heater_off_codes", r.codes)
        if not r.codeset:
            self.note("EP:1 accepted with heater off?!")
        self.gstat()
        self.xray_off()
        self.gstat()

        # EP before SDATE (error 31) if the unit is still in the power-on state
        self.step = "ep_before_sdate"
        r, _ = self.gstat()
        if 31 not in r.codeset:
            self.note("error 31 not active (unit already has a date) - skipping EP-before-SDATE test")
            return
        if not self.allow_xray or self.fault_seen or not self.interlocks_ok():
            self.note("skipping EP-before-SDATE (no-xray, fault or interlocks)")
            return
        self.set_point(20000, 20, updt=False)
        r = self.x("EH:1")
        self.finding("eh1_before_sdate_codes", r.codes)
        t = time.monotonic()
        while time.monotonic() - t < 60:
            r = self.x("EP:1")
            if 11 not in r.codeset:
                break
            self.x("GPN")
            time.sleep(1.0)
        self.finding("ep1_before_sdate_codes", r.codes)
        self.sleep_keepalive(3)
        self.sample_all()
        self.xray_off()
        self.gstat()

    def s_limits(self) -> None:
        """Exact current limit of the setters (HV stays off, nothing applied)."""
        self.step = "prepare"
        self.xray_off()
        self.x("SPWR:0")
        res: dict[str, Any] = {}
        # (SAV, SPWR) pairs around 375 uA; SAV is set first with SPWR:0 stored
        for volts, pdws in (
            (20000, (74, 75, 76, 80)),
            (40000, (149, 150)),
            (39900, (150,)),
        ):
            self.step = f"at_{volts}"
            self.x("SPWR:0")
            r = self.x(f"SAV:{volts}")
            res[f"SAV:{volts}"] = r.codes
            for pdw in pdws:
                r = self.x(f"SPWR:{pdw}")
                res[f"{volts}V/SPWR:{pdw}"] = r.codes
        # the other direction: SPWR stored, SAV checked against it
        self.step = "sav_vs_stored_power"
        self.x("SPWR:0")
        self.x("SAV:40000")
        self.x("SPWR:150")
        for volts in (40000, 39999, 39900):
            r = self.x(f"SAV:{volts}")
            res[f"SPWR:150/SAV:{volts}"] = r.codes
        self.finding("current_limit_setters", res)
        self.step = "restore"
        self.x("SPWR:0")
        self.x("SAV:20000")
        self.gstat()

    def s_sdate(self) -> None:
        today = dt.date.today()
        d, m, y = today.day, today.month, today.year
        self.step = "before"
        r0 = self.x("GDATE")
        self.x("GXOC")
        self.gstat()
        stored = _parse_tc_date(r0.rx)
        self.finding("stored_date_before", None if stored is None else stored.isoformat())
        if stored is not None and stored > today:
            self.note(
                "stored date is AFTER the PC date - not writing any date. Check the PC clock!",
                stored=stored.isoformat(),
                today=today.isoformat(),
            )
            raise SectionSkip("stored date in the future")

        def sd(label: str, arg: str) -> Reply:
            self.step = label
            r = self.x(f"SDATE:{arg}")
            self.x("GDATE")
            self.gstat()
            self.maybe_wait_conditioning()
            return r

        results: dict[str, Any] = {}
        # 1) plain form, exactly as in the manual example (<SDATE:11,4,2022>)
        results["no_pad"] = sd("sdate_no_pad", f"{d},{m},{y}").codes
        # auto conditioning may start after the date is loaded
        self.step = "after_first_sdate"
        r, st = self.gstat()
        if 29 in r.codeset or (st and st.get("tc_active") == 1):
            self.note("automatic tube conditioning started after SDATE - waiting for it")
            self.finding("auto_conditioning_after_sdate", True)
            res = self.wait_conditioning(timeout=100 * 60)
            self.finding("auto_conditioning_result", res)
        else:
            self.finding("auto_conditioning_after_sdate", False)
        # 2) leading zeros (only possible for single-digit day/month)
        if d < 10:
            results["pad_day"] = sd("sdate_pad_day", f"{d:02d},{m},{y}").codes
        if m < 10:
            results["pad_month"] = sd("sdate_pad_month", f"{d},{m:02d},{y}").codes
        if d < 10 or m < 10:
            results["pad_both"] = sd("sdate_pad_both", f"{d:02d},{m:02d},{y}").codes
        else:
            self.note("today has no single-digit day/month - leading-zero SDATE test not possible")
        # 3) same date again (idempotent?)
        results["same_again"] = sd("sdate_same_again", f"{d},{m},{y}").codes
        # v1.0 finding: an EARLIER date is NOT rejected (error 2) but starts a
        # tube conditioning run (profile 3?) - so earlier/empty dates are no
        # longer sent.
        self.step = "sdate_no_colon"
        results["no_colon"] = self.x("SDATE").codes
        # 6) restore today (no-op if already stored)
        results["final"] = sd("sdate_final", f"{d},{m},{y}").codes
        self.finding("sdate_results", results)
        self.step = "after"
        self.x("GDATE")
        self.x("GXOC")

    def s_watchdog(self) -> None:
        if not self.watchdog_supported:
            raise SectionSkip("GWD not supported by this firmware (< 7.5.4?)")
        self.step = "read_write"
        orig = self.x("GWD")
        self.finding("gwd_at_watchdog_start", orig.rx.strip())
        for v in (10, 15, 20, 600):
            self.x(f"SWD:{v}")
            self.x("GWD")

        # Trip 1: output off
        self.step = "trip_idle"
        self.xray_off()
        self.x("CLERR")
        self.x("SWD:20")
        self.gstat()
        self.silent(4.0)
        r1, _ = self.gstat()
        r2 = self.x("GPN")
        self.finding("wd_trip_idle_gstat_codes", r1.codes)
        self.finding("wd_trip_idle_gpn_codes", r2.codes)
        self.x("GSTAT")  # does 33 persist on a second read?
        self.x("CLERR")
        r3, _ = self.gstat()
        self.finding("wd_after_clerr_codes", r3.codes)
        self.x("SWD:600")

        # Trip 2: with X-rays on
        self.step = "trip_xray_on"
        try:
            self.require_xray()
        except SectionSkip as e:
            self.note(f"skipping watchdog-with-X-rays test: {e}")
            self.x("SWD:600")
            return
        try:
            self.xray_on(30000, 30)
            self.x("SWD:20")
            self.sample_all()
            self.silent(4.0)
            rs = self.sample_all()
            self.finding("wd_trip_on_gstat", rs["GSTAT"].rx.strip())
            self.finding("wd_trip_on_av", rs["GAVM"].value())
            self.finding("wd_trip_on_tc", rs["GTCM"].value())
            self.finding("wd_trip_on_heater_mA", rs["GHCM"].value())
            self.sleep_keepalive(2.0, every=0.5)
            self.gstat()
            # Re-enable without CLERR: manual says EP clears the flag
            self.step = "trip_xray_on_reenable_ep"
            r = self.x("EP:1")
            self.finding("wd_ep1_after_trip_codes", r.codes)
            for _ in range(10):
                self.gstat()
                self.x("GAVM")
                time.sleep(0.5)
            self.step = "trip_xray_on_cleanup"
            self.xray_off()
            self.x("CLERR")
            self.gstat()
        finally:
            self.xray_off()
            self.x("SWD:600")
            self.x("GWD")

    def s_xray(self) -> None:
        self.require_xray()
        self.x("SWD:600") if self.watchdog_supported else None

        # a) cold start at 30 kV / 3 W with dense sampling
        self.step = "start_30kV_3W"
        info = self.xray_on(30000, 30, timeout=900, poll=0.3)
        self.finding("start_30kV_3W", info)
        self.hold(5)

        # b) ETC while output enabled (manual: error 2)
        self.step = "etc_while_on"
        r = self.x("ETC:1")
        self.finding("etc1_while_on_codes", r.codes)
        rs, st = self.gstat()
        if st and st.get("tc_active") == 1:
            self.note("ETC:1 was accepted while on - stopping it")
            self.x("ETC:0")
            self.gstat()

        # c) is UPDT required? change setpoint without UPDT, watch, then UPDT
        self.step = "updt_needed"
        self.set_point(40000, 50, updt=False)
        t = time.monotonic()
        av_series = []
        while time.monotonic() - t < 8.0:
            ra = self.x("GAVM", quiet=True)
            rt = self.x("GTCM", quiet=True)
            self.gstat(quiet=True)
            av_series.append((round(time.monotonic() - t, 2), ra.value(), rt.value()))
            time.sleep(0.3)
        changed = any(a is not None and a > 35000 for _, a, _ in av_series)
        self.finding("setpoint_applied_without_updt", changed)
        self.rec("series", name="no_updt", data=av_series)
        self.step = "updt_apply"
        self.x("UPDT")
        try:
            info = self.wait_ready(40000, 50, timeout=60, poll=0.3)
            self.finding("after_updt_40kV_5W", info)
        except TimeoutError as e:
            self.note(f"40 kV / 5 W not reached after UPDT: {e}")
        self.hold(5)

        # d) voltage steps
        for volts, pdw in ((20000, 50), (50000, 100), (80000, 120), (100000, 150)):
            self.step = f"step_{volts // 1000}kV_{pdw / 10:g}W"
            self.set_point(volts, pdw, updt=True)
            try:
                info = self.wait_ready(volts, pdw, timeout=90, poll=0.3)
                self.finding(self.step, info)
            except TimeoutError as e:
                self.note(str(e))
            self.hold(10)

        # e) setter replies for a current above 375 uA (NOT applied: no UPDT)
        self.step = "overcurrent_setter_only"
        r1 = self.x("SAV:20000")
        r2 = self.x("SPWR:100")  # 10 W at 20 kV = 500 uA
        self.finding("overcurrent_setter_codes", {"SAV": r1.codes, "SPWR": r2.codes})
        self.x("SPWR:150")  # restore
        self.x("SAV:100000")
        self.gstat()
        self.x("GAVM")

        # f) ramp down, toggle EP with heater on (re-enable timing)
        self.step = "ramp_down"
        self.set_point(30000, 30, updt=True)
        try:
            self.wait_ready(30000, 30, timeout=90, poll=0.3)
        except TimeoutError as e:
            self.note(str(e))
        self.step = "ep_off_decay"
        self.x("EP:0")
        t = time.monotonic()
        decay = []
        while time.monotonic() - t < 6.0:
            ra = self.x("GAVM", quiet=True)
            rt = self.x("GTCM", quiet=True)
            rs, _ = self.gstat(quiet=True)
            decay.append((round(time.monotonic() - t, 2), ra.value(), rt.value(), rs.codes))
            time.sleep(0.2)
        self.rec("series", name="ep_off_decay", data=decay)
        self.sample_all()
        self.step = "ep_reenable_heater_on"
        t = time.monotonic()
        r = self.x("EP:1")
        n11 = 0
        while 11 in r.codeset and time.monotonic() - t < 120:
            n11 += 1
            time.sleep(1.0)
            r = self.x("EP:1")
        try:
            info = self.wait_ready(30000, 30, timeout=300, poll=0.3)
            info["ep_retries_err11"] = n11
            self.finding("reenable_with_heater_on", info)
        except TimeoutError as e:
            self.note(str(e))

        # g) EH:0 while output is on - what happens to HV?
        self.step = "eh0_while_on"
        self.x("EH:0")
        t = time.monotonic()
        while time.monotonic() - t < 4.0:
            self.gstat(quiet=True)
            self.x("GAVM", quiet=True)
            self.x("GTCM", quiet=True)
            self.x("GHCM", quiet=True)
            time.sleep(0.3)
        self.sample_all()
        self.step = "off"
        self.xray_off()
        self.sample_all()
        # how long does error 11 linger after EH:0? (v1.0: >15 s)
        self.step = "err11_after_off"
        t = time.monotonic()
        while time.monotonic() - t < 60:
            r, _ = self.gstat()
            if 11 not in r.codeset:
                self.finding("err11_clears_after_eh0_s", round(time.monotonic() - t, 1))
                break
            time.sleep(1.0)
        else:
            self.finding("err11_clears_after_eh0_s", ">60")

    def s_conditioning(self) -> None:
        self.require_xray()
        self.step = "prepare"
        self.xray_off()
        self.clear_latched()
        self.x("GDATE")
        self.x("GXOC")
        # v1.1: ETC:1 with the heater off ended in a G3 fault (27) after 7 s
        # (tube delivered 88 of 250 uA). This time warm the heater up first.
        self.step = "warm_up"
        t = time.monotonic()
        r = self.x("EH:1")
        while time.monotonic() - t < 120:
            r, _ = self.gstat()
            if r.codeset & FAULT_CODES:
                raise HardwareFault(sorted(r.codeset & FAULT_CODES))
            if 11 not in r.codeset:
                break
            time.sleep(1.0)
        self.finding("warm_up_s", round(time.monotonic() - t, 1))
        self.finding("warm_up_codes", r.codes)
        self.sleep_keepalive(10)  # a little extra soak
        self.sample_all()
        self.step = "select_profile"
        r = self.x("STCP:1")
        self.finding("stcp1_codes", r.codes)
        self.gstat()
        self.step = "start"
        r = self.x("ETC:1")
        self.finding("etc1_codes", r.codes)
        if r.codeset - {0, 29}:
            self.note("ETC:1 returned unexpected codes - still watching status")
        self.step = "running"
        res = self.wait_conditioning(timeout=45 * 60)
        self.finding("conditioning_profile1", res)
        self.step = "after"
        self.sample_all()
        self.x("GDATE")
        self.x("GXOC")
        self.xray_off()
        self.gstat()

    def s_report(self) -> None:
        self.step = "before_clerr"
        self.gstat()
        self.step = "clerr"
        self.x("CLERR")
        self.gstat()
        self.step = "grpt"
        r = self.x("GRPT", timeout=30.0, multiline_end="Err Rep Comp", idle_partial=3.0)
        self.finding("grpt_lines", len(r.rx.splitlines()))
        self.finding("grpt_complete", r.complete)
        self.step = "after"
        self.gstat()

    # ---- driver ----------------------------------------------------------- #

    def run(self, sections: list[str]) -> None:
        table: dict[str, Callable[[], None]] = {
            "identify": self.s_identify,
            "quirks": self.s_quirks,
            "errors": self.s_errors,
            "limits": self.s_limits,
            "sdate": self.s_sdate,
            "watchdog": self.s_watchdog,
            "xray": self.s_xray,
            "conditioning": self.s_conditioning,
            "report": self.s_report,
        }
        if "identify" not in sections:
            # always learn whether the watchdog exists
            self.section, self.step = "pre", "gwd"
            r = self.x("GWD")
            self.watchdog_supported = 1 not in r.codeset
        for name in sections:
            self.section, self.step = name, "-"
            t = time.monotonic()
            self.rec("section_start")
            self.human(f"===== section {name} =====")
            status = "ok"
            try:
                table[name]()
            except SectionSkip as e:
                status = f"skipped: {e}"
            except HardwareFault as e:
                self.fault_seen = True
                status = f"hardware fault: {e}"
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as e:
                status = f"error: {e!r}"
                self.rec("exception", tb=traceback.format_exc())
                self.human(traceback.format_exc())
            finally:
                # every section ends with the output off
                self.step = "section_end"
                self.xray_off()
            self.rec("section_end", status=status, duration_s=round(time.monotonic() - t, 1))
            self.human(f"===== section {name}: {status} =====")

    def shutdown(self) -> None:
        self.section, self.step = "shutdown", "-"
        if self.ser is None:
            return
        try:
            self.xray_off()
            if self.watchdog_supported:
                self.xfer("SWD:600")
                self.xfer("GWD")
            self.xfer("GSTAT")
        except Exception as e:
            self.rec("error", where="shutdown", exc=repr(e))
        finally:
            try:
                self.ser.close()
            except Exception:
                pass


def _parse_tc_date(rx: str) -> dt.date | None:
    """Parse ``TC Date:D:M:YYYY`` (or with commas)."""
    m = re.search(r"Date\s*:\s*(\d{1,2})\s*[:,./]\s*(\d{1,2})\s*[:,./]\s*(\d{4})", rx)
    if not m:
        return None
    try:
        return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

BANNER = """\
========================================================================
 MXR Microbox probe v{ver}
------------------------------------------------------------------------
 Sections: {sections}
 X-rays:   {xray}

 This script will ENABLE HIGH VOLTAGE (up to 100 kV / 15 W) and run a
 full tube conditioning cycle (~16 min, profile 1). Total run time is
 roughly 45-90 min. It runs unattended once started.

 Before continuing:
   * shielding and interlocks are in place and closed,
   * PC date is correct (today = {today}); a wrong date can be written
     to the unit as tube conditioning date,
   * for best results power-cycle the Microbox right before starting.

 Ctrl-C at any time stops the probe and switches X-rays off.
========================================================================
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Probe an MXR Microbox X-ray source.")
    ap.add_argument("port", nargs="?", help="serial port, e.g. COM3 or /dev/ttyUSB0 (or a pyserial URL)")
    ap.add_argument("--list-ports", action="store_true", help="list serial ports and exit")
    ap.add_argument("--out-dir", default=".", help="where to write the result files")
    ap.add_argument(
        "--sections",
        default=",".join(ALL_SECTIONS),
        help=f"comma separated subset of: {','.join(ALL_SECTIONS)}",
    )
    ap.add_argument("--no-xray", action="store_true", help="skip every step that enables HV")
    ap.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    ap.add_argument("-q", "--quiet", action="store_true", help="less console output")
    a = ap.parse_args(argv)

    if a.list_ports:
        for p in list_ports.comports():
            print(f"{p.device:10s} {p.description}")
        return 0
    if not a.port:
        ap.error("port is required (see --list-ports)")

    sections = [s.strip() for s in a.sections.split(",") if s.strip()]
    bad = [s for s in sections if s not in ALL_SECTIONS]
    if bad:
        ap.error(f"unknown section(s): {bad}")
    sections = [s for s in ALL_SECTIONS if s in sections]  # canonical order

    print(
        BANNER.format(
            ver=PROBE_VERSION,
            sections=", ".join(sections),
            xray="DISABLED (--no-xray)" if a.no_xray else "ENABLED",
            today=dt.date.today().isoformat(),
        )
    )
    if not a.yes:
        ans = input("Type YES to start: ").strip()
        if ans != "YES":
            print("aborted")
            return 1

    os.makedirs(a.out_dir, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    base = os.path.join(a.out_dir, f"mxr_probe_{stamp}")
    p = Probe(port=a.port, out_base=base, allow_xray=not a.no_xray, quiet=a.quiet)
    p.rec(
        "header",
        probe_version=PROBE_VERSION,
        python=sys.version,
        pyserial=getattr(serial, "__version__", "?"),
        platform=platform.platform(),
        argv=sys.argv,
        sections=sections,
        allow_xray=not a.no_xray,
        local_time=dt.datetime.now().isoformat(),
        pc_date=dt.date.today().isoformat(),
    )
    rc = 0
    try:
        p.open()
        p.run(sections)
    except KeyboardInterrupt:
        p.note("interrupted by user (Ctrl-C)")
        rc = 130
    except Exception:
        p.rec("exception", tb=traceback.format_exc())
        p.human(traceback.format_exc())
        rc = 1
    finally:
        p.shutdown()
        p.rec("findings", findings=p.findings)
        p.rec("end", rc=rc, duration_s=round(p._now(), 1))
        p.close_files()
    print()
    print("Findings:")
    for k, v in p.findings.items():
        print(f"  {k}: {v}")
    print()
    print("Done. Please upload:")
    print("  " + os.path.abspath(base + ".jsonl"))
    print("  (optional) " + os.path.abspath(base + ".log"))
    return rc


if __name__ == "__main__":
    sys.exit(main())
