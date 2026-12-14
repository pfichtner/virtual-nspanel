"""Milestone 1 self-check: ESP32 emulator (Phases 1-4).

Structural checks (host-runnable, no Docker, no network):
  - services/esp32-emulator/Dockerfile pins + verifies the Espressif QEMU
    release, the ESPHome version and the NSPanel-Easy tarball; builds both
    flash images; run.sh selects firmware/NIC/eFuse/Nextion-TCP routing.
  - merge_flash.make_flash lays a combined firmware image out correctly
    (bootloader@0x1000, partition table@0x8000, factory app@0x10000, 0xFF pad).
  - efuse.make_efuse yields the 124 B ECO3 image with the burnt custom MAC.
  - patch_qemu_variant transforms a synthetic NSPanel-Easy tree correctly
    (wifi -> OPENETH Ethernet, ADC NTC -> template sensor, hardware
    buttons gpio -> MQTT-driven template binary_sensors).
  - docker-compose.yml wires mosquitto (fixed lab IP) + esp32 env routing.

Live checks (opt-in, SKIP -- never fake -- when unavailable):
  M1_LIVE=1 python3 tests/test_milestone1.py
    Boots the default MicroPython firmware; asserts banner + restart boot.
  M1_LIVE_NSPANEL=1 python3 tests/test_milestone1.py
    Boots the NSPanel-Easy QEMU variant on a temp lab network with a real
    mosquitto broker + nextion-emulator; asserts setup() finished, Ethernet
    + MQTT connected, status republished to a subscriber, and the Nextion
    display detected over the bridged UART1.

Usage:  python3 tests/test_milestone1.py       (exits non-zero on failure)
"""

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SVC = os.path.join(ROOT, "services", "esp32-emulator")
sys.path.insert(0, ROOT)

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    tag = "PASS" if cond else "FAIL"
    extra = ("   -> " + detail) if detail else ""
    print(f"   [{tag}] {name}{extra}")
    return cond


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- 1. structural checks ---
def test_structure():
    print("structure:")
    dockerfile = os.path.join(SVC, "Dockerfile")
    check("Dockerfile exists", os.path.isfile(dockerfile))
    text = open(dockerfile).read() if os.path.isfile(dockerfile) else ""
    check("QEMU release pinned (esp-develop 9.2.2)", "esp-develop-9.2.2-20261109" in text)
    check("QEMU tarball SHA-256 verified", "sha256sum -c" in text and "QEMU_SHA256=" in text)
    check("ESP32 ROM shipped/asserted", "esp32-v3-rom.bin" in text)
    check("MicroPython merge step", "merge_flash.py /opt/flash-micropython.bin" in text)
    check("eFuse image generated", "efuse.py /opt/qemu_efuse.bin" in text)
    check("ESPHome version pinned", "ARG ESPHOME_VERSION=2026.11.2" in text)
    check("NSPanel-Easy tarball pinned by SHA-256",
          "NSPANEL_TARBALL_SHA256=bf567536b6c627884159c503d1b242bdb0e59d6e6f9421d7bab5ab836e93d8bf" in text)
    check("firmware fetch + patch steps",
          "fetch_nspanel.py" in text and "patch_qemu_variant.py" in text)
    check("firmware compiled in-image", "esphome -s mqtt_broker" in text and "compile nspanel_esphome_qemu.yaml" in text)
    check("NSPanel flash image produced", "flash-nspanel.bin" in text)
    check("run.sh executable in image", "COPY --chmod=755 run.sh" in text)

    runsh = open(os.path.join(SVC, "run.sh")).read()
    check("classic ESP32 machine", "-machine esp32" in runsh)
    check("flash as MTD drive", "if=mtd,format=raw" in runsh)
    check("serial on stdio", "-serial stdio" in runsh)
    check("firmware selection env", "ESP32_FIRMWARE" in runsh and "flash-nspanel.bin" in runsh)
    check("eFuse drive wired for nspanel", "nvram.esp32.efuse" in runsh)
    check("open_eth NIC for nspanel", "-nic user,model=open_eth" in runsh)
    check("Nextion UART1 TCP route w/ reconnect",
          "NEXTION_TCP" in runsh and "chardev socket,id=nextion" in runsh and "reconnect=5" in runsh)
    check("4 MB guest RAM (PSRAM)", "-m 4M" in runsh)

    mf = load_module("merge_flash", os.path.join(SVC, "merge_flash.py"))
    check("firmware pinned by SHA-256", len(mf.FW_SHA256) == 64
          and all(c in "0123456789abcdef" for c in mf.FW_SHA256))
    check("4 MB flash", mf.FLASH_SIZE == 4 * 1024 * 1024)

    # synthetic combined image: partition magic at 0x7000, app marker at 0xf000
    combined = bytearray(b"\x5a" * 0x10000)
    combined[0x7000:0x7002] = b"\xaa\x50"          # partition-table magic
    combined[0xf000:0xf004] = b"APP!"              # factory app entry
    flash = mf.make_flash(bytes(combined))
    check("flash size", len(flash) == mf.FLASH_SIZE)
    check("0xFF pad before bootloader", flash[0] == 0xFF and flash[0xFFF] == 0xFF)
    check("bootloader at 0x1000", flash[0x1000] == 0x5A)
    check("partition table at flash 0x8000", flash[0x8000:0x8002] == b"\xaa\x50")
    check("factory app at flash 0x10000", flash[0x10000:0x10004] == b"APP!")
    check("0xFF after image", flash[0x1000 + len(combined)] == 0xFF)
    try:
        mf.make_flash(b"\x00" * mf.FLASH_SIZE)
        check("oversize image rejected", False)
    except ValueError:
        check("oversize image rejected", True)

    ef = load_module("efuse", os.path.join(SVC, "efuse.py"))
    efuse = ef.make_efuse()
    check("eFuse image is 124 B", len(efuse) == 124)
    check("eFuse custom MAC burnt (24:6f:28:00:00:01)",
          efuse[ef.MAC_OFFSET:ef.MAC_OFFSET + 6] == bytes.fromhex("246f28000001"))
    check("eFuse MAC CRC present", efuse[0x5C] == 0x26)

    compose = open(os.path.join(ROOT, "docker-compose.yml")).read()
    check("compose esp32-emulator service",
          "esp32-emulator:" in compose and "context: ./services/esp32-emulator" in compose)
    check("compose esp32 env routing",
          'ESP32_FIRMWARE: "nspanel"' in compose and 'NEXTION_TCP: "nextion-emulator:5000"' in compose)
    check("compose mosquitto service + fixed lab IP",
          "mosquitto:" in compose and "ipv4_address: 172.30.0.10" in compose)
    check("compose lab subnet", "subnet: 172.30.0.0/24" in compose)
    mqconf = os.path.join(ROOT, "services", "mosquitto", "mosquitto.conf")
    check("mosquitto.conf binds all interfaces",
          os.path.isfile(mqconf) and "listener 1883 0.0.0.0" in open(mqconf).read())

    test_patcher()


