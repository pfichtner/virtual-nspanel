# Milestone 0b — wire `nextion-tools` behind the UART bridge

Milestone 0 proved the Nextion display can be emulated as a separate subsystem the
firmware talks to over a serial-compatible interface. This milestone takes the
PRD's named "preferred starting point" — `nextion-tools`
(https://github.com/jamesmulcahy/nextion-tools, PyPI v0.2.0, alpha) — and slots
it **behind the exact same seam** the stand-in core uses, so nothing above the
bridge changes.

`nspanel/nextion_tools_adapter.py` gives `NextionToolsAdapter`, which duck-types
`NextionEmulator` (`feed`/`drain`/`touch` plus the `.hmi`/`.brightness`/
`.asleep`/`.tft_flash`/`.touch_log` attributes `UartBridge` and `run_emulator.py`
read). When `nextion-tools` is importable and a `Project` can be built from the
`Hmi`, the protocol engine is the real `nextion_tools.emu.Display` (the NSPanel's
`NX4832F035` display model); otherwise it falls back to the stand-in core,
unchanged. `backend` reports which engine is live and `reason` explains a fallback,
so the wiring can be asserted honestly.

## What this proves

| PRD | Requirement | Status here |
|-----|-------------|-------------|
| DISP-03 | Accept Nextion UART commands | ✅ real `Display` speaks the serial protocol (see checks) |
| DISP-04 | Maintain page/component/attribute state | ✅ `page`, `txt`, `val` update real `Display` state |
| DISP-05 | Simulate touch, send UART responses | ✅ real `0x65` press/release frames |
| DISP-07 | Simulate `.TFT` upload protocol + ack | ✅ `whmi-wri` fills `Display.flash`, upload completes |
| — | Plug the real emulator behind the bridge | ✅ `feed`/`drain`/`touch` seam + core fallback |

The real engine and the stand-in core speak **different frame terminators**
(`0xFF 0xFF 0xFF` vs `0x00`), so the core is **never** mirror-fed under the real
engine: it stays the static inspection model the browser render reads and the
fallback engine when `nextion-tools` is absent.

## Files

```
nspanel/
  nextion_tools_adapter.py  NextionToolsAdapter (the seam) + project_from_hmi()
                             (builds a real nextion-tools Project from the core Hmi)
  __init__.py              now also exports NextionToolsAdapter, project_from_hmi
run_emulator.py            --backend auto|tools|core (default auto); prints which engine is live
tests/
  test_milestone0b.py      seam + fallback always run; real-engine checks gated on import
```

## Run it

```
# self-check: seam + fallback always; real-engine checks run only when nextion-tools
# is importable (they are recorded SKIP, never faked, when it is not).
python3 tests/test_milestone0b.py

# enable the real engine (either works):
pip install nextion-tools                          # if pip is available
PYTHONPATH=/path/to/vendored/nextion_tools python3 tests/test_milestone0b.py

# interactive: --backend auto picks the real engine when importable, else the core
python3 run_emulator.py --backend auto    # prints "Backend: nextion-tools" or "nextion-core"
```

With `nextion-tools` absent the self-check reports `19/19 passed, 0 skipped`
(fallback only). With it present it reports `32/32 passed` — the extra 13 assert the
real engine: silent success at `bkcmd=2`, `0x71` 4-byte LE `get` replies, `0x1A`
invalid frames, `display.errors` recording, `0x65` press/release on the current
page, off-page touch as a no-op, `whmi-wri` upload filling `flash`, `power_cycle`
resetting to defaults, and `scene()`.

## Asset gap (important)

The real NSPanel `.HMI`/`.TFT` assets are still **not** in the repo. Because
`nextion-tools` loads the Editor's binary `.HMI` format (and its `hmi_builder` lives
in that project's `tests/`, not the installed wheel), the adapter builds a real
`nextion-tools` `Project` from the stand-in `Hmi` via `project_from_hmi()` — adding
each component a rect (so the display can place it and `press()` has an area to hit)
and, for buttons, `sendkey=3` (report press+release as `0x65` frames).

That stand-in **plays the real asset's role**: it is a genuine `nextion-tools`
`Project` the real `Display` loads and drives, not a fake of the real engine. A real
`.HMI` can be loaded instead of the built one by passing its path:
`NextionToolsAdapter(hmi, hmi_path="real.hmi")`. Until the real asset is obtained,
compatibility is validated against the stand-in HMI, not the NSPanel's.

## What this does NOT yet guarantee

- It does **not** validate against the real NSPanel `.HMI`/`.TFT`; that asset is
  still missing (the builder stands in for it, honestly labelled as such).
- `nextion-tools` is **alpha**: HMI-script execution and pixel rendering carry
  documented limitations. The adapter runs with `scripts=True` and falls back to
  `scripts=False` (structure without code) on `UnsupportedCode`; the `scene()` /
  `snapshot()` / `save_png()` surface needs `[images]` (numpy + Pillow) which is not
  installed, so visual rendering is not exercised here.
- The real `.TFT` upload is driven through the bootloader `whmi-wri` path in the
  emulator; it is not yet a physical-display upload.

## Fallback is honest, not silent

`NextionToolsAdapter` always constructs the core (the fallback + inspection model),
so the adapter works in every environment. `backend` is `"nextion-tools"` only when
the real engine actually came up; otherwise it is `"nextion-core"` with a non-empty
`reason` (e.g. `ModuleNotFoundError`). The self-check asserts this: when
`nextion-tools` is absent, `prefer="auto"` falls back and `prefer="tools"` raises;
when present, `prefer="tools"` brings the real engine up.
