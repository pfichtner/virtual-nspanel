"""Milestone 5 self-check: multiple virtual devices (PRD Stage 7).

Host-only checks (no Docker, loopback HTTP only):
  - patch_identity.py: rename a synthetic ESP32 factory image at the same
    footprint (shorter name NUL-padded inside its strings, /status suffix
    kept), trailer recomputed, refusals (longer name, corrupt trailer),
    eFuse CRC known-vector + per-device MAC;
  - DeviceRegistry + Dashboard.create/duplicate/delete against a FakeDocker
    (container names/env/ports/labels, per-device markers, persistence,
    allocation, validation);
  - HTTP API against stub viewers + FakeDocker: /api/devices CRUD, per-device
    status/display/touch/serial/power/firmware-select, per-device MQTT
    relay separation, legacy device protected;
  - ha_setup multi-panel helpers (automation merge/identity).

Live checks (opt-in, SKIP -- never fake -- when unavailable):
  M5_LIVE=1 python3 tests/test_milestone5.py
    Topology: mosquitto + nextion + esp32 manual panel (DEVICE_NAME=
    nspanel-02, per-device flash on a volume) + dashboard. Creates a second
    panel (nspanel-03) through the dashboard API, asserts BOTH panels come
    online on MQTT under their own topics, touches the created panel's
    display, stops+deletes it via the dashboard, and asserts the first
    panel is untouched throughout.

Builds first:
  docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator
  docker build -t virtual-nspanel/nextion-emulator .
  docker build -t virtual-nspanel/mosquitto services/mosquitto
  docker build -t virtual-nspanel/web-dashboard services/web-dashboard

Usage:  python3 tests/test_milestone5.py       (exits non-zero on failure)
"""

import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DASH_DIR = os.path.join(ROOT, "services", "web-dashboard")
ESP_DIR = os.path.join(ROOT, "services", "esp32-emulator")
HA_SETUP = os.path.join(ROOT, "services", "homeassistant", "ha_setup.py")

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


# --- patch_identity + efuse ---
def synthetic_flash():
    seg = b"nspanel-emu\x00padpad\x00nspanel-emu/status\x00tail-bytes\x00"
    img = bytearray(b"\xe9\x01" + b"\x00" * 22)
    img += struct.pack("<II", 0x3F400020, len(seg)) + seg
    aligned = (len(img) + 15) // 16 * 16
    img += b"\x00" * (aligned - len(img))
    cksum = 0xEF
    for b in seg:
        cksum ^= b
    img[aligned - 1] = cksum
    img += hashlib.sha256(bytes(img)).digest()
    flash = bytearray(b"\xff" * 0x20000)
    struct.pack_into("<HBBII", flash, 0x8000, 0x50AA, 0x00, 0x00, 0x10000, 0x10000)
    flash[0x8000 + 12:0x8000 + 17] = b"factory"
    flash[0x10000:0x10000 + len(img)] = img
    return flash


def test_patch_identity(patch, efuse):
    print("patch_identity / efuse:")
    check("efuse CRC known vector (default MAC -> 0x26)",
          efuse.mac_crc(bytes.fromhex("246f28000001")) == 0x26)
    img1 = efuse.make_efuse()
    check("efuse default image unchanged (124 B, MAC, CRC, version)",
          len(img1) == 124 and img1[0x5D:0x63].hex() == "246f28000001"
          and img1[0x5C] == 0x26 and img1[0x73] == 0x01)
    img2 = efuse.make_efuse(bytes.fromhex("246f28000002"))
    check("efuse per-device MAC + recomputed CRC",
          img2[0x5D:0x63].hex() == "246f28000002" and img2[0x5C] == efuse.mac_crc(bytes.fromhex("246f28000002")))

    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "flash.bin")
        open(path, "wb").write(synthetic_flash())
        before = open(path, "rb").read()
        patch.patch_identity(path, "nspanel-emu", "nspanel-02",
                             os.path.join(td, "efuse.bin"), 2)
        after = open(path, "rb").read()
        check("rename keeps flash size/footprint", len(after) == len(before))
        check("shorter name NUL-padded in its string",
              b"nspanel-02\x00\x00padpad\x00" in after)
        check("baked /status topic renamed, suffix kept",
              b"nspanel-02/status\x00" in after and b"nspanel-emu" not in after)
        fl = bytearray(after)
        app = patch.find_app_offset(fl)
        al, ck, _ = patch.app_trailer(fl, app)
        check("checksum + SHA-256 trailer recomputed and verify",
              patch.verify_trailer(fl, app, al, ck))
        check("efuse file written with seed MAC",
              open(os.path.join(td, "efuse.bin"), "rb").read()[0x5D:0x63].hex() == "246f28000002")

        open(path, "wb").write(synthetic_flash())
        try:
            patch.patch_identity(path, "nspanel-emu", "nspanel-longer-device")
            rejected = False
        except ValueError:
            rejected = True
        check("longer name refused", rejected)
        check("refused patch left file untouched",
              open(path, "rb").read() == synthetic_flash())

        bad = bytearray(synthetic_flash())
        bad[0x10000 + 80] ^= 0xFF     # inside the SHA-256 trailer area of this tiny image
        # locate trailer properly: corrupt one sha byte
        fl2 = bytearray(synthetic_flash())
        app2 = patch.find_app_offset(fl2)
        al2, _ck2, _ = patch.app_trailer(fl2, app2)
        fl2[al2 + 3] ^= 0xFF
        open(path, "wb").write(fl2)
        try:
            patch.patch_identity(path, "nspanel-emu", "nspanel-02")
            rejected = False
        except ValueError:
            rejected = True
        check("corrupt-trailer image refused", rejected)


