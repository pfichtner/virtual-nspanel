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

## NSPanel Lovelace UI (LUI) HMI

For the LUI mode (`docker-compose.lui.yml`, see the README section), the joBr99
Lovelace UI source HMI. Pinned by upstream commit; the `.tft` release is *not* used
by this emulator (it renders from `.HMI`):

```sh
curl -fsSL -o displays/hmi/nspanel-lui.hmi \
  https://raw.githubusercontent.com/joBr99/nspanel-lovelace-ui/4062beef7bc0fe6764b8c1a87ca870c5cc01f73e/HMI/nspanel.HMI
# sha256 2c9dcf1ae47590a94c5bceaa8fc8c2b44c7a40e3110e86a4d8cc83b6b34a1515
```

Upstream: https://github.com/joBr99/nspanel-lovelace-ui (GPL-3.0; see
`THIRD_PARTY_NOTICES.md`).
`boot.png` / `home.png` are rendered frames (evidence), kept on purpose. They are
derived from the upstream NSPanel-Easy HMI above — see `THIRD_PARTY_NOTICES.md`
in the repository root for its license (MIT, © Edward Firmo).
