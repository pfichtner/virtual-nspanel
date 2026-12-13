#!/usr/bin/env python3
"""Point Home Assistant at the virtual NSPanel (Milestone 3, PRD Stage 5).

Uses only HA's own public APIs -- onboarding/login, the ESPHome config flow,
and the automation reload service -- so the backend stays unmodified, as on
real hardware:

  1. get an access token (password login, or onboard a fresh HA),
  2. add the panel through the `esphome` config flow (host:port as HA sees
     it; the panel's API is forwarded out of QEMU slirp, see run.sh),
  3. write automations.yaml with the unmodified upstream NSPanel-Easy
     blueprint automation bound to the panel's HA device id,
  4. reload automations and verify the automation is on.

The panel then does the rest itself: it fires `boot` events at HA, the
blueprint answers with its settings, and the panel leaves its boot page
for `home`.

Examples:
  # Compose stack (HA + config dir bind-mounted from this repo):
  python3 services/homeassistant/ha_setup.py \
      --ha http://127.0.0.1:8123 --host esp32-emulator \
      --config-dir services/homeassistant/config

  # Existing HA, long-lived token, panel published on the host's 6053:
  HA_TOKEN=... python3 ha_setup.py --host 127.0.0.1 --port 6053 \
      --container homeassistant
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

AUTOMATION_ALIAS = "NSPanel Easy (virtual)"
BLUEPRINT_PATH = "edwardtfn/nspanel_easy_blueprint.yaml"


def req(method, url, token=None, data=None, form=False, timeout=30):
    body = None
    headers = {"Accept": "application/json"}
    if data is not None:
        if form:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    r = urllib.request.Request(url, data=body, headers=headers, method=method)
    def parse(raw):
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:  # e.g. POST /api/template renders plain text
            return {"raw_text": raw}
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, parse(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        parsed = parse(e.read().decode("utf-8", "ignore"))
        if isinstance(parsed, dict) and "raw_text" in parsed:
            parsed = {"raw": parsed["raw_text"][:300]}
        return e.code, parsed


def wait_up(ha, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            req("GET", ha + "/api/", timeout=5)
            print("Home Assistant is up at " + ha)
            return
        except Exception:
            time.sleep(2)
    raise SystemExit(f"Home Assistant did not come up at {ha} within {timeout}s")


def exchange_code(ha, client_id, code):
    status, body = req("POST", ha + "/auth/token", form=True, data={
        "grant_type": "authorization_code", "code": code, "client_id": client_id})
    if status != 200 or "access_token" not in body:
        raise SystemExit(f"token exchange failed ({status}): {body}")
    return body["access_token"]


def login_token(ha, username, password):
    """Password login flow; returns a token or None if it does not apply (fresh HA)."""
    client_id = ha + "/"
    status, providers = req("GET", ha + "/auth/providers")
    if isinstance(providers, dict):  # HA 2026.x wraps the list: {"providers": [...]}
        providers = providers.get("providers") or []
    if status != 200 or not providers:
        return None
    handler = [providers[0]["type"], providers[0].get("id")]
    status, step = req("POST", ha + "/auth/login_flow", data={
        "client_id": client_id, "redirect_uri": client_id, "handler": handler})
    if status != 200 or "flow_id" not in step:
        return None
    status, step = req("POST", f"{ha}/auth/login_flow/{step['flow_id']}", data={
        "client_id": client_id, "username": username, "password": password})
    if status != 200 or step.get("type") != "create_entry" or "result" not in step:
        return None
    return exchange_code(ha, client_id, step["result"])


def onboard_token(ha, args):
    """Create the first user on a fresh HA and finish onboarding (core_config)."""
    client_id = ha + "/"
    status, body = req("POST", ha + "/api/onboarding/users", data={
        "name": args.name, "username": args.username, "password": args.password,
        "client_id": client_id, "language": "en"})
    if status != 200 or "auth_code" not in body:
        raise SystemExit(
            f"onboarding failed ({status}): {body}\n"
            "If this HA already has a user, pass --password matching it "
            "(login) or set HA_TOKEN to a long-lived access token.")
    token = exchange_code(ha, client_id, body["auth_code"])
    status, body = req("POST", ha + "/api/onboarding/core_config", token=token, data={})
    print(f"onboarded fresh HA (core_config: {status})")
    return token


def get_token(ha, args):
    if os.environ.get("HA_TOKEN"):
        print("using HA_TOKEN from the environment")
        return os.environ["HA_TOKEN"]
    token = login_token(ha, args.username, args.password)
    if token:
        print("logged in to Home Assistant")
        return token
    return onboard_token(ha, args)


def add_mqtt_entry(ha, token, broker, port):
    """Best-effort: point HA's MQTT integration at the lab broker via its
    config flow (HA 2026.x has no YAML broker config). The panel's primary
    HA channel is the ESPHome API, so a failure here only loses the
    duplicate MQTT-discovered entities -- warn, do not fail the setup."""
    status, step = req("POST", ha + "/api/config/config_entries/flow", token=token,
                       data={"handler": "mqtt"})
    if status not in (200, 201) or "flow_id" not in step:
        print(f"warning: could not start mqtt config flow ({status}): {step}")
        return
    # HA 2026.x broker schema requires protocol + the other_settings section
    # (set_client_cert/set_ca_cert/transport all required keys).
    status, step = req("POST", f"{ha}/api/config/config_entries/flow/{step['flow_id']}",
                       token=token,
                       data={"broker": broker, "port": port, "protocol": "5",
                             "username": "", "password": "",
                             "other_settings": {"set_client_cert": False,
                                                "set_ca_cert": "off",
                                                "transport": "tcp"}})
    if step.get("type") == "create_entry":
        print(f"mqtt broker configured in HA: {broker}:{port}")
    elif step.get("reason") == "already_configured":
        print("mqtt broker already configured in HA; reusing it")
    else:
        print(f"warning: mqtt config flow did not create an entry: {step}")


def add_esphome_entry(ha, token, host, port):
    """Drive HA's esphome config flow for the panel; returns the entry id if created."""
    status, step = req("POST", ha + "/api/config/config_entries/flow", token=token,
                       data={"handler": "esphome"})
    if status not in (200, 201) or "flow_id" not in step:
        raise SystemExit(f"could not start esphome config flow ({status}): {step}")
    flow_id = step["flow_id"]
    payload = {"host": host, "port": port}
    for _ in range(8):
        status, step = req("POST", f"{ha}/api/config/config_entries/flow/{flow_id}",
                           token=token, data=payload)
        if status not in (200, 201):
            raise SystemExit(f"esphome config flow failed ({status}): {step}")
        kind = step.get("type")
        if kind == "create_entry":
            result = step.get("result")
            entry_id = result.get("entry_id") if isinstance(result, dict) else result
            print(f"esphome config entry created: {step.get('title')} ({entry_id})")
            return entry_id
        if kind == "abort":
            # HA 2026.12.x aborts a repeat flow as already_configured_updates
            # (same host/mac, refreshing the stored entry), older as
            # already_configured; both mean "reuse the existing entry".
            if str(step.get("reason", "")).startswith("already_configured"):
                print("panel already configured in Home Assistant; reusing it")
                return None
            raise SystemExit(f"esphome config flow aborted: {step}")
        # form step: answer by step, panel API has no password/encryption in the QEMU variant
        step_id = step.get("step_id", "")
        errors = step.get("errors") or {}
        if errors and payload.get("host"):
            raise SystemExit(
                f"Home Assistant cannot reach the panel at {host}:{port} "
                f"(flow errors: {errors}). Is the panel running, and is its "
                "ESPHome API forwarded (6053, see esp32 run.sh)?")
        payload = {"password": ""} if step_id == "authenticate" else \
            {"noise_psk": ""} if step_id == "encryption_key" else {}
    raise SystemExit("esphome config flow did not finish in 8 steps")