def test_patcher():
    """Run patch_qemu_variant.py on a synthetic tree carrying the anchors."""
    print("patcher unit test:")
    patcher = os.path.join(SVC, "firmware", "qemu", "patch_qemu_variant.py")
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
            "      then: []\n"
            "  - name: Right Button  # RIGHT BUTTON BELOW DISPLAY\n"
            "    platform: gpio\n"
            "    id: right_button\n"
            "    pin: ${GPIO_BUTTON_RIGHT_PIN}\n"
            "    on_multi_click:\n"
            "      - timing: []\n"
            "    on_release:\n"
            "      then: []\n"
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
        r = subprocess.run([sys.executable, patcher, tmp],
                           capture_output=True, text=True)
        check("patcher runs on synthetic tree", r.returncode == 0, r.stderr.strip())
        if r.returncode != 0:
            return
        hw = open(os.path.join(tmp, "esphome", "nspanel_esphome_hw_wifi.yaml")).read()
        check("wifi -> OPENETH ethernet", "type: OPENETH" in hw and "id: eth_component" in hw)
        check("no wifi_component left", "wifi_component" not in hw and "wifi.enabled" not in hw)
        check("on_connect trigger kept", "on_connect:" in hw)
        mem = open(os.path.join(tmp, "esphome", "nspanel_esphome_hw_memory.yaml")).read()
        check("partial wifi block dropped", "wifi:" not in mem)
        temp = open(os.path.join(tmp, "esphome", "nspanel_esphome_hw_temperature.yaml")).read()
        check("adc -> template sensor", "platform: template" in temp and "platform: adc" not in temp)
        btn = open(os.path.join(tmp, "esphome", "nspanel_esphome_hw_buttons.yaml")).read()
        check("hw buttons gpio -> template (MQTT globals)",
              btn.count("platform: template") == 2 and "platform: gpio" not in btn
              and "id: hw_button_left_pressed" in btn and "id: hw_button_right_pressed" in btn
              and "return id(hw_button_left_pressed);" in btn
              and "return id(hw_button_right_pressed);" in btn)
        check("hw button click logic preserved",
              btn.count("on_multi_click:") == 2 and btn.count("on_release:") == 2
              and "id: left_button" in btn and "id: right_button" in btn)


# --- 2. live checks (opt-in) ---
def docker(*args, **kw):
    return subprocess.run(["docker"] + list(args), capture_output=True, text=True, **kw)


def strip_ansi(s):
    return re.sub(r"\x1b\[[0-9;]*m", "", s or "")


