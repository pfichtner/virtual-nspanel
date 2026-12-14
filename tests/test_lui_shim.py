"""LUI shim checks: the TmSerial handler interpreter in nspanel/lui.py.

Layer 1 (always runs): synthetic duck-typed pages carrying LUI-shaped
tmSerial handlers and touch code. Asserts extraction (is_lui_project,
from_project), navigation, field->component mapping (spstr/covx), the
visible-clock mirror, globals, and touch payload synthesis.

Layer 2 (runs only when nextion-tools is importable AND the fetched LUI
.HMI exists at displays/hmi/nspanel-lui.hmi -- CI fetches it pinned):
builds the real NextionToolsAdapter against the real HMI and drives the
full CustomSend -> render -> touch -> CustomRecv loop, mirroring the
Milestone 0b skip-never-fake convention.

Usage:  python3 tests/test_lui_shim.py
Exits non-zero on any failed check (SKIPs do not fail the run).
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from nspanel.lui import LuiShim, decode_stream, encode_frame

failures = []


def check(label, cond, detail=""):
    if cond:
        print("  ok  %s" % label)
    else:
        failures.append(label)
        print("FAIL  %s  %s" % (label, detail))


# --- synthetic LUI-shaped project ---------------------------------------------

class Comp:
    def __init__(self, name, events=None):
        self.name = name
        self.type = "text"
        self.id = 0
        self.events = events or {}


class Page:
    def __init__(self, name, comps):
        self.name = name
        self.id = 0
        self.components = comps


PAGE_TYPE_BLOCK = """
if(tInstruction.txt=="pageType")
{
  spstr strCommand.txt,tId.txt,"~",1
  if(tId.txt=="screensaver")
  {
    page screensaver
  }
  if(tId.txt=="cardEntities")
  {
    page cardEntities
  }
}
"""

TIME_BLOCK = """
if(tInstruction.txt=="time")
{
  spstr strCommand.txt,pageIcons.vaTime.txt,"~",1
}
"""

TIMEOUT_BLOCK = """
if(tInstruction.txt=="timeout")
{
  spstr strCommand.txt,tTmp.txt,"~",1
  covx tTmp.txt,sleepTimeout,0,0
}
"""

WEATHER_BLOCK = """
if(tInstruction.txt=="weatherUpdate")
{
  spstr strCommand.txt,tMainText.txt,"~",1
  spstr strCommand.txt,tTmp.txt,"~",2
  covx tTmp.txt,tMainIcon.pco,0,0
  spstr strCommand.txt,tSub.txt,"~",3
}
"""

ENTITY_BLOCK = """
if(tInstruction.txt=="entityUpd")
{
  spstr strCommand.txt,tHeading.txt,"~",1
  spstr strCommand.txt,tEntity1.txt,"~",6
}
"""

TC0_DOWN = """
vaTap.val+=1
covx vaTap.val,tTmp.txt,0,0
tSend.txt="event,buttonPress2,screensaver,bExit,"+tTmp.txt
"""


def fake_pages():
    return [
        Page("pageStartup", [
            Comp("tmSerial", {"timer": "\n".join([PAGE_TYPE_BLOCK, TIME_BLOCK, TIMEOUT_BLOCK])}),
            Comp("tId"), Comp("tInstruction"), Comp("strCommand"), Comp("tTmp"),
        ]),
        Page("pageIcons", [Comp("vaTime")]),
        Page("screensaver", [
            Comp("tmSerial", {"timer": "\n".join([PAGE_TYPE_BLOCK, TIME_BLOCK, WEATHER_BLOCK])}),
            Comp("tTime"), Comp("tAMPM"), Comp("tMainText"), Comp("tMainIcon"),
            Comp("tSub"), Comp("tTmp"), Comp("tSend"), Comp("vaTap"),
            Comp("tc0", {"down": TC0_DOWN, "up": "tm0.en=0"}),
            Comp("tInstruction"), Comp("strCommand"),
        ]),
        Page("cardEntities", [
            Comp("tmSerial", {"timer": "\n".join([PAGE_TYPE_BLOCK, ENTITY_BLOCK])}),
            Comp("tHeading"), Comp("tEntity1"),
            Comp("tInstruction"), Comp("strCommand"),
        ]),
    ]


# --- layer 1: interpreter on synthetic pages -----------------------------------

check("is_lui_project true", LuiShim.is_lui_project(fake_pages()))
no_tm = fake_pages()
for pg in no_tm:
    for c in pg.components:
        if c.name == "tmSerial":
            c.name = "tmOther"
check("is_lui_project false w/o tmSerial", not LuiShim.is_lui_project(no_tm))
check("is_lui_project false w/o pages", not LuiShim.is_lui_project(fake_pages()[:2]))

shim = LuiShim.from_project(fake_pages())
check("blocks extracted", ("pageStartup", "pageType") in shim.blocks
      and ("screensaver", "weatherUpdate") in shim.blocks
      and ("cardEntities", "entityUpd") in shim.blocks, repr(sorted(shim.blocks)))

shim.current_page = "pageStartup"
cmds = shim.handle("pageType~screensaver")
check("pageType navigates", "page screensaver" in cmds and shim.current_page == "screensaver",
      repr(cmds))
check("pageType spstr tId", shim.comp_state.get(("pageStartup", "tId", "txt")) == "screensaver")

cmds = shim.handle("time~18:17?PM")
check("time visible mirror", 'tTime.txt="18:17"' in cmds and 'tAMPM.txt="PM"' in cmds, repr(cmds))
check("time hidden store", shim.comp_state.get(("pageIcons", "vaTime", "txt")) == "18:17?PM")

cmds = shim.handle("weatherUpdate~Sunny~17299~Warm front")
check("weather fields", 'tMainText.txt="Sunny"' in cmds and 'tSub.txt="Warm front"' in cmds,
      repr(cmds))
check("weather covx pco", "tMainIcon.pco=17299" in cmds, repr(cmds))

cmds = shim.handle("pageType~cardEntities")
entity_payload = "~".join(["entityUpd", "Kitchen", "button", "navigate.prev", "<",
                             "65535", "Bed Light", "0"])
cmds = shim.handle(entity_payload)
check("entityUpd fields", 'tHeading.txt="Kitchen"' in cmds
      and 'tEntity1.txt="Bed Light"' in cmds, repr(cmds))

shim.current_page = "pageStartup"
cmds = shim.handle("timeout~77")
check("timeout covx global", shim.globals.get("sleepTimeout") == 77, repr(shim.globals))

check("unknown instruction no-op", shim.handle("bogus~x") == [])

shim.current_page = "screensaver"
p1, _ = shim.touch_payload("screensaver", "tc0", {})
p2, _ = shim.touch_payload("screensaver", "tc0", {})
check("touch payload synthesis", p1 == "event,buttonPress2,screensaver,bExit,1"
      and p2 == "event,buttonPress2,screensaver,bExit,2", "%r %r" % (p1, p2))
check("touch no-code component", shim.touch_payload("screensaver", "tTime", {})[0] is None)

# --- layer 2: real adapter against the fetched LUI HMI (skip-never-fake) --------

HMI = os.path.join(ROOT, "displays", "hmi", "nspanel-lui.hmi")
try:
    import nextion_tools  # noqa: F401
    _have_nt = True
except Exception:
    _have_nt = False

if not _have_nt:
    print("[SKIP] layer 2: nextion-tools not importable")
elif not os.path.exists(HMI):
    print("[SKIP] layer 2: LUI HMI not fetched at %s" % HMI)
else:
    from nspanel import Hmi, NextionToolsAdapter

    a = NextionToolsAdapter(Hmi.load(os.path.join(ROOT, "nspanel", "hmi_sample.json")),
                            hmi_path=HMI, prefer="tools")
    check("adapter LUI shim active", a.lui is not None and len(a.lui.blocks) > 100,
          "blocks=%s" % (len(a.lui.blocks) if a.lui else None))
    d = a._display
    out = a.feed(b"recmod=1\xff\xff\xff")
    payloads, _ = decode_stream(out)
    check("recmod on boot page synthesizes startup event",
          any(p.startswith("event,startup,") and p.endswith(",eu") for p in payloads),
          repr(payloads))
    a.touch("bSendStartup")
    payloads, _ = decode_stream(a.drain())
    check("bSendStartup touch synthesizes startup event",
          any(p.startswith("event,startup,") for p in payloads), repr(payloads))
    a.feed(encode_frame("pageType~screensaver"))
    check("CustomSend navigates", d.page == "screensaver", repr(d.page))
    a.feed(encode_frame("time~18:17"))
    check("time renders", d.value("screensaver.tTime.txt") == "18:17",
          repr(d.value("screensaver.tTime.txt")))
    a.feed(encode_frame("pageType~cardEntities"))
    payload = "~".join(["entityUpd", "Kitchen", "button", "navigate.prev", "<",
                        "65535", "", "", "light", "light.bed_light", "A",
                        "17299", "Bed Light", "0"])
    a.feed(encode_frame(payload))
    check("entityUpd renders heading", d.value("cardEntities.tHeading.txt") == "Kitchen",
          repr(d.value("cardEntities.tHeading.txt")))
    a.feed(encode_frame("pageType~screensaver"))
    a.drain()
    a.touch("tc0")
    payloads, _ = decode_stream(a.drain())
    ev = [p for p in payloads if p.startswith("event,buttonPress2,screensaver,bExit,")]
    check("touch synthesizes CustomRecv frame", bool(ev) and ev[0].rstrip(",") != ev[0]
          or (bool(ev) and len(ev[0]) > len("event,buttonPress2,screensaver,bExit,")),
          repr(payloads))

    b = NextionToolsAdapter(Hmi.load(os.path.join(ROOT, "nspanel", "hmi_sample.json")),
                            hmi_path=HMI, prefer="tools", lui=False)
    check("stock path unaffected (lui=False)", b.lui is None)

print()
if failures:
    print("FAILED: %d check(s): %s" % (len(failures), ", ".join(failures)))
    sys.exit(1)
print("All LUI shim checks passed.")
