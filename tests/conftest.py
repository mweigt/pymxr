from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

import pytest

from pymxr import Microbox, Stability
from pymxr.sim import SimConfig, SimSerial, SimulatedMicrobox

TODAY = date(2026, 12, 3)
FAST_STABILITY = Stability(settle_s=0.05)


def fast_config(**kw: Any) -> SimConfig:
    defaults: dict[str, Any] = {
        "stored_date": TODAY,
        "heater_stabilize_s": 0.15,
        "ramp_kv_per_s": 1000.0,
        "ramp_slow_kv_per_s": 1000.0,
        "discharge_tau_s": 0.01,
        "conditioning_time_scale": 0.0005,  # profile 1 (16 min) -> ~0.5 s
    }
    defaults.update(kw)
    return SimConfig(**defaults)


def open_box(sim: SimulatedMicrobox, **kw: Any) -> Microbox:
    kw.setdefault("keepalive", False)
    kw.setdefault("stability", FAST_STABILITY)
    kw.setdefault("today", lambda: TODAY)
    return Microbox(SimSerial(sim), **kw)


@pytest.fixture
def sim() -> SimulatedMicrobox:
    return SimulatedMicrobox(fast_config())


@pytest.fixture
def box(sim: SimulatedMicrobox) -> Iterator[Microbox]:
    mb = open_box(sim)
    yield mb
    mb.close()


def days(n: int) -> timedelta:
    return timedelta(days=n)
