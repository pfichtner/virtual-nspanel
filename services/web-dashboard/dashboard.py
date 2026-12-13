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

Multiple devices (Milestone 5, PRD Stage 7): a registry (devices.json on the
firmware volume) holds one record per panel. The pre-existing Compose panel
is the seeded legacy/primary device (managed by Compose, not deletable
here); created panels get their own esp32+nextion containers (created via
the Docker API on the same lab network, sharing the firmware volume),
their own selected-<id>.env marker, ports, MAC seed and MQTT identity --
the esp32 container's run.sh renames a per-device flash copy to the device
name at first boot (patch_identity.py), which is what makes the identities
distinct. The Docker socket is mounted read/write -- in this lab that is
root-equivalent on the host, the same trust level as running the
containers; set DASHBOARD_TOKEN to require a token for every page/API
request.

Advanced debugging (Milestone 6, PRD Stage 8): /api/diagnostics classifies
the ESP32 serial log (boot milestones, crash patterns, boot timing from
Docker timestamps), inspects MQTT traffic per device, summarises UART
traffic (Viewer /state + the nextion bridge tap sidecar), reports container
performance (Docker stats/inspect) and a hardware-compatibility table whose
statuses are evidenced/substituted/not-modelled from what was actually
observed. Firmware snapshots copy a device's marker (+ per-device flash/
eFuse where it lives on the volume) with a SHA-256 manifest; restoring one
refuses while the ESP32 runs. Scenarios (built-in or posted JSON) run
power/touch/wait/expect_* steps against the same real status sources.

