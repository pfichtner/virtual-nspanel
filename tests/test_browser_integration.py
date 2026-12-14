"""Browser process-integration test: the whole stack, driven like a user.

Builds on the single-purpose tests (browser click on a fake MCU,
hardware buttons against a running dashboard, HA <-> panel without a
browser) by exercising the one path none of them covers end to end:

  1. start the NSPanel (mosquitto + nextion-emulator + esp32 firmware +
     Home Assistant + web-dashboard, all real containers),
  2. wait for the firmware to boot and for HA/the blueprint to finish
     (panel leaves `boot`; HA Current Page sensor tracks it),
  3. drive a real Chromium (Selenium) on the dashboard page: click the
     screen to wake the panel (HA Current Page follows), then click
     BOTH hardware buttons below the display -- a quick click must log
     "Short click dispatched" in the firmware, and a held press must
     turn the Left/Right Button binary_sensor ON in HA while held and
     OFF on release (both buttons, verified in HA),
  4. change values in HA -- Relay 1/2 switches and the Display
     Brightness number, via HA's own service calls -- and verify the
     NSPanel itself updates: new Nextion commands reach the display
     (chip_relay1/chip_relay2 repaints, `brightness=<n>`), the relay
     states answer on MQTT/dashboard, and the rendered frame changes.

Live modes (opt-in; SKIP -- never fake -- when unavailable):

  BROWSER_INTEGRATION_LIVE=1 python3 tests/test_browser_integration.py
    Spawned stack on its own lab network (like test_milestone3/5/6):
    runs ha_setup.py against a fresh HA and drives the panel it starts.
    The lab subnet 172.30.0.0/24 (mosquitto pinned at .10, the IP baked
    into the esp32 image) must be free, i.e. do not run this while the
    Compose stack is up.

  BROWSER_INTEGRATION_ATTACH=1 python3 tests/test_browser_integration.py
    Attached stack: drives an already-running Compose stack
    (DASHBOARD_URL/HA_URL/VIEWER_URL/ESP_CONTAINER override the
    127.0.0.1:8090/8123/8080 defaults; HA login HA_USER/HA_PASS,
    default lab/virtual-nspanel). Only the Selenium container is
    created (host network, reaches the published dashboard port) and
    removed; the stack itself is left untouched.

Builds first:
  docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator
  docker build -t virtual-nspanel/nextion-emulator .
  docker build -t virtual-nspanel/mosquitto services/mosquitto
  docker build -t virtual-nspanel/web-dashboard services/web-dashboard
  docker build -t virtual-nspanel/homeassistant services/homeassistant
  (selenium/standalone-chromium:latest is pulled if absent)

Usage:  python3 tests/test_browser_integration.py   (exits non-zero on failure)
"""

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DASH_DIR = os.path.join(ROOT, "services", "web-dashboard")
ESP_DIR = os.path.join(ROOT, "services", "esp32-emulator")
HA_DIR = os.path.join(ROOT, "services", "homeassistant")

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"   [{'PASS' if cond else 'FAIL'}] {name}" + (f"   -> {detail}" if detail else ""))
    return cond


def skip(name, why):
    print(f"   [SKIP] {name}: {why}")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- structural (host-runnable, no Docker) -------------------------------------
