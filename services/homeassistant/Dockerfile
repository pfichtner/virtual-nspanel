# Home Assistant for the virtual NSPanel (Milestone 3, PRD Stage 5).
# Stock HA image + the lab's minimal config baked into /config. In Compose
# the same skeleton is bind-mounted over /config (directory mount), so
# ha_setup.py can write automations.yaml on the host; this baked copy makes
# a plain `docker run` of the image work too.
# The blueprint under config/blueprints/ is the unmodified upstream
# NSPanel-Easy blueprint v2026.12.0 (matches the firmware in the esp32
# image), sha256 0c5213e861319b8978e9f1ddd1fa37774509a6fcdf7fe1705f29fc17f4d8975b.
ARG HA_VERSION=2026.12.1
FROM homeassistant/home-assistant:${HA_VERSION}
COPY config/ /config/
EXPOSE 8123
