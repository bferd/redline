# Redline: web queue for re-encoding and copying movie files to MKV on an Intel or AMD GPU (VAAPI).
FROM debian:trixie-slim

ARG INSTALL_FFSUBSYNC=1
ENV DEBIAN_FRONTEND=noninteractive \
    REDLINE_HOME=/config \
    REDLINE_PORT=8080 \
    PYTHONUNBUFFERED=1

# non-free is needed for the Intel media driver (Quick Sync). AMD uses mesa-va-drivers.
RUN sed -i 's/^Components: main$/Components: main non-free non-free-firmware/' /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 ffmpeg mediainfo mkvtoolnix apprise \
      intel-media-va-driver-non-free mesa-va-drivers vainfo \
      ca-certificates tini \
 && if [ "$INSTALL_FFSUBSYNC" = "1" ]; then \
      apt-get install -y --no-install-recommends python3-venv \
      && python3 -m venv /opt/ffsubsync \
      && /opt/ffsubsync/bin/pip install --no-cache-dir ffsubsync \
      && ln -s /opt/ffsubsync/bin/ffsubsync /usr/local/bin/ffsubsync; \
    fi \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY server.py runner.py common.py index.html entrypoint.sh /app/
RUN chmod +x /app/entrypoint.sh && mkdir -p /config

VOLUME /config
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python3 -c "import os,socket; socket.create_connection(('127.0.0.1', int(os.environ.get('REDLINE_PORT','8080'))), 3).close()"

ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
