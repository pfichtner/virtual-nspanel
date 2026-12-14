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
import html
import http.server
import json
import os
import sys
import threading
import time
import urllib.parse

from nspanel import NextionToolsAdapter, UartBridge
from nspanel.hmi import Hmi
from viewer_page import VIEWER_PAGE

STATE = {"emu": None, "bridge": None}


def debug_payload(emu, bridge):
    """Stage 8 UART-inspection snapshot (both engines record at the bridge).

    Served on the inspection HTTP port in stand-in mode; in real-engine mode
    the nextion-tools Viewer owns that port (its /state is the other UART
    surface), so a sidecar server offers the same payload at --http+1.
    """
    return json.dumps({
        "backend": getattr(emu, "backend", None),
        "real": bool(getattr(emu, "real", False)),
        "tap": bridge.tap_snapshot() if bridge is not None else None,
    })


class DebugHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if urllib.parse.urlparse(self.path).path == "/debug.json":
            body = debug_payload(STATE["emu"], STATE["bridge"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


def render_page(emu):
    """Stand-in (no-render) inspection page, styled with the same tokens as
    VIEWER_PAGE (:8080 real engine) so fallback mode looks like the same
    product. All interpolated values are HTML-escaped."""
    p = emu.hmi.pages.get(emu.hmi.current)
    esc = html.escape
    rows = "".join(
        f"<tr><td>{esc(str(c.name))}</td><td>{esc(str(c.type))}</td>"
        f"<td class='num'>val={esc(str(c.val))}</td><td>{esc(str(c.txt))}</td></tr>"
         for c in p.components.values()
      )
    tap = STATE["bridge"].tap_snapshot(1) if STATE.get("bridge") is not None else None
    tap_line = (f"rx {tap['rx_bytes']}B/{tap['rx_frames']}f "
                f"tx {tap['tx_bytes']}B/{tap['tx_frames']}f errors {tap['tx_errors']}"
                if tap else "-")
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>Virtual NSPanel — stand-in display</title><style>"
        ":root{--bg:#f4f4f1;--fg:#1d1d1b;--muted:#5c5c56;--panel:#fff;--line:#dbdad3;"
        "--accent:#0b6bcb;--bezel:#0b0b0b;--code-bg:#151513;--code-fg:#dcdcd2}"
        "@media (prefers-color-scheme: dark){:root{--bg:#141413;--fg:#ececea;--muted:#a8a8a0;"
        "--panel:#20201e;--line:#373731;--accent:#6aa9f0;--bezel:#050505;--code-bg:#0c0c0b}}"
        "*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);"
        "font:14px/1.45 system-ui,-apple-system,'Segoe UI',sans-serif}"
        ".topbar{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;padding:12px 18px;"
        "border-bottom:1px solid var(--line)}"
        ".topbar h1{font-size:17px;margin:0}.sub{color:var(--muted);font-size:12px}"
        ".pill{display:inline-flex;gap:6px;align-items:center;border:1px solid var(--line);"
        "background:var(--panel);border-radius:999px;padding:3px 12px;font-size:12px;font-weight:600;color:var(--muted)}"
        ".pill .dot{width:8px;height:8px;border-radius:50%;background:var(--accent)}"
        ".pill strong{color:var(--fg)}"
        "main{max-width:1100px;margin:0 auto;padding:16px 18px;display:grid;gap:16px}"
        ".card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px}"
        ".card h2{font-size:11px;letter-spacing:.14em;text-transform:uppercase;color:var(--muted);margin:0 0 10px}"
        ".note{background:var(--code-bg);color:var(--code-fg);border-radius:10px;padding:10px 12px;"
        "font-size:12.5px}.note a{color:var(--accent)}"
        "table{border-collapse:collapse;width:100%}th,td{border:1px solid var(--line);padding:5px 10px;text-align:left}"
        "th{color:var(--muted);font-size:11px;letter-spacing:.1em;text-transform:uppercase}"
        "tbody tr:nth-child(even){background:color-mix(in srgb,var(--bg) 65%,transparent)}"
        ".num{font-variant-numeric:tabular-nums;white-space:nowrap}"
        ".btn{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);background:var(--panel);"
        "color:var(--fg);border-radius:999px;padding:6px 14px;font-size:12px;font-weight:650;text-decoration:none}"
        ".btn:hover{border-color:var(--accent);color:var(--accent)}"
        ".btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}"
        ".row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}"
        ".hw-btn[aria-pressed=\"true\"]{background:var(--accent);border-color:var(--accent);color:#fff}"
        ".hw-btn{touch-action:none;user-select:none}"
        "</style></head><body>"
        "<header class='topbar'><div><h1>Virtual NSPanel</h1>"
        "<div class='sub'>stand-in engine — no rendered frame; use the real engine for the live display</div></div>"
        "<span class='pill'><span class='dot'></span>page <strong>"
        f"{esc(str(emu.hmi.current))} ({esc(str(p.name))})</strong></span>"
        f"<span class='pill'>res <strong>{esc(str(emu.hmi.resolution))}</strong></span>"
        f"<span class='pill'>brightness <strong>{esc(str(emu.brightness))}</strong></span>"
        f"<span class='pill'>asleep <strong>{esc(str(emu.asleep))}</strong></span>"
        f"<span class='pill'>flash <strong>{len(emu.tft_flash)} B</strong></span></header>"
        "<main><section class='card'><div class='note'>UART tap: "
        f"{esc(tap_line)} &middot; <a href='/debug.json'>/debug.json</a></div></section>"
        "<section class='card'><h2>Components</h2><table>"
        "<thead><tr><th>comp</th><th>type</th><th>val</th><th>txt</th></tr></thead>"
        f"<tbody>{rows}</tbody></table></section>"
        "<section class='card row'><a class='btn primary' href='/refresh'>Refresh</a> "
        "<a class='btn' href='/touch?c=btn0'>Touch btn0</a> "
        "<a class='btn' href='/touch?c=btn1'>Touch btn1</a></section>"
        "<section class='card row' aria-label='Hardware buttons below the display'>"
        f"<button type='button' class='btn hw-btn' id='hw-left' data-hw-button='left' aria-pressed='false' "
        f"title='Hold to press (z)'>Left button (hold)</button>"
        f"<button type='button' class='btn hw-btn' id='hw-right' data-hw-button='right' aria-pressed='false' "
        f"title='Hold to press (x)'>Right button (hold)</button>"
        "<span class='note'>hardware buttons publish to the dashboard; hold = press, release = let go</span></section>"
        "<script>const HW_URL=(()=>{const D=" + json.dumps(STATE.get("dashboard_url", "auto")) + ";"
        "return D===''?null:(D==='auto'?location.protocol+'//'+location.hostname+':8090/api/hw-button':D.replace(/\\/+$/,'')+'/api/hw-button')})();"
        "const HB={left:document.getElementById('hw-left'),right:document.getElementById('hw-right')};"
        "if(!HW_URL)for(const s in HB){HB[s].disabled=true;HB[s].title='Hardware buttons need the dashboard'}"
        "let held={left:false,right:false},chain=Promise.resolve();"
        "function hwB(side,pressed){if(!HW_URL||held[side]===pressed)return;held[side]=pressed;"
        "HB[side].setAttribute('aria-pressed',String(pressed));"
        "chain=chain.then(()=>fetch(HW_URL,{method:'POST',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({button:side,pressed})})).catch(()=>{held[side]=false;HB[side].setAttribute('aria-pressed','false')})}"
        "for(const side of['left','right']){const el=HB[side];"
        "el.addEventListener('pointerdown',e=>{if(e.pointerType==='mouse'&&e.button!==0)return;"
        "try{el.setPointerCapture(e.pointerId)}catch(err){}hwB(side,true);e.preventDefault()});"
        "const rel=()=>{if(held[side])hwB(side,false)};"
        "el.addEventListener('pointerup',rel);el.addEventListener('pointercancel',rel);"
        "el.addEventListener('lostpointercapture',rel);el.addEventListener('contextmenu',e=>e.preventDefault())}"
        "addEventListener('blur',()=>{hwB('left',false);hwB('right',false)});"
        "addEventListener('keydown',e=>{if(e.repeat||e.metaKey||e.ctrlKey||e.altKey)return;"
        "const t=(e.target.tagName||'').toLowerCase();if(t==='input'||t==='textarea'||t==='select')return;"
        "if(e.key==='z')hwB('left',true);else if(e.key==='x')hwB('right',true)});"
        "addEventListener('keyup',e=>{if(e.key==='z')hwB('left',false);else if(e.key==='x')hwB('right',false)});"
        "</script>"
        "</main></body></html>"
      )


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        emu, bridge = STATE["emu"], STATE["bridge"]
        q = urllib.parse.urlparse(self.path)
        if q.path == "/debug.json":
            body = debug_payload(emu, bridge).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if q.path == "/touch":
            comp = urllib.parse.parse_qs(q.query).get("c", [""])[0]
            emu.touch(comp)
            if bridge is not None:
                bridge.push(emu.drain())
            body = b"ok touch " + comp.encode("latin-1")
        elif q.path in ("/refresh", "/", ""):
            body = render_page(emu).encode("utf-8")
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
    ap.add_argument("--debug-http", type=int, default=0,
        help="port for the Stage 8 /debug.json sidecar (real-engine mode); "
             "0 (default) = --http port + 1, -1 disables")
    ap.add_argument("--start-page", default="home",
        help="page to show on the real display after bring-up (real firmware "
                "sends this after the boot splash); empty to stay on the splash")
    ap.add_argument("--dashboard-url", default="auto",
        help="link target for the dashboard icon on the viewer page: 'auto' "
             "(same host, :8090; default), an explicit URL, or '' to hide it")
    a = ap.parse_args()

    # Bind the UART port before the (slow) engine bring-up so clients never
    # race it; the pump waits for bridge.emu to be assigned below.
    bridge = UartBridge(None, host=a.host, port=a.port).start()
    try:
        emu = NextionToolsAdapter(Hmi.load(a.hmi), hmi_path=a.hmi_path, prefer=a.backend)
    except Exception as e:
        print(f"Could not bring up backend {a.backend!r}: {e}")
        bridge.close()
        raise SystemExit(1)
    bridge.emu = emu
    STATE["emu"], STATE["bridge"] = emu, bridge
    STATE["dashboard_url"] = a.dashboard_url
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
            from nextion_tools.emu import viewer as viewer_mod
            # Option A: serve our branded page instead of upstream PAGE. The
            # Viewer's nested handler resolves PAGE from module globals at
            # request time; endpoints (/frame.png, /state, /touch) are the
            # upstream ones unchanged. Pinned nextion-tools (requirements.txt)
            # + tests/test_browser_click.py guard the assumption.
            dash_url = (a.dashboard_url or "").replace("\\", "\\\\").replace('"', '\\"')
            viewer_mod.PAGE = VIEWER_PAGE.replace("__DASHBOARD_URL__", dash_url)
            viewer = viewer_mod.Viewer(emu._display, host=a.host, port=a.http)
            print(f"Browser render (real screen) on {viewer.url}")
        except Exception as e:
            print(f"(real viewer unavailable: {e!r}; falling back to inspection table)")
            viewer = None

    # Stage 8: with the real Viewer on --http, expose the bridge tap on a
    # sidecar port (in-lab only; compose does not publish it, the dashboard
    # reaches it by container DNS at viewer-port+1). Stand-in mode serves
    # /debug.json on the inspection port itself (see Handler).
    debug_httpd = None
    if viewer is not None and a.debug_http != -1:
        debug_port = a.debug_http or (a.http + 1)
        try:
            debug_httpd = http.server.ThreadingHTTPServer((a.host, debug_port), DebugHandler)
            threading.Thread(target=debug_httpd.serve_forever, daemon=True).start()
            print(f"UART tap debug on http://{a.host}:{debug_port}/debug.json")
        except OSError as e:
            print(f"(debug sidecar port {debug_port} unavailable: {e}; tap stays in-process)")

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
        if debug_httpd is not None:
            debug_httpd.shutdown()
        if httpd is not None:
            httpd.shutdown()


if __name__ == "__main__":
    main()
