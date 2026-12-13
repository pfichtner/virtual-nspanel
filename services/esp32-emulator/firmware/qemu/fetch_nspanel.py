"""Download and unpack the pinned NSPanel-Easy release tarball.

Usage:  python3 fetch_nspanel.py <dest-dir> <expected-sha256>

Verifies the SHA-256 of the tarball, extracts it (stripping the
`NSPanel-Easy-<version>/` top-level directory), and drops the `hmi/`
(display assets, ~96 MB), `docs/` and `prebuilt/` trees -- the QEMU
variant build needs only `esphome/`, `components/` and the blueprint.
"""

import hashlib
import io
import shutil
import sys
import tarfile
import urllib.request

URL = "https://github.com/edwardtfn/NSPanel-Easy/archive/refs/tags/v2026.12.0.tar.gz"


def main(argv):
    dest, expected = argv[1], argv[2]
    data = urllib.request.urlopen(URL, timeout=300).read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != expected:
        sys.exit(f"NSPanel-Easy tarball SHA-256 mismatch: {digest} != {expected}")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        members = tf.getmembers()
        top = members[0].name.split("/")[0]
        for m in members:
            m.name = m.name[len(top) + 1 :]
            if m.name:
                tf.extract(m, dest)
    for junk in ("hmi", "docs", "prebuilt"):
        shutil.rmtree(f"{dest}/{junk}", ignore_errors=True)
    print(f"extracted {URL} (sha256 ok) -> {dest}")


if __name__ == "__main__":
    main(sys.argv)
