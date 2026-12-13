"""Minimal Nextion-compatible display emulator core.

Implements the subset of the Nextion serial protocol observed in Sonoff
NSPanel / Tasmota firmware. It emulates the display's *externally observable*
behaviour over UART; it does NOT execute arbitrary compiled .TFT images
(it ingests the D7 download bytes into flash but renders from the .HMI, not the
compiled image -- see PRD DISP-09/DISP-10). The .TFT D7 upload handshake is real
and validated against a real .TFT; only execution is out of scope (DISP-07).
"""

from __future__ import annotations

import re

from .hmi import Hmi

CMD_TERM = b"\x00"                        # legacy stand-in terminator (our tests / serial_test.py)
CMD_TERM_FF = b"\xff\xff\xff"           # the real Nextion firmware terminator (NX4832F035 / Tasmota)
OK = b"ok\r"
ERR = b"error\r"
D7_READY = b"Ready to receive"        # .TFT (D7) download handshake tokens
D7_DONE = b"Complete download"

# Nextion built-in timer objects timer0..timer7: `timerN=val` (ms) starts a periodic
# timer; `timer0=0` stops it. DISP-06.
_TIMER_RE = re.compile(r"timer([0-7])(?:\.val)?$")


def _unquote(s):
    s = s.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


def _next_command(buf):
    """Split off the next command ended by \x00 or \xff\xff\xff (whichever
    ends first): (cmd, rest), or (None, buf) when no full command is present.
    Real firmware terminates with FF FF FF; the stand-in core also accepts \x00."""
    cut = None
    for pos, length in ((buf.find(b"\x00"), 1), (buf.find(b"\xff\xff\xff"), 3)):
        if pos != -1 and (cut is None or pos < cut[0]):
            cut = (pos, length)
    if cut is None:
        return None, buf
    pos, length = cut
    return buf[:pos], buf[pos + length:]


