#!/usr/bin/env python3
"""Web management dashboard for the virtual NSPanel lab (Milestone 4, PRD Stage 6).

One stdlib-only service (no new dependencies, like run_emulator.py / ha_setup.py)
that manages the single virtual panel from the browser, so Docker is not touched
by hand:

  - status: container state (Docker API over the socket), firmware selection,
    MQTT availability / current page / relay states, display page,
  - display: proxies the nextion-emulator Viewer's live 480x320 screen
    (/frame.png, /state, /touch) -- mouse clicks become touch events,
  - power: start / stop / reboot / reset the esp32 + nextion containers,
  - firmware (Stage 2): upload a .bin (magic-byte validated, SHA-256 catalogued),
    select it -- the selection is a marker file on the shared firmware volume
    that the esp32 container's run.sh reads on (re)start,
  - debugging: ESP32 serial log + nextion log (Docker logs API), UART traffic
    (the Viewer's recent-command list), MQTT traffic (a small built-in MQTT
    subscriber), hardware events (touches proxied here + relay changes on MQTT).

Scope shortcut (documented in README.milestone4.md): one device. Create /
delete / duplicate and per-device containers are Stage 7; the registry here is
a single device dict so Stage 7 has one place to grow. The Docker socket is
mounted read/write -- in this lab that is root-equivalent on the host, the
same trust level as running the containers; set DASHBOARD_TOKEN to require a
token for every page/API request.

Env: PORT/DASHBOARD_PORT (8090), HOST (0.0.0.0), FIRMWARE_DIR (data/firmware
next to this file), DOCKER_SOCK (/var/run/docker.sock),
NEXTION_HTTP (http://nextion-emulator:8080), MQTT_HOST (mosquitto),
MQTT_PORT (1883), DEVICE_NAME / MQTT_PREFIX (nspanel-emu),
ESP32_CONTAINER / NEXTION_CONTAINER (plain-docker names; compose containers
are found by compose service label when these are unset), DASHBOARD_TOKEN.
"""

import hashlib
import http.client
import http.server
import json
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

FLASH_SIZE = 4194304          # 4 MB ESP32 flash, as in the esp32-emulator image
MAX_UPLOAD = FLASH_SIZE       # an upload never exceeds one whole flash
BUILTINS = [
    {"name": "nspanel", "variant": "nspanel", "type": "builtin",
     "description": "NSPanel-Easy QEMU variant (baked into the esp32 image)"},
    {"name": "micropython", "variant": "micropython", "type": "builtin",
     "description": "MicroPython combined flash (baked into the esp32 image)"},
]
BUILTIN_NAMES = {b["name"] for b in BUILTINS}
MARKER_NAME = "selected.env"  # shared contract with services/esp32-emulator/run.sh


# --- firmware validation / catalog (PRD Stage 2) ---
def valid_firmware(data):
    """ESP32 images start with the 0xE9 magic: at offset 0 (app/factory bin)
    or at 0x1000 (full flash image merged with the bootloader in place)."""
    return bool(data) and (data[0] == 0xE9 or (len(data) > 0x1000 and data[0x1000] == 0xE9))


def firmware_meta(filename, data, offset):
    sha = hashlib.sha256(data).hexdigest()
    return {"name": filename, "file": sha + ".bin", "sha256": sha,
            "size": len(data), "type": "upload", "variant": "custom",
            "flash_address": offset, "architecture": "esp32",
            "uploaded_at": datetime.now(timezone.utc).isoformat()}