# --- FakeDocker + registry/dashboard units ---
class FakeDocker:
    def __init__(self):
        self.available = True
        self.name_map = {}
        self.containers_data = {}   # name -> {id,name,state,labels,create kwargs}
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

    def discover_repo_root(self, explicit=None):
        return explicit or "/host/repo"

    def action(self, act, device=None):
        self.actions.append((act, device["id"] if device else None))
        return [device["esp32_container"]] if device and not device.get("legacy") else ["esp32-emulator"]

    def logs(self, service, tail=200):
        return f"logs of {service}\n"

    def logs_for(self, name, tail=200):
        return f"logs of {name}\n"


def test_registry(mod):
    print("registry / create / duplicate / delete (FakeDocker):")
    fake = FakeDocker()
    with tempfile.TemporaryDirectory() as td:
        dash = mod.Dashboard(td, docker=fake)
        check("legacy primary seeded", dash.registry.primary()["id"] == "nspanel-emu"
              and dash.registry.primary()["legacy"] is True)
        dev = dash.create_device("nspanel-02")
        esp = fake.containers_data["vnp-nspanel-02-esp32"]
        check("create: esp32 env carries identity + marker + uart target",
              "DEVICE_NAME=nspanel-02" in esp["env"]
              and "SELECTED_ENV=/firmware/selected-nspanel-02.env" in esp["env"]
              and "DEVICE_MAC_SEED=2" in esp["env"]
              and "NEXTION_TCP=vnp-nspanel-02-nextion:5000" in esp["env"])
        check("create: ports allocated past legacy (6054/8081/5001)",
              dev["ports"] == {"api": 6054, "viewer": 8081, "uart": 5001}
              and esp["ports"] == {6053: 6054})
        check("create: per-device marker written, legacy marker untouched",
              "ESP32_FIRMWARE=nspanel" in open(os.path.join(td, "selected-nspanel-02.env")).read()
              and not os.path.exists(os.path.join(td, "selected.env")))
        check("create: nextion container labelled + command",
              fake.containers_data["vnp-nspanel-02-nextion"]["labels"].get("virtual-nspanel.role") == "nextion"
              and "--hmi-path" in " ".join(fake.containers_data["vnp-nspanel-02-nextion"]["cmd"]))
        check("create: siblings get compose-mirroring source binds (repo discovered)",
              esp["binds"] == ["fwvol:/firmware",
                                "/host/repo/services/esp32-emulator/run.sh:/opt/run.sh:ro",
                                "/host/repo/services/esp32-emulator/patch_identity.py:/opt/patch_identity.py:ro"]
              and "/host/repo/nspanel:/app/nspanel:ro" in fake.containers_data["vnp-nspanel-02-nextion"]["binds"]
              and "/host/repo/displays:/app/displays:ro" in fake.containers_data["vnp-nspanel-02-nextion"]["binds"])
        dash2 = mod.Dashboard(td, docker=FakeDocker())
        check("registry persists across reload",
              [d["id"] for d in dash2.registry.list()] == ["nspanel-emu", "nspanel-02"])

        auto = dash.create_device()
        check("auto-name picks next free slot (nspanel-03, seed 3, ports +1)",
              auto["id"] == "nspanel-03" and auto["mac_seed"] == 3
              and auto["ports"]["api"] == 6055)
        dup = dash.duplicate_device("nspanel-02")
        check("duplicate: new identity, same firmware spec",
              dup["id"] == "nspanel-04" and dup["firmware"] == {"kind": "builtin", "name": "nspanel"})

        try:
            dash.create_device("nspanel-toolongname")
            rejected = False
        except ValueError:
            rejected = True
        check("builtin nspanel: >11-char name refused (rename limit)", rejected)
        try:
            dash.create_device("Bad Name")
            rejected = False
        except ValueError:
            rejected = True
        check("invalid device name refused", rejected)
        mp = dash.create_device("panelmp", {"kind": "builtin", "name": "micropython"})
        check("micropython device: longer name allowed (no rename)",
              mp["id"] == "panelmp" and mp["firmware"]["name"] == "micropython")

        gone = dash.delete_device("nspanel-02")
        check("delete removes containers + per-device files + registry entry",
              gone == "nspanel-02"
              and "vnp-nspanel-02-esp32" in fake.removed
              and "vnp-nspanel-02-esp32" not in fake.containers_data
              and not os.path.exists(os.path.join(td, "selected-nspanel-02.env"))
              and "nspanel-02" not in [d["id"] for d in dash.registry.list()])
        try:
            dash.delete_device("nspanel-emu")
            rejected = False
        except ValueError:
            rejected = True
        check("legacy primary not deletable from dashboard", rejected)

    # No discoverable repo (baked dashboard image): siblings fall back to
    # the images' baked source copies -- firmware volume bind only.
    class NoRepoDocker(FakeDocker):
        discover_repo_root = None
    with tempfile.TemporaryDirectory() as td:
        fake2 = NoRepoDocker()
        dash3 = mod.Dashboard(td, docker=fake2)
        dash3.create_device("nspanel-02")
        check("create without repo: baked-source fallback (firmware bind only)",
              fake2.containers_data["vnp-nspanel-02-esp32"]["binds"] == ["fwvol:/firmware"]
              and fake2.containers_data["vnp-nspanel-02-nextion"]["binds"] == [])


