"""UART bridge: expose a NextionEmulator over a serial-compatible TCP endpoint.

The virtual ESP32 firmware talks to this endpoint exactly as it would to a
physical Nextion display. Touch events are injected out-of-band via
simulate_touch() (a real deployment drives this from the browser UI).
"""

from __future__ import annotations

import socket
import threading


class UartBridge:
    # One MCU connection at a time.

    def __init__(self, emu, host="127.0.0.1", port=0):
        self.emu = emu
        self.host = host
        self.port = port
        self._srv = None
        self._client = None
        self._lock = threading.Lock()
        self._thread = None

    @property
    def addr(self):
        return (self.host, self.port)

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
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                self._write(self.emu.feed(data))
        finally:
            with self._lock:
                if self._client is conn:
                    self._client = None

    def _write(self, data):
        if not data:
            return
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
