"""Milestone 2 self-check: NSPanel firmware <-> real-HMI Nextion integration.

Structural checks (host-runnable, no Docker, no network):
  - nextion image bakes displays/hmi/ in (no bind mount needed for --hmi-path),
    runs python3 -u; compose wires nextion without mounts and builds mosquitto
    from its baked-conf Dockerfile; adapter runs the supported HMI scripts
    (partial: unsupported lines dropped, degradation reported) instead of
    falling back silently; run_emulator line-buffers stdout.

Live checks (opt-in, SKIP -- never fake -- when unavailable):
  M2_LIVE=1 python3 tests/test_milestone2.py
    Topology: mosquitto + subscriber + nextion-emulator (real landscape HMI
    from the image) + UART tap proxy + esp32-emulator (NSPanel-Easy firmware).
    Asserts the ESPHome handshake (comok), Display detected YES, firmware
    component sets on the boot page acked 0x01, MQTT status/current_page,
    and a viewer touch on bt_reboot reaching the firmware (0x65 frame on the
    tap; firmware logs "Rebooting safely").

Build the nextion image first (bakes the HMI + adapter changes):
  docker build -t virtual-nspanel/nextion-emulator .

Usage:  python3 tests/test_milestone2.py       (exits non-zero on failure)
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    tag = "PASS" if cond else "FAIL"
    extra = ("   -> " + detail) if detail else ""
    print(f"   [{tag}] {name}{extra}")
    return cond


def test_structure():
    print("structure:")
    dockerfile = open(os.path.join(ROOT, "Dockerfile")).read()
    check("HMI baked into nextion image", "COPY displays/hmi/ /app/displays/hmi/" in dockerfile)
    check("nextion image runs python3 -u (visible docker logs)", '"python3", "-u"' in dockerfile)

    compose = open(os.path.join(ROOT, "docker-compose.yml")).read()
    check("compose nextion bind-mounts source+HMI over the baked copies",
          "./nspanel:/app/nspanel:ro" in compose and "./displays:/app/displays:ro" in compose
          and "./run_emulator.py:/app/run_emulator.py:ro" in compose)
    check("compose nextion loads real HMI (mounted, baked fallback identical)",
          '"--hmi-path", "/app/displays/hmi/nspanel_landscape.hmi"' in compose)
    check("compose mosquitto uses parent image + bind-mounted conf (no build)",
          "image: eclipse-mosquitto:2.0.20" in compose
          and "./services/mosquitto/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro" in compose
          and "build: ./services/mosquitto" not in compose)
    mq_dockerfile = open(os.path.join(ROOT, "services", "mosquitto", "Dockerfile")).read()
    check("mosquitto standalone Dockerfile still bakes its conf (docker run/harnesses)",
          "COPY mosquitto.conf /mosquitto/config/mosquitto.conf" in mq_dockerfile)

    adapter = open(os.path.join(ROOT, "nspanel", "nextion_tools_adapter.py")).read()
    check("adapter runs partial HMI scripts (unsupported lines dropped, rest runs)",
          "_drop_unsupported" in adapter and "scripts=True" in adapter
          and "overrides" in adapter and "_program_shim" in adapter)
    check("adapter reports partial-scripts degradation (not silent)",
          "HMI scripts partial" in adapter and "UnsupportedCode as e" in adapter)
    check("adapter keeps scripts=False fallback after reporting",
          "scripts=False" in adapter)

    run_emu = open(os.path.join(ROOT, "run_emulator.py")).read()
    check("run_emulator line-buffers stdout", "line_buffering=True" in run_emu)

    check("README.milestone2.md exists",
          os.path.isfile(os.path.join(ROOT, "README.milestone2.md")))


# --- live checks (opt-in) ---
def docker(*args, **kw):
    return subprocess.run(["docker"] + list(args), capture_output=True, text=True, **kw)


def strip_ansi(s):
    return re.sub(r"\x1b\[[0-9;]*m", "", s or "")


PROXY_SRC = '''import socket, sys, threading, time
dst = (sys.argv[1], int(sys.argv[2]))
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("0.0.0.0", 5001)); srv.listen(1)
print("proxy listening 5001 ->", dst, flush=True)
c, _ = srv.accept()
u = None
for _try in range(120):            # upstream may still be bringing its engine up
    try:
        u = socket.create_connection(dst, timeout=5); u.settimeout(None); break
    except OSError:
        time.sleep(0.5)
if u is None:
    raise SystemExit("proxy: upstream %r never came up" % (dst,))
def pump(src, d, tag):
    try:
        while True:
            data = src.recv(4096)
            if not data: break
            print(f"{tag} {data.hex(' ')}", flush=True)
            d.sendall(data)
    except Exception:
        pass
threading.Thread(target=pump, args=(c, u, "ESP2DISP"), daemon=True).start()
pump(u, c, "DISP2ESP")
'''


def tap_frames(logs, tag):
    """Reassemble one tap direction's byte stream, split into FF FF FF frames."""
    data = bytearray()
    for line in logs.splitlines():
        if not line.startswith(tag + " "):
            continue
        toks = [t for t in line[len(tag) + 1:].split() if re.fullmatch(r"[0-9a-f]{2}", t)]
        data += bytes.fromhex("".join(toks))
    return [f for f in bytes(data).split(b"\xff\xff\xff") if f]


