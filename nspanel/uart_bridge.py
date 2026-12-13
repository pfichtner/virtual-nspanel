"""UART bridge: expose a NextionEmulator over a serial-compatible TCP endpoint.

The virtual ESP32 firmware talks to this endpoint exactly as it would to a
physical Nextion display. Touch events are injected out-of-band via
simulate_touch() (a real deployment drives this from the browser UI).

Milestone 6 (PRD Stage 8): a bounded UART tap records both directions at this
seam -- the one place every byte crosses whatever engine is behind it (the
real nextion-tools Display or the stand-in core). Byte counters are exact;
frame parsing is best-effort inspection (see UartTap).
"""

from __future__ import annotations

import collections
import socket
import threading
import time

# Display -> MCU response first bytes (Nextion serial protocol).
_TX_KINDS = {
    0x01: "ok",
    0x1A: "invalid_instruction_or_name",
    0x1E: "invalid_variable_name",   # 0x1E..0x20 are the 0x1A family in some refs
    0x66: "page_report",
    0x65: "touch_event",
    0x88: "startup",
    0x91: "sensor_int",
    0x92: "sensor_text",
    0x93: "sensor_close",
    0x94: "sensor_float",
}


def _preview(data, limit=160):
    text = data.decode("latin-1")
    text = "".join(ch if 32 <= ord(ch) < 127 or ch in "\t" else "." for ch in text)
    return text[:limit] + ("..." if len(text) > limit else "")


def _classify(direction, frame):
    """One inspection record for a terminated frame (terminator stripped)."""
    rec = {"kind": "command" if direction == "rx" else "response",
           "text": _preview(frame)}
    if direction == "tx" and frame:
        rec["kind"] = _TX_KINDS.get(frame[0], "data")
        if frame[0] == 0x66 and len(frame) > 1:
            rec["page_id"] = frame[1]
        elif frame[0] == 0x65 and len(frame) > 2:
            rec["page_id"], rec["component_id"], rec["event"] = frame[1], frame[2], frame[3] if len(frame) > 3 else None
        elif frame[0] in (0x91, 0x92, 0x93, 0x94) and b"\x00" in frame:
            rec["key"] = frame[1:].split(b"\x00", 1)[0].decode("latin-1", "ignore")
    return rec


def _split_frames(buf, direction):
    """(frames, rest): split complete frames off `buf`.

    MCU -> display commands are text terminated by FF FF FF (real firmware)
    or a single NUL (the stand-in core's legacy terminator). Display -> MCU
    frames are FF-terminated; the stand-in core instead emits CR-terminated
    text lines, accepted only when no FF frame is pending in this chunk
    (a binary sensor value can legitimately contain a CR byte).
    """
    frames = []
    while buf:
        cuts = []
        pos = buf.find(b"\xff\xff\xff")
        if pos != -1:
            cuts.append((pos, 3))
        if direction == "rx":
            pos = buf.find(b"\x00")
            if pos != -1:
                cuts.append((pos, 1))
        elif pos == -1:
            # CR fallback only when no FF frame is buffered (core text replies).
            pos = buf.find(b"\r")
            if pos != -1:
                cuts.append((pos, 2 if buf[pos:pos + 2] == b"\r\n" else 1))
        if not cuts:
            break
        pos, length = min(cuts)
        frames.append(bytes(buf[:pos]))
        buf = buf[pos + length:]
    return frames, buf


class UartTap:
    """Bounded record of UART traffic in both directions (Stage 8 inspection).

    `rx` is MCU -> display, `tx` display -> MCU. Partial frames are carried
    across chunks; a trailing partial frame at snapshot time is not counted
    as a frame (byte counters always include it).
    """

    def __init__(self, capacity=500):
        self._lock = threading.Lock()
        self._records = collections.deque(maxlen=capacity)
        self._partial = {"rx": bytearray(), "tx": bytearray()}
        self.rx_bytes = self.tx_bytes = 0
        self.rx_frames = self.tx_frames = 0
        self.tx_errors = 0          # 0x1A-family responses
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%S")

    def record(self, direction, data):
        if not data:
            return
        with self._lock:
            if direction == "rx":
                self.rx_bytes += len(data)
            else:
                self.tx_bytes += len(data)
            self._partial[direction] += data
            frames, self._partial[direction] = _split_frames(bytes(self._partial[direction]), direction)
            parsed = []
            for frame in frames:
                if not frame:
                    continue
                rec = _classify(direction, frame)
                parsed.append(rec)
                if direction == "rx":
                    self.rx_frames += 1
                else:
                    self.tx_frames += 1
                    if rec["kind"] == "invalid_instruction_or_name":
                        self.tx_errors += 1
            self._records.append({
                "time": time.strftime("%H:%M:%S"),
                "dir": direction,
                "bytes": len(data),
                "frames": parsed,
                "text": _preview(data),
            })

    def snapshot(self, limit=50):
        with self._lock:
            return {
                "started_at": self.started_at,
                "rx_bytes": self.rx_bytes,
                "tx_bytes": self.tx_bytes,
                "rx_frames": self.rx_frames,
                "tx_frames": self.tx_frames,
                "tx_errors": self.tx_errors,
                "partial_rx_bytes": len(self._partial["rx"]),
                "partial_tx_bytes": len(self._partial["tx"]),
                "records": list(self._records)[-limit:],
            }


class UartBridge:
    # One MCU connection at a time.
    # `emu` may be None at start(): callers bind the port first (so a client
    # without reconnect logic, e.g. QEMU/QEMU-proxy, never races the slow
    # engine bring-up) and assign the engine right after; _pump waits for it.

    def __init__(self, emu, host="127.0.0.1", port=0):
        self.emu = emu
        self.host = host
        self.port = port
        self._srv = None
        self._client = None
        self._lock = threading.Lock()
        self._thread = None
        self.tap = UartTap()

    @property
    def addr(self):
        return (self.host, self.port)

    def tap_snapshot(self, limit=50):
        return self.tap.snapshot(limit)

    def start(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.host, self.port))
        s.listen(1)
        self._srv = s
        self.port = s.getsockname()[1]
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self

    def _accept_loop(self):
        while True:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            with self._lock:
                self._client = conn
            threading.Thread(target=self._pump, args=(conn,), daemon=True).start()

    def _pump(self, conn):
        try:
            while self.emu is None:      # port bound before engine bring-up
                time.sleep(0.02)
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                self.tap.record("rx", data)
                self._write(self.emu.feed(data))
        finally:
            with self._lock:
                if self._client is conn:
                    self._client = None

    def _write(self, data):
        if not data:
            return
        self.tap.record("tx", data)
        with self._lock:
            c = self._client
            if c is None:
                return
            try:
                c.sendall(data)
            except OSError:
                pass

    # Write bytes to the connected MCU (used for out-of-band events).
    def push(self, data):
        self._write(data)

    def simulate_touch(self, comp_name):
        self.emu.touch(comp_name)
        self.push(self.emu.drain())

    def advance(self, ms):
        """Fire the display's internal timers (DISP-06); push any output to the MCU.
        A running deployment calls this on a periodic loop."""
        self.push(self.emu.tick(ms))

    def close(self):
        if self._srv:
            self._srv.close()
        with self._lock:
            if self._client:
                try:
                    self._client.close()
                except OSError:
                    pass
                self._client = None