def _is_mqtt_device(ha, token, entity):
    """True if this entity's HA device is the MQTT-discovery duplicate.

    The panel appears in HA twice once MQTT is configured: the ESPHome API
    device (entities sensor.<name>_...) and a second device built from its
    MQTT discovery messages (same entities, suffixed _2 once the ESPHome
    ones exist). The blueprint triggers on `esphome.nspanel_easy` events,
    which carry the *ESPHome* device id, so binding it to the MQTT device
    (identifiers {('mqtt', <mac>)}) silently never triggers: the panel
    requests settings forever and stays on its boot page. Which duplicate
    is listed first in /api/states is a race (retained discovery messages
    make the MQTT entities appear as soon as the broker is configured),
    so prefer a candidate that is not MQTT-identified. An unreadable
    identifiers attribute (older HA) counts as "not proven MQTT".
    """
    status, body = req("POST", ha + "/api/template", token=token, data={
        "template": "{{ device_attr('%s', 'identifiers') }}" % entity})
    raw = body.get("raw_text", "") if isinstance(body, dict) else ""
    return status == 200 and ("'mqtt'" in raw or '"mqtt"' in raw)


def find_device_id(ha, token, device_name="nspanel-emu", timeout=180):
    """Poll until the panel's device id can be resolved.

    HA 2026.x removed the REST device-registry list (websocket only), so
    resolve it through the template API's device_id() helper on the panel's
    Device Name sensor (present once the ESPHome entry is connected).
    With several virtual panels, pick the sensor of the named device
    (entity ids carry it slugified: sensor.nspanel_02_device_name), and
    among that device's duplicates prefer the ESPHome API one over the
    MQTT-discovery one (see _is_mqtt_device).
    """
    want = device_name.replace("-", "_")
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, states = req("GET", ha + "/api/states", token=token)
        entity = None
        if status == 200 and isinstance(states, list):
            # The _2 duplicate does not end with _device_name, so match on
            # containment: both the ESPHome and MQTT device_name sensors
            # must be candidates for the preference in _is_mqtt_device.
            cands = [s["entity_id"] for s in states
                     if s["entity_id"].startswith("sensor.")
                     and "_device_name" in s["entity_id"]]
            matching = [c for c in cands if want in c] or \
                (cands if device_name == "nspanel-emu" else [])
            entity = next((c for c in matching
                           if not _is_mqtt_device(ha, token, c)), None)
        if entity:
            status, body = req("POST", ha + "/api/template", token=token, data={
                "template": "{{ device_id('%s') }}" % entity})
            device_id = body.get("raw_text", "").strip() if isinstance(body, dict) else ""
            if status == 200 and device_id:
                print(f"panel device in HA: {entity} -> {device_id}")
                return device_id
        time.sleep(3)
    raise SystemExit("panel device never appeared in Home Assistant "
                     "(entry created but device offline? check panel logs)")


