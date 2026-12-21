# Cripto Suite: suite estática + API del Sweep en un único servidor Python
# (sólo librería estándar). La compila el workflow de release (amd64/arm64).
FROM python:3.13.17-alpine@sha256:fa0bb0d0cd7c7d6cef30a69094d32ac2b71c7304c87c6107fec100e1ee4eda02

RUN adduser -D -H -u 1000 suite
COPY --chown=root:root index.html /srv/www/index.html
COPY --chown=root:root tools/     /srv/www/tools/
COPY --chown=root:root api/server.py /app/server.py

ENV PORT=8080 STATIC_DIR=/srv/www PYTHONUNBUFFERED=1
USER suite
EXPOSE 8080
CMD ["python3", "/app/server.py"]
