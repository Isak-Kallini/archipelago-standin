# Archipelago stand-in player: headless service + web UI.
#
#   docker compose up -d --build        (or: podman-compose up -d --build)
#
# Everything else (room, slot, player file, apworlds) is set up in the web UI and kept in /data.

ARG PYTHON_VERSION=3.12

FROM python:${PYTHON_VERSION}-slim AS build
# The Archipelago release this image runs. Keep it equal to the version the multiworld was
# generated with; requirements-ap.txt lists that release's headless dependencies.
ARG AP_VERSION=0.6.8
RUN apt-get update \
 && apt-get install -y --no-install-recommends git gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch "${AP_VERSION}" https://github.com/ArchipelagoMW/Archipelago.git /opt/Archipelago \
 && rm -rf /opt/Archipelago/.git
COPY requirements.txt requirements-ap.txt /tmp/
RUN python -m venv /venv \
 && /venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt -r /tmp/requirements-ap.txt
WORKDIR /opt/Archipelago
# AP's compiled location store; without it AP would try to compile it at runtime.
RUN /venv/bin/cythonize -b -i _speedups.pyx && rm -rf build
# Precompile so the read-only checkout starts quickly (a few third-party files may not compile).
RUN /venv/bin/python -m compileall -q -j 0 . >/dev/null || true

FROM python:${PYTHON_VERSION}-slim
COPY --from=build /venv /venv
COPY --from=build /opt/Archipelago /opt/Archipelago
COPY standin /app/standin
RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin standin \
 && mkdir /data && chown standin:standin /data
USER standin
WORKDIR /app
ENV PATH=/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    SKIP_REQUIREMENTS_UPDATE=1 \
    AP_PATH=/opt/Archipelago \
    STANDIN_DATA_DIR=/data \
    STANDIN_WEB_HOST=0.0.0.0 \
    STANDIN_WEB_PORT=8080
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"STANDIN_WEB_PORT\"]}/healthz', timeout=4)"
CMD ["python", "-m", "standin", "serve"]