def test_live():
    print("live boot, MicroPython default (M1_LIVE=1):")
    if not shutil.which("docker"):
        print("   [SKIP] docker not found")
        return
    if docker("image", "inspect", "virtual-nspanel/esp32-emulator").returncode != 0:
        print("   [SKIP] image virtual-nspanel/esp32-emulator not built; "
              "run: docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator")
        return
    name = f"m1test-{os.getpid()}"
    docker("rm", "-f", name)
    try:
        r = docker("run", "-d", "-i", "--name", name, "virtual-nspanel/esp32-emulator")
        check("container starts", r.returncode == 0, r.stderr.strip())
        banner = wait_banner(name)
        check("firmware boots (banner on serial)", banner is not None,
              banner.splitlines()[-3] if banner else "no banner in 60s of logs")
        if banner:
            check("boot via SPI_FAST_FLASH_BOOT", "SPI_FAST_FLASH_BOOT" in banner
                  and "MicroPython v1.29.0" in banner)
        docker("logs", name)  # drain before restart so boot #2 is unambiguous
        before = docker("logs", name).stdout
        docker("restart", name)
        banner2 = wait_banner(name, since=len(before))
        check("survives restart (second boot)", banner2 is not None)
    finally:
        docker("rm", "-f", name)


def wait_banner(name, since=0, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        out = docker("logs", name).stdout or ""
        if "MicroPython v1.29.0" in out[since:]:
            return out[since:]
        time.sleep(1)
    return None


def test_live_nspanel():
    print("live NSPanel topology (M1_LIVE_NSPANEL=1):")
    if not shutil.which("docker"):
        print("   [SKIP] docker not found")
        return
    for img in ("virtual-nspanel/esp32-emulator", "eclipse-mosquitto:2.0.20",
                "virtual-nspanel/nextion-emulator"):
        if docker("image", "inspect", img).returncode != 0:
            print(f"   [SKIP] image {img} not present")
            return
    tag = str(os.getpid())
    net, mq, sub, nxt, esp = (f"m1lab-{tag}", f"m1mq-{tag}", f"m1sub-{tag}",
                              f"m1next-{tag}", f"m1esp-{tag}")
    r = docker("network", "create", "--subnet", "172.30.0.0/24", net)
    if r.returncode != 0:
        print(f"   [SKIP] cannot create lab network (subnet in use?): {r.stderr.strip()[:120]}")
        return
    # Config-file mount paths are host-relative; for the container-side test
    # the same settings are written inline (services/mosquitto/mosquitto.conf
    # is what Compose mounts).
    mq_conf = ('printf "listener 1883 0.0.0.0\\nallow_anonymous true\\n'
               'persistence false\\nlog_dest stdout\\n" > /tmp/mq.conf && mosquitto -c /tmp/mq.conf')
    try:
        docker("run", "-d", "--network", net, "--ip", "172.30.0.10", "--name", mq,
               "--entrypoint", "sh", "eclipse-mosquitto:2.0.20", "-c", mq_conf)
        docker("run", "-d", "--network", net, "--name", sub,
               "eclipse-mosquitto:2.0.20", "mosquitto_sub", "-h", "172.30.0.10", "-t", "#", "-v")
        docker("run", "-d", "--network", net, "--name", nxt,
               "--entrypoint", "python3", "virtual-nspanel/nextion-emulator",
               "run_emulator.py", "--host", "0.0.0.0")
        r = docker("run", "-d", "-i", "--network", net, "--name", esp,
                   "-e", "ESP32_FIRMWARE=nspanel", "-e", f"NEXTION_TCP={nxt}:5000",
                   "virtual-nspanel/esp32-emulator")
        check("nspanel container starts", r.returncode == 0, r.stderr.strip())
        markers = {
            "firmware setup() finished": "setup() finished successfully!",
            "ethernet connected (DHCP)": "IP Address: 10.0.2.15",
            "display detected over UART1": "Display detected at 921600 bps",
            "mqtt connected": "[mqtt:463]: Connected",
            "psram available": "Available: YES",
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
                  "" if label in found else f"not seen in 240s; tail: {strip_ansi(docker('logs', esp).stdout)[-300:]}")
        sub_ok = False
        end = time.time() + 30
        while time.time() < end and not sub_ok:
            sub_ok = "nspanel-emu/status online" in (docker("logs", sub).stdout or "")
            time.sleep(2)
        check("mqtt republished to subscriber (status online)", sub_ok)
    finally:
        for name in (esp, nxt, mq, sub):
            docker("rm", "-f", name)
        docker("network", "rm", net)


def main():
    print("=== Milestone 1: ESP32 emulator (Phases 1-4) ===")
    try:
        test_structure()
        if os.environ.get("M1_LIVE") == "1":
            test_live()
        else:
            print("live boot: skipped (set M1_LIVE=1 and build the image first)")
        if os.environ.get("M1_LIVE_NSPANEL") == "1":
            test_live_nspanel()
        else:
            print("live NSPanel: skipped (set M1_LIVE_NSPANEL=1)")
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
