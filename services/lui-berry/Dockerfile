# Virtual Berry driver for the NSPanel Lovelace UI (see lui_berry.py).
# Build context is the repo root (docker-compose.lui.yml) so the shared
# protocol module nspanel/lui.py can be copied in.
FROM python:3.12-slim

WORKDIR /app
COPY nspanel/lui.py /app/lui.py
COPY services/lui-berry/lui_berry.py /app/lui_berry.py

CMD ["python3", "-u", "/app/lui_berry.py"]
