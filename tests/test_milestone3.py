"""Milestone 3 self-check: Home Assistant <-> virtual NSPanel (PRD Stage 5).

Structural checks (host-runnable, no Docker, no network):
  - esp32 run.sh forwards the ESPHome API (6053) out of QEMU slirp (HA dials
    the panel; slirp guests are unreachable inbound without hostfwd),
  - compose wires a homeassistant service + publishes 6053 on esp32-emulator,
  - HA skeleton config (mosquitto MQTT, automations include) and the pinned
    unmodified upstream blueprint are present,
  - ha_setup.py drives HA's onboarding/login, esphome config flow, device
    registry and automation reload APIs.

Live checks (opt-in, SKIP -- never fake -- when unavailable):
  M3_LIVE=1 python3 tests/test_milestone3.py
    Topology: mosquitto + subscriber + nextion-emulator (real HMI) +
    esp32-emulator (NSPanel firmware, API hostfwd) + Home Assistant (fresh
    config from services/homeassistant/config). Runs ha_setup.py against it,
    then asserts: ESPHome config entry created, blueprint automation on,
    firmware logs API connected + Blueprint settings complete, MQTT
    current_page=home, the panel's Current Page sensor reads home in HA,
    and a relay switch toggled through HA answers.

Builds first:
  docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator
  docker build -t virtual-nspanel/nextion-emulator .
  docker build -t virtual-nspanel/mosquitto services/mosquitto
  docker build -t virtual-nspanel/homeassistant services/homeassistant

Usage:  python3 tests/test_milestone3.py       (exits non-zero on failure)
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
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HA_DIR = os.path.join(ROOT, "services", "homeassistant")
BLUEPRINT = os.path.join(HA_DIR, "config", "blueprints", "automation",
                         "edwardtfn", "nspanel_easy_blueprint.yaml")
BLUEPRINT_SHA256 = "0c5213e861319b8978e9f1ddd1fa37774509a6fcdf7fe1705f29fc17f4d8975b"

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    tag = "PASS" if cond else "FAIL"
    extra = ("   -> " + detail) if detail else ""
    print(f"   [{tag}] {name}{extra}")
    return cond


def test_structure():
    print("structure:")
    runsh = open(os.path.join(ROOT, "services", "esp32-emulator", "run.sh")).read()
    check("esp32 forwards ESPHome API 6053 out of slirp (hostfwd)",
          "hostfwd=tcp::6053-10.0.2.15:6053" in runsh)

    compose = open(os.path.join(ROOT, "docker-compose.yml")).read()
    check("compose homeassistant service (upstream parent, 8123, config bind mount)",
          "image: homeassistant/home-assistant:2026.12.1" in compose
          and "build: ./services/homeassistant" not in compose
          and '"8123:8123"' in compose
          and "./services/homeassistant/config:/config" in compose)
    check("compose publishes panel API 6053 on esp32-emulator",
          '"6053:6053"' in compose)
    check("compose header documents ha_setup.py step",
          "ha_setup.py" in compose)

    conf = open(os.path.join(HA_DIR, "config", "configuration.yaml")).read()
    check("HA config: no YAML mqtt block (2026.x: broker is config-flow only)",
          "\nmqtt:" not in conf and "broker: mosquitto" not in conf)
    check("HA config: automations include", "automation: !include automations.yaml" in conf)
    placeholder = open(os.path.join(HA_DIR, "config", "automations.yaml")).read()
    code_lines = [l for l in placeholder.splitlines() if not l.lstrip().startswith("#")]
    check("placeholder automation loads clean (no UI-only enabled: key)",
          not any(l.strip().startswith("enabled:") for l in code_lines))
    check("HA config: no default_config bloat", "\ndefault_config:" not in conf)

    digest = hashlib.sha256(open(BLUEPRINT, "rb").read()).hexdigest()
    check("blueprint pinned unmodified (sha256)", digest == BLUEPRINT_SHA256, digest)
    bp = open(BLUEPRINT, encoding="utf-8", errors="ignore").read(4000)
    check("blueprint is NSPanel Easy Configuration v2026.12.0",
          "NSPanel Easy Configuration (v2026.12.0)" in bp)

    setup = open(os.path.join(HA_DIR, "ha_setup.py")).read()
    for needle, label in [
        ("/api/onboarding/users", "onboarding endpoint"),
        ("/auth/login_flow", "password login flow"),
        ("/api/config/config_entries/flow", "esphome config flow"),
        ("/api/template", "device id via template API (REST registry list is WS-only)"),
        ("/api/services/automation/reload", "automation reload"),
        ("nspanel_easy_blueprint.yaml", "blueprint binding"),
        ('"handler": "mqtt"', "mqtt broker config flow"),
    ]:
        check(f"ha_setup uses {label}", needle in setup)

    adapter = open(os.path.join(ROOT, "nspanel", "nextion_tools_adapter.py")).read()
    check("adapter shims call report_display when scripts are shimmed (boot->home gate)",
          "call report_display" in adapter and "display_report" in adapter
          and "report_display_frames" in adapter and "_shimmed" in adapter)
    check("adapter shim gated on shimmed scripts (partial or off)",
          "self._shimmed = True" in adapter)
    # Byte-exact wire format: ESPHome's 0x91 parser requires <key> 00
    # <int32 LE> FFx3 (prints <intvar> is binary, not ASCII).
    sys.path.insert(0, ROOT)
    from nspanel.nextion_tools_adapter import report_display_frames
    want = b"".join(
        b"\x91" + k.encode() + b"\x00" + v.to_bytes(4, "little") + b"\xff\xff\xff"
        for k, v in (("display_mode", 1), ("hard_coded_mode", 1),
                     ("magic_flag", 1), ("status_page_pinned", 0)))
    want += b"\x92tft_version\x002026.12.0\x00\xff\xff\xff"
    want += b"\x93display_report\x00\x01\xff\xff\xff"
    check("report_display frames byte-exact (0x91 int32 LE, 0x92 text, 0x93 close)",
          report_display_frames() == want)

    ha_dockerfile = open(os.path.join(HA_DIR, "Dockerfile")).read()
    check("HA standalone Dockerfile bakes config skeleton (compose uses parent+mount)",
          "COPY config/ /config/" in ha_dockerfile)
    check("README.milestone3.md exists",
          os.path.isfile(os.path.join(ROOT, "README.milestone3.md")))


# --- live checks (opt-in) ---
def docker(*args, **kw):
    return subprocess.run(["docker"] + list(args), capture_output=True, text=True, **kw)


def strip_ansi(s):
    return re.sub(r"\x1b\[[0-9;]*m", "", s or "")


def http_port(container, private):
    out = docker("port", container, private).stdout.strip()
    return int(out.rsplit(":", 1)[1]) if ":" in out else None


def load_ha_setup():
    spec = importlib.util.spec_from_file_location(
        "ha_setup", os.path.join(HA_DIR, "ha_setup.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def ha_token(ha_url):
    """Log in with the lab credentials ha_setup.py onboarded (reuse its flow)."""
    mod = load_ha_setup()
    token = mod.login_token(ha_url, "lab", "virtual-nspanel")
    if not token:
        raise RuntimeError("login to test HA failed")
    return mod, token


def ha_state(mod, ha_url, token, entity_id):
    status, body = mod.req("GET", f"{ha_url}/api/states/{entity_id}", token=token)
    return body if status == 200 else None


def test_live():
    print("live HA <-> panel <-> blueprint (M3_LIVE=1):")
    if not shutil.which("docker"):
        print("   [SKIP] docker not found")
        return
    for img in ("virtual-nspanel/esp32-emulator", "virtual-nspanel/nextion-emulator",
                "virtual-nspanel/mosquitto", "virtual-nspanel/homeassistant"):
        if docker("image", "inspect", img).returncode != 0:
            print(f"   [SKIP] image {img} not present (build it first, see docstring)")
            return
    tag = str(os.getpid())
    net, mq, sub, nxt, esp, ha = (f"m3lab-{tag}", f"m3mq-{tag}", f"m3sub-{tag}",
                                  f"m3next-{tag}", f"m3esp-{tag}", f"m3ha-{tag}")
    r = docker("network", "create", "--subnet", "172.30.0.0/24", net)
    if r.returncode != 0:
        print(f"   [SKIP] cannot create lab network (subnet in use?): {r.stderr.strip()[:120]}")
        return
    try:
        docker("run", "-d", "--network", net, "--ip", "172.30.0.10", "--name", mq,
               "virtual-nspanel/mosquitto")
        docker("run", "-d", "--network", net, "--name", sub,
               "eclipse-mosquitto:2.0.20", "mosquitto_sub", "-h", "172.30.0.10", "-t", "#", "-v")
        docker("run", "-d", "--network", net, "--name", nxt, "-P",
               "--entrypoint", "python3", "virtual-nspanel/nextion-emulator",
               "-u", "run_emulator.py", "--host", "0.0.0.0",
               "--hmi-path", "/app/displays/hmi/nspanel_landscape.hmi")
        # Fresh HA config from the repo skeleton (image bakes the same, cp
        # makes the live test track the repo files exactly).
        docker("create", "--network", net, "--name", ha, "-P",
               "virtual-nspanel/homeassistant")
        for name in ("configuration.yaml", "automations.yaml", "blueprints"):
            docker("cp", os.path.join(HA_DIR, "config", name), f"{ha}:/config/")
        docker("start", ha)
        docker("run", "-d", "-i", "--network", net, "--name", esp,
               "-e", "ESP32_FIRMWARE=nspanel", "-e", f"NEXTION_TCP={nxt}:5000",
               "virtual-nspanel/esp32-emulator")

        esp_logs = lambda: strip_ansi(docker("logs", esp).stdout)
        ha_port = http_port(ha, "8123/tcp")
        check("HA published", ha_port is not None)
        if not ha_port:
            return
        ha_url = f"http://127.0.0.1:{ha_port}"

        # ha_setup.py against the fresh HA (onboard + esphome flow + blueprint).
        r = subprocess.run(
            [sys.executable, os.path.join(HA_DIR, "ha_setup.py"),
             "--ha", ha_url, "--host", esp, "--mqtt-host", mq,
             "--container", ha, "--wait", "600"],
            capture_output=True, text=True, timeout=1200)
        for line in (r.stdout + r.stderr).strip().splitlines()[-15:]:
            print("   ha_setup:", line)
        check("ha_setup.py exit 0", r.returncode == 0)
        check("ha_setup created esphome config entry",
              "esphome config entry created" in r.stdout
              or "already configured" in r.stdout)
        check("ha_setup blueprint automation on", "automation is on" in r.stdout)
        if r.returncode != 0:
            check("HA log tail", False,
                  strip_ansi(docker("logs", ha).stdout)[-800:])
            return

        # Firmware side: API connected with state subscription, blueprint answered.
        for label, needle, budget in [
            ("firmware: Home Assistant connected", "Home Assistant is connected", 300),
            ("firmware: Blueprint settings complete", "Blueprint settings complete", 600),
        ]:
            ok, end = False, time.time() + budget
            while time.time() < end and not ok:
                ok = needle in esp_logs()
                if not ok:
                    time.sleep(5)
            check(label, ok, "" if ok else f"not seen in {budget}s; tail: {esp_logs()[-400:]}")

        # MQTT side: panel left the boot page.
        home_ok, end = False, time.time() + 300
        while time.time() < end and not home_ok:
            home_ok = "nspanel-emu/sensor/current_page/state home" in \
                (docker("logs", sub).stdout or "")
            if not home_ok:
                time.sleep(5)
        check("MQTT current_page=home republished", home_ok)

        # HA side: panel entities, Current Page sensor, relay control via HA.
        mod, token = ha_token(ha_url)
        cp_id = relay_id = None
        end = time.time() + 120
        while time.time() < end and (cp_id is None or relay_id is None):
            status, states = mod.req("GET", ha_url + "/api/states", token=token)
            if status == 200:
                for s in states:
                    if s["entity_id"].endswith("_current_page"):
                        cp_id = s["entity_id"]
                    if "relay" in s["entity_id"] and s["entity_id"].startswith("switch."):
                        relay_id = s["entity_id"]
            if cp_id is None or relay_id is None:
                time.sleep(3)
        check("HA has panel Current Page text sensor", cp_id is not None, str(cp_id))
        check("HA has panel relay switch entity", relay_id is not None, str(relay_id))
        if cp_id:
            ok, end = False, time.time() + 180
            while time.time() < end and not ok:
                st = ha_state(mod, ha_url, token, cp_id)
                ok = bool(st) and st["state"] == "home"
                if not ok:
                    time.sleep(3)
            check("HA Current Page sensor reads home", ok)
        if relay_id:
            on = mod.req("POST", ha_url + "/api/services/switch/turn_on",
                         token=token, data={"entity_id": relay_id})[0] == 200
            time.sleep(3)
            st = ha_state(mod, ha_url, token, relay_id)
            check("HA switch.turn_on relay -> on", on and bool(st) and st["state"] == "on",
                  f"call ok={on} state={st and st['state']}")
            mod.req("POST", ha_url + "/api/services/switch/turn_off",
                    token=token, data={"entity_id": relay_id})
    finally:
        for name in (esp, ha, nxt, mq, sub):
            docker("rm", "-f", name)
        docker("network", "rm", net)


def main():
    print("=== Milestone 3: Home Assistant integration (Stage 5) ===")
    try:
        test_structure()
        if os.environ.get("M3_LIVE") == "1":
            test_live()
        else:
            print("live: skipped (set M3_LIVE=1; build the four images first)")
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