class FirmwareStore:
    """Uploads live in FIRMWARE_DIR as <sha256>.bin (content-addressed, so a
    re-upload dedups) plus catalog.json; `selected.env` is the marker the
    esp32 container applies on its next start."""

    def __init__(self, root):
        self.root = root
        os.makedirs(root, exist_ok=True)
        self.catalog_path = os.path.join(root, "catalog.json")
        self.marker_path = os.path.join(root, MARKER_NAME)
        self._lock = threading.Lock()
        self.uploads = {}
        if os.path.isfile(self.catalog_path):
            try:
                self.uploads = json.load(open(self.catalog_path, encoding="utf-8"))
            except (ValueError, OSError):
                self.uploads = {}

    def _save(self):
        tmp = self.catalog_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.uploads, f, indent=1, sort_keys=True)
        os.replace(tmp, self.catalog_path)

    def add(self, filename, data, offset):
        if not data:
            raise ValueError("empty upload")
        if len(data) > MAX_UPLOAD:
            raise ValueError(f"firmware too large: {len(data)} > {MAX_UPLOAD} bytes (one 4 MB flash)")
        if offset < 0 or offset % 4096 or offset + len(data) > FLASH_SIZE:
            raise ValueError("flash offset must be 4096-aligned and fit in the 4 MB flash")
        if not valid_firmware(data):
            raise ValueError("not an ESP32 image: 0xE9 magic at neither offset 0 nor 0x1000")
        meta = firmware_meta(filename, data, offset)
        with self._lock:
            # Always (re)write the bytes: a booted upload's flash file is
            # mutated by the guest (otadata/NVS), so re-uploading the same
            # image restores it pristine instead of deduping onto dirty flash.
            with open(os.path.join(self.root, meta["file"]), "wb") as f:
                f.write(data)
            self.uploads[meta["sha256"]] = meta
            self._save()
        return self.uploads[meta["sha256"]]

    def list(self):
        return {"builtins": BUILTINS,
                "uploads": sorted(self.uploads.values(), key=lambda m: m["uploaded_at"]),
                "selected": self.selected()}

    def selected(self):
        """Parsed marker, or the compose default when nothing was selected."""
        sel = {"kind": "builtin", "name": os.environ.get("ESP32_FIRMWARE", "nspanel")}
        if os.path.isfile(self.marker_path):
            try:
                for line in open(self.marker_path, encoding="utf-8"):
                    k, _, v = line.strip().partition("=")
                    if k and v:
                        sel[k.lower()] = v
            except OSError:
                pass
        return sel

    def _write_marker(self, lines):
        tmp = self.marker_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, self.marker_path)

    def select_builtin(self, name):
        if name not in BUILTIN_NAMES:
            raise ValueError(f"unknown builtin firmware {name!r}")
        self._write_marker(["KIND=builtin", f"ESP32_FIRMWARE={name}"])
        return self.selected()

    def select_upload(self, sha256):
        meta = self.uploads.get(sha256)
        if meta is None:
            raise ValueError(f"unknown firmware {sha256!r}")
        self._write_marker(["KIND=upload", "ESP32_FIRMWARE=custom",
                            f"FILE={meta['file']}", f"OFFSET={meta['flash_address']}"])
        return self.selected()


# --- Docker Engine API over the unix socket (stdlib http.client + AF_UNIX) ---
class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost")
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(60)   # a container restart (stop grace + QEMU exit) takes >10s
        s.connect(self._path)
        self.sock = s


def demux_docker_logs(raw):
    """Docker multiplexes stdout/stderr frames (1 type byte, 3 pad, BE size).
    TTY containers send raw bytes; fall back to those unchanged."""
    out, pos = bytearray(), 0
    while pos + 8 <= len(raw) and raw[pos] in (0, 1, 2) and raw[pos + 1:pos + 4] == b"\x00\x00\x00":
        size = struct.unpack(">I", raw[pos + 4:pos + 8])[0]
        out += raw[pos + 8:pos + 8 + size]
        pos += 8 + size
    if pos == 0:
        return raw.decode("utf-8", "ignore")
    return bytes(out).decode("utf-8", "ignore")


