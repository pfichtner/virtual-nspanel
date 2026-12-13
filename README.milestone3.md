# Milestone 3 — Home Assistant integration (PRD Stage 5)

Milestone 2 left the panel booting in QEMU, talking Nextion to the real HMI
and MQTT to the broker — but stuck on its boot page: Home Assistant had no
connection to it (`[W][api:552]: Home Assistant event dropped; no client
connected`). This milestone connects a real, unmodified Home Assistant to the
virtual panel, with the unmodified upstream NSPanel-Easy blueprint (the
"existing NSPanel backend") answering the panel's boot events, so the panel
receives its settings and leaves the boot page for `home`.

## What this proves

| PRD Stage 5 | Status here |
|---|---|
| Connect to an existing MQTT broker | ✅ panel → lab mosquitto (M1/M2); HA's MQTT integration also points at the same broker (`services/homeassistant/config/configuration.yaml`) |
| Device-specific MQTT identity / availability | ✅ `nspanel-emu/status online`, discovery (M1) |
| HA can communicate with the virtual panel | ✅ HA's own `esphome` config flow adds the panel; firmware logs the state-subscribed API connection |
| Existing NSPanel backend controls it, unmodified | ✅ upstream blueprint v2026.12.0 (pinned, sha256 in `tests/test_milestone3.py`) as an HA automation, bound to the panel device |
| Commands reach the firmware | ✅ blueprint settings push (ESPHome user actions) + HA `switch.turn_on` on the panel's Relay 1 entity |
| Firmware responses reach HA | ✅ blueprint settings complete in firmware log; panel's Current Page sensor reads `home` in HA; `current_page=home` on MQTT |
| Multiple virtual devices | ➖ Stage 7 (the 6053 hostfwd is per-panel; see shortcut below) |

## The one networking fact that made this work

QEMU user-net (slirp) guests are **unreachable inbound** from the lab
network, and Home Assistant dials the panel (ESPHome API, TCP 6053). The
panel's NIC now forwards that port out of slirp:

```
-nic user,model=open_eth,hostfwd=tcp::6053-10.0.2.15:6053
```

(`services/esp32-emulator/run.sh`.) HA therefore reaches the panel at
`esp32-emulator:6053` on the lab network, and Compose also publishes 6053
on the host so an *existing* host HA can dial `127.0.0.1:6053` instead.
`shortcut: fixed guest IP/port forwarding, upgrade to env-driven
hostfwd (ESP32_FIRMWARE still selects one hardcoded variant) when a
second panel needs its own API port (Stage 7).`

## Files

```
services/esp32-emulator/run.sh        + hostfwd=tcp::6053-10.0.2.15:6053
services/homeassistant/
  Dockerfile                          stock HA 2026.12.1 + baked config skeleton
  config/configuration.yaml           minimal HA: MQTT->mosquitto, automation include
  config/automations.yaml             disabled placeholder; ha_setup.py replaces it
  config/blueprints/automation/edwardtfn/nspanel_easy_blueprint.yaml
                                      unmodified upstream blueprint v2026.12.0
  ha_setup.py                         onboard/login -> esphome config flow ->
                                      device registry -> write automation ->
                                      automation.reload (stdlib only)
docker-compose.yml                    + homeassistant service, esp32 publishes 6053
tests/test_milestone3.py              structural + opt-in live (full stack)
```

## Run it

```
python3 tests/test_milestone3.py                 # structural, host-only

docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator
docker build -t virtual-nspanel/nextion-emulator .
docker build -t virtual-nspanel/mosquitto services/mosquitto
docker build -t virtual-nspanel/homeassistant services/homeassistant
M3_LIVE=1 python3 tests/test_milestone3.py       # live HA<->panel (~10 min)

# or the Compose stack:
docker compose up -d --build
python3 services/homeassistant/ha_setup.py \
    --host esp32-emulator \
    --config-dir services/homeassistant/config
docker compose logs -f esp32-emulator            # API connected, Blueprint settings complete
open http://127.0.0.1:8123                       # HA (user: lab / virtual-nspanel)
open http://127.0.0.1:8080                       # panel screen, now on home
```

For an existing HA: set `HA_TOKEN` to a long-lived access token and point
`--host` at wherever the panel's 6053 is published (host: `127.0.0.1`),
writing the automation with `--container <ha>` or `--config-dir <its
config dir>`; `ha_setup.py` then skips onboarding/login.

## Bugs found by measuring (fixed here)

1. **HA 2026.x API changes**: the REST device-registry list is
   websocket-only (404), `/auth/providers` wraps its list in a dict, and
   MQTT broker config left YAML entirely. `ha_setup.py` resolves the
   device id via the template API (`device_id(...)`), unwraps providers,
   and adds the broker through the MQTT config flow.
2. **Automatic TFT upload wedges the panel** (see variant note above):
   measured 13 MB upload starting ~65 s after setup, HA hello timeouts,
   firmware restart after the failed attempt. Disabled in the QEMU
   variant (`upload_tft_automatically: false`).
3. **Boot → home blocked by the scripts-off display**: the TFT version is
   reported by the HMI's `report_display` macro; with scripts off it never
   arrives, `version_tft` stays empty, and the firmware's `wakeup()`
   early-returns ("TFT version invalid") — the panel sat on `boot`
   forever despite API + blueprint settings complete. The adapter now
   answers `call report_display` with byte-exact frames transcribed from
   the macro in the shipped HMI (display_mode=1 EU, hard_coded_mode=1,
   magic_flag=1, status_page_pinned=0, tft_version=2026.12.0), gated on
   the scripts-off fallback. Wire-format trap measured live: `prints
   <intvar>` sends a 4-byte little-endian int — the first shim revision
   sent ASCII digits plus an extra NUL and ESPHome dropped every frame
   ("Bad sensor data (0x91)", panel still on `boot`).
   `shortcut: constants for the shipped HMI,
   upgrade to reading them from the loaded Project if another HMI is run
   with scripts off`.

## What this does NOT yet guarantee

- **Blueprint inputs are all defaults.** The automation binds only the
  required device input; no custom entities/pages are configured, so the
  home page has no pills/buttons beyond the built-ins.
- **One panel.** Hostfwd port and HA device binding are single-panel;
  Stage 7 (multi-device) needs per-device ports/identities.
- **Relay/GPIO electrical effect** remains setup-verified only (Stage 3,
  as since M1): HA toggling Relay 1 changes firmware state, which no
  electrical load can observe in QEMU.
- **HA itself is the stock container image**, freshly onboarded for the
  lab; an existing HA is supported via `HA_TOKEN` (manual, not live-tested
  here).
- **HMI scripts remain off** (M2): the `report_display` shim covers the one
  macro the boot path needs; Program.s globals (`brightness=`, `api=`, …)
  and `call theme_apply` etc. still do not run, as before.
- Wi-Fi is still the documented Ethernet substitute (M1), so HA discovery
  of the panel is by explicit host:port in the config flow, not mDNS.