Env: PORT/DASHBOARD_PORT (8090), HOST (0.0.0.0), FIRMWARE_DIR (data/firmware
next to this file), DOCKER_SOCK (/var/run/docker.sock),
NEXTION_HTTP (http://nextion-emulator:8080), MQTT_HOST (mosquitto),
MQTT_PORT (1883), DEVICE_NAME / MQTT_PREFIX (nspanel-emu),
ESP32_CONTAINER / NEXTION_CONTAINER (plain-docker names; compose containers
are found by compose service label when these are unset), DASHBOARD_TOKEN,
ESP32_IMAGE / NEXTION_IMAGE (images for created panels),
LAB_NETWORK / FIRMWARE_VOLUME (overrides for discovery; default: inferred
from this container's own inspect).
"""

import hashlib
import http.client
import http.server
import json
import os
import re
import shutil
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

    def marker_for(self, device_id=None, legacy=True):
        """Marker path: the legacy panel keeps the Milestone 4 contract
        (selected.env, read by run.sh by default); created devices get
        selected-<id>.env, pointed at via the SELECTED_ENV container env."""
        if device_id and not legacy:
            return os.path.join(self.root, f"selected-{device_id}.env")
        return self.marker_path

    def list(self, device_id=None, legacy=True):
        return {"builtins": BUILTINS,
                "uploads": sorted(self.uploads.values(), key=lambda m: m["uploaded_at"]),
                "selected": self.selected(device_id, legacy)}

    def selected(self, device_id=None, legacy=True):
        """Parsed marker, or the compose default when nothing was selected."""
        sel = {"kind": "builtin", "name": os.environ.get("ESP32_FIRMWARE", "nspanel")}
        path = self.marker_for(device_id, legacy)
        if os.path.isfile(path):
            try:
                for line in open(path, encoding="utf-8"):
                    k, _, v = line.strip().partition("=")
                    if k and v:
                        sel[k.lower()] = v
            except OSError:
                pass
        return sel

    def _write_marker(self, lines, path):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, path)

    def select_builtin(self, name, device_id=None, legacy=True):
        if name not in BUILTIN_NAMES:
            raise ValueError(f"unknown builtin firmware {name!r}")
        self._write_marker(["KIND=builtin", f"ESP32_FIRMWARE={name}"],
                           self.marker_for(device_id, legacy))
        return self.selected(device_id, legacy)

    def select_upload(self, sha256, device_id=None, legacy=True):
        meta = self.uploads.get(sha256)
        if meta is None:
            raise ValueError(f"unknown firmware {sha256!r}")
        self._write_marker(["KIND=upload", "ESP32_FIRMWARE=custom",
                            f"FILE={meta['file']}", f"OFFSET={meta['flash_address']}"],
                           self.marker_for(device_id, legacy))
        return self.selected(device_id, legacy)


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

    def containers_by_name(self):
        """{container_name: {id, name, state, labels}} for every container."""
        if not self.available:
            return {}
        try:
            _, body = self._req("GET", "/containers/json?all=1")
            out = {}
            for c in json.loads(body):
                names = [n.lstrip("/") for n in c.get("Names", [])]
                if names:
                    out[names[0]] = {"id": c["Id"][:12], "name": names[0],
                                     "state": c.get("State", "unknown"),
                                     "labels": c.get("Labels", {})}
            return out
        except Exception:
            return {}

    def containers(self):
        """{service: {id, name, state}} for our compose/plain containers
        (the legacy single-panel mapping, kept for the primary device)."""
        found = {}
        for name, e in self.containers_by_name().items():
            lite = {"id": e["id"], "name": e["name"], "state": e["state"]}
            svc = e["labels"].get("com.docker.compose.service")
            if svc in ("esp32-emulator", "nextion-emulator") and svc not in found:
                found[svc] = lite
                continue
            for s, n in self.name_map.items():
                if n.strip("/") == name and s not in found:
                    found[s] = lite
        return found

    def resolve(self, device):
        """{role-service: entry} for one registry device (present only)."""
        if device.get("legacy"):
            c = self.containers()
            return {svc: c[svc] for svc in ("esp32-emulator", "nextion-emulator") if svc in c}
        by_name = self.containers_by_name()
        out = {}
        for svc, key in (("esp32-emulator", "esp32_container"),
                         ("nextion-emulator", "nextion_container")):
            e = by_name.get(device.get(key) or "")
            if e:
                out[svc] = {"id": e["id"], "name": e["name"], "state": e["state"]}
        return out

    def _id(self, service):
        c = self.containers().get(service)
        return c["id"] if c else None

    def _act_on(self, cid, act, label):
        verb = {"start": "/start", "stop": "/stop?t=5",
                "reboot": "/restart?t=5", "reset": "/restart?t=5"}[act]
        status, body = self._req("POST", f"/containers/{cid}{verb}")
        if status not in (204, 304):
            raise RuntimeError(f"{act} {label} failed: HTTP {status} {body[:200]!r}")

    def action(self, act, device=None):
        """act: start|stop|reboot|reset -> (applied_to) or raise. Legacy
        devices act by compose service name; created devices by container
        name (reboot = esp32 only, as before)."""
        roles = {"start": ["esp32-emulator", "nextion-emulator"],
                 "stop": ["esp32-emulator", "nextion-emulator"],
                 "reboot": ["esp32-emulator"],
                 "reset": ["esp32-emulator", "nextion-emulator"]}[act]
        done = []
        if device and not device.get("legacy"):
            by_name = self.containers_by_name()
            names = {"esp32-emulator": device.get("esp32_container"),
                     "nextion-emulator": device.get("nextion_container")}
            for svc in roles:
                e = by_name.get(names[svc] or "")
                if e:
                    self._act_on(e["id"], act, names[svc])
                    done.append(names[svc])
        else:
            for svc in roles:
                cid = self._id(svc)
                if cid:
                    self._act_on(cid, act, svc)
                    done.append(svc)
        if not done:
            raise RuntimeError("no matching container found (compose service label, *_CONTAINER env, or device containers)")
        return done

    def logs(self, service, tail=200, timestamps=False):
        cid = self._id(service)
        if not cid:
            raise RuntimeError(f"container for {service} not found")
        return self._logs(cid, tail, timestamps)

    def logs_for(self, container_name, tail=200, timestamps=False):
        e = self.containers_by_name().get(container_name or "")
        if not e:
            raise RuntimeError(f"container {container_name!r} not found")
        return self._logs(e["id"], tail, timestamps)

    def _logs(self, cid, tail, timestamps=False):
        ts = "&timestamps=true" if timestamps else ""
        _, body = self._req("GET", f"/containers/{cid}/logs?stdout=true&stderr=true&tail={int(tail)}{ts}")
        return demux_docker_logs(body)

    def stats_for(self, container_name):
        """One-shot container stats, or None when unavailable. cpu_percent
        is None unless both cpu and system deltas are usable (a single
        sample with zero precpu cannot honestly produce a percentage)."""
        e = self.containers_by_name().get(container_name or "")
        if not e:
            return None
        try:
            status, body = self._req("GET", f"/containers/{e['id']}/stats?stream=false")
            if status != 200:
                return None
            s = json.loads(body)
        except Exception:
            return None
        cpu, pre = s.get("cpu_stats") or {}, s.get("precpu_stats") or {}
        mem = s.get("memory_stats") or {}
        usage, limit = mem.get("usage"), mem.get("limit")
        cpu_pct = None
        try:
            cd = cpu.get("cpu_usage", {}).get("total_usage", 0) - pre.get("cpu_usage", {}).get("total_usage", 0)
            sd = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
            cpus = cpu.get("online_cpus") or len(cpu.get("cpu_usage", {}).get("percpu_usage") or []) or 1
            if cd > 0 and sd > 0:
                cpu_pct = round(100.0 * cd / sd * cpus, 2)
        except Exception:
            cpu_pct = None
        net = s.get("networks") or {}
        return {"cpu_percent": cpu_pct,
                "mem_usage_bytes": usage, "mem_limit_bytes": limit,
                "mem_percent": round(100.0 * usage / limit, 2) if usage is not None and limit else None,
                "pids": (s.get("pids_stats") or {}).get("current"),
                "network_rx_bytes": sum((v.get("rx_bytes") or 0) for v in net.values()) or None,
                "network_tx_bytes": sum((v.get("tx_bytes") or 0) for v in net.values()) or None}

    # --- container lifecycle for created devices (Stage 7) ---
    def inspect(self, ref):
        if not self.available or not ref:
            return None
        try:
            status, body = self._req("GET", f"/containers/{ref}/json")
            return json.loads(body) if status == 200 else None
        except Exception:
            return None

    def create_container(self, name, image, cmd=None, env=None, labels=None,
                         binds=None, ports=None, network=None, stdin=False):
        """Create + start one container; ports maps container->host port."""
        body = {"Image": image, "Env": env or [], "Labels": labels or {},
                "ExposedPorts": {f"{p}/tcp": {} for p in (ports or {})},
                "HostConfig": {
                    "Binds": binds or [],
                    "PortBindings": {f"{p}/tcp": [{"HostPort": str(h)}]
                                     for p, h in (ports or {}).items()},
                    "StdinOpen": bool(stdin)}}
        if cmd:
            body["Cmd"] = cmd
        if network:
            body["NetworkingConfig"] = {"EndpointsConfig": {network: {"Aliases": [name]}}}
        status, resp = self._req_json("POST", f"/containers/create?name={urllib.parse.quote(name)}", body)
        if status not in (201,):
            raise RuntimeError(f"create {name} failed: HTTP {status} {str(resp)[:200]}")
        cid = resp.get("Id") if isinstance(resp, dict) else None
        status, resp = self._req("POST", f"/containers/{cid}/start")
        if status not in (204, 304):
            raise RuntimeError(f"start {name} failed: HTTP {status} {resp[:200]!r}")
        return cid

    def _req_json(self, method, path, payload):
        conn = _UnixHTTPConnection(self.sock_path)
        try:
            conn.request(method, path, body=json.dumps(payload).encode(),
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            raw = resp.read()
            try:
                return resp.status, json.loads(raw or b"{}")
            except ValueError:
                return resp.status, raw.decode("utf-8", "ignore")
        finally:
            conn.close()

    def remove_container(self, name):
        e = self.containers_by_name().get(name or "")
        if not e:
            return False
        self._req("DELETE", f"/containers/{e['id']}?force=true&v=false")
        return True

    def discover_network(self, explicit=None):
        """Lab network name: explicit env, else this container's own network
        (self-inspect by hostname), else any known container's network."""
        if explicit:
            return explicit
        info = self.inspect(socket.gethostname())
        nets = list(((info or {}).get("NetworkSettings") or {}).get("Networks") or {})
        if nets:
            return nets[0]
        for e in self.containers_by_name().values():
            info = self.inspect(e["id"])
            nets = list(((info or {}).get("NetworkSettings") or {}).get("Networks") or {})
            if nets:
                return nets[0]
        return None

    def discover_volume(self, explicit=None, dest="/data/firmware"):
        """Firmware volume name: explicit env, else this container's mount
        at `dest` (self-inspect), else None (caller raises loudly)."""
        if explicit:
            return explicit
        info = self.inspect(socket.gethostname())
        for m in (info or {}).get("Mounts") or []:
            if m.get("Destination") == dest and m.get("Name"):
                return m["Name"]
        return None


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

    def __init__(self, dash, host, port, topic="#"):
        super().__init__(daemon=True)
        self.dash, self.host, self.port, self.topic = dash, host, port, topic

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
                s.sendall(mqtt_subscribe_packet(1, self.topic))
                with dash.lock:
                    dash.mqtt_connected = True
            elif pkt[0] & 0xF0 == 0x30:                     # PUBLISH
                topic, payload = mqtt_parse_publish(pkt)
                dash.record_mqtt(topic, payload, retained=bool(pkt[0] & 0x01))
        s.close()


# --- Stage 8 diagnostics: serial classification, MQTT/UART inspection,
#     hardware-compatibility report. Pure functions over text/state the
#     dashboard already collects; every status cites its evidence. ---
_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)\s+(.*)$")

# (key, label, regex) -- needles are the lines the live milestone tests assert
# on (tests/test_milestone1.py, test_milestone2.py, test_milestone3.py).
BOOT_MARKERS = [
    ("bootloader", "ROM/bootloader (chip revision / reset)",
     re.compile(r"rst:0x|chip revision|ESP-IDF v|2nd stage bootloader")),
    ("setup_complete", "setup() finished (ESPHome app main)",
     re.compile(r"setup\(\) finished successfully")),
    ("micropython_banner", "MicroPython banner",
     re.compile(r"MicroPython v|MPY: soft reboot|>>> $")),
    ("display_connected", "Nextion display connected over UART",
     re.compile(r"Display detected at|\[nextion[^\]]*\]: Connected")),
    ("network_ip", "Network IP assigned (Ethernet substitute for Wi-Fi)",
     re.compile(r"IP Address:\s*(\S+)")),
    ("psram", "PSRAM detected", re.compile(r"[Pp]sram|PSRAM")),
    ("mqtt_connected", "MQTT connected", re.compile(r"\[mqtt[^\]]*\]: Connected")),
    ("ha_connected", "Home Assistant API connected",
     re.compile(r"Home Assistant is connected")),
    ("blueprint_settings", "NSPanel blueprint settings complete",
     re.compile(r"Blueprint settings complete")),
]

# Measured false positives (live M6 run): a healthy first boot logs
# "No factory image, trying OTA 0" once, and the ESPHome config dump logs
# "TFT upload WDT timeout: 15000ms". So no-factory-image counts as a crash
# only as a loop (>=3), and watchdog needs triggered/expired phrasing.
CRASH_PATTERNS = [
    ("guru_meditation", re.compile(r"Guru Meditation Error")),
    ("abort", re.compile(r"abort\(\) was called")),
    ("assert_failed", re.compile(r"assert failed")),
    ("watchdog_triggered", re.compile(r"(?i)watchdog got triggered|task watchdog|WDT[^:\n]*\b(triggered|expired)\b")),
    ("load_exception", re.compile(r"load exception|,sigpanic|Interrupt wdt")),
]
_NO_FACTORY_RE = re.compile(r"No factory image")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def classify_serial(text):
    """Boot milestones + crash patterns found in an ESP32 serial log window.

    Lines may carry Docker timestamps (`timestamps=true`); those are parsed
    for boot timing and stripped. Without timestamps, timings are None --
    never guessed.
    """
    milestones, crashes, resets = [], [], 0
    no_factory = []
    first_ts, timed = None, {}
    lines = 0
    for raw in (text or "").splitlines():
        lines += 1
        raw = _ANSI_RE.sub("", raw)
        ts, line = None, raw
        m = _TS_RE.match(raw)
        if m:
            ts, line = _parse_ts(m.group(1)), m.group(2)
            if ts is not None and first_ts is None:
                first_ts = ts
        if re.search(r"rst:0x", line):
            resets += 1
        for key, label, rx in BOOT_MARKERS:
            mm = rx.search(line)
            if mm and not any(x["key"] == key for x in milestones):
                milestones.append({"key": key, "label": label, "line": line.strip()[:200]})
                if mm.re.groups >= 1 and mm.group(1):
                    milestones[-1]["detail"] = mm.group(1)
                if ts is not None:
                    timed[key] = ts
        for key, rx in CRASH_PATTERNS:
            if rx.search(line):
                crashes.append({"pattern": key, "line": line.strip()[:200]})
        if _NO_FACTORY_RE.search(line):
            no_factory.append(line.strip()[:200])
    if len(no_factory) >= 3:
        crashes.append({"pattern": "no_factory_image_loop", "count": len(no_factory),
                        "line": no_factory[0]})
    found = {x["key"] for x in milestones}
    core = ("bootloader", "setup_complete", "display_connected", "network_ip", "mqtt_connected")
    def _delta(key):
        if key in timed and first_ts is not None:
            return round((timed[key] - first_ts).total_seconds(), 2)
        return None
    if crashes:
        health = "crash_detected"
    elif "micropython_banner" in found and "setup_complete" not in found:
        health = "booted"
    elif "setup_complete" in found and "mqtt_connected" in found:
        health = "booted"
    elif "setup_complete" in found:
        health = "booted_no_mqtt"
    else:
        health = "incomplete"
    return {"health": health,
            "lines_scanned": lines,
            "milestones": milestones,
            "milestones_found": sorted(found),
            "missing_core": [k for k in core if k not in found],
            "crashes": crashes,
            "no_factory_image_lines": len(no_factory),
            "reset_lines": resets,
            "boot_to_setup_s": _delta("setup_complete"),
            "boot_to_mqtt_s": _delta("mqtt_connected"),
            "boot_to_display_s": _delta("display_connected"),
            "timestamps": first_ts is not None}


def inspect_mqtt(recent, values, prefix):
    """Per-device MQTT summary over the dashboard's recent ring + values."""
    mine = [r for r in recent if r["topic"] == prefix or r["topic"].startswith(prefix + "/")]
    kinds, availability_history = {}, []
    for r in mine:
        rest = r["topic"][len(prefix):].strip("/")
        if rest == "status":
            kind = "status"
            availability_history.append(r["payload"])
        elif rest.startswith("switch/") and rest.endswith("/state"):
            kind = "switch_state"
        elif rest.startswith("sensor/") and rest.endswith("/state"):
            kind = "sensor_state"
        elif rest:
            kind = rest.split("/", 1)[0]
        else:
            kind = "root"
        kinds[kind] = kinds.get(kind, 0) + 1
    relays = {}
    for topic, payload in values.items():
        m = re.match(re.escape(prefix) + r"/switch/([^/]+)/state$", topic)
        if m:
            relays[m.group(1)] = payload
    return {"prefix": prefix,
            "message_count_window": len(mine),
            "retained_count": sum(1 for r in mine if r.get("retained")),
            "kinds": kinds,
            "availability": values.get(prefix + "/status"),
            "availability_history": availability_history[-10:],
            "current_page": values.get(prefix + "/sensor/current_page/state"),
            "relays": relays,
            "recent": mine[-20:]}


def summarise_uart(viewer_state, tap):
    """UART summary for /api/diagnostics: Viewer /state (real engine) and/or
    the bridge tap sidecar (either engine); either may be None."""
    out = {"viewer": None, "tap": None, "commands_by_verb": {}}
    if viewer_state:
        verbs = {}
        for c in viewer_state.get("commands") or []:
            verb = re.split(r"[.\s=]", str(c).strip(), 1)[0] or "?"
            verbs[verb] = verbs.get(verb, 0) + 1
        flow = viewer_state.get("flow") or {}
        out["viewer"] = {
            "page": viewer_state.get("page"), "page_id": viewer_state.get("page_id"),
            "connected": viewer_state.get("connected"), "bkcmd": viewer_state.get("bkcmd"),
            "command_count": viewer_state.get("command_count"),
            "error_count": viewer_state.get("error_count"),
            "errors": (viewer_state.get("errors") or [])[-10:],
            "flow": {"buffered": flow.get("buffered"), "capacity": flow.get("capacity"),
                     "max_buffered": flow.get("max_buffered"), "overflows": flow.get("overflows"),
                     "lost": flow.get("lost")},
            "touching": viewer_state.get("touching"), "asleep": viewer_state.get("asleep"),
        }
        out["commands_by_verb"] = verbs
    if tap:
        t = tap.get("tap") if isinstance(tap, dict) and "tap" in tap else tap
        if isinstance(t, dict):
            out["tap"] = {k: t.get(k) for k in
                          ("started_at", "rx_bytes", "tx_bytes", "rx_frames",
                           "tx_frames", "tx_errors", "partial_rx_bytes", "partial_tx_bytes")}
            out["tap"]["recent"] = (t.get("records") or [])[-20:]
    return out


def hardware_compatibility(serial_diag, mqtt_insp, viewer_state, nextion_logs):
    """Compatibility rows (PRD 1.1: document unsupported behaviour, don't hide it).

    Statuses: evidenced (seen in this device's signals) | substituted |
    firmware_state_only | degraded | unsupported | not_modelled |
    not_evidenced. Static rows cite the measured QEMU limits (Milestone 1).
    """
    found = set(serial_diag.get("milestones_found") or [])
    rows = []

    def row(component, status, evidence):
        rows.append({"component": component, "status": status, "evidence": evidence})

    row("esp32_cpu", "evidenced" if "bootloader" in found else "not_evidenced",
        "chip-revision/reset line in serial" if "bootloader" in found
        else "no bootloader line in the serial window")
    row("flash_storage", "evidenced" if ("setup_complete" in found or "micropython_banner" in found)
        else "not_evidenced", "firmware reached app main" if found & {"setup_complete", "micropython_banner"}
        else "no app-main line in the serial window")
    row("psram", "evidenced" if "psram" in found else "not_evidenced",
        "PSRAM line in serial" if "psram" in found else "no PSRAM line (QEMU -m 4M provides it; not seen in window)")
    row("ethernet_open_eth", "evidenced" if "network_ip" in found else "not_evidenced",
        "IP assigned over open_eth" if "network_ip" in found else "no IP line in the serial window")
    row("wifi_radio", "unsupported",
        "QEMU/xtensa has no Wi-Fi radio model; open_eth Ethernet is the documented substitute (README.milestone1.md)")
    logs_low = (nextion_logs or "").lower()
    scripts_off = "scripts off" in logs_low
    scripts_partial = "scripts partial" in logs_low
    row("nextion_uart", "evidenced" if ("display_connected" in found or viewer_state) else "not_evidenced",
        "firmware display handshake / viewer commands" if ("display_connected" in found or viewer_state)
        else "no display handshake in the serial window and no viewer state")
    row("hmi_scripts", "degraded" if (scripts_off or scripts_partial) else "not_evidenced",
        "nextion log reports HMI scripts off (unsupported instructions; structure/render/touch still run, "
        "report_display shim covers the boot path)" if scripts_off
        else "nextion log reports HMI scripts partial (unsupported lines dropped; supported events incl. "
             "page navigation run, report_display shim covers the boot path)" if scripts_partial
        else "no scripts-degradation line in nextion logs (scripts state not directly observable from here)")
    row("mqtt", "evidenced" if ("mqtt_connected" in found or mqtt_insp.get("availability")) else "not_evidenced",
        f"availability={mqtt_insp.get('availability')!r}, {mqtt_insp.get('message_count_window', 0)} msgs in window"
        if ("mqtt_connected" in found or mqtt_insp.get("availability")) else "no MQTT connect/availability seen")
    row("esphome_api_ha", "evidenced" if (found & {"ha_connected", "blueprint_settings"}) else "not_evidenced",
        "HA API/blueprint completion lines in serial" if found & {"ha_connected", "blueprint_settings"}
        else "no HA-connected/blueprint-complete line in the serial window")
    relays = mqtt_insp.get("relays") or {}
    row("relays_gpio", "firmware_state_only" if relays else "not_evidenced",
        f"relay states via MQTT: {relays}; no electrical load exists in QEMU" if relays
        else "no relay state topics seen; no electrical load exists in QEMU either way")
    row("physical_buttons", "not_modelled",
        "no GPIO injection path into QEMU; the dashboard touch path is the display, which is end-to-end (Milestone 2/4)")
    row("adc_thermistor", "substituted",
        "QEMU variant replaces the ADC source with a fixed-voltage template sensor (README.milestone1.md)")
    row("i2c", "not_evidenced", "shipped NSPanel-Easy core config uses no I2C")
    row("bluetooth", "not_evidenced", "Bluetooth proxy addon is not in the QEMU variant packages")
    summary = {}
    for r in rows:
        summary[r["status"]] = summary.get(r["status"], 0) + 1
    return {"rows": rows, "summary": summary}


# --- device registry (Stage 7) ---
DEVICE_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9_-]*[a-z0-9])?$")
PORT_BASES = {"api": 6053, "viewer": 8080, "uart": 5000}


