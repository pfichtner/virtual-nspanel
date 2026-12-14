"""Milestone 0b: wire nextion-tools behind the UART bridge.

This is the "preferred starting point" the PRD names (PRD 3.2 / 10): a real Nextion
emulator. It plugs into the *same seam* the stand-in core does -- the feed()/drain()/
touch() surface UartBridge and run_emulator.py expect -- so nothing above the bridge
changes.

NextionToolsAdapter is duck-typed to NextionEmulator. When nextion-tools is importable
and a Project can be built from the Hmi, the protocol engine is the real
`nextion_tools.emu.Display` (the NSPanel's NX4832F035 display model); otherwise it
falls back to the stand-in core, unchanged. `backend` reports which is active and
`reason` explains a fallback, so a test can assert the wiring honestly.

Asset gap: the real NSPanel .HMI/.TFT are not in the repo yet, so project_from_hmi()
builds a real nextion-tools Project (the Editor's .HMI binary) from the stand-in Hmi
model. That is the stand-in playing the real asset's role until the asset arrives; a
real .HMI can be loaded instead by passing its path to NextionToolsAdapter(hmi, hmi_path=...).

The core (nextion_core.NextionEmulator) is always constructed: it is the fallback
engine and the static inspection model (.hmi / .brightness / .asleep / .tft_flash that
run_emulator.py's browser render reads). The two engines use different frame
terminators (\x00 vs FF FF FF), so the core is never mirror-fed under the real engine.
"""

from __future__ import annotations

import re
import struct
import threading

from .lui import LuiShim, decode_stream, demux_incoming, encode_frame
from .nextion_core import NextionEmulator

# Nextion .HMI binary-layout constants (verified against nextion_tools 0.2.0,
# nextion_tools.hmi). Hardcoded so the builder has no import-time dependency on
# nextion-tools; project_from_hmi only runs when the real engine is brought up.
PAGE_HEADER = 56
PAGE_TYPE = 121

# report_display shim (Milestone 3): when the real HMI's scripts cannot run
# fully (partial-scripts bring-up below; the MCU-side `call` is swallowed by
# nextion-tools either way), the display never answers the firmware's
# `call report_display` with its settings report, version_tft stays empty,
# and the firmware's wakeup() refuses to leave the boot page. The frames
# below are byte-exact what the shipped HMI's report_display macro sends
# (printh 91/92/93 custom-sensor protocol of ESPHome's Nextion component):
# numeric keys display_mode/hard_coded_mode/magic_flag/status_page_pinned,
# text key tft_version (boot.version.txt), then the display_report close.
# Values are the shipped landscape HMI's: EU mode 1 (also hard-coded),
# EEPROM magic present, status page not pinned, TFT v2026.12.0.
# shortcut: constants for the shipped HMI, upgrade to reading them from the
# loaded Project (Program.s hard_coded_display_mode, boot.version.txt) if a
# different HMI is ever run with scripts off.
REPORT_DISPLAY_NUMBERS = (("display_mode", 1), ("hard_coded_mode", 1),
                          ("magic_flag", 1), ("status_page_pinned", 0))
REPORT_DISPLAY_TFT_VERSION = "2026.12.0"


def report_display_frames():
    # Wire format per the macro (and ESPHome's parser, nextion.cpp):
    # 0x91 <key> 00 <int32 LE> FF FF FF   (prints <intvar> sends the 4-byte
    #   value; the 0x91 parser rejects anything but exactly 4 bytes after
    #   the key's NUL -- ASCII digits land in "Bad sensor data (0x91)")
    # 0x92 <key> 00 <text> 00 FF FF FF
    # 0x93 <key> 00 01 FF FF FF           (the close frame's value byte)
    out = bytearray()
    for key, val in REPORT_DISPLAY_NUMBERS:
        out += b"\x91" + key.encode() + b"\x00" + int(val).to_bytes(4, "little") + b"\xff\xff\xff"
    out += b"\x92tft_version\x00" + REPORT_DISPLAY_TFT_VERSION.encode() + b"\x00\xff\xff\xff"
    out += b"\x93display_report\x00\x01\xff\xff\xff"
    return bytes(out)