def automation_identity(device_name):
    """(entry id, alias) for one panel's blueprint automation. The primary
    panel keeps the Milestone 3 id/alias; extra panels get their own."""
    if device_name == "nspanel-emu":
        return "nspanel_easy_virtual", AUTOMATION_ALIAS
    slug = device_name.replace("-", "_")
    return f"nspanel_easy_virtual_{slug}", f"NSPanel Easy (virtual {device_name})"


def automation_yaml(device_id, device_name="nspanel-emu"):
    entry_id, alias = automation_identity(device_name)
    return (
        "# Written by ha_setup.py (Milestone 3): the unmodified upstream\n"
        "# NSPanel-Easy blueprint (v2026.12.0, matching the firmware) bound\n"
        "# to the virtual panel's HA device.\n"
        f"- id: {entry_id}\n"
        f"  alias: {alias}\n"
        "  use_blueprint:\n"
        f"    path: {BLUEPRINT_PATH}\n"
        "    input:\n"
        f"      nspanel_name: {device_id}\n"
    )


def merge_automation(existing, entry_yaml, entry_id):
    """automations.yaml content with this panel's entry replaced/appended
    (other panels' entries survive a second ha_setup run). Entries are the
    `- id: ...` blocks this script writes; anything before the first block
    (comments) is kept only when appending to an empty/entry-less file."""
    blocks, cur = [], None
    for line in (existing or "").splitlines(keepends=True):
        if line.startswith("- id: "):
            if cur is not None:
                blocks.append(cur)
            cur = line
        elif cur is not None:
            cur += line
    if cur is not None:
        blocks.append(cur)
    kept = [b for b in blocks if not b.startswith(f"- id: {entry_id}\n")
            and not b.startswith(f"- id: {entry_id}\r")]
    out = "".join(kept)
    if out and not out.endswith("\n"):
        out += "\n"
    return out + entry_yaml


