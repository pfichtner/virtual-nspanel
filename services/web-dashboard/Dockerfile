# Web management dashboard (Milestone 4, PRD Stage 6): stdlib-only Python, so
# the image is just the interpreter plus dashboard.py. The Docker socket and
# the shared firmware volume are mounted by compose, not baked in.
#
# NOTE: docker-compose.yml no longer builds this image -- it uses the
# python:3.12-slim parent directly with this directory bind-mounted at /app
# (dashboard.py edits then need only a restart). This Dockerfile is kept so
# a plain `docker run` (and the opt-in live test harnesses) still has a
# self-contained virtual-nspanel/web-dashboard image. Keep FROM in sync
# with the compose `image:` tag.
FROM python:3.12-slim
WORKDIR /app
COPY dashboard.py /app/dashboard.py
EXPOSE 8090
CMD ["python3", "-u", "dashboard.py"]
