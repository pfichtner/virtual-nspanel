# Milestone 2 — real firmware ↔ real HMI (Nextion integration)

Milestone 1 proved the firmware boots and talks MQTT, with the display only
verified to "detected" against the stand-in core. This milestone closes the
loop PRD §10.2 names next ("If successful, proceed with the virtual Nextion
integration"): the actual NSPanel-Easy firmware in QEMU talks UART to the
actual landscape HMI in the real `nextion-tools` engine, and a browser touch
reaches the firmware and acts on it.

## What this proves (measured live, not inferred)

| PRD | Requirement | Status here |
|---|---|---|
| Stage 4 | UART commands update the display | ✅ firmware set `val2.txt="2026.12.0, ESPHome 2026.11.2"`, `val3.txt="10.0.2.15 0 dBm"`, marks/labels on the boot page — acked `0x01` on the tap |
| Stage 4 | Touch events returned to the ESP32 | ✅ viewer touch on `bt_reboot` → `65 00 0e 01 FF FF FF` on the wire → firmware logs `Rebooting safely` |
| Stage 4 | Page changes reflected | ✅ display answers `sendme` with `66 00 FF FF FF`; firmware publishes `current_page=boot`. Boot→home is gated on the HA blueprint report (Stage 5), not the display — see below |
| DISP-02 | Render in browser | ✅ Viewer serves the live boot page at :8080 (`/frame.png`, `/state`) |
| DISP-03/04 | Accept UART commands; page/component state | ✅ real engine (`Backend: nextion-tools`), ESPHome `comok` handshake, `bkcmd=3`, sets/gets framed `FF FF FF` |
| DISP-05 | Touch → UART responses | ✅ as above |
| DISP-06 | HMI scripts/timers/events | ⚠️ partial: 145 of the HMI's events use instructions the `nextion-tools` interpreter cannot run, so its scripts are off (structure + rendering + touch frames still work). Now reported at startup instead of silent |

Handshake excerpt (UART tap between QEMU UART1 and the display):

```
ESP  boguscommand=0 / DRAKJHSUYDGBNCJHGJKSHBDN / connect
DISP 1a FF FF FF            (invalid, swallowed by ESPHome)
DISP 1a FF FF FF            (invalid magic string)
DISP comok 2,30614-0,NX4832F035_011C,72,61744,018C3401CB9C6761,16777216 FF FF FF
ESP  bkcmd=3, thup=1  ->  DISP 01 FF FF FF x2
ESP  val2.txt="2026.12.0, ESPHome 2026.11.2" ... -> DISP 01 FF FF FF ...
[I][nextion:135]: Connected
[D][nspanel.hw.uart:250]: Display detected at 921600 bps
```

## Bugs found by measuring (fixed here)

1. **The real engine silently fell back to the stand-in core.** `run_emulator`
   printed the fallback reason, but stdout was block-buffered under Docker, so
   `docker logs` showed nothing and the stand-in served traffic that looked
   plausible (`ok\r`/`error\r`) while never completing the `comok` handshake.
   Fixes: `python3 -u` in the image/compose command, line-buffered stdout in
   `run_emulator.py`, and the adapter now reports the scripts-off degradation
   in its startup reason.
2. **Compose bind mounts broke `docker compose up` on this host** (overlay
   mount quirk: "not a directory" mounting `mosquitto.conf`). The nextion image
   now bakes `displays/hmi/` in, and mosquitto is built from
   `services/mosquitto/Dockerfile` with its conf baked in. No service needs a
   host bind mount any more.

## What this does NOT yet guarantee

- **HMI scripts** (DISP-06): 145 events in the real HMI use unsupported
  instructions (`for` loops, `&` bitwise ops, `sendme`/`covx`/`wepo`/`tsw` in
  script context, drawing ops) — including `Program.s` (one line:
  `repo sys0,0`). With scripts off, Program.s globals (`brightness=`,
  `api=`, `wakeup_page_id=`, …) answer `0x1A` invalid-name and
  `call report_display`/`call theme_apply` run no HMI code; the firmware
  absorbs both (queue entries are dropped on `0x1A`, and it falls back to the
  "older TFT settings" boot path). Overriding just the unsupported events was
  tried: `Program.s` is one of them, so globals stay empty either way.
  `shortcut: scripts=False for the real HMI, upgrade when nextion-tools can
  compile Program.s (partial-compile or the missing instructions), or shim
  the handful of Program.s globals the firmware sets`.
- **Boot → home page**: the firmware stays on `boot` showing "not connected /
  not available" until the values a real deployment gets from Home Assistant
  arrive (`[W][api:552]: Home Assistant event 'esphome.nspanel_easy' dropped;
  no client connected`, versioning `DISCONNECTED`). That is Stage 5 (HA
  integration against a real backend), not a display gap.
- **Startup frame**: the display does not emit `0x88` after the firmware's
  `rest`, so ESPHome waits out its startup override (~9 s) before sending
  `bkcmd=3`. Works, just slower than hardware. `shortcut: startup_frames
  off, upgrade if the delay ever matters`.
- GPIO relays/buttons remain setup-verified only (Stage 3, as in Milestone 1).

## Files

```
Dockerfile                        + COPY displays/hmi/ (baked HMI), python3 -u
services/mosquitto/Dockerfile     baked mosquitto.conf (no bind mount)
docker-compose.yml                nextion/mosquitto mounts removed
nspanel/nextion_tools_adapter.py  scripts-off reason + startup line (was silent)
run_emulator.py                   line-buffered stdout
tests/test_milestone2.py          structural + opt-in live (tap + viewer touch)
```

## Addendum — partial scripts (post-M2 fix, browser clicks)

> The DISP-06 row and "What this does NOT yet guarantee" above are the
> as-measured M2 state (scripts off). They are superseded by the fix below;
> kept as the historical record of why the shims exist.

Clicking the display at `localhost:8080` used to change nothing, even though
the `0x65` touch frames reached the firmware (which has no touch handlers
for those components — HMI-local navigation is the HMI scripts). Fix in
`nspanel/nextion_tools_adapter.py`: instead of refusing all 447 events when
145 fail to compile, drop only the unsupported lines/blocks (299 measured on
the shipped HMI), no-op-override the 1 still-broken event
(`boot.tm_status.timer`), shim `Program.s` globals (52 parsed), and resolve
script `page <global>` (e.g. `page home_page_id`) to the global's current
page at runtime. Supported events now run — a browser click on
`bt_entities` navigates home → `entitypage01`, `button_back` returns home —
while the degradation is reported at startup (`HMI scripts partial: …`) and
`scripts=False` remains only as the last-resort fallback. The
`report_display`/0x66 page-report shims are gated on the new `_shimmed`
flag so they apply to both partial and off modes.

Regression coverage: `tests/test_browser_click.py` — structural checks,
in-process Viewer-touch checks, and an opt-in live test
(`BROWSER_CLICK_LIVE=1`) that drives a real headless Chromium (Selenium)
through the Viewer and asserts the page/frame change plus the `0x65` frame
at the MCU. M2's live test had POSTed JSON straight to `/touch`, bypassing
browser JS entirely, which is why this could regress unseen. The live M2
harness also gained upstream-retry/`settimeout(None)` fixes and the UART
port now binds before engine bring-up (`run_emulator.py`/`uart_bridge.py`)
so clients without reconnect logic cannot race startup.

## Run it

```
python3 tests/test_milestone2.py                 # structural, host-only

docker build -t virtual-nspanel/nextion-emulator .
docker build -t virtual-nspanel/mosquitto services/mosquitto
M2_LIVE=1 python3 tests/test_milestone2.py       # live topology + touch (~2-3 min)

docker compose up -d --build                     # full stack
docker compose logs -f esp32-emulator            # [nextion:135] Connected, ...
open http://127.0.0.1:8080/                      # live 480x320 screen; click = touch
```
