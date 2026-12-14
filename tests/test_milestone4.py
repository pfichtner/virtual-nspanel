"""Milestone 4 self-check: web management dashboard (PRD Stage 6 + Stage 2).

Structural / unit / host-HTTP checks (no Docker, no network beyond loopback):
  - firmware magic-byte validation, SHA-256 catalog, selection marker format
    (the contract esp32 run.sh reads), marker strings in run.sh + compose,
  - minimal MQTT packet build/parse, Docker log demux, multipart parsing,
  - the dashboard HTTP API against a stub nextion Viewer (status, upload,
    invalid-upload rejection, select, display proxy + touch, optional token).

Live checks (opt-in, SKIP -- never fake -- when unavailable):
  M4_LIVE=1 python3 tests/test_milestone4.py
    Topology: mosquitto + nextion-emulator (real HMI) + esp32-emulator
    (NSPanel firmware) + web-dashboard sharing a firmware volume. Uploads the
    esp32 image's own MicroPython flash through the dashboard, selects it,
    reboots via the dashboard, and asserts the firmware that boots is
    MicroPython -- i.e. selection really reaches QEMU, not just a JSON file.

Builds first:
  docker build -t virtual-nspanel/web-dashboard services/web-dashboard
  docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator
  docker build -t virtual-nspanel/nextion-emulator .
  docker build -t virtual-nspanel/mosquitto services/mosquitto

Usage:  python3 tests/test_milestone4.py       (exits non-zero on failure)
"""

import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import traceback
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DASH_DIR = os.path.join(ROOT, "services", "web-dashboard")
ESP_DIR = os.path.join(ROOT, "services", "esp32-emulator")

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


# --- unit checks ---
def test_units(mod):
    print("units:")
    check("magic at offset 0 accepted", mod.valid_firmware(b"\xe9" + b"\x00" * 64))
    check("magic at 0x1000 accepted (full flash)",
          mod.valid_firmware(b"\xff" * 0x1000 + b"\xe9" + b"\x00" * 32))
    check("garbage rejected", not mod.valid_firmware(b"not firmware at all"))
    check("empty rejected", not mod.valid_firmware(b""))

    with tempfile.TemporaryDirectory() as td:
        store = mod.FirmwareStore(td)
        data = b"\xe9" + b"\x42" * 8192
        meta = store.add("app.bin", data, 0x10000)
        check("upload catalogued with sha256/size/offset",
              meta["sha256"] == hashlib.sha256(data).hexdigest()
              and meta["size"] == len(data) and meta["flash_address"] == 0x10000
              and os.path.isfile(os.path.join(td, meta["file"])))
        again = mod.FirmwareStore(td)
        check("catalog persists across reload", again.uploads.get(meta["sha256"], {}).get("size") == len(data))
        try:
            store.add("bad.bin", b"junk", 0)
            rejected = False
        except ValueError:
            rejected = True
        check("invalid image rejected", rejected)
        try:
            store.add("big.bin", b"\xe9" + b"\x00" * (mod.MAX_UPLOAD), 0)
            rejected = False
        except ValueError:
            rejected = True
        check("oversize image rejected", rejected)
        sel = store.select_upload(meta["sha256"])
        marker = open(store.marker_path).read()
        check("select writes run.sh marker (FILE=<sha>.bin, OFFSET, custom)",
              f"FILE={meta['sha256']}.bin" in marker and "OFFSET=65536" in marker
              and "ESP32_FIRMWARE=custom" in marker and sel.get("kind") == "upload")
        store.select_builtin("micropython")
        check("select builtin writes ESP32_FIRMWARE marker",
              "ESP32_FIRMWARE=micropython" in open(store.marker_path).read())

    # MQTT packet helpers
    connect = mod.mqtt_connect_packet("test-client")
    check("mqtt CONNECT packet shaped right", connect[0] == 0x10 and b"MQTT" in connect
          and b"test-client" in connect)
    sub = mod.mqtt_subscribe_packet(1, "nspanel-emu/#")
    check("mqtt SUBSCRIBE packet shaped right", sub[0] == 0x82 and b"nspanel-emu/#" in sub)
    body = mod._enc_utf("nspanel-emu/status") + b"online"
    pkt = b"\x30" + mod._enc_len(len(body)) + body
    check("mqtt PUBLISH parse", mod.mqtt_parse_publish(pkt) == ("nspanel-emu/status", "online"))
    whole, rest = mod.mqtt_split(pkt + b"\xd0\x00")
    check("mqtt split full packet", whole == pkt and rest == b"\xd0\x00")
    none, rest = mod.mqtt_split(pkt[:3])
    check("mqtt split incomplete waits", none is None and rest == pkt[:3])

    # Docker log demux (both multiplexed frames and raw TTY bytes)
    frame = lambda payload: b"\x01\x00\x00\x00" + struct.pack(">I", len(payload)) + payload
    check("docker logs demux frames",
          mod.demux_docker_logs(frame(b"hello ") + frame(b"world\n")) == "hello world\n")
    check("docker logs raw passthrough", mod.demux_docker_logs(b"tty bytes\n") == "tty bytes\n")

    # multipart
    boundary = "XBOUND"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"offset\"\r\n\r\n4096\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.bin\"\r\n"
            "\r\n").encode() + b"\xe9abc\r\n" + f"--{boundary}--\r\n".encode()
    fields = mod.parse_multipart(body, f"multipart/form-data; boundary={boundary}")
    check("multipart parse file+field",
          fields["file"] == ("a.bin", b"\xe9abc") and fields["offset"][1] == b"4096")


