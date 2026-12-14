"""Milestone 6 self-check: advanced debugging & compatibility (PRD Stage 8).

Host-only checks (no Docker, loopback HTTP only):
  - classify_serial: boot milestones/crash patterns/boot timing from a
    realistic timestamped ESPHome log, crash + incomplete + MicroPython paths;
  - inspect_mqtt / summarise_uart / hardware_compatibility pure summaries;
  - UartTap at the bridge (chunked frames, page/touch/error classification)
    and run_emulator /debug.json over the fallback inspection HTTP;
  - Dashboard.diagnostics against FakeDocker + stub viewer;
  - firmware snapshots (create/list/restore incl. running + corruption +
    no-marker refusals/paths, delete) and scenario runs (custom, builtin
    reboot-reconnect, failure stop, validation);
  - HTTP API: diagnostics/snapshots/scenarios endpoints, restore-409.

Live checks (opt-in, SKIP -- never fake -- when unavailable):
  M6_LIVE=1 python3 tests/test_milestone6.py
    Manual lab (mosquitto + nextion + esp32 + dashboard): panel comes online,
    /api/diagnostics shows a booted serial classification + tap counters +
    scripts-degraded compat row, the builtin reboot-reconnect scenario
    passes through the dashboard API, and a legacy snapshot taken before a
    firmware-marker change restores that marker state after stop/start.

Builds first:
  docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator
  docker build -t virtual-nspanel/nextion-emulator .
  docker build -t virtual-nspanel/mosquitto services/mosquitto
  docker build -t virtual-nspanel/web-dashboard services/web-dashboard

Usage:  python3 tests/test_milestone6.py       (exits non-zero on failure)
"""

import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
DASH_DIR = os.path.join(ROOT, "services", "web-dashboard")

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"   [{'PASS' if cond else 'FAIL'}] {name}" + (f"   -> {detail}" if detail else ""))
    return cond


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- canned serial logs (needles from the M1/M2/M3 live tests) ---
ESP_LINES = [
    (0.0, "rst:0x1 (POWERON), boot:0x13 (SPI_FAST_FLASH_BOOT)"),
    (0.5, "I (515) boot: chip revision: v3.0"),
    (2.0, "[I][nextion:135]: Connected"),
    (2.5, "[D][nspanel.hw.uart:250]: Display detected at 921600 bps"),
    (3.0, "[C][ethernet:1020]:   IP Address: 10.0.2.15"),
    (3.5, "[C][psram:020]:   Size: 4096 KB"),
    (4.0, "[I][mqtt:463]: Connected"),
    (4.5, "[I][app:130]: setup() finished successfully!"),
    (6.0, "[I][api:552]: Home Assistant is connected"),
    (7.0, "[I][nspanel_utc_c:1]: Blueprint settings complete"),
]
BASE_TS = datetime(2026, 1, 1, tzinfo=timezone.utc)


def canned_esp_log(timestamps=False):
    out = []
    for off, line in ESP_LINES:
        if timestamps:
            ts = (BASE_TS + timedelta(seconds=off)).isoformat(timespec="microseconds")
            out.append(f"{ts} {line}")
        else:
            out.append(line)
    return "\n".join(out) + "\n"


NEXTION_LOG = ("Backend: nextion-tools   (HMI scripts partial: 299 unsupported lines/blocks "
               "dropped, 1 events skipped; supported events run (browser clicks navigate), "
               "Program.s globals shimmed)\nUART bridge on tcp://0.0.0.0:5000\n")


