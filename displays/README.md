# Real NSPanel (EU, NX4832F035) display assets

The `.HMI`/`.TFT` binaries are fetched from source, not vendored (too large for git).
The NSPanel EU/US split is in the ESP32 pin/relay config, not the display HMI, so the
same NX4832F035 screen HMI covers both.

Source: https://github.com/edwardtfn/NSPanel-Easy/tree/main/hmi (Nextion Editor `.HMI` + compiled `.TFT`).

```sh
mkdir -p displays/hmi displays/tft
# the real multi-page UI (38 pages: boot, home, climate, light, ...):
curl -fsSL -o displays/hmi/nspanel_landscape.hmi https://raw.githubusercontent.com/edwardtfn/NSPanel-Easy/main/hmi/nspanel_landscape.hmi
curl -fsSL -o displays/tft/nspanel_landscape.tft https://raw.githubusercontent.com/edwardtfn/NSPanel-Easy/main/hmi/nspanel_landscape.tft
# small 1-page template for quick parse/render checks:
curl -fsSL -o displays/hmi/nspanel_blank.hmi      https://raw.githubusercontent.com/edwardtfn/NSPanel-Easy/main/hmi/nspanel_blank.hmi
```

Load into the real engine with `--hmi-path` (see `docker-compose.yml`).
`boot.png` / `home.png` are rendered frames (evidence), kept on purpose. They are
derived from the upstream NSPanel-Easy HMI above — see `THIRD_PARTY_NOTICES.md`
in the repository root for its license (MIT, © Edward Firmo).
