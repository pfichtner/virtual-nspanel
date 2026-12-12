# Milestone 0 — Nextion compatibility proof

This is the first phase of Virtual NSPanel Lab. It proves that the Nextion
display can be emulated as a **separate subsystem** that the virtual ESP32
firmware talks to over a serial-compatible interface — *without* reimplementing
the proprietary Nextion OS.

## What this proves

The emulator emulates the display's **externally observable behaviour** over
UART, using an `.HMI` project as the display definition. It does **not** execute
arbitrary compiled `.TFT` images or reproduce the Nextion operating system
(see PRD DISP-09/DISP-10).

| PRD | Requirement | Status here |
|-----|-------------|-------------|
| DISP-01 | Load NSPanel `.HMI` projects | ✅ via `Hmi.load()` |
| DISP-02 | Render the display in a browser | ✅ `run_emulator.py` HTTP page |
| DISP-03 | Accept Nextion UART commands from firmware | ✅ core + bridge |
| DISP-04 | Maintain page/component/attribute state | ✅ verified across two interfaces |
| DISP-05 | Simulate touch, send UART responses | ✅ `btn0+` / `btn0-` |
| DISP-06 | HMI scripts, timers, page events | ✅ 0c: timers + page + component events (HMI-script exec stays DISP-09) |
| DISP-07 | Simulate `.TFT` upload protocol + ack | ✅ D7 handshake, stored in `tft_flash` |
| DISP-08 | Inspect/validate `.TFT` files | ⚠️ not yet |
| DISP-09 | Execute arbitrary `.TFT` applications | ➖ out of scope |
| DISP-10 | Exact pixel rendering / all hardware | ➖ future |

## Files

```
nspanel/
  hmi.py            .HMI loader (pages, components, attributes)
  nextion_core.py   the emulator: command interpreter + component model
                    + touch + .TFT (D7) upload simulation
  uart_bridge.py    serial-compatible TCP endpoint (the "UART bridge")
  hmi_sample.json   stand-in HMI (see "Asset gap" below)
run_emulator.py     start the bridge + browser render
serial_test.py      the "serial test program" (Milestone 0 step 4-6)
tests/
  test_milestone0.py assert-based self-check (core-level + over-the-wire)
Dockerfile / docker-compose.yml  spec-compliance wrappers (see note below)
```

## Run it (host-runnable, no containers needed)

```
# 1. self-check (core + over-the-wire): 22 assertions, exits non-zero on failure
python3 tests/test_milestone0.py

# 2. interactive: start emulator + browser render, then drive it
python3 run_emulator.py --http 8080        # terminal 1
python3 serial_test.py 127.0.0.1 5000      # terminal 2  (talks to the bridge)
# browser: http://127.0.0.1:8080/         (shows live page + state)
#         http://127.0.0.1:8080/touch?c=btn0   (inject a touch)
```

## Asset gap (important)

We do **not** yet have the real NSPanel `.HMI`/`.TFT` assets, so
`nspanel/hmi_sample.json` is a minimal stand-in with the component names
`btn0`/`btn1`/`txt_status`/`led0`/`slider0`/`txt_title`. The self-check asserts
against *this* stand-in. The acceptance criterion for the milestone is that the
emulator supports the commands/interactions the **target firmware and HMI** use —
so the real `.HMI` must be obtained and loaded before we can claim
compatibility. That is the immediate next task.

## Nextion Tools (PRD "preferred starting point")

`nextion-tools` (https://github.com/jamesmulcahy/nextion-tools, on PyPI) is the
recommended real emulator. It is marked **alpha** with documented rendering and
HMI-script limitations, and this environment has no `pip`, so it is **not yet
wired in**. The core is structured so it can be swapped: replace
`NextionEmulator` behind `UartBridge` with an adapter that loads the real NSPanel
`.HMI` and speaks the same serial protocol. Evaluating it against the real
`.HMI` is the next validation step ("Milestone 0b").

## Docker note

`Dockerfile` / `docker-compose.yml` are provided for spec-compliance (PRD §5),
but the Docker daemon is **not reachable** in this build environment, so they are
**not run here**. The code is host-runnable; the containers are the deployment
path, not the proof.

## What this does NOT yet guarantee

Per the revised PRD claim: this validates that the emulator speaks the Nextion
serial protocol for the commands in the stand-in HMI. It does **not** yet prove
compatibility with the real NSPanel firmware/HMI, nor TFT upload as a physical
display would. Those require the real assets.
