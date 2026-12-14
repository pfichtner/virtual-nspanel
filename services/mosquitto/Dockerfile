# NOTE: docker-compose.yml no longer builds this image -- it uses the
# eclipse-mosquitto parent directly with mosquitto.conf bind-mounted over
# /mosquitto/config/mosquitto.conf. This Dockerfile is kept so a plain
# `docker run` (and the opt-in live test harnesses) still has a
# self-contained image with the lab conf baked in. Keep the FROM pin in
# sync with the compose `image:` tag.
FROM eclipse-mosquitto:2.0.20
COPY mosquitto.conf /mosquitto/config/mosquitto.conf
