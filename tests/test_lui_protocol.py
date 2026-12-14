"""LUI (NSPanel Lovelace UI) host-side protocol checks -- no display needed.

Covers the Berry wire format in nspanel/lui.py (55 BB framing, CRC16-MODBUS,
stream demux across TCP chunk splits, repair of printh-emitted frames with
zeroed length/CRC words) and the pure translation helpers of the virtual
Berry bridge service (services/lui-berry/lui_berry.py).

Layer 1 here is dependency-free (runs on any python3). The shim/adapter
layer lives in tests/test_lui_shim.py.

Usage:  python3 tests/test_lui_protocol.py
Exits non-zero on any failed check.
"""

import json
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nspanel.lui import (crc16_modbus, decode_stream, demux_incoming,
                         encode_frame, normalize_outgoing)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "services", "lui-berry"))
import lui_berry as lb

failures = []


def check(label, cond, detail=""):
    if cond:
        print("  ok  %s" % label)
    else:
        failures.append(label)
        print("FAIL  %s  %s" % (label, detail))


# --- CRC16-MODBUS known vector ------------------------------------------------
check("crc16 check value 0x4B37", crc16_modbus(b"123456789") == 0x4B37,
      hex(crc16_modbus(b"123456789")))
check("crc16 empty = init", crc16_modbus(b"") == 0xFFFF)

# --- encode/decode round trips --------------------------------------------------
for payload in ["pageType~screensaver", "time~18:17",
                "entityUpd~Kitchen~light~light.x~A~17299~Bed Light~0",
                "weatherUpdate~sensor~x~~button~navigate.prev~<~65535",
                "", "x" * 300]:
    frame = encode_frame(payload)
    check("frame header+len %r" % payload[:30],
          frame[:2] == b"\x55\xbb"
          and int.from_bytes(frame[2:4], "little") == len(payload.encode()))
    check("frame crc LE %r" % payload[:30],
          int.from_bytes(frame[-2:], "little") == crc16_modbus(frame[:-2]))
    got, rest = decode_stream(frame)
    check("roundtrip %r" % payload[:30], got == [payload] and rest == b"",
          "%r rest=%r" % (got, rest))

# bytes payload also accepted (Berry encodes str; bytes must not break it)
got, _ = decode_stream(encode_frame(b"date~Montag"))
check("bytes payload", got == ["date~Montag"])

# --- stream splitting / resync ----------------------------------------------------
f1 = encode_frame("pageType~cardEntities")
f2 = encode_frame("time~07:30")
stream = b"\x01\x02garbage" + f1 + f2[:5]
got, rest = decode_stream(stream)
check("garbage resync + partial tail", got == ["pageType~cardEntities"] and rest == f2[:5],
      "%r rest=%r" % (got, rest))
got, rest = decode_stream(rest + f2[5:])
check("completion across chunks", got == ["time~07:30"] and rest == b"")

# split inside the header itself (trailing lone 0x55 kept)
got, rest = decode_stream(f1[:-3] + b"\x55")
check("lone 0x55 tail kept", rest.endswith(b"\x55"))
got, rest = decode_stream(rest + (b"\xbb" + f2)[1:])
check("header split completion", got == ["time~07:30"], repr(got))

# CRC-corrupt frame skipped, following valid frame still decoded
bad = bytearray(encode_frame("time~99:99"))
bad[8] ^= 0xFF
got, rest = decode_stream(bytes(bad) + encode_frame("date~ok"))
check("crc failure resync", got == ["date~ok"], repr(got))

# --- demux: mixed plain Nextion commands and LUI frames ---------------------------
mixed = (b"recmod=1\xff\xff\xff" + encode_frame("pageType~screensaver")
         + b"dim=50\xff\xff\xff" + encode_frame("timeout~77")[:6])
items, rest = demux_incoming(mixed)
check("demux kinds", [k for k, _ in items] == ["nx", "lui", "nx"], repr(items))
check("demux nx payloads", items[0][1] == b"recmod=1" and items[2][1] == b"dim=50")
check("demux lui payload", items[1][1] == "pageType~screensaver")
check("demux partial tail", rest == encode_frame("timeout~77")[:6])
items, rest = demux_incoming(rest + encode_frame("timeout~77")[6:])
check("demux completion", items == [("lui", "timeout~77")] and rest == b"")

# --- normalize_outgoing: repair Display printh frames (zero len/CRC words) --------
payload = "event,buttonPress2,screensaver,bExit,2"
broken = b"\x55\xbb\x00\x00" + payload.encode() + b"\x00\x00"
fixed, rest = normalize_outgoing(broken)
got, _ = decode_stream(fixed)
check("zero-len frame repaired", got == [payload] and rest == b"", "%r %r" % (fixed, rest))

