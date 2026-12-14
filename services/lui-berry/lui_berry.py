#!/usr/bin/env python3
"""Virtual Berry driver for the NSPanel Lovelace UI (LUI) in the emulator.

On real hardware the panel runs Tasmota; its Berry driver (upstream
``tasmota/autoexec.be``) bridges the Nextion UART and MQTT:

    MQTT  cmnd/<panel>/CustomSend  "<payload>"          -> UART 55 BB frame
    UART  55 BB frame  "<payload>"                       -> MQTT tele/<panel>/RESULT {"CustomRecv":"<payload>"}

The ESP32/QEMU side is not involved here: this service is the *sole* client
of the emulator's single-client UART bridge (``nextion-emulator:5000``) and
plays the Berry driver's role host-side, byte-exactly (same ``encode()``
framing -- see ``nspanel/lui.py``). The standalone LUI manager
(``ghcr.io/jobr99/nspanel-lovelace-ui``, ``STANDALONE=1``) talks to it over
MQTT exactly as it would to a flashed panel, so every LUI card works
through the emulated display.

Stdlib only, like ``services/web-dashboard`` -- no paho dependency.
Configuration via environment:

    PANEL          topic leaf of the panel        (default "nspanel")
    MQTT_HOST/PORT broker                         (default "mosquitto:1883")
    SERIAL_HOST/PORT emulator UART bridge         (default "nextion-emulator:5000")
    SERIAL_SEND_RECMOD  "0" to skip the recmod=1 bring-up command (default on)

Reconnects both links independently with backoff; a dead broker or emulator
restart never kills the process.
"""

import json
import os
import selectors
import socket
import struct
import sys
import time

# nspanel.lui lives in the repo package; the Docker image copies it next to
# this file as a top-level module. Support both layouts.
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(_HERE)))  # repo root (host runs)
sys.path.insert(0, _HERE)                                    # container (/app)
try:
    from nspanel.lui import decode_stream, encode_frame
except ImportError:  # container layout: lui.py copied alongside
    from lui import decode_stream, encode_frame

