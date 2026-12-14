"""Browser-click test: clicking the display at :8080 must change it.

Regression origin: a user clicked the live display in the browser and
nothing happened. Milestone 2 verified touch end-to-end, but by POSTing
JSON straight to the Viewer's /touch endpoint -- no browser was involved,
so a dead browser->touch path (or dead HMI navigation behind a healthy
touch path) could not be caught. Root cause was the latter: every HMI
script was off, so HMI-local navigation (`page entitypage01` on
bt_entities.up, back buttons, ...) never ran even though the 0x65 touch
frames reached the firmware. The adapter now runs the supported scripts
(partial bring-up in nspanel/nextion_tools_adapter.py).

This test verifies the click *in a real browser*:

  structural (host-runnable, no Docker):
    - adapter runs partial HMI scripts (supported events kept, Program.s
      shimmed, scripts=False only as last-resort fallback)
    - run_emulator serves the nextion-tools Viewer on the http port

  in-process (when nextion-tools is importable, e.g. in the nextion image
  or a venv with requirements.txt): the exact calls the Viewer's /touch
  handler makes (Display.touch_down/touch_up at bt_entities) navigate
  home -> entitypage01 on the real HMI.

  live browser (opt-in, Docker): BROWSER_CLICK_LIVE=1 python3 tests/test_browser_click.py
    Topology: nextion-emulator (real HMI) + a fake MCU on the UART bridge
    + selenium/standalone-chromium driving the Viewer page with real
    pointer actions. Asserts: click bt_entities -> /state page becomes
    entitypage01, /frame.png changes, the 0x65 frame reaches the MCU;
    then click button_back -> page home again.

Usage:  python3 tests/test_browser_click.py       (exits non-zero on failure)
        BROWSER_CLICK_LIVE=1 python3 tests/test_browser_click.py
    Images needed for live: virtual-nspanel/nextion-emulator (built) and
    selenium/standalone-chromium:latest (pulled if absent).
"""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

RESULTS = []

# bt_entities on the home page (id 30, rect 355,230,45x42) and button_back
# on entitypage01 (rect 385,0,95x48), from the shipped landscape HMI.
BT_ENTITIES = (377, 251)
BUTTON_BACK = (432, 24)


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    tag = "PASS" if cond else "FAIL"
    extra = ("   -> " + detail) if detail else ""
    print(f"   [{tag}] {name}{extra}")
    return cond


def skip(name, why):
    print(f"   [SKIP] {name}: {why}")


# --- structural ---------------------------------------------------------------

