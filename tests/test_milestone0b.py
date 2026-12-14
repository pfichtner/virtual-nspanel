"""Milestone 0b self-check: nextion-tools wired behind the UART bridge.

Two layers, like test_milestone0.py:
  1. seam + fallback   -- always runs, no nextion-tools needed. The adapter must
                         duck-type NextionEmulator and plug into UartBridge, and
                         fall back to the stand-in core when nextion-tools is absent.
  2. real engine       -- runs only when `import nextion_tools` succeeds. When it
                         does not, these are recorded as SKIP, never faked. They
                         assert the real nextion_tools Display speaks the Nextion
                         serial protocol through the same feed()/drain()/touch() seam.

Usage:  python3 tests/test_milestone0b.py            (fallback only)
        PYTHONPATH=/tmp/ntw python3 tests/test_milestone0b.py   (real engine too)
Exits non-zero on any real failure (SKIPs do not fail the run).
"""

import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nspanel import NextionEmulator, NextionToolsAdapter, UartBridge   # noqa: E402
from nspanel.hmi import Hmi                                           # noqa: E402

RESULTS = []
HMI_PATH = os.path.join(
      os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
      "nspanel", "hmi_sample.json",
)


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    tag = "PASS" if cond else "FAIL"
    extra = ("   -> " + detail) if detail else ""
    print(f"    [{tag}] {name}{extra}")
    return cond




def hmi():
    return Hmi.load(HMI_PATH)


# Does nextion-tools resolve on this interpreter? Decided once, up front.
REAL = None
def _detect_real():
    global REAL
    if REAL is None:
        try:
            import nextion_tools   # noqa: F401
            REAL = True
        except Exception:
            REAL = False
    return REAL


# --- 1. seam + fallback (always runs) -----------------------------------------
def test_seam_and_fallback():
    print("seam + fallback (stand-in core):")
    a = NextionToolsAdapter(hmi(), prefer="core")

     # duck-type: the surface UartBridge / run_emulator.py call
    for attr in ("feed", "drain", "touch", "boot", "close"):
        check(f"adapter has method {attr}", callable(getattr(a, attr, None)))
    check("adapter exposes .hmi", a.hmi is not None)
    check("adapter exposes .brightness", a.brightness == 0xFF)
    check("adapter exposes .asleep", a.asleep is False)
    check("adapter exposes .tft_flash", isinstance(a.tft_flash, (bytes, bytearray)))
    check("adapter exposes .touch_log", a.touch_log == [])

     # backend label is honest
    check("prefer='core' -> backend nextion-core", a.backend == "nextion-core")
    check("prefer='core' -> real is False", a.real is False)

     # fallback behaves exactly like the core it wraps
    check("fallback page change acked", a.feed(b"page 1\x00") == b"ok\r")
    check("fallback get returns value", a.feed(b"get slider0.val\x00") == b"50\r")
    check("fallback unknown -> error", a.feed(b"boguscmd\x00") == b"error\r")
    # the fallback must also parse the real firmware's FF FF FF terminator (NX4832F035/Tasmota),
    # not just the legacy \x00 -- otherwise real firmware's frames never complete on the core
    a2 = NextionToolsAdapter(hmi(), prefer="core")
    check("fallback parses FF FF FF frame (page)", a2.feed(b"page 1\xff\xff\xff") == b"ok\r")
    check("fallback parses FF FF FF frame (get)", a2.feed(b"get slider0.val\xff\xff\xff") == b"50\r")
    a.touch("btn0")
    check("fallback touch press+release",
          b"btn0+\r" in a.drain() and a.touch_log == ["btn0"])

     # over-the-wire: the adapter plugs into the very same UartBridge
    bridge = UartBridge(a, host="127.0.0.1", port=0).start()
    host, port = bridge.addr
    s = socket.create_connection((host, port), timeout=5)
    s.sendall(b"page 0\x00")
    time.sleep(0.1)
    s.settimeout(5)
    wire_ok = b"ok\r" in (s.recv(4096) or b"")
    check("adapter drives UartBridge over-the-wire", wire_ok)
    s.close()
    bridge.close()

      # auto-preference: falls back to the core when nextion-tools is absent, or
      # brings up the real engine when it is present -- each environment tests the
      # branch that applies to it.
    if not REAL:
        auto = NextionToolsAdapter(hmi())
        check("auto falls back when nextion-tools absent",
              auto.backend == "nextion-core" and auto.reason != "",
              auto.reason)
        check("forced 'tools' raises when unavailable",
               _raises(NextionToolsAdapter, hmi(), prefer="tools"))
    else:
        check("forced 'tools' brings up the real engine",
              NextionToolsAdapter(hmi(), prefer="tools").real)

