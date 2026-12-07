"""Hardware check of pymxr's xray_on / set() stability logic on a real Microbox.

Needs pymxr itself (Python >= 3.12)::

    pip install git+https://github.com/mweigt/pymxr@claude/focused-gauss-85sq2c
    python hw_check.py COM12

What it does (about 10 min with the defaults):

1. connects (watchdog 60 s, date loaded if safe), prints identity and status,
2. ``xray_on(30 kV, 3 W)``, logging every reading pymxr takes while it waits,
3. a sequence of ``set(kv, W)`` steps (the default waits until stable), each
   followed by a hold of ``--hold`` seconds of continuous readings, to see
   whether the source stays inside the stability band once declared stable,
4. one ``wait_stable`` with an *exact-equality* criterion (spread 0, three
   identical readings) to see how long that takes on real hardware,
5. ``xray_off`` and the HV discharge.

The keep-alive thread is off, so every GSTAT in the log is one the check
sent itself. X-rays and heater are switched off on exit, Ctrl-C included.

Output: ``hw_check_<timestamp>.jsonl`` (every reading and event) and a summary
on screen (also stored as the last JSONL record). Please upload the JSONL.
"""

from __future__ import annotations

import argparse
import itertools
import json
import logging
import platform
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import pymxr
    from pymxr import Microbox, Stability, Status
except ImportError:  # pragma: no cover
    print("pymxr is required: see the docstring at the top of this file")
    sys.exit(2)

CHECK_VERSION = "1.1.0"

DEFAULT_STEPS = "40/5,20/5,50/10,80/12,100/15,60/9,30/3"