def page_report_frame(page_id):
    """0x66 current-page frame (the reply to `sendme`, protocol.CURRENT_PAGE).

    Partial-scripts shim (Milestone 3 follow-up): with the real HMI's page-load
    code not running, nothing tells the firmware that an MCU `page` command
    changed the page -- ESPHome's on_page only fires on a 0x66 frame, so
    its Current Page sensor stays on "boot" forever even though the
    display sits on "home" after wake-up. Mirrors report_display_frames:
    emit what the shipped HMI's scripts would have sent, only when scripts
    are off (with scripts on, the HMI's own sendme replies itself).
    """
    return b"\x66" + bytes([page_id]) + b"\xff\xff\xff"
STRING_ATTRS = frozenset({"objname", "txt", "path", "from", "val0", "val1"})
_DATA_START = 0x1000

# Core Hmi type name -> Nextion object type id (the int the .HMI binary stores).
_TYPE = {
    "button": 98, "text": 116, "textarea": 116, "led": 53, "slider": 1, "tft": 116,
    "checkbox": 90, "combobox": 110, "progress": 114, "template": 100,
    "touch_button": 108, "": 116,
}


class _InProcessTransport:
    """A nextion_tools Transport bridging an in-process Display behind feed()/drain().

    The MCU's bytes arrive via feed_input() (delivered to the display's on_data
    callback); the display's replies leave through send() into `out`, which the
    adapter drains. This keeps the display's own threaded output loop intact while
    presenting a synchronous feed()/drain() to UartBridge.
    """

    def __init__(self):
        self._on_data = None
        self._on_disconnect = None
        self.out = bytearray()
        self._lock = threading.Lock()
        self._closed = False

    def start(self, on_data, on_connect=None, on_disconnect=None):
        self._on_data = on_data
        self._on_disconnect = on_disconnect or (lambda: None)

    @property
    def connected(self):
        return not self._closed

    def send(self, data):
        with self._lock:
            self.out += data

    def feed_input(self, data):
        if self._on_data is not None:
            self._on_data(data)

    def take(self):
        with self._lock:
            data = bytes(self.out)
            self.out = bytearray()
            return data

    def close(self):
        self._closed = True
        self._on_data = None
        self._on_disconnect = None


# ---- build a real nextion-tools Project from the stand-in Hmi ------------------

def _record(name, value):
    if name in STRING_ATTRS:
        raw = value.encode("utf-8") + b"\0"
    else:
        raw = int(value).to_bytes(4 if name not in ("type", "id", "vscope", "sendkey") else 1, "little")
    body = name.encode("latin1").ljust(16, b"\0") + raw
    return struct.pack("<I", len(body)) + body


def _marker_and_code(event, lines):
    marker = ("codes%s-%d" % (event, len(lines))).encode("latin1")
    out = struct.pack("<I", len(marker)) + marker
    for line in lines:
        out += struct.pack("<I", len(line.encode("utf-8"))) + line.encode("utf-8")
    return out


def _component_bytes(c, cid):
    attrs = {"objname": c["name"], "type": c["type"], "id": cid if c["id"] is None else c["id"]}
    attrs.update(c["attrs"])
    out = b"".join(_record(k, v) for k, v in attrs.items())
    out += b"".join(_marker_and_code(e, lines) for e, lines in c["events"].items())
    return out + struct.pack("<I", 0)


def _page_block(p):
    comps = [{"name": p["name"], "type": PAGE_TYPE, "attrs": {"vscope": 0},
              "events": p.get("events", {}), "id": None}] + p["components"]
    bodies = [_component_bytes(c, i) for i, c in enumerate(comps)]
    table = b""
    offset = 12 * len(bodies)
    for body in bodies:
        table += struct.pack("<III", offset, len(body), 0)
        offset += len(body)
    header = bytearray(PAGE_HEADER)
    total = PAGE_HEADER + len(table) + sum(len(b) for b in bodies)
    struct.pack_into("<III", header, 4, total, PAGE_HEADER, len(bodies))
    header[24:40] = p["name"].encode("latin1").ljust(16, b"\0")
    return bytes(header) + table + b"".join(bodies)