def valid_device_name(name):
    return bool(name) and len(name) <= 24 and DEVICE_NAME_RE.match(name) is not None


class DeviceRegistry:
    """Persisted panel list (devices.json on the firmware volume). The first
    device is always the legacy/primary panel; created panels follow."""

    def __init__(self, path, legacy):
        self.path = path
        self._lock = threading.Lock()
        self.devices = []
        if path and os.path.isfile(path):
            try:
                self.devices = json.load(open(path, encoding="utf-8")).get("devices", [])
            except (ValueError, OSError):
                self.devices = []
        if not any(d.get("id") == legacy["id"] for d in self.devices):
            self.devices.insert(0, legacy)

    def _save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"devices": self.devices}, f, indent=1, sort_keys=True)
        os.replace(tmp, self.path)

    def list(self):
        return list(self.devices)

    def primary(self):
        return self.devices[0]

    def get(self, device_id):
        if not device_id:
            return self.primary()
        for d in self.devices:
            if d.get("id") == device_id:
                return d
        raise ValueError(f"unknown device {device_id!r}")

    def add(self, device):
        with self._lock:
            self.devices.append(device)
            self._save()

    def remove(self, device_id):
        with self._lock:
            self.devices = [d for d in self.devices if d["id"] != device_id]
            self._save()

    def set_firmware(self, device_id, spec):
        with self._lock:
            self.get(device_id)["firmware"] = spec
            self._save()

    def alloc_port(self, kind):
        used = {d.get("ports", {}).get(kind) for d in self.devices}
        n = PORT_BASES[kind]
        while n in used:
            n += 1
        return n

    def alloc_seed(self):
        used = {d.get("mac_seed", 1) for d in self.devices}
        n = 2
        while n in used:
            n += 1
        return n

    def auto_name(self):
        used = {d["id"] for d in self.devices}
        n = 2
        while f"nspanel-{n:02d}" in used:
            n += 1
        return f"nspanel-{n:02d}"


