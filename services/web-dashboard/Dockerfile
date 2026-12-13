# Web management dashboard (Milestone 4, PRD Stage 6): stdlib-only Python, so
# the image is just the interpreter plus dashboard.py. The Docker socket and
# the shared firmware volume are mounted by compose, not baked in.
FROM python:3.12-slim
WORKDIR /app
COPY dashboard.py /app/dashboard.py
EXPOSE 8090
CMD ["python3", "-u", "dashboard.py"]