# Pins every assumption the live flow below relies on that is not already
# pinned by test_milestone3 / test_milestone4 / test_hw_buttons.
def test_structure():
    print("structure:")
    dash_src = open(os.path.join(DASH_DIR, "dashboard.py")).read()
    check("dashboard page: clickable screen + both hw buttons below it",
          'id="screen"' in dash_src and 'id="hw-left"' in dash_src
          and 'id="hw-right"' in dash_src and "data-hw-button" in dash_src)
    check("dashboard routes used by the browser flow",
          "/api/hw-button" in dash_src and "/display/touch" in dash_src
          and 'q.path == "/api/status"' in dash_src)
    check("dashboard page serializes hw press/release (click timing)",
          "hwChain" in dash_src and "lostpointercapture" in dash_src)

    compose = open(os.path.join(ROOT, "docker-compose.yml")).read()
    for svc in ("nextion-emulator:", "mosquitto:", "esp32-emulator:",
                "homeassistant:", "web-dashboard:"):
        check(f"compose service {svc}", svc in compose)
    check("compose/nextion: --start-page \"\" so firmware page change is tracked",
          '"--start-page", ""' in compose)
    check("compose/lab: mosquitto pinned at the firmware-baked broker IP",
          "172.30.0.10" in compose and "172.30.0.0/24" in compose)
    check("compose/dashboard env: lab DNS names for nextion/mqtt",
          'NEXTION_HTTP: "http://nextion-emulator:8080"' in compose
          and 'MQTT_HOST: "mosquitto"' in compose)

    qemu_yaml = open(os.path.join(ESP_DIR, "firmware", "qemu",
                                   "nspanel_esphome_qemu.yaml")).read()
    topics = set(re.findall(r'topic: "(\$\{device_name\}/hw_buttons/(?:left|right)/set)"', qemu_yaml))
    dash = load("dashboard", os.path.join(DASH_DIR, "dashboard.py"))
    want = {dash.hw_button_topic("nspanel-emu", s).replace("nspanel-emu", "${device_name}")
            for s in ("left", "right")}
    check("hw-button topics: dashboard publisher == firmware subscriber", topics == want, str(topics))

    setup = open(os.path.join(HA_DIR, "ha_setup.py")).read()
    for needle, label in [
        ('"handler": "esphome"', "esphome config flow (panel added to HA)"),
        ('"handler": "mqtt"', "mqtt config flow (broker configured in HA)"),
        ("/api/services/automation/reload", "blueprint automation reload"),
        ("device_id('%s')", "panel device id resolved via template API"),
    ]:
        check(f"ha_setup: {label}", needle in setup)
    bp = open(os.path.join(HA_DIR, "config", "blueprints", "automation",
                           "edwardtfn", "nspanel_easy_blueprint.yaml"),
              encoding="utf-8", errors="ignore").read()
    check("blueprint consumes hw_bt_left/hw_bt_right panel events",
          "hw_bt_left" in bp and "hw_bt_right" in bp and "short_click" in bp)

    runsh = open(os.path.join(ESP_DIR, "run.sh")).read()
    check("esp32 forwards ESPHome API 6053 out of slirp (HA dials the panel)",
          "hostfwd=tcp::6053-10.0.2.15:6053" in runsh)
    check("this test's file wires both live modes + selenium grid",
          "BROWSER_INTEGRATION_LIVE" in open(__file__).read()
          and "selenium/standalone-chromium" in open(__file__).read())


# --- docker / http helpers (same shapes as test_browser_click / milestone3) -----

def docker(*args, **kw):
    return subprocess.run(["docker"] + list(args), capture_output=True, text=True, **kw)


def published_port(container, private):
    out = docker("port", container, private).stdout.strip()
    return int(out.rsplit(":", 1)[1]) if ":" in out else None


def strip_ansi(s):
    return re.sub(r"\x1b\[[0-9;]*m", "", s or "")


