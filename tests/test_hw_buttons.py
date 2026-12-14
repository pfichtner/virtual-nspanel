"""Hardware-buttons self-check: the two buttons below the NSPanel display.

The physical panel has a left and right hardware button under the screen
(GPIO14/GPIO27, active-low, upstream NSPanel-Easy). QEMU's ESP32 GPIO
model has no external input, so (like the ADC->template substitution) the
QEMU firmware variant substitutes MQTT-driven template binary_sensors:
the dashboard/viewer buttons publish a level on
``<device>/hw_buttons/<left|right>/set`` (ON=pressed, OFF=released) and
the upstream on_multi_click/on_release logic runs unchanged on the
template state changes.

Host-runnable (no Docker; loopback only):
  - both bezels (viewer_page.py + dashboard PAGE) render holdable
    left/right buttons below the screen; pointer + z/x keyboard wiring,
    serialized press/release POSTs (order matters for click timing);
  - the stand-in inspection page (run_emulator.render_page) has them too;
  - patch_qemu_variant: gpio -> template + pressed globals, click logic
    preserved, missing anchor fails loudly;
  - qemu yaml MQTT topics/payload words agree exactly with the
    dashboard's topic/payload helpers (the contract both sides code to);
  - dashboard against a fake MQTT broker socket: press/release publish
    the right topic+payload in order, dead broker raises (no fake press),
    firmware binary_sensor states echo back into status/compat;
  - HTTP /api/hw-button: happy path, invalid button/event/conflict,
    unknown device, publisher failure (502), CORS preflight for the
    cross-origin viewer page;
  - scenario hw_button steps validate + run in order.

Live (opt-in, SKIP -- never fake -- when unavailable):
  HW_BUTTONS_LIVE=1 python3 tests/test_hw_buttons.py
    Against a running stack (DASHBOARD_URL, default http://127.0.0.1:8090)
    with a rebuilt esp32 image: press left via the dashboard API and
    require the *firmware's* binary_sensor state (via /api/diagnostics
    MQTT inspection) to go ON, then OFF on release.

Usage:  python3 tests/test_hw_buttons.py       (exits non-zero on failure)
"""

import http.server
import importlib.util
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DASH_DIR = os.path.join(ROOT, "services", "web-dashboard")
ESP_DIR = os.path.join(ROOT, "services", "esp32-emulator")
sys.path.insert(0, ROOT)

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    tag = "PASS" if cond else "FAIL"
    extra = ("   -> " + detail) if detail else ""
    print(f"   [{tag}] {name}{extra}")
    return cond


def load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard", os.path.join(DASH_DIR, "dashboard.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- 1. pages: buttons below the display in both bezels + stand-in page ---
def test_pages(mod):
    print("pages:")
    from viewer_page import VIEWER_PAGE

    for label, page in (("viewer", VIEWER_PAGE), ("dashboard", sorted(
            [mod.PAGE])[0])):
        frame_at = page.find('id="frame"') if 'id="frame"' in page else page.find('id="screen"')
        left_at, right_at = page.find('id="hw-left"'), page.find('id="hw-right"')
        check(f"{label}: left+right hw buttons below the screen",
              0 < frame_at < left_at < right_at and 'data-hw-button="left"' in page
              and 'data-hw-button="right"' in page)
        check(f"{label}: buttons are holdable <button>s with pressed state",
              'class="hw-btn"' in page and page.count('aria-pressed="false"') >= 2
              and "aria-label=\"Left hardware button\"" in page
              and "aria-label=\"Right hardware button\"" in page)
        check(f"{label}: press/release wiring (pointer + z/x keys, serialized)",
              "pointerdown" in page and "lostpointercapture" in page
              and "hwChain" in page and "'z'" in page.replace('"z"', "'z'")
              and "keyup" in page)
    check("viewer: posts levels to the dashboard /api/hw-button",
          "HW_ENDPOINT" in VIEWER_PAGE and "api/hw-button" in VIEWER_PAGE
          and ":8090/api/hw-button" in VIEWER_PAGE)
    check("dashboard: posts levels to same-origin /api/hw-button",
          "fetch('/api/hw-button'" in mod.PAGE)
    check("viewer + dashboard: blur releases a held button (no stuck press)",
          "addEventListener('blur'" in mod.PAGE
          and 'addEventListener("blur"' in VIEWER_PAGE)

    # stand-in inspection page renders the same holdable buttons
    import run_emulator as re_mod

    comp = SimpleNamespace(name="btn0", type="button", val=0, txt="")
    page_obj = SimpleNamespace(name="home", components={"btn0": comp})
    hmi = SimpleNamespace(pages={"home": page_obj}, current="home", resolution="480x320")
    emu = SimpleNamespace(hmi=hmi, brightness=255, asleep=False, tft_flash=b"")
    re_mod.STATE["dashboard_url"] = "auto"
    html = re_mod.render_page(emu)
    check("stand-in page: hw buttons + dashboard endpoint script",
          'id=\'hw-left\'' in html and 'id=\'hw-right\'' in html
          and "api/hw-button" in html and "hwB" in html)