# --- Stage 8 scenarios: declarative power/touch/wait/expect_* steps run
#     against the same real sources as the API (docker logs, MQTT values,
#     viewer state). `{device}` in a string is replaced with the device name. ---
SCENARIO_ACTIONS = ("start", "stop", "reboot", "reset", "touch", "wait",
                    "expect_serial", "expect_mqtt", "expect_display_page", "expect_relay")
BUILTIN_SCENARIOS = {
    "reboot-reconnect": {
        "name": "reboot-reconnect",
        "description": "Reboot the ESP32 and require its MQTT availability to come back online.",
        "steps": [
            {"action": "reboot"},
            {"action": "expect_mqtt", "topic": "{device}/status", "payload": "online",
             "timeout_s": 300, "poll_s": 5},
        ],
    },
    "touch-display": {
        "name": "touch-display",
        "description": "Send a centre touch down/up to the display and require a page to be reported.",
        "steps": [
            {"action": "touch", "kind": "down", "x": 240, "y": 160},
            {"action": "touch", "kind": "up", "x": 240, "y": 160},
            {"action": "wait", "seconds": 2},
            {"action": "expect_display_page_any", "timeout_s": 30, "poll_s": 2},
        ],
    },
}
# expect_display_page_any is an accepted alias form of expect_display_page
# with no fixed page; normalise it during validation.
SCENARIO_ACTIONS = SCENARIO_ACTIONS + ("expect_display_page_any",)


def validate_scenario(scenario):
    if not isinstance(scenario, dict):
        raise ValueError("scenario must be an object")
    steps = scenario.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("scenario.steps must be a non-empty list")
    if len(steps) > 50:
        raise ValueError("scenario has too many steps (max 50)")
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict) or not step.get("action"):
            raise ValueError(f"step {i}: missing action")
        if step["action"] not in SCENARIO_ACTIONS:
            raise ValueError(f"step {i}: unknown action {step['action']!r} (want one of {', '.join(SCENARIO_ACTIONS)})")
        if step["action"] == "expect_serial" and not step.get("contains"):
            raise ValueError(f"step {i}: expect_serial needs 'contains'")
        if step["action"] == "expect_mqtt" and not step.get("topic"):
            raise ValueError(f"step {i}: expect_mqtt needs 'topic'")
        if step["action"] == "expect_display_page" and not step.get("page"):
            raise ValueError(f"step {i}: expect_display_page needs 'page'")
        if step["action"] == "expect_relay" and not (step.get("relay") and step.get("payload") is not None):
            raise ValueError(f"step {i}: expect_relay needs 'relay' and 'payload'")
    return scenario


def _subst(obj, device_name):
    if isinstance(obj, str):
        return obj.replace("{device}", device_name)
    if isinstance(obj, list):
        return [_subst(v, device_name) for v in obj]
    if isinstance(obj, dict):
        return {k: _subst(v, device_name) for k, v in obj.items()}
    return obj