def test_structure():
    print("structure:")
    adapter = open(os.path.join(ROOT, "nspanel", "nextion_tools_adapter.py")).read()
    check("adapter runs partial HMI scripts (browser-click navigation)",
          "_drop_unsupported" in adapter and "scripts=True" in adapter
          and "_program_shim" in adapter and "self._shimmed = True" in adapter)
    check("adapter resolves script `page <global>` to the global's page",
          "_resolve_page_globals" in adapter)
    check("adapter keeps scripts=False only as reported fallback",
          "scripts=False" in adapter and "HMI scripts off" in adapter)
    run_emu = open(os.path.join(ROOT, "run_emulator.py")).read()
    check("run_emulator serves the nextion-tools Viewer (clickable :8080)",
          "Viewer(emu._display" in run_emu)
    # Branded page (Option A): our PAGE replaces upstream's before Viewer()
    # is constructed; the endpoints behind it stay upstream's.
    check("viewer page: PAGE swap wired before Viewer() (Option A)",
          "viewer_mod.PAGE = VIEWER_PAGE" in run_emu
          and "from viewer_page import VIEWER_PAGE" in run_emu)
    vp = open(os.path.join(ROOT, "viewer_page.py")).read()
    check("viewer page: upstream contract ids + endpoints preserved",
          'id="frame"' in vp and 'id="commands"' in vp and 'id="screen-wrap"' in vp
          and 'fetch("/state")' in vp and '"/frame.png?v="' in vp and '"/touch"' in vp)
    check("viewer page: dashboard link token + bezel stage",
          "__DASHBOARD_URL__" in vp and 'class="bezel"' in vp and 'data-theme' in vp)
    check("viewer page: zoom resizes stage-sizer (bezel follows, no crop)",
          'class="stage-sizer"' in vp and '[data-zoom="150"] .stage-sizer' in vp
          and '[data-zoom="100"] .stage-sizer' in vp)
    check("stand-in page escapes interpolated values",
          "html.escape" in run_emu)
    # Quick-tap ordering: parallel un-awaited touch POSTs can deliver "up"
    # before "down" (the press sticks, the click is lost), so both pages
    # serialize down/move/up on a promise chain, and capture is guarded so
    # a setPointerCapture throw cannot skip the "down" post.
    check("viewer page: touch POSTs serialized (up cannot overtake down)",
          "touchChain=touchChain.then" in vp and "let down=false,lastMove=0,size=null,dotTimer=null,touchChain=Promise.resolve()" in vp)
    check("viewer page: pointer capture guarded + lost-capture lift",
          "try{frame.setPointerCapture(e.pointerId)}catch(err)" in vp
          and '"lostpointercapture",lift' in vp)
    dash = open(os.path.join(ROOT, "services", "web-dashboard", "dashboard.py")).read()
    check("dashboard: touch POSTs serialized + capture/lift parity with viewer",
          "touchChain=touchChain.then" in dash
          and "try{img.setPointerCapture(e.pointerId)}catch(err)" in dash
          and "img.addEventListener('lostpointercapture',lift)" in dash)


# --- in-process (needs nextion-tools + the real HMI) ---------------------------

def test_in_process():
    print("in-process (Viewer touch calls -> Display):")
    hmi_path = os.path.join(ROOT, "displays", "hmi", "nspanel_landscape.hmi")
    if not os.path.isfile(hmi_path):
        skip("in-process navigation", "real HMI not fetched (displays/hmi/)")
        return
    try:
        sys.path.insert(0, ROOT)
        from nspanel import NextionToolsAdapter
        from nspanel.hmi import Hmi
        emu = NextionToolsAdapter(Hmi.load(os.path.join(ROOT, "nspanel", "hmi_sample.json")),
                                  hmi_path=hmi_path, prefer="tools")
    except Exception as e:
        skip("in-process navigation", f"nextion-tools unavailable: {e!r}")
        return
    try:
        check("in-process: real engine with partial scripts",
              emu.real and "scripts partial" in (emu.reason or ""), emu.reason)
        # What the firmware/HA would set before alice clicks bt_entities.
        emu.feed(b"page home\xff\xff\xff")
        emu.feed(b"api=1\xff\xff\xff")
        emu.feed(b"is_entitypage01=1\xff\xff\xff")
        emu.drain()
        check("in-process: fake firmware landed on home",
              emu._display.page == "home", str(emu._display.page))
        # Exactly what Viewer.touch() does on pointerdown/pointerup.
        emu._display.touch_down(*BT_ENTITIES)
        emu._display.wait_until_idle(3.0)
        emu._display.touch_up()
        emu._display.wait_until_idle(3.0)
        check("in-process: bt_entities touch navigates home -> entitypage01",
              emu._display.page == "entitypage01", str(emu._display.page))
        # button_back.down is `page home_page_id`: the argument is a global
        # (firmware-set), not a literal page name.
        emu._display.touch_down(*BUTTON_BACK)
        emu._display.wait_until_idle(3.0)
        emu._display.touch_up()
        emu._display.wait_until_idle(3.0)
        check("in-process: button_back touch (`page home_page_id`) returns home",
              emu._display.page == "home", str(emu._display.page))
    finally:
        emu.close()


# --- live browser (Docker + Selenium) ------------------------------------------

def docker(*args, **kw):
    return subprocess.run(["docker"] + list(args), capture_output=True, text=True, **kw)


