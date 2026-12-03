"""Serial transport: one command in flight at a time, shared between threads."""

from __future__ import annotations

import logging
import threading
import time
from typing import Protocol

from .errors import NoReplyError, ProtocolError
from .protocol import encode, parse_codes

log = logging.getLogger("pymxr")

BAUDRATE = 19200


class SerialLike(Protocol):
    """The subset of ``serial.Serial`` used by pymxr."""

    @property
    def in_waiting(self) -> int: ...

    def read(self, size: int = 1) -> bytes: ...

    def write(self, data: bytes, /) -> int | None: ...

    def flush(self) -> None: ...

    def close(self) -> None: ...


def open_serial(port: str) -> SerialLike:
    """Open ``port`` (``COM3``, ``/dev/ttyUSB0`` or a pyserial URL) at 19200 8N1."""
    import serial  # imported lazily so the simulator works without a port

    ser: SerialLike = serial.serial_for_url(
        port,
        baudrate=BAUDRATE,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=0.02,
        write_timeout=2.0,
        xonxoff=False,
        rtscts=False,
        dsrdtr=False,
    )
    return ser


class Transport:
    """Sends one command and reads its reply, serialised by a lock.

    The device answers only the last of several commands sent back to back,
    so commands must never be pipelined; the lock guarantees that across
    threads (e.g. the keep-alive poller and user code).
    """

    def __init__(self, port: SerialLike, *, timeout: float = 1.0) -> None:
        self._port = port
        self.timeout = timeout
        self.lock = threading.RLock()
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def query(
        self,
        command: str,
        arg: str | int | None = None,
        *,
        timeout: float | None = None,
        end_marker: str | None = None,
    ) -> str:
        """Send a command and return the raw reply text.

        The read ends at the first ``\\r\\n``-terminated line that carries an
        ``[ERR:..]`` block, or, if ``end_marker`` is given, once that marker
        and a line end have been received (used for the multi-line GRPT).
        """
        payload = encode(command, arg)
        limit = self.timeout if timeout is None else timeout
        with self.lock:
            if self._closed:
                raise NoReplyError("transport is closed")
            stale = self._drain()
            if stale:
                log.warning("discarding unexpected bytes %r", stale)
            log.debug("TX %s", payload.decode("ascii"))
            self._port.write(payload)
            self._port.flush()
            raw = self._read(limit, end_marker)
            log.debug("RX %r", raw)
        if not raw:
            raise NoReplyError(f"no reply to {payload.decode('ascii')} within {limit:.1f} s")
        return raw

    def _read(self, limit: float, end_marker: str | None) -> str:
        buf = b""
        marker = end_marker.encode("ascii") if end_marker else None
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            n = self._port.in_waiting
            chunk = self._port.read(n if n else 1)
            if not chunk:
                continue
            buf += chunk
            if not buf.endswith(b"\n"):
                continue
            if marker is not None:
                if marker in buf:
                    return buf.decode("latin-1")
            elif parse_codes(buf.decode("latin-1")) is not None:
                return buf.decode("latin-1")
        if buf:
            raise ProtocolError(f"incomplete reply {buf.decode('latin-1')!r}")
        return ""

    def _drain(self) -> bytes:
        buf = b""
        while n := self._port.in_waiting:
            buf += self._port.read(n)
        return buf

    def close(self) -> None:
        with self.lock:
            if not self._closed:
                self._closed = True
                self._port.close()
