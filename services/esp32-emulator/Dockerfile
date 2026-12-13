# ESP32 emulator (Milestone 1): a real classic-ESP32 firmware executing in
# QEMU inside Docker, serial captured on stdio.
#
# Emulator: Espressif's official QEMU fork (esp-develop), prebuilt xtensa
# release tarball. Its `-machine esp32` DOES cover the classic ESP32
# (pc-bios esp32-v3-rom.bin ships in the tarball) -- verified in this env.
# Mainline apt QEMU has no esp32 machine; that is what the fork is for.
#
# Two firmwares ship in the image (select with ESP32_FIRMWARE, see run.sh):
#   micropython  Phase 1 pipeline proof: prebuilt MicroPython combined
#                image merged to 4 MB (fetch via merge_flash.py).
#   nspanel      Phase 2-4: NSPanel-Easy v2026.12.0, QEMU variant
#                (firmware/qemu/: wifi -> OPENETH Ethernet, ADC NTC ->
#                template sensor, MQTT to the lab broker), compiled here
#                with ESPHome and placed at flash offset 0 (ESPHome
#                factory image already contains bootloader+partitions).
#
# shortcut: the Phase 1 firmware is still the prebuilt MicroPython image
# rather than an in-Docker esp-idf hello_world. The espressif/idf image is
# ~3.7 GB and this host's disk is nearly full, so that build could not be
# run or verified here. Upgrade path: replace the micropython step with an
# espressif/idf hello_world build and `esptool.py --chip esp32 merge_bin
# --fill-flash-size 4MB -o flash.bin @flash_args` (still 4 MB, -machine esp32).
# The nspanel stage already compiles real firmware in-Docker (ESPHome/IDF).
ARG ESPHOME_VERSION=2026.11.2

# --- stage 1: QEMU tarball, MicroPython flash, eFuse image ---
FROM python:3.12-slim AS assets
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl xz-utils \
    && rm -rf /var/lib/apt/lists/*
ARG QEMU_TARBALL=https://github.com/espressif/qemu/releases/download/esp-develop-9.2.2-20261109/qemu-xtensa-softmmu-esp_develop_9.2.2_20261109-x86_64-linux-gnu.tar.xz
ARG QEMU_SHA256=fbc3bffa9fa71192847969a627a584aabe2e86d85bed4902a096ff06c2b8a815
RUN curl -fsSL -o /tmp/qemu.tar.xz "$QEMU_TARBALL" \
    && echo "$QEMU_SHA256  /tmp/qemu.tar.xz" | sha256sum -c - \
    && mkdir -p /opt/qemu-assets \
    && tar -xJf /tmp/qemu.tar.xz -C /opt/qemu-assets --strip-components=1 \
    && test -x /opt/qemu-assets/bin/qemu-system-xtensa \
    && test -f /opt/qemu-assets/share/qemu/esp32-v3-rom.bin
COPY merge_flash.py /tmp/merge_flash.py
RUN python3 /tmp/merge_flash.py /opt/flash-micropython.bin
COPY efuse.py /tmp/efuse.py
RUN python3 /tmp/efuse.py /opt/qemu_efuse.bin

# --- stage 2: NSPanel-Easy QEMU-variant firmware (ESPHome compile) ---
# Pinned by version tag + tarball SHA-256 (fetch_nspanel.py verifies).
FROM esphome/esphome:${ESPHOME_VERSION} AS nspanel-fw
ARG NSPANEL_TARBALL_SHA256=bf567536b6c627884159c503d1b242bdb0e59d6e6f9421d7bab5ab836e93d8bf
ARG MQTT_BROKER_IP=172.30.0.10
COPY firmware/qemu/fetch_nspanel.py firmware/qemu/patch_qemu_variant.py firmware/qemu/nspanel_esphome_qemu.yaml /tmp/qemu-variant/
RUN python3 /tmp/qemu-variant/fetch_nspanel.py /tmp/nspanel-src "${NSPANEL_TARBALL_SHA256}" \
    && cp /tmp/qemu-variant/nspanel_esphome_qemu.yaml /tmp/nspanel-src/ \
    && python3 /tmp/qemu-variant/patch_qemu_variant.py /tmp/nspanel-src \
    && cd /tmp/nspanel-src \
    && esphome -s mqtt_broker "${MQTT_BROKER_IP}" compile nspanel_esphome_qemu.yaml
RUN mkdir -p /out \
    && python3 -c "d=open('/tmp/nspanel-src/.esphome/build/nspanel-emu/build/firmware.factory.bin','rb').read(); f=bytearray(b'\xff'*4194304); f[:len(d)]=d; open('/out/flash-nspanel.bin','wb').write(f); print('flash-nspanel.bin:', len(d), 'B factory image padded to 4 MB')"

# --- stage 3: runtime ---
FROM ubuntu:24.04
# Runtime libs of the prebuilt qemu-system-xtensa (libslirp is the only one
# not bundled in the tarball's lib/ dir); tini reaps/orders signals as PID 1.
# python3 runs patch_identity.py (Milestone 5 per-device flash rename).
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends \
        libglib2.0-0t64 libpixman-1-0 libslirp0 libsdl2-2.0-0 tini python3 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=assets /opt/qemu-assets /opt/qemu
COPY --from=assets /opt/flash-micropython.bin /opt/flash-micropython.bin
COPY --from=assets /opt/qemu_efuse.bin /opt/qemu_efuse.bin
COPY --from=nspanel-fw /out/flash-nspanel.bin /opt/flash-nspanel.bin
COPY patch_identity.py efuse.py /opt/
COPY --chmod=755 run.sh /opt/run.sh
WORKDIR /opt
# run.sh picks the firmware/NIC/eFuse/NEXTION_TCP routing from the env:
#   docker run -d -i --name esp32emu virtual-nspanel/esp32-emulator
#     -> MicroPython, serial on stdio (docker logs esp32emu)
#   docker run -d -i -e ESP32_FIRMWARE=nspanel \
#       -e NEXTION_TCP=nextion-emulator:5000 virtual-nspanel/esp32-emulator
#     -> NSPanel-Easy firmware, Ethernet + MQTT, display UART bridged
# Restart (firmware reboots, flash persists in the container layer):
#   docker restart esp32emu
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/run.sh"]
