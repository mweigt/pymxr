"""Keep-alive thread: periodic monitor readings that also feed the watchdog."""

from __future__ import annotations

import logging
import threading
import weakref
from typing import TYPE_CHECKING

from .errors import MicroboxError

if TYPE_CHECKING:
    from .device import Microbox

log = logging.getLogger("pymxr")


class KeepAlive(threading.Thread):
    """Reads :meth:`Microbox.snapshot` every ``interval`` seconds.

    Holds only a weak reference to the device, so an unreferenced
    :class:`Microbox` can still be garbage collected (which switches the
    X-rays off). Stops when ``stop`` is set or the device is gone.
    """

    def __init__(self, device: Microbox, interval: float, stop: threading.Event) -> None:
        super().__init__(name="pymxr-keepalive", daemon=True)
        self._ref = weakref.ref(device)
        self.interval = interval
        self._stop_event = stop
        self.failures = 0

    def run(self) -> None:
        first = True
        while first or not self._stop_event.wait(self.interval):
            first = False
            device = self._ref()
            if device is None or device.closed:
                return
            try:
                snap = device.snapshot()
                device._store_snapshot(snap)
                if snap.errors:
                    self.failures += 1
                    log.warning("keep-alive read errors: %s", "; ".join(snap.errors))
            except MicroboxError as e:
                self.failures += 1
                log.warning("keep-alive reading failed: %s", e)
            except Exception:
                log.exception("keep-alive callback failed")
            finally:
                del device