PANEL = os.environ.get("PANEL", "nspanel")
MQTT_HOST = os.environ.get("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
SERIAL_HOST = os.environ.get("SERIAL_HOST", "nextion-emulator")
SERIAL_PORT = int(os.environ.get("SERIAL_PORT", "5000"))
CLIENT_ID = os.environ.get("MQTT_CLIENT_ID", "virtual-lui-berry-%s" % PANEL)
SEND_RECMOD = os.environ.get("SERIAL_SEND_RECMOD", "1") != "0"

CUSTOMSEND_TOPIC = "cmnd/%s/CustomSend" % PANEL
RESULT_TOPIC = "tele/%s/RESULT" % PANEL


def log(msg):
    print("[lui-berry] %s" % msg, flush=True)


# --- payload translation (pure; host-tested) ---------------------------------

def frame_from_customsend(payload):
    """MQTT CustomSend payload string/bytes -> Berry UART frame bytes."""
    return encode_frame(payload)


def customrecv_json(payload):
    """Display payload string -> the tele RESULT JSON the manager parses."""
    return json.dumps({"CustomRecv": payload}, separators=(",", ":"))


# --- minimal MQTT 3.1.1 (modeled on services/web-dashboard/dashboard.py) -----

def _enc_len(n):
    out = bytearray()
    while True:
        digit = n % 128
        n //= 128
        out.append(digit | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _enc_utf(s):
    b = s.encode("utf-8")
    return struct.pack(">H", len(b)) + b


def mqtt_connect_packet(client_id):
    body = _enc_utf("MQTT") + b"\x04\x02" + struct.pack(">H", 60) + _enc_utf(client_id)
    return b"\x10" + _enc_len(len(body)) + body


def mqtt_subscribe_packet(mid, topic):
    body = struct.pack(">H", mid) + _enc_utf(topic) + b"\x00"  # QoS 0
    return b"\x82" + _enc_len(len(body)) + body


def mqtt_publish_packet(topic, payload):
    """QoS-0 PUBLISH."""
    body = _enc_utf(topic) + (payload.encode() if isinstance(payload, str) else payload)
    return b"\x30" + _enc_len(len(body)) + body


def mqtt_puback_packet(mid):
    return b"\x40\x02" + struct.pack(">H", mid)


def mqtt_split(buf):
    """(packet|None, rest): first complete MQTT packet in buf."""
    if len(buf) < 2:
        return None, buf
    pos, length, mult = 1, 0, 1
    while True:
        if pos >= len(buf):
            return None, buf
        b = buf[pos]
        pos += 1
        length += (b & 0x7F) * mult
        if not b & 0x80:
            break
        mult *= 128
    if len(buf) < pos + length:
        return None, buf
    return buf[:pos + length], buf[pos + length:]


def mqtt_parse_publish(packet):
    """(topic, payload_bytes, packet_id|None) from a PUBLISH packet.

    Handles QoS 0/1 (the manager may publish either): a QoS>0 packet carries
    a 2-byte packet identifier after the topic that must be PUBACKed.
    """
    qos = (packet[0] >> 1) & 0x03
    body, pos = packet[1:], 0
    while body[pos] & 0x80:
        pos += 1
    pos += 1
    tlen = struct.unpack(">H", body[pos:pos + 2])[0]
    topic = body[pos + 2:pos + 2 + tlen].decode("utf-8", "ignore")
    off = pos + 2 + tlen
    mid = None
    if qos:
        mid = struct.unpack(">H", body[off:off + 2])[0]
        off += 2
    return topic, body[off:], mid


# --- the bridge ---------------------------------------------------------------

class LuiBerryBridge:
    def __init__(self):
        self.sel = selectors.DefaultSelector()
        self.mqtt_sock = None
        self.mqtt_buf = b""
        self.mqtt_next_retry = 0.0
        self.mqtt_last_tx = 0.0
        self.serial_sock = None
        self.serial_buf = b""
        self.serial_next_retry = 0.0
        self.closed = False

    # -- MQTT side --

    def _mqtt_connect(self):
        try:
            s = socket.create_connection((MQTT_HOST, MQTT_PORT), timeout=5)
        except OSError as e:
            log("mqtt connect failed: %s (retry in 3s)" % e)
            self.mqtt_next_retry = time.time() + 3
            return
        s.setblocking(False)
        self.mqtt_sock = s
        self.mqtt_buf = b""
        s.sendall(mqtt_connect_packet(CLIENT_ID))
        self.mqtt_last_tx = time.time()
        self.sel.register(s, selectors.EVENT_READ, "mqtt")
        log("mqtt connected, subscribing %s" % CUSTOMSEND_TOPIC)

    def _mqtt_drop(self):
        if self.mqtt_sock is not None:
            try:
                self.sel.unregister(self.mqtt_sock)
            except Exception:
                pass
            try:
                self.mqtt_sock.close()
            except Exception:
                pass
            self.mqtt_sock = None
        self.mqtt_next_retry = time.time() + 3

    def _mqtt_send(self, data):
        if self.mqtt_sock is not None:
            self.mqtt_sock.sendall(data)
            self.mqtt_last_tx = time.time()

    def _on_mqtt_packet(self, pkt):
        kind = pkt[0] & 0xF0
        if kind == 0x20:  # CONNACK
            if len(pkt) >= 4 and pkt[3] == 0:
                self._mqtt_send(mqtt_subscribe_packet(1, CUSTOMSEND_TOPIC))
            else:
                log("mqtt CONNACK rejected: %r" % pkt[:8])
        elif kind == 0x30:  # PUBLISH
            topic, payload_b, mid = mqtt_parse_publish(pkt)
            if mid is not None:
                self._mqtt_send(mqtt_puback_packet(mid))
            if topic == CUSTOMSEND_TOPIC:
                payload = payload_b.decode("utf-8", "ignore")
                if self.serial_sock is not None:
                    self.serial_sock.sendall(frame_from_customsend(payload))
                    log("CustomSend -> UART: %r" % payload[:80])
                else:
                    log("CustomSend dropped (serial not connected): %r" % payload[:80])
        elif kind == 0xD0:  # PINGRESP
            pass

    def _on_mqtt_readable(self):
        try:
            chunk = self.mqtt_sock.recv(65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self._mqtt_drop()
            return
        if not chunk:
            log("mqtt connection closed by broker")
            self._mqtt_drop()
            return
        self.mqtt_buf += chunk
        while True:
            pkt, self.mqtt_buf = mqtt_split(self.mqtt_buf)
            if pkt is None:
                break
            self._on_mqtt_packet(pkt)
            if self.mqtt_sock is None:
                break

    def publish_customrecv(self, payload):
        self._mqtt_send(mqtt_publish_packet(RESULT_TOPIC, customrecv_json(payload)))
        log("UART -> CustomRecv: %r" % payload[:80])

    # -- serial side --

    def _serial_connect(self):
        try:
            s = socket.create_connection((SERIAL_HOST, SERIAL_PORT), timeout=5)
        except OSError as e:
            log("serial connect failed: %s (retry in 3s)" % e)
            self.serial_next_retry = time.time() + 3
            return
        s.setblocking(False)
        self.serial_sock = s
        self.serial_buf = b""
        self.sel.register(s, selectors.EVENT_READ, "serial")
        log("serial connected to %s:%d" % (SERIAL_HOST, SERIAL_PORT))
        if SEND_RECMOD:
            # Berry bring-up: put the display in Protocol Reparse Mode so it
            # executes the tmSerial parser logic (the emulator's shim demuxes
            # regardless; this keeps the wire faithful to hardware). The
            # emulator's LUI shim also treats recmod=1 on the boot page as
            # the trigger to (re)emit the `event,startup,...` frame the
            # manager waits for -- hardware gets it from pageStartup's
            # spinner timer, which partial-scripts bring-up cannot run.
            s.sendall(b"recmod=1\xff\xff\xff")

    def _serial_drop(self):
        if self.serial_sock is not None:
            try:
                self.sel.unregister(self.serial_sock)
            except Exception:
                pass
            try:
                self.serial_sock.close()
            except Exception:
                pass
            self.serial_sock = None
        self.serial_buf = b""
        self.serial_next_retry = time.time() + 3

    def _on_serial_readable(self):
        try:
            chunk = self.serial_sock.recv(65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self._serial_drop()
            return
        if not chunk:
            log("serial connection closed by emulator")
            self._serial_drop()
            return
        self.serial_buf += chunk
        payloads, self.serial_buf = decode_stream(self.serial_buf)
        for payload in payloads:
            self.publish_customrecv(payload)

    # -- main loop --

    def run(self):
        log("panel=%s mqtt=%s:%d serial=%s:%d" % (PANEL, MQTT_HOST, MQTT_PORT, SERIAL_HOST, SERIAL_PORT))
        while not self.closed:
            now = time.time()
            if self.mqtt_sock is None and now >= self.mqtt_next_retry:
                self._mqtt_connect()
            if self.serial_sock is None and now >= self.serial_next_retry:
                self._serial_connect()
            if self.mqtt_sock is not None and now - self.mqtt_last_tx > 30:
                self._mqtt_send(b"\xc0\x00")  # PINGREQ keepalive
            events = self.sel.select(timeout=1.0)
            for key, _mask in events:
                if key.data == "mqtt":
                    self._on_mqtt_readable()
                elif key.data == "serial":
                    self._on_serial_readable()


def main():
    bridge = LuiBerryBridge()
    try:
        bridge.run()
    except KeyboardInterrupt:
        bridge.closed = True


if __name__ == "__main__":
    main()
