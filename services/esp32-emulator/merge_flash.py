"""Build the 4 MB ESP32 flash image for the Milestone 1 pipeline proof.

Downloads the pinned MicroPython ESP32 combined firmware (bootloader +
partition table + app, the file MicroPython ships as one ``.bin``), verifies
its SHA-256, and writes a 4 MB flash image.

Layout note (verified against the pinned file): the combined image starts
with the 2nd-stage bootloader and omits the 0x1000 pad, so it must be placed
at flash offset 0x1000. That puts the partition table (file 0x7000) at flash
0x8000 and the factory app (file 0xf000) at flash 0x10000, the offsets the
ESP32 ROM/2nd-stage bootloader expect.

Usage:  python3 merge_flash.py [output=flash.bin]
"""

import hashlib
import sys
import urllib.request

FW_URL = (
    "https://micropython.org/resources/firmware/"
    "ESP32_GENERIC-20260824-v1.29.0.bin"
)
FW_SHA256 = "e67ad6015a0a504c1fec9aa9bbf589d0432ed28e62546f4f8dd8a147f8bd95f6"
FLASH_SIZE = 4 * 1024 * 1024
BOOTLOADER_OFFSET = 0x1000


def make_flash(combined: bytes) -> bytes:
    if BOOTLOADER_OFFSET + len(combined) > FLASH_SIZE:
        raise ValueError(
            f"combined image {len(combined)} B does not fit {FLASH_SIZE} B flash "
            f"at offset {BOOTLOADER_OFFSET:#x}"
        )
    flash = bytearray(b"\xff" * FLASH_SIZE)
    flash[BOOTLOADER_OFFSET : BOOTLOADER_OFFSET + len(combined)] = combined
    return bytes(flash)


def main(argv):
    out = argv[1] if len(argv) > 1 else "flash.bin"
    data = urllib.request.urlopen(FW_URL, timeout=120).read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != FW_SHA256:
        sys.exit(f"firmware SHA-256 mismatch: {digest} != {FW_SHA256}")
    with open(out, "wb") as f:
        f.write(make_flash(data))
    print(f"{out}: {FLASH_SIZE} B flash image from {FW_URL} (sha256 ok)")


if __name__ == "__main__":
    main(sys.argv)