# --- 2. firmware patch + qemu yaml contract ---
def test_firmware(mod):
    print("firmware patch:")
    patcher = os.path.join(ESP_DIR, "firmware", "qemu", "patch_qemu_variant.py")
    guard = (
        "- if:\n"
        "  condition:\n"
        "    - not:\n"
        "      - wifi.enabled:\n"
        "  then:\n"
        "    - wifi.enable:\n"
        "    - delay: 2s\n"
    )
    files = {
        "nspanel_esphome_hw_wifi.yaml": (
            "sensor:\n"
            "  - lambda: wifi_component->is_connected() and wifi_component->wifi_rssi()\n"
            + guard + guard +
            "wifi:\n"
            "  id: wifi_component\n"
            "  ssid: x\n"
            "  on_connect:\n"
            "    then:\n"
            "      - lambda: hi\n"
        ),
        "nspanel_esphome_hw_memory.yaml": "wifi:\n  use_psram: ${WIFI_USE_PSRAM}\n",
        "nspanel_esphome_hw_temperature.yaml": (
            "sensor:\n"
            "  - id: ntc_source\n"
            "    platform: adc\n"
            "    pin: ${GPIO_TEMPERATURE_ADC_PIN}\n"
            "    attenuation: 12db\n"
            "    samples: 16\n"
            "    update_interval: 1s\n"
            "    internal: true\n"
        ),
        "nspanel_esphome_hw_buttons.yaml": (
            "binary_sensor:\n"
            "  - name: Left Button  # LEFT BUTTON BELOW DISPLAY\n"
            "    platform: gpio\n"
            "    id: left_button\n"
            "    pin: ${GPIO_BUTTON_LEFT_PIN}\n"
            "    filters: ${_left_button_filters}\n"
            "    on_multi_click:\n"
            "      - timing: []\n"
            "    on_release:\n"
            "      then:\n"
            "        - script.execute: button_left_release\n"
            "  - name: Right Button  # RIGHT BUTTON BELOW DISPLAY\n"
            "    platform: gpio\n"
            "    id: right_button\n"
            "    pin: ${GPIO_BUTTON_RIGHT_PIN}\n"
            "    on_multi_click:\n"
            "      - timing: []\n"
            "    on_release:\n"
            "      then:\n"
            "        - script.execute: button_right_release\n"
            "globals:\n"
            "  - id: buttons_color_on\n"
            "    type: uint16_t\n"
        ),
    }
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "esphome"))
        for name, content in files.items():
            with open(os.path.join(tmp, "esphome", name), "w") as f:
                f.write(content)
        r = subprocess.run([sys.executable, patcher, tmp], capture_output=True, text=True)
        check("patcher runs on synthetic tree", r.returncode == 0, r.stderr.strip())
        btn = open(os.path.join(tmp, "esphome", "nspanel_esphome_hw_buttons.yaml")).read()
        check("buttons: gpio -> template from pressed globals",
              btn.count("platform: template") == 2 and "platform: gpio" not in btn
              and "return id(hw_button_left_pressed);" in btn
              and "return id(hw_button_right_pressed);" in btn
              and "id: hw_button_left_pressed" in btn
              and "id: hw_button_right_pressed" in btn
              and "restore_value: false" in btn)
        check("buttons: upstream click logic + ids preserved",
              btn.count("on_multi_click:") == 2 and btn.count("on_release:") == 2
              and "button_left_release" in btn and "button_right_release" in btn
              and "id: left_button" in btn and "id: right_button" in btn)
        # missing buttons file must fail loudly, not silently ship GPIO
        os.remove(os.path.join(tmp, "esphome", "nspanel_esphome_hw_buttons.yaml"))
        r2 = subprocess.run([sys.executable, patcher, tmp], capture_output=True, text=True)
        check("patcher fails loudly without buttons file", r2.returncode != 0)

    qemu_yaml = open(os.path.join(ESP_DIR, "firmware", "qemu",
                                  "nspanel_esphome_qemu.yaml")).read()
    topics = set(re.findall(r'topic: "(\$\{device_name\}/hw_buttons/(?:left|right)/set)"', qemu_yaml))
    want = {mod.hw_button_topic("nspanel-emu", s).replace("nspanel-emu", "${device_name}")
            for s in ("left", "right")}
    check("qemu yaml topics == dashboard topics", topics == want, str(topics))
    check("qemu yaml assigns the patcher's globals from the payload",
          "id(hw_button_left_pressed) = (x ==" in qemu_yaml
          and "id(hw_button_right_pressed) = (x ==" in qemu_yaml)
    check("payload contract: dashboard ON/OFF match firmware pressed test",
          mod.hw_button_payload(True) == "ON" and mod.hw_button_payload(False) == "OFF"
          and mod.hw_button_pressed("ON") and not mod.hw_button_pressed("OFF")
          and '"ON"' in qemu_yaml and '"down"' in qemu_yaml)