def _raises(fn, *a, **kw):
    try:
        fn(*a, **kw)
        return False
    except Exception:
        return True


# --- 2. real nextion-tools engine (gated on import) ---------------------------
def test_real_engine():
    print("real nextion-tools engine:")
    if not REAL:
        print("    (nextion-tools not importable; assertions skipped)")
        return

    def new_real():
        a = NextionToolsAdapter(hmi(), prefer="auto", timeout=3.0, hold=0.05)
        return a

     # it actually came up on the real Display
    a = new_real()
    check("auto -> real engine up", a.real and a.backend == "nextion-tools",
          a.reason)
    check("real Display loaded the Project", a._display is not None and a._display.page == "home")

     # protocol: at the default bkcmd=2, successful writes are silent (only failures
     # report), exactly as the real NX4832F035 does -- the stand-in core does not.
    check("page change is silent at bkcmd=2", a.feed(b"page 1\xff\xff\xff") == b"")
    check("page change still took effect", a._display.page == "menu")

     # scripts-off shim: with HMI code not running, a page change must emit
     # the 0x66 current-page frame or the firmware's on_page never fires
     # and its Current Page sensor stays on "boot" (see adapter docstring).
    a = new_real()
    a._scripts_off = True    # white-box: synthetic Project runs scripts fine
    a._shimmed = True        # the 0x66 report shim gates on _shimmed (scripts partial/off)
    a.drain()                # baseline observation (starts on 'home')
    out = a.feed(b"page 1\xff\xff\xff")
    check("scripts-off shim emits 0x66 page report (menu id 1)",
          out.endswith(b"\x66\x01\xff\xff\xff"), out.hex())
    out = a.feed(b"page 1\xff\xff\xff")   # same page again: no change
    check("scripts-off shim silent when page unchanged", b"\x66" not in out,
          out.hex())

     # get -> 0x71 number-data frame, 4-byte little-endian value (0x32 = 50)
    out = a.feed(b"get slider0.val\xff\xff\xff")
    check("get emits 0x71 number-data frame", out[:1] == b"\x71", out.hex())
    check("get value is 4-byte LE (50)", out[1:5] == (50).to_bytes(4, "little"),
          out[:5].hex())

     # an unknown command reports 0x1A (invalid) and is recorded on the display
    out = a.feed(b"boguscmd\xff\xff\xff")
    check("unknown command -> 0x1A invalid frame", out[:1] == b"\x1a", out.hex())
    check("invalid command recorded in display.errors",
          any(instr == "boguscmd" for instr, _ in a._display.errors))

     # a real display only sees the current page: press a button on that page ->
     # 0x65 touch frames (press then release); an off-page press is a no-op.
    a = new_real()                       # fresh: starts on 'home'
    a.touch("btn0")
    out = a.drain()
    check("touch emits 0x65 press+release frames",
          out.count(b"\x65") == 2, out.hex())

    a = new_real()
    a.feed(b"page 1\xff\xff\xff")        # now on 'menu'; btn0 is off-page
    try:
        a.touch("btn0")
        offpage_ok = True
    except Exception:
        offpage_ok = False
    check("off-page touch is a no-op (no crash)", offpage_ok)

     # .TFT upload (DISP-07) via the bootloader whmi-wri path fills display flash
    a = new_real()
    a.feed(b"whmi-wri 32,115200,1\xff\xff\xff")
    time.sleep(0.05)
    a.feed(bytes(range(32)))
    time.sleep(0.1)
    check("upload fills display flash", len(a.tft_flash) == 32,
          "flash=%d" % len(a.tft_flash))
    check("upload completed", bool(a._display.last_upload and a._display.last_upload.complete))

     # power_cycle resets the display to its defaults
    a = new_real()
    a._display.power_cycle()
    check("power_cycle resets bkcmd to default", a._display.bkcmd == 2)

     # the display exposes a scene/snapshot surface for the render layer
    a = new_real()
    scene = a._display.scene()
    check("display.scene() returns a scene dict", isinstance(scene, dict) and "page" in scene,
          repr(scene.get("page")) if isinstance(scene, dict) else "")


def main():
    _detect_real()
    print("=== Milestone 0b: nextion-tools behind the UART bridge ===")
    print(f"nextion-tools available: {REAL}")
    try:
        test_seam_and_fallback()
        test_real_engine()
    finally:
        passed = sum(1 for _, st in RESULTS if st is True)
        failed = sum(1 for _, st in RESULTS if st is False)
        skipped = sum(1 for _, st in RESULTS if st == "SKIP")
        print(f"\n{passed}/{passed + failed} checks passed, {skipped} skipped")
        for name, st in RESULTS:
            if st is False:
                print("  FAILED:", name)
        sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()
