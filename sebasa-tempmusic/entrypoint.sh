#!/bin/sh
# Los descargadores se rompen seguido: se actualizan en segundo plano en cada arranque.
(
  pip install -U --no-cache-dir "yt-dlp[default]" tidaler bandcampsync
  /opt/scdl/bin/pip install -U --no-cache-dir scdl
  /opt/spotdl/bin/pip install -U --no-cache-dir spotdl
) >/tmp/update.log 2>&1 &
# Un solo worker: el estado de los trabajos vive en memoria.
exec gunicorn -b 0.0.0.0:7893 -w 1 --threads 16 --timeout 0 server:app