def test_classify(mod):
    print("classify_serial:")
    d = mod.classify_serial(canned_esp_log(timestamps=True))
    check("booted health", d["health"] == "booted", d["health"])
    check("all core milestones found", d["missing_core"] == [] and
          {"bootloader", "setup_complete", "display_connected", "network_ip", "mqtt_connected"} <= set(d["milestones_found"]), str(d["milestones_found"]))
    check("boot timing from timestamps (setup 4.5s, mqtt 4.0s, display 2.0s)",
          d["boot_to_setup_s"] == 4.5 and d["boot_to_mqtt_s"] == 4.0 and d["boot_to_display_s"] == 2.0,
          str((d["boot_to_setup_s"], d["boot_to_mqtt_s"], d["boot_to_display_s"])))
    check("network detail captured", any(m.get("detail") == "10.0.2.15" for m in d["milestones"]))
    check("reset line counted", d["reset_lines"] == 1)
    check("no crashes on a clean boot", d["crashes"] == [])

    d2 = mod.classify_serial(canned_esp_log(timestamps=False))
    check("no timestamps -> timings None, milestones still found",
          d2["boot_to_setup_s"] is None and d2["timestamps"] is False and "setup_complete" in d2["milestones_found"])

    crash = canned_esp_log() + "Guru Meditation Error: Core  0 panic'ed (abort() was called at x)\nBacktrace: 0x1\n"
    d3 = mod.classify_serial(crash)
    check("crash detected with patterns", d3["health"] == "crash_detected" and
          {c["pattern"] for c in d3["crashes"]} >= {"guru_meditation", "abort"}, str(d3["crashes"]))

    d4 = mod.classify_serial("")
    check("empty log -> incomplete, nothing invented",
          d4["health"] == "incomplete" and d4["lines_scanned"] == 0 and len(d4["missing_core"]) == 5)

    d5 = mod.classify_serial("MicroPython v1.24 on 2024-10-29; ESP32 module\n>>> \n")
    check("micropython banner -> booted", d5["health"] == "booted" and "micropython_banner" in d5["milestones_found"])

    # measured live false positives: healthy lines that must not read as crashes
    benign = canned_esp_log() + ("I (688) boot: No factory image, trying OTA 0\n"
                                  "[C][nextion:267]:   TFT upload WDT timeout: 15000ms\n")
    d6 = mod.classify_serial(benign)
    check("benign no-factory/WDT-config lines are not crashes",
          d6["health"] == "booted" and d6["crashes"] == [] and d6["no_factory_image_lines"] == 1, str(d6["crashes"]))
    loop = canned_esp_log() + "boot: No factory image, trying OTA 0\n" * 3
    d7 = mod.classify_serial(loop)
    check("no-factory-image loop (>=3) is a crash",
          d7["health"] == "crash_detected" and d7["crashes"][0]["pattern"] == "no_factory_image_loop" and d7["crashes"][0]["count"] == 3)
    wd = canned_esp_log() + "E (9) task_wdt: Task watchdog got triggered. The following tasks did not reset\n"
    check("task watchdog triggered is a crash",
          mod.classify_serial(wd)["health"] == "crash_detected")
    ansi = "\x1b[0;32m[I][app:130]: setup() finished successfully!\x1b[0m\n"
    d8 = mod.classify_serial(ansi)
    check("ANSI-wrapped lines still classify (codes stripped)",
          "setup_complete" in d8["milestones_found"] and "\x1b" not in d8["milestones"][0]["line"])


def test_summaries(mod):
    print("inspect_mqtt / summarise_uart / compatibility:")
    recent = [
        {"time": "00:00:01", "topic": "nspanel-emu/status", "payload": "offline", "retained": False},
        {"time": "00:00:02", "topic": "nspanel-emu/status", "payload": "online", "retained": True},
        {"time": "00:00:03", "topic": "nspanel-emu/sensor/current_page/state", "payload": "home", "retained": False},
        {"time": "00:00:04", "topic": "nspanel-emu/switch/relay_1/state", "payload": "ON", "retained": False},
        {"time": "00:00:05", "topic": "other/status", "payload": "online", "retained": False},
    ]
    values = {"nspanel-emu/status": "online",
              "nspanel-emu/sensor/current_page/state": "home",
              "nspanel-emu/switch/relay_1/state": "ON",
              "other/status": "online"}
    ins = mod.inspect_mqtt(recent, values, "nspanel-emu")
    check("mqtt window excludes other devices", ins["message_count_window"] == 4)
    check("mqtt kinds counted", ins["kinds"] == {"status": 2, "sensor_state": 1, "switch_state": 1}, str(ins["kinds"]))
    check("mqtt availability history + retained",
          ins["availability_history"] == ["offline", "online"] and ins["retained_count"] == 1)
    check("mqtt relays/page extracted", ins["relays"] == {"relay_1": "ON"} and ins["current_page"] == "home")

    viewer = {"page": "home", "page_id": 1, "connected": True, "bkcmd": 3,
              "commands": ['page home', 'val2.txt="x"', 'val2.txt="y"', 'get val2.val'],
              "command_count": 42, "errors": [["bogus=0", 26]], "error_count": 1,
              "flow": {"buffered": 0, "capacity": 1024, "max_buffered": 99, "overflows": 0, "lost": 2},
              "touching": False, "asleep": False}
    tap = {"backend": "nextion-core", "tap": {"started_at": "t", "rx_bytes": 10, "tx_bytes": 20,
           "rx_frames": 3, "tx_frames": 4, "tx_errors": 1, "partial_rx_bytes": 0,
           "partial_tx_bytes": 0, "records": [{"dir": "rx", "frames": []}]}}
    u = mod.summarise_uart(viewer, tap)
    check("uart viewer surfaced (counts/flow/errors)",
          u["viewer"]["command_count"] == 42 and u["viewer"]["flow"]["lost"] == 2 and u["viewer"]["errors"] == [["bogus=0", 26]])
    check("uart verbs counted", u["commands_by_verb"].get("page") == 1 and u["commands_by_verb"].get("val2") == 2, str(u["commands_by_verb"]))
    check("uart tap counters surfaced", u["tap"]["rx_bytes"] == 10 and u["tap"]["tx_errors"] == 1)
    check("uart empty stays empty", mod.summarise_uart(None, None) == {"viewer": None, "tap": None, "commands_by_verb": {}})

    serial_diag = mod.classify_serial(canned_esp_log(timestamps=True))
    compat = mod.hardware_compatibility(serial_diag, ins, viewer, NEXTION_LOG)
    rows = {r["component"]: r for r in compat["rows"]}
    check("compat: wifi unsupported (documented, not hidden)", rows["wifi_radio"]["status"] == "unsupported")
    check("compat: buttons substituted until evidenced",
          rows["physical_buttons"]["status"] == "substituted"
          and "hw_buttons" in rows["physical_buttons"]["evidence"])
    check("compat: adc substituted", rows["adc_thermistor"]["status"] == "substituted")
    check("compat: hmi scripts degraded from nextion log", rows["hmi_scripts"]["status"] == "degraded")
    check("compat: relays firmware-state-only", rows["relays_gpio"]["status"] == "firmware_state_only")
    check("compat: evidenced rows from signals",
          rows["mqtt"]["status"] == "evidenced" and rows["nextion_uart"]["status"] == "evidenced" and rows["esphome_api_ha"]["status"] == "evidenced")
    check("compat summary covers rows", sum(compat["summary"].values()) == len(rows))
    empty = mod.hardware_compatibility(mod.classify_serial(""), {"relays": {}}, None, "")
    erows = {r["component"]: r for r in empty["rows"]}
    check("compat empty: evidenced absent, static rows unchanged",
          erows["mqtt"]["status"] == "not_evidenced" and erows["wifi_radio"]["status"] == "unsupported")
    ins_btn = mod.inspect_mqtt([], {"nspanel-emu/binary_sensor/left_button/state": "ON",
                                    "nspanel-emu/binary_sensor/right_button/state": "OFF"}, "nspanel-emu")
    check("inspect_mqtt extracts hardware-button states",
          ins_btn["hw_buttons"] == {"left": "ON", "right": "OFF"})
    brows = {r["component"]: r for r in
             mod.hardware_compatibility(serial_diag, ins_btn, viewer, NEXTION_LOG)["rows"]}
    check("compat: buttons evidenced once states seen on MQTT",
          brows["physical_buttons"]["status"] == "evidenced")


