# Milestone 1 — ESP32 emulator: real firmware in QEMU (Phases 1–4)

Milestone 0 proved the *display* side. This proves the *firmware runs*: a real
classic-ESP32 firmware boots in QEMU inside Docker (PRD Stage 1 / §10.2, the
"main technical feasibility checkpoint"), talks to a real MQTT broker, and its
Nextion display UART is bridged to the Milestone 0 `nextion-emulator`.

## Finding first: the gating emulator question is resolved

The plan assumed classic ESP32 might be unsupported everywhere except bleeding
third-party forks. Verified here instead:

- Mainline apt QEMU (`qemu-system-xtensa` 8.2.2) has **no** `esp32` machine.
- Espressif's official QEMU fork (**esp-develop 9.2.2**, prebuilt xtensa
  release) **does** implement the classic ESP32: `-machine esp32`, with the
  `esp32-v3-rom.bin` ROMs shipped in `pc-bios`. (The "C3/S3/C6 only" limit in
  the plan is about the separate `esp-emulator` project, not `espressif/qemu`.)
- No source build and no fork needed for the emulator: the Dockerfile downloads
  the pinned release tarball (SHA-256 verified) and runs it. (The NSPanel
  firmware *is* compiled in-image, Phase 2 below.)

## What this proves

| PRD §10.2 criterion | Status |
|---|---|
| 1. Start ESP-EMU in Docker | ✅ `services/esp32-emulator` image/compose service |
| 2. Load a real ESP32 firmware image | ✅ two 4 MB flash images: MicroPython (Phase 1 default) and NSPanel-Easy v2026.12.0 QEMU variant compiled in-image (Phase 2) |
| 3. Boot the firmware | ✅ ROM → 2nd-stage bootloader → app, both firmwares (logs below) |
| 4. Capture serial output | ✅ UART0 on container stdio (`docker logs`); UART1 bridged as TCP (Phase 4) |
| — Device survives restart (Stage 1) | ✅ `docker restart` boots the firmware a second time |
| 5. Wi-Fi functionality | ⚠️ **Wi-Fi radio is not emulated by QEMU** — stock firmware asserts/reboots at Wi-Fi start (see criterion 7). Verified substitute: QEMU `open_eth` Ethernet (DHCP → 10.0.2.15) |
| 6. MQTT connectivity | ✅ `[mqtt] Connected`, HA discovery + `nspanel-emu/status online` republished by a subscriber |
| 7. Unsupported peripherals | ✅ measured, table below |

Measured NSPanel boot excerpt (`docker compose logs esp32-emulator`):

```
I (515) boot: chip revision: v3.0
[I][nextion:135]: Connected
[D][nspanel.hw.uart:250]: Display detected at 921600 bps
[I][ethernet:154]: Connected
[C][ethernet:1020]:   IP Address: 10.0.2.15
[I][mqtt:463]: Connected
[C][psram:020]:   Size: 4096 KB
[I][app:130]: setup() finished successfully!
```

And a broker subscriber sees, within ~30 s of boot:

```
nspanel-emu/status online
homeassistant/sensor/nspanel-emu/version_-_firmware/config {"name":"Version - Firmware",...}
esphome/discover/nspanel-emu {"ip":"10.0.2.15",...,"mac":"246f28000001","network":"ethernet",...}
```

## Criterion 7: unsupported-peripheral findings (all measured in QEMU)

| Peripheral | QEMU behaviour | Handling in this deliverable |
|---|---|---|
| Wi-Fi radio | Not emulated. Stock NSPanel-Easy prebuilt boots to `setup()` then asserts at `[wifi] Starting` → reboot loop | QEMU variant swaps `wifi:` → `ethernet: type: OPENETH` (`-nic user,model=open_eth`); ESPHome's documented QEMU path |
| SAR ADC (NTC thermistor) | Conversion-done bit never sets: `adc_oneshot_hal_convert()` spins forever in `loop()` (PC-sampled), starving everything after `setup()` | Variant replaces the `platform: adc` source with a `template` sensor (fixed 1.65 V); resistance/NTC math downstream unchanged |
| PSRAM (SPI, GPIO5/18) | Works with `-m 4M`: "PSRAM Available: YES, 4096 KB". Without it: ID-read error, firmware continues without PSRAM | `-m 4M` in `run.sh` |
| eFuse / MAC address | Empty eFuse reads chip v0.0 → bootloader rejects ("Required >= v3.0"); no MAC → "Failed to read a valid MAC address" | Shipped 124 B eFuse image (`efuse.py`): Espressif ECO3 layout (chip v3.0) + custom MAC `24:6f:28:00:00:01` burnt via `espefuse.py` |
| Nextion display UART | QEMU serial #2 = ESP32 UART1 (GPIO16/17, 921600 baud scan). Bytes flow both ways | `-chardev socket,...,reconnect=5` → `nextion-emulator:5000` (Phase 4); firmware logs "Display detected at 921600 bps" |
| GPIO relays/buttons, LEDC buzzer | Components initialise and the loop runs for minutes without blocking; no electrical effect to assert against | Setup-only verified (not electrically tested) |
| I2C | NSPanel-Easy core config uses no I2C | Nothing to emulate |
| Bluetooth | Proxy addon not in the variant packages | Not tested |