# --- 3. dashboard units ---
def test_units(mod):
    print("dashboard units:")
    good = [
        (("left", True, None, None), ("left", True, "press")),
        (("right", None, "release", None), ("right", False, "release")),
        (("LEFT", None, None, "down"), ("left", True, "press")),
        (("right", None, "up", None), ("right", False, "release")),
        (("left", False, "off", None), ("left", False, "release")),
        (("right", True, "press", "down"), ("right", True, "press")),
    ]
    for args, want in good:
        try:
            got = mod.normalize_hw_button(*args)
        except Exception as e:  # noqa: BLE001 - reported as the check detail
            got = f"raised {e!r}"
        check(f"normalize {args} -> {want}", got == want, str(got))
    bad = [
        (("middle", True, None, None), "bad button"),
        ((None, True, None, None), "missing button"),
        (("left", None, None, None), "no event"),
        (("left", None, "held", None), "bad event word"),
        (("left", True, "release", None), "conflicting pressed/event"),
        (("left", "yes", None, None), "pressed not bool"),
    ]
    for args, label in bad:
        try:
            mod.normalize_hw_button(*args)
            ok = False
        except ValueError:
            ok = True
        check(f"normalize rejects {label}", ok)
    pkt = mod.mqtt_publish_packet("nspanel-emu/hw_buttons/left/set", "ON")
    check("mqtt PUBLISH packet round-trips",
          pkt[0] == 0x30 and mod.mqtt_parse_publish(pkt) == ("nspanel-emu/hw_buttons/left/set", "ON"))
    pkt_r = mod.mqtt_publish_packet("t", "OFF", retain=True)
    check("mqtt PUBLISH retain flag", pkt_r[0] == 0x31)


