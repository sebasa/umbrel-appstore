FROM python:3.13-slim

LABEL org.opencontainers.image.title="Temp Music"
LABEL org.opencontainers.image.description="Descarga música con yt-dlp, beatportdl, tidaler, spotDL, scdl y bandcampsync; borrado automático a las 24 h"
LABEL org.opencontainers.image.source="https://github.com/sebasa/umbrel-appstore"

ARG TARGETARCH
ENV PYTHONUNBUFFERED=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates unzip \
 && rm -rf /var/lib/apt/lists/*

# tidaler = fork mantenido de tidal-dl-ng (el paquete original ya no está en PyPI)
# bandcampsync = compras de Bandcamp en FLAC (requiere curl-cffi >= 0.17)
RUN pip install --no-cache-dir flask gunicorn pyyaml mutagen "yt-dlp[default]" tidaler bandcampsync

# scdl y spotDL van en entornos propios: dependen de soundcloud-v2, que exige
# curl-cffi < 0.16 (choca con bandcampsync), y spotDL además fija yt-dlp < 2027.
RUN python -m venv /opt/scdl && /opt/scdl/bin/pip install --no-cache-dir scdl \
 && ln -s /opt/scdl/bin/scdl /usr/local/bin/scdl \
 && python -m venv /opt/spotdl && /opt/spotdl/bin/pip install --no-cache-dir spotdl \
 && ln -s /opt/spotdl/bin/spotdl /usr/local/bin/spotdl

COPY fetch-beatportdl.sh /tmp/fetch-beatportdl.sh
RUN sh /tmp/fetch-beatportdl.sh "${TARGETARCH}" && rm /tmp/fetch-beatportdl.sh

# soulseek-rs: cliente de Soulseek (binario estático musl). Corre como daemon y la
# app le habla por JSON-RPC sobre un socket Unix para buscar y descargar.
COPY fetch-soulseek.sh /tmp/fetch-soulseek.sh
RUN sh /tmp/fetch-soulseek.sh "${TARGETARCH}" && rm /tmp/fetch-soulseek.sh

WORKDIR /app
COPY server.py bandcamp_purchase.py entrypoint.sh ./
COPY static ./static
RUN chmod +x entrypoint.sh && mkdir -p /data

VOLUME ["/data"]
EXPOSE 7893

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD curl -s -o /dev/null http://localhost:7893/login || exit 1

ENTRYPOINT ["./entrypoint.sh"]