# --- UART tap (bridge) + /debug.json ---
def test_tap():
    print("uart tap / debug.json:")
    from nspanel import Hmi, NextionToolsAdapter, UartBridge, UartTap
    tap = UartTap()
    tap.record("rx", b"page 1\xff")            # chunked frame
    tap.record("rx", b"\xff\xff")
    tap.record("tx", b"\x66\x01\xff\xff\xff\x1a\xff\xff\xff")
    snap = tap.snapshot()
    check("tap: chunked rx frame parsed once", snap["rx_frames"] == 1 and snap["rx_bytes"] == 9, str(snap))
    check("tap: tx page_report + error classified",
          snap["tx_frames"] == 2 and snap["tx_errors"] == 1 and
          snap["records"][-1]["frames"][0]["kind"] == "page_report" and
          snap["records"][-1]["frames"][0]["page_id"] == 1 and
          snap["records"][-1]["frames"][1]["kind"] == "invalid_instruction_or_name", str(snap["records"][-1]))

    emu = NextionToolsAdapter(Hmi.load(os.path.join(ROOT, "nspanel", "hmi_sample.json")), prefer="core")
    bridge = UartBridge(emu, host="127.0.0.1", port=0).start()
    try:
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as s:
            s.sendall(b"page 1\xff\xff\xff")
            s.settimeout(3)
            data = s.recv(4096)
        snap = bridge.tap_snapshot()
        check("bridge tap over the wire (rx+tx counted)",
              snap["rx_frames"] >= 1 and snap["tx_bytes"] > 0 and data, str(snap)[:300])
        # /debug.json on the fallback inspection HTTP
        import run_emulator as re_mod
        re_mod.STATE["emu"], re_mod.STATE["bridge"] = emu, bridge
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), re_mod.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/debug.json", timeout=5) as r:
                payload = json.loads(r.read())
            check("debug.json serves tap counters",
                  payload["tap"]["rx_bytes"] == snap["rx_bytes"] and payload["backend"] == "nextion-core")
        finally:
            srv.shutdown()
    finally:
        bridge.close()