def _build(pages):
    blocks = {}
    resources = []
    for i, p in enumerate(pages):
        block = p.get("block") or ("%d.pa" % (len(pages) - 1 - i))
        resources.append(block)
        blocks[block] = _page_block(p)
    for name in resources:
        blocks.setdefault(name, b"\0" * 16)
    main = bytearray(96 + 16 * len(resources))
    struct.pack_into("<I", main, 28, len(resources))
    for i, name in enumerate(resources):
        main[96 + 16 * i + 8:96 + 16 * i + 16] = name.encode("latin1").ljust(8, b"\0")[:8]
    blocks["main.HMI"] = bytes(main)
    entries = [(name, data, 0) for name, data in blocks.items()]
    directory = struct.pack("<I", len(entries))
    payload = b""
    for name, data, flags in entries:
        directory += name.encode("latin1").ljust(16, b"\0") + \
            struct.pack("<III", _DATA_START + len(payload), len(data), flags)
        payload += data
    return directory.ljust(_DATA_START, b"\0") + payload


def project_from_hmi(hmi):
    """Build a real nextion_tools Project (the Editor's .HMI binary) from a core Hmi.

    Each component gets a rect (so the display can place it and press() has an area to
    hit) and, for buttons, sendkey=3 (report press+release as 0x65 frames).
    """
    from nextion_tools.hmi import Project

    pages = []
    for p in sorted(hmi.pages.values(), key=lambda x: x.id):
        comps = []
        for i, c in enumerate(p.components.values()):
            attrs = {"val": int(c.val or 0)}
            if c.txt:
                attrs["txt"] = c.txt
            # a rect so the display can place the component and press() has something to hit
            attrs["x"] = 10
            attrs["y"] = 10 + i * 50
            attrs["w"] = 120
            attrs["h"] = 40
            attrs["type"] = _TYPE.get(c.type, 116)
            if c.type == "button":
                attrs["sendkey"] = 3
            for k, v in c.extra.items():
                if k in ("x", "y", "w", "h", "val", "txt", "type", "sendkey"):
                    continue
                try:
                    attrs[k] = int(v)
                except (TypeError, ValueError):
                    attrs[k] = str(v)
            comps.append({"name": c.name, "type": attrs["type"], "attrs": attrs,
                          "events": {}, "id": None})
        pages.append({"name": p.name, "components": comps, "events": {}, "block": None})
    return Project.parse(_build(pages))


# --- partial HMI scripts -------------------------------------------------------
#
# Browser clicks must change the display. With scripts=False the whole HMI
# event set is dead: local navigation (`page entitypage01` on bt_entities.up,
# `page notification` on bt_notific.up, the button01-07 click timers that
# `printh` back to the ESP32, every back button ...) never runs, so a click
# sends its 0x65 frame yet nothing visibly happens -- NSPanel-Easy firmware
# has no on_touch handlers for those components; the HMI scripts *are* the
# navigation. Measured on the shipped landscape HMI: 447 non-empty events,
# 145 refused by the interpreter, almost all for one unsupported line each
# (`call`, `covx`, `wepo`, `sendme`, drawing ops, a `for` block, a `&`/`<<`
# expression). Dropping just those lines/blocks lets the supported events --
# including every page navigation -- compile and run. Degradation stays
# explicit: dropped/skipped counts are reported at startup, and an event that
# still cannot compile (brace breakage) becomes a no-op override instead of
# taking the rest down with it.

def _event_key(where):
    """compile_hmi error where ->_override key (strip the ' line N' suffix)."""
    return re.sub(r" line \d+$", "", where)


def _drop_lines(lines, idx):
    """`lines` without line idx; a `for(...)` line takes its braced block."""
    if not lines[idx].strip().startswith("for("):
        return lines[:idx] + lines[idx + 1:]
    depth, seen, j = 0, False, idx
    while j < len(lines):
        depth += lines[j].count("{") - lines[j].count("}")
        seen = seen or "{" in lines[j]
        j += 1
        if seen and depth <= 0:
            break
    return lines[:idx] + lines[j:]