def test_structure():
    print("structure:")
    runsh = open(os.path.join(ESP_DIR, "run.sh")).read()
    for needle, label in [
        ("/firmware/selected.env", "run.sh reads the dashboard marker"),
        ("FLASH_FILE=/firmware/", "run.sh resolves FILE on the volume"),
        ("custom", "run.sh knows the custom variant"),
        ("dd if=/dev/zero", "run.sh pads partial uploads to a 4 MB flash"),
        ("hostfwd=tcp::6053-10.0.2.15:6053", "M3 hostfwd still present"),
    ]:
        check(f"esp32 {label}", needle in runsh)

    compose = open(os.path.join(ROOT, "docker-compose.yml")).read()
    check("compose web-dashboard service (parent python, 8090, socket, volume, source mount)",
          "image: python:3.12-slim" in compose
          and "build: ./services/web-dashboard" not in compose
          and '"8090:8090"' in compose
          and "/var/run/docker.sock:/var/run/docker.sock" in compose
          and "./services/web-dashboard:/app:ro" in compose
          and "firmware-store:/data/firmware" in compose)
    check("compose esp32 mounts firmware-store writable (QEMU flash is rw)",
          "firmware-store:/firmware" in compose and "firmware-store:/firmware:ro" not in compose)
    check("compose declares firmware-store volume", "\nvolumes:\n  firmware-store:\n" in compose)

    dash_src = open(os.path.join(DASH_DIR, "dashboard.py")).read()
    check("dashboard page: bezel stage + theme toggle + shared tokens",
          'id="screen"' in dash_src and 'class="bezel"' in dash_src
          and "data-theme" in dash_src and "vns-theme" in dash_src)
    check("dashboard page: zoom resizes stage-sizer (bezel follows, no crop)",
          'class="stage-sizer"' in dash_src and '[data-zoom="150"] .stage-sizer' in dash_src)
    check("dashboard page: no external assets (offline, stdlib only)",
          "cdn." not in dash_src and "unpkg" not in dash_src and "tailwind" not in dash_src.lower())

    dockerfile = open(os.path.join(DASH_DIR, "Dockerfile")).read()
    check("dashboard standalone Dockerfile: stdlib python + dashboard.py only",
          "FROM python:3.12-slim" in dockerfile and "COPY dashboard.py" in dockerfile)
    check("README.milestone4.md exists",
          os.path.isfile(os.path.join(ROOT, "README.milestone4.md")))


# --- host HTTP integration against a stub Viewer ---
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class StubViewer(http.server.BaseHTTPRequestHandler):
    touches = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/state":
            body, ctype = json.dumps({"page": "home", "commands": ["page home"],
                                      "errors": []}).encode(), "application/json"
        elif self.path == "/frame.png":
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
        StubViewer.touches.append(json.loads(self.rfile.read(n) or b"{}"))
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def req(method, url, data=None, ctype=None, headers=None, timeout=10):
    r = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": ctype} if ctype else {})
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.headers.get_content_type(), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get_content_type(), e.read()