# --- FakeDocker dashboard units ---
class FakeDocker:
    def __init__(self):
        self.available = True
        self.name_map = {}
        self.containers_data = {}
        self.actions = []
        self.removed = []

    def containers_by_name(self):
        return {n: {"id": c["id"], "name": n, "state": c["state"], "labels": c["labels"]}
                for n, c in self.containers_data.items()}

    def containers(self):
        return {}

    def resolve(self, device):
        if device.get("legacy"):
            return {}
        by = self.containers_by_name()
        out = {}
        for svc, key in (("esp32-emulator", "esp32_container"),
                         ("nextion-emulator", "nextion_container")):
            e = by.get(device.get(key) or "")
            if e:
                out[svc] = {"id": e["id"], "name": e["name"], "state": e["state"]}
        return out

    def create_container(self, name, image, cmd=None, env=None, labels=None,
                         binds=None, ports=None, network=None, stdin=False):
        self.containers_data[name] = {
            "id": f"fake-{name}", "state": "running", "labels": labels or {},
            "image": image, "cmd": cmd, "env": env or [], "binds": binds or [],
            "ports": ports or {}, "network": network, "stdin": stdin}
        return f"fake-{name}"

    def remove_container(self, name):
        self.removed.append(name)
        return self.containers_data.pop(name, None) is not None

    def discover_network(self, explicit=None):
        return explicit or "lab"

    def discover_volume(self, explicit=None, dest="/data/firmware"):
        return explicit or "fwvol"

    def action(self, act, device=None):
        self.actions.append((act, device["id"] if device else None))
        return [device["esp32_container"]] if device and not device.get("legacy") else ["esp32-emulator"]

    def logs(self, service, tail=200, timestamps=False):
        return canned_esp_log(timestamps) if service == "esp32-emulator" else NEXTION_LOG

    def logs_for(self, name, tail=200, timestamps=False):
        if "esp32" in (name or ""):
            return canned_esp_log(timestamps)
        return NEXTION_LOG

    def inspect(self, ref):
        started = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
        return {"RestartCount": 2,
                "State": {"Status": "running", "Running": True,
                          "StartedAt": started, "ExitCode": 0}}

    def stats_for(self, name):
        return {"cpu_percent": None, "mem_usage_bytes": 1000, "mem_limit_bytes": 4096,
                "mem_percent": 24.41, "pids": 3,
                "network_rx_bytes": 123, "network_tx_bytes": 456}


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def make_viewer(touches, page="home"):
    class Viewer(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.startswith("/state"):
                body = json.dumps({
                    "page": page, "page_id": 1, "connected": True, "bkcmd": 3,
                    "commands": ["page home", 'val2.txt="x"'], "command_count": 42,
                    "errors": [["bogus=0", 26]], "error_count": 1,
                    "flow": {"buffered": 0, "capacity": 1024, "max_buffered": 99,
                             "overflows": 0, "lost": 2},
                    "touching": False, "asleep": False}).encode()
                ctype = "application/json"
            elif self.path.startswith("/frame.png"):
                body, ctype = PNG, "image/png"
            else:
                self.send_response(404); self.end_headers(); return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            touches.append(json.loads(self.rfile.read(n) or b"{}"))
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    return Viewer


def start_srv(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def req(method, url, data=None, ctype=None, timeout=15):
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": ctype} if ctype else {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_dashboard_units(mod):
    print("dashboard diagnostics/snapshots/scenarios (FakeDocker + stub viewer):")
    touches = []
    srv_v, url_v = start_srv(make_viewer(touches))
    try:
        with tempfile.TemporaryDirectory() as td:
            fake = FakeDocker()
            dash = mod.Dashboard(td, docker=fake)
            dash.nextion_base = lambda device=None: url_v
            dev = dash.create_device("nspanel-02")
            dash.record_mqtt("nspanel-02/status", "online", retained=True)
            dash.record_mqtt("nspanel-02/sensor/current_page/state", "home")
            dash.record_mqtt("nspanel-02/switch/relay_1/state", "ON")

            diag = dash.diagnostics("nspanel-02")
            check("diagnostics: serial booted + timing",
                  diag["serial"]["health"] == "booted" and diag["serial"]["boot_to_setup_s"] == 4.5,
                  str(diag["serial"]["health"]))
            check("diagnostics: mqtt inspected per device",
                  diag["mqtt"]["availability"] == "online" and diag["mqtt"]["retained_count"] == 1)
            check("diagnostics: uart from viewer state",
                  diag["uart"]["viewer"]["command_count"] == 42 and diag["uart"]["viewer"]["flow"]["lost"] == 2)
            check("diagnostics: compat rows (wifi unsupported, scripts degraded)",
                  {r["component"]: r["status"] for r in diag["hardware_compatibility"]["rows"]}["wifi_radio"] == "unsupported" and
                  {r["component"]: r["status"] for r in diag["hardware_compatibility"]["rows"]}["hmi_scripts"] == "degraded")
            check("diagnostics: perf inspect (restart_count/uptime) + stats",
                  diag["performance"]["containers"]["esp32-emulator"]["restart_count"] == 2 and
                  diag["performance"]["containers"]["esp32-emulator"]["uptime_s"] >= 119 and
                  diag["performance"]["stats"]["esp32-emulator"]["mem_percent"] == 24.41)

            # snapshots
            open(os.path.join(td, "flash-nspanel-02.bin"), "wb").write(b"FLASHDATA-v1")
            open(os.path.join(td, "efuse-nspanel-02.bin"), "wb").write(b"EFUSE-v1")
            man = dash.create_snapshot("nspanel-02", "before-reboot")
            check("snapshot: marker+flash+efuse catalogued with sha256",
                  set(man["files"]) == {"selected-nspanel-02.env", "flash-nspanel-02.bin", "efuse-nspanel-02.bin"} and
                  man["files"]["flash-nspanel-02.bin"]["sha256"] == hashlib.sha256(b"FLASHDATA-v1").hexdigest())
            check("snapshot while running flagged inconsistent", man["consistent"] is False and man["flash_on_volume"] is True)
            check("snapshot listed", [s["id"] for s in dash.list_snapshots("nspanel-02")] == [man["id"]])

            dash.store.select_builtin("micropython", "nspanel-02", legacy=False)
            open(os.path.join(td, "flash-nspanel-02.bin"), "wb").write(b"GARBAGE")
            try:
                dash.restore_snapshot(man["id"])
                refused = False
            except RuntimeError:
                refused = True
            check("restore while esp32 running refused", refused)
            fake.containers_data["vnp-nspanel-02-esp32"]["state"] = "exited"
            restored = dash.restore_snapshot(man["id"])
            check("restore (stopped): marker+flash written back",
                  "ESP32_FIRMWARE=nspanel" in open(os.path.join(td, "selected-nspanel-02.env")).read() and
                  open(os.path.join(td, "flash-nspanel-02.bin"), "rb").read() == b"FLASHDATA-v1" and
                  restored["firmware_selection"].get("esp32_firmware") == "nspanel")
            check("restore updates registry firmware spec",
                  dash.registry.get("nspanel-02")["firmware"] == {"kind": "builtin", "name": "nspanel"})

            # corruption: verified before anything is touched
            dash.store.select_builtin("micropython", "nspanel-02", legacy=False)
            snap_flash = os.path.join(td, "snapshots", man["id"], "flash-nspanel-02.bin")
            data = bytearray(open(snap_flash, "rb").read()); data[0] ^= 0xFF
            open(snap_flash, "wb").write(bytes(data))
            try:
                dash.restore_snapshot(man["id"])
                refused = False
            except ValueError:
                refused = True
            check("corrupt snapshot refused, live marker untouched",
                  refused and "ESP32_FIRMWARE=micropython" in open(os.path.join(td, "selected-nspanel-02.env")).read())
            try:
                dash.restore_snapshot("../outside")
                refused = False
            except ValueError:
                refused = True
            check("snapshot id traversal refused", refused)

            # no-marker snapshot restores the env default (marker removed)
            os.remove(os.path.join(td, "selected-nspanel-02.env"))
            man2 = dash.create_snapshot("nspanel-02", "nomarker")
            check("no-marker snapshot: marker absent from files",
                  not any(k.startswith("selected") for k in man2["files"]))
            dash.store.select_builtin("micropython", "nspanel-02", legacy=False)
            dash.restore_snapshot(man2["id"])
            check("no-marker restore removes current marker",
                  not os.path.exists(os.path.join(td, "selected-nspanel-02.env")))
            gone = dash.delete_snapshot(man2["id"])
            check("delete snapshot", gone == man2["id"] and man2["id"] not in [s["id"] for s in dash.list_snapshots("nspanel-02")])

            # scenarios
            fake.containers_data["vnp-nspanel-02-esp32"]["state"] = "running"
            result = dash.run_scenario({"name": "host-check", "steps": [
                {"action": "touch", "kind": "down", "x": 10, "y": 20},
                {"action": "wait", "seconds": 0},
                {"action": "expect_serial", "contains": "setup() finished successfully", "timeout_s": 5, "poll_s": 0.2},
                {"action": "expect_mqtt", "topic": "{device}/status", "payload": "online", "timeout_s": 5, "poll_s": 0.2},
                {"action": "expect_display_page", "page": "home", "timeout_s": 5, "poll_s": 0.2},
                {"action": "expect_relay", "relay": "relay_1", "payload": "ON", "timeout_s": 5, "poll_s": 0.2},
            ]}, "nspanel-02")
            check("scenario: all step kinds pass against real sources",
                  result["passed"] and len(result["steps"]) == 6 and touches[-1:] == [{"kind": "down", "x": 10, "y": 20}],
                  str(result)[:400])
            check("scenario touch recorded latency", dash.touch_performance()["count"] >= 1 and
                  dash.touch_performance()["last_ms"] is not None)

            failing = dash.run_scenario({"name": "will-fail", "steps": [
                {"action": "expect_mqtt", "topic": "{device}/status", "payload": "offline", "timeout_s": 1, "poll_s": 0.2},
                {"action": "wait", "seconds": 0},
            ]}, "nspanel-02")
            check("scenario failure stops (stop_on_failure)",
                  not failing["passed"] and len(failing["steps"]) == 1 and failing["steps"][0]["ok"] is False)

            builtin = dash.run_scenario("reboot-reconnect", "nspanel-02")
            check("builtin reboot-reconnect: reboot + mqtt online",
                  builtin["passed"] and fake.actions[-1:] == [("reboot", "nspanel-02")], str(builtin)[:300])

            try:
                dash.run_scenario({"steps": [{"action": "explode"}]}, "nspanel-02")
                rejected = False
            except ValueError:
                rejected = True
            check("scenario unknown action rejected before running", rejected)
            try:
                mod.validate_scenario({"steps": []})
                rejected = False
            except ValueError:
                rejected = True
            check("scenario empty steps rejected", rejected)
    finally:
        srv_v.shutdown()


def test_structure():
    print("structure:")
    dash_src = open(os.path.join(DASH_DIR, "dashboard.py")).read()
    for needle, label in [
        ("/api/diagnostics", "diagnostics route"),
        ("/api/snapshots", "snapshot routes"),
        ("/api/scenarios/run", "scenario run route"),
        ("classify_serial", "serial classifier"),
        ("hardware_compatibility", "compat report"),
        ("BUILTIN_SCENARIOS", "builtin scenarios"),
        ("record_touch_latency", "touch latency"),
    ]:
        check(f"dashboard {label}", needle in dash_src)
    bridge_src = open(os.path.join(ROOT, "nspanel", "uart_bridge.py")).read()
    check("bridge has UartTap", "class UartTap" in bridge_src and "tap.record" in bridge_src)
    emu_src = open(os.path.join(ROOT, "run_emulator.py")).read()
    check("run_emulator serves /debug.json + sidecar",
          "/debug.json" in emu_src and "debug_http" in emu_src)
    compose = open(os.path.join(ROOT, "docker-compose.yml")).read()
    check("compose documents Stage 8", "Stage 8" in compose)
    check("README.milestone6.md exists", os.path.isfile(os.path.join(ROOT, "README.milestone6.md")))


def test_http(mod):
    print("http (stub viewer + FakeDocker):")
    touches = []
    srv_v, url_v = start_srv(make_viewer(touches))
    try:
        with tempfile.TemporaryDirectory() as td:
            fake = FakeDocker()
            dash = mod.Dashboard(td, docker=fake)
            dash.nextion_base = lambda device=None: url_v
            srv, base = start_srv(type("H", (mod.Handler,), {"dash": dash}))
            try:
                status, body = req("POST", base + "/api/devices",
                                   json.dumps({"name": "nspanel-02"}).encode(), "application/json")
                check("create device (201)", status == 201, str(body[:200]))
                dash.record_mqtt("nspanel-02/status", "online")

                status, body = req("GET", base + "/api/diagnostics?device=nspanel-02")
                diag = json.loads(body)
                check("GET diagnostics (200, booted, uart viewer)",
                      status == 200 and diag["serial"]["health"] == "booted" and
                      diag["uart"]["viewer"]["command_count"] == 42, str(body[:300]))

                status, body = req("GET", base + "/api/scenarios")
                check("GET scenarios lists builtins",
                      status == 200 and "reboot-reconnect" in json.loads(body)["scenarios"])

                status, body = req("POST", base + "/api/scenarios/run",
                                   json.dumps({"device": "nspanel-02", "scenario": {
                                       "name": "api-check", "steps": [
                                           {"action": "expect_mqtt", "topic": "{device}/status",
                                            "payload": "online", "timeout_s": 5, "poll_s": 0.2}]}}).encode(),
                                   "application/json")
                result = json.loads(body)
                check("POST scenario run passes (200)", status == 200 and result["passed"] is True, str(body[:300]))

                status, body = req("POST", base + "/api/snapshots",
                                   json.dumps({"device": "nspanel-02", "label": "api"}).encode(), "application/json")
                man = json.loads(body)
                check("POST snapshot (201, inconsistent while running)",
                      status == 201 and man["consistent"] is False, str(body[:300]))
                status, body = req("GET", base + "/api/snapshots?device=nspanel-02")
                check("GET snapshots lists it", status == 200 and [s["id"] for s in json.loads(body)["snapshots"]] == [man["id"]])
                status, _ = req("POST", base + "/api/snapshots/restore",
                                json.dumps({"id": man["id"]}).encode(), "application/json")
                check("restore while running -> 409", status == 409, str(status))
                status, _ = req("DELETE", base + "/api/snapshots/" + man["id"])
                check("DELETE snapshot (200)", status == 200)
                status, body = req("GET", base + "/api/snapshots?device=nspanel-02")
                check("snapshots empty after delete", json.loads(body)["snapshots"] == [])

                status, _ = req("POST", base + "/display/touch",
                                json.dumps({"device": "nspanel-02", "kind": "down", "x": 1, "y": 2}).encode(),
                                "application/json")
                # The handler records latency just after _proxy sends its
                # response, so the client can race ahead of the recording;
                # poll briefly instead of asserting in that instant.
                deadline = time.time() + 5
                while dash.touch_performance()["count"] < 1 and time.time() < deadline:
                    time.sleep(0.05)
                check("touch proxy latency recorded",
                      status == 200 and dash.touch_performance()["count"] >= 1)
            finally:
                srv.shutdown()
    finally:
        srv_v.shutdown()


# --- live checks (opt-in) ---
def docker(*args, **kw):
    return subprocess.run(["docker"] + list(args), capture_output=True, text=True, **kw)


def published_port(container, private):
    out = docker("port", container, f"{private}/tcp").stdout.strip()
    return int(out.rsplit(":", 1)[1]) if ":" in out else None


def container_state(name):
    r = docker("inspect", "--format", "{{.State.Status}}", name)
    return r.stdout.strip() if r.returncode == 0 else None


def collect_mqtt(mod, port, topic, timeout=300):
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.settimeout(1.0)
    s.sendall(mod.mqtt_connect_packet("m6-live-sub"))
    buf, seen, end = b"", None, time.time() + timeout
    try:
        while time.time() < end:
            pkt, buf = mod.mqtt_split(buf)
            if pkt is None:
                try:
                    chunk = s.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                continue
            if pkt[0] & 0xF0 == 0x20:
                s.sendall(mod.mqtt_subscribe_packet(1, topic))
            elif pkt[0] & 0xF0 == 0x30:
                t, payload = mod.mqtt_parse_publish(pkt)
                if t == topic:
                    seen = payload
                    if seen == "online":
                        break
    finally:
        s.close()
    return seen


def test_live(mod):
    print("live Stage 8 stack (M6_LIVE=1):")
    if not shutil.which("docker"):
        print("   [SKIP] docker not found"); return
    for img in ("virtual-nspanel/esp32-emulator", "virtual-nspanel/nextion-emulator",
                "virtual-nspanel/mosquitto", "virtual-nspanel/web-dashboard"):
        if docker("image", "inspect", img).returncode != 0:
            print(f"   [SKIP] image {img} not present (build it first, see docstring)"); return
    tag = str(os.getpid())
    net, vol = f"m6lab-{tag}", f"m6fw-{tag}"
    mq, nxt, esp, dashc = f"m6mq-{tag}", f"m6next-{tag}", f"m6esp-{tag}", f"m6dash-{tag}"
    r = docker("network", "create", "--subnet", "172.30.0.0/24", net)
    if r.returncode != 0:
        print(f"   [SKIP] cannot create lab network (subnet in use?): {r.stderr.strip()[:120]}"); return
    try:
        docker("volume", "create", vol)
        docker("run", "-d", "--network", net, "--ip", "172.30.0.10", "--name", mq,
               "-P", "virtual-nspanel/mosquitto")
        docker("run", "-d", "--network", net, "--name", nxt, "-P",
               "--entrypoint", "python3", "virtual-nspanel/nextion-emulator",
               "-u", "run_emulator.py", "--host", "0.0.0.0",
               "--hmi-path", "/app/displays/hmi/nspanel_landscape.hmi", "--start-page", "")
        docker("run", "-d", "-i", "--network", net, "--name", esp,
               "-v", f"{vol}:/firmware",
               "-e", "ESP32_FIRMWARE=nspanel", "-e", f"NEXTION_TCP={nxt}:5000",
               "virtual-nspanel/esp32-emulator")
        docker("run", "-d", "--network", net, "--name", dashc, "-P",
               "-v", f"{vol}:/data/firmware", "-v", "/var/run/docker.sock:/var/run/docker.sock",
               "-e", f"NEXTION_HTTP=http://{nxt}:8080", "-e", f"MQTT_HOST={mq}",
               "-e", f"ESP32_CONTAINER={esp}", "-e", f"NEXTION_CONTAINER={nxt}",
               "-e", "FIRMWARE_DIR=/data/firmware",
               "virtual-nspanel/web-dashboard")
        dash_port, broker_port = published_port(dashc, 8090), published_port(mq, 1883)
        base = f"http://127.0.0.1:{dash_port}" if dash_port else None
        check("live dashboard published", base is not None)
        if not base or not broker_port:
            return
        ok, end = False, time.time() + 90
        while time.time() < end and not ok:
            try:
                ok = req("GET", base + "/api/status")[0] == 200
            except Exception:
                pass
            if not ok:
                time.sleep(3)
        check("live dashboard up", ok)
        if not ok:
            return

        seen = collect_mqtt(mod, broker_port, "nspanel-emu/status", timeout=300)
        check("panel online on MQTT (precondition)", seen == "online")

        status, body = req("GET", base + "/api/diagnostics", timeout=60)
        diag = json.loads(body)
        check("live diagnostics: serial booted with core milestones",
              status == 200 and diag["serial"]["health"] == "booted" and
              {"setup_complete", "mqtt_connected", "display_connected"} <= set(diag["serial"]["milestones_found"]),
              str((diag["serial"]["health"], diag["serial"]["crashes"][:3])))
        rows = {r["component"]: r["status"] for r in diag["hardware_compatibility"]["rows"]}
        check("live compat: wifi unsupported + hmi scripts degraded",
              rows.get("wifi_radio") == "unsupported" and rows.get("hmi_scripts") == "degraded", str(rows))
        check("live uart: viewer state + bridge tap sidecar counters",
              diag["uart"]["viewer"] is not None and diag["uart"]["tap"] is not None and
              (diag["uart"]["tap"]["rx_bytes"] or 0) > 0 and (diag["uart"]["tap"]["tx_bytes"] or 0) > 0,
              str(diag["uart"])[:300])
        check("live perf: boot timing measured from docker timestamps",
              diag["performance"]["boot_to_setup_s"] is not None, str(diag["performance"]["boot_to_setup_s"]))

        status, body = req("POST", base + "/api/scenarios/run",
                           json.dumps({"name": "reboot-reconnect"}).encode(), "application/json", timeout=420)
        result = json.loads(body)
        check("live builtin scenario reboot-reconnect passes",
              status == 200 and result["passed"] is True, str(result)[:400])

        # Legacy snapshot: no marker on the fresh volume -> files {} expected.
        status, body = req("POST", base + "/api/snapshots",
                           json.dumps({"label": "live"}).encode(), "application/json")
        man = json.loads(body)
        check("live snapshot taken (inconsistent while running)",
              status == 201 and man["consistent"] is False, str(body[:300]))
        status, _ = req("POST", base + "/api/snapshots/restore",
                        json.dumps({"id": man["id"]}).encode(), "application/json", timeout=60)
        check("live restore while running -> 409", status == 409)
        # Change the selection marker, then restore the snapshot state.
        status, _ = req("POST", base + "/api/firmware/select",
                        json.dumps({"kind": "builtin", "name": "micropython"}).encode(), "application/json")
        check("live marker changed to micropython (not rebooted)", status == 200)
        status, _ = req("POST", base + "/api/power",
                        json.dumps({"action": "stop"}).encode(), "application/json", timeout=120)
        stopped, end = False, time.time() + 60
        while time.time() < end and not stopped:
            stopped = container_state(esp) == "exited"
            if not stopped:
                time.sleep(2)
        check("live panel stopped before restore", status == 200 and stopped)
        status, body = req("POST", base + "/api/snapshots/restore",
                           json.dumps({"id": man["id"]}).encode(), "application/json", timeout=60)
        check("live restore removes the later marker", status == 200, str(body[:300]))
        status, body = req("GET", base + "/api/firmware")
        check("live selection back to default after restore",
              json.loads(body)["selected"].get("esp32_firmware") in (None, "nspanel") and
              json.loads(body)["selected"].get("kind") in (None, "builtin"), str(body[:300]))
        status, _ = req("POST", base + "/api/power",
                        json.dumps({"action": "start"}).encode(), "application/json", timeout=120)
        check("live panel started after restore", status == 200 and container_state(esp) == "running")
        # Fresh boot evidence: the log window (1000 lines) only holds ~2
        # boots, so reset-line counting saturates; use container uptime
        # from inspect (small = just started) + a booted classification.
        booted_again, end = False, time.time() + 300
        while time.time() < end and not booted_again:
            try:
                _, b = req("GET", base + "/api/diagnostics", timeout=60)
                d = json.loads(b)
                uptime = d["performance"]["containers"]["esp32-emulator"]["uptime_s"]
                booted_again = (d["serial"]["health"] == "booted" and uptime is not None
                                and uptime < 240 and d["serial"]["reset_lines"] >= 1)
            except Exception:
                pass
            if not booted_again:
                time.sleep(10)
        check("live panel rebooted after restore (small uptime + booted serial)", booted_again)
    finally:
        for name in (dashc, esp, nxt, mq):
            docker("rm", "-f", name)
        docker("network", "rm", net)
        docker("volume", "rm", vol)


def main():
    print("=== Milestone 6: advanced debugging & compatibility (Stage 8) ===")
    try:
        mod = load("dashboard", os.path.join(DASH_DIR, "dashboard.py"))
        test_classify(mod)
        test_summaries(mod)
        test_tap()
        test_dashboard_units(mod)
        test_structure()
        test_http(mod)
        if os.environ.get("M6_LIVE") == "1":
            test_live(mod)
        else:
            print("live: skipped (set M6_LIVE=1; build the four images first)")
    except Exception:
        import traceback
        traceback.print_exc()
        check("run completed without exception", False)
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
