#!/bin/sh
# QEMU launcher for the ESP32 emulator container.
#
# ESP32_FIRMWARE=micropython (default)  Phase 1 pipeline proof: MicroPython
#                                      combined image, serial on stdio.
# ESP32_FIRMWARE=nspanel                NSPanel-Easy QEMU variant (Phase 2):
#                                      ECO3+MAC eFuse image, open_eth NIC
#                                      (Phase 3 network), UART1 display link.
# /firmware/selected.env (volume)       Dashboard selection (Milestone 4):
#                                      ESP32_FIRMWARE=/FILE=/OFFSET= above;
#                                      absent -> ESP32_FIRMWARE rules.
# NEXTION_TCP=host:port                 Route the firmware's Nextion UART
#                                      (QEMU serial #2, GPIO16/17) to a TCP
#                                      endpoint (Phase 4), e.g.
#                                      nextion-emulator:5000. Reconnects every
#                                      5 s, so start order does not matter.
# NSPanel firmware also forwards the ESPHome native API (6053) out of slirp
# (hostfwd to the guest's DHCP address 10.0.2.15): QEMU user-net guests are
# otherwise unreachable inbound, and Home Assistant dials the panel -- without
# this, HA (Stage 5) can never connect. Publish 6053 in compose if an existing
# host HA should reach it. shortcut: fixed guest IP/port, upgrade to env-driven
# forwarding when a second panel needs its own API port (Stage 7).
set -eu

# Dashboard-selected firmware (Milestone 4): /firmware/selected.env on the
# shared firmware volume takes precedence over ESP32_FIRMWARE and is applied
# on every (re)start. Format (written by services/web-dashboard/dashboard.py):
#   ESP32_FIRMWARE=micropython|nspanel|custom
#   FILE=<basename in /firmware>   (custom uploads only)
#   OFFSET=<flash offset, bytes>   (custom uploads only, default 0)
FLASH_FILE=""
FLASH_OFFSET=0
if [ -f /firmware/selected.env ]; then
    while IFS='=' read -r _k _v; do
        case "$_k" in
            ESP32_FIRMWARE) ESP32_FIRMWARE=$_v ;;
            FILE)
                case "$_v" in */*|*..*) echo "bad FILE in selected.env: $_v" >&2; exit 2 ;; esac
                FLASH_FILE=/firmware/$_v ;;
            OFFSET)
                case "$_v" in ''|*[!0-9]*) echo "bad OFFSET in selected.env: $_v" >&2; exit 2 ;; esac
                FLASH_OFFSET=$_v ;;
        esac
    done < /firmware/selected.env
fi

FLASH=/opt/flash-micropython.bin
EFUSE_ARGS=""
NIC_ARGS=""
case "${ESP32_FIRMWARE:-micropython}" in
    micropython)
        ;;
    nspanel|custom)
        FLASH=/opt/flash-nspanel.bin
        EFUSE_ARGS="-drive file=/opt/qemu_efuse.bin,if=none,format=raw,id=efuse -global driver=nvram.esp32.efuse,property=drive,value=efuse"
        NIC_ARGS="-nic user,model=open_eth,hostfwd=tcp::6053-10.0.2.15:6053"
        ;;
    *)
        echo "unknown ESP32_FIRMWARE=${ESP32_FIRMWARE} (micropython|nspanel|custom)" >&2
        exit 2
        ;;
esac

# An uploaded image becomes the flash drive: used as-is when it already is a
# whole 4 MB flash, otherwise laid into a padded 4 MB image at its offset.
# Uploads target the NSPanel hardware, so `custom` keeps the NSPanel
# eFuse/Ethernet args above.
if [ -n "$FLASH_FILE" ]; then
    test -f "$FLASH_FILE"
    if [ "$(stat -c%s "$FLASH_FILE")" != "4194304" ]; then
        FLASH=/tmp/flash-custom.bin
        dd if=/dev/zero of="$FLASH" bs=4096 count=1024 status=none
        dd if="$FLASH_FILE" of="$FLASH" bs=4096 seek=$((FLASH_OFFSET / 4096)) conv=notrunc status=none
    else
        FLASH=$FLASH_FILE
    fi
fi

NEXTION_ARGS=""
if [ -n "${NEXTION_TCP:-}" ]; then
    NHOST=${NEXTION_TCP%:*}
    NPORT=${NEXTION_TCP##*:}
    NEXTION_ARGS="-chardev socket,id=nextion,host=${NHOST},port=${NPORT},reconnect=5 -serial chardev:nextion"
fi

# Word splitting of the *_ARGS strings below is intentional (simple flags).
# shellcheck disable=SC2086
exec /opt/qemu/bin/qemu-system-xtensa -display none -machine esp32 -m 4M \
    -drive file="${FLASH}",if=mtd,format=raw \
    ${EFUSE_ARGS} ${NIC_ARGS} \
    -global driver=timer.esp32.timg,property=wdt_disable,value=true \
    -serial stdio ${NEXTION_ARGS}