# --- fake broker (real socket, minimal MQTT handshake) ---
def start_fake_broker(mod):
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(5)
            buf = b""
            try:
                while True:
                    pkt, buf = mod.mqtt_split(buf)
                    if pkt is None:
                        chunk = self.request.recv(4096)
                        if not chunk:
                            return
                        buf += chunk
                        continue
                    kind = pkt[0] & 0xF0
                    if kind == 0x10:      # CONNECT -> CONNACK ok
                        self.request.sendall(b"\x20\x02\x00\x00")
                    elif kind == 0x30:    # PUBLISH
                        self.server.received.append(mod.mqtt_parse_publish(pkt))
                    elif kind == 0xE0:    # DISCONNECT
                        return
            except (OSError, socket.timeout):
                return

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    srv.received = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_broker_and_state(mod):
    print("fake broker publish + state:")
    broker = start_fake_broker(mod)
    port = broker.server_address[1]
    try:
        with tempfile.TemporaryDirectory() as td:
            dash = mod.Dashboard(td, docker=None, nextion_http="http://127.0.0.1:1",
                                 mqtt_host="127.0.0.1", mqtt_port=port)
            res = dash.set_hw_button("left", pressed=True)
            check("press publishes ON on the left topic",
                  res["topic"] == "nspanel-emu/hw_buttons/left/set"
                  and res["payload"] == "ON" and res["pressed"] is True)
            dash.set_hw_button("right", kind="down")
            dash.set_hw_button("left", event="release")
            want_pub = [("nspanel-emu/hw_buttons/left/set", "ON"),
                        ("nspanel-emu/hw_buttons/right/set", "ON"),
                        ("nspanel-emu/hw_buttons/left/set", "OFF")]
            end = time.time() + 5   # broker handler threads trail the client
            while time.time() < end and broker.received != want_pub:
                time.sleep(0.05)
            check("broker received levels in press/release order",
                  broker.received == want_pub, str(broker.received))
            st = dash.hw_button_state()
            check("state tracked after publish", st == {"left": False, "right": True}, str(st))
            evs = [e["event"] for e in dash.hw_events]
            check("press/release recorded as hardware events",
                  evs == ["button left press", "button right press", "button left release"], str(evs))
            check("status exposes hw_buttons",
                  dash.status()["hw_buttons"] == {"left": False, "right": True})

            # firmware binary_sensor state echoes back into status
            dash.record_mqtt("nspanel-emu/binary_sensor/left_button/state", "ON")
            check("firmware state echo updates status",
                  dash.hw_button_state()["left"] is True)
            ins = mod.inspect_mqtt([], dict(dash.mqtt_values), "nspanel-emu")
            check("inspect_mqtt sees button states", ins["hw_buttons"] == {"left": "ON"}, str(ins))
            rows = {r["component"]: r for r in
                    mod.hardware_compatibility(mod.classify_serial(""), ins, None, "")["rows"]}
            check("compat: buttons evidenced from MQTT states",
                  rows["physical_buttons"]["status"] == "evidenced")

            # dead broker: raises, no state change, no faked event
            dead = socket.socket()
            dead.bind(("127.0.0.1", 0))
            dead_port = dead.getsockname()[1]
            dash2 = mod.Dashboard(os.path.join(td, "dead"), docker=None,
                                  nextion_http="http://127.0.0.1:1",
                                  mqtt_host="127.0.0.1", mqtt_port=dead_port)
            dead.close()
            try:
                dash2.set_hw_button("left", pressed=True)
                raised = False
            except (OSError, RuntimeError):
                raised = True
            check("dead broker raises (no silent fake press)", raised)
            check("failed publish leaves state+events untouched",
                  dash2.hw_button_state() == {"left": False, "right": False}
                  and dash2.hw_events == [])
    finally:
        broker.shutdown()