def _drop_unsupported(project):
    """Drop unsupported lines/blocks from project events in place.

    Returns (dropped, broken): lines/blocks removed, and event keys
    ("page.component.event") that still cannot compile and must be overridden
    with a no-op. Program.s is left alone (the caller overrides it).
    """
    from nextion_tools.emu.script import compile_hmi

    pages = {p.name: p for p in project.pages}
    dropped, broken = 0, set()
    for _ in range(40):
        errors = [e for e in compile_hmi(project).errors
                  if _event_key(e.where) != "Program.s"
                  and _event_key(e.where) not in broken]
        if not errors:
            break
        acted = False
        for e in errors:
            key = _event_key(e.where)
            parts = key.split(".")
            comp = None
            if len(parts) == 3 and parts[0] in pages:
                comp = next((c for c in pages[parts[0]].components
                             if c.name == parts[1]), None)
            lines = list(comp.events.get(parts[2]) or []) if comp is not None else None
            target = (e.line or "").strip()
            idx = None
            if lines:
                idx = next((i for i, l in enumerate(lines) if l.strip() == target), None)
                if idx is None and target:
                    hits = [i for i, l in enumerate(lines) if target in l]
                    idx = hits[0] if len(hits) == 1 else None
            if not lines or idx is None or lines[idx].strip() in ("{", "}"):
                broken.add(key)
                continue
            comp.events[parts[2]] = _drop_lines(lines, idx)
            dropped += 1
            acted = True
        if not acted:
            break
    else:
        broken.update(_event_key(e.where) for e in compile_hmi(project).errors)
    return dropped, sorted(broken - {"Program.s"})


def _program_globals(program_lines):
    """Program.s `int name=val,...` declarations -> {name: val} (its defaults)."""
    out = {}
    for line in program_lines or []:
        m = re.match(r"\s*int\s+(.+)$", line.split("//")[0])
        if not m:
            continue
        for decl in m.group(1).split(","):
            name, _, val = decl.partition("=")
            try:
                out[name.strip()] = int(val.strip())
            except ValueError:
                pass
    return out


def _program_shim(defaults):
    """Stand in for Program.s: seed its globals. With no EEPROM magic the
    real Program.s also falls back to hard_coded_display_mode (1=EU here);
    its `repo`/`wepo` EEPROM ops and startup page jump are not replayed --
    the firmware owns paging once connected, exactly as in the scripts-off
    bring-up measured in Milestone 2/3."""
    def shim(display):
        display.globals.update(defaults)
        if "hard_coded_display_mode" in defaults:
            display.globals["display_mode"] = defaults["hard_coded_display_mode"]
    return shim


def _skip_event(display):
    """No-op override for an event that still cannot compile after dropping."""
    pass


def _resolve_page_globals(display, project):
    """Make script `page <global>` navigate by the global's current value.

    nextion-tools' script host passes the page argument through as a literal
    name, so `page home_page_id` (every back button) tries to show a page
    literally called "home_page_id". On hardware the argument is an
    expression: the firmware sets home_page_id/wakeup_page_id over UART
    (they select home vs home_simple), so resolve a bare global name to the
    page name for its current id at run time. Best-effort wrap of the
    interpreter's host instruction hook; if the upstream shape changes,
    literal-page navigation still works without it.
    """
    by_id = {p.id: p.name for p in project.pages}
    host = getattr(getattr(display, "_interpreter", None), "host", None)
    if host is None or not hasattr(host, "instruction"):
        return
    orig = host.instruction

    def instruction(keyword, *args):
        if (keyword == "page" and args and isinstance(args[0], str)
                and args[0] in display.globals):
            name = by_id.get(display.globals[args[0]])
            if name is not None:
                return orig(keyword, name)
        return orig(keyword, *args)

    host.instruction = instruction