## Topology (Compose)

```
esp32-emulator (QEMU) ──UART0──> docker logs
        │  UART1 (TCP client, reconnect=5)
        ├──────────────────────> nextion-emulator:5000   (lab network, DNS name)
        │  open_eth, slirp NAT ──> mosquitto:1883        (lab network, fixed 172.30.0.10)
        └── guest IP 10.0.2.15 (slirp DHCP inside QEMU user-net)
```

The broker IP is a build-time firmware constant (`MQTT_BROKER_IP`,
default `172.30.0.10` = mosquitto's pinned address on the `lab` subnet
`172.30.0.0/24`). If that subnet clashes on your host, change it in
`docker-compose.yml` (both places) and rebuild the esp32 image.

## Files

```
services/esp32-emulator/
  Dockerfile        stages: QEMU tarball (+MicroPython flash +efuse),
                    ESPHome compile of the NSPanel-Easy QEMU variant,
                    ubuntu runtime (tini PID 1, ENTRYPOINT run.sh)
  run.sh            env-driven QEMU launch: ESP32_FIRMWARE selects
                    flash/eFuse/NIC; NEXTION_TCP=host:port bridges UART1
  merge_flash.py    MicroPython combined image (sha256) -> 4 MB @0x1000
  efuse.py          124 B ECO3 eFuse image with custom MAC burnt
  firmware/qemu/
    fetch_nspanel.py        downloads NSPanel-Easy v2026.12.0 tarball (sha256)
    patch_qemu_variant.py   wifi->OPENETH, ADC->template (exact anchors, fails loud)
    nspanel_esphome_qemu.yaml  variant main config (MQTT broker substitution)
services/mosquitto/mosquitto.conf   listener 0.0.0.0 (image default loopback-only drops forwarded clients)
docker-compose.yml  + mosquitto, lab network, esp32 env (ESP32_FIRMWARE=nspanel, NEXTION_TCP=nextion-emulator:5000)
tests/
  test_milestone1.py  43 structural (incl. patcher unit test) + opt-in live checks
```

## Run it

```
# self-check, host-side: structural only (no Docker/network needed)
python3 tests/test_milestone1.py            # 43/43

# build + boot via Compose (NSPanel firmware + display + broker):
docker compose up -d --build
docker compose logs -f esp32-emulator       # boot log, [mqtt] Connected, ...
docker compose down

# or plain Docker, Phase 1 firmware (MicroPython, serial REPL on stdio):
docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator
docker run -d -i --name esp32emu virtual-nspanel/esp32-emulator
docker logs -f esp32emu
docker restart esp32emu                     # firmware reboots; flash persists
docker rm -f esp32emu

# live checks against the built image (~1 min / ~3 min):
M1_LIVE=1 python3 tests/test_milestone1.py              # 47/47: boot + restart
M1_LIVE_NSPANEL=1 python3 tests/test_milestone1.py      # topology: setup/ethernet/
                                                        # mqtt/display/psram/status
```

Notes: serial needs an open stdin (`docker run -i`, compose `stdin_open: true`)
— QEMU's stdio chardev exits on stdin EOF. The image build compiles firmware
with ESPHome; expect ~3 GB transient disk for the IDF toolchain layer and
several minutes. Flash persistence is container-layer only (per-device named
volumes belong with the Stage 2/7 device model).

## What this does NOT yet guarantee

- **Phase 1 firmware is still prebuilt MicroPython**, not an esp-idf
  hello_world: `shortcut: prebuilt firmware instead of an in-Docker esp-idf
  build, the espressif/idf image is ~3.7 GB and this host had ~1.5 GB free so
  that build could not be run/verified here`. Upgrade path: espressif/idf
  hello_world + `esptool merge_bin --fill-flash-size 4MB @flash_args`. (The
  NSPanel stage already compiles real firmware in-Docker via ESPHome/IDF.)
- **Wi-Fi itself remains unemulated** — criterion 5 is met by the documented
  Ethernet substitute, not by a radio. A future step could try the
  Ebiroll/calib QEMU fork's Wi-Fi models if that ever becomes necessary.
- **The display conversation is verified to detection + steady state**, with
  the Milestone 0 stand-in HMI on `nextion-emulator:5000` in tests; the full
  landscape HMI page flow is Milestone 0/2 territory, not re-proven here.
- **GPIO/LEDC are setup-verified only** (see criterion 7 table).
- The watchdog global (`driver=timer.esp32.timg,property=wdt_disable`) is the
  documented Espressif QEMU option; with it, a genuinely wedged firmware
  would spin instead of watchdog-resetting (observed during development when
  diagnosing the ADC stall).