valid = encode_frame(payload)
fixed, rest = normalize_outgoing(valid)
check("valid frame untouched", fixed == valid and rest == b"")

# length known but CRC word zeroed -> payload re-encoded with a real CRC
zeroed_crc = valid[:-2] + b"\x00\x00"
fixed, rest = normalize_outgoing(zeroed_crc)
got, _ = decode_stream(fixed)
check("zero-crc frame repaired", got == [payload], repr(got))

# partial broken frame is held back entirely
fixed, rest = normalize_outgoing(b"\x55\xbb\x00\x00event,par")
check("partial held", fixed == b"" and rest == b"\x55\xbb\x00\x00event,par",
      "%r %r" % (fixed, rest))
fixed2, rest2 = normalize_outgoing(rest + b"tial\x00\x00")
got, _ = decode_stream(fixed2)
check("partial completed later", got == ["event,partial"] and rest2 == b"", repr(got))

# garbage length word (live: a timer left sys0=1 when the load code printed)
# must NOT be trusted: payload runs to the 00 00 crcval print
garbled_len = b"\x55\xbb\x01\x00event,renderCurrentPage\x00\x00"
fixed, rest = normalize_outgoing(garbled_len)
got, _ = decode_stream(fixed)
check("garbage len=1 repaired", got == ["event,renderCurrentPage"] and rest == b"",
      "%r %r" % (fixed, rest))
fixed, rest = normalize_outgoing(b"\x55\xbb\x2f\x00hello\x00\x00")
got, _ = decode_stream(fixed)
check("garbage len>payload repaired", got == ["hello"], repr(got))

# two broken frames back to back
fixed, rest = normalize_outgoing(broken + broken)
got, _ = decode_stream(fixed)
check("back-to-back broken frames", got == [payload, payload], repr(got))

# truncated fragment followed by a valid frame: resync at the new header
fixed, rest = normalize_outgoing(b"\x55\xbb\x00\x00partial" + encode_frame("next"))
got, _ = decode_stream(fixed)
check("truncated fragment resync", got == ["next"] and rest == b"", "%r %r" % (got, rest))

# non-frame display bytes pass through untouched
fixed, rest = normalize_outgoing(b"\x01\x65\x00\x00\x00\xff\xff\xff")
check("plain bytes passthrough", fixed == b"\x01\x65\x00\x00\x00\xff\xff\xff")

# --- lui-berry bridge pure helpers --------------------------------------------------
f = lb.frame_from_customsend("pageType~screensaver")
got, _ = decode_stream(f)
check("berry CustomSend->frame", got == ["pageType~screensaver"])
check("berry CustomRecv json", lb.customrecv_json("event,startup,v9,eu")
      == '{"CustomRecv":"event,startup,v9,eu"}')
check("berry json escaping", json.loads(lb.customrecv_json('a"b\\c'))["CustomRecv"] == 'a"b\\c')
check("berry topics", lb.CUSTOMSEND_TOPIC == "cmnd/%s/CustomSend" % lb.PANEL
      and lb.RESULT_TOPIC == "tele/%s/RESULT" % lb.PANEL)

# MQTT publish parse: QoS0 and QoS1 (packet id + puback material)
pkt0 = lb.mqtt_publish_packet("cmnd/nspanel/CustomSend", "time~18:17")
topic, payload_b, mid = lb.mqtt_parse_publish(pkt0)
check("mqtt qos0 parse", topic == "cmnd/nspanel/CustomSend"
      and payload_b == b"time~18:17" and mid is None)
body = lb._enc_utf("cmnd/nspanel/CustomSend") + struct.pack(">H", 7) + b"time~18:17"
pkt1 = b"\x32" + lb._enc_len(len(body)) + body
topic, payload_b, mid = lb.mqtt_parse_publish(pkt1)
check("mqtt qos1 parse", payload_b == b"time~18:17" and mid == 7, repr(mid))
check("mqtt puback bytes", lb.mqtt_puback_packet(7) == b"\x40\x02\x00\x07")
pkt, rest = lb.mqtt_split(pkt0[:-1])
check("mqtt split partial", pkt is None)
pkt, rest = lb.mqtt_split(pkt0 + b"\xe0\x00")
check("mqtt split full+next", pkt == pkt0 and rest == b"\xe0\x00")

print()
if failures:
    print("FAILED: %d check(s): %s" % (len(failures), ", ".join(failures)))
    sys.exit(1)
print("All LUI protocol checks passed.")