class NextionToolsAdapter:
    """Drive the real nextion-tools Display behind the bridge, with a core fallback.

    Duck-types NextionEmulator: feed()/drain()/touch() plus the .hmi / .brightness /
    .asleep / .tft_flash / .touch_log attributes UartBridge and run_emulator.py read.
    prefer: "auto" tries the real engine and falls back on any error; "tools" forces it
    (raises if unavailable); "core" forces the stand-in.
    """

    def __init__(self, hmi, hmi_path=None, prefer="auto", timeout=3.0, hold=0.05, lui=True):
        self.hmi = hmi
        self._hmi_path = hmi_path
        self._lui_enabled = lui
        self.lui = None              # LuiShim when the loaded project is LUI-shaped
        self._lui_inbuf = b""
        self._lui_pending_out = b""
        # Serializes every LUI entry point (feed/drain/tick/touch/boot run on
        # different threads: UART bridge vs the periodic tick): the shim's
        # stream buffers (_outbuf/_lui_inbuf/_lui_pending_out) are not
        # thread-safe, and a lost update splices frame fragments together.
        self._lui_lock = threading.RLock()
        self._core = NextionEmulator(hmi)
        self.timeout = timeout
        self.hold = hold
        self._transport = None
        self._display = None
        self._scripts_off = False   # True only on the full scripts=False fallback
        self._shimmed = False       # scripts partial or off: report shims stay on
        self._feed_tail = b""
        self._last_page_reported = None   # 0x66 shim baseline
        self._touch_log = []
        self.backend = "nextion-core"
        self.reason = ""
        if prefer == "tools":
            self._bring_up()
        elif prefer == "auto":
            try:
                self._bring_up()
            except Exception as e:
                self.reason = "nextion-tools unavailable or unloadable: %r" % (e,)

    @property
    def real(self):
        return self._display is not None

    def _bring_up(self):
        from nextion_tools.emu import Display, UnsupportedCode

        if self._hmi_path:
            from nextion_tools.hmi import Project
            project = Project.load(self._hmi_path)
        else:
            project = project_from_hmi(self.hmi)
        tr = _InProcessTransport()
        defaults = _program_globals(getattr(project, "program", None))
        # LUI shim extraction MUST happen now, before _drop_unsupported()
        # strips unsupported lines (covx/btlen/crcput*) from the project
        # events in place: the shim interprets that very code. Detection
        # failure must never break the NSPanel-Easy path, hence the guard.
        lui_shim = None
        if self._lui_enabled:
            try:
                _pages = getattr(project, "pages", None) or []
                if LuiShim.is_lui_project(_pages):
                    lui_shim = LuiShim.from_project(_pages, globals_defaults=defaults)
            except Exception as e:
                print("[nextion] LUI shim unavailable: %r" % (e,), flush=True)
        try:
            # Partial scripts: drop only the lines/blocks the interpreter
            # refuses, skip events that still will not compile, and shim
            # Program.s (its `repo`/`wepo` EEPROM ops are unsupported). The
            # supported events -- navigation above all -- then run for real,
            # so a browser click changes the page as on hardware.
            dropped, broken = _drop_unsupported(project)
            overrides = {"Program.s": _program_shim(defaults)}
            for where in broken:
                overrides[where] = _skip_event
            disp = Display(tr, hmi=project, scripts=True, overrides=overrides)
            _resolve_page_globals(disp, project)
            # Program.s itself only runs on boot()/rest; seed its globals now
            # so page-load code sees what hardware power-on would have set.
            disp.globals.update(defaults)
            if "hard_coded_display_mode" in defaults:
                disp.globals["display_mode"] = defaults["hard_coded_display_mode"]
            if dropped or broken:
                self._shimmed = True
                self.reason = (
                    "HMI scripts partial: %d unsupported lines/blocks dropped, "
                    "%d events skipped; supported events run (browser clicks "
                    "navigate), Program.s globals shimmed" % (dropped, len(broken)))
                print("[nextion-tools] %s" % self.reason, flush=True)
        except UnsupportedCode as e:
            # Last resort: load the structure and skip the code (as the docs
            # suggest) rather than drop the HMI. Degraded, not silent: say
            # how much was skipped.
            msg = str(e)
            try:
                count = int(msg.split()[0])
            except (ValueError, IndexError):
                count = msg.count(" line ")
            self.reason = "HMI scripts off: %d events unsupported by the interpreter" % count
            self._scripts_off = True
            self._shimmed = True
            print("[nextion-tools] %s; structure loaded without scripts" % self.reason, flush=True)
            disp = Display(tr, hmi=project, scripts=False)
        self._transport = tr
        self._display = disp
        self.backend = "nextion-tools"
        # LUI shim (Milestone 7): the Lovelace UI .HMI drives its pages from
        # 55 BB-framed payloads parsed by tmSerial handlers that nextion-tools
        # cannot run (no reparse mode / u[] buffer). Detect that project shape
        # and interpret the extracted handlers in LuiShim instead. Detection
        # failure must never break the NSPanel-Easy path, hence the guard.
        if lui_shim is not None:
            self.lui = lui_shim
            self.lui.current_page = disp.page
            print("[nextion] LUI shim active: %d instruction blocks extracted"
                  % len(self.lui.blocks), flush=True)

    # --- protocol surface (what UartBridge calls) ---

    def feed(self, data):
        if self.real:
            if self.lui is not None:
                with self._lui_lock:
                    return self._feed_lui(data)
            self._transport.feed_input(data)         # MCU -> display
            if self._shimmed:
                # Answer `call report_display` the way the macro would (see
                # report_display_frames): the MCU-side `call` is swallowed by
                # nextion-tools even with scripts on. Tail buffer survives
                # TCP chunking. Active whenever scripts are partial or off.
                combined = self._feed_tail + data
                self._feed_tail = combined[-32:]
                if b"call report_display" in combined:
                    self._transport.send(report_display_frames())
                    print("[nextion] answered 'call report_display' "
                          "(report_display shim)", flush=True)
            return self._with_page_report(self._pump())
        return self._core.feed(data)

    def _feed_lui(self, data):
        """LUI mode: demux 55 BB payloads from plain Nextion commands.

        Payloads are executed by the LuiShim interpreter, whose emitted
        commands are fed to the Display in order (page first, then the sets
        its handler produced). Plain commands (recmod=1, dim=..., raw page)
        pass through untouched, exactly as a Berry driver would send them.
        """
        items, self._lui_inbuf = demux_incoming(self._lui_inbuf + bytes(data))
        try:
            if self._display.page:
                self.lui.current_page = self._display.page
        except Exception:
            pass
        for kind, val in items:
            if kind == "nx":
                if val.strip():
                    self._transport.feed_input(val + b"\xff\xff\xff")
                    if val.strip() == b"recmod=1":
                        self._maybe_synthesize_startup()
                continue
            for cmd in self.lui.handle(val):
                self._transport.feed_input(cmd.encode("utf-8", "ignore") + b"\xff\xff\xff")
        return self._pump()

    def _maybe_synthesize_startup(self):
        """Emit `event,startup,<tVersion>,eu` on Berry bring-up (pageStartup).

        On hardware pageStartup's tmSpinner timer clicks bSendStartup every
        spinner cycle to (re)send the startup event; `click`/`xpic`/
        `doevents` do not survive partial-scripts bring-up, so it never
        fires here and the manager would wait forever. The Berry driver's
        own recmod=1 bring-up while the display sits on the boot page is
        the faithful trigger.
        """
        try:
            if self.lui.current_page != "pageStartup":
                return
            ver = self._display.value("pageStartup.tVersion.txt") or ""
        except Exception:
            return
        self._lui_pending_out += encode_frame("event,startup,%s,eu" % ver)

    def drain(self):
        if self.real:
            if self.lui is not None:
                with self._lui_lock:
                    return self._with_page_report(self._pump())
            return self._with_page_report(self._pump())
        return self._core.drain()

    def _with_page_report(self, data):
        """Append a 0x66 frame if the engine's page changed (shimmed scripts).

        Page-load `sendme` lines are among those the interpreter refuses, so
        with partial scripts (or scripts off) nothing else reports page
        changes to the firmware. The first observation only sets the
        baseline: a page jumped to before any firmware is connected
        (run_emulator --start-page) must not emit a stale report, and the
        firmware's own `sendme` at setup already syncs it from there.
        """
        if not (self.real and self._shimmed) or self.lui is not None:
            return data
        page = self._display.page
        if not page or page == self._last_page_reported:
            return data
        first = self._last_page_reported is None
        self._last_page_reported = page
        if first:
            return data
        try:
            pid = self._display.page_id(page)
        except Exception:
            return data
        print("[nextion] page changed -> %r (id %d); 0x66 shim" % (page, pid),
              flush=True)
        return data + page_report_frame(pid)

    def _pump(self):
        try:
            self._display.wait_until_idle(self.timeout)
        except Exception:
            pass
        raw = self._transport.take()
        if self.lui is not None:
            # Repair printh-emitted LUI frames (zero len/CRC words) and keep
            # anything touch() synthesized in order ahead of fresh output.
            out = self._lui_pending_out + self.lui.normalize_stream(raw)
            self._lui_pending_out = b""
            return out
        return raw

    def touch(self, name):
        if self.lui is not None and self.real:
            with self._lui_lock:
                self._touch_lui(name)
            self._touch_log.append(name)
            return
        if not self._has(name):
            return
        if self.real:
            try:
                # a real display only sees the current page; an off-page/covered/hidden
                # component is a no-op, as on hardware.
                self._display.press(name, hold=self.hold)
                self._display.wait_until_idle(self.timeout)
            except Exception:
                pass
        else:
            self._core.touch(name)
        self._touch_log.append(name)

    def _touch_lui(self, name):
        """LUI touch: press on the real display, then guarantee an event frame.

        The press runs the HMI's own code first (local effects, navigation);
        whatever it prints is normalized by _pump. If no complete event frame
        came out (the send lines are usually dropped unsupported code), the
        shim interprets the component's touch code itself and synthesizes
        the frame the Berry driver would have published as CustomRecv.
        """
        page = None
        values = {}
        try:
            page = self._display.page
            prefix = (page or "") + "."
            for key, val in list(self._display.components.items()):
                if prefix and key.startswith(prefix):
                    comp, _, attr = key[len(prefix):].partition(".")
                    # vaTap is owned by the shim's persistent state (see
                    # LuiShim.touch_payload); never seed it from the Display.
                    if comp and attr and (comp, attr) != ("vaTap", "val"):
                        values[(comp, attr)] = val
            self._display.press(name, hold=self.hold)
            self._display.wait_until_idle(self.timeout)
        except Exception:
            pass
        raw = self._transport.take()
        normalized = self.lui.normalize_stream(raw)
        if not page:
            self._lui_pending_out += normalized
            return
        # Refresh values post-press (sliders/taps move .val during the press).
        try:
            prefix = page + "."
            for key, val in list(self._display.components.items()):
                if key.startswith(prefix):
                    comp, _, attr = key[len(prefix):].partition(".")
                    if comp and attr and (comp, attr) != ("vaTap", "val"):
                        values[(comp, attr)] = val
        except Exception:
            pass
        payload, cmds = self.lui.touch_payload(page, name, values)
        for cmd in cmds:
            try:
                self._transport.feed_input(cmd.encode("utf-8", "ignore") + b"\xff\xff\xff")
            except Exception:
                pass
        if payload:
            # Prefer the shim's frame: the Display's own printh output is
            # built by partially dropped code (covx/btlen missing), so its
            # payload text can be stale. Keep any non-event bytes it made.
            kept, rest = [], normalized
            while True:
                frames, rest2 = decode_stream(rest)
                if not frames:
                    break
                kept.append(frames[0])
                rest = rest2
                if not rest.startswith(b"\x55\xbb"):
                    break
            non_event = b"".join(encode_frame(p) for p in kept if not p.startswith("event,"))
            self._lui_pending_out += non_event + rest + encode_frame(payload)
        else:
            self._lui_pending_out += normalized

    def boot(self):
        if self.real:
            if self.lui is not None:
                with self._lui_lock:
                    self._display.boot()
                    return self._pump()
            self._display.boot()
            return self._pump()
        return self._core.drain()

    def close(self):
        if self._transport is not None:
            self._transport.close()
        if self._display is not None:
            try:
                self._display.close()
            except Exception:
                pass

    def on_event(self, kind, handler):
        self._core.on_event(kind, handler)

    def tick(self, ms):
        if self.real:
            if self.lui is not None:
                with self._lui_lock:
                    return self._pump()
            return self._pump()         # real engine fires its own timers while idling
        return self._core.tick(ms)

    @property
    def event_log(self):
        return self._core.event_log

    # --- inspection surface (what run_emulator.py's render reads) ---

    @property
    def tft_flash(self):
        return bytes(self._display.flash) if self.real else self._core.tft_flash

    @property
    def brightness(self):
        return self._core.brightness

    @property
    def asleep(self):
        return self._core.asleep

    @property
    def touch_log(self):
        return self._touch_log

    def _has(self, name):
        return any(name in p.components for p in self.hmi.pages.values())