# --- shared dashboard state ---
class Dashboard:
    def __init__(self, firmware_dir, docker=None, nextion_http="http://nextion-emulator:8080",
                 mqtt_prefix="nspanel-emu", token=None, enable_mqtt=False,
                 mqtt_host="mosquitto", mqtt_port=1883,
                 esp32_image="virtual-nspanel/esp32-emulator",
                 nextion_image="virtual-nspanel/nextion-emulator",
                 lab_network=None, firmware_volume=None):
        self.store = FirmwareStore(firmware_dir)
        self.docker = docker
        self.nextion_http = nextion_http.rstrip("/")
        self.prefix = mqtt_prefix
        self.token = token
        self.esp32_image = esp32_image
        self.nextion_image = nextion_image
        self.lab_network = lab_network
        self.firmware_volume = firmware_volume
        name_map = docker.name_map if docker else {}
        sel = self.store.selected()
        legacy_fw = ({"kind": "upload", "sha256": sel.get("file", "")[:-4]}
                     if sel.get("kind") == "upload" and sel.get("file", "").endswith(".bin")
                     else {"kind": "builtin", "name": sel.get("esp32_firmware", "nspanel")})
        legacy = {"id": mqtt_prefix, "name": mqtt_prefix, "legacy": True, "mac_seed": 1,
                  "esp32_container": name_map.get("esp32-emulator"),
                  "nextion_container": name_map.get("nextion-emulator"),
                  "ports": {"api": 6053, "viewer": 8080, "uart": 5000},
                  "firmware": legacy_fw,
                  "created_at": datetime.now(timezone.utc).isoformat()}
        self.registry = DeviceRegistry(os.path.join(firmware_dir, "devices.json"), legacy)
        self._device_lock = threading.Lock()
        self.lock = threading.Lock()
        self.closed = False
        self.mqtt_connected = False
        self.mqtt_values = {}
        self.mqtt_recent = []        # newest last, capped
        self.hw_events = []          # touches proxied here + relay changes
        self._relay_prev = {}
        self.touch_stats = {"count": 0, "last_ms": None, "total_ms": 0.0, "max_ms": None}
        self.subscriber = None
        if enable_mqtt:
            self.subscriber = MqttSubscriber(self, mqtt_host, mqtt_port, "#")
            self.subscriber.start()

    # --- devices (Stage 7) ---
    def get_device(self, device_id=None):
        return self.registry.get(device_id)

    def nextion_base(self, device=None):
        if device is None or device.get("legacy"):
            return self.nextion_http
        return f"http://{device['nextion_container']}:8080"

    def _validate_firmware_spec(self, spec):
        if spec.get("kind") == "upload":
            if spec.get("sha256") not in self.store.uploads:
                raise ValueError(f"unknown firmware {spec.get('sha256')!r}")
        elif spec.get("name", "nspanel") not in BUILTIN_NAMES:
            raise ValueError(f"unknown builtin firmware {spec.get('name')!r}")
        return {"kind": spec.get("kind", "builtin"), "name": spec.get("name", "nspanel"),
                "sha256": spec.get("sha256")}

    def create_device(self, name=None, firmware=None):
        if not self.docker or not self.docker.available:
            raise RuntimeError("docker unavailable: cannot create device containers")
        with self._device_lock:
            name = name or self.registry.auto_name()
            if not valid_device_name(name):
                raise ValueError(f"invalid device name {name!r} (want [a-z0-9_-], <=24 chars)")
            if any(d["id"] == name for d in self.registry.list()):
                raise ValueError(f"device {name!r} already exists")
            spec = self._validate_firmware_spec(firmware or {"kind": "builtin", "name": "nspanel"})
            if spec["kind"] == "builtin" and spec["name"] == "nspanel" and len(name) > 11:
                raise ValueError(f"device name {name!r} is longer than the baked-in "
                                 "'nspanel-emu' (11 chars): the in-place flash rename "
                                 "needs same-or-shorter names for builtin firmware")
            network = self.docker.discover_network(self.lab_network)
            if not network:
                raise RuntimeError("cannot discover the lab network (no LAB_NETWORK env and "
                                   "own-container inspect failed); set LAB_NETWORK")
            volume = self.docker.discover_volume(self.firmware_volume)
            if not volume:
                raise RuntimeError("cannot discover the firmware volume (no FIRMWARE_VOLUME "
                                   "env and no mount at /data/firmware); set FIRMWARE_VOLUME")
            esp_name, nxt_name = f"vnp-{name}-esp32", f"vnp-{name}-nextion"
            ports = {k: self.registry.alloc_port(k) for k in PORT_BASES}
            seed = self.registry.alloc_seed()
            labels = {"virtual-nspanel.device": name}
            created = []
            try:
                self.docker.create_container(
                    nxt_name, self.nextion_image,
                    # --start-page "" like compose: boot splash first, so the
                    # firmware's page change to home is reported to it.
                    cmd=["python3", "-u", "run_emulator.py", "--host", "0.0.0.0",
                         "--hmi-path", "/app/displays/hmi/nspanel_landscape.hmi",
                         "--start-page", ""],
                    labels={**labels, "virtual-nspanel.role": "nextion"},
                    ports={5000: ports["uart"], 8080: ports["viewer"]}, network=network)
                created.append(nxt_name)
                # Marker first: the esp32 container reads it at start.
                if spec["kind"] == "upload":
                    self.store.select_upload(spec["sha256"], device_id=name, legacy=False)
                    fw_env = "custom"
                else:
                    self.store.select_builtin(spec["name"], device_id=name, legacy=False)
                    fw_env = spec["name"]
                self.docker.create_container(
                    esp_name, self.esp32_image,
                    env=[f"ESP32_FIRMWARE={fw_env}",
                         f"SELECTED_ENV=/firmware/selected-{name}.env",
                         f"DEVICE_ID={name}", f"DEVICE_NAME={name}",
                         f"DEVICE_MAC_SEED={seed}", f"NEXTION_TCP={nxt_name}:5000"],
                    labels={**labels, "virtual-nspanel.role": "esp32"},
                    binds=[f"{volume}:/firmware"], ports={6053: ports["api"]},
                    network=network, stdin=True)
                created.append(esp_name)
            except Exception:
                for cname in created:
                    try:
                        self.docker.remove_container(cname)
                    except Exception:
                        pass
                marker = self.store.marker_for(name, legacy=False)
                if os.path.isfile(marker):
                    os.remove(marker)
                raise
            device = {"id": name, "name": name, "legacy": False, "mac_seed": seed,
                      "esp32_container": esp_name, "nextion_container": nxt_name,
                      "ports": ports, "firmware": {"kind": spec["kind"],
                      **({"name": spec["name"]} if spec["kind"] == "builtin" else {"sha256": spec["sha256"]})},
                      "created_at": datetime.now(timezone.utc).isoformat()}
            self.registry.add(device)
            return device

    def duplicate_device(self, source_id, name=None):
        src = self.registry.get(source_id)
        return self.create_device(name, dict(src.get("firmware") or {"kind": "builtin", "name": "nspanel"}))

    def delete_device(self, device_id):
        with self._device_lock:
            device = self.registry.get(device_id)
            if device.get("legacy"):
                raise ValueError("the primary device is managed by Compose / the host "
                                 "docker run; delete it there, not from the dashboard")
            if not self.docker or not self.docker.available:
                raise RuntimeError("docker unavailable: cannot delete device containers")
            for cname in (device.get("esp32_container"), device.get("nextion_container")):
                self.docker.remove_container(cname)
            for fname in (f"selected-{device_id}.env", f"flash-{device_id}.bin",
                          f"efuse-{device_id}.bin"):
                path = os.path.join(self.store.root, fname)
                if os.path.isfile(path):
                    os.remove(path)
            for man in self.list_snapshots(device_id):
                shutil.rmtree(os.path.join(self.store.root, "snapshots", man["id"]),
                              ignore_errors=True)
            self.registry.remove(device_id)
            return device_id

    def device_summaries(self):
        out = []
        for d in self.registry.list():
            containers = self.docker.resolve(d) if self.docker else {}
            out.append({**{k: d.get(k) for k in ("id", "name", "legacy", "mac_seed", "ports", "firmware")},
                        "esp32_container": d.get("esp32_container"),
                        "nextion_container": d.get("nextion_container"),
                        "running": containers.get("esp32-emulator", {}).get("state") == "running",
                        "containers": containers})
        return out

    def record_mqtt(self, topic, payload, retained=False):
        dev_prefix = topic.split("/", 1)[0]
        with self.lock:
            self.mqtt_values[topic] = payload
            self.mqtt_recent.append({"time": time.strftime("%H:%M:%S"), "topic": topic,
                                     "payload": payload, "retained": bool(retained)})
            del self.mqtt_recent[:-200]
            m = re.match(re.escape(dev_prefix) + r"/switch/([^/]+)/state$", topic)
            key = (dev_prefix, m.group(1)) if m else None
            if m and self._relay_prev.get(key) != payload:
                self._relay_prev[key] = payload
                self.hw_events.append({"time": time.strftime("%H:%M:%S"), "device": dev_prefix,
                                       "event": f"relay {m.group(1)} -> {payload}"})
                del self.hw_events[:-100]

    def record_touch(self, kind, x, y, device=None):
        with self.lock:
            self.hw_events.append({"time": time.strftime("%H:%M:%S"), "device": device,
                                   "event": f"touch {kind} ({x},{y})"})
            del self.hw_events[:-100]

    def record_touch_latency(self, ms):
        """Measured dashboard->viewer proxy round-trip (not firmware latency)."""
        with self.lock:
            s = self.touch_stats
            s["count"] += 1
            s["last_ms"] = round(ms, 2)
            s["total_ms"] = round(s["total_ms"] + ms, 2)
            s["max_ms"] = round(ms, 2) if s["max_ms"] is None else round(max(s["max_ms"], ms), 2)

    def touch_performance(self):
        with self.lock:
            s = dict(self.touch_stats)
        s["avg_ms"] = round(s["total_ms"] / s["count"], 2) if s["count"] else None
        return s

    def mqtt_value(self, topic):
        with self.lock:
            return self.mqtt_values.get(topic)

    def mqtt_state(self, prefix=None):
        prefix = prefix or self.prefix
        with self.lock:
            relays = {}
            for topic, payload in self.mqtt_values.items():
                m = re.match(re.escape(prefix) + r"/switch/([^/]+)/state$", topic)
                if m:
                    relays[m.group(1)] = payload
            return {"connected": self.mqtt_connected,
                    "broker_topic": prefix,
                    "availability": self.mqtt_values.get(prefix + "/status"),
                    "current_page": self.mqtt_values.get(prefix + "/sensor/current_page/state"),
                    "relays": relays,
                    "recent": [r for r in self.mqtt_recent if r["topic"].startswith(prefix + "/")][-50:]}

    def display_state(self, base=None):
        """Viewer /state of the nextion emulator, or None when it is not up."""
        try:
            with urllib.request.urlopen((base or self.nextion_http) + "/state", timeout=3) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except Exception:
            return None

    def status(self, device_id=None):
        device = self.get_device(device_id)
        containers = (self.docker.resolve(device) if self.docker else {}) or {}
        if device.get("legacy") and not self.docker:
            containers = {}
        page = self.display_state(self.nextion_base(device))
        return {"device": device["name"],
                "device_id": device["id"],
                "devices": self.device_summaries(),
                "containers": containers,
                "running": containers.get("esp32-emulator", {}).get("state") == "running",
                "firmware": self.store.list(device["id"], device.get("legacy", False)),
                "mqtt": self.mqtt_state(device["name"]),
                "display": {"page": page.get("page") if page else None,
                            "uart_recent": page.get("commands", []) if page else [],
                            "errors": page.get("errors") if page else None},
                "hardware_events": list(self.hw_events[-50:])}

    def serial_text(self, service, device_id=None, timestamps=False, tail=200):
        if not self.docker:
            return "docker unavailable"
        device = self.get_device(device_id)
        try:
            if device.get("legacy"):
                return self.docker.logs(service, tail=tail, timestamps=timestamps)
            name = device.get("esp32_container" if service == "esp32-emulator" else "nextion_container")
            return self.docker.logs_for(name, tail=tail, timestamps=timestamps)
        except TypeError:
            # minimal docker doubles without tail/timestamps parameters
            if device.get("legacy"):
                return self.docker.logs(service)
            name = device.get("esp32_container" if service == "esp32-emulator" else "nextion_container")
            return self.docker.logs_for(name)

    # --- Stage 8 diagnostics ---
    def _esp_running(self, device):
        if not self.docker:
            return False
        containers = self.docker.resolve(device) or {}
        return containers.get("esp32-emulator", {}).get("state") == "running"

    def _container_inspect_summary(self, device):
        """{role: {status, started_at, restart_count, uptime_s}} via inspect."""
        out = {}
        if not self.docker:
            return out
        containers = (self.docker.resolve(device) or {})
        for role, entry in containers.items():
            inspect = getattr(self.docker, "inspect", None)
            info = (inspect(entry.get("name") or entry.get("id")) if inspect else None) or {}
            state = info.get("State") or {}
            started = _parse_ts(state.get("StartedAt") or "")
            uptime = None
            if started is not None and state.get("Running"):
                now = started.tzinfo and datetime.now(started.tzinfo) or datetime.now(timezone.utc)
                uptime = round((now - started).total_seconds(), 1)
            out[role] = {"status": state.get("Status") or entry.get("state"),
                         "started_at": state.get("StartedAt"),
                         "restart_count": info.get("RestartCount"),
                         "uptime_s": uptime,
                         "exit_code": state.get("ExitCode")}
        return out

    def _fetch_tap(self, device):
        """Bridge tap sidecar (viewer-port+1, in-lab DNS); None when absent
        (stub viewers, sidecar disabled) -- summarise_uart says so honestly."""
        base = self.nextion_base(device)
        try:
            parts = urllib.parse.urlparse(base)
            if not parts.port:
                return None
            url = parts._replace(netloc=f"{parts.hostname}:{parts.port + 1}").geturl() + "/debug.json"
            with urllib.request.urlopen(url, timeout=1.5) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except Exception:
            return None

    def diagnostics(self, device_id=None):
        device = self.get_device(device_id)
        base = self.nextion_base(device)
        serial_error = None
        try:
            serial_raw = self.serial_text("esp32-emulator", device["id"], timestamps=True, tail=1000)
        except Exception as e:
            serial_raw, serial_error = "", str(e)
        serial_diag = classify_serial(serial_raw)
        if serial_error:
            serial_diag["error"] = serial_error
        try:
            nextion_logs = self.serial_text("nextion-emulator", device["id"], tail=1000)
        except Exception:
            nextion_logs = ""
        viewer = self.display_state(base)
        with self.lock:
            recent, values = list(self.mqtt_recent), dict(self.mqtt_values)
        mqtt_insp = inspect_mqtt(recent, values, device["name"])
        uart = summarise_uart(viewer, self._fetch_tap(device))
        containers = (self.docker.resolve(device) if self.docker else {}) or {}
        stats = {}
        if self.docker:
            for role, entry in containers.items():
                fn = getattr(self.docker, "stats_for", None)
                stats[role] = fn(entry.get("name")) if fn else None
        return {
            "device": device["name"], "device_id": device["id"],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "serial": serial_diag,
            "mqtt": mqtt_insp,
            "uart": uart,
            "hardware_compatibility": hardware_compatibility(serial_diag, mqtt_insp, viewer, nextion_logs),
            "performance": {
                "containers": self._container_inspect_summary(device),
                "stats": stats,
                "boot_to_setup_s": serial_diag["boot_to_setup_s"],
                "boot_to_mqtt_s": serial_diag["boot_to_mqtt_s"],
                "boot_to_display_s": serial_diag["boot_to_display_s"],
                "touch_proxy": self.touch_performance(),
                "uart_viewer_command_count": (viewer or {}).get("command_count"),
                "uart_viewer_error_count": (viewer or {}).get("error_count"),
            },
            "hardware_events": list(self.hw_events[-50:]),
            "snapshots": self.list_snapshots(device_id=device["id"]),
        }

    # --- Stage 8 firmware snapshots ---
    _SNAPSHOT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")

    def _snapshots_root(self):
        root = os.path.join(self.store.root, "snapshots")
        os.makedirs(root, exist_ok=True)
        return root

    def create_snapshot(self, device_id=None, label=""):
        device = self.get_device(device_id)
        label = re.sub(r"[^a-z0-9_-]", "-", (label or "snapshot").lower()).strip("-") or "snapshot"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        sid, n = f"{stamp}-{label}", 1
        root = self._snapshots_root()
        while os.path.exists(os.path.join(root, sid)):
            n += 1
            sid = f"{stamp}-{label}-{n}"
        target = os.path.join(root, sid)
        os.makedirs(target)
        candidates = [self.store.marker_for(device["id"], device.get("legacy", False))]
        if not device.get("legacy"):
            candidates += [os.path.join(self.store.root, f"flash-{device['id']}.bin"),
                           os.path.join(self.store.root, f"efuse-{device['id']}.bin")]
        files = {}
        for path in candidates:
            if os.path.isfile(path):
                data = open(path, "rb").read()
                with open(os.path.join(target, os.path.basename(path)), "wb") as f:
                    f.write(data)
                files[os.path.basename(path)] = {"sha256": hashlib.sha256(data).hexdigest(),
                                                  "size": len(data)}
        running = self._esp_running(device)
        manifest = {"id": sid, "label": label, "created_at": datetime.now(timezone.utc).isoformat(),
                    "device_id": device["id"],
                    "firmware_selection": self.store.selected(device["id"], device.get("legacy", False)),
                    "files": files,
                    "flash_on_volume": any(k.startswith("flash-") for k in files),
                    "consistent": not running,
                    "note": ("esp32 was running; live flash copy may be mid-write"
                             if running else "esp32 was not running at snapshot time")}
        with open(os.path.join(target, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=1, sort_keys=True)
        return manifest

    def list_snapshots(self, device_id=None):
        root = os.path.join(self.store.root, "snapshots")
        if not os.path.isdir(root):
            return []
        out = []
        for name in sorted(os.listdir(root)):
            mpath = os.path.join(root, name, "manifest.json")
            if not os.path.isfile(mpath):
                continue
            try:
                man = json.load(open(mpath, encoding="utf-8"))
            except (ValueError, OSError):
                continue
            if device_id and man.get("device_id") != device_id:
                continue
            out.append(man)
        return out

    def _load_snapshot(self, snapshot_id):
        if not snapshot_id or not self._SNAPSHOT_RE.match(snapshot_id):
            raise ValueError(f"invalid snapshot id {snapshot_id!r}")
        sdir = os.path.join(self._snapshots_root(), snapshot_id)
        mpath = os.path.join(sdir, "manifest.json")
        if not os.path.isfile(mpath):
            raise ValueError(f"unknown snapshot {snapshot_id!r}")
        return sdir, json.load(open(mpath, encoding="utf-8"))

    def restore_snapshot(self, snapshot_id):
        sdir, man = self._load_snapshot(snapshot_id)
        device = self.get_device(man.get("device_id"))
        if self._esp_running(device):
            raise RuntimeError("esp32 container is running; stop the device before "
                               "restoring a flash snapshot (QEMU holds the flash open)")
        # Verify everything before touching anything.
        blobs = {}
        for fname, meta in (man.get("files") or {}).items():
            path = os.path.join(sdir, fname)
            if not os.path.isfile(path):
                raise ValueError(f"snapshot file missing: {fname}")
            data = open(path, "rb").read()
            if hashlib.sha256(data).hexdigest() != meta.get("sha256"):
                raise ValueError(f"snapshot file corrupted (sha256 mismatch): {fname}")
            if len(data) != meta.get("size"):
                raise ValueError(f"snapshot file size mismatch: {fname}")
            blobs[fname] = data
        restored = []
        marker_dest = self.store.marker_for(device["id"], device.get("legacy", False))
        for fname, data in blobs.items():
            if fname.startswith("selected") and fname.endswith(".env"):
                dest = marker_dest
            else:
                dest = os.path.join(self.store.root, fname)
            tmp = dest + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, dest)
            restored.append(fname)
        if not any(k.startswith("selected") and k.endswith(".env") for k in blobs):
            # Snapshot taken with no selection marker: restoring it means
            # back to the env default, i.e. remove the current marker.
            if os.path.isfile(marker_dest):
                os.remove(marker_dest)
                restored.append(os.path.basename(marker_dest) + " (removed)")
        sel = self.store.selected(device["id"], device.get("legacy", False))
        if sel.get("kind") == "upload" and sel.get("file", "").endswith(".bin"):
            spec = {"kind": "upload", "sha256": sel["file"][:-4]}
        else:
            spec = {"kind": "builtin", "name": sel.get("esp32_firmware", "nspanel")}
        self.registry.set_firmware(device["id"], spec)
        return {**man, "restored_files": restored, "firmware_selection": sel}

    def delete_snapshot(self, snapshot_id):
        sdir, man = self._load_snapshot(snapshot_id)
        shutil.rmtree(sdir)
        return man.get("id") or snapshot_id

    # --- Stage 8 scenarios ---
    def _poll(self, fn, timeout_s, poll_s):
        deadline = time.time() + max(0.0, float(timeout_s))
        last = None
        while True:
            try:
                last = fn()
                if last:
                    return last, True
            except Exception as e:
                last = str(e)
            if time.time() >= deadline:
                return last, False
            time.sleep(max(0.05, float(poll_s)))

    def run_scenario(self, scenario_or_name, device_id=None):
        if isinstance(scenario_or_name, str):
            if scenario_or_name not in BUILTIN_SCENARIOS:
                raise ValueError(f"unknown builtin scenario {scenario_or_name!r}")
            scenario = json.loads(json.dumps(BUILTIN_SCENARIOS[scenario_or_name]))
        else:
            scenario = scenario_or_name
        validate_scenario(scenario)
        device = self.get_device(device_id)
        steps = _subst(scenario["steps"], device["name"])
        results, started = [], time.time()
        stop_on_failure = bool(scenario.get("stop_on_failure", True))
        for i, step in enumerate(steps, 1):
            t0, ok, detail = time.time(), True, ""
            action = step["action"]
            try:
                if action in ("start", "stop", "reboot", "reset"):
                    if not self.docker:
                        raise RuntimeError("docker unavailable")
                    detail = "applied to " + ", ".join(self.docker.action(action, device))
                elif action == "touch":
                    kind = step.get("kind", "down")
                    x, y = int(step.get("x", 240)), int(step.get("y", 160))
                    self.record_touch(kind, x, y, device["id"])
                    t1 = time.monotonic()
                    req = urllib.request.Request(
                        self.nextion_base(device) + "/touch",
                        data=json.dumps({"kind": kind, "x": x, "y": y}).encode(),
                        method="POST", headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=5) as r:
                        r.read()
                    self.record_touch_latency((time.monotonic() - t1) * 1000)
                    detail = f"touch {kind} ({x},{y}) proxied to viewer"
                elif action == "wait":
                    secs = float(step.get("seconds", 0))
                    if secs < 0 or secs > 300:
                        raise ValueError(f"wait seconds out of range (0..300): {secs}")
                    time.sleep(secs)
                    detail = f"waited {secs}s"
                elif action == "expect_serial":
                    needle = step["contains"]
                    timeout_s, poll_s = step.get("timeout_s", 120), step.get("poll_s", 2)
                    val, ok = self._poll(
                        lambda: needle in self.serial_text("esp32-emulator", device["id"]),
                        timeout_s, poll_s)
                    detail = (f"serial contains {needle!r}" if ok
                              else f"serial never contained {needle!r} within {timeout_s}s")
                elif action == "expect_mqtt":
                    topic, payload = step["topic"], step.get("payload")
                    timeout_s, poll_s = step.get("timeout_s", 120), step.get("poll_s", 2)
                    def _mqtt_ok(topic=topic, payload=payload):
                        v = self.mqtt_value(topic)
                        return v is not None and (payload is None or v == payload)
                    _v, ok = self._poll(_mqtt_ok, timeout_s, poll_s)
                    detail = (f"{topic} == {payload!r}" if payload is not None else f"{topic} seen") if ok \
                        else f"{topic} never matched {payload!r} within {timeout_s}s (last={self.mqtt_value(topic)!r})"
                elif action in ("expect_display_page", "expect_display_page_any"):
                    want = step.get("page")
                    timeout_s, poll_s = step.get("timeout_s", 120), step.get("poll_s", 2)
                    def _page_ok(want=want):
                        st = self.display_state(self.nextion_base(device))
                        page = st.get("page") if st else None
                        return page is not None and (want is None or page == want)
                    _v, ok = self._poll(_page_ok, timeout_s, poll_s)
                    cur = (self.display_state(self.nextion_base(device)) or {}).get("page")
                    detail = (f"display page {cur!r}" if ok
                              else f"display page never {want!r} within {timeout_s}s (last={cur!r})")
                elif action == "expect_relay":
                    relay, payload = step["relay"], step["payload"]
                    timeout_s, poll_s = step.get("timeout_s", 120), step.get("poll_s", 2)
                    def _relay_ok(relay=relay, payload=payload):
                        return self.mqtt_state(device["name"])["relays"].get(relay) == payload
                    _v, ok = self._poll(_relay_ok, timeout_s, poll_s)
                    cur = self.mqtt_state(device["name"])["relays"].get(relay)
                    detail = (f"relay {relay} == {payload!r}" if ok
                              else f"relay {relay} never {payload!r} within {timeout_s}s (last={cur!r})")
            except Exception as e:
                ok, detail = False, str(e)
            results.append({"step": i, "action": action, "ok": bool(ok),
                            "detail": detail, "elapsed_s": round(time.time() - t0, 2)})
            if not ok and stop_on_failure:
                break
        completed = len(results) == len(steps)
        return {"name": scenario.get("name", "custom"), "device": device["id"],
                "passed": bool(completed and all(r["ok"] for r in results)),
                "elapsed_s": round(time.time() - started, 2), "steps": results}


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
 <p>Device: <select id="devsel" onchange="DEV=this.value;refresh()"></select>
  <button onclick="devAct('create')">New panel</button>
  <button onclick="devAct('duplicate')">Duplicate selected</button>
  <button onclick="devAct('delete')">Delete selected</button> <span id="devmsg"></span></p>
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
<section><h2>Diagnostics &amp; scenarios (Stage 8)</h2>
 <p><button onclick="showDiag()">Refresh diagnostics</button>
  <select id="scen"></select><button onclick="runScen()">Run scenario</button>
  <span id="scenmsg"></span></p>
 <pre id="diag">(not loaded)</pre><pre id="scenout"></pre></section>