def test_structure():
    print("structure:")
    runsh = open(os.path.join(ESP_DIR, "run.sh")).read()
    for needle, label in [
        ("SELECTED_ENV", "run.sh honours per-device SELECTED_ENV"),
        ("/firmware/selected.env", "run.sh legacy default marker kept"),
        ("patch_identity.py", "run.sh renames per-device flash at first boot"),
        ("flash-${DEVICE_ID}.bin", "run.sh per-device flash file"),
        ("efuse-${DEVICE_ID}.bin", "run.sh per-device eFuse file"),
        ("hostfwd=tcp::6053-10.0.2.15:6053", "M3 hostfwd still present"),
    ]:
        check(f"esp32 {label}", needle in runsh)
    dockerfile = open(os.path.join(ESP_DIR, "Dockerfile")).read()
    check("esp32 image ships patch_identity+efuse and python3 runtime",
          "COPY patch_identity.py efuse.py /opt/" in dockerfile and "tini python3" in dockerfile)
    dash_src = open(os.path.join(DASH_DIR, "dashboard.py")).read()
    for needle, label in [
        ("/api/devices", "dashboard device routes"),
        ("create_device", "dashboard create_device"),
        ("duplicate_device", "dashboard duplicate"),
        ("delete_device", "dashboard delete"),
        ("devices.json", "dashboard registry persistence"),
        ("discover_repo_root", "dashboard repo discovery for sibling source binds"),
    ]:
        check(f"dashboard {label}", needle in dash_src)
    compose = open(os.path.join(ROOT, "docker-compose.yml")).read()
    check("compose dashboard gets ESP32_IMAGE/NEXTION_IMAGE for created panels",
          "ESP32_IMAGE:" in compose and "NEXTION_IMAGE:" in compose)
    check("README.milestone5.md exists", os.path.isfile(os.path.join(ROOT, "README.milestone5.md")))


