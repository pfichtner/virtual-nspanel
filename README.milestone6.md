# Milestone 6 — Advanced debugging & compatibility (PRD Stage 8)

Milestone 5 left a multi-panel lab with no way to answer the questions a
developer asks first when a panel misbehaves: did the firmware crash, how
long did boot take, what is it doing on UART/MQTT, which peripherals are
actually evidenced, and can I get back to the firmware/flash state that
worked? This milestone adds that layer (PRD Stage 8) to the dashboard and
the Nextion bridge, measuring only signals the lab already produces.

## What this proves

| PRD Stage 8 | Status here |
|---|---|
| UART protocol inspection | ✅ `nspanel/uart_bridge.UartTap` records both directions at the bridge seam (either engine) with byte/frame/error counters and classified frames (page reports, touch, `0x1A` errors, sensor frames); served at `/debug.json` (stand-in HTTP, or the `--http+1` sidecar in real-engine mode) and merged into dashboard diagnostics. The real engine's Viewer `/state` (commands/errors/flow) is summarised alongside |
| GPIO event tracing | ✅ hardware events = display touches (proxied, with measured proxy latency) + relay changes seen on MQTT + the two hardware buttons below the display (press/release recorded, level published to the firmware on `<device>/hw_buttons/<left\|right>/set`), in `/api/diagnostics`. QEMU's ESP32 GPIO has no external input, so the pins are substituted by MQTT-driven template binary_sensors — documented in the compat report, not faked as real GPIO |
| MQTT message inspection | ✅ retained flag now recorded; per-device inspection (kinds, counts, availability history, relays, current page, recent window) in diagnostics |
| Firmware crash detection | ✅ serial classifier patterns: Guru Meditation, `abort() was called`, assert, task-watchdog-triggered, load exception, and no-factory-image *loop* (≥3); plus reset-line counts and `crash_detected` health. Tuned against measured live false positives: a healthy boot logs `No factory image, trying OTA 0` once and the config dump logs a `WDT timeout` value — neither is a crash |
| ESP32 boot diagnostics | ✅ boot milestones with evidence lines (bootloader → display → network → PSRAM → MQTT → HA/blueprint) and `missing_core`; boot-to-setup/MQTT/display times computed from Docker log timestamps (None, never guessed, when timestamps absent) |
| Performance monitoring | ✅ container inspect (status/started/uptime/restart count) + one-shot Docker stats (mem always; CPU only when both deltas are usable), boot timings, touch-proxy latency stats, UART flow counters (Viewer buffered/overflows/lost) |
| Hardware compatibility reports | ✅ per-device table: `evidenced` only from this device's signals; `substituted` (ADC template; hardware buttons via MQTT-driven template binary_sensors, `evidenced` once their states are seen on MQTT), `unsupported` (Wi-Fi radio), `firmware_state_only` (relays), `degraded` (HMI scripts off, detected from nextion logs) — documented limits stay visible (PRD §1.1) |
| Firmware snapshots / restore previous | ✅ snapshot = device marker + per-device flash/eFuse where on the volume, SHA-256 manifest under `snapshots/<id>/`; restore verifies every hash before touching anything, refuses while the ESP32 runs (409), and a no-marker snapshot restores the env default by removing the marker. Legacy panel snapshots cover the marker only (its flash is the baked image) — the manifest says so |
| Automated reboot / MQTT tests, hardware-event scripting, test scenarios | ✅ scenario runner: `start/stop/reboot/reset/touch/wait/expect_serial/expect_mqtt/expect_display_page/expect_relay` steps against the real status sources, `{device}` substitution, stop-on-failure, per-step results. Builtins: `reboot-reconnect`, `touch-display`. Unknown actions/empty step lists are rejected before anything runs |

## Files

```
nspanel/uart_bridge.py       + UartTap (both-direction record/classify/counters)
run_emulator.py              + /debug.json (fallback HTTP) and --debug-http
                             sidecar (default --http+1) in real-engine mode
services/web-dashboard/dashboard.py
                             + classify_serial / inspect_mqtt / summarise_uart /
                               hardware_compatibility, DockerClient.stats_for +
                               timestamped logs, retained MQTT flag, touch
                               latency, Dashboard.diagnostics / snapshots /
                               run_scenario, /api/diagnostics, /api/snapshots,
                               /api/scenarios[/run], diagnostics UI section;
                               deleting a device also deletes its snapshots
docker-compose.yml           Stage 8 note (tap sidecar is internal DNS only)
tests/test_milestone6.py     classifier/summary units, tap + /debug.json,
                             FakeDocker diagnostics/snapshot/scenario units,
                             host HTTP, opt-in live stack
```

## Run it

```
python3 tests/test_milestone6.py                 # host checks only

docker build -t virtual-nspanel/esp32-emulator services/esp32-emulator
docker build -t virtual-nspanel/nextion-emulator .
docker build -t virtual-nspanel/mosquitto services/mosquitto
docker build -t virtual-nspanel/web-dashboard services/web-dashboard
M6_LIVE=1 python3 tests/test_milestone6.py       # live panel + scenarios + snapshot (~10 min)

docker compose up -d --build
open http://127.0.0.1:8090                       # select a panel -> Refresh diagnostics
```

Live run (this host, 93/93 checks incl. host): panel online on MQTT,
`/api/diagnostics` reported a `booted` serial classification with the core
milestones and no crashes, a compatibility row set with
`wifi_radio=unsupported` and `hmi_scripts=degraded`, UART viewer state plus
bridge-tap counters from the sidecar, and `boot_to_setup_s` ≈ 24 s measured
from Docker timestamps; the builtin `reboot-reconnect` scenario passed
through the dashboard API in ~30 s; a legacy snapshot taken before a marker
change restored the no-marker default after stop/start
(restore-while-running returned 409).

## What this does NOT yet guarantee

- **GPIO tracing stops at what QEMU exposes.** There is still no GPIO
  injection path, so buttons/relay electrical behaviour cannot be traced
  or tested — relays are firmware-state via MQTT only (Stage 3 caveat).
- **UART tap frame parsing is best-effort inspection.** Byte counters are
  exact; frame classification splits on FF FF FF (plus NUL for MCU→display
  core frames, CR only when no FF frame is pending), so a binary payload
  containing those bytes can be mis-split. Values are for diagnosis, not
  protocol proof.
- **Boot timing needs Docker timestamps.** Diagnostics fetches logs with
  `timestamps=true` over a 1000-line window; a boot that scrolled out of
  the window classifies as `incomplete`/`missing_core` — reported, not
  papered over. CPU % is `null` on a stats sample without a usable
  previous sample.
- **Snapshots are volume files, not backup.** They live on the shared
  firmware volume next to the flash they copy; deleting the volume deletes
  them. A snapshot taken while running is flagged `consistent: false`
  (live flash copy may be mid-write) — stop the device first for a clean
  capture. The legacy/primary panel's flash is baked into the esp32 image,
  so its snapshots cover the selection marker only.
- **Scenarios are only as strong as their sources.** `expect_mqtt` can be
  satisfied by a retained message, `expect_serial` by an earlier boot in
  the log window; write scenarios that reboot first (as the builtin does)
  when freshness matters. Scenario `wait` is capped at 300 s, steps at 50.
- **Compatibility `evidenced` means seen in the current window**, not
  "works": a peripheral whose log line scrolled away reads
  `not_evidenced`. Static rows (Wi-Fi, ADC, buttons) cite the measured
  Milestone 1 QEMU limits.