<section><h2>Firmware snapshots</h2>
 <p><input id="snaplabel" placeholder="label (optional)">
  <button onclick="takeSnap()">Take snapshot</button> <span id="snapmsg"></span></p>
 <div id="snaps"></div></section>
<section><h2>ESP32 serial console</h2><pre id="serial"></pre></section>
<section><h2>UART traffic (display commands)</h2><pre id="uart"></pre></section>
<section><h2>MQTT traffic</h2><pre id="mqtt"></pre></section>
<section><h2>Hardware events</h2><pre id="hw"></pre></section>
<script>
const $=id=>document.getElementById(id), J=(u,o)=>fetch(u,o).then(r=>r.json());
let DEV='';
const dq=()=>DEV?'device='+encodeURIComponent(DEV):'';
const devBody=o=>DEV?{...o,device:DEV}:o;
async function power(a){await J('/api/power',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(devBody({action:a}))});refresh();}
async function devAct(act){
 let r;
 if(act==='create') r=await fetch('/api/devices',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
 else if(act==='duplicate') r=await fetch('/api/devices/'+encodeURIComponent(DEV)+'/duplicate',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
 else r=await fetch('/api/devices/'+encodeURIComponent(DEV),{method:'DELETE'});
 const b=await r.json().catch(()=>({}));
 $('devmsg').textContent=r.status<300?(act==='delete'?'deleted '+DEV:'created '+(b.id||'')):'error '+(b.error||r.status);
 if(r.status<300&&act!=='delete'){DEV=b.id||DEV;}
 if(act==='delete'){DEV='';}
 refresh();
}
$('up').onsubmit=async e=>{e.preventDefault();const r=await fetch('/api/firmware',{method:'POST',body:new FormData(e.target)});
  $('upmsg').textContent=r.status<300?'uploaded':'error '+(await r.json()).error;refresh();};
async function select(body){await J('/api/firmware/select',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(devBody(body))});refresh();}
async function showDiag(){
 const d=await J('/api/diagnostics'+(dq()?'?'+dq():'')).catch(()=>null);
 $('diag').textContent=d?JSON.stringify(d,null,1):'diagnostics unavailable';
 $('snaps').innerHTML=(d&&d.snapshots||[]).map(s=>`<p>${s.id} (${s.device_id}, consistent=${s.consistent})
  <button onclick="restoreSnap('${s.id}')">restore</button></p>`).join('')||'<p>no snapshots</p>';
 const sc=await J('/api/scenarios').catch(()=>null);
 if(sc)$('scen').innerHTML=Object.keys(sc.scenarios).map(n=>`<option>${n}</option>`).join('');
}
async function runScen(){
 $('scenmsg').textContent='running...';
 const r=await J('/api/scenarios/run',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify(devBody({name:$('scen').value}))}).catch(()=>null);
 $('scenout').textContent=r?JSON.stringify(r,null,1):'scenario run failed';
 $('scenmsg').textContent=r?(r.passed?'passed':'FAILED'):'';
}
async function takeSnap(){
 const r=await fetch('/api/snapshots',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify(devBody({label:$('snaplabel').value}))});
 const b=await r.json().catch(()=>({}));
 $('snapmsg').textContent=r.status<300?'snapshot '+b.id:'error '+(b.error||r.status);showDiag();
}
async function restoreSnap(id){
 const r=await fetch('/api/snapshots/restore',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({id:id})});
 const b=await r.json().catch(()=>({}));
 $('snapmsg').textContent=r.status<300?'restored '+id+' (reboot to apply)':'error '+(b.error||r.status);showDiag();refresh();
}
function selectBuiltin(n){select({kind:'builtin',name:n});}
function selectUpload(s){select({kind:'upload',sha256:s});}
async function refresh(){
 const s=await J('/api/status'+(dq()?'?'+dq():'' )).catch(()=>null); if(!s)return;
 $('st').textContent=s.device;
 const sel=$('devsel'), cur=sel.value||DEV;
 sel.innerHTML=(s.devices||[]).map(d=>`<option value="${d.id}">${d.name}${d.legacy?' (primary)':''}</option>`).join('');
 sel.value=cur||s.device_id; DEV=sel.value;
 $('chips').innerHTML=['esp32: '+(s.containers['esp32-emulator']||{}).state,
   'nextion: '+(s.containers['nextion-emulator']||{}).state,
   'mqtt: '+(s.mqtt.connected?'connected':'down')+' avail='+s.mqtt.availability,
   'page: '+s.mqtt.current_page,'relays: '+JSON.stringify(s.mqtt.relays)]
   .map(x=>`<span class="chip">${x}</span>`).join(' ');
 $('pg').textContent='display page: '+s.display.page;
 $('screen').src='/display/frame.png?'+(dq()?dq()+'&':'')+'t='+Date.now();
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
async function touch(kind,e){const p=pos(e);await fetch('/display/touch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(devBody({kind,...p}))}).catch(()=>{});refresh();}
img.onpointerdown=e=>{down=true;touch('down',e)};img.onpointermove=e=>{if(down)touch('move',e)};
img.onpointerup=e=>{down=false;touch('up',e)};
setInterval(async()=>{ $('serial').textContent=await (await fetch('/api/serial?service=esp32-emulator'+(dq()?'&'+dq():'') )).text().catch(()=>''); },4000);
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
        qs = urllib.parse.parse_qs(q.query)
        dev = qs.get("device", [None])[0]
        try:
            if q.path == "/api/status":
                return self._send(200, dash.status(dev))
            if q.path == "/api/devices":
                return self._send(200, {"devices": dash.device_summaries(),
                                         "primary": dash.registry.primary()["id"]})
            if q.path == "/api/firmware":
                d = dash.get_device(dev)
                return self._send(200, dash.store.list(d["id"], d.get("legacy", False)))
            if q.path == "/api/mqtt":
                return self._send(200, dash.mqtt_state(dash.get_device(dev)["name"]))
            if q.path == "/api/diagnostics":
                return self._send(200, dash.diagnostics(dev))
            if q.path == "/api/snapshots":
                return self._send(200, {"snapshots": dash.list_snapshots(dev)})
            if q.path == "/api/scenarios":
                return self._send(200, {"scenarios": BUILTIN_SCENARIOS})
            if q.path == "/api/serial":
                svc = qs.get("service", ["esp32-emulator"])[0]
                if svc not in ("esp32-emulator", "nextion-emulator"):
                    return self._send(400, {"error": f"unknown service {svc!r}"})
                try:
                    return self._send(200, dash.serial_text(svc, dev), "text/plain; charset=utf-8")
                except Exception as e:
                    return self._send(502, {"error": str(e)})
            if q.path in ("/display/frame.png", "/display/state"):
                return self._proxy(q.path[len("/display"):], "GET", device_id=dev)
        except ValueError as e:
            return self._send(404, {"error": str(e)})
        return self._send(404, {"error": "not found"})

    def _proxy(self, path, method, body=None, device_id=None):
        dash = self.dash
        try:
            base = dash.nextion_base(dash.get_device(device_id))
        except ValueError as e:
            return self._send(404, {"error": str(e)})
        req = urllib.request.Request(base + path, data=body, method=method,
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
                d = dash.get_device(body.get("device"))
                legacy = d.get("legacy", False)
                if body.get("kind") == "upload":
                    sel = dash.store.select_upload(body.get("sha256", ""), d["id"], legacy)
                    dash.registry.set_firmware(d["id"], {"kind": "upload", "sha256": body.get("sha256", "")})
                else:
                    sel = dash.store.select_builtin(body.get("name", ""), d["id"], legacy)
                    dash.registry.set_firmware(d["id"], {"kind": "builtin", "name": body.get("name", "")})
                return self._send(200, sel)
            if q.path == "/api/power":
                body = self._json_body()
                act = body.get("action", "")
                if act not in ("start", "stop", "reboot", "reset"):
                    return self._send(400, {"error": f"unknown action {act!r}"})
                if not dash.docker:
                    return self._send(503, {"error": "docker unavailable"})
                device = dash.get_device(body.get("device"))
                return self._send(200, {"action": act, "device": device["id"],
                                        "applied": dash.docker.action(act, device)})
            if q.path == "/api/devices":
                body = self._json_body()
                return self._send(201, dash.create_device(body.get("name") or None,
                                                           body.get("firmware")))
            if q.path.startswith("/api/devices/") and q.path.endswith("/duplicate"):
                dev_id = urllib.parse.unquote(q.path[len("/api/devices/"):-len("/duplicate")].strip("/"))
                body = self._json_body()
                return self._send(201, dash.duplicate_device(dev_id, body.get("name") or None))
            if q.path == "/api/snapshots":
                body = self._json_body()
                return self._send(201, dash.create_snapshot(body.get("device"),
                                                             body.get("label", "")))
            if q.path == "/api/snapshots/restore":
                body = self._json_body()
                try:
                    return self._send(200, dash.restore_snapshot(body.get("id", "")))
                except RuntimeError as e:
                    return self._send(409, {"error": str(e)})
            if q.path == "/api/scenarios/run":
                body = self._json_body()
                target = body.get("scenario") if body.get("scenario") is not None else body.get("name", "")
                return self._send(200, dash.run_scenario(target, body.get("device")))
            if q.path == "/display/touch":
                body = self._json_body()
                dev_id = body.pop("device", None)
                dash.record_touch(body.get("kind", "?"), body.get("x", 0), body.get("y", 0), dev_id)
                t0 = time.monotonic()
                result = self._proxy("/touch", "POST", json.dumps(body).encode(), device_id=dev_id)
                dash.record_touch_latency((time.monotonic() - t0) * 1000)
                return result
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            return self._send(500, {"error": str(e)})
        return self._send(404, {"error": "not found"})

    def do_DELETE(self):
        dash = self.dash
        q = urllib.parse.urlparse(self.path)
        if not self._allowed():
            return self._send(401, {"error": "unauthorized"})
        if q.path.startswith("/api/snapshots/"):
            snap_id = urllib.parse.unquote(q.path[len("/api/snapshots/"):].strip("/"))
            try:
                return self._send(200, {"deleted": dash.delete_snapshot(snap_id)})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                return self._send(500, {"error": str(e)})
        if q.path.startswith("/api/devices/"):
            dev_id = urllib.parse.unquote(q.path[len("/api/devices/"):].strip("/"))
            try:
                return self._send(200, {"deleted": dash.delete_device(dev_id)})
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
        mqtt_port=int(os.environ.get("MQTT_PORT", "1883")),
        esp32_image=os.environ.get("ESP32_IMAGE", "virtual-nspanel/esp32-emulator"),
        nextion_image=os.environ.get("NEXTION_IMAGE", "virtual-nspanel/nextion-emulator"),
        lab_network=os.environ.get("LAB_NETWORK") or None,
        firmware_volume=os.environ.get("FIRMWARE_VOLUME") or None)
    port = int(os.environ.get("PORT") or os.environ.get("DASHBOARD_PORT", "8090"))
    host = os.environ.get("HOST", "0.0.0.0")
    srv = make_server(dash, host, port)
    print(f"Virtual NSPanel dashboard ({dash.prefix}) on http://{host}:{srv.server_address[1]}")
    print(f"docker={'up' if dash.docker.available else 'unavailable'} nextion={dash.nextion_http} "
          f"mqtt={'mosquitto' if dash.subscriber else '-'} firmware={dash.store.root} "
          f"devices={[d['id'] for d in dash.registry.list()]}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        dash.closed = True
        srv.shutdown()


if __name__ == "__main__":
    main()
