#!/usr/bin/env python3
"""Start the Nextion emulator + UART bridge (Milestone 0).

Opens a serial-compatible TCP endpoint (the "UART bridge") that the virtual
ESP32 firmware talks to, and a tiny browser page that renders the current
display state (DISP-02). Touch can be injected from the browser via
GET /touch?c=<component>.

Usage:
  python3 run_emulator.py [--host 127.0.0.1] [--port 5000] [--http 8080] [--hmi nspanel/hmi_sample.json]
"""

import argparse
import http.server
import os
import sys
import threading
import time
import urllib.parse

from nspanel import NextionToolsAdapter, UartBridge
from nspanel.hmi import Hmi

STATE = {"emu": None, "bridge": None}


def render_page(emu):
    p = emu.hmi.pages.get(emu.hmi.current)
    rows = "".join(
        f"<tr><td>{c.name}</td><td>{c.type}</td><td>val={c.val}</td><td>{c.txt}</td></tr>"
         for c in p.components.values()
      )
    return (
        "<!doctype html><title>NSPanel emu</title>"
        f"<h1>NSPanel emu -- page {emu.hmi.current} ({p.name})</h1>"
        f"<p>res {emu.hmi.resolution} &middot; brightness {emu.brightness} "
        f"&middot; asleep {emu.asleep} &middot; flash {len(emu.tft_flash)} bytes</p>"
        "<table border=1 cellpadding=3>"
        "<tr><th>comp</th><th>type</th><th>val</th><th>txt</th></tr>"
        f"{rows}</table>"
        "<p><a href='/refresh'>refresh</a> &middot; "
        "<a href='/touch?c=btn0'>touch btn0</a> &middot; "
        "<a href='/touch?c=btn1'>touch btn1</a></p>"
      )


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        emu, bridge = STATE["emu"], STATE["bridge"]
        q = urllib.parse.urlparse(self.path)
        if q.path == "/touch":
            comp = urllib.parse.parse_qs(q.query).get("c", [""])[0]
            emu.touch(comp)
            if bridge is not None:
                bridge.push(emu.drain())
            body = b"ok touch " + comp.encode("latin-1")
        elif q.path in ("/refresh", "/", ""):
            body = render_page(emu).encode("latin-1")
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)  # startup lines visible under `docker logs`
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Nextion emulator + UART bridge")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5000, help="UART bridge TCP port")
    ap.add_argument("--http", type=int, default=8080, help="browser render port")
    ap.add_argument("--hmi", default=os.path.join("nspanel", "hmi_sample.json"))
    ap.add_argument("--hmi-path", default=None,
        help="real NSPanel .HMI (Nextion Editor binary) for the real engine, "
              "e.g. displays/hmi/nspanel_landscape.hmi; without it the stand-in Hmi is built")
    ap.add_argument("--backend", choices=["auto", "tools", "core"], default="auto",
        help="auto: real nextion-tools Display if importable, else the core; "
             "tools: force the real engine; core: force the stand-in")
    ap.add_argument("--start-page", default="home",
        help="page to show on the real display after bring-up (real firmware "
                "sends this after the boot splash); empty to stay on the splash")
    a = ap.parse_args()

    try:
        emu = NextionToolsAdapter(Hmi.load(a.hmi), hmi_path=a.hmi_path, prefer=a.backend)
    except Exception as e:
        print(f"Could not bring up backend {a.backend!r}: {e}")
        raise SystemExit(1)
    bridge = UartBridge(emu, host=a.host, port=a.port).start()
    STATE["emu"], STATE["bridge"] = emu, bridge
    print(f"Backend: {emu.backend}" + (f"   ({emu.reason})" if emu.reason else ""))
    print(f"UART bridge (serial-compatible) on tcp://{a.host}:{bridge.port}")
    print("Press Ctrl-C to stop.")

    # On real hardware the firmware sends "page N" after the boot splash to
    # reach the UI. With no firmware (Milestone 1) the display sits on 'boot';
    # start on a real UI page so the browser shows something to click.
    if emu.real and a.start_page:
        try:
            emu.feed(("page " + a.start_page).encode("latin-1") + b"\xff\xff\xff")
            for _ in range(10):
                bridge.advance(100)
            print(f"Started on page {a.start_page!r} (live: {emu._display.page})")
        except Exception as e:
            print(f"(could not start on page {a.start_page!r}: {e!r})")

    # DISP-02: when the real engine is up, serve nextion-tools' interactive
    # Viewer (live 480x320 PNG screen + click-to-touch). The stand-in core has
    # no nextion-tools Display to render, so it keeps the inspection table.
    viewer = None
    if emu.real:
        try:
            from nextion_tools.emu.viewer import Viewer
            viewer = Viewer(emu._display, host=a.host, port=a.http)
            print(f"Browser render (real screen) on {viewer.url}")
        except Exception as e:
            print(f"(real viewer unavailable: {e!r}; falling back to inspection table)")
            viewer = None

    httpd = None
    if viewer is None:
        try:
            httpd = http.server.ThreadingHTTPServer((a.host, a.http), Handler)
        except OSError:
            print(f"(http port {a.http} unavailable; browser render skipped)")
        if httpd is not None:
            print(f"Browser render (inspection table) on http://{a.host}:{a.http}   (touch: /touch?c=btn0)")
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

    try:
        while True:
            time.sleep(0.5)
            try:
                bridge.advance(500)          # fire display timers (DISP-06)
            except Exception:
                pass
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        bridge.close()
        if viewer is not None:
            viewer.close()
        if httpd is not None:
            httpd.shutdown()


if __name__ == "__main__":
    main()
