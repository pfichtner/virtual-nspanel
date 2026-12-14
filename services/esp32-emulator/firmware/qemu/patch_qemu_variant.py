"""Patch a pinned NSPanel-Easy checkout for the QEMU esp32 machine.

Why: Espressif's QEMU does not emulate the ESP32 Wi-Fi radio; IDF Wi-Fi
init asserts and reboots (verified: `[wifi] Starting` -> `assert failed`
on the unmodified prebuilt firmware). QEMU user-mode networking instead
exposes an Opencores Ethernet MAC (`-nic user,model=open_eth`), which
ESPHome supports as `ethernet: type: OPENETH` (ESP-IDF only).

Edits (exact-string, fails loudly if an anchor drifts):
  - `wifi:` block in hw_wifi -> `ethernet: OPENETH`, keeping the
    on_connect/on_disconnect triggers (device-name publish etc.)
  - `wifi_component->is_connected()` -> `eth_component->is_connected()`,
    `wifi_rssi()` -> 0, enable()/retry_connect() call sites dropped
  - `wifi.enabled`/`wifi.enable` script blocks dropped (Ethernet autostarts)
  - the NTC `platform: adc` sensor -> `platform: template` (fixed voltage):
    QEMU's esp32 machine never sets the SAR ADC conversion-done bit, so
    `adc_oneshot_hal_convert()` spins forever in loop() (verified by PC
    sampling). Everything downstream (resistance/NTC) is unchanged.
  - the two hardware buttons `platform: gpio` -> `platform: template`
    (value from a bool global the QEMU yaml's `mqtt.on_message` sets from
    `<device>/hw_buttons/<left|right>/set` ON/OFF payloads): QEMU's esp32
    GPIO model has no external input at all (undriven pins reflect the
    pull-up state), so a real pin press can never reach the firmware.
    Same substitution pattern as the ADC: the upstream `on_multi_click` /
    `on_release` logic (short/long/double click, relay toggle, screen
    wake) is untouched and runs on the template sensor's state changes.
    The dashboard/viewer buttons below the display publish those topics.

Usage: python3 patch_qemu_variant.py <nspanel-easy-checkout-dir>
"""

import pathlib
import re
import sys


def main():
    root = pathlib.Path(sys.argv[1])
    yamls = sorted((root / "esphome").glob("*.yaml"))

    for f in yamls:
        t = f.read_text()
        t = t.replace("wifi_component->is_connected()", "eth_component->is_connected()")
        t = t.replace("wifi_component->wifi_rssi()", "0")
        t = t.replace("wifi_component->enable();\n", "")
        t = t.replace("wifi_component->retry_connect();\n", "")
        f.write_text(t)

    hw = root / "esphome" / "nspanel_esphome_hw_wifi.yaml"
    text = hw.read_text()

    # Drop the two `wifi.enabled` guard blocks (boot_critical + wait_for_wifi).
    pat = re.compile(
        r"[ ]*- if:\n"
        r"[ ]*condition:\n"
        r"[ ]*- not:\n"
        r"[ ]*-? ?wifi\.enabled:\n"
        r"[ ]*then:\n"
        r"[ ]*- wifi\.enable:\n"
        r"(?:[ ]*- delay: 2s\n)?"
    )
    text, n = pat.subn("", text)
    if n != 2:
        sys.exit(f"expected 2 wifi.enabled blocks, removed {n}")

    # hw_memory carries a partial `wifi: use_psram:` block; any `wifi:`
    # block instantiates the Wi-Fi component, so drop it too.
    mem = root / "esphome" / "nspanel_esphome_hw_memory.yaml"
    mtext = mem.read_text()
    anchor = "wifi:\n  use_psram: ${WIFI_USE_PSRAM}\n"
    if anchor not in mtext:
        sys.exit("hw_memory wifi anchor not found")
    mem.write_text(mtext.replace(anchor, ""))

    # ADC NTC source -> template sensor (QEMU SAR done-bit never sets).
    temp = root / "esphome" / "nspanel_esphome_hw_temperature.yaml"
    ttext = temp.read_text()
    adc_anchor = (
        "  - id: ntc_source\n"
        "    platform: adc\n"
        "    pin: ${GPIO_TEMPERATURE_ADC_PIN}\n"
        "    attenuation: 12db\n"
        "    samples: 16\n"
        "    update_interval: 1s\n"
        "    internal: true\n"
    )
    template_src = (
        "  - id: ntc_source\n"
        "    platform: template\n"
        "    update_interval: 1s\n"
        "    internal: true\n"
        "    lambda: |-\n"
        "      return 1.65f;\n"
    )
    if adc_anchor not in ttext:
        sys.exit("ntc_source adc anchor not found")
    temp.write_text(ttext.replace(adc_anchor, template_src))

    # Hardware buttons (GPIO14 left / GPIO27 right, active-low, upstream):
    # QEMU esp32 GPIO inputs are undriven, so drive the same binary_sensor
    # definitions (ids, filters, on_multi_click/on_release) from globals
    # set via MQTT (nspanel_esphome_qemu.yaml on_message). Fail loudly if
    # any anchor drifts.
    btn = root / "esphome" / "nspanel_esphome_hw_buttons.yaml"
    btext = btn.read_text()
    for side, pin in (("left", "GPIO_BUTTON_LEFT_PIN"),
                      ("right", "GPIO_BUTTON_RIGHT_PIN")):
        anchor_btn = (
            f"    platform: gpio\n"
            f"    id: {side}_button\n"
            f"    pin: ${{{pin}}}\n"
        )
        template_btn = (
            f"    platform: template\n"
            f"    id: {side}_button\n"
            f"    lambda: |-\n"
            f"      return id(hw_button_{side}_pressed);\n"
        )
        if anchor_btn not in btext:
            sys.exit(f"{side}_button gpio anchor not found")
        btext = btext.replace(anchor_btn, template_btn)
    globals_anchor = "globals:\n  - id: buttons_color_on\n"
    if globals_anchor not in btext:
        sys.exit("hw_buttons globals anchor not found")
    hw_globals = (
        "globals:\n"
        "  # QEMU variant: physical-button levels injected via MQTT\n"
        "  # (<device>/hw_buttons/<side>/set, ON/OFF) -- see patch docstring.\n"
        "  # restore_value false: a press held across a reboot must not latch.\n"
        "  - id: hw_button_left_pressed\n"
        "    type: bool\n"
        "    restore_value: false\n"
        "    initial_value: 'false'\n"
        "\n"
        "  - id: hw_button_right_pressed\n"
        "    type: bool\n"
        "    restore_value: false\n"
        "    initial_value: 'false'\n"
        "\n"
        "  - id: buttons_color_on\n"
    )
    btext = btext.replace(globals_anchor, hw_globals, 1)
    btn.write_text(btext)

    head, sep, tail = text.partition("\nwifi:\n  id: wifi_component\n")
    if not sep:
        sys.exit("wifi block anchor not found in hw_wifi")
    on = tail[tail.index("  on_connect:"):]
    eth = "ethernet:\n  id: eth_component\n  type: OPENETH\n" + on
    hw.write_text(head + "\n" + eth)
    print("patched:", hw)


if __name__ == "__main__":
    main()
