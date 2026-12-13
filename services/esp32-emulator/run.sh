#!/bin/sh
# QEMU launcher for the ESP32 emulator container.
#
# ESP32_FIRMWARE=micropython (default)  Phase 1 pipeline proof: MicroPython
#                                      combined image, serial on stdio.
# ESP32_FIRMWARE=nspanel                NSPanel-Easy QEMU variant (Phase 2):
#                                      ECO3+MAC eFuse image, open_eth NIC
#                                      (Phase 3 network), UART1 display link.
# NEXTION_TCP=host:port                 Route the firmware's Nextion UART
#                                      (QEMU serial #2, GPIO16/17) to a TCP
#                                      endpoint (Phase 4), e.g.
#                                      nextion-emulator:5000. Reconnects every
#                                      5 s, so start order does not matter.
set -eu

FLASH=/opt/flash-micropython.bin
EFUSE_ARGS=""
NIC_ARGS=""
case "${ESP32_FIRMWARE:-micropython}" in
    micropython)
        ;;
    nspanel)
        FLASH=/opt/flash-nspanel.bin
        EFUSE_ARGS="-drive file=/opt/qemu_efuse.bin,if=none,format=raw,id=efuse -global driver=nvram.esp32.efuse,property=drive,value=efuse"
        NIC_ARGS="-nic user,model=open_eth"
        ;;
    *)
        echo "unknown ESP32_FIRMWARE=${ESP32_FIRMWARE} (micropython|nspanel)" >&2
        exit 2
        ;;
esac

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
