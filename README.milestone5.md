# Milestone 5 — Multiple virtual devices (PRD Stage 7)

Milestone 4 left a dashboard managing exactly one panel: the registry was a
single hardcoded device, the firmware marker (`selected.env`), the MQTT
prefix, the container names and the baked-in firmware identity were all
singletons. This milestone makes panels independent and creatable from the
dashboard: one stdlib-only device registry (`devices.json` on the firmware
volume), per-device esp32+nextion container pairs created through the Docker
API, per-device firmware markers/ports/flash, and — the part that makes it
real — a per-device firmware identity.

## The identity problem (the actual blocker)

Two panels booting the shipped flash image both claim `nspanel-emu`: same
MQTT topics (`nspanel-emu/status`, discovery), same ESPHome API name, same
eFuse MAC `24:6f:28:00:00:01`. Nothing in the lab network, MQTT or Home
Assistant can tell them apart. Recompiling the NSPanel-Easy firmware per
device (`esphome -s device_name <name>`) is the proper fix but takes minutes
and a full build tree *per panel*.

Measured shortcut, taken here: at a created device's first boot, `run.sh`
copies the template flash to `flash-<device>.bin` on the shared volume and
`services/esp32-emulator/patch_identity.py` renames the baked-in device name
in that copy. The name lives in C strings in the app image (standalone, and
inside baked topics like `nspanel-emu/status`); a same-or-shorter name is
written back at the same footprint, NUL-padded at the string end, then the
ESP32 app-image trailer is recomputed — pad/alignment checksum byte
(`0xEF` XOR segment data) and the SHA-256 segment after it. Both were
measured: patching without them boots into a "No factory image" loop, and a
naive shorter-string replace shifts every following byte and corrupts the
segment table. The patcher verifies the partition table, segment layout,
checksum and SHA-256 *before* touching anything and refuses otherwise. It
also writes a per-device eFuse image (own MAC `24:6f:28:00:00:<seed>`, CRC-8
0x31 recomputed; the algorithm reproduces the shipped image's CRC
byte-exactly), so panels are distinct hardware to `ha_setup.py`/HA too.

`shortcut: in-place rename for the shipped builtin firmware only (device
name <= 11 chars); upgrade to a per-device ESPHome compile when panels need
longer names or other firmwares need renaming. Custom/uploaded firmware
carries its own identity and is never renamed.`

## What this proves

| PRD Stage 7 | Status here |
|---|---|
| Multiple panels run simultaneously | ✅ dashboard `New panel` (or `POST /api/devices`) creates a labelled esp32+nextion pair on the lab network; live test runs a manual `nspanel-02` and a dashboard-created `nspanel-03` at once |
| Independent flash | ✅ `flash-<device>.bin` per device on the firmware volume: guest writes persist per device and survive container recreation (delete+create starts from the device's own flash, not the template) |
| Independent firmware image | ✅ per-device `selected-<device>.env` markers (`SELECTED_ENV` in run.sh); select/upload per device in the dashboard |
| Independent MQTT identity | ✅ `nspanel-02/status online` and `nspanel-03/status online` side by side on the same broker (live); no `nspanel-emu` collision |
| Independent network config | ✅ per-device host ports allocated from the registry (API 6054…, viewer 8081…, UART 5001…); in-lab DNS by container name; HA dials `<esp32-container>:6053` or the published host port |
| Own display state | ✅ own nextion container + viewer per device; dashboard display/touch/serial/status all take `?device=` / a `device` field |
| Own GPIO state | ✅ relays/buttons live in each QEMU panel (Stage 3 caveat unchanged: firmware-visible state, no electrical load) |
| Own logs | ✅ per-device serial/UART (device-scoped `/api/serial`, viewer `/state`) |
| Same broker for all | ✅ all panels keep the firmware-baked broker IP; the dashboard subscriber now listens on `#` and splits state by topic prefix |

Home Assistant: `ha_setup.py --device-name nspanel-02 --host <esp32-container>
--port 6053` binds a second, separate blueprint automation
(`nspanel_easy_virtual_nspanel_02`) without disturbing the primary panel's;
`automations.yaml` entries merge instead of overwrite. Not live-run here
(the M3 live stack covers one panel end-to-end); the merge/identity logic is
unit-tested.

## Files

```
services/esp32-emulator/
  patch_identity.py              rename + trailer recompute + per-device eFuse (self-verifying)
  efuse.py                       + mac_crc() and make_efuse(mac) (default unchanged)
  run.sh                         SELECTED_ENV; DEVICE_ID/DEVICE_NAME/DEVICE_MAC_SEED
                                 per-device flash copy + rename at first boot
  Dockerfile                     runtime + python3, COPY patch_identity.py efuse.py
services/web-dashboard/dashboard.py
                                 DeviceRegistry (devices.json), create/duplicate/delete
                                 via Docker API, per-device status/power/serial/display/
                                 firmware/MQTT, device selector UI; legacy single-panel
                                 API/defaults unchanged (Milestone 4 tests still pass)
services/homeassistant/ha_setup.py
                                 --device-name; per-panel automation identity; merge
docker-compose.yml               web-dashboard gets ESP32_IMAGE/NEXTION_IMAGE
tests/test_milestone5.py         patcher units (synthetic image + refusals), registry/
                                 FakeDocker units, host HTTP (2 stub viewers), ha_setup
                                 helpers, opt-in live two-panel run
```

## Run it

```
python3 tests/test_milestone5.py                 # host checks only
docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator
docker build -t virtual-nspanel/nextion-emulator .
docker build -t virtual-nspanel/mosquitto services/mosquitto
docker build -t virtual-nspanel/web-dashboard services/web-dashboard
M5_LIVE=1 python3 tests/test_milestone5.py       # live two panels (~5 min)

docker compose up -d --build
open http://127.0.0.1:8090                       # "New panel" adds nspanel-02, ...
```

## What this does NOT yet guarantee

- **Builtin panels are capped at 11-char names** (`nspanel-02`-style; the
  auto-namer uses exactly those). Longer names work for MicroPython/custom
  firmware (no rename needed) and are refused for builtin `nspanel` with an
  explanation. See the shortcut above.
- **Duplicate = same firmware/config, fresh identity and fresh flash.** The
  source panel's mutated flash/NVS is not cloned (the template flash is
  copied and renamed instead). Deleting a device deletes its flash/eFuse/
  marker files too — that is the point of delete, and it is irreversible.
- **The primary panel is Compose-managed.** It is seeded as the legacy
  device (legacy marker `selected.env`, legacy containers found by service
  label): the dashboard can power/firmware/display it per-device-ly like
  any other, but create/delete of *it* is refused — stop the stack with
  Compose instead. Its identity stays `nspanel-emu` unless you also give
  the Compose esp32 service `DEVICE_ID`/`DEVICE_NAME` (not set by default).
- **Panel creation needs Docker discovery:** the dashboard infers the lab
  network and firmware volume from its own container inspect
  (`LAB_NETWORK`/`FIRMWARE_VOLUME` env override). Under plain
  `docker run`, mount the socket + volume as in the live test.
- **HA binding for extra panels is scripted, not dashboard-driven:** run
  `ha_setup.py --device-name <id> --host <esp32-container-or-hostport>`
  once per extra panel (see above). MicroPython/custom panels have no
  ESPHome API/HMI boot flow to bind.
- Stage 8 (advanced debugging/compatibility) remains future work.