def write_automation(args, device_id):
    entry_id, _alias = automation_identity(args.device_name)
    entry = automation_yaml(device_id, args.device_name)
    if args.config_dir:
        path = os.path.join(args.config_dir, "automations.yaml")
        existing = open(path).read() if os.path.isfile(path) else ""
        with open(path, "w") as f:
            f.write(merge_automation(existing, entry, entry_id))
        print("wrote " + path)
    elif args.container:
        r = subprocess.run(["docker", "exec", args.container, "cat",
                            "/config/automations.yaml"], capture_output=True)
        existing = r.stdout.decode() if r.returncode == 0 else ""
        content = merge_automation(existing, entry, entry_id)
        r = subprocess.run(["docker", "exec", "-i", args.container, "sh", "-c",
                            "cat > /config/automations.yaml"],
                           input=content.encode(), capture_output=True)
        if r.returncode != 0:
            raise SystemExit(f"docker exec into {args.container} failed: "
                             f"{r.stderr.decode()[:300]}")
        print(f"wrote /config/automations.yaml in container {args.container}")
    else:
        raise SystemExit("pass --config-dir or --container so automations.yaml "
                         "can be written where Home Assistant reads it")


def wait_automation_on(ha, token, alias=AUTOMATION_ALIAS, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, states = req("GET", ha + "/api/states", token=token)
        if status == 200:
            for s in states:
                if s["entity_id"].startswith("automation.") and \
                        s.get("attributes", {}).get("friendly_name") == alias:
                    if s["state"] == "on":
                        print(f"blueprint automation is on ({s['entity_id']})")
                        return
                    print(f"automation exists but state={s['state']!r}")
                    return
        time.sleep(3)
    raise SystemExit("blueprint automation did not come up; check the HA log "
                     "for blueprint/automation errors")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ha", default="http://127.0.0.1:8123")
    ap.add_argument("--host", default="esp32-emulator",
                    help="panel address as Home Assistant sees it")
    ap.add_argument("--mqtt-host", default="mosquitto",
                    help="MQTT broker as Home Assistant sees it")
    ap.add_argument("--mqtt-port", type=int, default=1883)
    ap.add_argument("--skip-mqtt", action="store_true",
                    help="do not configure HA's MQTT integration")
    ap.add_argument("--port", type=int, default=6053)
    ap.add_argument("--device-name", default="nspanel-emu",
                    help="ESPHome device name of the panel to bind (extra "
                         "panels created in the dashboard, e.g. nspanel-02)")
    ap.add_argument("--username", default="lab")
    ap.add_argument("--password", default="virtual-nspanel")
    ap.add_argument("--name", default="Lab Admin")
    ap.add_argument("--config-dir", default=None,
                    help="host path of the HA config dir (writes automations.yaml there)")
    ap.add_argument("--container", default=None,
                    help="HA container name (writes automations.yaml via docker exec)")
    ap.add_argument("--wait", type=int, default=300, help="HA startup wait, seconds")
    args = ap.parse_args()
    ha = args.ha.rstrip("/")

    wait_up(ha, args.wait)
    token = get_token(ha, args)
    if not args.skip_mqtt:
        add_mqtt_entry(ha, token, args.mqtt_host, args.mqtt_port)
    add_esphome_entry(ha, token, args.host, args.port)
    device_id = find_device_id(ha, token, args.device_name)
    write_automation(args, device_id)
    status, body = req("POST", ha + "/api/services/automation/reload",
                       token=token, data={})
    if status != 200:
        raise SystemExit(f"automation reload failed ({status}): {body}")
    wait_automation_on(ha, token, automation_identity(args.device_name)[1])
    print("done: Home Assistant is bound to the virtual NSPanel via the "
          "unmodified NSPanel-Easy blueprint")


if __name__ == "__main__":
    main()