class DockerClient:
    def __init__(self, sock_path, name_map=None):
        self.sock_path = sock_path
        self.name_map = name_map or {}   # service -> container name (plain docker)
        self.available = bool(sock_path and os.path.exists(sock_path))

    def _req(self, method, path):
        conn = _UnixHTTPConnection(self.sock_path)
        try:
            conn.request(method, path)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def containers(self):
        """{service: {id, name, state}} for our compose/plain containers."""
        if not self.available:
            return {}
        try:
            _, body = self._req("GET", "/containers/json?all=1")
            found = {}
            for c in json.loads(body):
                svc = c.get("Labels", {}).get("com.docker.compose.service")
                names = [n.lstrip("/") for n in c.get("Names", [])]
                if svc in ("esp32-emulator", "nextion-emulator") and names:
                    found[svc] = {"id": c["Id"][:12], "name": names[0],
                                  "state": c.get("State", "unknown")}
                else:
                    for s, n in self.name_map.items():
                        if n.strip("/") in names:
                            found[s] = {"id": c["Id"][:12], "name": n,
                                        "state": c.get("State", "unknown")}
            return found
        except Exception:
            return {}

    def _id(self, service):
        c = self.containers().get(service)
        return c["id"] if c else None

    def action(self, act):
        """act: start|stop|reboot|reset -> (applied_to_services) or raise."""
        services = {"start": ["esp32-emulator", "nextion-emulator"],
                    "stop": ["esp32-emulator", "nextion-emulator"],
                    "reboot": ["esp32-emulator"],
                    "reset": ["esp32-emulator", "nextion-emulator"]}[act]
        done = []
        for svc in services:
            cid = self._id(svc)
            if not cid:
                continue
            verb = {"start": "/start", "stop": "/stop?t=5",
                    "reboot": "/restart?t=5", "reset": "/restart?t=5"}[act]
            status, body = self._req("POST", f"/containers/{cid}{verb}")
            if status in (204, 304):
                done.append(svc)
            else:
                raise RuntimeError(f"{act} {svc} failed: HTTP {status} {body[:200]!r}")
        if not done:
            raise RuntimeError("no matching container found (compose service label or *_CONTAINER env)")
        return done

    def logs(self, service, tail=200):
        cid = self._id(service)
        if not cid:
            raise RuntimeError(f"container for {service} not found")
        _, body = self._req("GET", f"/containers/{cid}/logs?stdout=true&stderr=true&tail={int(tail)}")
        return demux_docker_logs(body)


# --- minimal MQTT 3.1.1 subscriber (subscribe-only; no paho dependency) ---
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
    body = struct.pack(">H", mid) + _enc_utf(topic) + b"\x00"
    return b"\x82" + _enc_len(len(body)) + body


def mqtt_split(buf):
    """(packet, rest) for the first complete MQTT packet in buf, else (None, buf)."""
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
    """(topic, payload str) from a PUBLISH packet (QoS 0, as subscribed)."""
    body, pos = packet[1:], 0
    # skip the remaining-length varint in the body copy
    while body[pos] & 0x80:
        pos += 1
    pos += 1
    tlen = struct.unpack(">H", body[pos:pos + 2])[0]
    topic = body[pos + 2:pos + 2 + tlen].decode("utf-8", "ignore")
    return topic, body[pos + 2 + tlen:].decode("utf-8", "ignore")


class MqttSubscriber(threading.Thread):
    """Publishes what it hears into `dash` (values + recent ring + relay events)."""

    def __init__(self, dash, host, port, prefix):
        super().__init__(daemon=True)
        self.dash, self.host, self.port, self.prefix = dash, host, port, prefix

    def run(self):
        while not self.dash.closed:
            try:
                self._session()
            except Exception:
                with self.dash.lock:
                    self.dash.mqtt_connected = False
                time.sleep(2)

    def _session(self):
        dash = self.dash
        s = socket.create_connection((self.host, self.port), timeout=5)
        s.settimeout(1.0)
        with dash.lock:
            dash.mqtt_connected = False
        s.sendall(mqtt_connect_packet("virtual-nspanel-dashboard"))
        buf = b""
        while not dash.closed:
            pkt, buf = mqtt_split(buf)
            if pkt is None:
                try:
                    chunk = s.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    raise ConnectionError("broker closed")
                buf += chunk
                continue
            if pkt[0] & 0xF0 == 0x20:                       # CONNACK
                s.sendall(mqtt_subscribe_packet(1, self.prefix + "/#"))
                with dash.lock:
                    dash.mqtt_connected = True
            elif pkt[0] & 0xF0 == 0x30:                     # PUBLISH
                topic, payload = mqtt_parse_publish(pkt)
                dash.record_mqtt(topic, payload)
        s.close()