def http_req(method, url, body=None, headers=None):
    req = urllib.request.Request(
        url, data=(json.dumps(body).encode() if isinstance(body, (dict, list)) else body),
        method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def test_http(mod):
    print("http /api/hw-button:")
    published = []

    def fake_publish(host, port, topic, payload):
        published.append((topic, payload))

    with tempfile.TemporaryDirectory() as td:
        dash = mod.Dashboard(td, docker=None, nextion_http="http://127.0.0.1:1",
                             mqtt_publisher=fake_publish)
        srv = mod.make_server(dash, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            code, _h, body = http_req("POST", base + "/api/hw-button",
                                      {"button": "left", "pressed": True})
            res = json.loads(body)
            check("press -> 200 with topic/payload/state",
                  code == 200 and res["topic"] == "nspanel-emu/hw_buttons/left/set"
                  and res["payload"] == "ON" and res["hw_buttons"]["left"] is True, str(res))
            code, _h, body = http_req("POST", base + "/api/hw-button",
                                      {"button": "left", "event": "release"})
            res = json.loads(body)
            check("release (event spelling) -> 200 OFF",
                  code == 200 and res["payload"] == "OFF" and res["pressed"] is False)
            check("publisher saw press then release",
                  published == [("nspanel-emu/hw_buttons/left/set", "ON"),
                                ("nspanel-emu/hw_buttons/left/set", "OFF")], str(published))
            code, _h, _b = http_req("GET", base + "/api/status")
            check("status endpoint still healthy", code == 200)

            for payload, label in (
                    ({"button": "middle", "pressed": True}, "bad button"),
                    ({"button": "left"}, "missing event"),
                    ({"button": "left", "event": "held"}, "bad event word"),
                    ({"button": "left", "pressed": True, "event": "release"}, "conflicting"),
                    ({"button": "left", "pressed": True, "device": "nope"}, "unknown device"),
            ):
                code, _h, _b = http_req("POST", base + "/api/hw-button", payload)
                check(f"invalid request rejected: {label} (400)", code == 400, str(code))
            check("rejections published nothing", len(published) == 2)

            # broker failure -> 502, state unchanged
            def boom(host, port, topic, payload):
                raise ConnectionError("broker down")

            dash.mqtt_publish_fn = boom
            code, _h, body = http_req("POST", base + "/api/hw-button",
                                      {"button": "right", "kind": "down"})
            check("publisher failure -> 502", code == 502, f"{code} {body[:120]}")
            check("failed press not recorded",
                  dash.hw_button_state()["right"] is False)
            dash.mqtt_publish_fn = fake_publish

            # CORS preflight from the viewer page origin
            code, headers, _b = http_req("OPTIONS", base + "/api/hw-button")
            check("CORS preflight answered",
                  code in (200, 204) and headers.get("Access-Control-Allow-Origin") == "*",
                  f"{code} {headers.get('Access-Control-Allow-Origin')}")
        finally:
            srv.shutdown()


def test_scenarios(mod):
    print("scenarios:")
    ok = {"name": "t", "steps": [
        {"action": "hw_button", "button": "left", "event": "press"},
        {"action": "hw_button", "button": "left", "pressed": False},
    ]}
    try:
        mod.validate_scenario(ok)
        valid = True
    except Exception as e:  # noqa: BLE001
        valid, _ = False, e
    check("hw_button scenario validates", valid)
    for steps, label in (
            ([{"action": "hw_button", "button": "middle", "event": "press"}], "bad button"),
            ([{"action": "hw_button", "button": "left"}], "missing event"),
            ([{"action": "hw_button", "button": "left", "event": "held"}], "bad event"),
    ):
        try:
            mod.validate_scenario({"steps": steps})
            rejected = False
        except ValueError:
            rejected = True
        check(f"hw_button scenario rejects {label}", rejected)

    check("builtin hw-button-left scenario exists with press/expect/release",
          [s["action"] for s in mod.BUILTIN_SCENARIOS["hw-button-left"]["steps"]]
          == ["hw_button", "expect_mqtt", "hw_button", "expect_mqtt"])

    published = []
    dash = mod.Dashboard(tempfile.mkdtemp(), docker=None,
                         nextion_http="http://127.0.0.1:1",
                         mqtt_publisher=lambda h, p, t, pl: published.append((t, pl)))
    res = dash.run_scenario({"name": "t", "steps": ok["steps"]})
    check("hw_button scenario runs press/release in order",
          res["passed"] and published == [("nspanel-emu/hw_buttons/left/set", "ON"),
                                          ("nspanel-emu/hw_buttons/left/set", "OFF")],
          f"{res} {published}")


# --- live (opt-in) ---
def test_live():
    print("live stack (HW_BUTTONS_LIVE=1):")
    base = os.environ.get("DASHBOARD_URL", "http://127.0.0.1:8090").rstrip("/")
    try:
        code, _h, _b = http_req("GET", base + "/api/status")
    except Exception as e:  # noqa: BLE001
        print(f"   [SKIP] dashboard unreachable at {base}: {e}")
        return
    if code != 200:
        print(f"   [SKIP] dashboard at {base} returned {code}")
        return

    def fw_states():
        code, _h, body = http_req("GET", base + "/api/diagnostics")
        if code != 200:
            return {}
        return (json.loads(body).get("mqtt") or {}).get("hw_buttons") or {}

    code, _h, body = http_req("POST", base + "/api/hw-button",
                              {"button": "left", "pressed": True})
    check("live press accepted by dashboard", code == 200, f"{code} {body[:160]}")
    ok_on = ok_off = False
    end = time.time() + 30
    while time.time() < end and not ok_on:
        if fw_states().get("left") == "ON":
            ok_on = True
        time.sleep(1)
    check("live: firmware binary_sensor left ON after press", ok_on,
          "no ON state in 30s -- esp32 image predates the button patch? rebuild it")
    http_req("POST", base + "/api/hw-button", {"button": "left", "pressed": False})
    end = time.time() + 30
    while time.time() < end and not ok_off:
        if fw_states().get("left") == "OFF":
            ok_off = True
        time.sleep(1)
    check("live: firmware binary_sensor left OFF after release", ok_off)


def main():
    print("=== Hardware buttons below the display ===")
    mod = load_dashboard()
    try:
        test_pages(mod)
        test_firmware(mod)
        test_units(mod)
        test_broker_and_state(mod)
        test_http(mod)
        test_scenarios(mod)
        if os.environ.get("HW_BUTTONS_LIVE") == "1":
            test_live()
        else:
            print("live buttons: skipped (set HW_BUTTONS_LIVE=1 against a running stack "
                  "with a rebuilt esp32 image)")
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