def http_port(container, private):
    out = docker("port", container, private).stdout.strip()
    return int(out.rsplit(":", 1)[1]) if ":" in out else None


def get_json(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def wd(base, method, path, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data,
                                  headers={"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read()).get("value")


def test_live_browser():
    print("live browser click (BROWSER_CLICK_LIVE=1):")
    if not shutil.which("docker"):
        skip("browser click", "docker not found")
        return
    if docker("image", "inspect", "virtual-nspanel/nextion-emulator").returncode != 0:
        skip("browser click", "virtual-nspanel/nextion-emulator image not built "
                              "(docker build -t virtual-nspanel/nextion-emulator .)")
        return
    if docker("image", "inspect", "selenium/standalone-chromium:latest").returncode != 0:
        print("   [..] pulling selenium/standalone-chromium:latest (one-time)")
        if docker("pull", "selenium/standalone-chromium:latest").returncode != 0:
            skip("browser click", "selenium image unavailable and pull failed")
            return

    tag = str(os.getpid())
    net, nxt, sel = f"bcnet-{tag}", f"bcnx-{tag}", f"bcsel-{tag}"
    r = docker("network", "create", net)
    if r.returncode != 0:
        skip("browser click", f"cannot create network: {r.stderr.strip()[:120]}")
        return
    mcu_bytes, mcu_stop = bytearray(), threading.Event()
    mcu_sock = None
    sid = grid = None
    try:
        docker("run", "-d", "-P", "--network", net, "--name", nxt,
               "--entrypoint", "python3", "virtual-nspanel/nextion-emulator",
               "-u", "run_emulator.py", "--host", "0.0.0.0",
               "--hmi-path", "/app/displays/hmi/nspanel_landscape.hmi",
               "--start-page", "")
        check("live: partial-scripts degradation reported at startup",
              _wait_log(nxt, "HMI scripts partial", 60))
        vport = http_port(nxt, "8080/tcp")
        uport = http_port(nxt, "5000/tcp")
        check("live: viewer + UART ports published", bool(vport and uport))
        if not (vport and uport):
            return
        base = f"http://127.0.0.1:{vport}"

        # Fake MCU (the ESP32's seat): captures display->MCU touch frames and
        # issues the page/global commands firmware+HA would have issued.
        mcu_sock = socket.create_connection(("127.0.0.1", uport), timeout=10)

        def pump_mcu():
            mcu_sock.settimeout(0.3)
            while not mcu_stop.is_set():
                try:
                    data = mcu_sock.recv(4096)
                    if data:
                        mcu_bytes.extend(data)
                except (socket.timeout, OSError):
                    pass

        threading.Thread(target=pump_mcu, daemon=True).start()
        for cmd in (b"page home\xff\xff\xff", b"api=1\xff\xff\xff",
                    b"is_entitypage01=1\xff\xff\xff"):
            mcu_sock.sendall(cmd)
            time.sleep(0.3)
        check("live: display on home before the click",
              _wait_page(base, "home", 30), _state_str(base))

        docker("run", "-d", "-P", "--network", net, "--name", sel,
               "selenium/standalone-chromium:latest")
        sport = _wait_port(sel, "4444/tcp", 60)
        check("live: selenium grid published a port", sport is not None)
        if not sport:
            return
        grid = f"http://127.0.0.1:{sport}"
        _wait_grid(grid, 60)
        sid = wd(grid, "POST", "/session", {"capabilities": {"alwaysMatch": {
            "browserName": "chrome",
            "goog:chromeOptions": {"args": ["--headless=new", "--no-sandbox",
                                            "--disable-gpu", "--disable-dev-shm-usage",
                                            "--window-size=1000,800"]}}}})["sessionId"]

        def execute(script):
            return wd(grid, "POST", f"/session/{sid}/execute/sync",
                      {"script": script, "args": []})

        wd(grid, "POST", f"/session/{sid}/url", {"url": f"http://{nxt}:8080/"})
        rect = None
        end = time.time() + 30
        while time.time() < end and rect is None:
            try:
                got = execute("const f=document.getElementById('frame'),r=f.getBoundingClientRect();"
                              "return f.naturalWidth?{x:r.x,y:r.y,width:r.width,height:r.height,"
                              "nw:f.naturalWidth,nh:f.naturalHeight}:null")
                rect = got or None
            except Exception:
                rect = None
            if rect is None:
                time.sleep(0.5)
        check("live: browser loaded the Viewer frame (480x320)",
              bool(rect) and rect["nw"] == 480 and rect["nh"] == 320, str(rect))
        if not rect:
            return

        def click_display(dx, dy, label):
            x = int(rect["x"] + dx * rect["width"] / rect["nw"])
            y = int(rect["y"] + dy * rect["height"] / rect["nh"])
            wd(grid, "POST", f"/session/{sid}/actions", {"actions": [
                {"type": "pointer", "id": "mouse",
                 "parameters": {"pointerType": "mouse"}, "actions": [
                     {"type": "pointerMove", "duration": 0, "x": x, "y": y},
                     {"type": "pointerDown", "button": 0},
                     {"type": "pause", "duration": 200},
                     {"type": "pointerUp", "button": 0}]}]})
            print(f"   [..] browser click {label} at display ({dx},{dy})")

        def frame_md5():
            with urllib.request.urlopen(base + "/frame.png", timeout=30) as r:
                return hashlib.md5(r.read()).hexdigest()

        before = frame_md5()
        click_display(*BT_ENTITIES, "bt_entities")
        check("live: browser click navigates home -> entitypage01",
              _wait_page(base, "entitypage01", 20), _state_str(base))
        check("live: rendered frame changed after the click",
              frame_md5() != before)
        end = time.time() + 10
        while time.time() < end and b"\x65\x01\x1e\x01" not in mcu_bytes:
            time.sleep(0.3)
        check("live: 0x65 touch frame reached the MCU (65 01 1e 01)",
              b"\x65\x01\x1e\x01" in mcu_bytes)

        click_display(*BUTTON_BACK, "button_back")
        check("live: browser click on button_back returns to home",
              _wait_page(base, "home", 20), _state_str(base))
    finally:
        mcu_stop.set()
        if mcu_sock is not None:
            try:
                mcu_sock.close()
            except OSError:
                pass
        if sid and grid:
            try:
                wd(grid, "DELETE", f"/session/{sid}", timeout=5)
            except Exception:
                pass  # container removal below cleans up regardless
        for name in (sel, nxt):
            docker("rm", "-f", name)
        docker("network", "rm", net)


def _wait_log(container, needle, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if needle in (docker("logs", container).stdout or ""):
            return True
        time.sleep(1)
    return False


def _wait_port(container, private, timeout):
    end = time.time() + timeout
    while time.time() < end:
        port = http_port(container, private)
        if port:
            return port
        time.sleep(1)
    return None


def _wait_grid(grid, timeout):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if get_json(grid + "/status", timeout=3).get("value", {}).get("ready"):
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def _state_str(base):
    try:
        s = get_json(base + "/state", timeout=5)
        return f"page={s.get('page')} version={s.get('version')}"
    except Exception as e:
        return f"state unavailable: {e}"


def _wait_page(base, page, timeout):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if get_json(base + "/state", timeout=5).get("page") == page:
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def main():
    print("=== Browser click: clicking the display must change it ===")
    try:
        test_structure()
        cwd = os.getcwd()
        try:
            os.chdir(ROOT)
            test_in_process()
        finally:
            os.chdir(cwd)
        if os.environ.get("BROWSER_CLICK_LIVE") == "1":
            test_live_browser()
        else:
            print("live browser: skipped (set BROWSER_CLICK_LIVE=1; needs the "
                  "nextion image built, pulls selenium if absent)")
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
