# Milestone 4 — Web management dashboard (PRD Stage 6, + Stage 2 firmware)

Milestone 3 left a panel that Home Assistant drives — but a developer still
had to manage it with bare `docker compose` / `docker logs` commands. This
milestone adds the management plane (PRD Stage 6): one stdlib-only web
service (`services/web-dashboard/dashboard.py`, no new Python dependencies,
same constraint as `run_emulator.py`/`ha_setup.py`) that merges the PRD's
`device-manager` and `web-dashboard` services for the single panel. It also
carries Stage 2's user-facing half — firmware upload/catalogue/selection —
because the dashboard's "upload firmware, select firmware" rows need it.

## What this proves

| PRD | Requirement | Status here |
|---|---|---|
| Stage 6 | Dashboard: name/status/firmware/network/MQTT/display/relays | ✅ `/api/status` + page chips: containers (Docker API), selected firmware, MQTT availability/`current_page`, relay states from MQTT (`<prefix>/switch/*/state`), display page from the Viewer |
| Stage 6 | Start/stop/reboot/reset without Docker by hand | ✅ Docker Engine API over the mounted socket: start/stop = esp32+nextion, reboot = esp32, reset = both restarted |
| Stage 6 | Virtual touchscreen in the dashboard | ✅ proxied Viewer: `/display/frame.png` poll + pointer→`/display/touch` (`down`/`move`/`up`, scaled 480×320); the same Viewer also stays on :8080 |
| Stage 6 | ESP32 serial console | ✅ `/api/serial?service=esp32-emulator` (Docker logs API, demultiplexed) |
| Stage 6 | UART traffic monitor | ✅ Viewer's recent-command list (`display.uart_recent`, from `/state`) |
| Stage 6 | MQTT traffic monitor | ✅ built-in minimal MQTT 3.1.1 subscriber (`<prefix>/#`), recent-message ring + values; no paho dependency |
| Stage 6 | Hardware event log | ✅ touches proxied through the dashboard + relay changes observed on MQTT |
| Stage 6 | Emulator log | ✅ `/api/serial?service=nextion-emulator` (same logs endpoint) |
| Stage 2 | Upload, store, catalogue firmware | ✅ multipart upload → content-addressed `<sha256>.bin` + `catalog.json` (name/size/date/sha256/type/flash address/architecture); invalid (no `0xE9` magic at 0 or 0x1000), empty, oversize (>4 MB) and unaligned/out-of-flash offsets rejected with 400 |
| Stage 2 | Select firmware per device; replacement boots | ✅ selection is a `selected.env` marker on the shared `firmware-store` volume; `esp32-emulator/run.sh` reads it on every (re)start (partial images are padded into a 4 MB flash at their offset; whole-flash images used as-is). Live-proven: select the uploaded MicroPython flash → reboot via the dashboard → QEMU boots MicroPython |
| §6.2 | Management interface authentication | ➖ optional: `DASHBOARD_TOKEN` gates every request (Bearer or `/login` cookie); unset (default) = open, publish on localhost only |

## Files

```
services/web-dashboard/
  dashboard.py               FirmwareStore / DockerClient (unix-socket API) /
                             MQTT subscriber / HTTP UI+API, stdlib only
  Dockerfile                 python:3.12-slim + dashboard.py
services/esp32-emulator/run.sh
                             + selected.env marker (ESP32_FIRMWARE= / FILE= /
                             OFFSET=), `custom` variant (= NSPanel eFuse+NIC
                             args), padded-flash build for partial uploads.
                             No marker -> previous ESP32_FIRMWARE behaviour.
docker-compose.yml           + web-dashboard (:8090, docker.sock, firmware-store),
                             esp32 mounts firmware-store writable at /firmware
                             (measured: QEMU opens flash rw for otadata/NVS,
                             a read-only mount kills the boot)
tests/test_milestone4.py     units + structure + host-HTTP (stub Viewer) +
                             opt-in live firmware swap
```

## Run it

```
python3 tests/test_milestone4.py                 # structural/unit/HTTP, host-only

docker build -t virtual-nspanel/web-dashboard services/web-dashboard
docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator
docker build -t virtual-nspanel/nextion-emulator .
docker build -t virtual-nspanel/mosquitto services/mosquitto
M4_LIVE=1 python3 tests/test_milestone4.py       # live upload+select+reboot (~3 min)

# or the Compose stack:
docker compose up -d --build
open http://127.0.0.1:8090                       # dashboard
# (then the Milestone 3 ha_setup.py step as before)
```

## What this does NOT yet guarantee

- **One panel.** Create/delete/duplicate devices and per-device
  containers/ports/identities are Stage 7, not faked here: the dashboard's
  registry is the single `nspanel-emu` device (env-configurable prefix), and
  its selection marker / MQTT prefix / container names are all single-device.
  `shortcut: one hardcoded device, upgrade to a device registry +
  per-device marker/volume when Stage 7 gives each panel its own containers`.
  (Superseded by Milestone 5 / Stage 7, README.milestone5.md: registry,
  per-device containers/markers/flash, and per-device firmware identity.)
- **Docker socket = host root.** The dashboard container can control any
  container on the host. That is the lab's existing trust level (you already
  run these containers), and `DASHBOARD_TOKEN` gates the HTTP side, but this
  is not a multi-tenant control plane. Containers are found by Compose
  service label, or by `ESP32_CONTAINER`/`NEXTION_CONTAINER` names under
  plain `docker run` (what the live test uses).
- **Relay/button actuation is still read-only here.** Relay *state* is shown
  from MQTT, but relays are switched by HA/firmware (Stage 3 caveat since
  M1: no electrical load exists in QEMU), and physical-button GPIO injection
  into QEMU is not modelled — the dashboard's touch path is the display,
  which is real end-to-end (M2).
  (Superseded for buttons: the two hardware buttons below the display are
  now modelled — bezel buttons publish ON/OFF on
  `<device>/hw_buttons/<left|right>/set` and the QEMU firmware variant's
  template binary_sensors substitute the GPIO14/GPIO27 pins. See README.md
  "Known limitations" and tests/test_hw_buttons.py.)
- **Uploaded firmware gets NSPanel hardware args.** `custom` boots with the
  eFuse + `open_eth` + 6053 hostfwd set (the target device is an NSPanel);
  no Wi-Fi radio exists in QEMU (M1), so a Wi-Fi-only stock firmware still
  will not network. App-bin staging offsets are honoured, but a firmware
  built for a different partition layout than the image it lands in is the
  user's error to make — validation covers magic/size/offset only.
- **Custom-firmware flash persistence is per-shape.** A whole-flash upload
  boots in place on the volume, so guest writes (otadata/NVS/settings)
  persist across restarts exactly like the built-ins — and re-uploading the
  same image restores it pristine. A partial upload is padded into a scratch
  `/tmp` flash at each start, so its writes do not survive a container
  restart. `shortcut: per-boot padded image, upgrade to a persisted padded
  boot copy on the volume if partial-upload persistence is needed`.
- **Selection applies on (re)start.** The marker is read by `run.sh` at
  container start; the dashboard's Reboot button is the apply step. Built-in
  firmware metadata (size/sha) is not listed — those images are baked into
  the esp32 image, not present in the dashboard container.
