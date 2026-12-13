#!/usr/bin/env python3
"""Give a per-device flash copy its own ESPHome identity (Milestone 5, Stage 7).

Why: the baked NSPanel-Easy firmware's MQTT topics and ESPHome API name come
from the compile-time `device_name` (nspanel-emu, see firmware/qemu/
nspanel_esphome_qemu.yaml). Two panels booting the same flash would claim the
same MQTT identity and collide. Recompiling per device (the proper fix) takes
minutes and a full ESPHome build tree; instead, on first boot of a device,
run.sh copies the template flash to a per-device file and this script renames
the device in place:

  - the name appears as C strings in the app image (standalone, and inside
    baked topics like `nspanel-emu/status`); a same-or-shorter new name is
    written back into the same footprint, NUL-padded at the string end, so
    no offset in the image moves;
  - the ESP32 app-image trailer is then recomputed: the pad/alignment
    checksum byte (0xEF XOR all segment data, at aligned-1) and the SHA-256
    segment that follows it -- without both, the bootloader rejects the
    image ("No factory image", measured);
  - with --mac-seed, a per-device eFuse image is written alongside (own MAC
    ...00:<seed>, CRC recomputed by efuse.py), so panels are also distinct
    hardware to Home Assistant's ESPHome integration.

Safety: the script refuses to touch an image whose partition table, segment
layout, checksum or SHA-256 it cannot verify first. `shortcut: in-place
rename of the shipped HMI firmware only (new name <= old name); upgrade to a
per-device ESPHome compile when distinct-name panels beyond that, or other
firmwares, need hardware-accurate identities.`

Usage: python3 patch_identity.py <flash.bin> <old-name> <new-name>
           [--efuse-out <path> --mac-seed <int>]
"""

import hashlib
import struct
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0] if "/" in __file__ else ".")
import efuse  # noqa: E402  (shipped next to this script in the esp32 image)

PARTITION_TABLE_OFFSET = 0x8000     # ESP32 default partition table location
PARTITION_ENTRY_SIZE = 32
APP_TYPE = 0x00
FACTORY_SUBTYPE = 0x00


def find_app_offset(flash):
    """Offset of the factory (or first OTA) app partition, from the table."""
    ota = None
    for i in range(16):
        at = PARTITION_TABLE_OFFSET + i * PARTITION_ENTRY_SIZE
        entry = flash[at:at + PARTITION_ENTRY_SIZE]
        if len(entry) < PARTITION_ENTRY_SIZE or entry == b"\xff" * PARTITION_ENTRY_SIZE:
            break
        magic, ptype, subtype, offset = struct.unpack("<HBBI", entry[:8])
        if magic != 0x50AA:
            break
        if ptype == APP_TYPE:
            if subtype == FACTORY_SUBTYPE:
                return offset
            ota = offset if ota is None else ota
    if ota is None:
        raise ValueError("no app partition in partition table at 0x8000")
    return ota


def app_trailer(flash, app):
    """(aligned_end, checksum, segments_end) for the app image at `app`.

    Layout (verified against the shipped factory image): 24-byte header,
    segment headers+data, then zero padding to a 16-byte boundary whose last
    byte is the image checksum, then a 32-byte SHA-256 of all preceding
    image bytes.
    """
    if flash[app] != 0xE9:
        raise ValueError(f"no ESP32 app image (0xE9) at {app:#x}")
    pos = app + 24
    checksum = 0xEF
    for _ in range(flash[app + 1]):
        if pos + 8 > len(flash):
            raise ValueError("segment header runs past flash end")
        _addr, length = struct.unpack("<II", bytes(flash[pos:pos + 8]))
        if pos + 8 + length > len(flash):
            raise ValueError("segment data runs past flash end")
        for b in flash[pos + 8:pos + 8 + length]:
            checksum ^= b
        pos += 8 + length
    aligned = app + (pos - app + 15) // 16 * 16
    if aligned + 32 > len(flash):
        raise ValueError("SHA-256 trailer runs past flash end")
    return aligned, checksum, pos


def verify_trailer(flash, app, aligned, checksum):
    if flash[aligned - 1] != checksum:
        return False
    return bytes(flash[aligned:aligned + 32]) == hashlib.sha256(bytes(flash[app:aligned])).digest()


def rename_in_place(flash, app, end, old_name, new_name):
    """Rewrite every C string containing old_name within [app, end) at the
    same footprint: new_name + the string's remaining suffix, NUL-padded.
    Returns the number of strings rewritten."""
    old, new = old_name.encode(), new_name.encode()
    if len(new) > len(old):
        raise ValueError(f"new name {new_name!r} is longer than {old_name!r}: "
                         "in-place rename needs same-or-shorter (shortcut, see docstring)")
    count, at = 0, app
    while True:
        hit = bytes(flash).index(old, at, end) if old in bytes(flash[at:end]) else -1
        if hit < 0:
            return count
        start = bytes(flash).rfind(b"\x00", app, hit) + 1
        stop = bytes(flash).index(b"\x00", hit, end)
        original = bytes(flash[start:stop])
        renamed = original.replace(old, new, 1)
        if len(renamed) > len(original):
            raise ValueError(f"renaming {original!r} would grow the string")
        flash[start:stop] = renamed + b"\x00" * (len(original) - len(renamed))
        count += 1
        at = stop


def patch_identity(flash_path, old_name, new_name, efuse_out=None, mac_seed=1):
    flash = bytearray(open(flash_path, "rb").read())
    app = find_app_offset(flash)
    aligned, checksum, _end = app_trailer(flash, app)
    if not verify_trailer(flash, app, aligned, checksum):
        raise ValueError("app image trailer (checksum/SHA-256) does not verify; "
                         "refusing to patch an image whose format is not recognised")
    if new_name != old_name:
        n = rename_in_place(flash, app, aligned, old_name, new_name)
        if not n:
            raise ValueError(f"{old_name!r} not found in app image; nothing renamed")
        aligned2, checksum2, _ = app_trailer(flash, app)
        assert aligned2 == aligned
        flash[aligned - 1] = checksum2
        flash[aligned:aligned + 32] = hashlib.sha256(bytes(flash[app:aligned])).digest()
        assert verify_trailer(flash, app, aligned, checksum2)
    with open(flash_path, "wb") as f:
        f.write(flash)
    if efuse_out:
        mac = bytes.fromhex("246f280000") + bytes([mac_seed])
        with open(efuse_out, "wb") as f:
            f.write(efuse.make_efuse(mac))
    return app


def main(argv):
    if len(argv) < 4:
        sys.exit("usage: patch_identity.py <flash.bin> <old-name> <new-name> "
                 "[--efuse-out <path> --mac-seed <int>]")
    path, old_name, new_name = argv[1], argv[2], argv[3]
    efuse_out, mac_seed = None, 1
    rest = argv[4:]
    for i, arg in enumerate(rest):
        if arg == "--efuse-out":
            efuse_out = rest[i + 1]
        elif arg == "--mac-seed":
            mac_seed = int(rest[i + 1])
    try:
        patch_identity(path, old_name, new_name, efuse_out, mac_seed)
    except (ValueError, OSError, IndexError) as e:
        print(f"patch_identity: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"patch_identity: {old_name} -> {new_name} in {path}"
          + (f", eFuse MAC seed {mac_seed} -> {efuse_out}" if efuse_out else ""))


if __name__ == "__main__":
    main(sys.argv)
