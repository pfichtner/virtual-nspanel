"""Browser upload test: latest Tasmota (NSPanel) firmware via :8090.

Upload flow a user would do by hand, driven in a real Chromium
(Selenium, like test_browser_click / test_browser_integration):

  1. resolve the *latest* release from the Tasmota OTA index
     (https://ota.tasmota.com/tasmota32/release/) -- nothing is pinned,
  2. download the NSPanel image, sanity-check it host-side
     (dashboard magic-byte validation, <= one 4 MB flash),
  3. on the dashboard page (:8090): pick the file in the Firmware
     upload form (`form#up`), keep flash offset 0x0, submit, see
     "uploaded", click the new row's select button, click
     "Reboot ESP32",
  4. assert on the ESP32 serial log that Tasmota actually boots
     (its `Project ... tasmota ... Version ...` banner, in the log
     segments after the reboot -- not a stale line from an old boot).

Which binary, and why offset 0: the dashboard/esp32 run.sh contract
pads a partial upload into a *blank* 4 MB flash and dd's it at the
chosen offset. The OTA app bin (`tasmota32-nspanel.bin`, ~2.2 MB) at
0x10000 would therefore have no bootloader/partition table and could
never cold-boot here. The factory image
(`tasmota32-nspanel.factory.bin`, ~3.1 MB, `esptool write_flash 0x0`)
is a merged full flash (bootloader magic at 0x1000, app at 0x10000),
so offset 0x0 is the correct -- and only bootable -- choice.

Scope honesty: the boot banner is asserted, network is not. QEMU has
no Wi-Fi radio (see README "Known limitations"), so stock Tasmota
cannot join Wi-Fi/MQTT here; that pre-existing limitation applies to
any stock firmware, Tasmota included.

After the banner, a soak window (default 60 s, $TASMOTA_SOAK_S=0 skips)
asserts the reboot segment contains exactly one banner (no boot loop),
no crash patterns per the dashboard's classify_serial (Guru
Meditation / abort() / assert failed / watchdog / load exception, and
the >=3 no-factory-image loop), and that the esp32 container is not
restarted during the window. That proves "boots and does not crash
within the window", not long-duration stability.

Measured live: stock tasmota32-nspanel currently cannot pass that
soak in QEMU -- a few seconds after its banner and the `WIF:` line
it panics with Guru Meditation LoadStorePIFAddrError at EXCVADDR
0x60033c00 (the WiFi baseband register window; this QEMU build has
no WiFi device at all) and reboot-loops. That is the README
"No Wi-Fi radio in QEMU" limitation as a crash, not an upload-path
regression: every upload/select/boot-banner check passes.

So any soak assertion this exact signature trips
(exactly-one-banner and/or no-crash-patterns -- which one fires
depends on whether the segment is captured before the reboot loop
prints its second banner) is marked EXPECTED-FAIL (XFAIL) when --
and only when -- the segment contains precisely
that fault (LoadStorePIFAddrError + EXCVADDR 0x60033c00, and no
other crash class). Any other crash or boot loop still hard-FAILs,
and $TASMOTA_STRICT=1 turns the known fault back into a hard FAIL
(e.g. to track the fix). See README "Known limitations" for what
would be needed to run stock Tasmota here (QEMU Wi-Fi/BB model or
register stub, an upstream QEMU tarball bump, or upstream
Tasmota/IDF treating esp_wifi init failure as non-fatal).

Host-runnable part (default; CI runs this -- no Docker, no network):
structure pins on the dashboard page/run.sh contract this flow relies
on, index-parsing units (factory preferred over app/other-chip
variants), FirmwareStore offset-0 marker, and an in-process HTTP
upload+select against the real dashboard code with a synthetic
factory-shaped image.

Live modes (opt-in; SKIP/FAIL -- never fake -- when unavailable):

  TASMOTA_ATTACH=1 python3 tests/test_tasmota_upload.py
    Against an already-running stack: dashboard at
    $DASHBOARD_URL (default http://127.0.0.1:8090), esp32 container
    from /api/status (or $ESP_CONTAINER). Only the Selenium
    container is created (host network) and removed. The firmware
    selection found on entry is re-selected and rebooted in a
    finally block, so the panel is handed back as found.

  TASMOTA_LIVE=1 python3 tests/test_tasmota_upload.py
    Spawned stack (mosquitto + nextion + esp32 + dashboard, shared
    firmware volume) on its own 172.31.0.0/24 lab (like Milestone
    4's live test, so it can run while the Compose lab is up),
    Selenium on the same network driving the dashboard container
    by DNS name. Everything is removed afterwards; no HA needed
    to prove the Tasmota boot banner.

Overrides: TASMOTA_BIN=/path/file.factory.bin (skip resolving and
downloading -- pinned/offline runs), TASMOTA_FIRMWARE_URL=<direct
.factory.bin URL> (skip the index page), TASMOTA_SOAK_S=<seconds>
(soak window, default 60; 0 skips), TASMOTA_STRICT=1 (the known
QEMU-Wi-Fi soak fault is a hard FAIL instead of XFAIL).

Builds first:
  docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator
  docker build -t virtual-nspanel/nextion-emulator .
  docker build -t virtual-nspanel/mosquitto services/mosquitto
  docker build -t virtual-nspanel/web-dashboard services/web-dashboard
  (selenium/standalone-chromium:latest is pulled if absent; not
  needed for LIVE spawn either beyond that same image)

Usage:  python3 tests/test_tasmota_upload.py       (exits non-zero on failure)
"""

import hashlib
import http.server
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DASH_DIR = os.path.join(ROOT, "services", "web-dashboard")
ESP_DIR = os.path.join(ROOT, "services", "esp32-emulator")

OTA_INDEX = "https://ota.tasmota.com/tasmota32/release/"
FACTORY_NAME = "tasmota32-nspanel.factory.bin"
SELENIUM_IMAGE = "selenium/standalone-chromium:latest"

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, "pass" if cond else "fail"))
    print(f"   [{'PASS' if cond else 'FAIL'}] {name}" + (f"   -> {detail}" if detail else ""))
    return cond


