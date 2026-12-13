# Nextion emulator service (Milestone 0).
# NOTE: the Docker daemon is not reachable in this build environment, so this
# image is provided for spec-compliance / later deployment, not run here.
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt
COPY nspanel/ /app/nspanel/
COPY run_emulator.py serial_test.py /app/
EXPOSE 5000 8080
# 5000 = UART bridge (serial-compatible TCP), 8080 = browser render
CMD ["python3", "run_emulator.py", "--host", "0.0.0.0"]