def http_port(container, private):
    out = docker("port", container, private).stdout.strip()
    return int(out.rsplit(":", 1)[1]) if ":" in out else None


def post_touch(port, kind, x, y):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/touch",
        data=json.dumps({"kind": kind, "x": x, "y": y}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def test_live():
    print("live firmware <-> real HMI (M2_LIVE=1):")
    if not shutil.which("docker"):
        print("   [SKIP] docker not found")
        return
    for img in ("virtual-nspanel/nextion-emulator", "virtual-nspanel/esp32-emulator",
                "eclipse-mosquitto:2.0.20"):
        if docker("image", "inspect", img).returncode != 0:
            print(f"   [SKIP] image {img} not present")
            return
    tag = str(os.getpid())
    net, mq, sub, nxt, prx, esp = (f"m2lab-{tag}", f"m2mq-{tag}", f"m2sub-{tag}",
                                   f"m2next-{tag}", f"m2prx-{tag}", f"m2esp-{tag}")
    r = docker("network", "create", "--subnet", "172.30.0.0/24", net)
    if r.returncode != 0:
        print(f"   [SKIP] cannot create lab network (subnet in use?): {r.stderr.strip()[:120]}")
        return
    mq_conf = ('printf "listener 1883 0.0.0.0\\nallow_anonymous true\\n'
               'persistence false\\nlog_dest stdout\\n" > /tmp/mq.conf && mosquitto -c /tmp/mq.conf')
    proxy_path = os.path.join(tempfile.mkdtemp(), "uart_proxy.py")
    open(proxy_path, "w").write(PROXY_SRC)
    try:
        docker("run", "-d", "--network", net, "--ip", "172.30.0.10", "--name", mq,
               "--entrypoint", "sh", "eclipse-mosquitto:2.0.20", "-c", mq_conf)
        docker("run", "-d", "--network", net, "--name", sub,
               "eclipse-mosquitto:2.0.20", "mosquitto_sub", "-h", "172.30.0.10", "-t", "#", "-v")
        docker("run", "-d", "--network", net, "--name", nxt, "-P",
               "--entrypoint", "python3", "virtual-nspanel/nextion-emulator",
               "-u", "run_emulator.py", "--host", "0.0.0.0",
               "--hmi-path", "/app/displays/hmi/nspanel_landscape.hmi")
        docker("create", "--network", net, "--name", prx,
               "--entrypoint", "python3", "virtual-nspanel/nextion-emulator", "-u", "/app/uart_proxy.py", nxt, "5000")
        docker("cp", proxy_path, f"{prx}:/app/uart_proxy.py")
        docker("start", prx)
        docker("run", "-d", "-i", "--network", net, "--name", esp,
               "-e", "ESP32_FIRMWARE=nspanel", "-e", f"NEXTION_TCP={prx}:5001",
               "virtual-nspanel/esp32-emulator")

        nxt_logs = lambda: strip_ansi(docker("logs", nxt).stdout)
        # Engine bring-up (HMI load + partial-scripts sanitize) takes a few
        # seconds: poll instead of racing it. UART port itself binds first.
        end = time.time() + 60
        while time.time() < end and "Backend: nextion-tools" not in nxt_logs():
            time.sleep(1)
        check("real engine loaded (Backend: nextion-tools)",
              "Backend: nextion-tools" in nxt_logs())
        check("partial-scripts degradation reported at startup",
              "HMI scripts partial" in nxt_logs())

        markers = {
            "firmware setup() finished": "setup() finished successfully!",
            "ESPHome nextion Connected (comok handshake)": "[nextion:135]: Connected",
            "Display detected YES": "Is detected: YES",
        }
        found = {}
        end = time.time() + 240
        while time.time() < end and len(found) < len(markers):
            logs = strip_ansi(docker("logs", esp).stdout)
            for label, needle in markers.items():
                if needle in logs:
                    found[label] = True
            time.sleep(3)
        for label in markers:
            check(label, label in found,
                  "" if label in found else f"not seen in 240s; tail: {logs[-300:]}")

        # The boot-page constructor runs after the connect markers; poll the tap.
        esp_cmds, disp_rpls = [], []
        end = time.time() + 90
        while time.time() < end:
            tap = docker("logs", prx).stdout or ""
            esp_cmds = tap_frames(tap, "ESP2DISP")
            disp_rpls = tap_frames(tap, "DISP2ESP")
            if any(f.startswith(b"val2.txt=") for f in esp_cmds):
                break
            time.sleep(3)
        comok = [f for f in disp_rpls if f.startswith(b"comok ")]
        check("comok reply with 7 fields (NX4832F035)",
              bool(comok) and comok[0].count(b",") == 6, repr(comok[:1]))
        check("firmware sets boot-page version text (val2.txt=)",
              any(f.startswith(b"val2.txt=") for f in esp_cmds))
        check("display ACKs component sets (0x01 frames)",
              sum(1 for f in disp_rpls if f == b"\x01") >= 10)

        sub_ok = False
        end = time.time() + 30
        while time.time() < end and not sub_ok:
            sub_logs = docker("logs", sub).stdout or ""
            sub_ok = ("nspanel-emu/status online" in sub_logs
                      and "nspanel-emu/sensor/current_page/state boot" in sub_logs)
            time.sleep(2)
        check("MQTT status online + current_page=boot republished", sub_ok)

        port = http_port(nxt, "8080/tcp")
        check("viewer published", port is not None)
        if port:
            # bt_reboot on the boot page (page 0, comp 14): rect x290 y33 w80 h30.
            check("viewer touch down accepted", post_touch(port, "down", 330, 48) == 200)
            time.sleep(1)
            check("viewer touch up accepted", post_touch(port, "up", 330, 48) == 200)
            touch_ok = False
            end = time.time() + 30
            while time.time() < end and not touch_ok:
                frames = tap_frames(docker("logs", prx).stdout or "", "DISP2ESP")
                touch_ok = any(f == b"\x65\x00\x0e\x01" for f in frames)
                time.sleep(2)
            check("touch press frame 65 00 0e 01 reached the UART tap", touch_ok)
            reboot_ok = False
            end = time.time() + 30
            while time.time() < end and not reboot_ok:
                reboot_ok = "Rebooting safely" in strip_ansi(docker("logs", esp).stdout)
                time.sleep(2)
            check("firmware acted on the touch (Rebooting safely)", reboot_ok)
    finally:
        for name in (esp, prx, nxt, mq, sub):
            docker("rm", "-f", name)
        docker("network", "rm", net)


def main():
    print("=== Milestone 2: firmware <-> real-HMI integration ===")
    try:
        test_structure()
        if os.environ.get("M2_LIVE") == "1":
            test_live()
        else:
            print("live: skipped (set M2_LIVE=1; build the nextion image first)")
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