def multipart(data, offset=0, filename="up.bin", boundary="MB4"):
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"offset\"\r\n\r\n{offset}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
            "\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def start(mod, dash):
    srv = mod.make_server(dash, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_http(mod):
    print("http (stub nextion viewer, no docker/mqtt):")
    stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubViewer)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    stub_url = f"http://127.0.0.1:{stub.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory() as td:
            dash = mod.Dashboard(td, docker=None, nextion_http=stub_url)
            srv, base = start(mod, dash)
            try:
                status, ctype, body = req("GET", base + "/")
                check("dashboard page serves", status == 200 and b"Virtual NSPanel" in body)
                status, _, body = req("GET", base + "/api/status")
                st = json.loads(body)
                check("status: device + display page from viewer",
                      status == 200 and st["device"] == "nspanel-emu"
                      and st["display"]["page"] == "home"
                      and st["display"]["uart_recent"] == ["page home"])
                check("status: no docker degrades, does not crash",
                      st["containers"] == {} and st["running"] is False)

                bad, ct = multipart(b"definitely not firmware")
                status, _, _ = req("POST", base + "/api/firmware", bad, ct)
                check("invalid upload rejected (400)", status == 400)

                fw = b"\xe9" + b"\x7f" * 4096
                good, ct = multipart(fw)
                status, _, body = req("POST", base + "/api/firmware", good, ct)
                sha = hashlib.sha256(fw).hexdigest()
                check("valid upload catalogued (201, sha256)",
                      status == 201 and json.loads(body)["sha256"] == sha)
                status, _, body = req("POST", base + "/api/firmware/select",
                                      json.dumps({"kind": "upload", "sha256": sha}).encode(),
                                      "application/json")
                check("select upload -> marker on disk",
                      status == 200 and f"FILE={sha}.bin" in open(os.path.join(td, "selected.env")).read())

                status, ctype, body = req("GET", base + "/display/frame.png")
                check("display frame proxied", status == 200 and body == PNG)
                status, _, _ = req("POST", base + "/display/touch",
                                   json.dumps({"kind": "down", "x": 10, "y": 20}).encode(),
                                   "application/json")
                check("touch proxied to viewer + recorded",
                      status == 200 and StubViewer.touches[-1:] == [{"kind": "down", "x": 10, "y": 20}]
                      and any("touch down (10,20)" in e["event"] for e in dash.hw_events))

                dash.record_mqtt("nspanel-emu/switch/relay_1/state", "ON")
                st = dash.status()
                check("relay state from MQTT + hw event",
                      st["mqtt"]["relays"] == {"relay_1": "ON"}
                      and any("relay relay_1 -> ON" in e["event"] for e in st["hardware_events"]))
            finally:
                srv.shutdown()

            # token auth on its own instance
            dash2 = mod.Dashboard(os.path.join(td, "auth"), docker=None,
                                  nextion_http=stub_url, token="s3cret")
            srv, base = start(mod, dash2)
            try:
                status, _, _ = req("GET", base + "/api/status")
                denied = status == 401
                status, _, _ = req("GET", base + "/api/status",
                                   headers={"Authorization": "Bearer s3cret"})
                check("DASHBOARD_TOKEN gates the API", denied and status == 200)
            finally:
                srv.shutdown()
    finally:
        stub.shutdown()


# --- live checks (opt-in) ---
def docker(*args, **kw):
    return subprocess.run(["docker"] + list(args), capture_output=True, text=True, **kw)


