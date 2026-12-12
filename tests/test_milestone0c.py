"""Milestone 0c self-check: timers + page/component events (DISP-06).

Closes the milestone0 "partial: page change only" gap. The core engine now fires
three event kinds -- page, touch, timer -- and runs registered handlers; a
handler may drive the display (e.g. feed a 'page' command) through its emu arg.
A deployment drives timer firing via UartBridge.advance() (a periodic tick).

Three layers, like milestone0/0b:
   1. core-level      -- deterministic, no sockets: events fire, handlers run,
                        timers fire on tick and re-arm periodically, timer0=0 stops.
   2. adapter         -- the seam stays uniform: on_event/tick/event_log delegate
                        to the fallback core (always available).
   3. over-the-wire   -- bridge.advance() fires a timer whose handler changes a
                        firmware-visible component, read back with `get`.

Usage:  python3 tests/test_milestone0c.py      (exits non-zero on any failure)
"""

import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nspanel import NextionEmulator, NextionToolsAdapter, UartBridge     # noqa: E402
from nspanel.hmi import Hmi                                             # noqa: E402

RESULTS = []
HMI_PATH = os.path.join(
      os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
      "nspanel", "hmi_sample.json",
)


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    tag = "PASS" if cond else "FAIL"
    if isinstance(detail, bytes):
        detail = detail.decode("latin-1", "replace")
    extra = ("    -> " + detail) if detail else ""
    print(f"      [{tag}] {name}{extra}")
    return cond


def new_emu():
    return NextionEmulator(Hmi.load(HMI_PATH))


def cmd(e, s):
    return e.feed(s.encode("latin-1") + b"\x00")


# --- 1. core-level events + timers -------------------------------------------
def test_core():
    print("core-level events + timers:")

     # page event
    e = new_emu()
    seen = []
    e.on_event("page", lambda k, n, emu: seen.append((k, n)))
    cmd(e, "page 1")
    check("page event fires handler", seen == [("page", "menu")], str(seen))
    check("page event recorded in event_log", ("page", "menu") in e.event_log)

     # touch event
    e = new_emu()
    seen = []
    e.on_event("touch", lambda k, n, emu: seen.append((k, n)))
    e.touch("btn0")
    check("touch event fires handler", seen == [("touch", "btn0")], str(seen))
    check("touch event recorded in event_log", ("touch", "btn0") in e.event_log)

     # periodic timer: start, fire on tick, re-arm
    e = new_emu()
    fires = []
    e.on_event("timer", lambda k, name, emu: fires.append(name))
    check("timer0=100 acked", cmd(e, "timer0=100") == b"ok\r")
    e.tick(50)
    check("no fire before a full period (50<100)", len(fires) == 0, "fires=%d" % len(fires))
    e.tick(60)                            # 110ms total: one fire, re-armed to 100
    check("one fire at 110ms", len(fires) == 1, "fires=%d" % len(fires))
    e.tick(100)                          # another full period: second fire
    check("timer re-arms periodically", len(fires) == 2, "fires=%d" % len(fires))
    check("timer events recorded",
          e.event_log.count(("timer", "timer0")) == 2, str(e.event_log))

     # timer0=0 stops
    e = new_emu()
    fires = []
    e.on_event("timer", lambda k, name, emu: fires.append(name))
    cmd(e, "timer0=50")
    cmd(e, "timer0=0")
    e.tick(1000)
    check("timer0=0 stops the timer", len(fires) == 0, "fires=%d" % len(fires))

     # invalid timer value -> error ('xyz' is neither decimal nor hex)
    e = new_emu()
    check("timer0=xyz -> error", cmd(e, "timer0=xyz") == b"error\r")

     # a timer event can drive the display: handler feeds a page command
    e = new_emu()
    def go(k, name, emu):
        emu.feed(b"page 0\x00")
    e.on_event("timer", go)
    cmd(e, "page 1")                    # move off home
    cmd(e, "timer0=100")                    # arm the timer the handler will fire
    out = e.tick(1000)                  # fire timer0 -> go -> feed "page 0"
    check("timer handler can drive the display (emits ok)", out == b"ok\r", out)
    check("timer handler took effect (back on page 0)", e.hmi.current == 0)

     # '*' handler sees every kind
    e = new_emu()
    kinds = []
    e.on_event("*", lambda k, n, emu: kinds.append(k))
    cmd(e, "page 1")
    e.touch("btn0")
    cmd(e, "timer0=10")
    e.tick(10)
    check("wildcard handler sees all event kinds",
          set(kinds) == {"page", "touch", "timer"}, str(sorted(kinds)))


# --- 2. adapter seam (fallback path, always available) ------------------------
def test_adapter():
    print("adapter seam (fallback core):")
    a = NextionToolsAdapter(Hmi.load(HMI_PATH), prefer="core")
    check("adapter exposes on_event/tick",
          all(callable(getattr(a, m, None)) for m in ("on_event", "tick")))
    check("adapter exposes event_log", isinstance(a.event_log, list))
    fires = []
    a.on_event("timer", lambda k, name, emu: fires.append(name))
    a.feed(b"timer0=100\x00")
    a.tick(100)
    check("adapter tick drives a core timer", len(fires) == 1, "fires=%d" % len(fires))
    check("adapter event_log records the timer",
          ("timer", "timer0") in a.event_log)


# --- 3. over-the-wire: a timer-driven event changes firmware-visible state -----
def recv_until(sock, token, timeout=5.0):
    sock.settimeout(timeout)
    buf = bytearray()
    end = time.time() + timeout
    while token not in buf and time.time() < end:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            break
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


def test_wire():
    print("over-the-wire (bridge.advance fires a timer):")
    e = new_emu()
    led = e.hmi.pages[0].components["led0"]
    e.on_event("timer", lambda k, name, emu: setattr(led, "val", 1))
    cmd(e, "timer0=100")

    bridge = UartBridge(e, host="127.0.0.1", port=0).start()
    s = socket.create_connection(bridge.addr, timeout=5)
    bridge.advance(100)                        # fire timer0 -> handler sets led0.val=1
    s.sendall(b"get led0.val\x00")
    check("timer-driven event changed firmware-visible state",
          b"1\r" in recv_until(s, b"1\r", 5))
    s.close()
    bridge.close()


def main():
    print("=== Milestone 0c: timers + page/component events (DISP-06) ===")
    try:
        test_core()
        test_adapter()
        test_wire()
    finally:
        passed = sum(1 for _, ok in RESULTS if ok)
        total = len(RESULTS)
        print(f"\n{passed}/{total} checks passed")
        for name, ok in RESULTS:
            if not ok:
                print("  FAILED:", name)
        sys.exit(0 if passed == total else 1)


if __name__ == "__main__":
    main()