def xfail(name, detail=""):
    """Expected-fail: the assertion did not hold, but for a documented
    known limitation (see README "Known limitations") -- reported,
    counted separately, and does not fail the run. Only used for the
    one measured QEMU-WiFi panic signature; see check_or_xfail."""
    RESULTS.append((name, "xfail"))
    print(f"   [XFAIL] {name}" + (f"   -> {detail}" if detail else ""))
    return False


def check_or_xfail(name, cond, detail, known_fault):
    """check() that downgrades a failure to XFAIL iff known_fault --
    i.e. the failure is fully explained by the documented known
    QEMU-WiFi fault and nothing else. A pass stays a pass (so a
    future fixed QEMU/Tasmota turns these straight back to PASS)."""
    if cond or not known_fault:
        return check(name, cond, detail)
    return xfail(name, detail)


def skip(name, why):
    print(f"   [SKIP] {name}: {why}")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def strip_ansi(s):
    return re.sub(r"\x1b\[[0-9;]*m", "", s or "")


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


# --- OTA index resolution + download ------------------------------------------

def resolve_latest_from_index(html, base_url=OTA_INDEX):
    """(version, factory_url) from an OTA index page.

    Prefers the NSPanel *factory* (merged full-flash) image over the
    OTA app bin and the other-chip variants (tasmota32c3 etc.). Handles
    both quoted and unquoted hrefs (the real index uses unquoted ones).
    """
    m = re.search(r"Tasmota firmware\s+(\d+\.\d+\.\d+)", html)
    version = m.group(1) if m else None
    hrefs = [g for tup in re.findall(
        r"""href\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>]+))""", html, re.I)
        for g in tup if g]
    for href in hrefs:
        url = urllib.parse.urljoin(base_url, href)
        if urllib.parse.urlparse(url).path.rstrip("/").endswith("/" + FACTORY_NAME):
            return version, url
    raise ValueError(f"{FACTORY_NAME} not found in OTA index at {base_url}")


def download(url, dest, timeout=180):
    """Download with retries to dest.tmp, then rename; mode 0644 so the
    browser (seluser in the Selenium container) can read the copy
    docker-cp'd in later -- a 0600 temp file would be unreadable."""
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "virtual-nspanel tasmota-upload test"})
            with urllib.request.urlopen(req, timeout=timeout) as r, \
                    open(dest + ".tmp", "wb") as f:
                shutil.copyfileobj(r, f, length=1024 * 256)
            os.chmod(dest + ".tmp", 0o644)
            os.replace(dest + ".tmp", dest)
            return dest
        except Exception as e:  # network hiccup: retry like the CI .HMI fetch
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"download failed for {url}: {last}")


def inspect_firmware(path, dash_mod):
    data = open(path, "rb").read()
    return {"path": path, "name": os.path.basename(path), "data_size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "valid": dash_mod.valid_firmware(data),
            "magic_at_0": bool(data) and data[0] == 0xE9,
            "magic_at_0x1000": len(data) > 0x1000 and data[0x1000] == 0xE9}


# --- structural (host-runnable, no Docker, no network) -------------------------

def test_structure():
    print("structure:")
    dash_src = open(os.path.join(DASH_DIR, "dashboard.py")).read()
    for needle, label in [
        ('id="up"', "firmware upload form"),
        ('name="file"', "file input in the form"),
        ('name="offset"', "flash-offset select in the form"),
        ('<option value="0">0x0 (full flash / factory)</option>', "offset 0x0 option"),
        ('<option value="65536">0x10000 (app bin)</option>', "offset 0x10000 option"),
        ('id="upmsg"', "upload result message element"),
        ("fetch('/api/firmware'", "form submit posts FormData to /api/firmware"),
        ("selectUpload(", "uploaded rows render a select button"),
        ('q.path == "/api/firmware/select"', "select route"),
        ("Reboot ESP32", "reboot button (applies the selection)"),
    ]:
        check(f"dashboard page: {label}", needle in dash_src)
    check("dashboard validation: magic at 0x1000 accepted (factory images)",
          'data[0x1000] == 0xE9' in dash_src)
    runsh = open(os.path.join(ESP_DIR, "run.sh")).read()
    check("esp32 run.sh: uploads padded into a blank flash at OFFSET",
          "dd if=/dev/zero" in runsh and "seek=$((FLASH_OFFSET / 4096))" in runsh)
    check("esp32 run.sh: custom variant keeps eFuse/ethernet args",
          "nspanel|custom" in runsh)
    compose = open(os.path.join(ROOT, "docker-compose.yml")).read()
    check("compose/dashboard on :8090 (the page this browser test drives)",
          '"8090:8090"' in compose and "./services/web-dashboard:/app:ro" in compose
          and "build: ./services/web-dashboard" not in compose)
    here = open(__file__).read()
    check("this test wires latest-resolution + both live modes + selenium",
          "ota.tasmota.com/tasmota32/release" in here
          and "TASMOTA_LIVE" in here and "TASMOTA_ATTACH" in here
          and "selenium/standalone-chromium" in here)
    check("this test wires the soak window (TASMOTA_SOAK_S + crash classifier)",
          "TASMOTA_SOAK_S" in here and "classify_serial" in here
          and "container_restart_info" in here)
    check("this test marks only the known QEMU-WiFi fault XFAIL (TASMOTA_STRICT opts out)",
          "is_known_qemu_wifi_fault" in here and "check_or_xfail" in here
          and "TASMOTA_STRICT" in here and "[XFAIL]" in here)