class NextionEmulator:
    """Process incoming UART bytes, maintain state, emit responses + touch."""

    def __init__(self, hmi):
        self.hmi = hmi
        self.out = bytearray()
        self.touch_log = []            # components that have been touched
        self.tft_flash = bytearray()    # simulated display flash (DISP-07)
        self._d7 = None                # pending .TFT download
        self._pending = bytearray()
        self.brightness = 0xFF
        self.asleep = False
        self.dim = False
        self.event_log = []              # (kind, name) events that fired (DISP-06)
        self._timers = {}                # timer name -> [period_ms, remaining_ms]
        self._handlers = {}              # kind ('page'/'touch'/'timer'/'*') -> [handlers]
        self._feeding = False            # true while feed() runs; a nested feed() won't drain

    # --- output helpers ---
    def _ok(self):
        self.out += OK

    def _err(self):
        self.out += ERR

    def drain(self):
        b = bytes(self.out)
        self.out = bytearray()
        return b

    # --- input ---
    def feed(self, data):
        """Consume `data`; return output produced, unless nested (a tick handler)."""
        nested = self._feeding
        self._feeding = True
        try:
            self._feed_run(data)
        finally:
            self._feeding = nested
        return b"" if nested else self.drain()

    def _feed_run(self, data):
        """Process `data`'s commands, appending output to self.out (drained by caller)."""
        if self._d7 is not None:            # in .TFT download mode
            self._feed_d7(data)
            return
        self._pending += data
        buf = self._pending
        self._pending = bytearray()
        while True:
            cmd, buf = _next_command(buf)
            if cmd is None:
                break
            self._run_command(cmd)
        self._pending = buf
        pass   # outermost feed()/tick() drains self.out

    # --- command dispatch ---
    def _run_command(self, raw):
        s = raw.replace(b"\x00", b"").decode("latin-1").strip()
        if not s:
            return
        if s.lower().startswith("d7"):
            self._start_d7(s)
            return
        if "=" in s:
            key, _, arg = s.partition("=")
        else:
            parts = s.split(None, 1)
            key, arg = parts[0], (parts[1] if len(parts) > 1 else "")
        key, arg = key.strip(), arg.strip()

        # global display controls
        if key == "page":
            self._do_page(arg)
            return
        if key in ("brightness", "bright"):
            self._do_brightness(arg)
            return
        if key == "sleep":
            self._do_sleep(arg)
            return
        if key in ("dim", "backlight"):
            self.dim = arg.strip().lower() in ("1", "on", "true", "yes")
            self._ok()
            return
        if key == "get":
            self._do_get(arg)
            return
        if key == "touch":                  # explicit touch query (no-op ok)
            self._ok()
            return
        if _TIMER_RE.match(key):               # built-in timer objects (DISP-06)
            self._do_timer(int(_TIMER_RE.match(key).group(1)), arg)
            return

        # component attribute: comp.prop
        if "." not in key:
            self._err()
            return
        comp_name, prop = key.rsplit(".", 1)
        self._set_component(comp_name, prop, arg)

    # --- component resolution ---
    def _find_component(self, name):
        cur = self.hmi.pages.get(self.hmi.current)
        if cur and name in cur.components:
            return cur.components[name]
        for p in self.hmi.pages.values():
            if name in p.components:
                return p.components[name]
        return None

    # --- handlers ---
    def _do_page(self, arg):
        try:
            pid = int(arg)
        except ValueError:
            self._err()
            return
        if pid not in self.hmi.pages:
            self._err()
            return
        self.hmi.current = pid
        self._ok()
        self._fire("page", self.hmi.pages[pid].name)

    def _do_brightness(self, arg):
        try:
            v = int(arg)
        except ValueError:
            self._err()
            return
        self.brightness = max(0, min(255, v))
        self._ok()

    def _do_sleep(self, arg):
        self.asleep = arg.strip().lower() in ("1", "on", "true", "yes")
        self._ok()

    def _do_get(self, arg):
        arg = arg.strip()
        if arg.lower() in ("version", "v"):
            self.out += str(self.hmi.version).encode("latin-1") + b"\r"
            return
        if "." not in arg:
            self.out += b"err\r"
            return
        comp_name, prop = arg.rsplit(".", 1)
        comp = self._find_component(comp_name)
        if comp is None:
            self.out += b"err\r"
            return
        if prop == "txt":
            self.out += comp.txt.encode("latin-1") + b"\r"
        elif prop == "val":
            self.out += str(comp.val).encode("latin-1") + b"\r"
        else:
            self.out += b"err\r"

    def _set_component(self, comp_name, prop, arg):
        comp = self._find_component(comp_name)
        if comp is None:
            self._err()
            return
        if prop == "val":
            try:
                comp.val = int(arg)
            except ValueError:
                try:
                    comp.val = int(arg, 16)
                except ValueError:
                    self._err()
                    return
        elif prop == "txt":
            comp.txt = _unquote(arg)
        else:
            comp.extra[prop] = _unquote(arg)
        self._ok()

    # --- touch ---
    def touch(self, comp_name):
        """Simulate a touch: emit name+ (press) and name- (release)."""
        if self._find_component(comp_name) is None:
            return
        self.out += (comp_name + "+\r").encode("latin-1")
        self.out += (comp_name + "-\r").encode("latin-1")
        self.touch_log.append(comp_name)
        self._fire("touch", comp_name)

    # --- events + timers (DISP-06) ---
    def on_event(self, kind, handler):
        """Register handler(kind, name, emu) for a kind or '*' (every event)."""
        self._handlers.setdefault(kind, []).append(handler)

    def _fire(self, kind, name):
        """Record and dispatch an event; a handler may drive the display via emu."""
        self.event_log.append((kind, name))
        for fn in self._handlers.get(kind, ()):
            fn(kind, name, self)
        for fn in self._handlers.get("*", ()):
            fn(kind, name, self)

    def _do_timer(self, n, arg):
        """timerN=val: nonzero period re-arms a periodic timer; 0 stops it. Decimal, then hex."""
        arg = (arg or "").strip()
        period = None
        try:
            period = int(arg)
        except ValueError:
            try:
                period = int(arg, 16)
            except ValueError:
                period = None
        if period is None:
            self._err()
            return
        self._timers["timer%d" % n] = [period, period]     # [period, remaining]
        self._ok()

    def tick(self, ms):
        """Advance timers by ms; fire each that elapses (re-armed for periodic). One fire/call/timer."""
        self._feeding = True
        try:
            for name in list(self._timers):
                t = self._timers[name]
                if t[0] <= 0:
                    continue
                t[1] -= ms
                if t[1] <= 0:
                    self._fire("timer", name)
                    t[1] += t[0]
        finally:
            self._feeding = False
        return self.drain()

    # --- .TFT (D7) download -- real handshake, stand-in flash (not executed) ---
    def _start_d7(self, s):
        length = None
        if ":" in s:
            try:
                length = int(s.split(":", 1)[1])
            except ValueError:
                length = None
        self._d7 = {"total": length, "got": 0}
        self.out += D7_READY + b"\r"

    def _feed_d7(self, data):
        self.tft_flash += data
        self._d7["got"] += len(data)
        if self._d7["total"] is not None and self._d7["got"] >= self._d7["total"]:
            self._finalize_download()

    def complete_download(self):
        if self._d7 is None:
            self.out += D7_DONE + b"\r"
        else:
            self._finalize_download()

    def _finalize_download(self):
        self.out += D7_DONE + b"\r"
        self._d7 = None