def test_live():
    print("live dashboard-managed firmware swap (M4_LIVE=1):")
    if not shutil.which("docker"):
        print("   [SKIP] docker not found")
        return
    for img in ("virtual-nspanel/esp32-emulator", "virtual-nspanel/nextion-emulator",
                "virtual-nspanel/mosquitto", "virtual-nspanel/web-dashboard"):
        if docker("image", "inspect", img).returncode != 0:
            print(f"   [SKIP] image {img} not present (build it first, see docstring)")
            return
    tag = str(os.getpid())
    net, mq, nxt, esp, dash = (f"m4lab-{tag}", f"m4mq-{tag}", f"m4next-{tag}",
                               f"m4esp-{tag}", f"m4dash-{tag}")
    vol = f"m4fw-{tag}"
    # Distinct subnet from the M1-M3 lab (172.30.0.0/24): this test asserts no
    # panel->broker MQTT (the firmware's broker IP is baked to 172.30.0.10),
    # and a shared host may already hold that pool -- see the M3 live stack.
    r = docker("network", "create", "--subnet", "172.31.0.0/24", net)
    if r.returncode != 0:
        print(f"   [SKIP] cannot create lab network (subnet in use?): {r.stderr.strip()[:120]}")
        return
    fwfile = os.path.join(tempfile.gettempdir(), f"m4-micropython-{tag}.bin")
    try:
        docker("volume", "create", vol)
        docker("run", "-d", "--network", net, "--ip", "172.31.0.10", "--name", mq,
               "virtual-nspanel/mosquitto")
        docker("run", "-d", "--network", net, "--name", nxt, "-P",
               "--entrypoint", "python3", "virtual-nspanel/nextion-emulator",
               "-u", "run_emulator.py", "--host", "0.0.0.0",
               "--hmi-path", "/app/displays/hmi/nspanel_landscape.hmi")
        docker("run", "-d", "-i", "--network", net, "--name", esp,
               "-v", f"{vol}:/firmware",
               "-e", "ESP32_FIRMWARE=nspanel", "-e", f"NEXTION_TCP={nxt}:5000",
               "virtual-nspanel/esp32-emulator")
        # The donor image: extract the baked MicroPython flash to upload back.
        tmpc = f"m4donor-{tag}"
        docker("create", "--name", tmpc, "virtual-nspanel/esp32-emulator")
        docker("cp", f"{tmpc}:/opt/flash-micropython.bin", fwfile)
        docker("rm", "-f", tmpc)
        docker("run", "-d", "--network", net, "--name", dash, "-P",
               "-v", f"{vol}:/data/firmware",
               "-v", "/var/run/docker.sock:/var/run/docker.sock",
               "-e", f"NEXTION_HTTP=http://{nxt}:8080", "-e", f"MQTT_HOST={mq}",
               "-e", f"ESP32_CONTAINER={esp}", "-e", f"NEXTION_CONTAINER={nxt}",
               "-e", "FIRMWARE_DIR=/data/firmware",
               "virtual-nspanel/web-dashboard")

        out = docker("port", dash, "8090/tcp").stdout.strip()
        base = f"http://127.0.0.1:{out.rsplit(':', 1)[1]}" if ":" in out else None
        check("dashboard published", base is not None)
        if not base:
            return

        ok, end = False, time.time() + 180
        while time.time() < end and not ok:
            try:
                _, _, body = req("GET", base + "/api/status")
                st = json.loads(body)
                ok = st["running"] and st["display"]["page"]
            except Exception:
                pass
            if not ok:
                time.sleep(3)
        check("status: esp32 running, display page up", ok,
              f"tail: {st if 'st' in locals() else 'no status'}")

        fw = open(fwfile, "rb").read()
        sha = hashlib.sha256(fw).hexdigest()
        bad, ct = multipart(b"junk")
        status, _, _ = req("POST", base + "/api/firmware", bad, ct)
        check("live: invalid upload rejected", status == 400)
        good, ct = multipart(fw, filename="flash-micropython.bin")
        status, _, body = req("POST", base + "/api/firmware", good, ct)
        check("live: MicroPython flash uploaded + catalogued",
              status == 201 and json.loads(body)["sha256"] == sha)
        status, _, _ = req("POST", base + "/api/firmware/select",
                           json.dumps({"kind": "upload", "sha256": sha}).encode(),
                           "application/json")
        check("live: firmware selected", status == 200)
        # A QEMU container restart takes ~12s; allow well past that.
        status, _, body = req("POST", base + "/api/power",
                              json.dumps({"action": "reboot"}).encode(), "application/json",
                              timeout=120)
        check("live: reboot via dashboard",
              status == 200 and "esp32-emulator" in json.loads(body).get("applied", []), str(body[:200]))

        ok, end = False, time.time() + 180
        while time.time() < end and not ok:
            ok = "MicroPython v1.29.0" in (docker("logs", esp).stdout or "")
            if not ok:
                time.sleep(5)
        check("live: selected MicroPython actually boots in QEMU", ok,
              (docker("logs", esp).stdout or "")[-400:])
        status, _, body = req("GET", base + "/api/serial?service=esp32-emulator")
        check("live: serial console endpoint shows the boot",
              status == 200 and b"MicroPython v1.29.0" in body)
    finally:
        for name in (dash, esp, nxt, mq):
            docker("rm", "-f", name)
        docker("network", "rm", net)
        docker("volume", "rm", vol)
        if os.path.exists(fwfile):
            os.remove(fwfile)


def main():
    print("=== Milestone 4: web management dashboard (Stage 6) ===")
    try:
        mod = load_dashboard()
        test_units(mod)
        test_structure()
        test_http(mod)
        if os.environ.get("M4_LIVE") == "1":
            test_live()
        else:
            print("live: skipped (set M4_LIVE=1; build the four images first)")
    except Exception:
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
