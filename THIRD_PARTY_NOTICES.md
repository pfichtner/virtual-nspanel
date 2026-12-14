# Third-party notices

This project's own code and documentation are licensed under the MIT
License in [LICENSE](LICENSE), except for the third-party material listed
below. Nothing in this file grants rights in that third-party material
beyond its own license terms.

## Vendored or derived content (tracked in this repository)

### NSPanel-Easy blueprint — Edward Firmo, MIT

- File: `services/homeassistant/config/blueprints/automation/edwardtfn/nspanel_easy_blueprint.yaml`
- Upstream: <https://github.com/edwardtfn/NSPanel-Easy> (`nspanel_easy_blueprint.yaml`,
  release tag `v2026.12.0`)
- This is a verbatim, unmodified copy of the upstream file
  (SHA-256 `0c5213e861319b8978e9f1ddd1fa37774509a6fcdf7fe1705f29fc17f4d8975b`),
  vendored so the lab works without a separate blueprint download.
- The upstream MIT license text is reproduced verbatim below.

### Rendered display screenshots — derived from the NSPanel-Easy HMI, MIT

- Files: `displays/boot.png`, `displays/home.png`
- These are frames rendered by this emulator from the upstream NSPanel-Easy
  Nextion `.HMI` project (`hmi/nspanel_landscape.hmi` in
  <https://github.com/edwardtfn/NSPanel-Easy>, see `displays/README.md`).
  They are derivative of that project's pages, artwork and text, and are
  distributed under the same upstream MIT license (reproduced below,
  © Edward Firmo).

### NSPanel-Easy license text (verbatim)

```text
MIT License

Copyright (c) 2026 Edward Firmo

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

Source: <https://raw.githubusercontent.com/edwardtfn/NSPanel-Easy/main/LICENSE>

## Fetched at build/setup time (not tracked in this repository)

The following material is **downloaded or compiled during the Docker
build** (each download is pinned by version and SHA-256 in the build
scripts) and is gitignored in the working tree. It ends up only inside
locally built Docker images. If you redistribute those images, carry this
notice (and the upstream license texts) with them.

| Material | Source / pin | License |
|---|---|---|
| NSPanel-Easy Nextion `.HMI`/`.TFT` display assets (`displays/hmi/*.hmi`, fetched per `displays/README.md`, baked into the `nextion-emulator` image) | <https://github.com/edwardtfn/NSPanel-Easy/tree/main/hmi> | MIT, © 2026 Edward Firmo (text above) |
| NSPanel Lovelace UI (LUI) Nextion `.HMI` (`displays/hmi/nspanel-lui.hmi`, fetched per `displays/README.md` at commit `4062beef…`, used by the `docker-compose.lui.yml` overlay only) | <https://github.com/joBr99/nspanel-lovelace-ui> | GNU GPL v3 — see <https://raw.githubusercontent.com/joBr99/nspanel-lovelace-ui/4062beef7bc0fe6764b8c1a87ca870c5cc01f73e/LICENSE> |
| NSPanel-Easy ESPHome firmware source (tarball `v2026.12.0`, SHA-256 pinned in `services/esp32-emulator/Dockerfile`; patched for QEMU by `firmware/qemu/patch_qemu_variant.py` and compiled with ESPHome into the `esp32-emulator` image) | <https://github.com/edwardtfn/NSPanel-Easy> | MIT, © 2026 Edward Firmo (text above) |
| MicroPython ESP32 firmware binary (`ESP32_GENERIC-20260824-v1.29.0.bin`, SHA-256 pinned in `services/esp32-emulator/merge_flash.py`, merged into the `esp32-emulator` image) | <https://micropython.org> | MIT, © 2013–2026 Damien P. George and contributors, with individual third-party components under their own terms — see <https://raw.githubusercontent.com/micropython/micropython/master/LICENSE> |
| Espressif QEMU fork (`qemu-xtensa-softmmu-esp_develop_9.2.2_20261109`, SHA-256 pinned in `services/esp32-emulator/Dockerfile`) | <https://github.com/espressif/qemu> | GNU GPL v2 for the QEMU emulator as a whole (parts under compatible licenses; bundled firmware files under separate licenses) — see <https://raw.githubusercontent.com/espressif/qemu/esp-develop/LICENSE> |

## Runtime dependencies (not vendored, resolved from their registries)

These are installed by pip/Docker at build time and ship under their own
licenses with their respective distributions:

- [`nextion-tools`](https://github.com/jamesmulcahy/nextion-tools) — MIT,
  © 2026 James Mulcahy (`nextion-tools[images]==0.2.0`, see `requirements.txt`)
- [ESPHome](https://esphome.io/) — MIT (build tool/base image only)
- [Home Assistant](https://www.home-assistant.io/) and its stock
  blueprints — Apache-2.0 (the `confirmable_notification.yaml` blueprint
  Home Assistant auto-creates locally is gitignored, not tracked here)
- [Mosquitto](https://mosquitto.org/) — Eclipse Public License 2.0
- Python, Ubuntu and the other base images — under their respective licenses