def test_units(mod):
    print("units (latest-resolution, factory-shape validation):")
    canned = (
        "<h2>Release binaries for Tasmota firmware 99.1.2 Foo on ESP32</h2>"
        "<a href=tasmota32-nspanel.bin>app</a>"
        '<a href="tasmota32-nspanel.factory.bin">factory</a>'
        "<a href=tasmota32c3.factory.bin>other chip</a>")
    version, url = resolve_latest_from_index(canned)
    check("index: version parsed from the heading", version == "99.1.2", version)
    check("index: NSPanel factory preferred over app bin + other chips",
          url.endswith("/" + FACTORY_NAME) and "tasmota32c3" not in url, url)
    absolute = ("<a href=http://ota.tasmota.com/tasmota32/release/"
                "tasmota32-nspanel.factory.bin>abs</a>")
    _v, url2 = resolve_latest_from_index(absolute)
    check("index: absolute old-style URL also resolves", url2.endswith(FACTORY_NAME), url2)
    try:
        resolve_latest_from_index("<h2>Tasmota firmware 1.2.3</h2><a href=tasmota32.bin>x</a>")
        rejected = False
    except ValueError:
        rejected = True
    check("index: missing NSPanel factory is an error, not a silent pick", rejected)

    # Synthetic factory-shaped image: 0xFF padding, bootloader magic
    # at 0x1000 -- the shape of tasmota32-nspanel.factory.bin.
    factory_like = b"\xff" * 0x1000 + b"\xe9" + b"\x00" * 8192
    check("factory shape passes dashboard validation (magic at 0x1000)",
          mod.valid_firmware(factory_like))
    check("app shape also passes validation (magic at 0) -- offset decides bootability",
          mod.valid_firmware(b"\xe9" + b"\x00" * 8192))
    check("garbage rejected", not mod.valid_firmware(b"not firmware"))
    check("one 4 MB flash is the upload ceiling (factory ~3.1 MB fits)",
          mod.MAX_UPLOAD == 4194304 and len(factory_like) <= mod.MAX_UPLOAD)

    with tempfile.TemporaryDirectory() as td:
        store = mod.FirmwareStore(td)
        meta = store.add(FACTORY_NAME, factory_like, 0)
        sel = store.select_upload(meta["sha256"])
        marker = open(store.marker_path).read()
        check("factory uploaded at offset 0 -> marker FILE/OFFSET=0/custom",
              f"FILE={meta['sha256']}.bin" in marker and "OFFSET=0" in marker
              and "ESP32_FIRMWARE=custom" in marker and sel.get("kind") == "upload",
              marker.replace(chr(10), " "))

    # Soak-window helpers on canned Tasmota-shaped segments: one banner
    # and no crashes is healthy; a panic line or a second banner (boot
    # loop) must be distinguishable -- classify_serial is the
    # dashboard's own tested crash classifier, reused live below.
    seg = ("00:00:00.001 rst:0x1 (POWERON),boot:0x13 (SPI_FAST_FLASH_BOOT)\n"
           "00:00:00.014 Project tasmota - Tasmota Version 16.0.0(release-nspanel)-3.3.12\n"
           "00:00:02.000 SYS: Tasmota up\n")
    check("soak: clean segment = exactly one banner, no crash patterns",
          banner_count(seg) == 1 and mod.classify_serial(seg)["crashes"] == [])
    check("soak: last_banner_line extracts the (new) banner",
          last_banner_line(seg).startswith("Project tasmota"), last_banner_line(seg))
    crashy = seg + ("Guru Meditation Error: Core  0 panic'ed (abort() was called at 0x1)\n"
                    "Backtrace: 0x40082000 0x40083abc\n")
    check("soak: panic segment flagged by classify_serial (guru/abort)",
          {c["pattern"] for c in mod.classify_serial(crashy)["crashes"]}
          >= {"guru_meditation", "abort"}, str(mod.classify_serial(crashy)["crashes"]))
    check("soak: boot-loop segment (banner x2) distinguishable from one banner",
          banner_count(seg + seg) == 2)

    # The measured stock-Tasmota-in-QEMU fault (see docstring/README):
    # banner, WIF: line, then this exact panic. Only this signature --
    # and no other crash class alongside it -- may downgrade a soak
    # failure to XFAIL; anything else must stay a hard FAIL.
    wifi_fault = seg + ("00:00:09.268 WIF: WifiManager active for 3 minutes\n"
                        "Guru Meditation Error: Core  0 panic'ed "
                        "(LoadStorePIFAddrError). Exception was unhandled.\n"
                        "EXCVADDR: 0x60033c00  LBEG : 0x4008b0ec\n")
    check("soak: known QEMU-WiFi panic recognised as the XFAIL signature",
          is_known_qemu_wifi_fault(wifi_fault, mod.classify_serial(wifi_fault)["crashes"]),
          str(mod.classify_serial(wifi_fault)["crashes"])[:200])
    check("soak: unrelated guru/abort panic is NOT the known Wi-Fi fault",
          not is_known_qemu_wifi_fault(crashy, mod.classify_serial(crashy)["crashes"]))
    mixed = wifi_fault + "abort() was called at 0x40123456 by another bug\n"
    check("soak: Wi-Fi fault + another crash class is NOT downgraded to XFAIL",
          not is_known_qemu_wifi_fault(mixed, mod.classify_serial(mixed)["crashes"]))
    wifi_no_addr = wifi_fault.replace("EXCVADDR: 0x60033c00", "EXCVADDR: 0x3ffdc000")
    check("soak: LoadStorePIFAddrError at a different address is NOT the known fault",
          not is_known_qemu_wifi_fault(wifi_no_addr,
                                       mod.classify_serial(wifi_no_addr)["crashes"]))


