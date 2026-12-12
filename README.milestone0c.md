# Milestone 0c — timers + page/component events (DISP-06)

Milestone 0 left DISP-06 as `⚠️ partial: page change only` — the core could switch
pages but had no timer or event engine. This milestone adds the event layer to the
core so the display can run periodic work and react to pages and touches, and a
running deployment can drive that work.

`nspanel/nextion_core.py` now fires three event kinds — `page` (on `page N`),
`touch` (on `touch()`) and `timer` (on a tick) — and runs handlers registered with
`on_event(kind, handler)`. A handler is called `fn(kind, name, emu)` and may drive
the display back through its `emu` argument (e.g. feed a `page` command). Every
event is recorded in `event_log` as a `(kind, name)` tuple. Nextion's built-in
timer objects `timer0..timer7` are recognised in command dispatch: `timerN=<ms>`
starts/re-arms a periodic timer, `timerN=0` stops it, and `tick(ms)` advances the
timers and fires each that elapses (re-armed for the next period).

A deployment drives firing with `UartBridge.advance(ms)` — a periodic tick that a
running `run_emulator.py` loop calls every 0.5 s, pushing any handler-driven output
to the MCU. The real-engine path (`NextionToolsAdapter`) delegates: `on_event` and
`event_log` reach the core, and `tick(ms)` returns `self._pump()` when the real
`nextion-tools` `Display` is live (it fires its own timers while idling), else the
core's `tick`.

## What this proves

| PRD | Requirement | Status here |
|-----|-------------|-------------|
| DISP-06 | Timers, page events, component events | ✅ page/touch/timer events + `timer0..7` in the core |
| DISP-06 | HMI scripts | ➖ still out of scope — arbitrary `.TFT` execution is DISP-09 |
| — | A handler can drive the display | ✅ a timer handler feeds `page 0`, read back over the wire |
| — | Timers reachable in a deployment | ✅ `UartBridge.advance(ms)` fires timers and pushes output |

The engine is the **fallback/inspection core's** event model. It is a genuine,
deterministic timer + event loop (periodic re-arm, stop, wildcard handlers,
reentrancy-safe handler-driven feeds), not a fake: a timer that fires really
changes firmware-visible state, proven end-to-end in the over-the-wire check.

## Files

```
nspanel/
  nextion_core.py           + on_event / _fire / _do_timer / tick; page+touch fire
                            events; timer0..7 dispatched; feed() is reentrancy-safe
                            so a handler's output reaches the caller's drain
  nextion_tools_adapter.py  + on_event / tick / event_log (delegate to core; tick
                            returns _pump() under the real engine)
  uart_bridge.py            + advance(ms): fire the display's timers, push output
run_emulator.py             main loop calls bridge.advance(500) every 0.5 s
tests/
  test_milestone0c.py       core events/timers; adapter seam; over-the-wire timer-driven state
```

## Run it

```
# self-check: host-side, no pip / no Docker / no nextion-tools needed
python3 tests/test_milestone0c.py

# interactive: the deployment loop fires display timers every 0.5 s
python3 run_emulator.py            # timers set via the bridge now fire in a running loop
```

With nothing else installed the self-check reports `19/19 passed` — 11 core-level
(page/touch/timer firing, periodic re-arm, `timer0=0` stop, non-numeric → error,
a timer handler driving the display, the `*` wildcard), 4 adapter-seam
(`on_event`/`tick`/`event_log` delegate to the core) and 1 over-the-wire
(`bridge.advance` fires a timer whose handler flips `led0.val`, read back via
`get led0.val`).

## What this does NOT yet guarantee

- **HMI-script execution** (running the compiled page scripts of a real `.TFT`) is
  still out of scope — that is DISP-09. The events here are the *protocol-level*
  events Nextion raises (page change, touch, built-in timers); they do **not**
  evaluate `.TFT` script bodies.
- The event/timer model lives in the **fallback core**. In real `nextion-tools`
  mode the engine fires its own timers while idling, so `event_log` stays empty and
  `advance` is a no-op drain — that path is not exercised here (no real engine).
- **One fire per `tick` per timer**, re-armed for the next period, is a deliberate
  shortcut for a deployment that ticks at a fixed cadence (`run_emulator.py` every
  0.5 s). A timer whose period is shorter than the tick cadence cannot fire faster
  than the cadence. `shortcut: <period must be >= tick cadence>`, `<upgrade to a
  high-resolution scheduler if sub-cadence firing is needed>`.
- `timer0..7` are Nextion's fixed built-ins; the value is parsed decimal-then-hex,
  mirroring the core's `val` handling, so a non-numeric value (e.g. `timer0=xyz`)
  is rejected with `error` just as a bad component value would be.
