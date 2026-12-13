"""Milestone 0 self-check: Nextion compatibility proof.

Runs the full acceptance flow two ways and asserts observable behaviour:
  1. core-level   -- deterministic, no sockets.
  2. over-the-wire -- a serial test program connects to the UartBridge (TCP).

Usage:  python3 tests/test_milestone0.py       (exits non-zero on any failure)
"""

import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nspanel import NextionEmulator, UartBridge           # noqa: E402
from nspanel.hmi import Hmi                                # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    tag = "PASS" if cond else "FAIL"
    extra = ("   -> " + detail) if detail else ""
    print(f"   [{tag}] {name}{extra}")
    return cond


def new_emu():
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "nspanel", "hmi_sample.json",
     )
    return NextionEmulator(Hmi.load(path))


def cmd(emu, s):
    return emu.feed(s.encode("latin-1") + b"\x00")


# --- 1. core-level acceptance ---
def test_core():
    print("core-level:")
    e = new_emu()
    check("DISP-01/02 load HMI + initial page",
          e.hmi.current == 0 and "btn0" in e.hmi.pages[0].components)

    check("DISP-03/04 page change acked", cmd(e, "page 1") == b"ok\r")
    check("DISP-03/04 text update acked", cmd(e, 'txt_title.txt="Hello"') == b"ok\r")
    check("DISP-04 text state updated",
          e.hmi.pages[1].components["txt_title"].txt == "Hello")
    check("DISP-03/04 val update acked", cmd(e, "slider0.val=77") == b"ok\r")
    check("DISP-04 val state updated",
          e.hmi.pages[1].components["slider0"].val == 77)

    check("brightness command acked", cmd(e, "brightness=100") == b"ok\r")
    check("brightness state stored", e.brightness == 100)
    check("sleep command acked", cmd(e, "sleep 1") == b"ok\r")
    check("sleep state stored", e.asleep is True)

    check("DISP-03 get query returns value", cmd(e, "get slider0.val") == b"77\r")
    check("version query returns hmi version", cmd(e, "get version") == b"1.0\r")
    check("unknown component prop -> error", cmd(e, "nope.val=1") == b"error\r")

    e.touch("btn0")
    out = e.drain()
    check("DISP-05 touch press+release",
          b"btn0+\r" in out and b"btn0-\r" in out, out.decode("latin-1"))

     # .TFT upload handshake (DISP-07)
    ready = cmd(e, "D7:5")
    check("DISP-07 d7 handshake ready", b"Ready to receive" in ready)
    done = e.feed(b"ABCDE")
    check("DISP-07 d7 complete + stored",
          b"Complete download" in done and len(e.tft_flash) == 5)

      # DISP-07 against a REAL NSPanel .TFT when one is present (fetched from
      # source, not vendored): stream the real bytes over the D7 download
      # protocol and require the flash to hold them. SKIP -- never fake -- when absent.
    import glob
    tfts = sorted(glob.glob(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
         "displays", "tft", "*.tft")))
    if tfts:
        real = open(tfts[0], "rb").read()
        e2 = new_emu()
        rdy = e2.feed(("D7:%d" % len(real)).encode("latin-1") + b"\xff\xff\xff")
        streamed = b""
        for i in range(0, len(real), 4096):
            streamed += e2.feed(real[i:i + 4096])
            if b"Complete download" in streamed:
                break
        check("DISP-07 real .TFT handshake (%d B, %s)"
              % (len(real), os.path.basename(tfts[0])),
              b"Ready to receive" in rdy and e2.tft_flash == real
              and b"Complete download" in streamed,
              "flash=%d/%d complete=%s"
              % (len(e2.tft_flash), len(real), b"Complete download" in streamed))


# --- 2. over-the-wire acceptance (serial test program <-> UartBridge) ---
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
    print("over-the-wire (serial test program):")
    e = new_emu()
    bridge = UartBridge(e, host="127.0.0.1", port=0).start()
    host, port = bridge.addr

    s = socket.create_connection((host, port), timeout=5)

    def send_and_read(s_cmd, token):
        s.sendall(s_cmd.encode("latin-1") + b"\x00")
        return token in recv_until(s, token, 5)

    check("wire page change", send_and_read("page 1", b"ok\r"))
    check("wire text update", send_and_read('txt_title.txt="OverTheWire"', b"ok\r"))
    check("wire val update", send_and_read("slider0.val=42", b"ok\r"))
    check("wire get value", send_and_read("get slider0.val", b"42\r"))
    check("wire unknown -> error", send_and_read("boguscmd", b"error\r"))

      # touch on the same connection (out-of-band injection)
    bridge.simulate_touch("btn0")
    data = recv_until(s, b"btn0-\r", 5)
    check("wire touch press+release", b"btn0+\r" in data and b"btn0-\r" in data,
          data.decode("latin-1"))
    s.close()

    bridge.close()


def main():
    print("=== Milestone 0: Nextion compatibility proof ===")
    try:
        test_core()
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