class Recorder:
    """Writes JSONL records and keeps the readings of the current phase."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.fh = path.open("w", encoding="utf-8")
        self.t0 = time.monotonic()
        self.step = "-"
        self.readings: list[dict[str, Any]] = []

    def rec(self, kind: str, **data: Any) -> None:
        row = {
            "kind": kind,
            "t": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "mono": round(time.monotonic() - self.t0, 3),
            "step": self.step,
            **data,
        }
        self.fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        self.fh.flush()

    def reading(self, phase: str, st: Status) -> None:
        r = {
            "phase": phase,
            "mono": round(time.monotonic() - self.t0, 3),
            "av_v": round(st.anode_voltage_kv * 1000),
            "tc_tenth_ua": round(st.tube_current_ua * 10),
            "heater": st.heater_enabled,
            "output": st.output_enabled,
            "codes": sorted(st.codes),
        }
        self.readings.append(r)
        self.rec("reading", **r)

    def close(self) -> None:
        self.fh.close()


def spread_stats(rows: list[dict[str, Any]], kv: float, watts: float) -> dict[str, Any]:
    """Jitter/drift figures for a list of readings at one setpoint."""
    if not rows:
        return {}
    av = [r["av_v"] for r in rows]
    tc = [r["tc_tenth_ua"] for r in rows]
    windows = [(av[i : i + 3], tc[i : i + 3]) for i in range(len(rows) - 2)]
    d = Stability()
    v_band, c_band = d.max_voltage_spread_v, round(d.max_current_spread_ua * 10)
    in_band = sum(1 for a, c in windows if max(a) - min(a) <= v_band and max(c) - min(c) <= c_band)
    exact = sum(1 for a, c in windows if len(set(a)) == 1 and len(set(c)) == 1)
    power = [a * c / 1e7 for a, c in zip(av, tc, strict=True)]
    return {
        "n": len(rows),
        "av_min": min(av),
        "av_max": max(av),
        "av_spread_v": max(av) - min(av),
        "av_mean_dev_pct": round((statistics.fmean(av) / (kv * 1000) - 1) * 100, 3),
        "av_distinct": len(set(av)),
        "tc_min": min(tc),
        "tc_max": max(tc),
        "tc_spread_tenth_ua": max(tc) - min(tc),
        "power_mean_dev_pct": round((statistics.fmean(power) / watts - 1) * 100, 3)
        if watts > 0
        else None,
        "windows3": len(windows),
        "windows3_in_band": in_band,
        "windows3_exact": exact,
    }


def hold(mb: Microbox, rec: Recorder, seconds: float, poll: float) -> list[dict[str, Any]]:
    """Read GSTAT continuously for ``seconds``; return those readings."""
    start = len(rec.readings)
    t = time.monotonic()
    while time.monotonic() - t < seconds:
        st = mb.status()
        rec.reading("hold", st)
        if st.faults or not st.output_enabled:
            rec.rec("event", msg="HV off or fault during hold", codes=sorted(st.codes))
            break
        time.sleep(poll)
    return rec.readings[start:]


def run(args: argparse.Namespace, rec: Recorder) -> dict[str, Any]:
    steps = [tuple(float(x) for x in s.split("/")) for s in args.steps.split(",") if s]
    summary: dict[str, Any] = {"steps": []}
    stab = Stability(settle_s=args.settle, readings=args.readings)

    rec.step = "connect"
    with Microbox(args.port, keepalive=False, stability=stab) as mb:
        ident = {
            "firmware": mb.firmware_version(),
            "serial": mb.serial_number(),
            "tube": mb.tube_number(),
            "watchdog_s": mb.watchdog(),
            "conditioning_date": mb.conditioning_date().isoformat(),
            "status": str(mb.status()),
        }
        rec.rec("ident", **ident)
        print(f"Connected: {ident}")

        def phase_logger(phase: str, st: Status) -> None:
            rec.reading(phase, st)
            if not args.quiet:
                print(
                    f"  {rec.step:14} {phase:12} {st.anode_voltage_kv:8.3f} kV "
                    f"{st.tube_current_ua:6.1f} µA {sorted(st.codes)}"
                )

        # --- xray_on -------------------------------------------------------- #
        kv0, w0 = args.start
        rec.step = f"xray_on_{kv0:g}kV_{w0:g}W"
        print(f"\nxray_on({kv0:g} kV, {w0:g} W) ...")
        start = len(rec.readings)
        t = time.monotonic()
        mb.xray_on(kv0, w0, progress=phase_logger)
        dur = time.monotonic() - t
        waited = rec.readings[start:]
        held = hold(mb, rec, args.hold, args.poll)
        step_sum = {
            "step": rec.step,
            "wait_s": round(dur, 2),
            "phases": phase_counts(waited),
            "hold": spread_stats(held, kv0, w0),
        }
        summary["steps"].append(step_sum)
        rec.rec("step_summary", **step_sum)
        print_step(step_sum)

        # --- set() steps --------------------------------------------------- #
        for kv, w in steps:
            rec.step = f"set_{kv:g}kV_{w:g}W"
            print(f"\nset({kv:g} kV, {w:g} W) ...")
            start = len(rec.readings)
            t = time.monotonic()
            mb.set(kv, w, progress=phase_logger, timeout=args.timeout)
            dur = time.monotonic() - t
            waited = rec.readings[start:]
            held = hold(mb, rec, args.hold, args.poll)
            step_sum = {
                "step": rec.step,
                "wait_s": round(dur, 2),
                "phases": phase_counts(waited),
                "settling_restarts": settling_restarts(waited),
                "hold": spread_stats(held, kv, w),
            }
            summary["steps"].append(step_sum)
            rec.rec("step_summary", **step_sum)
            print_step(step_sum)

        # --- exact equality experiment ------------------------------------- #
        rec.step = "exact_equality"
        exact = Stability(readings=3, settle_s=0, max_voltage_spread_v=0, max_current_spread_ua=0)
        print("\nwait_stable with exact equality (3 identical readings) ...")
        t = time.monotonic()
        try:
            mb.wait_stable(stability=exact, timeout=args.exact_timeout, progress=phase_logger)
            summary["exact_equality_s"] = round(time.monotonic() - t, 2)
        except pymxr.XrayTimeoutError:
            summary["exact_equality_s"] = f">{args.exact_timeout}"
        print(f"  -> {summary['exact_equality_s']} s")

        # --- off and discharge ---------------------------------------------- #
        rec.step = "off"
        print("\nxray_off and discharge ...")
        mb.xray_off()
        t = time.monotonic()
        while time.monotonic() - t < 8:
            rec.reading("discharge", mb.status())
            time.sleep(0.3)
    return summary


def phase_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        out[r["phase"]] = out.get(r["phase"], 0) + 1
    return out


def settling_restarts(rows: list[dict[str, Any]]) -> int:
    """How often a 'settling' run was interrupted by 'ramping' (rough restart count)."""
    n = 0
    for a, b in itertools.pairwise(rows):
        if a["phase"] == "settling" and b["phase"] != "settling" and b["phase"] != "ready":
            n += 1
    return n


def print_step(s: dict[str, Any]) -> None:
    h = s["hold"]
    print(
        f"  ready after {s['wait_s']} s, phases {s['phases']}; hold: "
        f"AV {h.get('av_min')}..{h.get('av_max')} V ({h.get('av_mean_dev_pct')} %), "
        f"TC {h.get('tc_min')}..{h.get('tc_max')} (0.1 µA), "
        f"3-windows in band {h.get('windows3_in_band')}/{h.get('windows3')}, "
        f"exact {h.get('windows3_exact')}/{h.get('windows3')}"
    )


def parse_pair(text: str) -> tuple[float, float]:
    kv, w = text.split("/")
    return float(kv), float(w)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("port", help="serial port, e.g. COM12 or /dev/ttyUSB0")
    ap.add_argument("--start", type=parse_pair, default=(30.0, 3.0), help="xray_on kV/W (30/3)")
    ap.add_argument("--steps", default=DEFAULT_STEPS, help=f"set() steps ({DEFAULT_STEPS})")
    ap.add_argument("--hold", type=float, default=30.0, help="seconds of readings after ready")
    ap.add_argument("--poll", type=float, default=0.25, help="seconds between hold readings")
    ap.add_argument("--settle", type=float, default=3.0, help="Stability.settle_s (3)")
    ap.add_argument("--readings", type=int, default=3, help="Stability.readings (3)")
    ap.add_argument("--timeout", type=float, default=90.0, help="set() timeout per step")
    ap.add_argument("--exact-timeout", type=float, default=60.0)
    ap.add_argument("--yes", action="store_true", help="skip the confirmation")
    ap.add_argument("-q", "--quiet", action="store_true", help="no per-reading output")
    args = ap.parse_args()

    print("=" * 72)
    print(f" pymxr hardware check v{CHECK_VERSION} (pymxr {pymxr.__version__})")
    print("-" * 72)
    print(" This switches HIGH VOLTAGE on (up to 100 kV / 15 W) for about 10 min.")
    print(" Shielding and interlocks must be in place. Ctrl-C switches X-rays off.")
    print("=" * 72)
    if not args.yes and input(" Type YES to continue: ").strip() != "YES":
        print("Aborted.")
        return 1

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = Path(f"hw_check_{stamp}.jsonl")
    rec = Recorder(path)
    logging.basicConfig(
        filename=path.with_suffix(".log"),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    rec.rec(
        "header",
        check_version=CHECK_VERSION,
        pymxr=pymxr.__version__,
        python=sys.version,
        platform=platform.platform(),
        argv=sys.argv,
        args={k: v for k, v in vars(args).items()},
    )
    rc = 0
    summary: dict[str, Any] = {}
    try:
        summary = run(args, rec)
    except KeyboardInterrupt:
        print("\nInterrupted - X-rays were switched off.")
        rec.rec("event", msg="interrupted")
        rc = 130
    except Exception as e:  # report, the context manager already switched off
        print(f"\nFAILED: {type(e).__name__}: {e} - X-rays were switched off.")
        rec.rec("error", exc=repr(e))
        rc = 1
    finally:
        rec.rec("summary", rc=rc, **summary)
        rec.close()
    print(f"\nDone. Please upload: {path.resolve()}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
