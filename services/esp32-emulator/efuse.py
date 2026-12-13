"""Emit the 124-byte QEMU ESP32 eFuse image used by the NSPanel firmware.

Why: with no eFuse image, QEMU reports chip revision v0.0 and the
NSPanel-Easy bootloader refuses to boot ("Required >= v3.0"). The base
image is Espressif's documented ECO3 eFuse layout (CHIP_VER_REV1/REV2 set,
so the chip reads v3.0); on top of it a custom MAC 24:6f:28:00:00:01 was
burnt with `espefuse.py burn_custom_mac` over a QEMU socket serial
(BLOCK3, CRC 0x26 at 0x5c) -- without a valid MAC the firmware logs
"Failed to read a valid MAC address from eFuse" and networking asserts.

Usage:  python3 efuse.py [output=qemu_efuse.bin]
"""

import sys

EFUSE_HEX = "000000000000000000000000008000000000000000001000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000026246f2800000100000000000000000000000000000000010000000000000000"
MAC = bytes.fromhex("246f28000001")
MAC_OFFSET = 0x5D


def _rev8(b):
    return int("{:08b}".format(b)[::-1], 2)


def mac_crc(mac: bytes) -> int:
    """ESP32 eFuse CUSTOM_MAC_CRC: reflected CRC-8 (poly 0x31, init 0) over
    the 6 MAC bytes. Verified against the shipped image: the default MAC
    24:6f:28:00:00:01 carries CRC 0x26 in the template above."""
    crc, rp = 0, _rev8(0x31)
    for b in mac:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ rp if crc & 1 else crc >> 1
    return crc & 0xFF


def make_efuse(mac: bytes = MAC) -> bytes:
    data = bytearray(bytes.fromhex(EFUSE_HEX))
    assert len(data) == 124, len(data)
    assert data[0x73] == 0x01  # custom-MAC version flag
    if mac == MAC:
        assert bytes(data[MAC_OFFSET : MAC_OFFSET + 6]) == MAC
        assert data[0x5C] == 0x26  # CUSTOM_MAC_CRC
    else:
        assert len(mac) == 6
        data[MAC_OFFSET : MAC_OFFSET + 6] = mac
        data[0x5C] = mac_crc(mac)
    return bytes(data)


def main(argv):
    out = argv[1] if len(argv) > 1 else "qemu_efuse.bin"
    with open(out, "wb") as f:
        f.write(make_efuse())
    print(f"{out}: 124 B eFuse image, custom MAC 24:6f:28:00:00:01")


if __name__ == "__main__":
    main(sys.argv)