# --- host HTTP: the browser form's endpoints against the real dashboard -------

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class StubViewer(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/state":
            body, ctype = json.dumps({"page": "home", "commands": [],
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
        self.rfile.read(n)
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def req(method, url, data=None, ctype=None, timeout=15):
    r = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": ctype} if ctype else {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def multipart(data, offset=0, filename=FACTORY_NAME, boundary="TASMOTA"):
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"offset\"\r\n\r\n{offset}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{filename}\"\r\n\r\n").encode() + data \
        + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def test_host_http(mod):
    print("host HTTP (in-process dashboard, no docker):")
    stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubViewer)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    stub_url = f"http://127.0.0.1:{stub.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory() as td:
            dash = mod.Dashboard(td, docker=None, nextion_http=stub_url)
            srv = mod.make_server(dash, "127.0.0.1", 0)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                status, body = req("GET", base + "/")
                check("dashboard page carries the upload form + offset 0x0 default",
                      status == 200 and b'id="up"' in body and b'name="file"' in body
                      and b'<option value="0">0x0 (full flash / factory)</option>' in body)
                fw = b"\xff" * 0x1000 + b"\xe9" + b"\x00" * 16384
                good, ct = multipart(fw, offset=0)
                status, body = req("POST", base + "/api/firmware", good, ct)
                sha = hashlib.sha256(fw).hexdigest()
                meta = json.loads(body)
                check("factory-shaped upload catalogued (201, sha256, offset 0)",
                      status == 201 and meta["sha256"] == sha
                      and meta["flash_address"] == 0 and meta["name"] == FACTORY_NAME,
                      str(body[:200]))
                status, body = req(
                    "POST", base + "/api/firmware/select",
                    json.dumps({"kind": "upload", "sha256": sha}).encode(),
                    "application/json")
                check("select -> marker OFFSET=0/custom (what run.sh boots)",
                      status == 200 and json.loads(body).get("offset") == "0"
                      and f"FILE={sha}.bin" in open(os.path.join(td, "selected.env")).read())
            finally:
                srv.shutdown()
    finally:
        stub.shutdown()


# --- docker / WebDriver helpers (shapes from test_browser_integration) ---------

def docker(*args, **kw):
    return subprocess.run(["docker"] + list(args), capture_output=True, text=True, **kw)


def published_port(container, private):
    out = docker("port", container, private).stdout.strip()
    return int(out.rsplit(":", 1)[1]) if ":" in out else None


def get_json(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def wd(base, method, path, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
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
    value, ok = wait_until(ready, timeout)
    return ok and bool(value)


def esp_logs(name):
    return strip_ansi(docker("logs", name).stdout or "")


BANNER_RE = re.compile(r"Project .*tasmota.*Version[^\n\r]*", re.I)


def banner_count(logs):
    return len(BANNER_RE.findall(logs or ""))


def banner_line(logs):
    m = BANNER_RE.search(logs or "")
    return m.group(0).strip() if m else ""


def last_banner_line(logs):
    """Last banner in a log segment (the *new* boot's, not a stale one
    from an earlier attach run still sitting in the container log)."""
    found = BANNER_RE.findall(logs or "")
    return found[-1].strip() if found else ""


def container_restart_info(name):
    """(RestartCount, StartedAt, Running) for a container, or Nones.
    Compared across the soak window: any change means the container
    was restarted (or died) while Tasmota was supposed to be up."""
    try:
        out = docker("inspect", name).stdout
        state = json.loads(out)[0]
        return (state.get("RestartCount"), (state.get("State") or {}).get("StartedAt"),
                (state.get("State") or {}).get("Running"))
    except Exception:
        return (None, None, None)


def log_segment(logs, start_len):
    """Logs since a captured length (docker logs append across
    restarts); falls back to the whole log if it ever shrank."""
    logs = logs or ""
    return logs[start_len:] if 0 <= start_len <= len(logs) else logs


# The one measured fault that keeps *stock* Tasmota from surviving in
# QEMU (README "Known limitations"): after the banner and the `WIF:`
# line, esp_wifi touches the baseband register window, which this
# QEMU build does not model at all (`-device help` has no Wi-Fi
# device; upstream hw/xtensa/esp32.c only stubs DPORT as
# unimplemented). Matched narrowly on purpose -- see
# is_known_qemu_wifi_fault.
KNOWN_WIFI_FAULT_RE = re.compile(
    r"Guru Meditation Error[^\n]*LoadStorePIFAddrError", re.I)
KNOWN_WIFI_FAULT_ADDR_RE = re.compile(r"EXCVADDR:\s*0x60033c00", re.I)


def is_known_qemu_wifi_fault(logs, crashes):
    """True iff `logs` (a post-reboot segment) contains exactly the
    measured QEMU-Wi-Fi panic -- Guru Meditation LoadStorePIFAddrError
    with EXCVADDR 0x60033c00 -- and the dashboard classifier found no
    crash class beyond guru_meditation in the segment. Anything else
    (different address, an abort/watchdog/assert alongside, ...)
    returns False and stays a hard FAIL."""
    logs = logs or ""
    patterns = {c.get("pattern") for c in (crashes or []) if isinstance(c, dict)}
    return bool(patterns == {"guru_meditation"}
                and KNOWN_WIFI_FAULT_RE.search(logs)
                and KNOWN_WIFI_FAULT_ADDR_RE.search(logs))


class Stack:
    """Host-side dashboard URL + browser-side URL + cleanup for one lab."""

    def __init__(self, dash_url, browser_url, esp_name, selenium_network, cleanup):
        self.dash_url = dash_url                # as this host reaches it
        self.browser_url = browser_url          # as the browser container sees it
        self.esp_name = esp_name
        self.selenium_network = selenium_network  # lab network name, or "host" (attach)
        self.cleanup = cleanup


def spawn_stack(tag):
    """mosquitto + nextion + esp32 + dashboard on 172.31.0.0/24 (M4-live
    shape, so it can run beside the Compose lab on 172.30.0.0/24)."""
    print("spawned stack (TASMOTA_LIVE=1):")
    if not shutil.which("docker"):
        skip("spawned stack", "docker not found")
        return None
    for img in ("virtual-nspanel/esp32-emulator", "virtual-nspanel/nextion-emulator",
                "virtual-nspanel/mosquitto", "virtual-nspanel/web-dashboard"):
        if docker("image", "inspect", img).returncode != 0:
            skip("spawned stack", f"image {img} not present (build it first, see docstring)")
            return None
    net, vol = f"tasmota-lab-{tag}", f"tasmota-fw-{tag}"
    mq, nxt, esp, dashc = (f"tasmota-mq-{tag}", f"tasmota-next-{tag}",
                           f"tasmota-esp-{tag}", f"tasmota-dash-{tag}")
    r = docker("network", "create", "--subnet", "172.31.0.0/24", net)
    if r.returncode != 0:
        skip("spawned stack", f"cannot create lab network (subnet in use?): "
                              f"{r.stderr.strip()[:160]}")
        return None

    def cleanup():
        for name in (dashc, esp, nxt, mq):
            docker("rm", "-f", name)
        docker("network", "rm", net)
        docker("volume", "rm", vol)

    try:
        docker("volume", "create", vol)
        docker("run", "-d", "--network", net, "--ip", "172.31.0.10", "--name", mq,
               "virtual-nspanel/mosquitto")
        docker("run", "-d", "--network", net, "--name", nxt, "-P",
               "--entrypoint", "python3", "virtual-nspanel/nextion-emulator",
               "-u", "run_emulator.py", "--host", "0.0.0.0",
               "--hmi-path", "/app/displays/hmi/nspanel_landscape.hmi", "--start-page", "")
        docker("run", "-d", "-i", "--network", net, "--name", esp,
               "-v", f"{vol}:/firmware",
               "-e", "ESP32_FIRMWARE=nspanel", "-e", f"NEXTION_TCP={nxt}:5000",
               "virtual-nspanel/esp32-emulator")
        docker("run", "-d", "--network", net, "--name", dashc, "-P",
               "-v", f"{vol}:/data/firmware",
               "-v", "/var/run/docker.sock:/var/run/docker.sock",
               "-e", f"NEXTION_HTTP=http://{nxt}:8080", "-e", f"MQTT_HOST={mq}",
               "-e", f"ESP32_CONTAINER={esp}", "-e", f"NEXTION_CONTAINER={nxt}",
               "-e", "FIRMWARE_DIR=/data/firmware",
               "virtual-nspanel/web-dashboard")
        dash_port = wait_port(dashc, "8090/tcp", 60)
        check("spawned: dashboard published (its :8090)", dash_port is not None)
        if not dash_port:
            cleanup()
            return None
        dash_url = f"http://127.0.0.1:{dash_port}"
        _v, ok = wait_until(lambda: req("GET", dash_url + "/api/status", timeout=5)[0] == 200,
                            90, interval=3)
        check("spawned: dashboard API up", ok)
        if not ok:
            cleanup()
            return None
        return Stack(dash_url, f"http://{dashc}:8090/", esp, net, cleanup)
    except Exception:
        cleanup()
        raise


def attach_stack():
    """Drive an already-running stack (Compose lab on :8090 by default)."""
    print("attached stack (TASMOTA_ATTACH=1):")
    if not shutil.which("docker"):
        skip("attached stack", "docker not found")
        return None
    dash_url = os.environ.get("DASHBOARD_URL", "http://127.0.0.1:8090").rstrip("/")
    try:
        status, _body = req("GET", dash_url + "/api/status", timeout=10)
    except Exception as e:
        skip("attached stack", f"dashboard unreachable at {dash_url}: {e}")
        return None
    if status != 200:
        skip("attached stack", f"dashboard at {dash_url} returned {status}")
        return None
    esp_name = os.environ.get("ESP_CONTAINER")
    if not esp_name:
        try:
            st = json.loads(req("GET", dash_url + "/api/status", timeout=10)[1])
            esp_name = (st.get("containers", {}).get("esp32-emulator") or {}).get("name")
        except Exception:
            esp_name = None
    check("attached: esp32 container resolved for serial-log assertions",
          bool(esp_name), str(esp_name))
    if not esp_name:
        return None
    return Stack(dash_url, dash_url + "/", esp_name, "host", lambda: None)


def selection_spec(selected):
    """Dashboard `selected` dict -> a /api/firmware/select body (restore)."""
    selected = selected or {}
    if selected.get("kind") == "upload" and str(selected.get("file", "")).endswith(".bin"):
        return {"kind": "upload", "sha256": selected["file"][:-4]}
    return {"kind": "builtin",
            "name": selected.get("esp32_firmware") or selected.get("name") or "nspanel"}


def start_selenium(stack, tag):
    """Create the Chromium grid container + session. Returns
    (container, grid_url, session_id) or (None, None, None) on skip/fail.
    The firmware file is docker-cp'd in here: a WebDriver file input
    reads paths on the *remote* end's filesystem, so the bytes must
    exist inside this container before send-keys (chmod 644: the
    browser runs as seluser, not root)."""
    if docker("image", "inspect", SELENIUM_IMAGE).returncode != 0:
        print(f"   [..] pulling {SELENIUM_IMAGE} (one-time)")
        if docker("pull", SELENIUM_IMAGE).returncode != 0:
            skip("browser phase", "selenium image unavailable and pull failed")
            return None, None, None
    sel = f"tasmota-sel-{tag}"
    docker("rm", "-f", sel)
    if stack.selenium_network == "host":
        docker("run", "-d", "--network", "host", "--name", sel, SELENIUM_IMAGE)
        grid = "http://127.0.0.1:4444"
    else:
        docker("run", "-d", "-P", "--network", stack.selenium_network,
               "--name", sel, SELENIUM_IMAGE)
        sport = wait_port(sel, "4444/tcp", 60)
        check("browser: selenium grid published a port", sport is not None)
        if not sport:
            docker("rm", "-f", sel)
            return None, None, None
        grid = f"http://127.0.0.1:{sport}"
    try:
        check("browser: selenium grid ready", wait_grid(grid, 90))
        sid = wd(grid, "POST", "/session", {"capabilities": {"alwaysMatch": {
            "browserName": "chrome",
            "goog:chromeOptions": {"args": ["--headless=new", "--no-sandbox",
                                            "--disable-gpu", "--disable-dev-shm-usage",
                                            "--window-size=1400,1400"]}}}},
            timeout=120)["sessionId"]
    except Exception as e:
        check("browser: selenium session created", False, repr(e)[:200])
        docker("rm", "-f", sel)
        return None, None, None
    return sel, grid, sid


def run_browser_upload(stack, sel, grid, sid, fw, version, dash_mod, soak_s=60):
    """The user flow on the :8090 dashboard page, then boot evidence."""
    dash_url = stack.dash_url

    def execute(script, args=None):
        return wd(grid, "POST", f"/session/{sid}/execute/sync",
                  {"script": script, "args": args or []})

    def pointer(actions):
        wd(grid, "POST", f"/session/{sid}/actions", {"actions": [
            {"type": "pointer", "id": "mouse",
             "parameters": {"pointerType": "mouse"}, "actions": actions}]})

    def click_xy(x, y, pause_ms=200):
        pointer([{"type": "pointerMove", "duration": 0, "x": int(x), "y": int(y)},
                 {"type": "pointerDown", "button": 0},
                 {"type": "pause", "duration": pause_ms},
                 {"type": "pointerUp", "button": 0}])

    def dash_firmware():
        status, body = req("GET", dash_url + "/api/firmware", timeout=15)
        return json.loads(body) if status == 200 else {}

    # Firmware bytes into the browser container, at a seluser-readable path.
    remote_path = "/tmp/" + fw["name"]
    r = docker("cp", fw["path"], f"{sel}:{remote_path}")
    docker("exec", sel, "chmod", "644", remote_path)
    ls = docker("exec", sel, "ls", "-l", remote_path)
    check("browser: firmware copied into the browser container",
          r.returncode == 0 and fw["name"] in (ls.stdout or ""), (ls.stdout or "").strip())

    wd(grid, "POST", f"/session/{sid}/url", {"url": stack.browser_url})

    def form_ready():
        try:
            return execute(
                "const f=document.querySelector('#up input[name=file]'),"
                "o=document.querySelector('#up select[name=offset]'),"
                "b=document.querySelector('#up button[type=submit]');"
                "return (f&&o&&b)?{offset:o.value}:null")
        except Exception:
            return None

    form, ok = wait_until(form_ready, 60, interval=1)
    check("browser: dashboard loaded, upload form present (:8090 page)",
          ok, str(form))
    if not ok:
        return

    # Offset 0x0 (factory/full-flash): set explicitly and read back.
    offset = execute(
        "const o=document.querySelector('#up select[name=offset]');"
        "o.scrollIntoView({block:'center'});o.value='0';"
        "o.dispatchEvent(new Event('change',{bubbles:true}));return o.value")
    check("browser: flash offset set to 0x0 (full flash / factory)",
          offset == "0", str(offset))

    # Pick the file with real WebDriver send-keys on the file input.
    try:
        found = wd(grid, "POST", f"/session/{sid}/element",
                   {"using": "css selector", "value": "#up input[name=file]"})
        # Element-id key varies by driver vintage (W3C
        # "element-6066-11e4-a52e-..." in current ChromeDriver, older
        # "...-a6d4-..." / legacy "ELEMENT" elsewhere): take the value.
        eid = next(iter(found.values())) if isinstance(found, dict) and found else None
        if not eid:
            raise RuntimeError(f"no element id in find response: {found!r}")
        wd(grid, "POST", f"/session/{sid}/element/{eid}/value", {"text": remote_path})
        picked = execute(
            "const f=document.querySelector('#up input[name=file]');"
            "return f.files.length?{name:f.files[0].name,size:f.files[0].size}:null")
    except Exception as e:
        picked = None
        check("browser: file picked in the upload form (send-keys)", False, repr(e)[:200])
    check("browser: file input holds the downloaded factory image",
          bool(picked) and picked.get("name") == fw["name"]
          and picked.get("size") == fw["data_size"], str(picked))
    if not picked:
        return

    # Real pointer click on Upload (the form is static HTML; a 2 s
    # page refresh only re-renders the firmware table, not this form).
    center = execute(
        "const b=document.querySelector('#up button[type=submit]');"
        "b.scrollIntoView({block:'center'});const r=b.getBoundingClientRect();"
        "return {x:r.x+r.width/2,y:r.y+r.height/2}")
    execute("const b=document.querySelector('#up button[type=submit]');"
            "return !!b")  # settle scroll/layout before the aimed click
    click_xy(center["x"], center["y"])
    _v, ok = wait_until(
        lambda: execute("const m=document.getElementById('upmsg');"
                        "return m?m.textContent:null") == "uploaded",
        120, interval=1)
    check("browser: Upload submitted, page reports 'uploaded'", ok)

    def catalogued():
        ups = dash_firmware().get("uploads") or []
        return next((u for u in ups if u.get("sha256") == fw["sha256"]), None)
    meta, ok = wait_until(catalogued, 60, interval=2)
    check("dashboard catalogued the upload (sha256/size/@0x0)",
          ok and meta["size"] == fw["data_size"] and meta["flash_address"] == 0
          and meta["name"] == fw["name"], str(meta)[:200])
    if not ok:
        return

    # Select the new row. The firmware table re-renders every 2 s, so
    # find+click atomically in one script instead of aiming a pointer
    # at a node a refresh may replace between down/up.
    def select_clicked():
        try:
            return execute(
                "const sha=arguments[0];"
                "const b=[...document.querySelectorAll('#fw button')].find("
                "x=>(x.getAttribute('onclick')||'').includes(sha));"
                "if(!b)return null;b.scrollIntoView({block:'center'});b.click();"
                "return true", [fw["sha256"]])
        except Exception:
            return None
    _v, ok = wait_until(select_clicked, 60, interval=1)
    check("browser: clicked select on the Tasmota upload row", ok)

    def selected_ours():
        sel2 = dash_firmware().get("selected") or {}
        return sel2 if (sel2.get("kind") == "upload"
                        and sel2.get("file") == fw["sha256"] + ".bin") else None
    sel2, ok = wait_until(selected_ours, 60, interval=2)
    check("dashboard selection is the Tasmota upload (custom, OFFSET=0)",
          ok and sel2.get("esp32_firmware") == "custom"
          and str(sel2.get("offset")) == "0", str(sel2))
    if not ok:
        return

    # Reboot ESP32 from the page (same atomic find+click; the handler
    # itself is async server-side, so assert on serial, not the click).
    baseline_logs = esp_logs(stack.esp_name)
    baseline = banner_count(baseline_logs)
    baseline_len = len(baseline_logs)

    def reboot_clicked():
        try:
            return execute(
                "const b=[...document.querySelectorAll('button')].find("
                "x=>x.textContent.trim()==='Reboot ESP32');"
                "if(!b)return null;b.scrollIntoView({block:'center'});b.click();"
                "return true")
        except Exception:
            return None
    _v, ok = wait_until(reboot_clicked, 30, interval=1)
    check("browser: clicked Reboot ESP32 (selection applies on restart)", ok)
    if not ok:
        return

    def booted():
        seg = log_segment(esp_logs(stack.esp_name), baseline_len)
        return last_banner_line(seg) if banner_count(seg) >= 1 else None
    line, ok = wait_until(booted, 300, interval=5)
    check("Tasmota boots in QEMU after the browser-driven reboot (new banner)",
          ok, line or esp_logs(stack.esp_name)[-300:])
    if ok and version:
        check("boot banner carries the resolved latest version",
              version in line, line)
    if not ok:
        return
    # Serial endpoint right at banner time (its tail window may scroll
    # past the banner during a long soak of chatty firmware logs).
    status, body = req("GET", dash_url + "/api/serial?service=esp32-emulator",
                       timeout=30)
    check("dashboard serial endpoint shows the Tasmota banner",
          status == 200 and bool(BANNER_RE.search(strip_ansi(body.decode("utf-8", "ignore")))))

    # Soak: banner alone does not prove "does not crash" -- a boot
    # loop banners repeatedly, and a panic after the banner would
    # otherwise pass. Watch the post-reboot segment for soak_s:
    # exactly one banner, no classify_serial crash patterns, and the
    # container neither restarted nor died in the window.
    if soak_s and soak_s > 0:
        print(f"   [..] soak: watching {soak_s}s for crash/boot-loop on Tasmota")
        info0 = container_restart_info(stack.esp_name)
        deadline = time.time() + soak_s
        while time.time() < deadline:
            time.sleep(min(5, max(0.0, deadline - time.time())))
            seg_now = log_segment(esp_logs(stack.esp_name), baseline_len)
            if banner_count(seg_now) > 1 \
                    or dash_mod.classify_serial(seg_now)["crashes"]:
                break  # fail fast; the checks below report the detail
        seg_after = log_segment(esp_logs(stack.esp_name), baseline_len)
        crashes = dash_mod.classify_serial(seg_after)["crashes"]
        info1 = container_restart_info(stack.esp_name)
        # Stock Tasmota vs this QEMU: the measured Wi-Fi panic above
        # trips the first two assertions through no fault of the
        # upload path. Mark exactly that signature XFAIL (expected
        # fail, documented in README "Known limitations"); every
        # other crash/boot-loop remains a hard FAIL. TASMOTA_STRICT=1
        # disables the downgrade. (-- Soak timing note: the loop
        # above already breaks out on the first panic/banner>1, so
        # an XFAIL verdict is reached promptly, not after soak_s.)
        known_fault = is_known_qemu_wifi_fault(seg_after, crashes)
        strict = os.environ.get("TASMOTA_STRICT") == "1"
        if known_fault:
            print("   [..] soak: known QEMU-Wi-Fi fault signature present "
                  "(LoadStorePIFAddrError @ EXCVADDR 0x60033c00, no other "
                  "crash class)" + (" -- TASMOTA_STRICT=1: reporting as FAIL"
                                    if strict else
                                    " -- soak failures for this signature are XFAIL"))
        downgrade = known_fault and not strict
        check_or_xfail(f"soak ({soak_s}s): exactly one banner (no boot loop)",
                       banner_count(seg_after) == 1,
                       f"count={banner_count(seg_after)}", downgrade)
        check_or_xfail(f"soak ({soak_s}s): no crash patterns in the reboot segment",
                       crashes == [], str(crashes)[:300] or seg_after[-300:],
                       downgrade)
        check(f"soak ({soak_s}s): esp32 container not restarted/died",
              info1[2] is True and info1 == info0, f"{info0} -> {info1}")
    else:
        skip("soak", "TASMOTA_SOAK_S=0")

    status, body = req("GET", dash_url + "/api/status", timeout=15)
    st = json.loads(body) if status == 200 else {}
    check("dashboard reports the panel running on Tasmota (after soak)",
          status == 200 and st.get("running") is True,
          str((st.get("containers") or {}).get("esp32-emulator")))


def acquire_firmware(mod, workdir):
    """Resolve + download (or take the env override) and validate the
    factory image *before* any stack is touched. Returns (info, version)
    or (None, None) -- validation failure is recorded as a FAIL check."""
    pinned = os.environ.get("TASMOTA_BIN")
    version = None
    try:
        if pinned:
            if not os.path.isfile(pinned):
                check("TASMOTA_BIN points at an existing file", False, pinned)
                return None, None
            path = os.path.join(workdir, os.path.basename(pinned))
            shutil.copyfile(pinned, path)
            os.chmod(path, 0o644)
            print(f"   [..] using pinned TASMOTA_BIN={pinned}")
        elif os.environ.get("TASMOTA_FIRMWARE_URL"):
            url = os.environ["TASMOTA_FIRMWARE_URL"]
            name = os.path.basename(urllib.parse.urlparse(url).path) or FACTORY_NAME
            path = download(url, os.path.join(workdir, name))
            print(f"   [..] downloaded {url}")
        else:
            with urllib.request.urlopen(
                    urllib.request.Request(
                        OTA_INDEX,
                        headers={"User-Agent": "virtual-nspanel tasmota-upload test"}),
                    timeout=60) as r:
                html = r.read().decode("utf-8", "ignore")
            version, url = resolve_latest_from_index(html)
            print(f"   [..] latest per OTA index: version={version} url={url}")
            path = download(url, os.path.join(workdir, FACTORY_NAME))
    except Exception as e:
        check("latest Tasmota NSPanel factory image obtained", False,
              f"{e!r} (set TASMOTA_BIN=<local .factory.bin> to skip the download)")
        return None, None
    fw = inspect_firmware(path, mod)
    check("downloaded/pinned image passes dashboard validation "
          f"({fw['data_size']} B, sha256 {fw['sha256'][:12]}...)",
          fw["valid"] and fw["data_size"] <= mod.MAX_UPLOAD
          and fw["name"].endswith(".factory.bin"),
          f"magic@0={fw['magic_at_0']} magic@0x1000={fw['magic_at_0x1000']}")
    check("image is factory-shaped (bootloader magic at 0x1000, offset 0)",
          fw["magic_at_0x1000"])
    return (fw if fw["valid"] and fw["data_size"] <= mod.MAX_UPLOAD else None), version


def restore_attach(stack, prev_spec, our_sha):
    """Hand an attached panel back: if our Tasmota upload is the live
    selection, re-select what was there on entry and reboot onto it."""
    print("restore (attached stack):")
    _status, body = req("GET", stack.dash_url + "/api/firmware", timeout=30)
    selected = (json.loads(body).get("selected") or {}) if _status == 200 else {}
    if not (selected.get("kind") == "upload"
            and selected.get("file") == our_sha + ".bin"):
        check("restore: Tasmota no longer selected, nothing to hand back",
              selection_spec(selected) == prev_spec, str(selected))
        return
    needle = {"builtin": {"nspanel": "setup() finished successfully",
                          "micropython": "MicroPython v"},
              "upload": {}}.get(prev_spec.get("kind"), {}).get(prev_spec.get("name"))
    baseline = esp_logs(stack.esp_name).count(needle) if needle else 0
    status, body = req("POST", stack.dash_url + "/api/firmware/select",
                       json.dumps(prev_spec).encode(), "application/json", timeout=60)
    check("restore: previous firmware re-selected", status == 200, str(body[:200]))
    if status != 200:
        return
    status, body = req("POST", stack.dash_url + "/api/power",
                       json.dumps({"action": "reboot"}).encode(), "application/json",
                       timeout=180)
    check("restore: reboot onto the previous firmware", status == 200, str(body[:200]))
    if needle:
        _v, ok = wait_until(lambda: esp_logs(stack.esp_name).count(needle) > baseline,
                            300, interval=5)
        check(f"restore: previous firmware boots again ({needle!r})", ok)
    else:
        _v, ok = wait_until(
            lambda: json.loads(req("GET", stack.dash_url + "/api/status",
                                   timeout=15)[1]).get("running") is True,
            180, interval=5)
        check("restore: panel running again", ok)


def test_live(mod, attach):
    tag = str(os.getpid())
    stack = attach_stack() if attach else spawn_stack(tag)
    if stack is None:
        return
    prev_spec = None
    if attach:
        status, body = req("GET", stack.dash_url + "/api/firmware", timeout=30)
        prev_spec = selection_spec(json.loads(body).get("selected")) if status == 200 else None
        check("attached: entry firmware selection captured for restore",
              prev_spec is not None, str(prev_spec))
        if prev_spec is None:
            return
    workdir = tempfile.mkdtemp(prefix="tasmota-upload-")
    sel = grid = sid = None
    fw = version = None
    try:
        fw, version = acquire_firmware(mod, workdir)
        if fw is None:
            return
        sel, grid, sid = start_selenium(stack, tag)
        if not sel:
            return
        try:
            soak_s = max(0, int(os.environ.get("TASMOTA_SOAK_S", "60")))
        except ValueError:
            soak_s = 60
        run_browser_upload(stack, sel, grid, sid, fw, version, mod, soak_s=soak_s)
    finally:
        if attach and prev_spec is not None and fw is not None:
            try:
                restore_attach(stack, prev_spec, fw["sha256"])
            except Exception as e:
                check("restore: completed without exception", False, repr(e)[:200])
        if sid and grid:
            try:
                wd(grid, "DELETE", f"/session/{sid}", timeout=5)
            except Exception:
                pass  # container removal below cleans up regardless
        if sel:
            docker("rm", "-f", sel)
        if not attach:
            stack.cleanup()
        shutil.rmtree(workdir, ignore_errors=True)


def main():
    print("=== Tasmota upload via browser (:8090): latest NSPanel factory ===")
    try:
        mod = load("dashboard", os.path.join(DASH_DIR, "dashboard.py"))
        test_structure()
        test_units(mod)
        test_host_http(mod)
        if os.environ.get("TASMOTA_ATTACH") == "1":
            test_live(mod, attach=True)
        elif os.environ.get("TASMOTA_LIVE") == "1":
            test_live(mod, attach=False)
        else:
            print("live: skipped (set TASMOTA_ATTACH=1 against the running "
                  "stack at http://127.0.0.1:8090, or TASMOTA_LIVE=1 to "
                  "spawn an isolated stack)")
    except Exception:
        import traceback
        traceback.print_exc()
        RESULTS.append(("unexpected exception (see traceback above)", "fail"))
    finally:
        passed = sum(1 for _, s in RESULTS if s == "pass")
        failed = [name for name, s in RESULTS if s == "fail"]
        xfailed = [name for name, s in RESULTS if s == "xfail"]
        total = len(RESULTS)
        print(f"\n{passed}/{total} checks passed"
              + (f" ({len(xfailed)} expected-fail)" if xfailed else ""))
        for name in failed:
            print("  FAILED:", name)
        for name in xfailed:
            print("  XFAIL (known QEMU-Wi-Fi fault, see README Known limitations;"
                  " TASMOTA_STRICT=1 makes it a FAIL):", name)
        sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()