# --- shared dashboard state ---
class Dashboard:
    def __init__(self, firmware_dir, docker=None, nextion_http="http://nextion-emulator:8080",
                 mqtt_prefix="nspanel-emu", token=None, enable_mqtt=False,
                 mqtt_host="mosquitto", mqtt_port=1883):
        self.store = FirmwareStore(firmware_dir)
        self.docker = docker
        self.nextion_http = nextion_http.rstrip("/")
        self.prefix = mqtt_prefix
        self.token = token
        self.lock = threading.Lock()
        self.closed = False
        self.mqtt_connected = False
        self.mqtt_values = {}
        self.mqtt_recent = []        # newest last, capped
        self.hw_events = []          # touches proxied here + relay changes
        self._relay_prev = {}
        self.subscriber = None
        if enable_mqtt:
            self.subscriber = MqttSubscriber(self, mqtt_host, mqtt_port, mqtt_prefix)
            self.subscriber.start()

    def record_mqtt(self, topic, payload):
        with self.lock:
            self.mqtt_values[topic] = payload
            self.mqtt_recent.append({"time": time.strftime("%H:%M:%S"), "topic": topic, "payload": payload})
            del self.mqtt_recent[:-200]
            m = re.match(re.escape(self.prefix) + r"/switch/([^/]+)/state$", topic)
            if m and self._relay_prev.get(m.group(1)) != payload:
                self._relay_prev[m.group(1)] = payload
                self.hw_events.append({"time": time.strftime("%H:%M:%S"),
                                       "event": f"relay {m.group(1)} -> {payload}"})
                del self.hw_events[:-100]

    def record_touch(self, kind, x, y):
        with self.lock:
            self.hw_events.append({"time": time.strftime("%H:%M:%S"),
                                   "event": f"touch {kind} ({x},{y})"})
            del self.hw_events[:-100]

    def mqtt_state(self):
        with self.lock:
            relays = {}
            for topic, payload in self.mqtt_values.items():
                m = re.match(re.escape(self.prefix) + r"/switch/([^/]+)/state$", topic)
                if m:
                    relays[m.group(1)] = payload
            return {"connected": self.mqtt_connected,
                    "broker_topic": self.prefix,
                    "availability": self.mqtt_values.get(self.prefix + "/status"),
                    "current_page": self.mqtt_values.get(self.prefix + "/sensor/current_page/state"),
                    "relays": relays,
                    "recent": list(self.mqtt_recent[-50:])}

    def display_state(self):
        """Viewer /state of the nextion emulator, or None when it is not up."""
        try:
            with urllib.request.urlopen(self.nextion_http + "/state", timeout=3) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except Exception:
            return None

    def status(self):
        containers = self.docker.containers() if self.docker else {}
        page = self.display_state()
        return {"device": self.prefix,
                "containers": containers,
                "running": containers.get("esp32-emulator", {}).get("state") == "running",
                "firmware": self.store.list(),
                "mqtt": self.mqtt_state(),
                "display": {"page": page.get("page") if page else None,
                            "uart_recent": page.get("commands", []) if page else [],
                            "errors": page.get("errors") if page else None},
                "hardware_events": list(self.hw_events[-50:])}