def get_json(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def req(method, url, data=None, timeout=15):
    body = json.dumps(data).encode() if isinstance(data, (dict, list)) else data
    r = urllib.request.Request(url, data=body, method=method,
                                headers={"Content-Type": "application/json"} if body else {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def wait_until(fn, timeout, interval=1.0):
    """Poll fn() until truthy or timeout; returns (value, ok)."""
    end = time.time() + timeout
    value = None
    while True:
        try:
            value = fn()
        except Exception:
            value = None
        if value:
            return value, True
        if time.time() >= end:
            return value, False
        time.sleep(interval)


def wd(base, method, path, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data,
                                headers={"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read()).get("value")


def wait_port(container, private, timeout):
    value, _ok = wait_until(lambda: published_port(container, private), timeout)
    return value


def wait_grid(grid, timeout):
    def ready():
        try:
            return get_json(grid + "/status", timeout=3).get("value", {}).get("ready")
        except Exception:
            return None
    value, _ok = wait_until(ready, timeout)
    return bool(value)


def new_commands(before, after):
    """Commands in `after` beyond the multiset in `before` (viewer /state
    keeps a recent ring; a plain `in` check would match stale lines)."""
    return list((Counter(after or []) - Counter(before or [])).elements())


class Stack:
    """Host-side URLs + cleanup for one spawned or attached lab."""

    def __init__(self, ha_url, dash_url, viewer_url, esp_name, browser_url,
                 selenium_network, cleanup):
        self.ha_url, self.dash_url, self.viewer_url = ha_url, dash_url, viewer_url
        self.esp_name = esp_name
        self.browser_url = browser_url            # as the browser container sees the dashboard
        self.selenium_network = selenium_network  # lab network name, or "host" (attached)
        self.cleanup = cleanup


def spawn_stack(tag):
    """Start mq+nxt+esp+HA+dashboard on a private lab network (M3/M6 shape).
    Returns a Stack, or None (with a SKIP printed) when unavailable."""
    print("spawned stack (BROWSER_INTEGRATION_LIVE=1):")
    if not shutil.which("docker"):
        skip("spawned stack", "docker not found")
        return None
    for img in ("virtual-nspanel/esp32-emulator", "virtual-nspanel/nextion-emulator",
                "virtual-nspanel/mosquitto", "virtual-nspanel/web-dashboard",
                "virtual-nspanel/homeassistant"):
        if docker("image", "inspect", img).returncode != 0:
            skip("spawned stack", f"image {img} not present (build it first, see docstring)")
            return None
    net = f"bi-lab-{tag}"
    mq, nxt, esp, ha, dashc = (f"bi-mq-{tag}", f"bi-nxt-{tag}", f"bi-esp-{tag}",
                               f"bi-ha-{tag}", f"bi-dash-{tag}")
    r = docker("network", "create", "--subnet", "172.30.0.0/24", net)
    if r.returncode != 0:
        skip("spawned stack", "cannot create lab network 172.30.0.0/24 "
                              "(the Compose lab is probably up; use BROWSER_INTEGRATION_ATTACH=1): "
                              + r.stderr.strip()[:160])
        return None

    def cleanup():
        for name in (dashc, esp, ha, nxt, mq):
            docker("rm", "-f", name)
        docker("network", "rm", net)

    try:
        docker("run", "-d", "--network", net, "--ip", "172.30.0.10", "--name", mq,
               "-P", "virtual-nspanel/mosquitto")
        docker("run", "-d", "--network", net, "--name", nxt, "-P",
               "--entrypoint", "python3", "virtual-nspanel/nextion-emulator",
               "-u", "run_emulator.py", "--host", "0.0.0.0",
               "--hmi-path", "/app/displays/hmi/nspanel_landscape.hmi", "--start-page", "")
        # Fresh HA config from the repo skeleton, copied in like
        # test_milestone3 so the test tracks the repo files exactly.
        docker("create", "--network", net, "--name", ha, "-P",
               "virtual-nspanel/homeassistant")
        for name in ("configuration.yaml", "automations.yaml", "blueprints"):
            docker("cp", os.path.join(HA_DIR, "config", name), f"{ha}:/config/")
        docker("start", ha)
        docker("run", "-d", "-i", "--network", net, "--name", esp,
               "-e", "ESP32_FIRMWARE=nspanel", "-e", f"NEXTION_TCP={nxt}:5000",
               "virtual-nspanel/esp32-emulator")
        docker("run", "-d", "--network", net, "--name", dashc, "-P",
               "-v", "/var/run/docker.sock:/var/run/docker.sock",
               "-e", f"NEXTION_HTTP=http://{nxt}:8080", "-e", f"MQTT_HOST={mq}",
               "-e", f"ESP32_CONTAINER={esp}", "-e", f"NEXTION_CONTAINER={nxt}",
               "-e", "FIRMWARE_DIR=/data/firmware",
               "virtual-nspanel/web-dashboard")
        ha_port = wait_port(ha, "8123/tcp", 60)
        dash_port = wait_port(dashc, "8090/tcp", 60)
        nxt_port = wait_port(nxt, "8080/tcp", 60)
        check("spawned: HA/dashboard/viewer ports published",
              bool(ha_port and dash_port and nxt_port))
        if not (ha_port and dash_port and nxt_port):
            cleanup()
            return None
        ha_url = f"http://127.0.0.1:{ha_port}"
        r = subprocess.run(
            [sys.executable, os.path.join(HA_DIR, "ha_setup.py"),
             "--ha", ha_url, "--host", esp, "--mqtt-host", mq,
             "--container", ha, "--wait", "600"],
            capture_output=True, text=True, timeout=1200)
        for line in (r.stdout + r.stderr).strip().splitlines()[-10:]:
            print("   ha_setup:", line)
        check("spawned: ha_setup.py exit 0 (HA onboarded, panel added, blueprint on)",
              r.returncode == 0)
        if r.returncode != 0:
            cleanup()
            return None
        return Stack(ha_url, f"http://127.0.0.1:{dash_port}",
                     f"http://127.0.0.1:{nxt_port}", esp,
                     f"http://{dashc}:8090/",
                     net, cleanup)
    except Exception:
        cleanup()
        raise


def attach_stack():
    """Drive an already-running Compose stack (published host ports)."""
    print("attached stack (BROWSER_INTEGRATION_ATTACH=1):")
    if not shutil.which("docker"):
        skip("attached stack", "docker not found")
        return None
    dash_url = os.environ.get("DASHBOARD_URL", "http://127.0.0.1:8090").rstrip("/")
    ha_url = os.environ.get("HA_URL", "http://127.0.0.1:8123").rstrip("/")
    viewer_url = os.environ.get("VIEWER_URL", "http://127.0.0.1:8080").rstrip("/")
    try:
        code, _body = req("GET", dash_url + "/api/status", timeout=10)
    except Exception as e:
        skip("attached stack", f"dashboard unreachable at {dash_url}: {e}")
        return None
    if code != 200:
        skip("attached stack", f"dashboard at {dash_url} returned {code}")
        return None
    esp_name = os.environ.get("ESP_CONTAINER")
    if not esp_name:
        try:
            st = json.loads(req("GET", dash_url + "/api/status", timeout=10)[1])
            esp_name = (st.get("containers", {}).get("esp32-emulator") or {}).get("name")
        except Exception:
            esp_name = None
    check("attached: esp32 container resolved for serial logs", bool(esp_name), str(esp_name))
    if not esp_name:
        return None
    return Stack(ha_url, dash_url, viewer_url, esp_name, dash_url + "/",
                 "host", lambda: None)


def pick_entity(states, domain, suffix):
    """Panel entity id for one suffix, preferring the ESPHome-API duplicate
    (panel has both an ESPHome and an MQTT-discovery copy in HA; which one
    owns the base name is a creation race -- both mirror the firmware)."""
    exact = f"{domain}.nspanel_emu{suffix}"
    cands = sorted(s["entity_id"] for s in states
                   if s["entity_id"].startswith(domain + ".")
                   and s["entity_id"].endswith(suffix))
    return exact if exact in cands else (cands[0] if cands else None)


def run_live(stack, tag):
    print("live integration flow:")
    check("stack addresses resolved",
          bool(stack.ha_url and stack.dash_url and stack.viewer_url and stack.esp_name),
          f"ha={stack.ha_url} dash={stack.dash_url} viewer={stack.viewer_url} esp={stack.esp_name}")
    ha_mod = load("ha_setup", os.path.join(HA_DIR, "ha_setup.py"))
    token = None
    try:
        token = ha_mod.login_token(stack.ha_url,
                                   os.environ.get("HA_USER", "lab"),
                                   os.environ.get("HA_PASS", "virtual-nspanel"))
    except Exception as e:
        print(f"   [..] HA login raised {e!r}")
    check("HA login (lab user from ha_setup onboarding)", bool(token))
    if not token:
        skip("live flow", "no HA token; onboard the stack first (ha_setup.py)")
        return

    def esp_logs():
        return strip_ansi(docker("logs", stack.esp_name).stdout or "")

    def viewer_state():
        return get_json(stack.viewer_url + "/state", timeout=10)

    def dash_status():
        return json.loads(req("GET", stack.dash_url + "/api/status", timeout=15)[1])

    def ha_state(entity_id):
        status, body = ha_mod.req("GET", f"{stack.ha_url}/api/states/{entity_id}", token=token)
        return body.get("state") if status == 200 else None

    def ha_service(domain, service, data):
        return ha_mod.req("POST", f"{stack.ha_url}/api/services/{domain}/{service}",
                          token=token, data=data)[0]

    # -- 1. firmware boot evidence (serial log needles, as in M3) -- #
    for label, needle, budget in [
        ("firmware: Home Assistant connected (ESPHome API subscribed)",
         "Home Assistant is connected", 300),
        ("firmware: Blueprint settings complete (panel configured by HA)",
         "Blueprint settings complete", 600),
    ]:
        _v, ok = wait_until(lambda n=needle: n in esp_logs(), budget, interval=5)
        check(label, ok, "" if ok else f"not seen in {budget}s")
    _v, ok = wait_until(lambda: (dash_status().get("mqtt") or {}).get("availability") == "online",
                        300, interval=5)
    check("dashboard MQTT subscriber sees the panel online", ok)
    _v, ok = wait_until(lambda: viewer_state().get("page") in ("home", "screensaver"),
                        300, interval=5)
    check("panel left the boot page (display on home/screensaver)", ok,
          f"page={viewer_state().get('page') if ok else '?'}")

    # -- 2. HA entities for the panel -- #
    def all_states():
        status, states = ha_mod.req("GET", stack.ha_url + "/api/states", token=token)
        return states if status == 200 and isinstance(states, list) else []

    def entities_ready():
        states = all_states()
        ids = {
            "current_page": pick_entity(states, "sensor", "_current_page"),
            "relay_1": pick_entity(states, "switch", "_relay_1"),
            "relay_2": pick_entity(states, "switch", "_relay_2"),
            "left_button": pick_entity(states, "binary_sensor", "_left_button"),
            "right_button": pick_entity(states, "binary_sensor", "_right_button"),
            "brightness": pick_entity(states, "number", "_display_brightness"),
        }
        return ids if all(ids.values()) else None

    ent, ok = wait_until(entities_ready, 180, interval=3)
    check("HA has the panel entities (page/relays/buttons/brightness)", ok, str(ent))
    if not ok:
        return
    btn_cands = {
        side: sorted(s["entity_id"] for s in all_states()
                     if s["entity_id"].startswith("binary_sensor.")
                     and s["entity_id"].endswith(f"_{side}_button"))
        for side in ("left", "right")
    }

    def btn_state(side):
        """'on' if any duplicate of this button reads on in HA."""
        vals = [ha_state(e) for e in btn_cands[side]]
        return "on" if "on" in vals else (vals[0] if vals else None)

    _v, ok = wait_until(lambda: ha_state(ent["current_page"]) in ("home", "screensaver"),
                        180, interval=3)
    check("HA Current Page sensor tracks the panel (home/screensaver)", ok,
          f"{ent['current_page']}={ha_state(ent['current_page'])}")

    # -- 3. real browser on the dashboard page -- #
    if docker("image", "inspect", "selenium/standalone-chromium:latest").returncode != 0:
        print("   [..] pulling selenium/standalone-chromium:latest (one-time)")
        if docker("pull", "selenium/standalone-chromium:latest").returncode != 0:
            skip("browser phase", "selenium image unavailable and pull failed")
            return
    sel = f"bi-sel-{tag}"
    sid = grid = None
    try:
        if stack.selenium_network == "host":
            docker("run", "-d", "--network", "host", "--name", sel,
                   "selenium/standalone-chromium:latest")
            grid = "http://127.0.0.1:4444"
        else:
            docker("run", "-d", "-P", "--network", stack.selenium_network, "--name", sel,
                   "selenium/standalone-chromium:latest")
            sport = wait_port(sel, "4444/tcp", 60)
            check("browser: selenium grid published a port", sport is not None)
            if not sport:
                return
            grid = f"http://127.0.0.1:{sport}"
        check("browser: selenium grid ready", wait_grid(grid, 60))
        sid = wd(grid, "POST", "/session", {"capabilities": {"alwaysMatch": {
            "browserName": "chrome",
            "goog:chromeOptions": {"args": ["--headless=new", "--no-sandbox",
                                            "--disable-gpu", "--disable-dev-shm-usage",
                                            "--window-size=1400,1000"]}}}})["sessionId"]

        def execute(script):
            return wd(grid, "POST", f"/session/{sid}/execute/sync",
                      {"script": script, "args": []})

        def el_center(element_id):
            return execute(
                "const e=document.getElementById('%s');"
                "e.scrollIntoView({block:'center'});"
                "const r=e.getBoundingClientRect();"
                "return {x:r.x+r.width/2,y:r.y+r.height/2}" % element_id)

        def pointer(actions):
            wd(grid, "POST", f"/session/{sid}/actions", {"actions": [
                {"type": "pointer", "id": "mouse",
                 "parameters": {"pointerType": "mouse"}, "actions": actions}]})

        def click_xy(x, y, pause_ms=300):
            pointer([{"type": "pointerMove", "duration": 0, "x": int(x), "y": int(y)},
                     {"type": "pointerDown", "button": 0},
                     {"type": "pause", "duration": pause_ms},
                     {"type": "pointerUp", "button": 0}])

        wd(grid, "POST", f"/session/{sid}/url", {"url": stack.browser_url})

        def screen_ready():
            try:
                return execute(
                    "const s=document.getElementById('screen'),"
                    "l=document.getElementById('hw-left'),r=document.getElementById('hw-right');"
                    "return (s&&l&&r&&s.naturalWidth)?{nw:s.naturalWidth,nh:s.naturalHeight,"
                    "leftDisabled:!!l.disabled,rightDisabled:!!r.disabled}:null")
            except Exception:
                return None

        rect, ok = wait_until(screen_ready, 60, interval=1)
        check("browser: dashboard loaded the live display (480x320) + hw buttons",
              ok and rect["nw"] == 480 and rect["nh"] == 320
              and not rect["leftDisabled"] and not rect["rightDisabled"], str(rect))
        if not ok:
            return

        # Wake touch: a screen click in the browser must wake the panel and
        # HA's Current Page sensor must follow (measured lag ~10s; allow 90).
        page_before = viewer_state().get("page")
        c = el_center("screen")
        click_xy(c["x"], c["y"], pause_ms=200)
        _v, ok = wait_until(lambda: viewer_state().get("page") == "home", 90, interval=2)
        check(f"browser touch wakes panel to home (was {page_before!r})", ok,
              f"page={viewer_state().get('page')}")
        _v, ok = wait_until(lambda: ha_state(ent["current_page"]) == "home", 90, interval=3)
        check("HA Current Page sensor follows the wake touch to home", ok,
              f"{ent['current_page']}={ha_state(ent['current_page'])}")

        # -- 4. hardware buttons: both, quick click + held press -- #
        for side in ("left", "right"):
            label = side.capitalize()
            element_id = f"hw-{side}"
            # quick click (<0.8s): firmware on_multi_click short pattern
            needle = f"{label} button - Short click dispatched"
            before_count = esp_logs().count(needle)
            c = el_center(element_id)
            click_xy(c["x"], c["y"], pause_ms=300)
            _v, ok = wait_until(lambda: esp_logs().count(needle) > before_count, 30, interval=1)
            check(f"browser quick-click {side}: firmware logs short click dispatched", ok)
            _v, ok = wait_until(lambda s=side: btn_state(s) == "off", 30, interval=1)
            check(f"browser quick-click {side}: HA {side} button back off", ok,
                  f"{btn_cands[side]}={[ha_state(e) for e in btn_cands[side]]}")
            # held press: HA binary_sensor ON while held, OFF on release
            c = el_center(element_id)
            pointer([{"type": "pointerMove", "duration": 0, "x": int(c["x"]), "y": int(c["y"])},
                     {"type": "pointerDown", "button": 0}])
            try:
                _v, ok_on = wait_until(lambda s=side: btn_state(s) == "on", 30, interval=1)
                check(f"browser hold {side}: HA binary_sensor ON while held", ok_on,
                      f"{btn_cands[side]}={[ha_state(e) for e in btn_cands[side]]}")
                pressed = execute("return document.getElementById('%s')"
                                  ".getAttribute('aria-pressed')" % element_id)
                check(f"browser hold {side}: dashboard button shows pressed", pressed == "true")
                _v, ok_dash = wait_until(
                    lambda s=side: (dash_status().get("hw_buttons") or {}).get(s) is True,
                    30, interval=1)
                check(f"browser hold {side}: dashboard status reports it held", ok_dash)
            finally:
                try:
                    pointer([{"type": "pointerMove", "duration": 0,
                              "x": int(c["x"]), "y": int(c["y"])},
                             {"type": "pointerUp", "button": 0}])
                except Exception:
                    pass
            _v, ok = wait_until(lambda s=side: btn_state(s) == "off", 30, interval=1)
            check(f"browser hold {side}: HA binary_sensor OFF after release", ok,
                  f"{btn_cands[side]}={[ha_state(e) for e in btn_cands[side]]}")

        # -- 5. change values in HA, verify the NSPanel updates -- #
        def frame_md5():
            with urllib.request.urlopen(stack.viewer_url + "/frame.png", timeout=30) as r:
                return hashlib.md5(r.read()).hexdigest()

        def wait_new_command(before_cmds, needle, timeout=60):
            def found():
                after = viewer_state().get("commands") or []
                return any(needle in c for c in new_commands(before_cmds, after))
            value, ok = wait_until(found, timeout, interval=1)
            return ok

        for relay in ("relay_1", "relay_2"):
            chip = "chip_" + relay.replace("_", "")  # chip_relay1 / chip_relay2 components
            entity = ent[relay]
            if ha_state(entity) == "on":
                ha_service("switch", "turn_off", {"entity_id": entity})
                wait_until(lambda e=entity: ha_state(e) == "off", 30, interval=1)
            check(f"HA {relay} starts off (precondition)", ha_state(entity) == "off",
                  f"{entity}={ha_state(entity)}")
            before_cmds = viewer_state().get("commands") or []
            before_frame = frame_md5()
            code = ha_service("switch", "turn_on", {"entity_id": entity})
            _v, ok = wait_until(lambda e=entity: ha_state(e) == "on", 30, interval=1)
            check(f"HA turn_on {relay} -> HA switch on", code == 200 and ok,
                  f"service={code} state={ha_state(entity)}")
            _v, ok = wait_until(
                lambda r=relay: (dash_status().get("mqtt") or {}).get("relays", {}).get(r) == "ON",
                30, interval=1)
            check(f"HA turn_on {relay} -> relay reported ON on MQTT/dashboard", ok)
            check(f"HA turn_on {relay} -> panel display repainted ({chip}.pco)",
                  wait_new_command(before_cmds, f"{chip}.pco="))
            if relay == "relay_1":
                _v, ok = wait_until(lambda: frame_md5() != before_frame, 30, interval=1)
                check("HA turn_on relay_1 -> rendered frame changed", ok)
            before_cmds = viewer_state().get("commands") or []
            code = ha_service("switch", "turn_off", {"entity_id": entity})
            _v, ok = wait_until(lambda e=entity: ha_state(e) == "off", 30, interval=1)
            check(f"HA turn_off {relay} -> HA switch off", code == 200 and ok,
                  f"service={code} state={ha_state(entity)}")
            check(f"HA turn_off {relay} -> panel display cleared ({chip}.txt=\"\")",
                  wait_new_command(before_cmds, f'{chip}.txt=""'))

        # Display brightness number: HA value -> `brightness=<n>` to the display.
        b_entity = ent["brightness"]
        try:
            current_b = float(ha_state(b_entity))
        except (TypeError, ValueError):
            current_b = None
        target = 55 if current_b != 55 else 70
        before_cmds = viewer_state().get("commands") or []
        code = ha_service("number", "set_value", {"entity_id": b_entity, "value": target})

        def brightness_is(value):
            try:
                return float(ha_state(b_entity)) == value
            except (TypeError, ValueError):
                return False

        _v, ok = wait_until(lambda: brightness_is(target), 30, interval=1)
        check(f"HA number.set_value brightness={target} -> HA number reads {target}",
              code == 200 and ok, f"{b_entity}={ha_state(b_entity)}")
        check(f"HA brightness={target} -> panel receives brightness={target}",
              wait_new_command(before_cmds, f"brightness={target}"))
        before_cmds = viewer_state().get("commands") or []
        ha_service("number", "set_value", {"entity_id": b_entity, "value": 100})
        _v, ok = wait_until(lambda: brightness_is(100), 30, interval=1)
        check("HA brightness restored to 100 -> HA number reads 100", ok,
              f"{b_entity}={ha_state(b_entity)}")
        check("HA brightness=100 -> panel receives brightness=100",
              wait_new_command(before_cmds, "brightness=100"))
    finally:
        if sid and grid:
            try:
                wd(grid, "DELETE", f"/session/{sid}", timeout=5)
            except Exception:
                pass  # container removal below cleans up regardless
        docker("rm", "-f", sel)


def test_live():
    if os.environ.get("BROWSER_INTEGRATION_LIVE") == "1":
        stack = spawn_stack(str(os.getpid()))
        if stack is None:
            return
        try:
            run_live(stack, str(os.getpid()))
        finally:
            stack.cleanup()
    elif os.environ.get("BROWSER_INTEGRATION_ATTACH") == "1":
        stack = attach_stack()
        if stack is None:
            return
        run_live(stack, str(os.getpid()))
    else:
        print("live: skipped (set BROWSER_INTEGRATION_LIVE=1 to spawn the whole "
              "stack, or BROWSER_INTEGRATION_ATTACH=1 against a running Compose stack)")


def main():
    print("=== Browser integration: start panel, boot, click, HA <-> panel ===")
    try:
        test_structure()
        test_live()
    except Exception:
        import traceback
        traceback.print_exc()
        RESULTS.append(("unexpected exception (see traceback above)", False))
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
