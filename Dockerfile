# Nextion emulator service (Milestone 0).
# NOTE: the Docker daemon is not reachable in this build environment, so this
# image is provided for spec-compliance / later deployment, not run here.
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt
COPY nspanel/ /app/nspanel/
COPY run_emulator.py serial_test.py viewer_page.py /app/
# Bake the real NSPanel .HMI in: --hmi-path must work with no bind mount
# (Milestone 2 measured compose mounts failing on overlay hosts; that no
# longer reproduces, and docker-compose.yml now bind-mounts the source +
# HMI over these copies for live edits. The baked copies remain the
# fallback that makes plain `docker run` and dashboard-created panels --
# which mount nothing unless the dashboard discovers the repo -- work.)
COPY displays/hmi/ /app/displays/hmi/
EXPOSE 5000 8080
# 5000 = UART bridge (serial-compatible TCP), 8080 = browser render
CMD ["python3", "-u", "run_emulator.py", "--host", "0.0.0.0"]
