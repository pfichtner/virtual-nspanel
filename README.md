<div align="center">

# 📟 Virtual NSPanel Lab

**Run real Sonoff NSPanel firmware without the hardware.**

An ESP32 (QEMU) + Nextion display emulator + MQTT/Home Assistant lab in Docker —
*emulate the hardware, not the firmware.*

[![CI](https://github.com/pfichtner/virtual-nspanel/actions/workflows/ci.yml/badge.svg)](https://github.com/pfichtner/virtual-nspanel/actions/workflows/ci.yml)
[![Platform](https://img.shields.io/badge/platform-Linux%20%7C%20Docker-blue)](https://www.docker.com/)
[![ESP32](https://img.shields.io/badge/target-ESP32%20(classic)-red)](https://www.espressif.com/en/products/socs/esp32)
[![Python](https://img.shields.io/badge/Nextion%20emulator-Python%203.11%2B-yellow)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-NSPanel--Easy%20blueprint-41bdf5)](https://www.home-assistant.io/)
[![Status](https://img.shields.io/badge/milestones-0--6%20complete-brightgreen)](#milestones--status)

</div>

<table align="center">
  <tr>
    <td align="center"><img src="displays/boot.png" alt="Virtual NSPanel boot screen" width="240"><br><sub>Boot splash</sub></td>
    <td align="center"><img src="displays/home.png" alt="Virtual NSPanel home screen" width="240"><br><sub>Home screen, driven by Home Assistant</sub></td>
  </tr>
</table>

> [!NOTE]
> The virtual display is a real, interactive 480 × 320 Nextion screen rendered in
> your browser — clicking it sends genuine touch frames over UART to the firmware
> running in QEMU. This is not a screenshot mock-up.

## Contents

- [Features](#features)
- [Architecture](#architecture)
- [Quick start](#quick-start)
- [Usage](#usage)
- [NSPanel Lovelace UI mode](#nspanel-lovelace-ui-mode)
- [Running without Docker (Nextion emulator only)](#running-without-docker-nextion-emulator-only)
- [Testing](#testing)
- [Project structure](#project-structure)
- [Milestones & status](#milestones--status)
- [Known limitations](#known-limitations)
- [Configuration](#configuration)
- [Documentation](#documentation)
- [Acknowledgements](#acknowledgements)
- [License](#license)

---

## Features

- **Real firmware, really executed** — classic ESP32 firmware boots in Espressif's
  official QEMU fork (`esp-develop`, `-machine esp32`) inside Docker. Ships with
  MicroPython and an NSPanel-Easy (ESPHome) QEMU variant compiled in-image.
- **Real Nextion display** — the upstream NSPanel `.HMI` project is loaded into
  [`nextion-tools`](https://pypi.org/project/nextion-tools/) and rendered live in
  the browser (480 × 320). Firmware UART commands update it; mouse clicks become
  touch events back to the firmware. A built-in fallback core keeps the emulator
  running (protocol-only) when `nextion-tools` is unavailable.
- **Serial-compatible UART bridge** — the ESP32's Nextion UART is bridged over TCP,
  exactly as if a physical display were attached, including the `comok` handshake,
  page/component state, timers and touch reports.
- **MQTT + Home Assistant, unmodified** — the panel talks MQTT to a bundled
  Mosquitto broker and is bound to a bundled Home Assistant using the *unmodified*
  upstream NSPanel-Easy blueprint. The panel leaves its boot page for `home` once
  the blueprint answers, just like real hardware.
- **Web dashboard** — create/start/stop/reboot panels, upload and select firmware,
  view the live touchscreen, ESP32 serial logs, UART and MQTT traffic — no bare
  `docker`/`docker logs` needed.
- **Multiple independent panels** — each extra panel gets its own ESP32 + Nextion
  containers, flash/eFuse (own MAC), firmware selection, ports and MQTT identity.
- **Advanced debugging** — UART tap with classified frames, MQTT inspection,
  firmware crash detection, boot-milestone/timing diagnostics, a hardware
  compatibility report, firmware snapshots/restore, and scriptable test scenarios
  (`expect_serial`, `expect_mqtt`, `expect_display_page`, …).

## Architecture

```mermaid
flowchart LR
    subgraph lab["Docker lab network (172.30.0.0/24)"]
        HA["homeassistant<br/>:8123<br/>NSPanel-Easy blueprint"]
        DASH["web-dashboard<br/>:8090"]
        ESP["esp32-emulator (QEMU)<br/>ESP32 firmware<br/>ESPHome API :6053"]
        NX["nextion-emulator<br/>UART bridge :5000<br/>Viewer :8080"]
        MQ["mosquitto<br/>:1883 @ 172.30.0.10"]

        ESP -- "Nextion UART1 over TCP" --> NX
        ESP -- "MQTT (open_eth)" --> MQ
        MQ --- HA
        NX -- "live screen / touch" --> DASH
        HA -- "ESPHome API 6053" --> ESP
    end
    USER["Browser"] --> DASH
    USER --> NX
    USER --> HA
```

| Service | What it does | Host ports |
|---|---|---|
| `nextion-emulator` | Real `.HMI` rendering + Nextion protocol engine, UART bridge | `5000` UART, `8080` browser Viewer |
| `esp32-emulator` | QEMU classic ESP32 running NSPanel-Easy / MicroPython / your firmware | `6053` ESPHome API (forwarded out of QEMU slirp) |
| `mosquitto` | MQTT broker for the panels | `1883` |
| `homeassistant` | Stock Home Assistant + unmodified NSPanel-Easy blueprint | `8123` |
| `web-dashboard` | Management UI: panels, firmware, touchscreen, logs, diagnostics | `8090` |

Extra panels created from the dashboard get per-device host ports
(API 6054…, Viewer 8081…, UART 5001…) and are reached in-lab by container DNS.

## Quick start

> [!IMPORTANT]
> **Prerequisites:** a Linux x86-64 host with Docker + Docker Compose v2, `git`
> and `curl`. The first build compiles NSPanel-Easy firmware with ESPHome — expect
> several minutes and a few GB of transient disk space.

**1. Clone and fetch the display assets** (the `.HMI` is baked into the image,
so this must happen before the first build — see [`displays/README.md`](displays/README.md)):

```bash
git clone https://github.com/pfichtner/virtual-nspanel.git
cd virtual-nspanel

mkdir -p displays/hmi displays/tft
curl -fsSL -o displays/hmi/nspanel_landscape.hmi \
  https://raw.githubusercontent.com/edwardtfn/NSPanel-Easy/main/hmi/nspanel_landscape.hmi
# optional, for upload/parse checks:
curl -fsSL -o displays/tft/nspanel_landscape.tft \
  https://raw.githubusercontent.com/edwardtfn/NSPanel-Easy/main/hmi/nspanel_landscape.tft
curl -fsSL -o displays/hmi/nspanel_blank.hmi \
  https://raw.githubusercontent.com/edwardtfn/NSPanel-Easy/main/hmi/nspanel_blank.hmi
```

**2. Build and start the lab:**

```bash
docker compose up -d --build
docker compose logs -f esp32-emulator   # watch it boot; Ctrl-C only stops the logs
```

**3. Open the lab:**

| UI | URL | Notes |
|---|---|---|
| Web dashboard | <http://127.0.0.1:8090> | Manage panels, firmware, touchscreen, logs |
| Virtual display | <http://127.0.0.1:8080> | Live 480 × 320 screen — click = touch |
| Home Assistant | <http://127.0.0.1:8123> | Default lab user `lab` / `virtual-nspanel` |

**4. Bind Home Assistant to the panel (one-time):**

```bash
python3 services/homeassistant/ha_setup.py \
    --host esp32-emulator \
    --config-dir services/homeassistant/config
```

This onboards HA (or logs in), adds the panel via the ESPHome config flow and
writes the blueprint automation. Until the blueprint answers, the panel sits on
its boot page — that's expected; it moves to `home` once HA is bound.

> [!TIP]
> Already have a Home Assistant? Skip the bundled one: point `ha_setup.py` at it
> with a long-lived token (`HA_TOKEN=… --host 127.0.0.1 --port 6053`), or add the
> panel in HA's ESPHome integration manually — the panel's API port is published
> on the host at `6053`.

## Usage

- **Dashboard** (`:8090`) — device selector, power controls (start/stop/reboot/
  reset), firmware upload & selection, live display with touch, serial console,
  MQTT/UART monitors, diagnostics, snapshots and scenarios. **New panel** creates
  additional independent NSPanels (see [Milestone 5](README.milestone5.md)).
- **Firmware uploads** are validated (ESP32 `0xE9` magic at offset `0` or
  `0x1000`, ≤ 4 MB, flash-aligned offset), catalogued by SHA-256, and applied on
  the next (re)start via a marker on the shared `firmware-store` volume. Built-ins
  `nspanel` and `micropython` are always available.
- **Serial/ESP32 log:** `docker compose logs -f esp32-emulator` — you should see
  `[nextion] Connected`, `Display detected at 921600 bps`, `[ethernet] Connected`,
  `[mqtt] Connected` and `setup() finished successfully!`.
- **Direct display:** the Nextion Viewer on `:8080` shows `/frame.png`, `/state`
  and accepts click-to-touch; the UART tap sidecar (`/debug.json` on viewer
  port + 1) is internal-only and reached by the dashboard. The viewer page
  and the `:8090` dashboard share a no-framework design (inline
  HTML/CSS/vanilla JS, dark panel bezel, auto light/dark chrome): status
  pills and touch feedback up front, diagnostics/logs demoted to collapsible
  panels. `--dashboard-url` on `run_emulator.py` controls the viewer's
  dashboard link (`auto` = same host `:8090`, `''` hides it).

## NSPanel Lovelace UI mode

The [joBr99 NSPanel Lovelace UI](https://github.com/joBr99/nspanel-lovelace-ui) (LUI) can
drive the emulated display instead of NSPanel-Easy firmware. There is no ESP32 in this
mode: a host-side **virtual Berry driver** plays the panel's Tasmota role, and the
upstream standalone manager (`ghcr.io/jobr99/nspanel-lovelace-ui`, `STANDALONE=1`) talks
to it over MQTT exactly as it would to flashed hardware. Note the shipped
`lui-release.tft` plays no part here — this emulator renders from the `.HMI` source,
and there is no physical display to flash a `.tft` onto.

Setup (the HMI is fetched, not vendored — see `displays/README.md` for the pinned
source):

```sh
cp services/lui-manager/panels.yaml.example services/lui-manager/panels.yaml
# edit panels.yaml: set a real Home Assistant long-lived access token
# (HA profile -> Security), it points at http://homeassistant:8123 + mosquitto.
docker compose -f docker-compose.yml -f docker-compose.lui.yml up -d \
    mosquitto homeassistant nextion-emulator lui-berry lui-manager
```

Then open the display at http://127.0.0.1:8080 and (optionally) the LUI web editor at
http://127.0.0.1:8099 (`admin` / `$NSPANEL_WEB_PASSWORD`, default `virtlab` — local lab
only). The overlay profile-gates `esp32-emulator`/`web-dashboard` off, because
`lui-berry` must be the sole client of the nextion UART bridge; add
`--profile esp32hw` to return to the firmware stack.

How it fits together:

- **`nspanel/lui.py` + adapter shim** — LUI's `.HMI` pages parse `55 BB`-framed
  payloads in `tmSerial` handlers that `nextion-tools` cannot run (no reparse mode /
  `u[]` buffer). `LuiShim` extracts those handlers from the loaded project and
  interprets the supported subset (`spstr`/`covx`/assignments/`vis`/`page`) against
  virtual state, emitting the plain Nextion commands the real code would produce —
  this is what makes every card render. Touch is synthesized likewise from each
  component's own down/up code, and the `event,startup,...` frame (sent on hardware
  by a spinner-timer `click` that partial-scripts bring-up drops) is emitted on the
  Berry `recmod=1` bring-up while on the boot page.
- **`services/lui-berry/`** — stdlib-only bridge: MQTT `cmnd/<panel>/CustomSend` →
  Berry `55 BB` frames → emulator UART; emulator frames →
  `tele/<panel>/RESULT {"CustomRecv": ...}`.
- **`lui-manager`** — the upstream backend, configured by
  `services/lui-manager/panels.yaml` (gitignored: it carries the HA token).

Host tests (CI runs them): `tests/test_lui_protocol.py` (wire format + bridge
helpers, no display needed) and `tests/test_lui_shim.py` (interpreter on synthetic
pages, plus the real-HMI adapter loop when `nextion-tools` and the fetched `.HMI`
are present — skipped, never faked, otherwise).

## Running without Docker (Nextion emulator only)

The display emulator also runs stand-alone on the host — handy for protocol work:

```bash
pip install -r requirements.txt        # nextion-tools[images]==0.2.0

# terminal 1: emulator + UART bridge + browser render
python3 run_emulator.py --host 127.0.0.1 --port 5000 --http 8080 \
    --hmi-path displays/hmi/nspanel_landscape.hmi --start-page ""

# terminal 2: a serial test program talking over the bridge
python3 serial_test.py 127.0.0.1 5000
```

Useful flags: `--backend auto|tools|core` (real engine vs. stand-in fallback),
`--hmi nspanel/hmi_sample.json` (stand-in HMI), `--debug-http` (UART-tap sidecar
port; default `--http + 1`). Without the `[images]` extra the protocol engine
still works, but the rendered frame endpoint returns `503`.

## Testing

Host-side checks (structural/unit/HTTP, no Docker needed) for every milestone,
plus opt-in live checks against a built stack:

```bash
for t in tests/test_milestone*.py; do python3 "$t"; done
```

GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs
the same host tests on every push and pull request — Python 3.11 and 3.12,
with `nextion-tools` installed and the real `.HMI` fetched so the
real-engine paths run instead of skipping — validates `docker-compose.yml`,
and builds the nextion, mosquitto, web-dashboard and homeassistant images.
The esp32-emulator image (an ESPHome firmware compile) is only built when
the workflow is run manually from the Actions tab.

Live checks are enabled per milestone, e.g. `M1_LIVE=1`, `M2_LIVE=1`, …,
`M6_LIVE=1 python3 tests/test_milestone6.py` (see each
[milestone README](#milestones--status) for its exact command and duration).

The Tasmota upload check (`tests/test_tasmota_upload.py`) resolves the
latest NSPanel factory image from <https://ota.tasmota.com/tasmota32/release/>,
uploads it through the dashboard (`:8090`) in a real Chromium, selects it
at flash offset `0x0`, reboots, asserts the Tasmota boot banner on the
serial log, then soaks 60 s (`TASMOTA_SOAK_S`) asserting exactly one
banner, no crash patterns, and no container restart:

> [!WARNING]
> **Stock Tasmota cannot pass the soak yet — marked expected-to-fail
> (XFAIL).** Stock Tasmota boots to its banner in QEMU, then panics in
> Wi-Fi/baseband init and reboot-loops (no Wi-Fi device in QEMU; details
> under [Known limitations](#known-limitations)). Any soak assertion
> that exact fault trips is therefore reported **XFAIL** when — and only
> when — the post-reboot segment contains precisely that signature
> (`LoadStorePIFAddrError` at `EXCVADDR 0x60033c00`, no other crash class):
> the upload/select/banner checks still must pass, and any *other* crash
> or boot loop still hard-FAILs the test. `TASMOTA_STRICT=1` turns the
> known fault back into a hard FAIL (e.g. to track a fix); `TASMOTA_SOAK_S=0`
> skips the soak entirely.

```bash
TASMOTA_ATTACH=1 python3 tests/test_tasmota_upload.py  # running stack; previous firmware restored afterwards
TASMOTA_LIVE=1 python3 tests/test_tasmota_upload.py    # isolated spawned stack (TASMOTA_BIN=<local .factory.bin> skips the download)
TASMOTA_ATTACH=1 TASMOTA_STRICT=1 python3 tests/test_tasmota_upload.py  # known QEMU-Wi-Fi fault = hard FAIL instead of XFAIL
```

## Project structure

```text
virtual-nspanel/
├── docker-compose.yml          # the whole lab
├── Dockerfile                  # nextion-emulator image (.HMI baked in)
├── run_emulator.py             # Nextion emulator + UART bridge + browser render
├── serial_test.py              # serial test program for the bridge
├── nspanel/                    # Nextion core, .HMI loader, UART bridge + tap
├── displays/
│   ├── hmi/                    # NSPanel .HMI assets (fetched, not vendored)
│   └── boot.png / home.png     # rendered frames (evidence; from upstream HMI)
├── services/
│   ├── esp32-emulator/         # QEMU launcher, eFuse/flash tooling, firmware patches
│   ├── mosquitto/              # MQTT broker
│   ├── homeassistant/          # HA image + ha_setup.py (blueprint binding)
│   └── web-dashboard/          # dashboard + device/firmware manager + diagnostics
├── tests/                      # per-milestone checks (host + opt-in live)
├── virtual-nspanel.prd         # product requirements document
├── LICENSE                     # MIT (this project's own code)
├── THIRD_PARTY_NOTICES.md      # upstream licenses (vendored blueprint, HMI, firmware)
└── README.milestone*.md        # what each milestone proved — and didn't
```

## Milestones & status

Built incrementally, each milestone measured live rather than assumed:

| Milestone | Proves | Detail |
|---|---|---|
| 0 (+0b/0c) | Nextion compatibility: HMI load/render, UART bridge, touch, timers, `.TFT` upload handshake; `nextion-tools` wired in with an honest fallback | [README.milestone0.md](README.milestone0.md) |
| 1 | Real ESP32 firmware boots in QEMU; MQTT; display UART bridged; unsupported peripherals measured | [README.milestone1.md](README.milestone1.md) |
| 2 | Real firmware ↔ real HMI end-to-end: handshake, page/component state, browser touch → firmware acts | [README.milestone2.md](README.milestone2.md) |
| 3 | Home Assistant + unmodified NSPanel-Easy blueprint drive the panel boot → home | [README.milestone3.md](README.milestone3.md) |
| 4 | Web dashboard: power, touchscreen, serial/MQTT/UART monitors, firmware upload/selection | [README.milestone4.md](README.milestone4.md) |
| 5 | Multiple independent panels: per-device containers, flash, identity (MAC/MQTT) | [README.milestone5.md](README.milestone5.md) |
| 6 | Advanced debugging: diagnostics, crash detection, compatibility report, snapshots, scenarios | [README.milestone6.md](README.milestone6.md) |
| 7 | NSPanel Lovelace UI (LUI) drivable host-side: virtual Berry bridge + `.HMI` handler shim in the adapter, upstream standalone manager on MQTT | [NSPanel Lovelace UI mode](#nspanel-lovelace-ui-mode) |

## Known limitations

Documented, not hidden:

- **Stock Tasmota images do not run in QEMU yet (soak test: expected-to-fail).**
  The NSPanel-Easy QEMU variant swaps Wi-Fi for QEMU `open_eth` Ethernet,
  and the SAR-ADC thermistor for a template sensor. Stock Wi-Fi-only
  firmware will not network here — and stock Tasmota (`tasmota32-nspanel`,
  the latest factory image from the OTA site, as exercised by
  `tests/test_tasmota_upload.py`) currently does worse: it uploads,
  selects and boots to its `Project tasmota … Version …` banner, then a
  few seconds after the `WIF:` line it panics (`Guru Meditation …
  LoadStorePIFAddrError`, `EXCVADDR 0x60033c00` — the Wi-Fi baseband
  register window; this QEMU build has no Wi-Fi device at all, verified
  via `-device help`) and reboot-loops. The test's post-banner soak
  assertions are marked **XFAIL** for exactly that signature — see
  [Testing](#testing); `TASMOTA_STRICT=1` makes it a hard FAIL again.

  **What would be needed to run stock Tasmota in QEMU (and pass the soak
  without XFAIL):**

  - **A QEMU that models or stubs the Wi-Fi baseband window.** E.g.
    build Espressif's QEMU fork from source in
    `services/esp32-emulator/Dockerfile` with a patch to
    `hw/xtensa/esp32.c` adding a device covering at least the faulting
    `0x60033c00` — via `create_unimplemented_device()` (already used
    there for DPORT) or, preferably, a RAM-backed region so writes
    stick — then iterate live, since the `esp_wifi` driver may poll
    status bits that have to be satisfied eventually. The same applies
    if a future upstream prebuilt tarball ships Wi-Fi emulation: then
    only the `QEMU_TARBALL`/`QEMU_SHA256` pins in that Dockerfile move.
  - **Or upstream Tasmota/ESP-IDF treating `esp_wifi` init failure as
    non-fatal** (log it and continue headless) — a future OTA release
    would then pass the unchanged test.
  - **Not stock (workarounds, hence not what the test measures):** a
    custom Tasmota build without Wi-Fi, or getting `WifiConfig 0`
    (disable Wi-Fi Manager, settings persist) applied via the serial
    console / pre-seeded settings before the first `WIF:` init a few
    seconds after the banner — needs serial-input plumbing in the
    ESP32 launcher and is timing/version-brittle.
- **HMI scripts run partially for the real `.HMI`** (~145 events use
  instructions `nextion-tools` can't run). The adapter drops only the
  unsupported lines/blocks (299 on the shipped HMI), skips 1 irretrievably
  broken event, and shims `Program.s` globals — so supported events,
  including browser-click page navigation, do run. `scripts=False` is now
  only a reported last-resort fallback if partial bring-up still fails, and
  the small `report_display`/0x66 page-report shims cover the boot path.
- **Relays are firmware-state only** — visible via MQTT/HA, but there is
  no electrical load in QEMU. The two hardware buttons below the display
  *are* modelled: hold the bezel buttons (or `z`/`x`) and their level is
  published on `<device>/hw_buttons/<left|right>/set`; the QEMU firmware
  variant substitutes MQTT-driven template binary_sensors for the
  GPIO14/GPIO27 pins (QEMU's ESP32 GPIO has no external input), so the
  upstream short/long/double-click logic runs unchanged.
- **`.TFT` files are not executed** — the upload protocol/acknowledgements are
  simulated; the `.HMI` project is the display definition.
- **Multi-panel names ≤ 11 chars** for the built-in firmware (in-place identity
  rename); longer names work for MicroPython/custom firmware.
- **Dashboard ↔ Docker socket:** the dashboard mounts `docker.sock`, which is
  root-equivalent on the host. Publish it on localhost only, and optionally set
  `DASHBOARD_TOKEN` to require a token for every page/API request.

## Configuration

Selected variables (see `docker-compose.yml` and the service sources for all):

| Variable | Where | Purpose |
|---|---|---|
| `ESP32_FIRMWARE` | esp32-emulator | `nspanel` (default), `micropython`, or `custom` via dashboard marker |
| `NEXTION_TCP` | esp32-emulator | UART bridge endpoint, e.g. `nextion-emulator:5000` |
| `MQTT_BROKER_IP` | esp32 image build arg | Broker IP baked into firmware (default `172.30.0.10`, mosquitto's lab IP) |
| `DASHBOARD_TOKEN` | web-dashboard | If set, require Bearer/cookie token for the dashboard |
| `HA_TOKEN` | `ha_setup.py` | Long-lived HA token for an existing Home Assistant |
| `LAB_NETWORK` / `FIRMWARE_VOLUME` | web-dashboard | Overrides for created-panel discovery |

> [!NOTE]
> If the `172.30.0.0/24` lab subnet clashes with your host network, change it in
> `docker-compose.yml` **and** the `MQTT_BROKER_IP` build arg, then rebuild the
> esp32-emulator image.

## Documentation

- [`virtual-nspanel.prd`](virtual-nspanel.prd) — product requirements (stages, DISP-01…10, definition of done)
- [`README.milestone0.md`](README.milestone0.md) … [`README.milestone6.md`](README.milestone6.md) — measured results and honest gaps per milestone
- [`displays/README.md`](displays/README.md) — where the `.HMI`/`.TFT` assets come from

## Acknowledgements

This lab stands on upstream work it does not reimplement: Espressif's
[QEMU fork](https://github.com/espressif/qemu), [nextion-tools](https://github.com/jamesmulcahy/nextion-tools),
[NSPanel-Easy](https://github.com/edwardtfn/NSPanel-Easy) (firmware, blueprint and
display assets), [ESPHome](https://esphome.io/), [Home Assistant](https://www.home-assistant.io/)
and [Mosquitto](https://mosquitto.org/). Target hardware: Sonoff NSPanel (ESP32 +
Nextion NX4832F035, 480 × 320).

The NSPanel-Easy blueprint under `services/homeassistant/config/blueprints/` is a
verbatim copy of upstream (v2026.12.0), and the `displays/*.png` screenshots are
rendered from the upstream HMI — see [Licensing](#license) below. All other
upstream firmware/display assets are fetched at build time, not vendored (no
`.bin`/`.HMI`/`.TFT` binaries are tracked in this repository).

## License

This project's own code and documentation are licensed under the MIT License —
see [`LICENSE`](LICENSE).

Third-party material is **not** covered by that license. In particular, the
vendored [NSPanel-Easy](https://github.com/edwardtfn/NSPanel-Easy) blueprint
(unmodified) and the HMI-derived screenshots, plus the `.HMI` and firmware
fetched/compiled at build time (NSPanel-Easy, MicroPython, Espressif QEMU),
remain under their upstream licenses (MIT for NSPanel-Easy by Edward Firmo,
with the full text reproduced there). See
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) for the itemised list and
license texts.
