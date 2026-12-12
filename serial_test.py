#!/usr/bin/env python3
"""Serial test program for the Nextion emulator (Milestone 0, step 4-6).

Connects to a running UartBridge (or starts one in-process), sends a
representative sequence of Nextion commands, and prints the responses. This is
the "connect a serial test program to the emulator" step of Milestone 0.

Usage:
  python3 serial_test.py [host] [port]
Defaults to 127.0.0.1:5000. If no bridge is listening, starts one in-process.
"""

import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from nspanel import NextionEmulator, UartBridge          # noqa: E402
from nspanel.hmi import Hmi                               # noqa: E402

HMI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nspanel", "hmi_sample.json")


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
    return bytes(buf).decode("latin-1", "replace")


def run(host, port):
    # Try to connect to a running bridge; otherwise start one in-process.
    try:
        s = socket.create_connection((host, port), timeout=1.0)
        bridge = None
        print(f"connected to bridge at {host}:{port}")
    except OSError:
        e = NextionEmulator(Hmi.load(HMI))
        bridge = UartBridge(e, host=host, port=port).start()
        s = socket.create_connection((bridge.addr[0], bridge.addr[1]), timeout=5)
        print(f"no bridge listening; started in-process at {bridge.addr[0]}:{bridge.addr[1]}")

    def show(label, s_cmd, token):
        s.sendall(s_cmd.encode("latin-1") + b"\x00")
        resp = recv_until(s, token, 5)
        print(f"  {label:18} '{s_cmd}'  ->  {resp.strip()!r}")

    print("\n-- representative Nextion command sequence --")
    show("page change", "page 1", b"ok\r")
    show("text update", 'txt_title.txt="Hello"', b"ok\r")
    show("value update", "slider0.val=77", b"ok\r")
    show("brightness", "brightness=100", b"ok\r")
    show("sleep", "sleep 1", b"ok\r")
    show("get value", "get slider0.val", b"77\r")
    show("get version", "get version", b"1.0\r")
    show("invalid cmd", "boguscmd", b"error\r")

    if bridge is not None:
        print("\n-- touch simulation (out-of-band) --")
        bridge.simulate_touch("btn0")
        data = recv_until(s, b"btn0-\r", 5)
        print(f"  touch btn0            ->  {data.strip()!r}")
    else:
        print("\n-- touch: run with a bridge to inject a touch event --")

    print("\n-- .TFT (D7) upload handshake --")
    s.sendall(b"D7:6\x00")
    print("  D7:6                  ->  " + recv_until(s, b"Ready to receive", 5).strip() + "\r")
    s.sendall(b"ABCDEF")
    print("  (6 bytes)             ->  " + recv_until(s, b"Complete download", 5).strip() + "\r")

    s.close()
    if bridge is not None:
        bridge.close()
    print("\ndone.")


if __name__ == "__main__":
    host = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 5000
    run(host, port)