def parse_multipart(body, content_type):
    """{field: (filename, bytes)} for a multipart/form-data body. Deliberately
    tiny: the browser (and the tests) send one file field plus plain fields."""
    m = re.search(r"boundary=(.+)", content_type or "")
    if not m:
        raise ValueError("no multipart boundary")
    boundary = m.group(1).strip().strip('"').encode()
    fields = {}
    for part in body.split(b"--" + boundary):
        if b"\r\n\r\n" not in part:
            continue
        head, data = part.split(b"\r\n\r\n", 1)
        data = data[:-2] if data.endswith(b"\r\n") else data
        name = re.search(rb'name="([^"]+)"', head)
        fname = re.search(rb'filename="([^"]*)"', head)
        if name:
            fields[name.group(1).decode()] = (fname.group(1).decode() if fname else None, data)
    return fields


PAGE = r"""<!doctype html><title>Virtual NSPanel Lab</title>
<style>
body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:1em}
section{background:#1c1c1c;border-radius:8px;padding:1em;margin:.8em 0}
pre{background:#000;color:#9e9;padding:.6em;overflow:auto;max-height:300px;white-space:pre-wrap}
table{border-collapse:collapse}td,th{border:1px solid #444;padding:.25em .6em}
button{margin:.15em} #screen{width:480px;max-width:100%;border:2px solid #444;cursor:pointer;touch-action:none}
.chip{padding:.1em .5em;border-radius:1em;background:#333}.on{background:#263;color:#afa}
</style>
<h1>Virtual NSPanel Lab</h1>
<section><h2>Panel <span id="st"></span></h2>
 <div id="chips"></div>
 <p>Power:
  <button onclick="power('start')">Start</button>
  <button onclick="power('stop')">Stop</button>
  <button onclick="power('reboot')">Reboot ESP32</button>
  <button onclick="power('reset')">Reset panel</button></p>
 <p><img id="screen" alt="480x320 display" title="click = touch">
 <span id="pg"></span></p></section>
<section><h2>Firmware</h2><div id="fw"></div>
 <form id="up" enctype="multipart/form-data">
  <input type="file" name="file" required>
  <label>flash offset <select name="offset">
   <option value="0">0x0 (full flash / factory)</option>
   <option value="4096">0x1000</option>
   <option value="65536">0x10000 (app bin)</option></select></label>
  <button>Upload</button> <span id="upmsg"></span></form>
 <p>Selecting applies on the next ESP32 (re)start -- use Reboot ESP32.</p></section>
<section><h2>ESP32 serial console</h2><pre id="serial"></pre></section>
<section><h2>UART traffic (display commands)</h2><pre id="uart"></pre></section>
<section><h2>MQTT traffic</h2><pre id="mqtt"></pre></section>
<section><h2>Hardware events</h2><pre id="hw"></pre></section>
<script>
const $=id=>document.getElementById(id), J=(u,o)=>fetch(u,o).then(r=>r.json());
async function power(a){await J('/api/power',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:a})});refresh();}
$('up').onsubmit=async e=>{e.preventDefault();const r=await fetch('/api/firmware',{method:'POST',body:new FormData(e.target)});
  $('upmsg').textContent=r.status<300?'uploaded':'error '+(await r.json()).error;refresh();};
async function select(body){await J('/api/firmware/select',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});refresh();}
function selectBuiltin(n){select({kind:'builtin',name:n});}
function selectUpload(s){select({kind:'upload',sha256:s});}
async function refresh(){
 const s=await J('/api/status').catch(()=>null); if(!s)return;
 $('st').textContent=s.device;
 $('chips').innerHTML=['esp32: '+(s.containers['esp32-emulator']||{}).state,
   'nextion: '+(s.containers['nextion-emulator']||{}).state,
   'mqtt: '+(s.mqtt.connected?'connected':'down')+' avail='+s.mqtt.availability,
   'page: '+s.mqtt.current_page,'relays: '+JSON.stringify(s.mqtt.relays)]
   .map(x=>`<span class="chip">${x}</span>`).join(' ');
 $('pg').textContent='display page: '+s.display.page;
 $('screen').src='/display/frame.png?t='+Date.now();
 $('uart').textContent=(s.display.uart_recent||[]).join('\n');
 $('mqtt').textContent=s.mqtt.recent.map(m=>m.time+' '+m.topic+' '+m.payload).join('\n');
 $('hw').textContent=s.hardware_events.map(h=>h.time+' '+h.event).join('\n');
 const f=s.firmware,sel=f.selected||{};
 const row=(n,d,btn,on)=>`<tr><td>${n}</td><td>${d}</td><td>${on?'selected':''}</td>
   <td><button onclick="${btn}">select</button></td></tr>`;
 $('fw').innerHTML='<table><tr><th>firmware</th><th>detail</th><th></th><th></th></tr>'+
  f.builtins.map(b=>row(b.name,b.description,`selectBuiltin('${b.name}')`,sel.kind==='builtin'&&sel.esp32_firmware===b.name)).join('')+
  f.uploads.map(u=>row(u.name+' '+u.file,u.size+' B sha256 '+u.sha256.slice(0,12)+' @'+u.flash_address,
    `selectUpload('${u.sha256}')`,sel.kind==='upload'&&sel.file===u.file)).join('')+'</table>';
}
const img=$('screen');let down=false;
function pos(e){const r=img.getBoundingClientRect();return{x:Math.round((e.clientX-r.left)*480/r.width),y:Math.round((e.clientY-r.top)*320/r.height)};}
async function touch(kind,e){const p=pos(e);await fetch('/display/touch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind,...p})}).catch(()=>{});refresh();}
img.onpointerdown=e=>{down=true;touch('down',e)};img.onpointermove=e=>{if(down)touch('move',e)};
img.onpointerup=e=>{down=false;touch('up',e)};
setInterval(async()=>{ $('serial').textContent=await (await fetch('/api/serial?service=esp32-emulator')).text().catch(()=>''); },4000);
refresh();setInterval(refresh,2000);
</script>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    dash = None  # Dashboard, set by make_server

    def log_message(self, *a):
        pass

    def _allowed(self):
        tok = self.dash.token
        if not tok:
            return True
        if self.headers.get("Authorization") == "Bearer " + tok:
            return True
        return any(c.strip() == "dash_token=" + tok for c in self.headers.get("Cookie", "").split(";"))

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, default=str).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        dash = self.dash
        q = urllib.parse.urlparse(self.path)
        if q.path == "/login" and dash.token:
            return self._send(200, PAGE_LOGIN, "text/html; charset=utf-8")
        if not self._allowed():
            return self._send(401, {"error": "unauthorized; set the dash_token cookie via /login or Authorization: Bearer"})
        if q.path in ("/", ""):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if q.path == "/api/status":
            return self._send(200, dash.status())
        if q.path == "/api/firmware":
            return self._send(200, dash.store.list())
        if q.path == "/api/mqtt":
            return self._send(200, dash.mqtt_state())
        if q.path == "/api/serial":
            svc = urllib.parse.parse_qs(q.query).get("service", ["esp32-emulator"])[0]
            if svc not in ("esp32-emulator", "nextion-emulator"):
                return self._send(400, {"error": f"unknown service {svc!r}"})
            try:
                return self._send(200, dash.docker.logs(svc) if dash.docker else "docker unavailable", "text/plain; charset=utf-8")
            except Exception as e:
                return self._send(502, {"error": str(e)})
        if q.path in ("/display/frame.png", "/display/state"):
            return self._proxy(q.path[len("/display"):], "GET")
        return self._send(404, {"error": "not found"})

    def _proxy(self, path, method, body=None):
        dash = self.dash
        req = urllib.request.Request(dash.nextion_http + path, data=body, method=method,
                                       headers={"Content-Type": "application/json"} if body else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                data, ctype = r.read(), r.headers.get_content_type()
            return self._send(200, data, ctype)
        except Exception as e:
            return self._send(502, {"error": f"nextion emulator unreachable: {e}"})

    def do_POST(self):
        dash = self.dash
        q = urllib.parse.urlparse(self.path)
        if q.path == "/login" and dash.token:
            form = urllib.parse.parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode())
            given = form.get("token", [""])[0]
            if given != dash.token:
                return self._send(403, {"error": "bad token"})
            return self._send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": f"dash_token={given}; Path=/; HttpOnly"})
        if not self._allowed():
            return self._send(401, {"error": "unauthorized"})
        try:
            if q.path == "/api/firmware":
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_UPLOAD + 1024 * 1024:
                    return self._send(413, {"error": "upload too large"})
                fields = parse_multipart(self.rfile.read(n), self.headers.get("Content-Type"))
                fname, data = fields.get("file", (None, b""))
                offset = int(fields.get("offset", (None, b"0"))[1] or b"0")
                return self._send(201, dash.store.add(fname or "firmware.bin", data, offset))
            if q.path == "/api/firmware/select":
                body = self._json_body()
                if body.get("kind") == "upload":
                    return self._send(200, dash.store.select_upload(body.get("sha256", "")))
                return self._send(200, dash.store.select_builtin(body.get("name", "")))
            if q.path == "/api/power":
                act = self._json_body().get("action", "")
                if act not in ("start", "stop", "reboot", "reset"):
                    return self._send(400, {"error": f"unknown action {act!r}"})
                if not dash.docker:
                    return self._send(503, {"error": "docker unavailable"})
                return self._send(200, {"action": act, "applied": dash.docker.action(act)})
            if q.path == "/display/touch":
                body = self._json_body()
                dash.record_touch(body.get("kind", "?"), body.get("x", 0), body.get("y", 0))
                return self._proxy("/touch", "POST", json.dumps(body).encode())
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            return self._send(500, {"error": str(e)})
        return self._send(404, {"error": "not found"})


PAGE_LOGIN = """<!doctype html><title>Virtual NSPanel Lab login</title>
<form method="post" action="/login"><label>Dashboard token
<input type="password" name="token"></label><button>Log in</button></form>
"""


def make_server(dash, host, port):
    handler = type("BoundHandler", (Handler,), {"dash": dash})
    return http.server.ThreadingHTTPServer((host, port), handler)


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)  # startup lines visible under `docker logs`
    except Exception:
        pass
    here = os.path.dirname(os.path.abspath(__file__))
    name_map = {s: os.environ[n] for s, n in
                (("esp32-emulator", "ESP32_CONTAINER"), ("nextion-emulator", "NEXTION_CONTAINER"))
                if os.environ.get(n)}
    dash = Dashboard(
        firmware_dir=os.environ.get("FIRMWARE_DIR", os.path.join(here, "data", "firmware")),
        docker=DockerClient(os.environ.get("DOCKER_SOCK", "/var/run/docker.sock"), name_map),
        nextion_http=os.environ.get("NEXTION_HTTP", "http://nextion-emulator:8080"),
        mqtt_prefix=os.environ.get("MQTT_PREFIX") or os.environ.get("DEVICE_NAME", "nspanel-emu"),
        token=os.environ.get("DASHBOARD_TOKEN") or None,
        enable_mqtt=True,
        mqtt_host=os.environ.get("MQTT_HOST", "mosquitto"),
        mqtt_port=int(os.environ.get("MQTT_PORT", "1883")))
    port = int(os.environ.get("PORT") or os.environ.get("DASHBOARD_PORT", "8090"))
    host = os.environ.get("HOST", "0.0.0.0")
    srv = make_server(dash, host, port)
    print(f"Virtual NSPanel dashboard ({dash.prefix}) on http://{host}:{srv.server_address[1]}")
    print(f"docker={'up' if dash.docker.available else 'unavailable'} nextion={dash.nextion_http} "
          f"mqtt={'mosquitto' if dash.subscriber else '-'} firmware={dash.store.root}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        dash.closed = True
        srv.shutdown()


if __name__ == "__main__":
    main()