def test_ha_helpers(ha):
    print("ha_setup multi-panel helpers:")
    e1 = ha.automation_yaml("dev-primary")
    e2 = ha.automation_yaml("dev-second", "nspanel-02")
    merged = ha.merge_automation(e1, e2, "nspanel_easy_virtual_nspanel_02")
    check("merge keeps both panels' automations",
          "- id: nspanel_easy_virtual\n" in merged and "nspanel_easy_virtual_nspanel_02" in merged)
    replaced = ha.merge_automation(merged, ha.automation_yaml("dev-primary-v2"), "nspanel_easy_virtual")
    check("re-run replaces own entry only",
          replaced.count("- id: nspanel_easy_virtual\n") == 1
          and "dev-primary-v2" in replaced and "dev-second" in replaced)
    check("primary identity unchanged (Milestone 3 back-compat)",
          ha.automation_identity("nspanel-emu") == ("nspanel_easy_virtual", "NSPanel Easy (virtual)"))


# --- host HTTP integration ---
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def make_viewer(page, touches):
    class Viewer(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.startswith("/state"):
                body = json.dumps({"page": page, "commands": [f"page {page}"], "errors": []}).encode()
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


def req(method, url, data=None, ctype=None, timeout=10):
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": ctype} if ctype else {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def start_srv(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_http(mod):
    print("http (stub viewers x2 + FakeDocker):")
    touches_a, touches_b = [], []
    srv_a, url_a = start_srv(make_viewer("home", touches_a))
    srv_b, url_b = start_srv(make_viewer("boot", touches_b))
    try:
        with tempfile.TemporaryDirectory() as td:
            fake = FakeDocker()
            dash = mod.Dashboard(td, docker=fake, nextion_http=url_a)
            # created devices resolve by container DNS in prod; on the host
            # route them to stub B instead.
            dash.nextion_base = lambda device=None: (
                url_a if (device and device.get("legacy")) or device is None else url_b)
            srv, base = start_srv(type("H", (mod.Handler,), {"dash": dash}))
            try:
                status, body = req("GET", base + "/api/devices")
                devs = json.loads(body)["devices"]
                check("devices list: primary only at start",
                      status == 200 and [d["id"] for d in devs] == ["nspanel-emu"])
                status, body = req("POST", base + "/api/devices",
                                   json.dumps({"name": "nspanel-02"}).encode(), "application/json")
                created = json.loads(body)
                check("create via API (201, identity, ports)",
                      status == 201 and created["id"] == "nspanel-02"
                      and created["ports"]["api"] == 6054, str(body[:200]))

                status, body = req("GET", base + "/api/status?device=nspanel-02")
                st = json.loads(body)
                check("status(device): own display page from its viewer",
                      st["device"] == "nspanel-02" and st["display"]["page"] == "boot")
                check("status(device): containers resolved by device name",
                      st["containers"].get("esp32-emulator", {}).get("name") == "vnp-nspanel-02-esp32")
                check("status: devices list embedded for the selector",
                      len(st["devices"]) == 2)

                status, _ = req("POST", base + "/display/touch",
                                json.dumps({"device": "nspanel-02", "kind": "down", "x": 5, "y": 6}).encode(),
                                "application/json")
                check("touch routed to the selected device's viewer only",
                      status == 200 and touches_b[-1:] == [{"kind": "down", "x": 5, "y": 6}]
                      and not touches_a)

                status, body = req("GET", base + "/api/serial?service=esp32-emulator&device=nspanel-02")
                check("serial(device) reads that device's container",
                      status == 200 and b"vnp-nspanel-02-esp32" in body)

                status, body = req("POST", base + "/api/power",
                                   json.dumps({"action": "stop", "device": "nspanel-02"}).encode(),
                                   "application/json")
                check("power(device) acts on that device only",
                      status == 200 and fake.actions[-1:] == [("stop", "nspanel-02")])

                status, body = req("POST", base + "/api/firmware/select",
                                   json.dumps({"device": "nspanel-02", "kind": "builtin",
                                               "name": "micropython"}).encode(), "application/json")
                marker2 = open(os.path.join(td, "selected-nspanel-02.env")).read()
                check("firmware select(device) writes only that device's marker",
                      status == 200 and "ESP32_FIRMWARE=micropython" in marker2
                      and not os.path.exists(os.path.join(td, "selected.env")))

                dash.record_mqtt("nspanel-02/switch/relay_1/state", "ON")
                dash.record_mqtt("nspanel-emu/switch/relay_1/state", "OFF")
                check("MQTT relays separated per device",
                      dash.mqtt_state("nspanel-02")["relays"] == {"relay_1": "ON"}
                      and dash.mqtt_state("nspanel-emu")["relays"] == {"relay_1": "OFF"})

                status, _ = req("POST", base + "/api/devices",
                                json.dumps({"name": "Bad Name"}).encode(), "application/json")
                check("invalid create rejected (400)", status == 400)
                status, _ = req("DELETE", base + "/api/devices/nspanel-emu")
                check("delete primary rejected (400)", status == 400)
                status, body = req("DELETE", base + "/api/devices/nspanel-02")
                check("delete created device (200, containers gone)",
                      status == 200 and "vnp-nspanel-02-esp32" not in fake.containers_data)
                status, body = req("GET", base + "/api/devices")
                check("devices list back to primary only",
                      [d["id"] for d in json.loads(body)["devices"]] == ["nspanel-emu"])
            finally:
                srv.shutdown()
    finally:
        srv_a.shutdown(); srv_b.shutdown()


# --- live checks (opt-in) ---
def docker(*args, **kw):
    return subprocess.run(["docker"] + list(args), capture_output=True, text=True, **kw)


def published_port(container, private):
    out = docker("port", container, f"{private}/tcp").stdout.strip()
    return int(out.rsplit(":", 1)[1]) if ":" in out else None


def container_state(name):
    r = docker("inspect", "--format", "{{.State.Status}}", name)
    return r.stdout.strip() if r.returncode == 0 else None


def collect_mqtt(mod, port, wanted, timeout=240):
    """Subscribe to `#` on the broker; return {topic: payload} once every
    wanted topic has been seen `online` (or at timeout)."""
    seen = {}
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.settimeout(1.0)
    s.sendall(mod.mqtt_connect_packet("m5-live-sub"))
    buf = b""
    end = time.time() + timeout
    while time.time() < end:
        if all(seen.get(t) == "online" for t in wanted):
            break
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
            s.sendall(mod.mqtt_subscribe_packet(1, "#"))
        elif pkt[0] & 0xF0 == 0x30:
            topic, payload = mod.mqtt_parse_publish(pkt)
            seen[topic] = payload
    s.close()
    return seen


def test_live(mod):
    print("live multi-device (M5_LIVE=1):")
    if not shutil.which("docker"):
        print("   [SKIP] docker not found"); return
    for img in ("virtual-nspanel/esp32-emulator", "virtual-nspanel/nextion-emulator",
                "virtual-nspanel/mosquitto", "virtual-nspanel/web-dashboard"):
        if docker("image", "inspect", img).returncode != 0:
            print(f"   [SKIP] image {img} not present (build it first, see docstring)"); return
    tag = str(os.getpid())
    net, vol = f"m5lab-{tag}", f"m5fw-{tag}"
    mq, nxt, esp, dash = f"m5mq-{tag}", f"m5next-{tag}", f"m5esp-{tag}", f"m5dash-{tag}"
    r = docker("network", "create", "--subnet", "172.30.0.0/24", net)
    if r.returncode != 0:
        print(f"   [SKIP] cannot create lab network (subnet in use?): {r.stderr.strip()[:120]}"); return
    esp03, nxt03 = "vnp-nspanel-03-esp32", "vnp-nspanel-03-nextion"
    try:
        docker("volume", "create", vol)
        docker("run", "-d", "--network", net, "--ip", "172.30.0.10", "--name", mq,
               "-P", "virtual-nspanel/mosquitto")
        docker("run", "-d", "--network", net, "--name", nxt, "-P",
               "--entrypoint", "python3", "virtual-nspanel/nextion-emulator",
               "-u", "run_emulator.py", "--host", "0.0.0.0",
               "--hmi-path", "/app/displays/hmi/nspanel_landscape.hmi")
        # Panel 1: manual topology, but through the Milestone 5 device path
        # (per-device volume flash renamed to nspanel-02 at first boot).
        docker("run", "-d", "-i", "--network", net, "--name", esp,
               "-v", f"{vol}:/firmware",
               "-e", "ESP32_FIRMWARE=nspanel", "-e", f"NEXTION_TCP={nxt}:5000",
               "-e", "DEVICE_ID=nspanel-02", "-e", "DEVICE_NAME=nspanel-02",
               # seed 9: the manual panel bypasses the dashboard registry, so
               # it must not reuse the seed the dashboard allocates (2).
               "-e", "DEVICE_MAC_SEED=9",
               "virtual-nspanel/esp32-emulator")
        docker("run", "-d", "--network", net, "--name", dash, "-P",
               "-v", f"{vol}:/data/firmware", "-v", "/var/run/docker.sock:/var/run/docker.sock",
               "-e", f"NEXTION_HTTP=http://{nxt}:8080", "-e", f"MQTT_HOST={mq}",
               "-e", f"ESP32_CONTAINER={esp}", "-e", f"NEXTION_CONTAINER={nxt}",
               "-e", "FIRMWARE_DIR=/data/firmware",
               "virtual-nspanel/web-dashboard")
        dash_port = published_port(dash, 8090)
        broker_port = published_port(mq, 1883)
        base = f"http://127.0.0.1:{dash_port}" if dash_port else None
        check("dashboard published", base is not None)
        if not base:
            return
        ok, end = False, time.time() + 90
        while time.time() < end and not ok:
            try:
                status, body = req("GET", base + "/api/status")
                ok = status == 200
            except Exception:
                pass
            if not ok:
                time.sleep(3)
        check("dashboard up", ok)
        status, body = req("POST", base + "/api/devices",
                           json.dumps({"name": "nspanel-03"}).encode(), "application/json")
        check("dashboard created panel nspanel-03 (201)",
              status == 201 and json.loads(body)["id"] == "nspanel-03", str(body[:300]))
        check("created containers exist",
              container_state(esp03) in ("running", "created")
              and container_state(nxt03) in ("running", "created"))

        seen = collect_mqtt(mod, broker_port,
                            ["nspanel-02/status", "nspanel-03/status"], timeout=300)
        check("BOTH panels online on MQTT under their own identities",
              seen.get("nspanel-02/status") == "online"
              and seen.get("nspanel-03/status") == "online"
              and seen.get("nspanel-emu/status") is None,
              str({k: v for k, v in seen.items() if k.endswith("/status")}))

        status, body = req("GET", base + "/api/status?device=nspanel-03")
        st3 = json.loads(body)
        check("created panel: running, display page served by its own viewer",
              st3["running"] is True and st3["display"]["page"] is not None,
              str(st3.get("display"))[:200])
        status, _ = req("POST", base + "/display/touch",
                        json.dumps({"device": "nspanel-03", "kind": "down", "x": 240, "y": 160}).encode(),
                        "application/json")
        check("touch to created panel's display proxied (200)", status == 200)

        status, _ = req("POST", base + "/api/power",
                        json.dumps({"action": "stop", "device": "nspanel-03"}).encode(),
                        "application/json", timeout=120)
        stopped, end = False, time.time() + 60
        while time.time() < end and not stopped:
            stopped = container_state(esp03) == "exited"
            if not stopped:
                time.sleep(2)
        check("stop(device) stops only that panel",
              status == 200 and stopped and container_state(esp) == "running")

        status, _ = req("DELETE", base + "/api/devices/nspanel-03", timeout=120)
        check("delete(device) removes its containers, panel 1 untouched",
              status == 200 and container_state(esp03) is None
              and container_state(nxt03) is None and container_state(esp) == "running")
        # per-device flash persisted on the volume (independent of containers)
        r = docker("run", "--rm", "-v", f"{vol}:/firmware", "--entrypoint", "sh",
                   "virtual-nspanel/esp32-emulator", "-c", "ls /firmware")
        check("per-device flash files on volume, distinct per panel",
              "flash-nspanel-02.bin" in r.stdout and "flash-nspanel-03.bin" not in r.stdout
              and "efuse-nspanel-02.bin" in r.stdout, r.stdout.strip()[:200])
    finally:
        for name in (dash, esp03, nxt03, esp, nxt, mq):
            docker("rm", "-f", name)
        docker("network", "rm", net)
        docker("volume", "rm", vol)


def main():
    print("=== Milestone 5: multiple virtual devices (Stage 7) ===")
    try:
        mod = load("dashboard", os.path.join(DASH_DIR, "dashboard.py"))
        patch = load("patch_identity", os.path.join(ESP_DIR, "patch_identity.py"))
        efuse = load("efuse", os.path.join(ESP_DIR, "efuse.py"))
        ha = load("ha_setup", HA_SETUP)
        test_patch_identity(patch, efuse)
        test_registry(mod)
        test_structure()
        test_ha_helpers(ha)
        test_http(mod)
        if os.environ.get("M5_LIVE") == "1":
            test_live(mod)
        else:
            print("live: skipped (set M5_LIVE=1; build the four images first)")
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
